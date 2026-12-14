"""Connections v3 on a machine: reading a v3 connection's material, refreshing and writing it
back, and a keeper re-sealing it (``connections.access`` / ``keep`` over ``wire_v3`` and
``trust_v3``).

``FakeWeb`` answers what canopy-web's ``tokens.material_fields`` answers for a v3 connection
(``v3``: the owner's RSA key with its binding, each recipient with its alg, canopy-web's keys,
``you``) and refuses what ``tokens.check_write`` refuses for one (``wrong_format``,
``foreign_reader``, ``zk_rewrap_required``, ``zk_wrong_key_alg``, ``bad_writer_sig``),
checking each signature with the reference rather than with the code under test. The RSA keys
are the vectors' fixed ones; the one more a test needs is made once for this file."""
from __future__ import annotations

import importlib.util
import json
import shutil
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from orchestrator import canopy_web, device_key
from orchestrator import vault_zk as zk
from orchestrator.connections import access, keep, trust, trust_v3, wire, wire_v3
from orchestrator.connections.providers.base import HttpResponse
from orchestrator.cred_cli import CredError

FIXTURES = Path(__file__).parent / "fixtures" / "vault_zk"
K = json.loads((FIXTURES / "connections_v3_vectors.json").read_text(encoding="utf-8"))["keys"]
PSS = padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32)

CONN = "abcdef11-2222-4333-8444-555555555555"
BINDING = wire.binding_id(CONN)
ACCOUNT = "00D000000000001/005000000000001"
OWNER_ID = "7"
RID = "11111111-1111-1111-1111-111111111111"
PATHS = access.Paths(material="/m/salesforce/material", lease="/c/{id}/refresh-lease", sealed="/c/{id}/sealed",
                     reconnect="/c/{id}/reconnect-required")
KEEPER_PUT = f"/api/harness/runners/{RID}/vault-keeper/connections/{CONN}"
OLD_ACCESS, NEW_ACCESS = "sf-access-OLD-v3", "sf-access-NEW-v3"
REFRESH, ROTATED = "sf-refresh-v3", "sf-refresh-ROTATED-v3"


def _der(name: str):
    return serialization.load_der_private_key(zk.unb64u(K[name]["pkcs8_b64u"]), password=None)


def _pem(priv) -> bytes:
    return priv.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                              serialization.NoEncryption())


def _ecdh(priv=None) -> device_key.EcdhKey:
    return device_key._sw_ecdh_key(_pem(priv or ec.generate_private_key(ec.SECP256R1())))


def _p1363(priv, msg: str) -> str:
    r, s = decode_dss_signature(priv.sign(msg.encode(), ec.ECDSA(hashes.SHA256())))
    return zk.b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))


OWNER_EC = ec.derive_private_key(int(K["owner_ec"]["priv_scalar_hex"], 16), ec.SECP256R1())
OWNER_EC_JWK, OWNER_JKT = K["owner_ec"]["public_jwk"], K["owner_ec"]["jkt"]
OWNER_RSA = _der("owner")
OWNER_RSA_JWK, OWNER_KID = K["owner"]["public_jwk"], K["owner"]["kid"]
OWNER_BINDING = {"sig_alg": "es256", "by_kid": OWNER_JKT,
                 "sig": _p1363(OWNER_EC, zk.rsa_binding_msg(OWNER_ID, OWNER_JKT, OWNER_KID))}
CW, CW_SIGNER = _der("canopy_web"), _der("canopy_web_signer")
CW_KID, CW_SIGNER_KID = K["canopy_web"]["kid"], K["canopy_web_signer"]["kid"]

BOX = _ecdh()                                          # this machine: its ECDH key ...
BOX_RSA = device_key._sw_rsa_key(_pem(_der("machine")))  # ... and its approved RSA key
PEER = _ecdh()                                         # the owner's other computer, no RSA key yet (ecdh-es)
NO_SIGN_RSA = device_key.RsaKey("aws-kms", BOX_RSA.public_jwk, BOX_RSA.decrypt, "aws-kms")  # KMS: decrypts only


@pytest.fixture(scope="module")
def stranger_priv():
    """A machine's RSA key nobody listed: the only RSA key this file makes."""
    return rsa.generate_private_key(public_exponent=65537, key_size=4096)


@pytest.fixture(scope="module")
def stranger(stranger_priv):
    return device_key._sw_rsa_key(_pem(stranger_priv))


