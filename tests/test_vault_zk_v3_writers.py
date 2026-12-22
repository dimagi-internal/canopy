"""zk-v3 WRITERS and machine RSA keys (crypto agility): what the CLI now writes.

RSA-OAEP is randomized, so a writer is checked by round trip (as the reference says): what
the CLI seals is opened by canopy-web's NORMATIVE reference (`fixtures/vault_zk/
zk_v3_reference.py`, a verbatim copy) with the vector's fixed private keys, and by the CLI's
own readers. The policy rules are the browser writers' (canopy-web `writers.ts`): the alg
per recipient from its policy list, `zks3` only when any entry is RSA and every machine reads
it, and never a new P-256 copy to a recipient with a usable RSA key.

The machine stores are fakes: a Secure Enclave / TPM is an `EcdhKey` whose derive is a
software P-256 key (the vector's SE key), KMS a fake, the broker a patched call. No real
hardware is touched here.
"""
from __future__ import annotations

import importlib.util
import json
import os
import stat
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from orchestrator import cred_resolve, device_key as dk, device_key_kms as kms
from orchestrator import vault_keeper, vault_zk_cli
from orchestrator import vault_zk as zk

FIXTURES = Path(__file__).parent / "fixtures" / "vault_zk"
VECTORS = json.loads((FIXTURES / "zk_v3_vectors.json").read_text(encoding="utf-8"))
I, O = VECTORS["inputs"], VECTORS["outputs"]
_spec = importlib.util.spec_from_file_location("zk_v3_reference", FIXTURES / "zk_v3_reference.py")
REF = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(REF)

AGENT, KV, USER = str(I["agent_id"]), I["kv"], str(I["user_id"])
VK = bytes.fromhex(I["vk_hex"])
BOTH = ("rsa-oaep-4096", "ecdh-es")


def _rsa(pkcs8_b64u: str):
    return serialization.load_der_private_key(zk.unb64u(pkcs8_b64u), password=None)


def _ec(scalar_hex: str) -> ec.EllipticCurvePrivateKey:
    return ec.derive_private_key(int(scalar_hex, 16), ec.SECP256R1())


RSA_DEVICE, RSA_USER = _rsa(I["rsa_device_pkcs8_b64u"]), _rsa(I["rsa_user_pkcs8_b64u"])
SE_DEVICE, EC_USER = _ec(I["se_device_priv_scalar_hex"]), _ec(I["ec_user_priv_scalar_hex"])
D_JWK = {k: I["rsa_device_private_jwk"][k] for k in ("kty", "n", "e")}
U_JWK = {k: I["rsa_user_private_jwk"][k] for k in ("kty", "n", "e")}
SE_JWK, EC_USER_JWK = I["se_device_pub_jwk"], I["ec_user_pub_jwk"]
BINDING = O["rsa_binding"]


@pytest.fixture(autouse=True)
def _own_stores(monkeypatch):
    """This box's own stores only, and the vector's RSA device key instead of a fresh
    4096-bit key (generation costs seconds)."""
    monkeypatch.delenv(dk.ECDH_BROKER_ENV, raising=False)
    monkeypatch.setattr(dk, "_generate_rsa", lambda: RSA_DEVICE)


def _hw(priv, kind) -> dk.EcdhKey:
    """A Secure Enclave / TPM ECDH key: only derive is exposed, as on the hardware."""
    def derive(peer: bytes) -> bytes:
        return priv.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), peer))
    return dk.EcdhKey(kind, zk.jwk(priv.public_key()), derive)


def _es256(priv, msg: str) -> str:
    r, s = decode_dss_signature(priv.sign(msg.encode(), ec.ECDSA(hashes.SHA256())))
    return zk.b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))


# ── the policy: one alg per recipient ─────────────────────────────────────────

def test_the_first_alg_of_the_policy_the_recipient_can_take():
    assert zk.kem_for(BOTH, True) == "rsa-oaep-4096"
    assert zk.kem_for(BOTH, False) == "ecdh-es"            # no RSA key yet: P-256 (migration)
    assert zk.kem_for(None, True) == "ecdh-es"             # a canopy-web that names no policy
    assert zk.kem_for(("rsa-oaep-4096",), True) == "rsa-oaep-4096"
    with pytest.raises(zk.ZkError, match="no algorithm"):
        zk.kem_for(("rsa-oaep-4096",), False)              # target policy, no RSA key: nothing


