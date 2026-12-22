"""Canopy Vault zero-knowledge v1 — the byte formats, client side.

The NORMATIVE definition is canopy-web ``docs/vault/zk-v1/zk_v1_reference.py`` and its
vectors ``zk_v1_vectors.json``; ``tests/fixtures/vault_zk/`` holds verbatim copies of both,
and ``tests/test_vault_zk.py`` reproduces every output byte for byte (including the
passphrase + Secret Key "2SKD" keyset seal, §4b — opened here so a future
``canopy vault zk unlock --passphrase`` can act as a person, not only as a device). Do not change a
format here — change the reference first, then the vectors, then every implementation.

Primitives: P-256 ECDH, HKDF-SHA256 (L=32), AES-256-GCM (12-byte nonce, tag appended).
Encoding: base64url without padding. Points: X9.62 uncompressed (65 bytes).

* VK — 32 random bytes per agent and key version ``kv``.
* value   — ``"zk1:" + b64u(nonce12 || AES-GCM(VK, nonce, utf8(v),
  aad="canopy-vault/v1/value|{agent_id}|{name}|{kv}"))``
* wrap    — ECDH-ES of VK to a recipient P-256 key (a device's ECDH key, or a person's
  keyset key): ``{"alg":"ecdh-es","epk","n","ct"}``, KEK = HKDF(Z, salt=epk||Q, info).
* recovery — ``{"alg":"recovery","s","n","ct"}`` under HKDF(R, salt, info); R is shown
  once as a Crockford base32 code.
* sealed  — §6 ``"zks1:"``: a value sealed to recipients' public keys, no VK needed.
* endorsement — §7: a person's ECDSA signature that a recipient key may read the agent;
  what ``canopy vault zk set --sealed`` checks before sealing to anyone.

Hardware device keys never expose their private scalar, so the device unwrap takes Z
(the ECDH shared x-coordinate) from the key itself: :func:`unwrap_ecdh_es_with_z`.

zk-v3 (crypto agility; the last sections): an algorithm registry (:data:`KEMS`,
:data:`SIGS`) every v3 reader dispatches through, READERS for ``rsa-oaep-4096``
vault-key wraps, ``zks3:`` values and v3 endorsements, and the WRITERS: the alg per
recipient from its policy list (:func:`kem_for`), ``zks3`` (:func:`seal_to`) and the
downgrade guard.

The ``ephemeral``/``nonce``/``salt`` keyword arguments exist ONLY so the tests can
reproduce the vectors; production callers leave them out and get fresh randomness.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from dataclasses import dataclass
from typing import Callable, Optional, Union

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

FORMAT = "canopy-vault/zk/v1"
VALUE_PREFIX = "zk1:"
VK_BYTES = 32
NONCE_BYTES = 12
SALT_BYTES = 16
RECOVERY_BYTES = 32
CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


class ZkError(Exception):
    """A zero-knowledge value or wrap could not be produced or opened. Never carries a
    secret — only what was wrong with it."""


# ──────────────────────────────────────────────────────────────────────────────
# encoding
# ──────────────────────────────────────────────────────────────────────────────

def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def unb64u(s: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
    except (ValueError, TypeError) as e:
        raise ZkError(f"not base64url ({e})") from None


def hkdf(ikm: bytes, salt: bytes, info: str) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt,
                info=info.encode("utf-8")).derive(ikm)


def point(pub: ec.EllipticCurvePublicKey) -> bytes:
    """X9.62 uncompressed point (65 bytes)."""
    return pub.public_bytes(serialization.Encoding.X962,
                            serialization.PublicFormat.UncompressedPoint)


def jwk(pub: ec.EllipticCurvePublicKey) -> dict:
    p = point(pub)
    return {"kty": "EC", "crv": "P-256", "x": b64u(p[1:33]), "y": b64u(p[33:])}


def jwk_thumbprint(public_jwk: dict) -> str:
    """RFC 7638 thumbprint (b64u of SHA-256 over the canonical required members)."""
    canon = json.dumps({k: public_jwk[k] for k in ("crv", "kty", "x", "y")},
                       separators=(",", ":"), sort_keys=True)
    return b64u(hashlib.sha256(canon.encode("utf-8")).digest())


def jkt(pub: ec.EllipticCurvePublicKey) -> str:
    return jwk_thumbprint(jwk(pub))


def public_key_from_jwk(public_jwk: dict) -> ec.EllipticCurvePublicKey:
    """A P-256 public JWK → key. Rejects anything that is not a point on P-256 (the
    library validates the point), so a wrap is never made to a bogus key."""
    if not isinstance(public_jwk, dict) or public_jwk.get("kty") != "EC" \
            or public_jwk.get("crv") != "P-256":
        raise ZkError("not a P-256 EC public JWK")
    x, y = unb64u(str(public_jwk.get("x") or "")), unb64u(str(public_jwk.get("y") or ""))
    if len(x) != 32 or len(y) != 32:
        raise ZkError("P-256 JWK coordinates must be 32 bytes each")
    return public_key_from_point(b"\x04" + x + y)


def public_key_from_point(raw: bytes) -> ec.EllipticCurvePublicKey:
    if len(raw) != 65 or raw[0] != 4:
        raise ZkError("not an uncompressed P-256 point")
    try:
        return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw)
    except ValueError as e:
        raise ZkError(f"not a point on P-256 ({e})") from None


def point_from_jwk(public_jwk: dict) -> bytes:
    return point(public_key_from_jwk(public_jwk))


def random_vk() -> bytes:
    return os.urandom(VK_BYTES)


def _check_vk(vk: bytes) -> None:
    if not isinstance(vk, (bytes, bytearray)) or len(vk) != VK_BYTES:
        raise ZkError("a vault key is 32 bytes")


def _gcm_open(key: bytes, nonce: bytes, ct: bytes, aad: bytes, what: str) -> bytes:
    try:
        return AESGCM(key).decrypt(nonce, ct, aad)
    except InvalidTag:
        raise ZkError(f"{what} did not authenticate — wrong key, or it was altered "
                      "or bound to another agent/name/version") from None


# ──────────────────────────────────────────────────────────────────────────────
# 2. values
# ──────────────────────────────────────────────────────────────────────────────

def value_aad(agent_id, name, kv) -> bytes:
    return f"canopy-vault/v1/value|{agent_id}|{name}|{kv}".encode("utf-8")


def encrypt_value(vk: bytes, agent_id, name: str, kv, plaintext: str, *,
                  nonce: Optional[bytes] = None) -> str:
    _check_vk(vk)
    nonce = os.urandom(NONCE_BYTES) if nonce is None else nonce
    ct = AESGCM(vk).encrypt(nonce, plaintext.encode("utf-8"), value_aad(agent_id, name, kv))
    return VALUE_PREFIX + b64u(nonce + ct)


def is_zk_value(stored) -> bool:
    return isinstance(stored, str) and stored.startswith(VALUE_PREFIX)


def decrypt_value(vk: bytes, agent_id, name: str, kv, stored: str) -> str:
    _check_vk(vk)
    if not is_zk_value(stored):
        raise ZkError(f"{name}: not a zk1 value")
    blob = unb64u(stored[len(VALUE_PREFIX):])
    if len(blob) < NONCE_BYTES + 16:
        raise ZkError(f"{name}: zk1 value is too short")
    pt = _gcm_open(vk, blob[:NONCE_BYTES], blob[NONCE_BYTES:], value_aad(agent_id, name, kv),
                   f"value {name}")
    return pt.decode("utf-8")


# ──────────────────────────────────────────────────────────────────────────────
# 3. ECDH-ES wraps
# ──────────────────────────────────────────────────────────────────────────────

def device_info(agent_id, kv, device_jkt: str) -> str:
    return f"canopy-vault/v1/wrap-device|{agent_id}|{kv}|{device_jkt}"


def member_info(agent_id, kv, user_id) -> str:
    return f"canopy-vault/v1/wrap-member|{agent_id}|{kv}|{user_id}"


Recipient = Union[ec.EllipticCurvePublicKey, dict]


def _recipient_key(recipient: Recipient) -> ec.EllipticCurvePublicKey:
    if isinstance(recipient, ec.EllipticCurvePublicKey):
        return recipient
    return public_key_from_jwk(recipient)


def wrap_ecdh_es(vk: bytes, recipient: Recipient, info: str, *,
                 ephemeral: Optional[ec.EllipticCurvePrivateKey] = None,
                 nonce: Optional[bytes] = None) -> dict:
    """Wrap VK to a recipient's PUBLIC key (a JWK or a key object)."""
    _check_vk(vk)
    q = _recipient_key(recipient)
    e_priv = ephemeral if ephemeral is not None else ec.generate_private_key(ec.SECP256R1())
    nonce = os.urandom(NONCE_BYTES) if nonce is None else nonce
    z = e_priv.exchange(ec.ECDH(), q)
    epk = point(e_priv.public_key())
    kek = hkdf(z, epk + point(q), info)
    return {"alg": "ecdh-es", "epk": b64u(epk), "n": b64u(nonce),
            "ct": b64u(AESGCM(kek).encrypt(nonce, vk, info.encode("utf-8")))}


