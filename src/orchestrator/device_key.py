"""This machine's device key — the thing a Canopy Vault resolve proves it holds.

canopy-web hands an agent's credentials only to a machine it has APPROVED, for every agent. The proof is an RFC 9449 DPoP
JWS in a ``DPoP`` header on ``GET /credentials/resolve``, signed by a P-256 key that lives
on this machine and nowhere else:

* **secure-enclave** — on a Mac with a Secure Enclave, the key is made and used by the
  small Swift helper ``canopy-device-key`` (built by the runner installer into
  ``~/.canopy/bin/``; source in canopy-web ``runner/device-key/``). Only the key's
  ``dataRepresentation`` blob is on disk (``se.key``); it is useless off this Mac's
  enclave. It is created WITHOUT a user-presence requirement, because unattended turns
  must never prompt.
* **tpm** — on Windows with a TPM, a non-exportable P-256 key named ``canopy-device-key`` in
  the CNG "Microsoft Platform Crypto Provider", made and used through ctypes over
  ``ncrypt.dll`` (no native dependency), with no UI policy so it never prompts. Only a
  marker (``tpm.json``) is on disk. See :mod:`orchestrator.device_key_tpm`.
* **aws-iam** — on an EC2 cloud runner, no key at all: the box's instance ROLE is its
  identity (the HashiCorp Vault AWS-auth pattern). A resolve carries an
  ``X-Canopy-Aws-Proof`` header — a SigV4-signed, unsent ``sts:GetCallerIdentity`` that
  canopy-web replays to STS. See :mod:`orchestrator.device_key_aws`. Marker: ``aws-iam.json``.
* **software** — anywhere else (no enclave, no TPM, not EC2): a P-256 key in a 0600 PEM
  (``sw.pem``), registered as ``kind=software`` so canopy-web can tell them apart. On
  Windows, where a file mode protects nothing, the PEM is sealed at rest with DPAPI
  (CurrentUser scope), exactly as canopy-web's runner does — the two
  share this file on a box with both, so each must read what the other writes.

Enrollment: ``POST /api/runner-device-keys/`` registers the public JWK for a runner and
answers ``{id, jkt, status: "pending", approve_url}``; a person approves it in canopy-web
with a passkey step-up, after which its status is ``active``. The answer is cached in
``status.json`` beside the key, so a resolve can decide whether to attach a proof without
a round trip.

**The ECDH key (zero-knowledge vault).** Beside the signing key, each
machine holds a P-256 key-AGREEMENT key, which a ZK agent's vault key is wrapped to
(ECDH-ES, `orchestrator.vault_zk`). It is a separate key because the Secure Enclave's keys
are per-purpose: ``se-ecdh.key`` (the helper's ``ecdh-create`` / ``ecdh-public-jwk`` /
``ecdh-derive``), the TPM key ``canopy-device-ecdh`` (marker ``tpm-ecdh.json``), or for
``software`` and ``aws-iam`` a 0600 PEM (``ecdh.pem``). Whatever the kind, the private half
only ever answers ECDH: it hands back Z for a wrap's ephemeral point, and the library does
the rest. Enrollment sends its public JWK as ``ecdh_public_jwk``; an older helper or server
that knows nothing of it is not an error — the key is simply enrolled without it.

**An ECDH key behind a local broker (runner isolation units, spec §2).** On a box that runs
several isolation units, each unit's ECDH key lives in KMS, but a unit cannot call KMS (the
instance role is root-only). A root-owned broker answers for it on a Unix socket, checking
the caller's uid. ``$CANOPY_ECDH_BROKER=<socket path>`` selects it (kind ``kms-broker``):
the store is the broker, nothing is created or written here. Protocol — one newline-
delimited JSON request per connection, one JSON line back::

    {"op": "public_key"}                         → {"jwk": {"kty","crv","x","y"}}
    {"op": "derive", "peer_jwk": {...}}          → {"secret_b64": "<Z, 32 bytes, base64>"}
    any failure                                  → {"error": "<reason>"}

**The RSA-4096 key (zk-v3).** Every machine also holds an RSA-4096 key that vault keys are
wrapped to under the crypto policy (``rsa-oaep-4096``): ``rsa.pem`` on a software machine, the
same key SEALED by the hardware ECDH key on a Secure Enclave / TPM machine
(``rsa-sealed.json``), a KMS ``RSA_4096`` key on an EC2 box (``kms-rsa.json``). Enrollment
makes and registers it (``rsa_public_jwk`` + ``rsa_store``); see the RSA section below.

**Forcing the signing kind.** ``$CANOPY_DEVICE_KEY_KIND`` (e.g. ``software``) is what
``ensure()`` uses when no kind is passed — a unit on an EC2 box must make a software key,
although ``ensure()`` otherwise picks ``aws-iam`` wherever an instance role answers.

Nothing here ever prints or logs a credential; the key itself never leaves its file (the
enclave key never leaves the enclave).
"""
from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import logging
import os
import platform
import shutil
import socket
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlsplit, urlunsplit

KIND_SE = "secure-enclave"
KIND_SOFTWARE = "software"
KIND_TPM = "tpm"
KIND_AWS_IAM = "aws-iam"
#: An ECDH key held in AWS KMS (an EC2 box's; never a signing kind).
KIND_AWS_KMS = "aws-kms"
#: An ECDH key a local broker holds for this unit (`$CANOPY_ECDH_BROKER`; never signing).
KIND_KMS_BROKER = "kms-broker"
#: The broker's Unix socket; set → the ECDH store IS the broker.
ECDH_BROKER_ENV = "CANOPY_ECDH_BROKER"
#: The signing kind `ensure()` uses when none is passed (a unit forcing `software`).
KIND_ENV = "CANOPY_DEVICE_KEY_KIND"
KINDS =(KIND_SE, KIND_TPM, KIND_AWS_IAM, KIND_SOFTWARE)

#: How a person gets the helper built or rebuilt — said the same way everywhere. The
#: updater is the runner installer at a fixed path; the runner also enrolls again on
#: its own once the helper changes, so no runner restart is needed.
REBUILD_HELPER = ("run `~/.canopy/canopy-runner-update` (the runner's own updater — it "
                  "builds ~/.canopy/bin/canopy-device-key)")

#: The ECDH (zero-knowledge vault) key needs a newer helper than the
#: signing key. Not an error for the signing key; the runner retries by itself.
ECDH_HELPER_TOO_OLD = ("this Mac's canopy-device-key is too old to make the ECDH key the "
                       "zero-knowledge vault needs. The runner enrolls it by "
                       "itself once the helper is rebuilt, which its next update does; to do it "
                       f"now, {REBUILD_HELPER}")

#: No ECDH key on this machine yet — the three steps between here and an open
#: zero-knowledge vault, in order, and where each happens.
NO_ECDH_KEY = ("this machine has no ECDH device key yet, so it cannot open a zero-knowledge "
               "vault. 1) Make it: a runner box does this by itself; elsewhere run `canopy "
               "vault device --enroll`. 2) Approve it in canopy-web → Settings → Device keys "
               "(passkey). 3) An admin of the agent grants this device its vault.")

#: The helper's location after the runner installer built it; overridable for tests.
HELPER_ENV = "CANOPY_DEVICE_KEY_BIN"
#: The key directory; overridable for tests and for a smoke test in a temp HOME.
DIR_ENV = "CANOPY_DEVICE_KEY_DIR"

#: Statuses for which a resolve attaches a proof. `pending` is included on purpose: the
#: approval happens in a browser, so the local cache lags it; canopy-web honours a proof
#: only for an ACTIVE key and ignores the header otherwise, so sending it costs nothing.
PROOF_STATUSES = ("active", "pending")

REGISTER_PATH = "/api/runner-device-keys/"
#: A runner whose token was revoked asks here instead: anonymous,
#: the owner's token in the body plus a proof of the key; lands pending only.
REQUEST_PATH = "/api/runner-device-key-requests/"

Runner = Callable[..., subprocess.CompletedProcess]


class DeviceKeyError(Exception):
    """No usable device key; the message says what to do."""


# ──────────────────────────────────────────────────────────────────────────────
# paths
# ──────────────────────────────────────────────────────────────────────────────

def key_dir() -> Path:
    override = os.environ.get(DIR_ENV, "").strip()
    return Path(override).expanduser() if override else Path.home() / ".canopy" / "device-key"


def se_path() -> Path:
    return key_dir() / "se.key"


def sw_path() -> Path:
    return key_dir() / "sw.pem"


def status_path() -> Path:
    return key_dir() / "status.json"


def tpm_path() -> Path:
    """Marker for a TPM key: the key itself lives in the platform provider, by name."""
    return key_dir() / "tpm.json"


def aws_path() -> Path:
    """Marker for an aws-iam identity: the instance role's ARN (not a secret)."""
    return key_dir() / "aws-iam.json"


def se_ecdh_path() -> Path:
    """The Secure Enclave ECDH key's dataRepresentation (written by the helper)."""
    return key_dir() / "se-ecdh.key"


def ecdh_pem_path() -> Path:
    """The software / aws-iam ECDH key (0600 PEM)."""
    return key_dir() / "ecdh.pem"


def tpm_ecdh_path() -> Path:
    """Marker for a TPM ECDH key (the key itself lives in the platform provider)."""
    return key_dir() / "tpm-ecdh.json"


def kms_ecdh_path() -> Path:
    """Marker for an EC2 box's KMS ECDH key: its ARN and region (the key lives in KMS)."""
    return key_dir() / "kms-ecdh.json"