def test_never_a_new_p256_copy_to_an_rsa_holder():
    with pytest.raises(zk.ZkDowngradeRefused, match="refusing to fall back"):
        zk.kem_for(("ecdh-es", "rsa-oaep-4096"), True)
    with pytest.raises(zk.ZkDowngradeRefused):
        zk.kem_for(("ecdh-es",), True)


def test_a_persons_rsa_key_is_usable_only_through_their_binding():
    assert zk.rsa_binding_msg(USER, zk.kid(EC_USER_JWK), I["rsa_user_kid"]) == O["rsa_binding_msg"]
    assert zk.verify_rsa_binding(USER, EC_USER_JWK, U_JWK, BINDING)
    assert not zk.verify_rsa_binding("8", EC_USER_JWK, U_JWK, BINDING)          # another person
    assert not zk.verify_rsa_binding(USER, EC_USER_JWK, D_JWK, BINDING)         # another RSA key
    assert not zk.verify_rsa_binding(USER, SE_JWK, U_JWK, BINDING)              # another P-256 key
    assert not zk.verify_rsa_binding(USER, EC_USER_JWK, U_JWK, None)


def test_endorsements_v3_as_canopy_web_serves_them():
    served = {**O["endorsement_rsa"], "key_jkt": O["endorsement_rsa"]["key_kid"],
              "by_jkt": O["endorsement_rsa"]["by_kid"], "by_public_jwk": U_JWK,
              "by_ec_public_jwk": EC_USER_JWK, "by_rsa_binding": BINDING}
    for k in ("key_kid", "by_kid"):
        served.pop(k)
    # Signed with the person's RSA key, counted as their P-256 key (what pins name).
    assert zk.v3_endorsement_signer(served, AGENT) == zk.kid(EC_USER_JWK)
    assert zk.v3_endorsement_signer({**served, "by_rsa_binding": {}}, AGENT) is None
    assert zk.v3_endorsement_signer({**served, "target": I["se_device_kid"]}, AGENT) is None
    assert zk.v3_endorsement_signer(served, "43") is None
    es = {**O["endorsement_es256"], "by_public_jwk": EC_USER_JWK}
    assert zk.v3_endorsement_signer(es, AGENT) == zk.kid(EC_USER_JWK)


# ── vault-key wraps, opened by the reference and by the CLI ────────────────────

def test_an_rsa_device_wrap_round_trips():
    v1 = zk.device_info(AGENT, KV, I["rsa_device_kid"])
    wrap = zk.wrap_vk_v3(VK, "rsa-oaep-4096", D_JWK, v1)
    assert wrap["kid"] == I["rsa_device_kid"] and set(wrap) == {"alg", "kid", "wk", "n", "ct"}
    assert REF.unwrap_vk(wrap, RSA_DEVICE, O["device_wrap_info"]) == VK
    assert zk.unwrap_device_vk(wrap, AGENT, KV, {"RSA": zk.reader_for(RSA_DEVICE)}) == VK


def test_an_rsa_member_wrap_round_trips():
    wrap = zk.wrap_vk_v3(VK, "rsa-oaep-4096", U_JWK, zk.member_info(AGENT, KV, USER))
    assert REF.unwrap_vk(wrap, RSA_USER, O["member_wrap_info"]) == VK


def test_an_ecdh_es_wrap_stays_zk_v1():
    wrap = zk.wrap_vk_v3(VK, "ecdh-es", SE_JWK, zk.device_info(AGENT, KV, I["se_device_kid"]))
    assert zk.unwrap_ecdh_es(wrap, SE_DEVICE, zk.device_info(AGENT, KV, I["se_device_kid"])) == VK


def _member_row(**extra):
    return {"kind": "member", "target": USER, "public_jwk": EC_USER_JWK, "label": "jj",
            "rsa_public_jwk": U_JWK, "rsa_kid": I["rsa_user_kid"], "rsa_binding": BINDING, **extra}


