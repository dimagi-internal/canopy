"""Connections v3, client side: the CLI reproduces canopy-web's NORMATIVE vectors.

``fixtures/vault_zk/connections_v3_reference.py`` and ``connections_v3_vectors.json`` are verbatim
copies of canopy-web ``docs/vault/connections-v3/`` (the reference loads ``../zk-v3/zk_v3_reference.py``,
so the tests lay both out that way). RSA-OAEP and RSA-PSS are randomized; the vectors pin OAEP
seeds and PSS salts in the reference only. So, as the reference says, the CLI checks the decrypt
and verify side: it opens every entry to the plaintext, derives canopy-web's KEK, accepts every
signature and refuses it once a signed field changes. Every message it signs is compared byte for
byte, and re-signed under the vector's pinned salt to give the vector's signature exactly.
"""
from __future__ import annotations

import importlib.util
import json
import shutil
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from orchestrator import device_key
from orchestrator import vault_zk as zk
from orchestrator.connections import wire, wire_v3
from orchestrator.connections.wire import WireError

FIXTURES = Path(__file__).parent / "fixtures" / "vault_zk"
V = json.loads((FIXTURES / "connections_v3_vectors.json").read_text(encoding="utf-8"))
K, ENV, ST, CW_ST = V["keys"], V["envelope"], V["statement"], V["statement_canopy_web"]
BINDING, SEALED = ENV["binding"], ENV["sealed"]
PLAIN = json.loads(ENV["plaintext"])
WRITERS = {"device": ENV["device_writer"]["sig"], "member": ENV["member_writer"]["sig"],
           "canopy_web": ENV["canopy_web_writer"]["sig"]}
TRUSTED = {"device": K["machine"]["kid"], "member": K["owner"]["kid"], "canopy_web": K["canopy_web_signer"]["kid"]}
SALTS = {"device": "test-connections-v3-pss-device", "member": "test-connections-v3-pss-member",
         "canopy_web": "test-connections-v3-pss-canopy-web"}


@pytest.fixture(scope="module")
def ref(tmp_path_factory):
    """The reference, laid out as in canopy-web so its import of zk-v3 resolves."""
    root = tmp_path_factory.mktemp("vault")
    (root / "zk-v3").mkdir()
    (root / "connections-v3").mkdir()
    shutil.copy(FIXTURES / "zk_v3_reference.py", root / "zk-v3" / "zk_v3_reference.py")
    shutil.copy(FIXTURES / "connections_v3_reference.py", root / "connections-v3" / "connections_v3_reference.py")
    spec = importlib.util.spec_from_file_location("_connections_v3_reference",
                                                  root / "connections-v3" / "connections_v3_reference.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _priv(name: str):
    return serialization.load_der_private_key(zk.unb64u(K[name]["pkcs8_b64u"]), password=None)


def _rsa(name: str) -> device_key.RsaKey:
    pem = _priv(name).private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption())
    return device_key._sw_rsa_key(pem)