def rsa_pem_path() -> Path:
    """A software machine's RSA-4096 key (zk-v3), beside its ECDH key — same protection
    (0600, DPAPI on Windows)."""
    return key_dir() / "rsa.pem"


def rsa_sealed_path() -> Path:
    """A Secure Enclave / TPM machine's RSA-4096 key, sealed by its hardware ECDH key."""
    return key_dir() / "rsa-sealed.json"


def kms_rsa_path() -> Path:
    """Marker for a cloud runner's KMS ``RSA_4096`` ``ENCRYPT_DECRYPT`` key (zk-v3)."""
    return key_dir() / "kms-rsa.json"


def helper_path(which: Callable[[str], Optional[str]] = shutil.which) -> Optional[str]:
    """The Secure Enclave helper: $CANOPY_DEVICE_KEY_BIN, the installer's
    ~/.canopy/bin/canopy-device-key, else one on PATH."""
    override = os.environ.get(HELPER_ENV, "").strip()
    if override:
        return override if os.access(override, os.X_OK) else None
    installed = Path.home() / ".canopy" / "bin" / "canopy-device-key"
    if installed.is_file() and os.access(installed, os.X_OK):
        return str(installed)
    return which("canopy-device-key")


def _ensure_dir() -> Path:
    d = key_dir()
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def _write_private(path: Path, data: bytes) -> None:
    _ensure_dir()
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    try:
        if hasattr(os, "fchmod") and os.name != "nt":  # no file modes on Windows
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# --- the software key at rest on Windows (DPAPI) ---------------------------------
# Byte-for-byte the format canopy-web's runner writes (runner device_proof.py):
# a DPAPI blob, or a plain PEM.

_log = logging.getLogger(__name__)
CRYPTPROTECT_UI_FORBIDDEN = 0x1
_DPAPI_DESCRIPTION = "canopy device key"
_PEM_MARK = b"-----BEGIN"


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


class Dpapi:
    """``CryptProtectData`` / ``CryptUnprotectData`` in CurrentUser scope, never prompting.
    ``crypt32`` / ``local_free`` are seams the tests drive with a fake."""

    def __init__(self, crypt32, local_free):
        self.crypt32, self.local_free = crypt32, local_free

    def _call(self, fn, what: str, data: bytes, *extra) -> bytes:
        buf = ctypes.create_string_buffer(data, len(data))
        blob_in = _DataBlob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        blob_out = _DataBlob()
        if not fn(ctypes.byref(blob_in), *extra, None, None, None, CRYPTPROTECT_UI_FORBIDDEN,
                  ctypes.byref(blob_out)):
            raise OSError(f"{what} failed")
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            self.local_free(blob_out.pbData)

    def protect(self, data: bytes) -> bytes:
        return self._call(self.crypt32.CryptProtectData, "CryptProtectData", data,
                          _DPAPI_DESCRIPTION)

    def unprotect(self, blob: bytes) -> bytes:
        return self._call(self.crypt32.CryptUnprotectData, "CryptUnprotectData", blob, None)


def _dpapi() -> Optional[Dpapi]:
    """DPAPI on Windows; None everywhere else (the file mode is the protection there)."""
    if os.name != "nt":
        return None
    crypt32 = ctypes.WinDLL("crypt32.dll")  # type: ignore[attr-defined]
    kernel32 = ctypes.WinDLL("kernel32.dll")  # type: ignore[attr-defined]
    pblob, vp = ctypes.POINTER(_DataBlob), ctypes.c_void_p
    crypt32.CryptProtectData.argtypes = [pblob, ctypes.c_wchar_p, pblob, vp, vp,
                                         ctypes.c_uint32, pblob]
    crypt32.CryptProtectData.restype = ctypes.c_int
    crypt32.CryptUnprotectData.argtypes = [pblob, ctypes.c_void_p, pblob, vp, vp,
                                           ctypes.c_uint32, pblob]
    crypt32.CryptUnprotectData.restype = ctypes.c_int
    kernel32.LocalFree.argtypes = [vp]
    kernel32.LocalFree.restype = vp
    return Dpapi(crypt32, kernel32.LocalFree)


def _write_private_pem(path: Path, pem: bytes) -> None:
    """A software key's PEM, sealed with DPAPI where there is DPAPI."""
    d = _dpapi()
    _write_private(path, d.protect(pem) if d is not None else pem)


def _read_private_pem(path: Path) -> bytes:
    """The PEM back: a plain one as is (re-sealed in place on Windows, best-effort), a
    DPAPI-sealed one opened as this Windows account."""
    raw = path.read_bytes()
    d = _dpapi()
    if raw.lstrip().startswith(_PEM_MARK):
        if d is not None:
            try:
                _write_private(path, d.protect(raw))
            except Exception as e:  # noqa: BLE001 — still a usable key, just not sealed
                _log.warning("could not seal %s with DPAPI (%s); left as is", path, e)
        return raw
    if d is None:
        raise DeviceKeyError(f"{path} is sealed with Windows DPAPI — only the Windows account "
                             "that made it can open it")
    try:
        return d.unprotect(raw)
    except OSError as e:
        raise DeviceKeyError(f"{path} could not be opened with DPAPI ({e}) — it was sealed by "
                             "another Windows account or machine") from None


# ──────────────────────────────────────────────────────────────────────────────
# encoding
# ──────────────────────────────────────────────────────────────────────────────

def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _compact_json(obj) -> bytes:
    return json.dumps(obj, separators=(",", ":"), sort_keys=False).encode("utf-8")