def _device_row(**extra):
    return {"kind": "device", "target": "dk-1", "public_jwk": SE_JWK, "ecdh_public_jwk": SE_JWK,
            "ecdh_jkt": I["se_device_kid"], "rsa_public_jwk": D_JWK, "rsa_kid": I["rsa_device_kid"],
            "label": "mac", **extra}


def test_a_grant_wraps_by_each_targets_policy():
    member, _ = vault_zk_cli.target_from_row(_member_row(kem_algs=list(BOTH)))
    device, _ = vault_zk_cli.target_from_row(_device_row(kem_algs=list(BOTH)))
    old, _ = vault_zk_cli.target_from_row(_device_row())              # no kem_algs: P-256
    mw, dw, ow = member.wrap(VK, AGENT, KV), device.wrap(VK, AGENT, KV), old.wrap(VK, AGENT, KV)
    assert REF.unwrap_vk(mw, RSA_USER, O["member_wrap_info"]) == VK
    assert REF.unwrap_vk(dw, RSA_DEVICE, O["device_wrap_info"]) == VK
    assert ow["alg"] == "ecdh-es"
    assert zk.unwrap_ecdh_es(ow, SE_DEVICE, zk.device_info(AGENT, KV, I["se_device_kid"])) == VK


def test_an_unbound_or_misnamed_rsa_key_is_never_wrapped_to():
    unbound, _ = vault_zk_cli.target_from_row(_member_row(rsa_binding={}, kem_algs=list(BOTH)))
    assert unbound.rsa_jwk is None and unbound.wrap(VK, AGENT, KV)["alg"] == "ecdh-es"
    misnamed, _ = vault_zk_cli.target_from_row(_device_row(rsa_kid="x" * 43, kem_algs=list(BOTH)))
    assert misnamed.rsa_jwk is None and misnamed.wrap(VK, AGENT, KV)["alg"] == "ecdh-es"


def test_a_grant_refuses_a_downgrade():
    t, _ = vault_zk_cli.target_from_row(_device_row(kem_algs=["ecdh-es"]))
    with pytest.raises(zk.ZkDowngradeRefused):
        t.wrap(VK, AGENT, KV)


# ── sealed values: zks3 when it can be, zks1 when it must ─────────────────────

def _readers(reads_v3=True):
    return [zk.SealTo("member", USER, EC_USER_JWK, U_JWK, BOTH),
            zk.SealTo("device", I["se_device_kid"], SE_JWK, None, BOTH, reads_v3)]


def test_a_mixed_recipient_set_is_one_zks3_each_entry_its_own_alg():
    stored = zk.seal_to(AGENT, I["sealed_name"], KV, I["sealed_plaintext"], _readers())
    assert stored.startswith("zks3:")
    body = zk.parse_sealed_v3(stored)
    assert [(e["kind"], e["target"], e["alg"]) for e in body["r"]] == [
        ("member", USER, "rsa-oaep-4096"), ("device", I["se_device_kid"], "ecdh-es")]
    # The normative reference opens each entry with the vector's keys …
    assert REF.open_sealed_value(stored, int(AGENT), I["sealed_name"], "member", USER, RSA_USER) \
        == I["sealed_plaintext"]
    assert REF.open_sealed_value(stored, int(AGENT), I["sealed_name"], "device", I["se_device_kid"],
                                 SE_DEVICE) == I["sealed_plaintext"]
    # … and so does the CLI's own reader, as the Secure Enclave machine.
    assert cred_resolve.open_sealed_for_device(stored, agent_id=AGENT, name=I["sealed_name"],
                                               ecdh=_hw(SE_DEVICE, dk.KIND_SE)) == I["sealed_plaintext"]


def test_a_machine_entry_sealed_rsa_is_named_by_its_rsa_kid():
    readers = [zk.SealTo("device", "ecdh-jkt-of-it", SE_JWK, D_JWK, BOTH, True)]
    stored = zk.seal_to(AGENT, "n", KV, "v", readers)
    [e] = zk.parse_sealed_v3(stored)["r"]
    assert (e["target"], e["alg"]) == (I["rsa_device_kid"], "rsa-oaep-4096")
    assert zk.open_sealed_v3(stored, AGENT, "n", "device", {"RSA": zk.reader_for(RSA_DEVICE)}) == "v"