@pytest.fixture(scope="module")
def ref(tmp_path_factory):
    root = tmp_path_factory.mktemp("vault")
    (root / "zk-v3").mkdir()
    (root / "connections-v3").mkdir()
    shutil.copy(FIXTURES / "zk_v3_reference.py", root / "zk-v3" / "zk_v3_reference.py")
    shutil.copy(FIXTURES / "connections_v3_reference.py", root / "connections-v3" / "connections_v3_reference.py")
    spec = importlib.util.spec_from_file_location("_connections_v3_reference_access",
                                                  root / "connections-v3" / "connections_v3_reference.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _pub(key) -> dict:
    return wire_v3.public_jwk(key.public_jwk)


def _row(kind, target, jwk, alg, runner_name="box") -> dict:
    return {"kind": kind, "target": target, "public_jwk": jwk, "alg": alg, "runner_name": runner_name}


def _rsa_row(key, name="box") -> dict:
    return _row("device", key.kid, _pub(key), zk.ALG_RSA_OAEP, name)


def _ec_row(key, name="peer") -> dict:
    return _row("device", key.jkt, _pub(key), zk.ALG_ECDH_ES, name)


OWNER_ROW = _row("member", OWNER_ID, OWNER_RSA_JWK, zk.ALG_RSA_OAEP, "")
CW_ROW = _row("device", CW_KID, K["canopy_web"]["public_jwk"], zk.ALG_RSA_OAEP, "canopy-web")


def _refresh_plain(**over) -> dict:
    return {"v": 1, "provider": "salesforce", "refresh_token": REFRESH, "client_id": "client-1",
            "login_host": "login.salesforce.com", "instance_url": "https://acme.my.salesforce.com",
            "account_id": ACCOUNT, "owner_key": OWNER_JKT, "issued_at": 1793500000, "scopes": "api refresh_token",
            "statement_floor": 3, **over}


def _access_plain(token=OLD_ACCESS, expires_in=3600, **over) -> dict:
    return {"v": 1, "access_token": token, "expires_at": int(time.time()) + expires_in,
            "instance_url": "https://acme.my.salesforce.com", "account_id": ACCOUNT, "scope": "api",
            "owner_key": OWNER_JKT, "statement_floor": 3, **over}


def _t(rows) -> list:
    """``v3.recipients`` rows as ``wire_v3.seal_envelope`` takes them."""
    return [(r["kind"], r["target"], r["public_jwk"], r["alg"]) for r in rows]


def _owner_signer() -> wire_v3.Signer:
    """The owner's browser, as a v3 writer: ``by`` is ``member`` (built by hand below)."""
    return wire_v3.Signer(OWNER_KID, OWNER_RSA_JWK, zk.SIG_RSA_PSS, lambda m: OWNER_RSA.sign(m, PSS, hashes.SHA256()))


def _member_seal(name, plain, rows, expect="") -> tuple[str, dict]:
    """What the owner's browser writes at share: zks3 to ``rows`` and a member writer sig."""
    value, _ = wire_v3.seal_envelope(BINDING, name, plain, _t(rows), signer=_owner_signer(), expect=expect)
    by = {"kind": "member", "target": OWNER_ID, "public_jwk": OWNER_RSA_JWK}
    entries = wire_v3.signed_entries(value)
    msg = wire_v3.envelope_msg(BINDING, name, by, zk.SIG_RSA_PSS, expect, entries)
    return value, {"v": 3, "by": by, "sig_alg": zk.SIG_RSA_PSS, "expect": expect, "entries": entries,
                   "sig": zk.b64u(OWNER_RSA.sign(msg, PSS, hashes.SHA256()))}


def _device_seal(name, plain, rows, writer, expect="") -> tuple[str, dict]:
    if isinstance(writer, device_key.RsaKey):
        s = wire_v3.Signer(writer.kid, _pub(writer), zk.SIG_RSA_PSS, writer.sign)
    else:
        s = wire_v3.Signer(writer.jkt, _pub(writer), zk.SIG_ES256, writer.sign)
    return wire_v3.seal_envelope(BINDING, name, plain, _t(rows), signer=s, expect=expect)


def _cw_seal(name, plain, rows, expect="") -> tuple[str, dict]:
    """canopy-web's own write: ``by`` its recipient kid, signed by its signing key."""
    value, _ = wire_v3.seal_envelope(BINDING, name, plain, _t(rows), signer=_owner_signer(), expect=expect)
    by = {"kind": "device", "target": CW_KID, "public_jwk": K["canopy_web_signer"]["public_jwk"]}
    entries = wire_v3.signed_entries(value)
    msg = wire_v3.envelope_msg(BINDING, name, by, zk.SIG_RSA_PSS, expect, entries)
    return value, {"v": 3, "by": by, "sig_alg": zk.SIG_RSA_PSS, "expect": expect, "entries": entries,
                   "sig": zk.b64u(CW_SIGNER.sign(msg, PSS, hashes.SHA256()))}


def _endorsement(kid: str, key_alg: str, *, agent="12", by="ec") -> dict:
    """An endorsement v3 row as canopy-web serves it (``zk_endorse._row`` + ``agent_id``)."""
    if by == "ec":
        msg = zk.endorse_msg_v3(agent, "device", kid, key_alg, kid, zk.SIG_ES256)
        return {"kind": "device", "target": kid, "key_jkt": kid, "by": OWNER_ID, "by_email": "o@x",
                "by_jkt": OWNER_JKT, "by_public_jwk": OWNER_EC_JWK, "sig": _p1363(OWNER_EC, msg), "v": 3,
                "key_alg": key_alg, "sig_alg": zk.SIG_ES256, "agent_id": agent}
    msg = zk.endorse_msg_v3(agent, "device", kid, key_alg, kid, zk.SIG_RSA_PSS).encode()
    return {"kind": "device", "target": kid, "key_jkt": kid, "by": OWNER_ID, "by_email": "o@x",
            "by_jkt": OWNER_KID, "by_public_jwk": OWNER_RSA_JWK, "sig": zk.b64u(OWNER_RSA.sign(msg, PSS, hashes.SHA256())),
            "v": 3, "key_alg": key_alg, "sig_alg": zk.SIG_RSA_PSS, "by_ec_public_jwk": OWNER_EC_JWK,
            "by_rsa_binding": OWNER_BINDING, "agent_id": agent}


def _problem(method, path, status, error):
    body = {"title": "Refused", "detail": f"{error}: canopy-web says no.", "error": error}
    return canopy_web.CanopyError(f"{method} {path} -> {status}: {json.dumps(body)}")


class Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakeWeb:
    """canopy-web for one v3 connection: its material, lease, write-back and keeper re-seal,
    refusing what ``tokens.check_write`` refuses for a v3 connection."""

    def __init__(self, ref, *, you=BOX_RSA, canopy_web=False):
        self.ref = ref
        self.statement = {"account_id": ACCOUNT, "agents": ["12"], "by_kid": OWNER_KID, "connection": CONN,
                          "endorsers": [], "my_computers": sorted([BOX_RSA.kid, PEER.jkt]),
                          "sig_alg": zk.SIG_RSA_PSS, "v": 3, "version": 3}
        self.rows = [OWNER_ROW, _rsa_row(BOX_RSA), _ec_row(PEER)]
        if canopy_web:
            self.statement.update(canopy_web=CW_KID, canopy_web_signer=CW_SIGNER_KID)
            self.rows.append(CW_ROW)
        self.signer = OWNER_RSA
        self.you = you
        self.owner_rsa = {"kid": OWNER_KID, "public_jwk": OWNER_RSA_JWK, "binding": OWNER_BINDING}
        self.endorsements: list[dict] = []
        self.sealed, self.sealed_sig = _member_seal("refresh", _refresh_plain(), self.rows)
        self.access_sealed, self.access_sig = "", None
        self.lease_id = None
        self.puts: list[dict] = []
        self.keeper_puts: list[dict] = []
        self.waiting: list[str] = []
        self.order: list[str] = []
        self.v3_member = True

    def seal_access(self, plain, *, writer=None):
        self.access_sealed, self.access_sig = (_device_seal("access", plain, self.rows, writer) if writer
                                               else _member_seal("access", plain, self.rows))

    def _you(self) -> dict:
        if isinstance(self.you, device_key.RsaKey):
            return {"target": self.you.kid, "public_jwk": _pub(self.you), "alg": zk.ALG_RSA_OAEP,
                    "sig_alg": zk.SIG_RSA_PSS}
        return {"target": self.you.jkt, "public_jwk": _pub(self.you), "alg": zk.ALG_ECDH_ES, "sig_alg": zk.SIG_ES256}

    def material(self) -> dict:
        sig = zk.b64u(self.signer.sign(wire_v3.statement_msg(self.statement), PSS, hashes.SHA256()))
        out = {"id": CONN, "provider": "salesforce", "workspace": "dimagi", "binding": BINDING,
               "account_id": ACCOUNT, "account_label": "jj@dimagi.com",
               "sealed": self.sealed, "sealed_sig": self.sealed_sig, "sealed_digest": wire.digest(self.sealed),
               "access_sealed": self.access_sealed, "access_sig": self.access_sig, "access_expires_at": None,
               "statement": self.statement, "statement_sig": sig,
               "owner": {"user_id": OWNER_ID, "public_jwk": OWNER_EC_JWK},
               "endorsements": self.endorsements,
               "recipients": [{k: v for k, v in r.items() if k != "alg"} for r in self.rows],
               "app": {"client_id": "client-1", "client_secret": "secret", "options": {}},
               "lease": None, "rotates_refresh_token": True, "agent_id": "", "agent_slug": ""}
        if self.v3_member:
            server = ({"kid": CW_KID, "public_jwk": K["canopy_web"]["public_jwk"], "signer_kid": CW_SIGNER_KID,
                       "signer_public_jwk": K["canopy_web_signer"]["public_jwk"]}
                      if "canopy_web" in self.statement else None)
            out["v3"] = {"owner_rsa": self.owner_rsa, "recipients": self.rows, "server": server, "you": self._you()}
        return out

    def keeper_work(self) -> dict:
        return {**self.material(), "waiting": self.waiting, "revoking": False, "revoke_at_provider": False}

    # ---- routes --------------------------------------------------------------------

    def __call__(self, method, path, body=None):
        self.order.append(f"{method} {path}")
        if method == "GET" and path == PATHS.material:
            return self.material()
        if method == "POST" and path == f"/c/{CONN}/refresh-lease":
            self.lease_id = "99999999-1111-4111-8111-000000000001"
            return {"lease_id": self.lease_id, "ttl_seconds": 60, "expires_at": "2030-01-01T00:00:00+00:00"}
        if method == "DELETE" and path.startswith(f"/c/{CONN}/refresh-lease/"):
            self.lease_id = None
            return {}
        if method == "PUT" and path == f"/c/{CONN}/sealed":
            return self._write_back(path, body)
        if method == "PUT" and path == KEEPER_PUT:
            return self._reseal(path, body)
        raise AssertionError(f"unexpected {method} {path}")

    def _write_back(self, path, body):
        self.puts.append(body)
        if body["lease_id"] != self.lease_id:
            raise _problem("PUT", path, 409, "lease_lost")
        if body["expect"] != wire.digest(self.sealed):
            raise _problem("PUT", path, 409, "zk_value_changed")
        self.check_write(path, body["access_sealed"], body["access_sig"], "access", wire.digest(self.access_sealed))
        if body["rotated"]:
            self.check_write(path, body["sealed"], body["sealed_sig"], "refresh", wire.digest(self.sealed))
            self.sealed, self.sealed_sig = body["sealed"], body["sealed_sig"]
        self.access_sealed, self.access_sig = body["access_sealed"], body["access_sig"]
        return {"sealed_digest": wire.digest(self.sealed)}

    def _reseal(self, path, body):
        self.keeper_puts.append(body)
        if body["expect"] != wire.digest(self.sealed):
            raise _problem("PUT", path, 409, "zk_value_changed")
        self.check_write(path, body["sealed"], body["sealed_sig"], "refresh", wire.digest(self.sealed))
        if self.access_sealed:
            self.check_write(path, body["access_sealed"], body["access_sig"], "access", wire.digest(self.access_sealed))
        self.sealed, self.sealed_sig = body["sealed"], body["sealed_sig"]
        self.access_sealed, self.access_sig = body["access_sealed"], body["access_sig"]
        return {}

    def check_write(self, path, value, sig, name, expect):
        """``tokens.check_write`` + ``_check_write_v3`` for this machine, by the reference."""
        if not isinstance(value, str) or not value.startswith("zks3:") or not isinstance(sig, dict) or sig.get("v") != 3:
            raise _problem("PUT", path, 422, "wrong_format")
        keys = {(r["kind"], r["target"]): r for r in self.rows}
        allowed = set(keys)
        given = {(e["kind"], e["target"]) for e in self.ref.sealed_entries(value)}
        keep_ = {(e["kind"], e["target"]) for e in self.ref.sealed_entries(self.sealed)} & allowed
        if given - allowed:
            raise _problem("PUT", path, 422, "foreign_reader")
        if keep_ - given:
            raise _problem("PUT", path, 422, "zk_rewrap_required")
        for e in self.ref.sealed_entries(value):
            r = keys[(e["kind"], e["target"])]
            if e["alg"] != r["alg"] or (r["alg"] == zk.ALG_RSA_OAEP and e["kid"] != self.ref.kid(r["public_jwk"])):
                raise _problem("PUT", path, 422, "zk_wrong_key_alg")
        by, me = sig["by"], self._you()
        listed = self.ref.signed_entries(value)
        if by["kind"] != "device" or by["target"] != me["target"] or sig["expect"] != expect \
                or self.ref.kid(by["public_jwk"]) != by["target"] or any(e not in sig["entries"] for e in listed) \
                or sig["sig_alg"] != me["sig_alg"]:
            raise _problem("PUT", path, 422, "bad_writer_sig")
        msg = self.ref.envelope_msg(BINDING, name, by, sig["sig_alg"], sig["expect"], sig["entries"])
        if not self.ref.zk3.verify(sig["sig_alg"], by["public_jwk"], msg, zk.unb64u(sig["sig"])):
            raise _problem("PUT", path, 422, "bad_writer_sig")
        if by["target"] not in self.statement["my_computers"] and not any(
                e["target"] == by["target"] for e in self.endorsements):
            raise _problem("PUT", path, 422, "bad_writer_sig")


class Http:
    def __init__(self):
        self.refreshes = 0
        self.answer = {"access_token": NEW_ACCESS, "scope": "api"}

    def __call__(self, url, form, *, timeout):
        self.refreshes += 1
        assert form["refresh_token"] == REFRESH
        return HttpResponse(200, self.answer)


@pytest.fixture(autouse=True)
def _pins_file(monkeypatch, tmp_path):
    monkeypatch.setattr(trust, "PINS_FILE", tmp_path / "connection-pins.json")


@pytest.fixture
def web(ref):
    return FakeWeb(ref)


@pytest.fixture
def http():
    return Http()


def _token(web, http, *, ecdh=BOX, rsa=BOX_RSA, pins=None, **over):
    clock = Clock()
    kw = {"provider": "salesforce", "min_life": 300, "call": web, "ecdh": ecdh, "pins": {} if pins is None else pins,
          "sleep": clock.sleep, "monotonic": clock.monotonic, "http": http, "rsa": rsa, **over}
    return access.access_token(PATHS, **kw)


def _open_as(ref, value, name, kind, target, priv) -> dict:
    return json.loads(ref.zk3.open_sealed_value(value, BINDING, name, kind, target, priv))


def _algs(value) -> dict:
    return {(e["kind"], e["target"]): e["alg"] for e in wire_v3.sealed_entries(value)}


# ── reading ──────────────────────────────────────────────────────────────────────────

def test_a_live_v3_access_token_is_read_with_the_machines_rsa_key_and_pinned_as_v3(web, http):
    web.seal_access(_access_plain(), writer=PEER)  # the es256 writer: a computer with no RSA key yet
    pins: dict = {}
    out = _token(web, http, pins=pins)
    assert out["access_token"] == OLD_ACCESS and http.refreshes == 0
    assert pins[CONN] == {"owner_jkt": OWNER_JKT, "version": 3, "v": 3}
    assert json.loads(trust.PINS_FILE.read_text())[CONN]["v"] == 3


def test_a_machine_with_no_rsa_key_reads_its_ecdh_es_entry(web, http):
    web.you = PEER
    web.seal_access(_access_plain())
    assert _token(web, http, ecdh=PEER, rsa=None)["access_token"] == OLD_ACCESS


def test_the_rsa_key_is_loaded_from_this_machines_store_only_for_v3(web, http, monkeypatch):
    loads = []
    monkeypatch.setattr(trust_v3, "load_rsa", lambda ecdh: loads.append(ecdh) or BOX_RSA)
    web.seal_access(_access_plain())
    assert _token(web, http, rsa=access.LOAD)["access_token"] == OLD_ACCESS
    assert loads == [BOX]


def test_canopy_webs_own_write_is_read_when_the_statement_names_both_its_keys(ref, http):
    web = FakeWeb(ref, canopy_web=True)
    web.access_sealed, web.access_sig = _cw_seal("access", _access_plain(), web.rows)
    assert _token(web, http)["access_token"] == OLD_ACCESS


def test_a_vouched_for_machine_may_write_by_an_es256_or_rsa_endorsement(ref, http, stranger):
    for by in ("ec", "rsa"):
        web = FakeWeb(ref)
        web.rows.append(_rsa_row(stranger, "agent box"))
        web.endorsements = [_endorsement(stranger.kid, zk.ALG_RSA_OAEP, by=by)]
        web.seal_access(_access_plain(), writer=stranger)
        assert _token(web, http)["access_token"] == OLD_ACCESS


# ── refusing ─────────────────────────────────────────────────────────────────────────

def _refused(web, http, *, code=None, **kw) -> str:
    with pytest.raises(CredError) as e:
        _token(web, http, **kw)
    assert "refused this connection's material" in str(e.value)
    if code:
        assert code in str(e.value)
    return str(e.value)


def test_an_unendorsed_machine_may_not_write(web, http, stranger):
    web.seal_access(_access_plain(), writer=stranger)
    _refused(web, http, code="bad-writer")


def test_an_endorsement_for_an_agent_the_statement_does_not_list_or_of_another_alg_vouches_for_nothing(
        web, http, stranger):
    for e in (_endorsement(stranger.kid, zk.ALG_RSA_OAEP, agent="13"), _endorsement(stranger.kid, zk.ALG_ECDH_ES),
              {**_endorsement(stranger.kid, zk.ALG_RSA_OAEP), "sig": _endorsement(PEER.jkt, zk.ALG_ECDH_ES)["sig"]}):
        web.endorsements = [e]
        web.seal_access(_access_plain(), writer=stranger)
        _refused(web, http, code="bad-writer")


def test_canopy_web_may_not_write_unless_the_statement_names_it(web, http):
    web.access_sealed, web.access_sig = _cw_seal("access", _access_plain(), web.rows)
    _refused(web, http, code="bad-writer")


def test_canopy_webs_recipient_kid_signed_by_another_key_is_refused(ref, http, stranger):
    web = FakeWeb(ref, canopy_web=True)
    value, sig = _device_seal("access", _access_plain(), web.rows, stranger)
    by = {"kind": "device", "target": CW_KID, "public_jwk": _pub(stranger)}
    msg = wire_v3.envelope_msg(BINDING, "access", by, zk.SIG_RSA_PSS, "", sig["entries"])
    web.access_sealed, web.access_sig = value, {**sig, "by": by, "sig": zk.b64u(stranger.sign(msg))}
    _refused(web, http, code="bad-writer")


def test_a_bad_signature_is_refused(web, http):
    web.seal_access(_access_plain(), writer=PEER)
    raw = bytearray(zk.unb64u(web.access_sig["sig"]))
    raw[5] ^= 1
    web.access_sig = {**web.access_sig, "sig": zk.b64u(bytes(raw))}
    _refused(web, http, code="bad-sig")


def test_a_statement_not_signed_by_the_owners_rsa_key_is_refused(web, http, stranger):
    web.signer = CW_SIGNER
    _refused(web, http, code="bad-statement-sig")


def test_an_owner_rsa_key_the_owners_p256_key_did_not_bind_is_refused(web, http, stranger):
    web.owner_rsa = {"kid": stranger.kid, "public_jwk": _pub(stranger), "binding": OWNER_BINDING}
    _refused(web, http, code="bad-owner-key")
    web.owner_rsa = None
    _refused(web, http, code="bad-owner-key")


def test_v3_material_must_be_a_v3_statement_and_zks3(ref, web, http):
    web.statement = {k: v for k, v in web.statement.items() if k not in ("by_kid", "sig_alg")} | {"v": 1}
    _refused(web, http, code="wrong-format")


def test_a_v3_connection_served_as_v1_after_this_box_read_it_as_v3_is_refused(web, http):
    pins: dict = {}
    web.seal_access(_access_plain())
    _token(web, http, pins=pins)
    v1 = {"account_id": ACCOUNT, "agents": ["12"], "connection": CONN, "endorsers": [], "my_computers": [],
          "v": 1, "version": 4}
    with pytest.raises(trust.TrustError) as e:
        trust._check_pin(pins[CONN], owner_jkt=OWNER_JKT, version=v1["version"])
    assert e.value.code == "statement-downgrade"
    with pytest.raises(trust.TrustError) as e:
        trust.record_pin(v1, owner_jkt=OWNER_JKT, pins=pins)
    assert e.value.code == "statement-downgrade"


def test_a_v3_statement_cannot_roll_back_its_version(web, http):
    pins = {CONN: {"owner_jkt": OWNER_JKT, "version": 4, "v": 3}}
    _refused(web, http, pins=pins, code="statement-rollback")


def test_an_envelope_for_another_machine_is_not_for_me(web, http, stranger):
    _refused(web, http, rsa=stranger, ecdh=_ecdh(), code="not-for-me")


# ── refreshing and writing back ──────────────────────────────────────────────────────

def test_a_refresh_writes_back_zks3_signed_rsa_pss_by_this_machine(ref, web, http):
    web.seal_access(_access_plain(expires_in=10), writer=PEER)
    stored_access = web.access_sealed
    out = _token(web, http)
    assert out["access_token"] == NEW_ACCESS and http.refreshes == 1
    put = web.puts[0]
    sig = put["access_sig"]
    assert put["access_sealed"].startswith("zks3:") and put["rotated"] is False and "sealed" not in put
    assert sig["v"] == 3 and sig["sig_alg"] == zk.SIG_RSA_PSS and sig["expect"] == wire.digest(stored_access)
    assert sig["by"] == {"kind": "device", "target": BOX_RSA.kid, "public_jwk": BOX_RSA.public_jwk}
    assert _algs(put["access_sealed"]) == {("member", OWNER_ID): zk.ALG_RSA_OAEP, ("device", BOX_RSA.kid):
                                           zk.ALG_RSA_OAEP, ("device", PEER.jkt): zk.ALG_ECDH_ES}
    plain = _open_as(ref, put["access_sealed"], "access", "member", OWNER_ID, OWNER_RSA)
    assert plain["access_token"] == NEW_ACCESS and plain["owner_key"] == OWNER_JKT and plain["v"] == 1
    for kind, target in (("member", OWNER_ID), ("device", PEER.jkt)):
        assert ref.verify_writer_sig(BINDING, "access", put["access_sealed"], sig, kind, target, BOX_RSA.kid)


def test_a_rotated_refresh_token_is_written_back_v3_too(ref, web, http):
    http.answer = {"access_token": NEW_ACCESS, "refresh_token": ROTATED}
    stored = web.sealed
    _token(web, http)
    put = web.puts[0]
    assert put["rotated"] is True and put["sealed"].startswith("zks3:")
    assert put["sealed_sig"]["expect"] == wire.digest(stored) and put["sealed_sig"]["v"] == 3
    assert _open_as(ref, put["sealed"], "refresh", "member", OWNER_ID, OWNER_RSA)["refresh_token"] == ROTATED


def test_a_machine_with_no_rsa_key_signs_es256_with_its_p256_key(ref, web, http):
    web.you = PEER
    _token(web, http, ecdh=PEER, rsa=None)
    sig = web.puts[0]["access_sig"]
    assert sig["sig_alg"] == zk.SIG_ES256 and sig["by"]["target"] == PEER.jkt
    assert ref.verify_writer_sig(BINDING, "access", web.puts[0]["access_sealed"], sig, "member", OWNER_ID, PEER.jkt)


def test_a_key_store_that_cannot_sign_refuses_before_the_provider_is_called(web, http):
    with pytest.raises(CredError) as e:
        _token(web, http, rsa=NO_SIGN_RSA)
    assert "cannot-sign" in str(e.value) and http.refreshes == 0 and web.puts == []
    assert web.lease_id is None  # given up


def test_a_cloud_box_refuses_to_seal_to_an_unendorsed_machine_canopy_web_lists(web, http, stranger):
    web.rows.append(_rsa_row(stranger, "stranger"))
    with pytest.raises(CredError) as e:
        _token(web, http, reseals_for_others=True)
    assert trust.UNENDORSED in str(e.value) and http.refreshes == 0


def test_a_cloud_box_seals_to_an_endorsed_waiting_machine(ref, web, http, stranger):
    web.rows.append(_rsa_row(stranger, "agent box"))
    web.endorsements = [_endorsement(stranger.kid, zk.ALG_RSA_OAEP)]
    _token(web, http, reseals_for_others=True)
    assert ("device", stranger.kid) in _algs(web.puts[0]["access_sealed"])


def test_a_laptop_seals_only_to_who_holds_it_now(web, http, stranger):
    web.rows.append(_rsa_row(stranger, "agent box"))
    web.endorsements = [_endorsement(stranger.kid, zk.ALG_RSA_OAEP)]
    _token(web, http)
    assert ("device", stranger.kid) not in _algs(web.puts[0]["access_sealed"])


def test_canopy_web_wrongly_naming_an_alg_is_refused_before_a_refresh(web, http):
    web.rows = [OWNER_ROW, _rsa_row(BOX_RSA), {**_ec_row(PEER), "alg": zk.ALG_RSA_OAEP}]
    with pytest.raises(CredError):
        _token(web, http, reseals_for_others=True)
    assert http.refreshes == 0


def test_a_v1_connection_is_written_v1_and_never_loads_an_rsa_key(monkeypatch):
    from tests import test_connection_access as v1

    monkeypatch.setattr(trust_v3, "load_rsa", lambda ecdh: pytest.fail("a v1 read loaded the RSA key"))
    clock = v1.Clock()
    web = v1.FakeWeb(clock)
    out = access.access_token(v1.PATHS, provider="salesforce", min_life=300, call=web, ecdh=v1.BOX, pins={},
                              sleep=clock.sleep, monotonic=clock.monotonic, http=v1.Http(web, clock))
    assert out["access_token"] == v1.NEW_ACCESS
    assert web.puts[0]["access_sealed"].startswith("zks1:") and "macs" in web.puts[0]["access_sig"]
    assert "v3" not in web.material()


# ── the keeper ───────────────────────────────────────────────────────────────────────

def _keep(web, *, ecdh=BOX, rsa=BOX_RSA, pins=None):
    return keep.keep_connection(web.keeper_work(), runner_id=RID, pins={} if pins is None else pins, call=web,
                                ecdh=ecdh, rsa=rsa)


def test_a_keeper_reseals_a_v3_connection_for_a_waiting_machine(ref, web, stranger, stranger_priv):
    web.seal_access(_access_plain(), writer=PEER)
    web.rows.append(_rsa_row(stranger, "agent box"))
    web.endorsements = [_endorsement(stranger.kid, zk.ALG_RSA_OAEP)]
    web.waiting = [stranger.kid]
    before = web.sealed
    res = _keep(web)
    assert not res.error and res.granted and stranger.kid[:16] in res.granted[0]
    body = web.keeper_puts[0]
    assert body["expect"] == wire.digest(before)
    for name, value, sig in (("refresh", body["sealed"], body["sealed_sig"]),
                             ("access", body["access_sealed"], body["access_sig"])):
        assert value.startswith("zks3:") and sig["v"] == 3 and sig["by"]["target"] == BOX_RSA.kid
        assert set(_algs(value)) == {("member", OWNER_ID), ("device", BOX_RSA.kid), ("device", PEER.jkt),
                                     ("device", stranger.kid)}
        plain = json.loads(ref.zk3.open_sealed_value(value, BINDING, name, "device", stranger.kid, stranger_priv))
        assert plain["owner_key"] == OWNER_JKT
        assert ref.verify_writer_sig(BINDING, name, value, sig, "device", stranger.kid, BOX_RSA.kid)


def test_a_keeper_leaves_an_unendorsed_waiting_machine_waiting(web, stranger):
    web.rows.append(_rsa_row(stranger, "stranger"))
    web.waiting = [stranger.kid]
    res = _keep(web)
    assert web.keeper_puts == [] and not res.error
    assert any(trust.UNENDORSED in s for s in res.skipped)


def test_a_keeper_that_cannot_sign_writes_nothing_and_says_why(web, stranger):
    web.rows.append(_rsa_row(stranger, "agent box"))
    web.endorsements = [_endorsement(stranger.kid, zk.ALG_RSA_OAEP)]
    web.waiting = [stranger.kid]
    res = _keep(web, rsa=NO_SIGN_RSA)
    assert web.keeper_puts == [] and "cannot-sign" in res.error


def test_a_keeper_refuses_a_forged_v3_writer(web, stranger):
    web.seal_access(_access_plain(), writer=stranger)
    web.waiting = [PEER.jkt]
    res = _keep(web)
    assert web.keeper_puts == [] and "bad-writer" in res.error