def jwk_thumbprint(jwk: dict) -> str:
    """RFC 7638 thumbprint of an EC public JWK: SHA-256 over the required members in
    lexicographic order, no whitespace — the `jkt` canopy-web keys device keys by."""
    required = {k: jwk[k] for k in ("crv", "kty", "x", "y")}
    canonical = json.dumps(required, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return b64url(hashlib.sha256(canonical).digest())


def public_jwk_from_point(x: bytes, y: bytes) -> dict:
    return {"kty": "EC", "crv": "P-256", "x": b64url(x), "y": b64url(y)}


# ──────────────────────────────────────────────────────────────────────────────
# the two kinds of key
# ──────────────────────────────────────────────────────────────────────────────

@dataclass
class DeviceKey:
    kind: str
    public_jwk: dict
    _sign: Callable[[bytes], bytes]
    #: aws-iam only: the instance role this box proves it is (no JWK, no signing key).
    role_arn: str = ""

    @property
    def jkt(self) -> str:
        if self.kind == KIND_AWS_IAM:
            # canopy-web keys an aws-iam row by the sha256 of its role ARN. It is the
            # server's answer that is cached; this is only for showing an unregistered one.
            return hashlib.sha256(self.role_arn.encode("utf-8")).hexdigest()
        return jwk_thumbprint(self.public_jwk)

    def sign(self, data: bytes) -> bytes:
        """Raw ES256 signature (r‖s, 64 bytes) over `data`."""
        sig = self._sign(data)
        if len(sig) != 64:
            raise DeviceKeyError(f"{self.kind} key returned a {len(sig)}-byte signature, not 64")
        return sig


def _run_helper(helper: str, *args: str, runner: Runner = subprocess.run
                ) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env[DIR_ENV] = str(key_dir())
    return runner([helper, *args], capture_output=True, text=True, timeout=30, env=env)


def _helper_fail(what: str, p: subprocess.CompletedProcess) -> DeviceKeyError:
    err = ((p.stderr or "").strip().splitlines() or [f"exit {p.returncode}"])[-1][:300]
    return DeviceKeyError(f"canopy-device-key {what} failed: {err}")


def helper_info(helper: str, *, runner: Runner = subprocess.run) -> dict:
    p = _run_helper(helper, "info", runner=runner)
    if p.returncode != 0:
        raise _helper_fail("info", p)
    try:
        return json.loads(p.stdout or "{}")
    except ValueError as e:
        raise DeviceKeyError(f"canopy-device-key info printed no JSON ({e})")


def _se_key(helper: str, runner: Runner) -> DeviceKey:
    p = _run_helper(helper, "public-jwk", runner=runner)
    if p.returncode != 0:
        raise _helper_fail("public-jwk", p)
    try:
        jwk = json.loads(p.stdout)
    except ValueError as e:
        raise DeviceKeyError(f"canopy-device-key public-jwk printed no JSON ({e})")

    def sign(data: bytes) -> bytes:
        s = _run_helper(helper, "sign", b64url(data), runner=runner)
        if s.returncode != 0:
            raise _helper_fail("sign", s)
        return b64url_decode((s.stdout or "").strip())

    return DeviceKey(KIND_SE, {k: jwk[k] for k in ("kty", "crv", "x", "y")}, sign)


def _sw_key(pem: bytes) -> DeviceKey:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    key = serialization.load_pem_private_key(pem, password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or key.curve.name != "secp256r1":
        raise DeviceKeyError(f"{sw_path()} is not a P-256 private key")
    nums = key.public_key().public_numbers()
    jwk = public_jwk_from_point(nums.x.to_bytes(32, "big"), nums.y.to_bytes(32, "big"))

    def sign(data: bytes) -> bytes:
        r, s = decode_dss_signature(key.sign(data, ec.ECDSA(hashes.SHA256())))
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")

    return DeviceKey(KIND_SOFTWARE, jwk, sign)


def _create_software() -> DeviceKey:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    _write_private_pem(sw_path(), pem)
    return _sw_key(pem)


def _read_marker(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _tpm_key(marker: dict) -> DeviceKey:
    from orchestrator import device_key_tpm as tpm
    key = tpm.open_key(str(marker.get("name") or tpm.KEY_NAME))
    return DeviceKey(KIND_TPM, key.public_jwk(), key.sign)


def _aws_key(role_arn: str) -> DeviceKey:
    def no_sign(_data: bytes) -> bytes:
        raise DeviceKeyError("an aws-iam identity signs no JWS — it sends X-Canopy-Aws-Proof")
    return DeviceKey(KIND_AWS_IAM, {}, no_sign, role_arn=role_arn)


def load(*, runner: Runner = subprocess.run,
         which: Callable[[str], Optional[str]] = shutil.which) -> Optional[DeviceKey]:
    """The existing device key, or None when this machine has none. Never creates."""
    if aws_path().is_file():
        arn = str(_read_marker(aws_path()).get("role_arn") or "")
        if not arn:
            raise DeviceKeyError(f"{aws_path()} names no role ARN — re-enroll with "
                                 "`canopy vault device --reenroll`")
        return _aws_key(arn)
    if tpm_path().is_file():
        try:
            return _tpm_key(_read_marker(tpm_path()))
        except Exception as e:  # noqa: BLE001 — name it as a device-key problem
            raise DeviceKeyError(f"the TPM key named in {tpm_path()} could not be opened ({e})")
    if se_path().is_file():
        helper = helper_path(which)
        if not helper:
            raise DeviceKeyError(
                f"{se_path()} is a Secure Enclave key but canopy-device-key is not installed "
                f"— {REBUILD_HELPER}")
        return _se_key(helper, runner)
    if sw_path().is_file():
        return _sw_key(_read_private_pem(sw_path()))
    return None


def _create_tpm() -> DeviceKey:
    from orchestrator import device_key_tpm as tpm
    key = tpm.create_key(tpm.KEY_NAME)
    _write_private(tpm_path(), json.dumps({"provider": tpm.PROVIDER, "name": tpm.KEY_NAME},
                                          indent=1).encode("utf-8"))
    return DeviceKey(KIND_TPM, key.public_jwk(), key.sign)


def _create_aws() -> DeviceKey:
    from orchestrator import device_key_aws as aws
    creds = aws.instance_credentials()
    if creds is None:
        raise DeviceKeyError("no EC2 instance role here (the instance metadata service did not "
                             "answer with role credentials) — aws-iam is for cloud runners")
    try:
        arn = aws.caller_role_arn(creds)
    except aws.AwsProofError as e:
        raise DeviceKeyError(f"could not learn this box's role ARN from STS ({e})")
    _write_private(aws_path(), json.dumps({"role_arn": arn}, indent=1).encode("utf-8"))
    return _aws_key(arn)


def _tpm_available() -> bool:
    try:
        from orchestrator import device_key_tpm as tpm
        return tpm.available()
    except Exception:  # noqa: BLE001 — no TPM is the common answer, not an error
        return False


def _on_ec2() -> bool:
    try:
        from orchestrator import device_key_aws as aws
        return aws.instance_credentials() is not None
    except Exception:  # noqa: BLE001
        return False


def ensure(*, allow_software: Optional[bool] = None, kind: Optional[str] = None,
           runner: Runner = subprocess.run,
           which: Callable[[str], Optional[str]] = shutil.which,
           system: Callable[[], str] = platform.system,
           tpm_available: Callable[[], bool] = _tpm_available,
           on_ec2: Callable[[], bool] = _on_ec2) -> tuple[DeviceKey, bool]:
    """(the device key, whether it was created now). Idempotent.

    `kind` asks for one kind and fails loudly when this machine cannot make it. Without
    it the strongest kind this machine has is used:

    * a Mac: the Secure Enclave whenever the helper says it is available. A Mac WITHOUT
      the helper is an error, not a silent software key: a software key made there would
      later sit beside the enclave key the installer meant to make;
    * Windows: the TPM (Microsoft Platform Crypto Provider), else software;
    * an EC2 box with an instance role: aws-iam, else software.

    `allow_software` forces the software kind (or, False, forbids it); the default allows
    it only where there is nothing stronger to prefer. An existing key always wins — a
    different kind needs `--reenroll`."""
    if kind is None and allow_software is None:
        kind = os.environ.get(KIND_ENV, "").strip() or None
    if kind is not None and kind not in KINDS:
        raise DeviceKeyError(f"unknown device key kind {kind!r} (one of {', '.join(KINDS)})")
    if allow_software is True and kind is None:
        kind = KIND_SOFTWARE
    existing = load(runner=runner, which=which)
    if existing is not None:
        if kind is not None and existing.kind != kind:
            raise DeviceKeyError(f"this machine already has a {existing.kind} device key — "
                                 f"`canopy vault device --reenroll --kind {kind}` replaces it")
        return existing, False
    os_name = system()
    if kind == KIND_SOFTWARE:
        return _create_software(), True
    if kind == KIND_TPM or (kind is None and os_name == "Windows"):
        if tpm_available():
            return _create_tpm(), True
        if kind == KIND_TPM:
            raise DeviceKeyError("no TPM here: the Microsoft Platform Crypto Provider is not "
                                 "available (no TPM 2.0, or not Windows)")
    if kind == KIND_AWS_IAM or (kind is None and os_name == "Linux"):
        if kind == KIND_AWS_IAM or on_ec2():
            return _create_aws(), True
    if kind == KIND_SE or (kind is None and os_name == "Darwin"):
        helper = helper_path(which) if os_name == "Darwin" else None
        if helper:
            info = helper_info(helper, runner=runner)
            if info.get("secure_enclave_available"):
                _ensure_dir()
                p = _run_helper(helper, "create", runner=runner)
                if p.returncode != 0:
                    raise _helper_fail("create", p)
                return _se_key(helper, runner), True
        if kind == KIND_SE:
            raise DeviceKeyError("no Secure Enclave key could be made here (not a Mac with "
                                 "the canopy-device-key helper and an enclave)")
        if not helper and allow_software is None:
            raise DeviceKeyError(
                "this Mac has no canopy-device-key helper to make a Secure Enclave key — "
                f"{REBUILD_HELPER}, or pass --software to register a software key instead")
    if allow_software is False:
        raise DeviceKeyError("no hardware-bound key could be made here and software keys "
                             "were not allowed")
    return _create_software(), True


# ──────────────────────────────────────────────────────────────────────────────
# the ECDH key (zero-knowledge vault)
# ──────────────────────────────────────────────────────────────────────────────

class EcdhUnsupported(DeviceKeyError):
    """This machine's key backend cannot make an ECDH key (e.g. a helper built before
    ECDH support) — enrollment proceeds without one."""


@dataclass
class EcdhKey:
    kind: str
    public_jwk: dict
    _derive: Callable[[bytes], bytes]
    #: Why this key is not on the hardware the signing key is on (e.g. a TPM that would
    #: not make one), "" when it is. Enrollment records it as `ecdh_note`.
    note: str = ""
    #: ES256 by this key, raw r‖s: only a software key can (connections v3: a machine with no
    #: RSA key yet signs what it writes with its P-256 key). None for hardware, KMS, the broker.
    _sign: Optional[Callable[[bytes], bytes]] = None

    @property
    def can_sign(self) -> bool:
        return self._sign is not None

    def sign(self, data: bytes) -> bytes:
        """Raw ES256 signature (r‖s, 64 bytes) over ``data`` by this ECDH key."""
        if self._sign is None:
            raise DeviceKeyError(f"this machine's {self.kind} ECDH key cannot sign")
        sig = self._sign(data)
        if len(sig) != 64:
            raise DeviceKeyError(f"{self.kind} ECDH key returned a {len(sig)}-byte signature, not 64")
        return sig

    @property
    def jkt(self) -> str:
        """RFC 7638 thumbprint of the ECDH public JWK — the `ecdh_jkt` a device wrap's
        HKDF info binds."""
        return jwk_thumbprint(self.public_jwk)

    @property
    def kid(self) -> str:
        """The registry's name for this key (zk-v3): for an EC key, its jkt."""
        return self.jkt

    @property
    def point(self) -> bytes:
        return b"\x04" + b64url_decode(self.public_jwk["x"]) + b64url_decode(self.public_jwk["y"])

    def derive(self, peer_point: bytes) -> bytes:
        """Z: the 32-byte big-endian x-coordinate of ECDH(this key, peer)."""
        z = self._derive(peer_point)
        if len(z) != 32:
            raise DeviceKeyError(f"{self.kind} ECDH key returned a {len(z)}-byte secret, not 32")
        return z


def _ecdh_kind_for(signing_kind: str) -> str:
    """The ECDH backend for a signing key's kind: the same hardware where there is
    some; aws-iam has no key of its own, so its ECDH key is a software PEM."""
    return signing_kind if signing_kind in (KIND_SE, KIND_TPM) else KIND_SOFTWARE


def _sw_ecdh_key(pem: bytes) -> EcdhKey:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = serialization.load_pem_private_key(pem, password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or key.curve.name != "secp256r1":
        raise DeviceKeyError(f"{ecdh_pem_path()} is not a P-256 private key")
    nums = key.public_key().public_numbers()
    jwk = public_jwk_from_point(nums.x.to_bytes(32, "big"), nums.y.to_bytes(32, "big"))

    def derive(peer_point: bytes) -> bytes:
        peer = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), peer_point)
        return key.exchange(ec.ECDH(), peer)

    def sign(data: bytes) -> bytes:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

        r, s = decode_dss_signature(key.sign(data, ec.ECDSA(hashes.SHA256())))
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")

    return EcdhKey(KIND_SOFTWARE, jwk, derive, _sign=sign)


def _se_ecdh_key(helper: str, runner: Runner) -> EcdhKey:
    p = _run_helper(helper, "ecdh-public-jwk", runner=runner)
    if p.returncode == 2:
        raise EcdhUnsupported(ECDH_HELPER_TOO_OLD)
    if p.returncode != 0:
        raise _helper_fail("ecdh-public-jwk", p)
    try:
        jwk = json.loads(p.stdout)
    except ValueError as e:
        raise DeviceKeyError(f"canopy-device-key ecdh-public-jwk printed no JSON ({e})")

    def derive(peer_point: bytes) -> bytes:
        d = _run_helper(helper, "ecdh-derive", b64url(peer_point), runner=runner)
        if d.returncode != 0:
            raise _helper_fail("ecdh-derive", d)
        return b64url_decode((d.stdout or "").strip())

    return EcdhKey(KIND_SE, {k: jwk[k] for k in ("kty", "crv", "x", "y")}, derive)


def _tpm_ecdh_key(marker: dict) -> EcdhKey:
    from orchestrator import device_key_tpm as tpm
    key = tpm.open_ecdh_key(str(marker.get("name") or tpm.ECDH_KEY_NAME))
    return EcdhKey(KIND_TPM, key.public_jwk(), key.derive)


def _kms_ecdh_key(kkey, opener=None) -> EcdhKey:
    """An ECDH key whose private half is in AWS KMS (`device_key_kms`)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from orchestrator import device_key_kms as kms

    pub = serialization.load_der_public_key(kkey.public_der)
    if not isinstance(pub, ec.EllipticCurvePublicKey) or pub.curve.name != "secp256r1":
        raise DeviceKeyError(f"KMS key {kkey.key_arn} is not a P-256 key")
    nums = pub.public_numbers()
    jwk = public_jwk_from_point(nums.x.to_bytes(32, "big"), nums.y.to_bytes(32, "big"))
    kw = {"opener": opener} if opener is not None else {}

    def derive(peer_point: bytes) -> bytes:
        peer = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), peer_point)
        der = peer.public_bytes(serialization.Encoding.DER,
                                serialization.PublicFormat.SubjectPublicKeyInfo)
        try:
            return kms.derive(kkey, der, **kw)
        except kms.KmsError as e:
            raise DeviceKeyError(f"the KMS ECDH key could not derive ({e})") from None

    return EcdhKey(KIND_AWS_KMS, jwk, derive)


def _load_kms_marker(opener=None) -> EcdhKey:
    from orchestrator import device_key_kms as kms

    # The marker carries the PUBLIC key too, so loading costs no KMS call — only a
    # derive does (one per resolve of a zero-knowledge agent).
    try:
        kkey = kms.from_marker(_read_marker(kms_ecdh_path()))
    except (KeyError, ValueError) as e:
        raise DeviceKeyError(f"{kms_ecdh_path()} is not a KMS key marker ({e})") from None
    return _kms_ecdh_key(kkey, opener)


def ecdh_broker_path() -> str:
    """``$CANOPY_ECDH_BROKER`` — the unit's ECDH broker socket — or ""."""
    return os.environ.get(ECDH_BROKER_ENV, "").strip()


def _broker_call(sock_path: str, request: dict, *, timeout: float = 10.0) -> dict:
    """One request to the ECDH broker: a JSON line out, a JSON line back."""
    import socket as _socket
    s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(sock_path)
        s.sendall(json.dumps(request, separators=(",", ":")).encode("utf-8") + b"\n")
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
            if len(buf) > 1 << 20:
                raise DeviceKeyError("the ECDH broker's answer is too long")
    except OSError as e:
        raise DeviceKeyError(f"the ECDH broker at {sock_path} did not answer "
                             f"({e.strerror or e})") from None
    finally:
        s.close()
    line = buf.split(b"\n", 1)[0].strip()
    try:
        body = json.loads(line)
    except ValueError:
        raise DeviceKeyError(f"the ECDH broker at {sock_path} answered no JSON") from None
    if not isinstance(body, dict):
        raise DeviceKeyError(f"the ECDH broker at {sock_path} answered no JSON object")
    if body.get("error"):
        raise DeviceKeyError(f"the ECDH broker refused: {str(body['error'])[:300]}")
    return body


def _b64_any(text: str) -> bytes:
    """Standard or url-safe base64, padded or not."""
    t = (text or "").strip().replace("-", "+").replace("_", "/")
    return base64.b64decode(t + "=" * (-len(t) % 4), validate=True)


def _broker_ecdh_key(sock_path: str) -> EcdhKey:
    """The unit's ECDH key behind the broker: the public half asked once, every derive a
    call. Nothing is cached on disk."""
    jwk = _broker_call(sock_path, {"op": "public_key"}).get("jwk")
    if not (isinstance(jwk, dict) and jwk.get("kty") == "EC" and jwk.get("crv") == "P-256"
            and jwk.get("x") and jwk.get("y")):
        raise DeviceKeyError(f"the ECDH broker at {sock_path} returned no P-256 public JWK")
    pub = {k: jwk[k] for k in ("kty", "crv", "x", "y")}

    def derive(peer_point: bytes) -> bytes:
        if len(peer_point) != 65 or peer_point[:1] != b"\x04":
            raise DeviceKeyError("not an uncompressed P-256 point")
        peer = public_jwk_from_point(peer_point[1:33], peer_point[33:])
        body = _broker_call(sock_path, {"op": "derive", "peer_jwk": peer})
        try:
            return _b64_any(str(body.get("secret_b64") or ""))
        except (ValueError, TypeError):
            raise DeviceKeyError("the ECDH broker's secret_b64 is not base64") from None

    return EcdhKey(KIND_KMS_BROKER, pub, derive)


def load_ecdh(*, runner: Runner = subprocess.run,
              which: Callable[[str], Optional[str]] = shutil.which,
              kms_opener=None) -> Optional[EcdhKey]:
    """This machine's ECDH key, or None when it has none. Never creates.

    ``$CANOPY_ECDH_BROKER`` set → the broker's key, and nothing on disk is consulted."""
    if ecdh_broker_path():
        return _broker_ecdh_key(ecdh_broker_path())
    if kms_ecdh_path().is_file():
        return _load_kms_marker(kms_opener)
    if tpm_ecdh_path().is_file():
        try:
            return _tpm_ecdh_key(_read_marker(tpm_ecdh_path()))
        except Exception as e:  # noqa: BLE001 — name it as a device-key problem
            raise DeviceKeyError(f"the TPM ECDH key named in {tpm_ecdh_path()} could not be "
                                 f"opened ({e})")
    if se_ecdh_path().is_file():
        helper = helper_path(which)
        if not helper:
            raise DeviceKeyError(
                f"{se_ecdh_path()} is a Secure Enclave key but canopy-device-key is not "
                f"installed — {REBUILD_HELPER}")
        return _se_ecdh_key(helper, runner)
    if ecdh_pem_path().is_file():
        return _sw_ecdh_key(_read_private_pem(ecdh_pem_path()))
    return None


def _adopt_kms(opener=None) -> Optional[EcdhKey]:
    """Switch this box to its KMS ECDH key if it has one: write the marker, delete any
    software PEM. None (changing nothing) when there is no usable KMS key."""
    from orchestrator import device_key_kms as kms

    try:
        kkey = kms.find(**({"opener": opener} if opener is not None else {}))
        key = _kms_ecdh_key(kkey, opener)
    except (kms.KmsError, DeviceKeyError):
        return None
    _ensure_dir()
    _write_private(kms_ecdh_path(), json.dumps(kms.marker(kkey), indent=1).encode("utf-8"))
    if ecdh_pem_path().exists():
        ecdh_pem_path().unlink()
    return key


def ensure_ecdh(signing_kind: str, *, runner: Runner = subprocess.run,
                which: Callable[[str], Optional[str]] = shutil.which,
                tpm_lib=None, kms_opener=None) -> tuple[EcdhKey, bool]:
    """(this machine's ECDH key, whether it was created now), on the backend that matches
    the signing key's kind. Idempotent. Raises EcdhUnsupported where the backend cannot
    make one (the caller enrolls without it).

    An aws-iam box whose stack gives it a KMS key (`device_key_kms`) uses that, and an
    existing software PEM is MIGRATED to it — the PEM is deleted, and the caller's next
    enrollment posts the new public key, which sends the device key back to `pending`
    until a person approves (and re-grants) it. Without a KMS key, it is the PEM as
    before."""
    if ecdh_broker_path():
        # A unit's ECDH key is the broker's: never a PEM here, never a KMS adoption.
        return _broker_ecdh_key(ecdh_broker_path()), False
    existing = load_ecdh(runner=runner, which=which, kms_opener=kms_opener)
    if signing_kind == KIND_AWS_IAM and (existing is None or existing.kind == KIND_SOFTWARE):
        moved = _adopt_kms(kms_opener)
        if moved is not None:
            return moved, True
    if existing is not None:
        return existing, False
    kind = _ecdh_kind_for(signing_kind)
    if kind == KIND_SE:
        helper = helper_path(which)
        if not helper:
            raise EcdhUnsupported("no canopy-device-key helper for a Secure Enclave ECDH key")
        _ensure_dir()
        p = _run_helper(helper, "ecdh-create", runner=runner)
        if p.returncode == 2:
            raise EcdhUnsupported(ECDH_HELPER_TOO_OLD)
        if p.returncode != 0:
            raise _helper_fail("ecdh-create", p)
        return _se_ecdh_key(helper, runner), True
    note = ""
    if kind == KIND_TPM:
        from orchestrator import device_key_tpm as tpm
        try:
            key = tpm.create_ecdh_key(tpm.ECDH_KEY_NAME, tpm_lib)
            jwk = key.public_jwk()
        except Exception as e:  # noqa: BLE001 — a TPM that will not make one
            # Fall back to a software PEM, as aws-iam does. Raising here would enroll
            # the TPM signing key with NO ECDH key: the device would be approved and signed in,
            # but no vault key could ever be wrapped to it, and "Grant pending" would list
            # nothing to grant.
            note = f"the TPM would not make an ECDH key ({str(e)[:200]}); using a software key"
        else:
            _write_private(tpm_ecdh_path(), json.dumps({"provider": tpm.PROVIDER,
                                                        "name": tpm.ECDH_KEY_NAME},
                                                       indent=1).encode("utf-8"))
            return EcdhKey(KIND_TPM, jwk, key.derive), True
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    _write_private_pem(ecdh_pem_path(), pem)
    made = _sw_ecdh_key(pem)
    made.note = note
    return made, True


# ──────────────────────────────────────────────────────────────────────────────
# the RSA-4096 key (zk-v3, crypto agility)
# ──────────────────────────────────────────────────────────────────────────────
# Every stored wrap and sealed entry ends up RSA-4096, for every machine (canopy-web
# docs/design/crypto-agility.md § Hardware-bound machines): a P-256 wrap in canopy-web's
# database is what a P-256 break would open. So each machine holds an RSA-4096 key beside
# its ECDH key, kept where its ECDH key's protection allows:
#
# * software / aws-iam without KMS — ``rsa.pem``, 0600 (DPAPI-sealed on Windows), as ``ecdh.pem``;
# * Secure Enclave / TPM — the RSA PKCS#8 is SEALED at rest by the hardware ECDH key
#   (``rsa-sealed.json``): a local ECIES — an ephemeral P-256 key, ECDH with the hardware
#   key, HKDF-SHA256, AES-256-GCM. Opening asks the hardware key for that ECDH, so a stolen
#   disk still needs the Enclave / TPM; the ciphertext never leaves the machine;
# * an EC2 box whose ECDH key is in KMS — a KMS ``RSA_4096`` key (``kms-rsa.json``) its stack
#   makes; never a key on disk there. A unit behind the broker: the broker's, if it serves one.
#
# :func:`ensure_rsa` makes it (idempotent); :func:`enroll` registers it beside the ECDH
# key (``rsa_public_jwk`` + ``rsa_store``), where it waits for one person's approval.
# A wrap or sealed entry of alg ``rsa-oaep-4096`` is opened by :meth:`RsaKey.decrypt`:
# RSAES-OAEP (SHA-256, MGF1-SHA-256, empty label) of its 512-byte ``wk``.

#: Where the RSA key lives, as canopy-web's ``rsa_store`` names it.
RSA_STORE_SOFTWARE = "software"
RSA_STORE_DPAPI = "dpapi"
RSA_STORE_SE = "secure-enclave-sealed"
RSA_STORE_TPM = "tpm-sealed"
RSA_STORE_KMS = "aws-kms"
RSA_STORE_BROKER = "kms-broker"
#: The hardware-sealed key's file format, and the HKDF/AES-GCM context of its local ECIES.
RSA_SEAL_FORMAT = "canopy-device/rsa-seal/v1"

NO_RSA_KEY = ("this machine holds no RSA-4096 key yet, so it cannot open an rsa-oaep-4096 wrap "
              "or sealed entry — `canopy vault device --add-rsa` makes and registers one (a "
              "runner does it by itself), then a person approves it in canopy-web")


class RsaUnavailable(DeviceKeyError):
    """This machine's key store cannot hold an RSA key yet (a KMS box whose stack has made
    no RSA_4096 key, a broker that serves none): enrollment proceeds without one."""


@dataclass
class RsaKey:
    kind: str
    public_jwk: dict
    _decrypt: Callable[[bytes], bytes]
    #: Where the private key lives (canopy-web's ``rsa_store``).
    store: str = ""
    #: RSASSA-PSS (SHA-256, MGF1-SHA-256, salt 32: zk-v3's ``rsa-pss-4096``) by this key, for
    #: what a connections v3 write signs. A key held in memory can; a KMS ``ENCRYPT_DECRYPT`` key
    #: and the broker's cannot (None).
    _sign: Optional[Callable[[bytes], bytes]] = None

    @property
    def can_sign(self) -> bool:
        return self._sign is not None

    def sign(self, data: bytes) -> bytes:
        """The 512-byte ``rsa-pss-4096`` signature over ``data``."""
        if self._sign is None:
            raise DeviceKeyError(f"this machine's RSA key ({self.store or self.kind}) decrypts only and "
                                 "cannot sign")
        sig = self._sign(data)
        if len(sig) != 512:
            raise DeviceKeyError(f"{self.kind} RSA key returned a {len(sig)}-byte signature, not 512")
        return sig

    @property
    def kid(self) -> str:
        """RFC 7638 thumbprint of ``{e, kty, n}`` — the target a device's v3 entries name."""
        canon = {"e": self.public_jwk["e"], "kty": "RSA", "n": self.public_jwk["n"]}
        return b64url(hashlib.sha256(_compact_json(canon)).digest())

    def decrypt(self, wk: bytes) -> bytes:
        """The 32-byte secret OAEP-wrapped in ``wk`` (512 bytes). The private key never
        leaves its store."""
        if len(wk) != 512:
            raise DeviceKeyError(f"an rsa-oaep-4096 wk is 512 bytes, not {len(wk)}")
        s = self._decrypt(wk)
        if len(s) != 32:
            raise DeviceKeyError(f"{self.kind} RSA key unwrapped {len(s)} bytes, not the 32-byte secret")
        return s


def _rsa_public_jwk(pub) -> dict:
    """Public JWK of an RSA-4096 / e=65537 key; DeviceKeyError for any other key."""
    from cryptography.hazmat.primitives.asymmetric import rsa

    if not isinstance(pub, rsa.RSAPublicKey) or pub.key_size != 4096 or pub.public_numbers().e != 65537:
        raise DeviceKeyError("not an RSA-4096 (e = 65537) key")
    nums = pub.public_numbers()
    return {"kty": "RSA", "n": b64url(nums.n.to_bytes(512, "big")), "e": b64url(nums.e.to_bytes(3, "big"))}


def _oaep():
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    return padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)


def _rsa_private_from_der(der: bytes, where: str):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = serialization.load_der_private_key(der, password=None)
    if not isinstance(key, rsa.RSAPrivateKey):
        raise DeviceKeyError(f"{where} is not an RSA private key")
    return key


def _decrypt_with(key) -> Callable[[bytes], bytes]:
    def decrypt(wk: bytes) -> bytes:
        try:
            return key.decrypt(wk, _oaep())
        except ValueError:
            raise DeviceKeyError("the RSA key could not unwrap it (not wrapped to this key, or "
                                 "altered)") from None
    return decrypt


def _pss_sign_with(key) -> Callable[[bytes], bytes]:
    def sign(data: bytes) -> bytes:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding

        return key.sign(data, padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32), hashes.SHA256())
    return sign