def test_zks1_while_a_reader_cannot_read_zks3_or_nobody_is_rsa():
    assert zk.seal_to(AGENT, "n", KV, "v", _readers(reads_v3=None)).startswith("zks1:")
    p256 = [zk.SealTo("device", I["se_device_kid"], SE_JWK, None, BOTH, True)]
    stored = zk.seal_to(AGENT, "n", KV, "v", p256)
    assert stored.startswith("zks1:")
    assert zk.open_sealed(stored, AGENT, "n", "device", I["se_device_kid"], SE_DEVICE) == "v"


def test_a_seal_refuses_a_downgrade():
    with pytest.raises(zk.ZkDowngradeRefused):
        zk.seal_to(AGENT, "n", KV, "v", [zk.SealTo("member", USER, EC_USER_JWK, U_JWK, ("ecdh-es",))])


# ── a machine's RSA key: made, kept where its ECDH key's protection allows ────

def test_a_software_machine_keeps_its_rsa_key_in_a_0600_pem():
    ecdh = _hw(SE_DEVICE, dk.KIND_SOFTWARE)
    key, made = dk.ensure_rsa(ecdh)
    assert made and key.store == "software" and key.kid == I["rsa_device_kid"]
    assert stat.S_IMODE(os.stat(dk.rsa_pem_path()).st_mode) == 0o600
    again, made2 = dk.ensure_rsa(ecdh)
    assert not made2 and again.kid == key.kid
    assert cred_resolve.unwrap_device_vk(O["device_wrap"], agent_id=AGENT, kv=KV) == VK


@pytest.mark.parametrize("kind,store", [(dk.KIND_SE, "secure-enclave-sealed"), (dk.KIND_TPM, "tpm-sealed")])
def test_a_hardware_machine_seals_its_rsa_key_with_the_hardware_key(kind, store):
    hw = _hw(SE_DEVICE, kind)
    key, made = dk.ensure_rsa(hw)
    assert made and key.store == store and key.public_jwk == D_JWK
    assert not dk.rsa_pem_path().exists()                 # never a plain key on disk
    raw = dk.rsa_sealed_path().read_bytes()
    assert I["rsa_device_pkcs8_b64u"][:200].encode() not in raw
    body = json.loads(raw)
    assert body["store"] == store and body["ecdh_kid"] == hw.kid and body["public_jwk"] == D_JWK
    # Opening takes one ECDH by the hardware key, then the vector's wrap opens.
    calls = []
    counted = dk.EcdhKey(kind, hw.public_jwk, lambda p: calls.append(p) or hw.derive(p))
    loaded = dk.load_rsa(ecdh_loader=lambda: counted)
    assert loaded.kid == I["rsa_device_kid"] and calls == []           # public half: no hardware
    assert cred_resolve.unwrap_device_vk(O["device_wrap"], agent_id=AGENT, kv=KV, rsa=loaded) == VK
    assert loaded.decrypt(zk.unb64u(O["device_wrap"]["wk"])).hex() == O["device_wrap_oaep_secret_hex"]
    assert len(calls) == 1                                               # unsealed once
    assert str(dk.rsa_sealed_path()) in dk.remove_local()


def test_a_sealed_rsa_key_does_not_open_without_its_hardware_key():
    dk.ensure_rsa(_hw(SE_DEVICE, dk.KIND_SE))
    other = _hw(ec.generate_private_key(ec.SECP256R1()), dk.KIND_SE)
    with pytest.raises(dk.DeviceKeyError, match="another ECDH key"):
        dk.load_rsa(ecdh_loader=lambda: other).decrypt(zk.unb64u(O["device_wrap"]["wk"]))
    body = json.loads(dk.rsa_sealed_path().read_text())
    body["ct"] = body["ct"][:-4] + ("AAAA" if body["ct"][-4:] != "AAAA" else "BBBB")
    dk._write_private(dk.rsa_sealed_path(), json.dumps(body).encode())
    with pytest.raises(dk.DeviceKeyError, match="did not open"):
        dk.load_rsa(ecdh_loader=lambda: _hw(SE_DEVICE, dk.KIND_SE)).decrypt(zk.unb64u(O["device_wrap"]["wk"]))