def wrap_epk_point(wrap: dict) -> bytes:
    """The wrap's ephemeral public point (validated on P-256) — what a hardware key is
    asked to run ECDH against."""
    if not isinstance(wrap, dict) or wrap.get("alg") != "ecdh-es":
        raise ZkError("not an ecdh-es wrap")
    return point(public_key_from_point(unb64u(str(wrap.get("epk") or ""))))


def unwrap_ecdh_es_with_z(wrap: dict, z: bytes, recipient_point: bytes, info: str) -> bytes:
    """For keys that only expose ECDH: the caller computed Z = ECDH(own key, epk)."""
    epk = wrap_epk_point(wrap)
    if len(z) != 32:
        raise ZkError("an ECDH shared secret is 32 bytes")
    kek = hkdf(z, epk + recipient_point, info)
    vk = _gcm_open(kek, unb64u(str(wrap.get("n") or "")), unb64u(str(wrap.get("ct") or "")),
                   info.encode("utf-8"), "the vault-key wrap")
    _check_vk(vk)
    return vk


def unwrap_ecdh_es(wrap: dict, recipient_priv: ec.EllipticCurvePrivateKey, info: str) -> bytes:
    epk = public_key_from_point(wrap_epk_point(wrap))
    z = recipient_priv.exchange(ec.ECDH(), epk)
    return unwrap_ecdh_es_with_z(wrap, z, point(recipient_priv.public_key()), info)


# ──────────────────────────────────────────────────────────────────────────────
# 4. user keyset seal (the browser makes these; here for the vectors and for parity)
# ──────────────────────────────────────────────────────────────────────────────

def prf_input(user_id) -> bytes:
    return hashlib.sha256(f"canopy-vault/v1/prf|{user_id}".encode("utf-8")).digest()


def user_key_info(user_id, cred: str) -> str:
    return f"canopy-vault/v1/user-key|{user_id}|{cred}"


def seal_user_key(scalar32: bytes, user_id, cred: str, prf_out: bytes, *,
                  salt: Optional[bytes] = None, nonce: Optional[bytes] = None) -> dict:
    info = user_key_info(user_id, cred)
    salt = os.urandom(SALT_BYTES) if salt is None else salt
    nonce = os.urandom(NONCE_BYTES) if nonce is None else nonce
    kek = hkdf(prf_out, salt, info)
    return {"alg": "prf", "cred": cred, "s": b64u(salt), "n": b64u(nonce),
            "ct": b64u(AESGCM(kek).encrypt(nonce, scalar32, info.encode("utf-8")))}


def open_user_key(seal: dict, user_id, prf_out: bytes) -> bytes:
    if not isinstance(seal, dict) or seal.get("alg") != "prf":
        raise ZkError("not a prf seal")
    info = user_key_info(user_id, seal["cred"])
    kek = hkdf(prf_out, unb64u(seal["s"]), info)
    return _gcm_open(kek, unb64u(seal["n"]), unb64u(seal["ct"]), info.encode("utf-8"),
                     "the keyset seal")


# ──────────────────────────────────────────────────────────────────────────────
# 4b. user keyset seal by passphrase + Secret Key (two-secret key derivation, 2SKD)
# ──────────────────────────────────────────────────────────────────────────────

PBKDF2_ITERATIONS = 650000
SECRET_KEY_BYTES = 16
SECRET_KEY_PREFIX = "CV1-"


def _two_secret_kek(passphrase: str, secret_key: bytes, salt: bytes, user_id) -> tuple[bytes, str]:
    import unicodedata

    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

    if len(secret_key) != SECRET_KEY_BYTES:
        raise ZkError("a Secret Key is 16 bytes")
    k1 = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt,
                    iterations=PBKDF2_ITERATIONS).derive(
        unicodedata.normalize("NFKC", passphrase).encode("utf-8"))
    k2 = hkdf(secret_key, salt, f"canopy-vault/v1/secret-key|{user_id}")
    info = f"canopy-vault/v1/user-key|{user_id}|passphrase"
    return hkdf(bytes(a ^ b for a, b in zip(k1, k2)), salt, info), info


def seal_user_key_2skd(scalar32: bytes, user_id, passphrase: str, secret_key: bytes, *,
                       salt: Optional[bytes] = None, nonce: Optional[bytes] = None) -> dict:
    salt = os.urandom(SALT_BYTES) if salt is None else salt
    nonce = os.urandom(NONCE_BYTES) if nonce is None else nonce
    kek, info = _two_secret_kek(passphrase, secret_key, salt, user_id)
    return {"alg": "2skd", "kdf": "pbkdf2-sha256", "i": PBKDF2_ITERATIONS, "s": b64u(salt),
            "n": b64u(nonce),
            "ct": b64u(AESGCM(kek).encrypt(nonce, scalar32, info.encode("utf-8")))}