def _sw_rsa_key(pem: bytes) -> RsaKey:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = serialization.load_pem_private_key(pem, password=None)
    if not isinstance(key, rsa.RSAPrivateKey):
        raise DeviceKeyError(f"{rsa_pem_path()} is not an RSA private key")
    try:
        jwk = _rsa_public_jwk(key.public_key())
    except DeviceKeyError:
        raise DeviceKeyError(f"{rsa_pem_path()} is not an RSA-4096 (e = 65537) key") from None
    store = RSA_STORE_DPAPI if _dpapi() is not None else RSA_STORE_SOFTWARE
    return RsaKey(KIND_SOFTWARE, jwk, _decrypt_with(key), store, _sign=_pss_sign_with(key))


def _kms_rsa_key(kkey, opener=None) -> RsaKey:
    """An RSA key whose private half is in AWS KMS: every unwrap is one ``kms:Decrypt``."""
    from cryptography.hazmat.primitives import serialization
    from orchestrator import device_key_kms as kms

    try:
        jwk = _rsa_public_jwk(serialization.load_der_public_key(kkey.public_der))
    except (DeviceKeyError, ValueError):
        raise DeviceKeyError(f"KMS key {kkey.key_arn} is not an RSA-4096 key") from None
    kw = {"opener": opener} if opener is not None else {}

    def decrypt(wk: bytes) -> bytes:
        try:
            return kms.decrypt(kkey, wk, **kw)
        except kms.KmsError as e:
            raise DeviceKeyError(f"the KMS RSA key could not unwrap ({e})") from None

    return RsaKey(KIND_AWS_KMS, jwk, decrypt, RSA_STORE_KMS)