def test_a_kms_box_never_falls_back_to_a_file(monkeypatch):
    def none(**_kw):
        raise kms.KmsUnavailable("no alias")
    monkeypatch.setattr(kms, "find_rsa", none)
    with pytest.raises(dk.RsaUnavailable, match="KMS"):
        dk.ensure_rsa(_hw(SE_DEVICE, dk.KIND_AWS_KMS))
    assert not dk.rsa_pem_path().exists() and not dk.rsa_sealed_path().exists()


def test_a_kms_box_adopts_its_stacks_rsa_key(monkeypatch):
    pub = RSA_DEVICE.public_key().public_bytes(serialization.Encoding.DER,
                                               serialization.PublicFormat.SubjectPublicKeyInfo)
    kkey = kms.KmsKey("arn:aws:kms:us-east-1:0:key/rsa", "us-east-1", pub)
    monkeypatch.setattr(kms, "find_rsa", lambda **_kw: kkey)
    monkeypatch.setattr(kms, "decrypt", lambda k, ct, **_kw: RSA_DEVICE.decrypt(ct, zk.oaep_padding()))
    key, made = dk.ensure_rsa(_hw(SE_DEVICE, dk.KIND_AWS_KMS))
    assert made and key.store == "aws-kms" and dk.kms_rsa_path().is_file()
    assert cred_resolve.unwrap_device_vk(O["device_wrap"], agent_id=AGENT, kv=KV) == VK


def test_a_unit_behind_the_broker_uses_the_brokers_rsa_key(monkeypatch):
    monkeypatch.setenv(dk.ECDH_BROKER_ENV, "/run/fake.sock")
    import base64

    def broker(_path, req, **_kw):
        if req["op"] == "rsa_public_key":
            return {"jwk": D_JWK}
        if req["op"] == "decrypt":
            pt = RSA_DEVICE.decrypt(base64.b64decode(req["ciphertext_b64"]), zk.oaep_padding())
            return {"plaintext_b64": base64.b64encode(pt).decode()}
        raise dk.DeviceKeyError("unknown op")
    monkeypatch.setattr(dk, "_broker_call", broker)
    key, made = dk.ensure_rsa(None)
    assert not made and key.store == "kms-broker"
    assert key.decrypt(zk.unb64u(O["device_wrap"]["wk"])).hex() == O["device_wrap_oaep_secret_hex"]
    monkeypatch.setattr(dk, "_broker_call", lambda *_a, **_k: (_ for _ in ()).throw(dk.DeviceKeyError("x")))
    with pytest.raises(dk.RsaUnavailable, match="broker"):
        dk.ensure_rsa(None)


# ── registration: enroll sends it, add_rsa is idempotent ──────────────────────

class Web:
    """canopy-web's device-key route: echoes the RSA kid unless it predates RSA keys."""

    def __init__(self, knows_rsa=True):
        self.posts, self.knows_rsa = [], knows_rsa

    def __call__(self, method, path, body):
        self.posts.append((method, path, body))
        out = {"id": "dk-1", "jkt": zk.kid(body["public_jwk"]), "status": "active",
               "approve_url": "https://c/settings", "ecdh_jkt": zk.kid(body["ecdh_public_jwk"])}
        if self.knows_rsa and body.get("rsa_public_jwk"):
            out["rsa_kid"] = zk.kid(body["rsa_public_jwk"])
        return out


def test_enroll_registers_the_rsa_key_beside_the_ecdh_key():
    web = Web()
    st = dk.enroll(runner_id="r1", call=web, kind="software", label="box")
    [(_, path, body)] = web.posts
    assert path == dk.REGISTER_PATH
    assert body["rsa_public_jwk"] == D_JWK and body["rsa_store"] == "software"
    assert body["ecdh_store"] == "software"
    assert st["rsa_kid"] == I["rsa_device_kid"] and st["rsa_registered"] is True
    assert dk.read_status()["rsa_store"] == "software"
    # Already registered: add_rsa makes no call.
    assert dk.add_rsa(runner_id="r1", call=web)["rsa_kid"] == I["rsa_device_kid"]
    assert len(web.posts) == 1