def open_user_key_2skd(seal: dict, user_id, passphrase: str, secret_key: bytes) -> bytes:
    """The person's keyset private scalar, from a passphrase + Secret Key seal."""
    if not isinstance(seal, dict) or seal.get("alg") != "2skd" \
            or seal.get("kdf") != "pbkdf2-sha256" or seal.get("i") != PBKDF2_ITERATIONS:
        raise ZkError("not a supported 2skd seal")
    kek, info = _two_secret_kek(passphrase, secret_key, unb64u(seal["s"]), user_id)
    return _gcm_open(kek, unb64u(seal["n"]), unb64u(seal["ct"]), info.encode("utf-8"),
                     "the passphrase seal (wrong passphrase or Secret Key?)")


def _crockford(b: bytes) -> str:
    n, v, out = len(b) * 8, int.from_bytes(b, "big"), []
    v <<= (-n) % 5
    for i in range((n + 4) // 5 - 1, -1, -1):
        out.append(CROCKFORD[(v >> (5 * i)) & 31])
    s = "".join(out)
    return "-".join(s[i:i + 4] for i in range(0, len(s), 4))


def _uncrockford(s: str, nbytes: int, what: str) -> bytes:
    s = s.replace("-", "").replace(" ", "").upper().replace("O", "0").replace("I", "1") \
        .replace("L", "1")
    want = (nbytes * 8 + 4) // 5
    if len(s) != want:
        raise ZkError(f"a {what} has {want} characters")
    v = 0
    for ch in s:
        idx = CROCKFORD.find(ch)
        if idx < 0:
            raise ZkError(f"a {what} uses Crockford base32 characters only")
        v = (v << 5) | idx
    v >>= (5 * len(s)) - nbytes * 8
    return v.to_bytes(nbytes, "big")


def secret_key_code(sk: bytes) -> str:
    """16 bytes → "CV1-" + 26 Crockford chars in groups of 4."""
    return SECRET_KEY_PREFIX + _crockford(sk)


def parse_secret_key_code(code: str) -> bytes:
    s = code.replace("-", "").replace(" ", "").upper()
    if len(s) == 29 and s.startswith("CV1"):          # the prefix, however it was typed
        s = s[3:]
    return _uncrockford(s, SECRET_KEY_BYTES, "Secret Key")


# ──────────────────────────────────────────────────────────────────────────────
# 5. recovery
# ──────────────────────────────────────────────────────────────────────────────

def recovery_info(agent_id, kv) -> str:
    return f"canopy-vault/v1/wrap-recovery|{agent_id}|{kv}"


def random_recovery_secret() -> bytes:
    return os.urandom(RECOVERY_BYTES)


def wrap_recovery(vk: bytes, agent_id, kv, r: bytes, *, salt: Optional[bytes] = None,
                  nonce: Optional[bytes] = None) -> dict:
    _check_vk(vk)
    if len(r) != RECOVERY_BYTES:
        raise ZkError("a recovery secret is 32 bytes")
    info = recovery_info(agent_id, kv)
    salt = os.urandom(SALT_BYTES) if salt is None else salt
    nonce = os.urandom(NONCE_BYTES) if nonce is None else nonce
    kek = hkdf(r, salt, info)
    return {"alg": "recovery", "s": b64u(salt), "n": b64u(nonce),
            "ct": b64u(AESGCM(kek).encrypt(nonce, vk, info.encode("utf-8")))}


def unwrap_recovery(wrap: dict, agent_id, kv, r: bytes) -> bytes:
    if not isinstance(wrap, dict) or wrap.get("alg") != "recovery":
        raise ZkError("not a recovery wrap")
    info = recovery_info(agent_id, kv)
    kek = hkdf(r, unb64u(wrap["s"]), info)
    vk = _gcm_open(kek, unb64u(wrap["n"]), unb64u(wrap["ct"]), info.encode("utf-8"),
                   "the recovery wrap")
    _check_vk(vk)
    return vk


def recovery_code(r: bytes) -> str:
    """256 bits → 52 Crockford chars (the last carries 1 bit, low bits zero), in groups
    of 4 joined by '-'."""
    return _crockford(r)


def parse_recovery_code(code: str) -> bytes:
    return _uncrockford(code, RECOVERY_BYTES, "recovery code")


# ──────────────────────────────────────────────────────────────────────────────
# 6. sealed values — "zks1:" (a value for named recipients, no vault key needed)
# ──────────────────────────────────────────────────────────────────────────────
# canopy-web mints some secrets itself (Connect Google mailbox's gog-token, a rotated
# canopy-pat). On a zero-knowledge agent it holds no vault key, so it seals the new value
# to each recipient's PUBLIC key instead:
#
#   "zks1:" + b64u(JSON {"kv": kv, "r": [{"kind": "device"|"member",
#                                          "target": <ecdh jkt | user id>,
#                                          "epk": <P-256 JWK>,
#                                          "ct": b64u(nonce12 || AES-GCM ct+tag)}]})
#   key  = HKDF-SHA256(ECDH(recipient, epk), salt=b"",
#                      info="canopy-vault/v1/seal-value|{agent_id}|{name}|{kv}|{kind}:{target}")
#   aad  = value_aad(agent_id, name, kv)
#
# A device opens its own entry (kind "device", target = its ECDH jkt). A holder of the
# vault key later SETTLES the value — re-encrypts it as zk1 under VK — so it reaches every
# member, not just the recipients the server knew at mint time.

SEALED_PREFIX = "zks1:"


def is_sealed_value(stored) -> bool:
    """A value sealed to recipients: ``zks1:`` or zk-v3's ``zks3:`` (readers open either;
    :func:`parse_sealed` and the zks1 helpers below take ``zks1:`` only)."""
    return isinstance(stored, str) and (stored.startswith(SEALED_PREFIX)
                                        or stored.startswith(SEALED_V3_PREFIX))


def seal_info(agent_id, name, kv, kind: str, target) -> str:
    return f"canopy-vault/v1/seal-value|{agent_id}|{name}|{kv}|{kind}:{target}"


def seal_value(agent_id, name: str, kv, plaintext: str, recipients: list, *,
               ephemerals: Optional[list] = None, nonces: Optional[list] = None) -> str:
    """Seal one value to ``recipients`` — ``(kind, target, public key or JWK)`` each.
    The CLI seals what it stores before an agent has a vault key (`run_seal_to_readers`)."""
    if not recipients:
        raise ZkError(f"{name}: a sealed value needs at least one recipient")
    entries = []
    for i, (kind, target, pub) in enumerate(recipients):
        if kind not in ("device", "member"):
            raise ZkError(f"{name}: recipient kind must be device or member, not {kind!r}")
        q = _recipient_key(pub)
        e_priv = ephemerals[i] if ephemerals else ec.generate_private_key(ec.SECP256R1())
        nonce = nonces[i] if nonces else os.urandom(NONCE_BYTES)
        key = hkdf(e_priv.exchange(ec.ECDH(), q), b"", seal_info(agent_id, name, kv, kind, target))
        ct = AESGCM(key).encrypt(nonce, plaintext.encode("utf-8"), value_aad(agent_id, name, kv))
        entries.append({"kind": kind, "target": target, "epk": jwk(e_priv.public_key()),
                        "ct": b64u(nonce + ct)})
    body = json.dumps({"kv": kv, "r": entries}, separators=(",", ":"))
    return SEALED_PREFIX + b64u(body.encode("utf-8"))


def parse_sealed(stored: str, name: str = "value") -> dict:
    """The sealed JSON (``kv`` and ``r``), checked for shape. Holds no secret."""
    if not (isinstance(stored, str) and stored.startswith(SEALED_PREFIX)):
        raise ZkError(f"{name}: not a zks1 value")
    try:
        body = json.loads(unb64u(stored[len(SEALED_PREFIX):]).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise ZkError(f"{name}: zks1 value is not valid JSON") from None
    if not isinstance(body, dict) or body.get("kv") in (None, "") \
            or not isinstance(body.get("r"), list):
        raise ZkError(f"{name}: zks1 value has no kv or recipient list")
    return body


def sealed_entry(stored: str, name: str, kind: str, target) -> tuple[dict, object]:
    """(this recipient's entry, the value's kv). Raises when there is none."""
    body = parse_sealed(stored, name)
    for e in body["r"]:
        if isinstance(e, dict) and e.get("kind") == kind and str(e.get("target")) == str(target):
            return e, body["kv"]
    raise ZkError(f"{name}: sealed for {len(body['r'])} recipient(s), none of them "
                  f"{kind} {str(target)[:16]}")


def sealed_epk_point(entry: dict) -> bytes:
    """The entry's ephemeral public point, validated on P-256 — what a hardware key runs
    ECDH against."""
    return point_from_jwk(entry.get("epk") or {})


def open_sealed_with_z(stored: str, agent_id, name: str, kind: str, target, z: bytes) -> str:
    """For keys that only expose ECDH: ``z`` = ECDH(own key, the entry's epk)."""
    entry, kv = sealed_entry(stored, name, kind, target)
    if len(z) != 32:
        raise ZkError("an ECDH shared secret is 32 bytes")
    blob = unb64u(str(entry.get("ct") or ""))
    if len(blob) < NONCE_BYTES + 16:
        raise ZkError(f"{name}: sealed entry is too short")
    key = hkdf(z, b"", seal_info(agent_id, name, kv, kind, target))
    return _gcm_open(key, blob[:NONCE_BYTES], blob[NONCE_BYTES:],
                     value_aad(agent_id, name, kv), f"sealed value {name}").decode("utf-8")


def open_sealed(stored: str, agent_id, name: str, kind: str, target,
                recipient_priv: ec.EllipticCurvePrivateKey) -> str:
    entry, _ = sealed_entry(stored, name, kind, target)
    z = recipient_priv.exchange(ec.ECDH(), public_key_from_point(sealed_epk_point(entry)))
    return open_sealed_with_z(stored, agent_id, name, kind, target, z)


# ──────────────────────────────────────────────────────────────────────────────
# 7. endorsements — a person's signed "this key may read this agent"
# ──────────────────────────────────────────────────────────────────────────────
# Made in the person's browser when they wrap VK to a recipient (or confirm it): the
# publicly checkable twin of a wrap. A writer who holds no VK seals a §6 value ONLY to
# recipients endorsed by a key it already trusts, so a server cannot add its own.
#
#   msg = "canopy-vault/v1/endorse|{agent_id}|{kind}|{target}|{key_jkt}"
#   sig = ECDSA-P256-SHA256(utf8(msg)) by the endorser's person key, IEEE P1363 r||s
#         (64 bytes), b64u
#   endorsement = {"kind","target","key_jkt","by","by_jkt","sig"}
#
# ECDSA is randomized: the vector pins one valid signature every verifier must accept,
# not a signature every signer must reproduce. Canopy only VERIFIES.

def endorse_msg(agent_id, kind: str, target, key_jkt: str) -> str:
    return f"canopy-vault/v1/endorse|{agent_id}|{kind}|{target}|{key_jkt}"


def charter_msg(c: dict) -> str:
    """The statement a fleet charter signs (canopy-web ``fleet_charters.msg``)."""
    return (f"canopy-vault/v1/charter|{c['tree_root']}|{c['fleet_id']}|{c['ecdh_jkt']}|{c['aws_account']}"
            f"|{c['role_arn']}|{c['owner']}|scope=tree|{c['issued_at']}")


def charter_rsa_msg(c: dict) -> str:
    """The second statement of a fleet charter, naming the fleet's RSA-4096 key (canopy-web
    ``fleet_charters.rsa_msg``). It carries the charter's own signature, so it says nothing
    about any other charter, and withdrawing that one ends both."""
    return (f"canopy-vault/v3/charter|{c['tree_root']}|{c['fleet_id']}|{c['ecdh_jkt']}|{ALG_RSA_OAEP}"
            f"|{c['rsa_kid']}|{SIG_ES256}|{c['sig']}")


def verify_charter(c: dict, signer_public_jwk) -> bool:
    """True iff ``c["sig"]`` is the signer's ECDSA P-256 (P1363) signature over
    ``charter_msg(c)`` AND ``c["by_jkt"]`` is the signer key's thumbprint. Never raises."""
    try:
        return (c["by_jkt"] == jwk_thumbprint(signer_public_jwk)
                and _verify_es256(signer_public_jwk, charter_msg(c), unb64u(str(c["sig"]))))
    except (ZkError, KeyError, TypeError, ValueError):
        return False


def verify_charter_rsa(c: dict, signer_public_jwk) -> bool:
    """True iff the charter itself verifies AND ``c["rsa_sig"]`` is the same signer's
    signature over ``charter_rsa_msg(c)``: they approved ``c["rsa_kid"]`` as this fleet's
    RSA key. False for a charter that names none. Never raises."""
    try:
        return (bool(c.get("rsa_kid")) and verify_charter(c, signer_public_jwk)
                and _verify_es256(signer_public_jwk, charter_rsa_msg(c), unb64u(str(c["rsa_sig"]))))
    except (ZkError, KeyError, TypeError, ValueError, AttributeError):
        return False


def charter_vouch_msg(c: dict, rsa_kid: str) -> str:
    """What a chartered fleet's machine vouches for: ``rsa_kid`` is the RSA-4096 key of the
    fleet whose ECDH key charter ``c`` approved, said to the person who signed ``c``."""
    return (f"canopy-vault/v3/charter-rsa-vouch|{c['tree_root']}|{c['fleet_id']}|{c['ecdh_jkt']}|{ALG_RSA_OAEP}"
            f"|{rsa_kid}|{c['by_jkt']}|{c['sig']}")


def charter_vouch_mac(z: bytes, fleet_point: bytes, signer_point: bytes, c: dict, rsa_kid: str) -> str:
    """The fleet's vouch: HMAC-SHA256 over ``charter_vouch_msg`` under a key from
    ``z`` = ECDH(the fleet's chartered key, the signer's vault key), which only the fleet's
    machines and the signer can compute. A key-agreement key cannot sign (KMS refuses), so
    this is how the approved key speaks for the new one; canopy-web, which carries it, can
    neither make nor change one. The browser's half: canopy-web ``vault/charterVouch.ts``."""
    if len(z) != 32:
        raise ZkError(f"an ECDH secret is 32 bytes, got {len(z)}")
    key = hkdf(z, fleet_point + signer_point, "canopy-vault/v3/charter-rsa-vouch-key")
    return b64u(hmac.new(key, charter_vouch_msg(c, rsa_kid).encode("utf-8"), hashlib.sha256).digest())


def verify_endorsement(e: dict, agent_id, endorser_public_jwk) -> bool:
    """True iff ``e["sig"]`` is the endorser's §7 signature over ``e``'s (kind, target,
    key_jkt) for ``agent_id`` AND ``e["by_jkt"]`` is the endorser key's thumbprint.
    Never raises on a malformed endorsement or key — that is simply not a valid one."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

    try:
        pub = (endorser_public_jwk if isinstance(endorser_public_jwk, ec.EllipticCurvePublicKey)
               else public_key_from_jwk(endorser_public_jwk))
        raw = unb64u(str(e["sig"]))
        if len(raw) != 64 or e["by_jkt"] != jkt(pub):
            return False
        der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
        pub.verify(der, endorse_msg(agent_id, e["kind"], e["target"], e["key_jkt"]).encode("utf-8"),
                   ec.ECDSA(hashes.SHA256()))
    except (InvalidSignature, ZkError, KeyError, TypeError, ValueError):
        return False
    return True


# ══════════════════════════════════════════════════════════════════════════════
# zk-v3 — crypto agility: the algorithm registry and the READERS of the v3 formats
# ══════════════════════════════════════════════════════════════════════════════
# NORMATIVE: canopy-web ``docs/vault/zk-v3/zk_v3_reference.py`` and its vectors
# (``tests/fixtures/vault_zk/zk_v3_vectors.json``, a verbatim copy; design:
# canopy-web ``docs/design/crypto-agility.md``). Everything above stays exactly as it was:
# zk1, ecdh-es wraps with v1 info, zks1 and v1 endorsements keep their meaning.
#
# The readers: open an ``rsa-oaep-4096`` vault-key wrap, find and open this reader's own
# entry of a ``zks3:`` value (any alg), and verify a v3 endorsement. The writers follow in
# the last section.
#
# A reader never assumes P-256: it reads the stored ``alg`` and asks :func:`kem`, which
# refuses an unknown or dormant name rather than guessing.

FORMAT_V3 = "canopy-vault/zk/v3"
ALG_ECDH_ES = "ecdh-es"
ALG_RSA_OAEP = "rsa-oaep-4096"
#: zk-v2's hybrid — specified and dormant (the policy refuses it). Named only so a reader
#: says so instead of "unknown".
ALG_HYBRID = "ecdh-es+mlkem1024"
SIG_ES256 = "es256"
SIG_RSA_PSS = "rsa-pss-4096"
RSA_BITS, RSA_BYTES, RSA_E = 4096, 512, 65537
RSA_SECRET_BYTES = 32
PSS_SALT_BYTES = 32
SEALED_V3_PREFIX = "zks3:"


class ZkNoKey(ZkError):
    """The envelope's alg needs a kind of key (EC or RSA) this reader does not hold."""


@dataclass(frozen=True)
class KemAlg:
    """One key-encapsulation entry of the registry: the key type that receives it, the
    envelope fields it adds to ``{alg, n, ct}``, and how its KEK is recovered."""
    name: str
    kty: str
    fields: tuple
    status: str
    kek: Callable[[dict, object, str], bytes]


@dataclass(frozen=True)
class SigAlg:
    name: str
    kty: str
    status: str
    verify: Callable[[dict, str, bytes], bool]


def _kek_ecdh_es(env: dict, key, info: str) -> bytes:
    """zk-v3 §1b: KEK = HKDF(Z, salt = E_pub || Q, info). ``key`` exposes ``point`` (its
    own 65-byte public point) and ``derive(peer_point) -> Z`` — a software key, the
    Secure Enclave, a TPM, KMS, the broker all do."""
    epk = point(public_key_from_point(unb64u(str(env.get("epk") or ""))))
    z = key.derive(epk)
    if len(z) != 32:
        raise ZkError("an ECDH shared secret is 32 bytes")
    return hkdf(z, epk + key.point, info)


def rsa_kek(secret: bytes, wk: bytes, recipient_kid: str, info: str) -> bytes:
    """zk-v3 §1: KEK = HKDF-SHA256(s, salt = SHA-256(wk) || kid_raw, info)."""
    if len(secret) != RSA_SECRET_BYTES or len(wk) != RSA_BYTES:
        raise ZkError("an rsa-oaep-4096 secret is 32 bytes and its wk 512")
    kid_raw = unb64u(recipient_kid)
    if len(kid_raw) != 32:
        raise ZkError("a kid is a SHA-256 thumbprint")
    return hkdf(secret, hashlib.sha256(wk).digest() + kid_raw, info)


def _kek_rsa_oaep(env: dict, key, info: str) -> bytes:
    """zk-v3 §1. ``key`` exposes ``kid`` and ``decrypt(wk) -> s`` (RSAES-OAEP, SHA-256,
    MGF1-SHA-256, empty label) — a software PEM or KMS ``Decrypt``. The salt uses the
    reader's OWN kid; the envelope's only says which key to try."""
    own = str(key.kid)
    if str(env.get("kid") or "") != own:
        raise ZkError("this rsa-oaep-4096 envelope is for another RSA key")
    wk = unb64u(str(env.get("wk") or ""))
    if len(wk) != RSA_BYTES:
        raise ZkError("an rsa-oaep-4096 wk is 512 bytes")
    return rsa_kek(key.decrypt(wk), wk, own, info)


def _verify_es256(jwk_: dict, msg: str, sig: bytes) -> bool:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

    if len(sig) != 64:
        return False
    try:
        public_key_from_jwk(jwk_).verify(
            encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big")),
            msg.encode("utf-8"), ec.ECDSA(hashes.SHA256()))
    except (InvalidSignature, ZkError, ValueError):
        return False
    return True


def _verify_rsa_pss(jwk_: dict, msg: str, sig: bytes) -> bool:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric import padding

    if len(sig) != RSA_BYTES:
        return False
    try:
        rsa_public_key_from_jwk(jwk_).verify(
            sig, msg.encode("utf-8"),
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=PSS_SALT_BYTES),
            hashes.SHA256())
    except (InvalidSignature, ZkError, ValueError):
        return False
    return True


#: The registry. A reader dispatches on a stored name through these and nothing else.
KEMS = {
    ALG_RSA_OAEP: KemAlg(ALG_RSA_OAEP, "RSA", ("kid", "wk"), "preferred", _kek_rsa_oaep),
    ALG_ECDH_ES: KemAlg(ALG_ECDH_ES, "EC", ("epk",), "restricted", _kek_ecdh_es),
}
SIGS = {
    SIG_RSA_PSS: SigAlg(SIG_RSA_PSS, "RSA", "preferred", _verify_rsa_pss),
    SIG_ES256: SigAlg(SIG_ES256, "EC", "restricted", _verify_es256),
}
DORMANT = frozenset({ALG_HYBRID})


def kem(alg) -> KemAlg:
    """The registry entry for a key-encapsulation alg; refuses anything else by name."""
    if alg in KEMS:
        return KEMS[alg]
    if alg in DORMANT:
        raise ZkError(f"{alg} is dormant (zk-v2): the policy refuses it and this CLI does not read it")
    raise ZkError(f"unknown key-encapsulation alg {str(alg)[:40]!r}")


def sig_alg(alg) -> SigAlg:
    if alg in SIGS:
        return SIGS[alg]
    raise ZkError(f"unknown signature alg {str(alg)[:40]!r}")


# ── keys ──────────────────────────────────────────────────────────────────────

def rsa_jwk(pub) -> dict:
    nums = pub.public_numbers()
    return {"kty": "RSA", "n": b64u(nums.n.to_bytes(RSA_BYTES, "big")),
            "e": b64u(nums.e.to_bytes(3, "big"))}


def rsa_public_key_from_jwk(public_jwk: dict):
    """An RSA public JWK → key, accepted only as zk-v3 §0 allows: 4096 bits, e = 65537."""
    from cryptography.hazmat.primitives.asymmetric import rsa

    if not isinstance(public_jwk, dict) or public_jwk.get("kty") != "RSA":
        raise ZkError("not an RSA public JWK")
    n_raw = unb64u(str(public_jwk.get("n") or ""))
    e = int.from_bytes(unb64u(str(public_jwk.get("e") or "")), "big")
    if len(n_raw) != RSA_BYTES or n_raw[0] < 0x80 or e != RSA_E:
        raise ZkError("an RSA key here is 4096 bits with e = 65537")
    return rsa.RSAPublicNumbers(e, int.from_bytes(n_raw, "big")).public_key()


def check_rsa_key(key) -> None:
    """Raise unless ``key`` (public or private) is RSA-4096 with e = 65537."""
    from cryptography.hazmat.primitives.asymmetric import rsa

    pub = key.public_key() if isinstance(key, rsa.RSAPrivateKey) else key
    if not isinstance(pub, rsa.RSAPublicKey) or pub.key_size != RSA_BITS \
            or pub.public_numbers().e != RSA_E:
        raise ZkError("an RSA key here is 4096 bits with e = 65537")


def kid(public_jwk: dict) -> str:
    """A key's name: the RFC 7638 thumbprint of an EC or RSA public JWK. For an EC key
    this is the jkt zk-v1 already uses, so every stored name stays valid."""
    if isinstance(public_jwk, dict) and public_jwk.get("kty") == "RSA":
        canon = json.dumps({"e": public_jwk["e"], "kty": "RSA", "n": public_jwk["n"]},
                           separators=(",", ":"), sort_keys=True)
        return b64u(hashlib.sha256(canon.encode("utf-8")).digest())
    if isinstance(public_jwk, dict) and public_jwk.get("kty") == "EC":
        return jwk_thumbprint(public_jwk)
    raise ZkError("not an EC or RSA public JWK")


def oaep_padding():
    """RSAES-OAEP as zk-v3 §1 fixes it: SHA-256, MGF1-SHA-256, EMPTY label (what KMS's
    RSAES_OAEP_SHA_256 does)."""
    from cryptography.hazmat.primitives.asymmetric import padding

    return padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)