# --- an RSA key sealed at rest by the hardware ECDH key (Secure Enclave / TPM) ------------
# File ``rsa-sealed.json`` (0600):
#   {"format": RSA_SEAL_FORMAT, "store", "ecdh_kid", "public_jwk", "epk", "n", "ct"}
#   epk  = b64u(an ephemeral P-256 point E, 65 bytes)
#   Z    = ECDH(E, the hardware ECDH key)            — opening: the hardware computes it
#   KEK  = HKDF-SHA256(Z, salt = E || Q_hw, info)
#   info = "canopy-device/rsa-seal/v1|<ecdh_kid>|<rsa_kid>"
#   ct   = AES-256-GCM(KEK, n, PKCS#8 DER of the RSA key, aad = info)
# Nothing here is ever sent: it is the machine's own storage format.

def _rsa_seal_info(ecdh_kid: str, rsa_kid: str) -> str:
    return f"{RSA_SEAL_FORMAT}|{ecdh_kid}|{rsa_kid}"


def _hkdf(ikm: bytes, salt: bytes, info: str) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=info.encode("utf-8")).derive(ikm)


def seal_rsa_to_hardware(pkcs8_der: bytes, rsa_jwk: dict, ecdh: "EcdhKey", store: str) -> dict:
    """The sealed-file body for an RSA key, sealed by ``ecdh`` (the hardware key's
    public half is all sealing needs; opening needs the hardware)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    e = ec.generate_private_key(ec.SECP256R1())
    epk = e.public_key().public_bytes(serialization.Encoding.X962,
                                      serialization.PublicFormat.UncompressedPoint)
    q = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ecdh.point)
    info = _rsa_seal_info(ecdh.kid, RsaKey(store, rsa_jwk, lambda _wk: b"").kid)
    kek = _hkdf(e.exchange(ec.ECDH(), q), epk + ecdh.point, info)
    nonce = os.urandom(12)
    ct = AESGCM(kek).encrypt(nonce, pkcs8_der, info.encode("utf-8"))
    return {"format": RSA_SEAL_FORMAT, "store": store, "ecdh_kid": ecdh.kid,
            "public_jwk": rsa_jwk, "epk": b64url(epk), "n": b64url(nonce), "ct": b64url(ct)}


def open_rsa_from_hardware(body: dict, ecdh: "EcdhKey"):
    """The RSA private key back from its sealed file — one ECDH by the hardware key."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if body.get("format") != RSA_SEAL_FORMAT:
        raise DeviceKeyError(f"{rsa_sealed_path()} is not a sealed RSA key this canopy reads")
    if body.get("ecdh_kid") != ecdh.kid:
        raise DeviceKeyError(f"{rsa_sealed_path()} is sealed by another ECDH key than this "
                             "machine's — `canopy vault device --add-rsa` makes a new one")
    jwk = body.get("public_jwk") or {}
    rsa_kid = RsaKey("", jwk, lambda _wk: b"").kid
    info = _rsa_seal_info(ecdh.kid, rsa_kid)
    epk = b64url_decode(str(body.get("epk") or ""))
    try:
        kek = _hkdf(ecdh.derive(epk), epk + ecdh.point, info)
        der = AESGCM(kek).decrypt(b64url_decode(str(body.get("n") or "")),
                                  b64url_decode(str(body.get("ct") or "")), info.encode("utf-8"))
    except InvalidTag:
        raise DeviceKeyError(f"{rsa_sealed_path()} did not open with this machine's "
                             f"{ecdh.kind} key (altered, or sealed by another)") from None
    key = _rsa_private_from_der(der, str(rsa_sealed_path()))
    if _rsa_public_jwk(key.public_key()) != {k: jwk.get(k) for k in ("kty", "n", "e")}:
        raise DeviceKeyError(f"{rsa_sealed_path()} holds another key than it names")
    return key