def test_an_older_canopy_web_leaves_it_unregistered_and_it_is_offered_again():
    web = Web(knows_rsa=False)
    st = dk.enroll(runner_id="r1", call=web, kind="software")
    assert st["rsa_registered"] is False and "predates" in st["rsa_note"]
    dk.add_rsa(runner_id="r1", call=web)                          # within the hour: not yet
    assert len(web.posts) == 1
    dk.write_status({**dk.read_status(), "checked_at": 0})
    dk.add_rsa(runner_id="r1", call=web)
    assert len(web.posts) == 2 and web.posts[1][2]["rsa_public_jwk"] == D_JWK


def test_a_registered_kid_that_is_not_ours_is_refused():
    def lying(method, path, body):
        return {**Web()(method, path, body), "rsa_kid": "y" * 43}
    with pytest.raises(dk.DeviceKeyError, match="RSA kid"):
        dk.enroll(runner_id="r1", call=lying, kind="software")


def test_add_rsa_leaves_a_machine_that_never_enrolled_alone():
    web = Web()
    assert dk.add_rsa(runner_id="r1", call=web) == {} and web.posts == []
    assert not dk.rsa_pem_path().exists()


def test_the_keeper_pass_registers_a_missing_rsa_key(monkeypatch):
    dk.write_status({"jkt": "j", "kind": "software", "status": "active", "runner": "r1", "id": "dk-1"})
    dk.ensure(allow_software=True, kind="software")
    web = Web()
    vault_keeper.ensure_rsa_registered("r1", web)
    assert web.posts and web.posts[0][2]["rsa_public_jwk"] == D_JWK
    # A canopy-web that fails is one log line, never a failed pass.
    vault_keeper.ensure_rsa_registered("r1", lambda *a: (_ for _ in ()).throw(RuntimeError("down")))


# ── a keeper: RSA to a machine only when a trusted person endorsed its RSA key ─

def _endorse_v1(signer, kind, target, key_jkt, by="5"):
    return {"kind": kind, "target": target, "key_jkt": key_jkt, "by": by, "by_email": "jj@x",
            "by_jkt": zk.jkt(signer.public_key()), "by_public_jwk": zk.jwk(signer.public_key()),
            "sig": _es256(signer, zk.endorse_msg(AGENT, kind, target, key_jkt))}


def _endorse_rsa(signer, rsa_kid, by="5"):
    msg = zk.endorse_msg_v3(AGENT, "device", rsa_kid, "rsa-oaep-4096", rsa_kid, "es256")
    return {"v": 3, "kind": "device", "target": rsa_kid, "key_jkt": rsa_kid, "key_alg": "rsa-oaep-4096",
            "sig_alg": "es256", "by": by, "by_email": "jj@x", "by_jkt": zk.jkt(signer.public_key()),
            "by_public_jwk": zk.jwk(signer.public_key()), "sig": _es256(signer, msg)}


JJ = ec.generate_private_key(ec.SECP256R1())
ME = ec.generate_private_key(ec.SECP256R1())


def _keeper_work(endorsements, kem_algs=BOTH):
    me = _hw(ME, dk.KIND_SOFTWARE)
    row = _device_row(kem_algs=list(kem_algs))
    return {"agent": "ace", "agent_id": AGENT, "kv": KV, "device_key": "dk-me",
            "wrap": zk.wrap_ecdh_es(VK, me.public_jwk, zk.device_info(AGENT, KV, me.jkt)),
            "pending": [row], "endorsements": endorsements, "_base": "/k"}


class Rec:
    def __init__(self):
        self.posts = []

    def __call__(self, method, path, body=None):
        self.posts.append((method, path, body))
        return {}


PINS = {"5": {"jkt": zk.jkt(JJ.public_key()), "email": "jj@x"}}


def test_a_keeper_wraps_rsa_to_a_machine_whose_rsa_key_a_trusted_person_endorsed():
    ends = [_endorse_v1(JJ, "device", I["se_device_kid"], I["se_device_kid"]),
            _endorse_rsa(JJ, I["rsa_device_kid"])]
    call = Rec()
    res = vault_keeper.keep_one(_keeper_work(ends), pins=PINS, call=call, ecdh=_hw(ME, dk.KIND_SOFTWARE))
    assert res.error == "" and len(res.granted) == 1
    [w] = call.posts[0][2]["wraps"]
    assert w["wrap"]["alg"] == "rsa-oaep-4096"
    assert REF.unwrap_vk(w["wrap"], RSA_DEVICE, O["device_wrap_info"]) == VK