@dataclass(frozen=True)
class _Reader:
    kid: str
    point: bytes = b""
    derive: Optional[Callable[[bytes], bytes]] = None
    decrypt: Optional[Callable[[bytes], bytes]] = None


def reader_for(priv) -> _Reader:
    """A reader over a private key object held in memory (a software key, the vectors):
    ``derive`` for P-256, ``decrypt`` for RSA. Hardware and KMS keys are readers already
    (``device_key.EcdhKey`` / ``device_key.RsaKey``)."""
    from cryptography.hazmat.primitives.asymmetric import rsa

    if isinstance(priv, ec.EllipticCurvePrivateKey):
        return _Reader(kid=jkt(priv.public_key()), point=point(priv.public_key()),
                       derive=lambda p: priv.exchange(ec.ECDH(), public_key_from_point(p)))
    if isinstance(priv, rsa.RSAPrivateKey):
        check_rsa_key(priv)

        def decrypt(wk: bytes) -> bytes:
            try:
                return priv.decrypt(wk, oaep_padding())
            except ValueError:
                raise ZkError("the RSA key could not unwrap it (not wrapped to this key, or "
                              "altered)") from None

        return _Reader(kid=kid(rsa_jwk(priv.public_key())), decrypt=decrypt)
    raise ZkError("a reader is a P-256 or RSA-4096 private key")