def _sealed_rsa_key(body: dict, ecdh_loader: Callable[[], Optional["EcdhKey"]]) -> RsaKey:
    """The hardware-sealed RSA key: its public half from the file; the private half is
    unsealed (one hardware ECDH) on the first decrypt, then kept for this process."""
    jwk = body.get("public_jwk")
    try:
        jwk = _rsa_public_jwk(_rsa_public_from_jwk(jwk))
    except (DeviceKeyError, ValueError, TypeError, KeyError):
        raise DeviceKeyError(f"{rsa_sealed_path()} names no RSA-4096 public key") from None
    store = str(body.get("store") or "")
    opened: list = []

    def private():
        if not opened:
            ecdh = ecdh_loader()
            if ecdh is None:
                raise DeviceKeyError(f"{rsa_sealed_path()} is sealed by this machine's hardware "
                                     "ECDH key, which is not here")
            opened.append(open_rsa_from_hardware(body, ecdh))
        return opened[0]

    def decrypt(wk: bytes) -> bytes:
        return _decrypt_with(private())(wk)

    def sign(data: bytes) -> bytes:
        return _pss_sign_with(private())(data)

    return RsaKey(store, jwk, decrypt, store, _sign=sign)


def _rsa_public_from_jwk(jwk: dict):
    from cryptography.hazmat.primitives.asymmetric import rsa

    n = int.from_bytes(b64url_decode(str(jwk["n"])), "big")
    e = int.from_bytes(b64url_decode(str(jwk["e"])), "big")
    return rsa.RSAPublicNumbers(e, n).public_key()


# --- a unit behind the broker ------------------------------------------------------------
# The broker may also hold the unit's KMS RSA key:
#   {"op": "rsa_public_key"}                    → {"jwk": {"kty": "RSA", "n", "e"}}
#   {"op": "decrypt", "ciphertext_b64": "…"}   → {"plaintext_b64": "<the 32-byte secret>"}
# A broker that serves none answers an error, and the unit has no RSA key.

def _broker_rsa_key(sock_path: str) -> RsaKey:
    jwk = _broker_call(sock_path, {"op": "rsa_public_key"}).get("jwk")
    try:
        pub = _rsa_public_jwk(_rsa_public_from_jwk(jwk))
    except (DeviceKeyError, ValueError, TypeError, KeyError):
        raise DeviceKeyError(f"the broker at {sock_path} returned no RSA-4096 public JWK") from None

    def decrypt(wk: bytes) -> bytes:
        body = _broker_call(sock_path, {"op": "decrypt",
                                        "ciphertext_b64": base64.b64encode(wk).decode("ascii")})
        try:
            return _b64_any(str(body.get("plaintext_b64") or ""))
        except (ValueError, TypeError):
            raise DeviceKeyError("the broker's plaintext_b64 is not base64") from None

    return RsaKey(KIND_KMS_BROKER, pub, decrypt, RSA_STORE_BROKER)


def load_rsa(*, kms_opener=None, ecdh_loader: Optional[Callable[[], Optional["EcdhKey"]]] = None
             ) -> Optional[RsaKey]:
    """This machine's RSA-4096 key, or None when it has none. Never creates. A unit
    behind the broker: the broker's RSA key, or None when the broker serves none."""
    if ecdh_broker_path():
        try:
            return _broker_rsa_key(ecdh_broker_path())
        except DeviceKeyError:
            return None
    if kms_rsa_path().is_file():
        from orchestrator import device_key_kms as kms
        try:
            kkey = kms.from_marker(_read_marker(kms_rsa_path()))
        except (KeyError, ValueError) as e:
            raise DeviceKeyError(f"{kms_rsa_path()} is not a KMS key marker ({e})") from None
        return _kms_rsa_key(kkey, kms_opener)
    if rsa_sealed_path().is_file():
        return _sealed_rsa_key(_read_marker(rsa_sealed_path()), ecdh_loader or load_ecdh)
    if rsa_pem_path().is_file():
        return _sw_rsa_key(_read_private_pem(rsa_pem_path()))
    return None


def rsa_store_for(ecdh_kind: str) -> str:
    """Where a machine whose ECDH key is of ``ecdh_kind`` keeps its RSA key."""
    if ecdh_kind == KIND_SE:
        return RSA_STORE_SE
    if ecdh_kind == KIND_TPM:
        return RSA_STORE_TPM
    if ecdh_kind == KIND_AWS_KMS:
        return RSA_STORE_KMS
    if ecdh_kind == KIND_KMS_BROKER:
        return RSA_STORE_BROKER
    return RSA_STORE_DPAPI if _dpapi() is not None else RSA_STORE_SOFTWARE


def _generate_rsa():
    """A fresh RSA-4096 key (e = 65537). Its own function so tests can hand in a fixed one:
    generating 4096-bit keys costs a second or more each."""
    from cryptography.hazmat.primitives.asymmetric import rsa

    return rsa.generate_private_key(public_exponent=65537, key_size=4096)


def _write_new(path: Path, data: bytes) -> bool:
    """Write ``path`` only if it does not exist yet (two processes making the key at once:
    the first one's stays). True when this call wrote it."""
    _ensure_dir()
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    try:
        if hasattr(os, "fchmod") and os.name != "nt":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        try:
            os.link(tmp, path)
        except FileExistsError:
            return False
        except OSError:                       # no hard links here: a best-effort check
            if path.exists():
                return False
            os.replace(tmp, path)
            return True
        return True
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _adopt_kms_rsa(opener=None) -> Optional[RsaKey]:
    """This EC2 box's KMS RSA_4096 key, pinned in ``kms-rsa.json``; None when its stack has
    made none."""
    from orchestrator import device_key_kms as kms

    try:
        kkey = kms.find_rsa(**({"opener": opener} if opener is not None else {}))
        key = _kms_rsa_key(kkey, opener)
    except (kms.KmsError, DeviceKeyError):
        return None
    _write_private(kms_rsa_path(), json.dumps(kms.marker(kkey), indent=1).encode("utf-8"))
    return key