def test_a_keeper_wraps_p256_when_only_the_ecdh_key_is_endorsed():
    ends = [_endorse_v1(JJ, "device", I["se_device_kid"], I["se_device_kid"])]
    call = Rec()
    vault_keeper.keep_one(_keeper_work(ends), pins=PINS, call=call, ecdh=_hw(ME, dk.KIND_SOFTWARE))
    [w] = call.posts[0][2]["wraps"]
    assert w["wrap"]["alg"] == "ecdh-es"


def test_a_keeper_leaves_a_machine_waiting_rather_than_downgrade_it():
    ends = [_endorse_v1(JJ, "device", I["se_device_kid"], I["se_device_kid"]),
            _endorse_rsa(JJ, I["rsa_device_kid"])]
    call = Rec()
    res = vault_keeper.keep_one(_keeper_work(ends, kem_algs=("ecdh-es",)), pins=PINS, call=call,
                                ecdh=_hw(ME, dk.KIND_SOFTWARE))
    assert call.posts == [] and res.granted == []
    assert any("refusing to fall back" in s for s in res.skipped)


def test_an_rsa_endorsement_by_someone_untrusted_does_not_count():
    stranger = ec.generate_private_key(ec.SECP256R1())
    ends = [_endorse_v1(JJ, "device", I["se_device_kid"], I["se_device_kid"]),
            _endorse_rsa(stranger, I["rsa_device_kid"], by="6")]
    call = Rec()
    vault_keeper.keep_one(_keeper_work(ends), pins=PINS, call=call, ecdh=_hw(ME, dk.KIND_SOFTWARE))
    assert call.posts[0][2]["wraps"][0]["wrap"]["alg"] == "ecdh-es"


# ── a keeper: RSA to a chartered fleet's machine only when the charter names its RSA key ─

def _charter(rsa_kid=None, rsa_signer=None, **over):
    """JJ's fleet charter for the box's ECDH key; ``rsa_kid`` adds the second signature."""
    c = {"tree_root": "dimagi", "fleet_id": "f1", "ecdh_jkt": I["se_device_kid"], "aws_account": "1",
         "role_arn": "arn:aws:iam::1:role/f", "owner": "jj@x", "issued_at": "2026-12-10T00:00:00Z",
         "scope": "tree", "by": "5", "by_email": "jj@x", "by_jkt": zk.jkt(JJ.public_key()),
         "by_public_jwk": zk.jwk(JJ.public_key())}
    c["sig"] = _es256(JJ, zk.charter_msg(c))
    if rsa_kid:
        c["rsa_kid"] = rsa_kid
        c["rsa_sig"] = _es256(rsa_signer or JJ, zk.charter_rsa_msg(c))
    return {**c, **over}


def _planned(charters, endorsements=(), withdrawn=()):
    work = {**_keeper_work(list(endorsements)), "withdrawn": list(withdrawn)}
    targets, _ = vault_keeper.plan(work, PINS, charters=charters)
    return [t.rsa_jwk is not None and t.rsa_ok for t in targets]


def test_a_charter_that_names_the_rsa_key_lets_a_keeper_wrap_rsa_with_no_endorsement():
    assert _planned([_charter(I["rsa_device_kid"])]) == [True]


def test_the_rsa_statement_is_the_one_canopy_web_and_the_browser_build():
    # The same literal is pinned in canopy-web's tests/test_fleet_charters.py and charter.test.ts.
    c = {"tree_root": "dimagi", "fleet_id": "f1", "ecdh_jkt": "EC", "rsa_kid": "RK", "sig": "S1"}
    assert zk.charter_rsa_msg(c) == "canopy-vault/v3/charter|dimagi|f1|EC|rsa-oaep-4096|RK|es256|S1"


def test_a_charter_without_the_second_signature_stays_p256():
    assert _planned([_charter()]) == [False]