def reader_kid(key) -> str:
    """A reader's name (``kid``; a ``device_key.EcdhKey`` predating it answers ``jkt``)."""
    return str(getattr(key, "kid", None) or key.jkt)


# ── the envelope (zk-v3 §2) ───────────────────────────────────────────────────

_V1_TO_V3 = (("canopy-vault/v1/", "canopy-vault/v3/"), ("canopy-chat/v1/", "canopy-chat/v3/"))


def v3_info(v1_info: str, alg: str) -> str:
    """``canopy-vault/v1/…`` → ``canopy-vault/v3/…|<alg>`` (the chat prefix likewise)."""
    for old, new in _V1_TO_V3:
        if v1_info.startswith(old):
            return f"{new}{v1_info[len(old):]}|{alg}"
    raise ZkError("not a v1 info string")


def bare_wrap_info(v1_info: str, alg: str) -> str:
    """A bare key wrap's info is decided by its alg: ecdh-es keeps its v1 info (every
    stored wrap); every alg added from v3 on (rsa-oaep-4096 first) takes v3 info."""
    kem(alg)
    return v1_info if alg == ALG_ECDH_ES else v3_info(v1_info, alg)


def open_envelope(env: dict, info: str, aad: bytes, keys: dict, *, what: str = "the envelope") -> bytes:
    """Open a registry envelope ``{alg, <its fields>, n, ct}``. ``keys`` maps a key type
    (``"EC"`` / ``"RSA"``) to the reader that holds one; an alg whose key type the reader
    lacks raises :class:`ZkNoKey`."""
    if not isinstance(env, dict):
        raise ZkError(f"{what} is not an object")
    entry = kem(env.get("alg"))
    key = keys.get(entry.kty)
    if key is None:
        raise ZkNoKey(f"{what} is {entry.name}, which needs an {entry.kty} key this reader does not hold")
    kek = entry.kek(env, key, info)
    return _gcm_open(kek, unb64u(str(env.get("n") or "")), unb64u(str(env.get("ct") or "")), aad, what)