def ensure_rsa(ecdh: Optional["EcdhKey"], *, kms_opener=None) -> tuple[RsaKey, bool]:
    """(this machine's RSA-4096 key, whether it was made now), kept where ``ecdh``'s kind
    says (:func:`rsa_store_for`). Idempotent: an existing key is returned as is.

    Raises :class:`RsaUnavailable` where none can be made here: a KMS box whose stack
    has made no RSA key (its private keys never touch the disk, so it does not fall back
    to a file), or a broker that serves none. The caller enrolls without one."""
    ecdh_kind = ecdh.kind if ecdh is not None else KIND_SOFTWARE
    if ecdh_kind == KIND_KMS_BROKER or ecdh_broker_path():
        key = load_rsa()
        if key is None:
            raise RsaUnavailable("the ECDH broker serves no RSA key for this unit yet")
        return key, False
    existing = load_rsa(kms_opener=kms_opener, ecdh_loader=lambda: ecdh)
    if existing is not None:
        return existing, False
    if ecdh_kind == KIND_AWS_KMS:
        moved = _adopt_kms_rsa(kms_opener)
        if moved is None:
            raise RsaUnavailable("this box's KMS stack has no RSA_4096 key yet (its "
                                 "CloudFormation makes it); its keys never go on disk")
        return moved, True
    from cryptography.hazmat.primitives import serialization

    priv = _generate_rsa()
    jwk = _rsa_public_jwk(priv.public_key())
    if ecdh_kind in (KIND_SE, KIND_TPM) and ecdh is not None:
        der = priv.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                                 serialization.NoEncryption())
        body = seal_rsa_to_hardware(der, jwk, ecdh, rsa_store_for(ecdh_kind))
        der = b""  # noqa: F841 — drop our only plain copy
        made = _write_new(rsa_sealed_path(), json.dumps(body, indent=1).encode("utf-8"))
    else:
        pem = priv.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                 serialization.NoEncryption())
        d = _dpapi()
        made = _write_new(rsa_pem_path(), d.protect(pem) if d is not None else pem)
    key = load_rsa(kms_opener=kms_opener, ecdh_loader=lambda: ecdh)
    if key is None:
        raise DeviceKeyError("the RSA key just made could not be read back")
    return key, made


def rsa_unavailable(ecdh_kind: str = "") -> str:
    """Why an rsa-oaep-4096 envelope cannot be opened here: there is no RSA key yet."""
    if ecdh_kind == KIND_KMS_BROKER:
        return ("this unit's key is behind the ECDH broker, which serves no RSA key for it yet: "
                "it cannot open an rsa-oaep-4096 wrap or sealed entry")
    if ecdh_kind == KIND_AWS_KMS:
        return ("this box's keys are in KMS, and its stack has made no RSA_4096 key yet: it "
                "cannot open an rsa-oaep-4096 wrap or sealed entry")
    return NO_RSA_KEY


def remove_local() -> list[str]:
    """Delete the local key files and the status cache; returns what was removed. A TPM
    key is also deleted from its provider (best effort — it is revoked server-side)."""
    gone = []
    if tpm_path().is_file():
        try:
            from orchestrator import device_key_tpm as tpm
            tpm.delete_key(str(_read_marker(tpm_path()).get("name") or tpm.KEY_NAME))
            gone.append("tpm:" + tpm.KEY_NAME)
        except Exception:  # noqa: BLE001 — the marker still goes; a re-create overwrites
            pass
    if tpm_ecdh_path().is_file():
        try:
            from orchestrator import device_key_tpm as tpm
            tpm.delete_ecdh_key(str(_read_marker(tpm_ecdh_path()).get("name")
                                    or tpm.ECDH_KEY_NAME))
            gone.append("tpm:" + tpm.ECDH_KEY_NAME)
        except Exception:  # noqa: BLE001
            pass
    for p in (se_path(), sw_path(), tpm_path(), aws_path(), status_path(),
              se_ecdh_path(), ecdh_pem_path(), tpm_ecdh_path(), kms_ecdh_path(),
              rsa_pem_path(), rsa_sealed_path(), kms_rsa_path()):
        if p.exists():
            p.unlink()
            gone.append(str(p))
    return gone


# ──────────────────────────────────────────────────────────────────────────────
# DPoP proof (RFC 9449)
# ──────────────────────────────────────────────────────────────────────────────

def normalize_htu(url: str) -> str:
    """scheme://host/path — no query, no fragment (the contract's `htu`)."""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def bound_htu(site_url: str, content: bytes) -> str:
    """The `htu` a proof for a HOST SITE signs: the site's endpoint and a sha256 of the exact
    request body, so the proof vouches for that request only. Must equal canopy-web's
    `canopy_sdk.runner_attestations.bound_url` (pinned by tests/test_runner_proof.py)."""
    parts = urlsplit(site_url)
    base = urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))
    return f"{base}/attest/{hashlib.sha256(content).hexdigest()}"


#: A proof for a host site is for a POST of the request it vouches for.
SITE_PROOF_METHOD = "POST"


def site_proof(site_url: str, content: bytes) -> tuple[dict, str]:
    """`proof_or_reason` for a request to a HOST SITE (not canopy-web): the proof headers, or
    why there are none."""
    return proof_or_reason(SITE_PROOF_METHOD, bound_htu(site_url, content))


def dpop_proof(key: DeviceKey, method: str, url: str, *, now: Optional[float] = None,
               jti: Optional[str] = None) -> str:
    header = {"typ": "dpop+jwt", "alg": "ES256", "jwk": key.public_jwk}
    claims = {"htm": method.upper(), "htu": normalize_htu(url),
              "iat": int(time.time() if now is None else now),
              "jti": jti or str(uuid.uuid4())}
    signing_input = f"{b64url(_compact_json(header))}.{b64url(_compact_json(claims))}"
    return f"{signing_input}.{b64url(key.sign(signing_input.encode('ascii')))}"


def proof_headers(method: str, url: str, *, runner: Runner = subprocess.run,
                  which: Callable[[str], Optional[str]] = shutil.which) -> dict:
    """The proof header for a request, when this machine holds a REGISTERED device key:
    ``{"DPoP": jws}`` for a key that signs (secure-enclave, tpm, software), or
    ``{"X-Canopy-Aws-Proof": …}`` for an EC2 box's aws-iam identity. Else ``{}``.

    Never raises: a resolve must behave exactly as before when there is no key, the
    helper is missing, or anything else goes wrong — the server decides whether a proof
    is required, and says so with a 401 the caller can explain."""
    return proof_or_reason(method, url, runner=runner, which=which)[0]


def proof_or_reason(method: str, url: str, *, runner: Runner = subprocess.run,
                    which: Callable[[str], Optional[str]] = shutil.which) -> tuple[dict, str]:
    """``(proof_headers, "")``, or ``({}, why there is none)`` — the reason a resolve sends
    as ``X-Canopy-Proof-Missing`` so the owner's vault alert can say which process asked
    without a proof and why (an alert that named only the box would not say). Never a
    secret; never raises."""
    who = _os_user()
    try:
        st = read_status()
        status = str(st.get("status") or "")
        if status not in PROOF_STATUSES:
            return {}, (f"no enrolled device key for OS user {who} "
                        f"(status {status or 'none'} at {status_path()})")
        key = load(runner=runner, which=which)
        if key is None:
            return {}, f"device key enrolled ({status}) but not readable by OS user {who}"
        if key.kind == KIND_AWS_IAM:
            if st.get("kind") != KIND_AWS_IAM or (st.get("role_arn") and
                                                  st["role_arn"] != key.role_arn):
                return {}, f"aws-iam key does not match the enrolled one (OS user {who})"
            from orchestrator import device_key_aws as aws
            creds = aws.instance_credentials()
            if creds is None:
                return {}, f"no EC2 instance credentials reachable by OS user {who}"
            return {aws.PROOF_HEADER: aws.proof(creds, normalize_htu(url))}, ""
        if st.get("jkt") and st["jkt"] != key.jkt:
            return {}, f"{key.kind} key on disk is not the enrolled one (OS user {who})"
        return {"DPoP": dpop_proof(key, method, url)}, ""
    except Exception as e:  # noqa: BLE001 — a proof is an addition, never a new failure
        return {}, f"proof failed for OS user {who}: {type(e).__name__}: {str(e)[:120]}"


def _os_user() -> str:
    try:
        import getpass
        return getpass.getuser()
    except Exception:  # noqa: BLE001
        return "?"


# ──────────────────────────────────────────────────────────────────────────────
# enrollment status (cached beside the key — never a secret)
# ──────────────────────────────────────────────────────────────────────────────