def _ecdh(scalar_hex: str) -> device_key.EcdhKey:
    pem = ec.derive_private_key(int(scalar_hex, 16), ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    return device_key._sw_ecdh_key(pem)


MACHINE, CANOPY_WEB, OWNER = _rsa("machine"), _rsa("canopy_web"), _rsa("owner")
ENCLAVE = _ecdh(K["secure_enclave"]["priv_scalar_hex"])


def _signer_of(key) -> wire_v3.Signer:
    if isinstance(key, device_key.RsaKey):
        return wire_v3.Signer(key.kid, key.public_jwk, zk.SIG_RSA_PSS, key.sign)
    return wire_v3.Signer(key.jkt, wire_v3.public_jwk(key.public_jwk), zk.SIG_ES256, key.sign)


# ── keys ─────────────────────────────────────────────────────────────────────────────

def test_the_vector_keys_are_named_by_their_kids():
    for name, key in (("machine", MACHINE), ("canopy_web", CANOPY_WEB), ("owner", OWNER)):
        assert key.kid == K[name]["kid"] == wire_v3.kid_of(K[name]["public_jwk"])
        assert key.public_jwk == K[name]["public_jwk"]
    assert ENCLAVE.jkt == K["secure_enclave"]["kid"] == wire_v3.kid_of(K["secure_enclave"]["public_jwk"])
    assert wire_v3.kid_of(K["owner_ec"]["public_jwk"]) == K["owner_ec"]["jkt"]


def test_public_jwk_takes_exactly_rsa_4096_or_p256():
    assert wire_v3.public_jwk(K["owner"]["public_jwk"]) == K["owner"]["public_jwk"]
    for bad in ({**K["owner"]["public_jwk"], "d": "x"}, {**K["owner"]["public_jwk"], "e": "AQAA"},
                K["owner"]["private_jwk"], {"kty": "RSA", "n": "AQAB", "e": "AQAB"}, None, "x"):
        with pytest.raises(ValueError):
            wire_v3.public_jwk(bad)
    assert wire_v3.kid_of({"kty": "oct", "k": "x"}) == ""


# ── 3. the grant statement ───────────────────────────────────────────────────────────

def test_the_statement_message_is_the_vectors_byte_for_byte():
    assert wire_v3.statement_msg(ST["statement"]).decode() == ST["msg"]
    assert wire_v3.statement_msg(CW_ST["statement"]).decode() == CW_ST["msg"]


def test_the_statement_signatures_verify_and_reproduce_under_the_pinned_salt(ref):
    owner = K["owner"]["public_jwk"]
    assert wire_v3.verify_statement(ST["statement"], ST["sig"], owner)
    assert wire_v3.verify_statement(CW_ST["statement"], CW_ST["sig"], owner)
    for st, sig, salt in ((ST["statement"], ST["sig"], "test-connections-v3-pss-statement"),
                          (CW_ST["statement"], CW_ST["sig"], "test-connections-v3-pss-statement-cw")):
        again = ref.zk3.sign(zk.SIG_RSA_PSS, _priv("owner"), wire_v3.statement_msg(st).decode(),
                             pss_salt=ref.zk3._h(salt))
        assert zk.b64u(again) == sig


def test_a_statement_refuses_every_changed_field_and_another_key():
    st, sig, owner = ST["statement"], ST["sig"], K["owner"]["public_jwk"]
    for bad in ({**st, "agents": ["12"]}, {**st, "version": 5}, {**st, "my_computers": []},
                {**st, "connection": "x"}, {**st, "endorsers": []}, {**st, "v": 1},
                {**st, "sig_alg": zk.SIG_ES256}, {**st, "by_kid": K["machine"]["kid"]}):
        assert not wire_v3.verify_statement(bad, sig, owner)
    assert not wire_v3.verify_statement(st, sig, K["machine"]["public_jwk"])
    assert not wire_v3.verify_statement(st, sig, K["owner_ec"]["public_jwk"])
    assert not wire_v3.verify_statement(st, sig[:-2], owner)
    assert not wire_v3.verify_statement(CW_ST["statement"], ST["sig"], owner)  # canopy_web is signed


def test_the_canopy_web_statement_must_fail_cases_are_refused_by_shape():
    for name, bad in CW_ST["must_fail"].items():
        with pytest.raises(WireError) as e:
            wire_v3.statement_shape(bad)
        assert e.value.code == "bad-statement", name


def test_check_statement_names_this_connection_and_account():
    st = ST["statement"]
    assert wire_v3.check_statement(st, connection_id=st["connection"].upper(), account_id=st["account_id"]) is st
    for conn, account in (("00000000-0000-4000-8000-000000000000", st["account_id"]), (st["connection"], "other")):
        with pytest.raises(WireError):
            wire_v3.check_statement(st, connection_id=conn, account_id=account)
    with pytest.raises(WireError):
        wire_v3.statement_shape({**st, "extra": 1})


# ── 2. envelopes ─────────────────────────────────────────────────────────────────────

def test_the_envelope_digest_and_entries_are_the_vectors():
    assert wire.digest(SEALED) == ENV["sealed_digest"]
    entries = wire_v3.sealed_entries(SEALED)
    assert [{"kind": e["kind"], "target": e["target"], "alg": e["alg"], "digest": wire_v3.entry_digest(e)}
            for e in entries] == ENV["entries"]


def test_canopy_webs_entry_derives_the_vectors_kek():
    cw = ENV["canopy_web_entry"]
    entry = next(e for e in wire_v3.sealed_entries(SEALED) if e["target"] == K["canopy_web"]["kid"])
    assert zk.v3_info(zk.seal_info(BINDING, "refresh", 0, "device", K["canopy_web"]["kid"]), zk.ALG_RSA_OAEP) \
        == cw["info"]
    secret = CANOPY_WEB.decrypt(zk.unb64u(entry["wk"]))
    assert secret.hex() == cw["oaep_secret_hex"]
    assert zk.rsa_kek(secret, zk.unb64u(entry["wk"]), CANOPY_WEB.kid, cw["info"]).hex() == cw["kek_hex"]


@pytest.mark.parametrize("writer", sorted(WRITERS))
def test_every_device_opens_its_entry_under_every_writer(writer):
    sig = WRITERS[writer]
    for keys in ({"RSA": MACHINE, "EC": None}, {"RSA": CANOPY_WEB, "EC": None}, {"RSA": None, "EC": ENCLAVE}):
        plain, by = wire_v3.open_envelope(SEALED, sig, binding=BINDING, name="refresh", keys=keys)
        assert plain == PLAIN
        assert by == sig["by"] and wire_v3.kid_of(by["public_jwk"]) == TRUSTED[writer]


def test_the_owner_opens_the_member_entry():
    entry = next(e for e in wire_v3.sealed_entries(SEALED) if e["kind"] == "member")
    info = zk.v3_info(zk.seal_info(BINDING, "refresh", 0, "member", "7"), entry["alg"])
    assert zk.open_envelope(entry, info, zk.value_aad(BINDING, "refresh", 0), {"RSA": OWNER}).decode() \
        == ENV["plaintext"]


def test_an_envelope_opens_only_under_its_binding_name_and_key():
    sig = WRITERS["device"]
    other = wire.binding_id("00000000-0000-4000-8000-000000000000")
    for kw in ({"binding": other, "name": "refresh", "keys": {"RSA": MACHINE}},
               {"binding": BINDING, "name": "access", "keys": {"RSA": MACHINE}},
               {"binding": BINDING, "name": "refresh", "keys": {"RSA": OWNER}},
               {"binding": BINDING, "name": "refresh", "keys": {}}):
        with pytest.raises(WireError):
            wire_v3.open_envelope(SEALED, sig, **kw)


# ── 4. writer signatures ─────────────────────────────────────────────────────────────

def test_the_device_writers_message_is_the_vectors_byte_for_byte():
    sig = WRITERS["device"]
    assert wire_v3.signed_entries(SEALED) == sig["entries"]
    msg = wire_v3.envelope_msg(BINDING, "refresh", sig["by"], sig["sig_alg"], sig["expect"], sig["entries"])
    assert msg.decode() == ENV["device_writer"]["msg"]


@pytest.mark.parametrize("writer", sorted(WRITERS))
def test_each_writer_signature_reproduces_under_its_pinned_salt(ref, writer):
    sig = WRITERS[writer]
    priv = _priv({"device": "machine", "member": "owner", "canopy_web": "canopy_web_signer"}[writer])
    msg = wire_v3.envelope_msg(BINDING, "refresh", sig["by"], sig["sig_alg"], sig["expect"],
                               wire_v3.signed_entries(SEALED))
    assert zk.b64u(ref.zk3.sign(zk.SIG_RSA_PSS, priv, msg.decode(), pss_salt=ref.zk3._h(SALTS[writer]))) == sig["sig"]
    assert wire_v3.check_writer_sig(SEALED, sig) is sig
    assert wire_v3.signature_verifies(sig, binding=BINDING, name="refresh")


@pytest.mark.parametrize("writer", sorted(WRITERS))
def test_a_writer_signature_refuses_every_changed_field(writer):
    sig = WRITERS[writer]
    keys = {"RSA": MACHINE}
    with pytest.raises(WireError):
        wire_v3.open_envelope(SEALED, sig, binding=BINDING, name="access", keys=keys)
    for bad in ({**sig, "expect": ""}, {**sig, "by": {**sig["by"], "target": "x" * 43}},
                {**sig, "sig": zk.b64u(b"\0" * 512)},
                {**sig, "by": {**sig["by"], "kind": "device" if writer == "member" else "member"}}):
        with pytest.raises(WireError) as e:
            wire_v3.open_envelope(SEALED, bad, binding=BINDING, name="refresh", keys=keys)
        assert e.value.code == "bad-sig"
    for bad in ({**sig, "sig_alg": zk.SIG_ES256}, {**sig, "entries": sig["entries"][1:]},
                {**sig, "entries": list(reversed(sig["entries"]))}, {**sig, "v": 1},
                {k: v for k, v in sig.items() if k != "expect"}, {**sig, "macs": []}):
        with pytest.raises(WireError) as e:
            wire_v3.open_envelope(SEALED, bad, binding=BINDING, name="refresh", keys=keys)
        assert e.value.code == "bad-sig"


def test_a_missing_or_v1_writer_sig_is_refused():
    with pytest.raises(WireError) as e:
        wire_v3.open_envelope(SEALED, None, binding=BINDING, name="refresh", keys={"RSA": MACHINE})
    assert e.value.code == "unsigned"
    v1 = {"by": WRITERS["device"]["by"], "expect": "", "macs": []}
    with pytest.raises(WireError):
        wire_v3.open_envelope(SEALED, v1, binding=BINDING, name="refresh", keys={"RSA": MACHINE})


def test_after_keep_only_each_kept_reader_still_opens_and_verifies():
    kept = ENV["kept_for_canopy_web_and_owner"]
    assert {(e["kind"], e["target"]) for e in wire_v3.sealed_entries(kept)} \
        == {("device", K["canopy_web"]["kid"]), ("member", "7")}
    for writer in ("device", "member"):
        plain, _ = wire_v3.open_envelope(kept, WRITERS[writer], binding=BINDING, name="refresh",
                                         keys={"RSA": CANOPY_WEB})
        assert plain == PLAIN
    with pytest.raises(WireError) as e:
        wire_v3.open_envelope(kept, WRITERS["device"], binding=BINDING, name="refresh", keys={"RSA": MACHINE})
    assert e.value.code == "not-for-me"


def test_a_malformed_zks3_value_is_refused_without_a_crash():
    body = json.loads(zk.unb64u(SEALED[5:]))
    for bad_body in ({**body, "kv": 1}, {**body, "v": 2}, {**body, "r": []}, {**body, "x": 1},
                     {**body, "r": [{**body["r"][0], "extra": "x"}]},
                     {**body, "r": [{**body["r"][0], "alg": "rsa-oaep-2048"}]},
                     {**body, "r": [body["r"][0], body["r"][0]]}):
        bad = zk.SEALED_V3_PREFIX + zk.b64u(json.dumps(bad_body).encode())
        with pytest.raises(WireError) as e:
            wire_v3.sealed_entries(bad)
        assert e.value.code == "bad-envelope"
    for bad in ("zks1:" + SEALED[5:], "zks3:!!", "", None, 3):
        with pytest.raises(WireError):
            wire_v3.sealed_entries(bad)


# ── this CLI as a writer ─────────────────────────────────────────────────────────────

RECIPIENTS = [("device", MACHINE.kid, MACHINE.public_jwk, zk.ALG_RSA_OAEP),
              ("device", CANOPY_WEB.kid, CANOPY_WEB.public_jwk, zk.ALG_RSA_OAEP),
              ("device", ENCLAVE.jkt, wire_v3.public_jwk(ENCLAVE.public_jwk), zk.ALG_ECDH_ES),
              ("member", "7", OWNER.public_jwk, zk.ALG_RSA_OAEP)]


@pytest.mark.parametrize("who", ["rsa", "es256"])
def test_what_this_cli_writes_the_reference_opens_and_verifies(ref, who):
    signer = _signer_of(MACHINE if who == "rsa" else ENCLAVE)
    expect = ENV["sealed_digest"]
    value, sig = wire_v3.seal_envelope(BINDING, "refresh", PLAIN, RECIPIENTS, signer=signer, expect=expect)
    assert value.startswith("zks3:") and set(sig) == {"v", "by", "sig_alg", "expect", "entries", "sig"}
    assert sig["by"] == {"kind": "device", "target": signer.target, "public_jwk": signer.public_jwk}
    assert sig["sig_alg"] == (zk.SIG_RSA_PSS if who == "rsa" else zk.SIG_ES256) and sig["expect"] == expect
    assert sig["entries"] == ref.signed_entries(value)
    assert [(e["kind"], e["target"], e["alg"]) for e in ref.sealed_entries(value)] \
        == [(k, t, a) for k, t, _, a in RECIPIENTS]
    for _, kind, target, priv in (("m", "device", MACHINE.kid, _priv("machine")),
                                  ("c", "device", CANOPY_WEB.kid, _priv("canopy_web")),
                                  ("s", "device", ENCLAVE.jkt, ref.zk3._ec(K["secure_enclave"]["priv_scalar_hex"])),
                                  ("o", "member", "7", _priv("owner"))):
        assert json.loads(ref.zk3.open_sealed_value(value, BINDING, "refresh", kind, target, priv)) == PLAIN
        if who == "rsa":
            assert ref.verify_writer_sig(BINDING, "refresh", value, sig, kind, target, MACHINE.kid)
    msg = ref.envelope_msg(BINDING, "refresh", sig["by"], sig["sig_alg"], expect, sig["entries"])
    assert ref.zk3.verify(sig["sig_alg"], signer.public_jwk, msg, zk.unb64u(sig["sig"]))
    plain, by = wire_v3.open_envelope(value, sig, binding=BINDING, name="refresh", keys={"RSA": CANOPY_WEB})
    assert plain == PLAIN and by == sig["by"]


def test_a_writer_signs_with_the_key_its_target_names():
    good = _signer_of(MACHINE)
    for bad in (wire_v3.Signer(CANOPY_WEB.kid, MACHINE.public_jwk, zk.SIG_RSA_PSS, MACHINE.sign),
                wire_v3.Signer(MACHINE.kid, MACHINE.public_jwk, zk.SIG_ES256, MACHINE.sign),
                wire_v3.Signer(MACHINE.kid, {"kty": "oct"}, zk.SIG_RSA_PSS, MACHINE.sign)):
        with pytest.raises(WireError) as e:
            wire_v3.seal_envelope(BINDING, "refresh", PLAIN, RECIPIENTS, signer=bad, expect="")
        assert e.value.code == "bad-writer"
    wire_v3.seal_envelope(BINDING, "refresh", PLAIN, RECIPIENTS, signer=good, expect="")


def test_a_recipient_is_named_by_the_kid_of_the_key_its_alg_needs():
    signer = _signer_of(MACHINE)
    for bad in ([("device", MACHINE.kid, MACHINE.public_jwk, zk.ALG_ECDH_ES)],
                [("device", ENCLAVE.jkt, MACHINE.public_jwk, zk.ALG_RSA_OAEP)],
                [("device", "x" * 43, MACHINE.public_jwk, zk.ALG_RSA_OAEP)],
                [("member", "07", OWNER.public_jwk, zk.ALG_RSA_OAEP)],
                [("agent", "7", OWNER.public_jwk, zk.ALG_RSA_OAEP)],
                [RECIPIENTS[0], RECIPIENTS[0]], [], [("device", MACHINE.kid, MACHINE.public_jwk, "ecdh-es+mlkem1024")]):
        with pytest.raises(WireError) as e:
            wire_v3.seal_envelope(BINDING, "refresh", PLAIN, bad, signer=signer, expect="")
        assert e.value.code == "bad-recipient"


def test_a_key_store_that_cannot_sign_refuses_as_a_device_key_error():
    no_sign = device_key.RsaKey("aws-kms", MACHINE.public_jwk, MACHINE.decrypt, "aws-kms")
    assert not no_sign.can_sign and MACHINE.can_sign and ENCLAVE.can_sign
    signer = wire_v3.Signer(no_sign.kid, no_sign.public_jwk, zk.SIG_RSA_PSS, no_sign.sign)
    with pytest.raises(WireError) as e:
        wire_v3.seal_envelope(BINDING, "refresh", PLAIN, RECIPIENTS, signer=signer, expect="")
    assert e.value.code == "device-key"


# ── what canopy-web's browser writes (connections_v3_browser_share.json, verbatim) ───

def test_the_owners_browser_share_verifies_and_opens_here():
    from orchestrator.connections import trust_v3

    b = json.loads((FIXTURES / "connections_v3_browser_share.json").read_text(encoding="utf-8"))
    share, keys = b["share"], b["keys"]
    rsa_jwk, ec_jwk, owner = keys["owner_rsa"]["public_jwk"], keys["owner_ec"]["public_jwk"], b["users"]["owner"]
    assert zk.verify_rsa_binding(owner, ec_jwk, rsa_jwk, keys["owner_rsa"]["binding"])
    assert wire_v3.statement_msg(share["statement"]).decode() == b["msg"]
    assert wire_v3.verify_statement(share["statement"], share["sig"], rsa_jwk)
    material = {"id": b["connection"], "account_id": b["account_id"], "binding": wire.binding_id(b["connection"]),
                "statement": share["statement"], "statement_sig": share["sig"],
                "owner": {"user_id": owner, "public_jwk": ec_jwk},
                "v3": {"owner_rsa": keys["owner_rsa"], "recipients": [], "server": None, "you": None}}
    statement, owner_key = trust_v3.verified_statement(material, owner_jkt=keys["owner_ec"]["jkt"], pins={})
    plain, by = wire_v3.open_envelope(share["sealed"], share["sealed_sig"], binding=material["binding"],
                                      name="refresh", keys={"RSA": CANOPY_WEB})
    assert plain["refresh_token"] == b["refresh_token"] and plain["owner_key"] == keys["owner_ec"]["jkt"]
    assert share["sealed_sig"]["expect"] == share["expect"]
    assert trust_v3.writer_allowed(by, material, statement, owner_jkt=keys["owner_ec"]["jkt"], owner_key=owner_key)
    assert not trust_v3.writer_allowed({**by, "target": "8"}, material, statement, owner_jkt=keys["owner_ec"]["jkt"],
                                       owner_key=owner_key)