# ── vault-key wraps, any alg (zk-v3 §3) ───────────────────────────────────────

def wrap_alg(wrap) -> str:
    return str(wrap.get("alg") or "") if isinstance(wrap, dict) else ""


def unwrap_device_vk(wrap: dict, agent_id, kv, keys: dict) -> bytes:
    """VK from a wrap made to this device, whatever its alg: the device's target in the
    info is the kid of the key the wrap's alg needs (for an EC key, its ECDH jkt)."""
    entry = kem(wrap_alg(wrap))
    key = keys.get(entry.kty)
    if key is None:
        raise ZkNoKey(f"the vault-key wrap is {entry.name}, which needs an {entry.kty} key "
                      "this device does not hold")
    info = bare_wrap_info(device_info(agent_id, kv, reader_kid(key)), entry.name)
    vk = open_envelope(wrap, info, info.encode("utf-8"), keys, what="the vault-key wrap")
    _check_vk(vk)
    return vk


def unwrap_member_vk(wrap: dict, agent_id, kv, user_id, keys: dict) -> bytes:
    """VK from a wrap made to a person's keyset key, whatever its alg."""
    entry = kem(wrap_alg(wrap))
    info = bare_wrap_info(member_info(agent_id, kv, user_id), entry.name)
    vk = open_envelope(wrap, info, info.encode("utf-8"), keys, what="the vault-key wrap")
    _check_vk(vk)
    return vk