def read_status() -> dict:
    try:
        data = json.loads(status_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_status(data: dict) -> None:
    _write_private(status_path(), json.dumps(data, indent=1, sort_keys=True).encode("utf-8"))


def runner_id_from_config(path: Optional[Path] = None) -> str:
    """The runner id this machine paired as (`~/.canopy/runner.json`), or ""."""
    path = path or Path.home() / ".canopy" / "runner.json"
    try:
        return str(json.loads(path.read_text(encoding="utf-8")).get("runner_id") or "").strip()
    except (OSError, ValueError, AttributeError):
        return ""


#: `platform.system()` reports the kernel; "Darwin" read to a Mac owner as a machine
#: they had never heard of when it reached them in an approval email.
_OS_NAMES = {"Darwin": "macOS"}


def default_label(system: Callable[[], str] = platform.system) -> str:
    try:
        host = socket.gethostname().split(".")[0]
    except OSError:
        host = "this machine"
    name = system() or "unknown"
    return f"{host} ({_OS_NAMES.get(name, name)})"


Call = Callable[..., dict]


def enroll(*, runner_id: str, call: Call, label: str = "", allow_software: Optional[bool] = None,
           kind: Optional[str] = None, base_url: Optional[str] = None,
           owner_token: str = "", transport=None,
           runner: Runner = subprocess.run,
           which: Callable[[str], Optional[str]] = shutil.which, **ensure_kw) -> dict:
    """Ensure a key exists and is registered for `runner_id`; returns the cached status
    (`id`, `jkt`, `status`, `approve_url`, `kind`, `runner`, `created`; `role_arn` for
    aws-iam).

    `call(method, path, body)` is canopy-web, already authenticated. Re-posting the same
    key is idempotent on the server, so this is safe on every runner start. An aws-iam
    identity registers ``{runner, kind, role_arn, proof}`` instead of a JWK: canopy-web
    replays the proof to STS and creates the pending key only if the ARN matches.

    ``owner_token``: when canopy-web refuses the token (401 — revoked in a cleanup
    before this box ever had a key), ask through ``REQUEST_PATH`` instead with that same
    token and a proof of the key: canopy-web makes a PENDING key and emails its owner the
    approve link."""
    if not runner_id:
        raise DeviceKeyError("no runner id — pair this machine as a runner first "
                             "(~/.canopy/runner.json has none), or pass --runner")
    key, created = ensure(allow_software=allow_software, kind=kind, runner=runner,
                          which=which, **ensure_kw)
    label = label or default_label()
    # The ECDH key a zero-knowledge vault key is wrapped to. Best
    # effort: a backend that cannot make one enrolls the signing key exactly as before.
    ecdh: Optional[EcdhKey] = None
    ecdh_note = ""
    try:
        ecdh, _ = ensure_ecdh(key.kind, runner=runner, which=which)
    except DeviceKeyError as e:
        if ecdh_broker_path():
            # A unit whose ECDH key is the broker's must not enroll without it: its vault
            # wraps would then go nowhere, silently.
            raise DeviceKeyError(f"the ECDH broker ($CANOPY_ECDH_BROKER) could not give this "
                                 f"unit its ECDH key, so it is not enrolled: {e}") from None
        ecdh_note = str(e)
    extra = {"ecdh_public_jwk": ecdh.public_jwk, "ecdh_store": ecdh.kind} if ecdh is not None else {}
    # The RSA-4096 key every stored wrap ends up on (zk-v3). Best effort, like the ECDH key:
    # a store that cannot hold one yet enrolls exactly as before. An approved machine adding
    # it stays active; the RSA key waits for one person's approval.
    rsa: Optional[RsaKey] = None
    rsa_note = ""
    if ecdh is not None:
        try:
            rsa, _ = ensure_rsa(ecdh)
        except DeviceKeyError as e:
            rsa_note = str(e)
        except Exception as e:  # noqa: BLE001 — a key we cannot make must not stop enrollment
            rsa_note = f"could not make the RSA key ({type(e).__name__}: {str(e)[:200]})"
    if rsa is not None:
        extra.update(rsa_public_jwk=rsa.public_jwk, rsa_store=rsa.store)
    from orchestrator import canopy_web
    base = canopy_web.resolve_base_url(base_url)
    if key.kind == KIND_AWS_IAM:
        from orchestrator import device_key_aws as aws
        creds = aws.instance_credentials()
        if creds is None:
            raise DeviceKeyError("the instance role's credentials are not available from the "
                                 "instance metadata service — cannot prove the role")

        def payload(path: str) -> dict:
            return {"runner": runner_id, "kind": key.kind, "role_arn": key.role_arn,
                    "label": label, "proof": aws.proof(creds, normalize_htu(base + path)), **extra}
    else:
        def payload(path: str) -> dict:
            return {"runner": runner_id, "public_jwk": key.public_jwk, "kind": key.kind,
                    "label": label, **extra}
    try:
        body = call("POST", REGISTER_PATH, payload(REGISTER_PATH))
    except Exception as e:  # noqa: BLE001 — only a refused token is retried below
        if not (owner_token and "-> 401" in str(e)):
            raise
        body = _request_as_stranded(key, payload(REQUEST_PATH), owner_token, base, transport)
    jkt = str(body.get("jkt") or key.jkt)    # aws-iam: the server's sha256 of the role ARN
    if key.kind != KIND_AWS_IAM:
        if jkt != key.jkt:
            raise DeviceKeyError(f"canopy-web registered thumbprint {jkt}, but this key's is "
                                 f"{key.jkt} — refusing to cache a mismatch")
    if ecdh is not None and body.get("ecdh_jkt") and body["ecdh_jkt"] != ecdh.jkt:
        raise DeviceKeyError(f"canopy-web registered ECDH thumbprint {body['ecdh_jkt']}, but "
                             f"this key's is {ecdh.jkt} — refusing to cache a mismatch")
    status = {"id": body.get("id"), "jkt": jkt, "status": str(body.get("status") or "pending"),
              "approve_url": str(body.get("approve_url") or ""), "kind": key.kind,
              "runner": runner_id, "checked_at": time.time()}
    if key.role_arn:
        status["role_arn"] = key.role_arn
    if ecdh is not None:
        status.update(ecdh_jkt=ecdh.jkt, ecdh_kind=ecdh.kind)
        if ecdh.note:
            status["ecdh_note"] = ecdh.note[:300]
    elif ecdh_note:
        status["ecdh_note"] = ecdh_note[:300]
    if rsa is not None:
        registered = str(body.get("rsa_kid") or "")
        if registered and registered != rsa.kid:
            raise DeviceKeyError(f"canopy-web registered RSA kid {registered}, but this key's is "
                                 f"{rsa.kid} — refusing to cache a mismatch")
        status.update(rsa_kid=rsa.kid, rsa_store=rsa.store, rsa_registered=bool(registered))
        if not registered:
            status["rsa_note"] = ("canopy-web did not register the RSA key (it predates RSA "
                                  "device keys); the next enrollment offers it again")
    elif rsa_note:
        status["rsa_note"] = rsa_note[:300]
    write_status(status)
    return {**status, "created": created}


#: How long :func:`add_rsa` waits before offering again an RSA key canopy-web did not take,
#: or trying again to make one this machine's store could not (a KMS stack with none yet).
RSA_RETRY_SECONDS = 3600


def add_rsa(*, runner_id: str, call: Call, force: bool = False, **enroll_kw) -> dict:
    """Make this machine's RSA-4096 key if it has none and register it beside the keys it
    already enrolled — the same, idempotent registration :func:`enroll` does, with the
    kind the machine enrolled as. Costs nothing (no canopy-web call) once the cached
    status says canopy-web registered this exact key, and retries a key that could not be
    made or registered at most every ``RSA_RETRY_SECONDS`` unless ``force``. A machine
    never enrolled is left alone: enrolling it is `canopy vault device --enroll`."""
    st = read_status()
    if not st.get("jkt") or st.get("status") == "revoked":
        return st
    try:
        local = load_rsa()
    except DeviceKeyError:
        local = None
    if local is not None and st.get("rsa_registered") and st.get("rsa_kid") == local.kid:
        return st
    recent = time.time() - float(st.get("checked_at") or 0) < RSA_RETRY_SECONDS
    if not force and recent and st.get("rsa_note"):
        return st
    return enroll(runner_id=runner_id or str(st.get("runner") or ""), call=call,
                  kind=str(st.get("kind") or "") or None, **enroll_kw)


def _request_as_stranded(key: DeviceKey, body: dict, owner_token: str, base: str,
                         transport=None) -> dict:
    """POST ``REQUEST_PATH`` with no Authorization: the owner's (revoked) token rides in
    the body, and a key that signs proves itself with a DPoP proof for this URL."""
    from orchestrator import canopy_web
    url = base + REQUEST_PATH
    headers = {**canopy_web.provenance_headers(), "Content-Type": "application/json"}
    if key.kind != KIND_AWS_IAM:
        headers["DPoP"] = dpop_proof(key, "POST", url)
    status, text = (transport or canopy_web.urllib_transport)(
        "POST", url, headers, json.dumps({**body, "owner_token": owner_token}).encode("utf-8"))
    if status not in (200, 201):
        raise DeviceKeyError(f"canopy-web refused this runner's device key request ({status}): "
                             f"{text[:300]}")
    return json.loads(text)


def refresh(*, runner_id: str, call: Call) -> dict:
    """Re-read this key's status from canopy-web (`GET ?runner=`) into the cache."""
    st = read_status()
    if not st.get("jkt"):
        return st
    rows = call("GET", f"{REGISTER_PATH}?runner={runner_id}", None)
    if isinstance(rows, dict):
        rows = rows.get("items") or rows.get("results") or []
    for row in rows or []:
        if isinstance(row, dict) and row.get("jkt") == st["jkt"]:
            st.update({"id": row.get("id", st.get("id")),
                       "status": str(row.get("status") or st.get("status") or ""),
                       "approve_url": str(row.get("approve_url") or st.get("approve_url") or "")})
            if "rsa_kid" in row:
                st["rsa_registered"] = bool(row.get("rsa_kid")) and row.get("rsa_kid") == st.get("rsa_kid")
                st["rsa_waiting"] = bool(row.get("rsa_waiting"))
            break
    else:
        st["status"] = "unregistered"
    st["checked_at"] = time.time()
    write_status(st)
    return st