def test_a_second_signature_counts_only_for_its_own_key_charter_and_signer():
    good = _charter(I["rsa_device_kid"])
    other_key = _charter(I["rsa_user_kid"])
    stranger = _charter(I["rsa_device_kid"], rsa_signer=ME)
    # Carried onto another charter by the same person: the statement names the first one's signature.
    replayed = {**_charter(), "rsa_kid": good["rsa_kid"], "rsa_sig": good["rsa_sig"]}
    renamed = {**other_key, "rsa_kid": I["rsa_device_kid"]}
    for c in (other_key, stranger, replayed, renamed, {**good, "rsa_sig": None}, {**good, "rsa_sig": "!"}):
        assert _planned([c]) == [False]


def test_a_withdrawn_charter_ends_its_rsa_key_too():
    c = _charter(I["rsa_device_kid"])
    v1 = _endorse_v1(JJ, "device", I["se_device_kid"], I["se_device_kid"])
    assert _planned([c], withdrawn=[c["sig"]]) == []
    # A machine someone also endorsed on its own keeps its copy, by its P-256 key only.
    assert _planned([c], [v1], withdrawn=[c["sig"]]) == [False]
    assert _planned([c], [v1]) == [True]


def test_the_whole_grant_opens_with_the_machines_rsa_key(monkeypatch):
    """Through ``keep_one``: the record's charter, then an RSA wrap the fleet can open."""
    real = vault_keeper.plan
    monkeypatch.setattr(vault_keeper, "plan", lambda work, pins, **kw: real(
        work, pins, **{**kw, "charters": [_charter(I["rsa_device_kid"])]}))
    call = Rec()
    res = vault_keeper.keep_one(_keeper_work([]), pins=PINS, call=call, ecdh=_hw(ME, dk.KIND_SOFTWARE))
    assert res.error == "" and len(res.granted) == 1
    [w] = call.posts[0][2]["wraps"]
    assert REF.unwrap_vk(w["wrap"], RSA_DEVICE, O["device_wrap_info"]) == VK


# ── `vault zk set --sealed`: RSA to a reader only when trusted ────────────────

def _recipients_body(ends):
    return {"agent": "ace", "agent_id": AGENT, "kv": KV,
            "recipients": [{"kind": "device", "target": I["se_device_kid"], "key_jkt": I["se_device_kid"],
                            "public_jwk": SE_JWK, "rsa_public_jwk": D_JWK, "rsa_kid": I["rsa_device_kid"],
                            "kem_algs": list(BOTH), "reads_v3": True, "label": "mac"}],
            "endorsements": ends}


def test_set_sealed_seals_rsa_to_an_endorsed_rsa_key():
    ends = [_endorse_v1(JJ, "device", I["se_device_kid"], I["se_device_kid"]),
            _endorse_rsa(JJ, I["rsa_device_kid"])]
    plan = vault_zk_cli.plan_sealed(_recipients_body(ends), pins=dict(PINS))
    [r] = plan.readers
    assert r.rsa_trusted
    stored = zk.seal_to(AGENT, "n", KV, "v", [r.seal_to() for r in plan.readers])
    [e] = zk.parse_sealed_v3(stored)["r"]
    assert (e["alg"], e["target"]) == ("rsa-oaep-4096", I["rsa_device_kid"])


def test_set_sealed_without_an_rsa_endorsement_stays_p256():
    ends = [_endorse_v1(JJ, "device", I["se_device_kid"], I["se_device_kid"])]
    plan = vault_zk_cli.plan_sealed(_recipients_body(ends), pins=dict(PINS))
    [r] = plan.readers
    assert not r.rsa_trusted
    assert zk.seal_to(AGENT, "n", KV, "v", [r.seal_to()]).startswith("zks1:")


def test_add_rsa_does_not_retry_every_pass_when_no_key_can_be_made(monkeypatch):
    """A KMS box whose stack has no RSA key yet: one try an hour, not one per keeper pass."""
    import time

    dk.ensure(allow_software=True, kind="software")
    dk.write_status({"jkt": "j", "kind": "software", "status": "active", "runner": "r1",
                     "rsa_note": "no RSA_4096 key yet", "checked_at": time.time()})
    web = Web()
    dk.add_rsa(runner_id="r1", call=web)
    assert web.posts == []
    dk.add_rsa(runner_id="r1", call=web, force=True)              # `--add-rsa` by hand
    assert len(web.posts) == 1