# ── sealed values: zks3 (zk-v3 §6) ────────────────────────────────────────────

def is_sealed_v3(stored) -> bool:
    return isinstance(stored, str) and stored.startswith(SEALED_V3_PREFIX)


def parse_sealed_v3(stored: str, name: str = "value") -> dict:
    """A ``zks3:`` body (``v``, ``kv``, ``r``), checked for shape. Holds no secret."""
    if not is_sealed_v3(stored):
        raise ZkError(f"{name}: not a zks3 value")
    try:
        body = json.loads(unb64u(stored[len(SEALED_V3_PREFIX):]).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise ZkError(f"{name}: zks3 value is not valid JSON") from None
    if not isinstance(body, dict) or body.get("v") != 3:
        raise ZkError(f"{name}: unsupported zks3 value")
    if body.get("kv") in (None, "") or not isinstance(body.get("r"), list):
        raise ZkError(f"{name}: zks3 value has no kv or recipient list")
    return body


def parse_any_sealed(stored: str, name: str = "value") -> dict:
    """The body of a ``zks1:`` or ``zks3:`` value — what a reader needs to find its entry."""
    return parse_sealed_v3(stored, name) if is_sealed_v3(stored) else parse_sealed(stored, name)


def open_sealed_v3(stored: str, agent_id, name: str, kind: str, keys: dict, *,
                   target=None) -> str:
    """Open this reader's entry of a ``zks3:`` value. A device's entry is the one whose
    target is the kid of a key it holds (``keys``); a member's is ``target`` = user id.
    The entry's own ``alg`` decides which key opens it; info is v3 for every alg, aad is
    zk-v1's value aad."""
    body = parse_sealed_v3(stored, name)
    kv = body["kv"]
    mine = ({str(target)} if target is not None
            else {reader_kid(k) for k in keys.values() if k is not None})
    for e in body["r"]:
        if not (isinstance(e, dict) and e.get("kind") == kind and str(e.get("target")) in mine):
            continue
        entry = kem(e.get("alg"))
        key = keys.get(entry.kty)
        if key is None or (kind == "device" and reader_kid(key) != str(e.get("target"))):
            raise ZkNoKey(f"{name}: this {kind}'s entry is {entry.name}, sealed to a key this "
                          "reader does not hold")
        info = v3_info(seal_info(agent_id, name, kv, kind, e.get("target")), entry.name)
        return open_envelope(e, info, value_aad(agent_id, name, kv), keys,
                             what=f"sealed value {name}").decode("utf-8")
    raise ZkError(f"{name}: sealed for {len(body['r'])} recipient(s), none of them this {kind}")


# ── endorsements v3 (zk-v3 §7) ────────────────────────────────────────────────

def endorse_msg_v3(agent_id, kind: str, target, key_alg: str, key_kid: str, sig_alg_: str) -> str:
    return f"canopy-vault/v3/endorse|{agent_id}|{kind}|{target}|{key_alg}|{key_kid}|{sig_alg_}"


def verify_endorsement_v3(e: dict, agent_id, endorser_public_jwk: dict) -> bool:
    """True iff ``e`` is a ``"v": 3`` endorsement whose ``sig`` verifies under its
    ``sig_alg`` against the endorser key, over exactly its (kind, target, key_alg,
    key_kid, sig_alg) for ``agent_id``, AND ``by_kid`` names that key. Never raises."""
    try:
        if not isinstance(e, dict) or e.get("v") != 3 or e.get("by_kid") != kid(endorser_public_jwk):
            return False
        alg = sig_alg(e.get("sig_alg"))
        kem(e.get("key_alg"))
        if endorser_public_jwk.get("kty") != alg.kty:
            return False
        msg = endorse_msg_v3(agent_id, e["kind"], e["target"], e["key_alg"], e["key_kid"], alg.name)
        return alg.verify(endorser_public_jwk, msg, unb64u(str(e["sig"])))
    except (ZkError, KeyError, TypeError, ValueError):
        return False


def verify_any_endorsement(e: dict, agent_id, endorser_public_jwk) -> bool:
    """v1 (no ``v``) or v3, each only against its own message. v2 is dormant: False."""
    if isinstance(e, dict) and "v" in e:
        return verify_endorsement_v3(e, agent_id, endorser_public_jwk)
    return verify_endorsement(e, agent_id, endorser_public_jwk)


# ══════════════════════════════════════════════════════════════════════════════
# zk-v3 WRITERS — the algorithm per recipient, zks3, and the downgrade guard
# ══════════════════════════════════════════════════════════════════════════════
# The same rules canopy-web's browser writers follow (canopy-web
# ``frontend/src/vault/writers.ts``; design § Writers): a writer picks the alg PER
# RECIPIENT — the first alg of the recipient's policy list (``kem_algs``, which canopy-web
# resolves from its CRYPTO_POLICY and sends with every target and recipient) that the
# recipient holds a usable key for. A canopy-web that sends no list predates RSA writers:
# P-256, as it expects. A recipient with a usable RSA key never gets a new P-256 copy: if
# its policy list would fall back to ecdh-es, the write is refused (:class:`ZkDowngradeRefused`).
#
# "Usable" is the CALLER's decision, because it is about trust: a person's RSA key once
# their P-256 key's binding of it verifies (:func:`verify_rsa_binding`), a machine's once the
# writer trusts it the way it trusts the machine's ECDH key (a grant: canopy-web listed it as
# approved; a writer without the vault key or a keeper: an endorsement v3 by a person it
# trusts, :func:`v3_endorsement_signer`).

class ZkDowngradeRefused(ZkError):
    """The recipient has a usable RSA-4096 key and its policy list allows no RSA for it:
    refusing to fall back to P-256."""


def rsa_binding_msg(user_id, ec_jkt: str, rsa_kid: str) -> str:
    """zk-v3 §4: what a person's P-256 key signs to bind their RSA key."""
    return f"canopy-vault/v3/rsa-key|{user_id}|{ec_jkt}|{ALG_RSA_OAEP}|{rsa_kid}"


def verify_rsa_binding(user_id, ec_jwk: dict, rsa_public_jwk: dict, binding) -> bool:
    """True iff ``binding`` is the es256 signature of the person's P-256 key ``ec_jwk``
    over their RSA key ``rsa_public_jwk`` (zk-v3 §4). Never raises."""
    try:
        if not isinstance(binding, dict) or binding.get("sig_alg") != SIG_ES256:
            return False
        ec_jkt = kid(ec_jwk)
        if binding.get("by_kid") != ec_jkt:
            return False
        rsa_public_key_from_jwk(rsa_public_jwk)
        msg = rsa_binding_msg(user_id, ec_jkt, kid(rsa_public_jwk))
        return _verify_es256(ec_jwk, msg, unb64u(str(binding.get("sig") or "")))
    except (ZkError, KeyError, TypeError, ValueError):
        return False


def v3_endorsement_signer(e: dict, agent_id) -> Optional[str]:
    """The endorser's P-256 thumbprint when ``e`` — an endorsement v3 as canopy-web serves it
    (``key_jkt`` = the endorsed key's kid, ``by_jkt`` = the signing key's kid) — verifies for
    ``agent_id``; None otherwise. Signed ``rsa-pss-4096`` by the endorser's RSA key, it counts
    only when their P-256 key (``by_ec_public_jwk``) binds that RSA key
    (``by_rsa_binding``): a reader knows people by their P-256 key. Never raises."""
    try:
        if not isinstance(e, dict) or e.get("v") != 3:
            return None
        by_jwk = e.get("by_public_jwk")
        as_v3 = {**e, "key_kid": e.get("key_kid") or e.get("key_jkt"),
                 "by_kid": e.get("by_kid") or e.get("by_jkt")}
        if e.get("sig_alg") == SIG_RSA_PSS:
            ec_jwk = e.get("by_ec_public_jwk")
            if not isinstance(ec_jwk, dict) or not verify_rsa_binding(
                    e.get("by"), ec_jwk, by_jwk, e.get("by_rsa_binding")):
                return None
            return kid(ec_jwk) if verify_endorsement_v3(as_v3, agent_id, by_jwk) else None
        if not isinstance(by_jwk, dict) or not verify_endorsement_v3(as_v3, agent_id, by_jwk):
            return None
        return kid(by_jwk)
    except (ZkError, KeyError, TypeError, ValueError):
        return None


def kem_for(kem_algs, has_rsa: bool, what: str = "the recipient") -> str:
    """The alg to write to one recipient: the first of its policy list (``kem_algs``,
    preferred first; None = a canopy-web that names none, so P-256) it has a usable key
    for. ``has_rsa``: it has a usable RSA-4096 key. Raises :class:`ZkDowngradeRefused`
    rather than make a P-256 copy for an RSA holder."""
    if kem_algs is None:
        return ALG_ECDH_ES
    for alg in kem_algs:
        if alg == ALG_RSA_OAEP and has_rsa:
            return ALG_RSA_OAEP
        if alg == ALG_ECDH_ES:
            if has_rsa:
                raise ZkDowngradeRefused(f"{what} has an RSA-4096 key, and the policy allows no "
                                         "RSA for it: refusing to fall back to P-256")
            return ALG_ECDH_ES
    raise ZkError(f"no algorithm the policy allows can be written to {what}")


def seal_envelope(alg: str, plaintext: bytes, recipient_jwk: dict, info: str, aad: bytes, *,
                  ephemeral: Optional[ec.EllipticCurvePrivateKey] = None,
                  nonce: Optional[bytes] = None, secret: Optional[bytes] = None) -> dict:
    """``plaintext`` in a registry envelope (zk-v3 §2) to ``recipient_jwk``. The keyword
    arguments pin randomness for the tests only (OAEP's own seed is always random)."""
    entry = kem(alg)
    nonce = os.urandom(NONCE_BYTES) if nonce is None else nonce
    if entry.name == ALG_RSA_OAEP:
        pub = rsa_public_key_from_jwk(recipient_jwk)
        own = kid(recipient_jwk)
        s = os.urandom(RSA_SECRET_BYTES) if secret is None else secret
        wk = pub.encrypt(s, oaep_padding())
        kek = rsa_kek(s, wk, own, info)
        head = {"alg": alg, "kid": own, "wk": b64u(wk)}
    else:
        q = public_key_from_jwk(recipient_jwk)
        e_priv = ephemeral if ephemeral is not None else ec.generate_private_key(ec.SECP256R1())
        epk = point(e_priv.public_key())
        kek = hkdf(e_priv.exchange(ec.ECDH(), q), epk + point(q), info)
        head = {"alg": alg, "epk": b64u(epk)}
    return {**head, "n": b64u(nonce), "ct": b64u(AESGCM(kek).encrypt(nonce, plaintext, aad))}


def wrap_vk_v3(vk: bytes, alg: str, recipient_jwk: dict, v1_info: str) -> dict:
    """A vault-key wrap of ``alg`` (zk-v3 §3): ecdh-es keeps zk-v1's wrap and info; any
    other alg takes v3 info. ``v1_info`` names the key the alg binds (a device's ECDH jkt
    or RSA kid; a member's user id)."""
    _check_vk(vk)
    if alg == ALG_ECDH_ES:
        return wrap_ecdh_es(vk, recipient_jwk, v1_info)
    info = bare_wrap_info(v1_info, alg)
    return seal_envelope(alg, vk, recipient_jwk, info, info.encode("utf-8"))


@dataclass
class SealTo:
    """One reader of a sealed value, as a writer sees it. ``target``: a device's ECDH jkt
    or a member's user id (the zks1 name); ``rsa_jwk``: its RSA key when the writer may use
    it (None otherwise); ``kem_algs``: its policy list (None from an older canopy-web);
    ``reads_v3``: a machine's CLI reads zks3 (None = unknown, read as no)."""
    kind: str
    target: str
    public_jwk: dict
    rsa_jwk: Optional[dict] = None
    kem_algs: Optional[tuple] = None
    reads_v3: Optional[bool] = None


def seal_to(agent_id, name: str, kv, plaintext: str, readers: list) -> str:
    """Seal one value to ``readers`` (:class:`SealTo`): ``zks3`` with an alg per entry when
    any entry is RSA and every machine among them reads zk-v3, else ``zks1`` as before
    (canopy-web allows that zks1 to an RSA holder only in the second case). A machine's
    zks3 entry is named by the key it is sealed to (its RSA kid or ECDH jkt)."""
    if not readers:
        raise ZkError(f"{name}: a sealed value needs at least one recipient")
    algs = [kem_for(r.kem_algs, r.rsa_jwk is not None, f"{r.kind} {str(r.target)[:16]}")
            for r in readers]
    v3 = ALG_RSA_OAEP in algs and all(r.kind != "device" or r.reads_v3 is True for r in readers)
    if not v3:
        return seal_value(agent_id, name, kv, plaintext,
                          [(r.kind, r.target, r.public_jwk) for r in readers])
    aad = value_aad(agent_id, name, kv)
    entries = []
    for r, alg in zip(readers, algs):
        key = r.rsa_jwk if alg == ALG_RSA_OAEP else r.public_jwk
        target = kid(key) if (r.kind == "device" and alg == ALG_RSA_OAEP) else r.target
        if r.kind not in ("device", "member"):
            raise ZkError(f"{name}: recipient kind must be device or member, not {r.kind!r}")
        env = seal_envelope(alg, plaintext.encode("utf-8"), key,
                            v3_info(seal_info(agent_id, name, kv, r.kind, target), alg), aad)
        entries.append({"kind": r.kind, "target": target, **env})
    body = json.dumps({"v": 3, "kv": kv, "r": entries}, separators=(",", ":"))
    return SEALED_V3_PREFIX + b64u(body.encode("utf-8"))
