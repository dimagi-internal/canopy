"""`canopy vault zk keep` — a runner passes on the vault keys it holds (canopy-web design:
vault access follows canopy access).

Real crypto throughout: a target "got access" iff its own private key opens the wrap the
keeper made. canopy-web is a fake `call` that records what the keeper posts.
"""
from __future__ import annotations

import os

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from orchestrator import device_key, vault_keeper
from orchestrator import vault_zk as zk

AGENT_ID = "42"
KV = 1


def _key():
    k = ec.generate_private_key(ec.SECP256R1())
    return k, zk.jwk(k.public_key())


def _ecdh(priv, jwk) -> device_key.EcdhKey:
    def derive(point: bytes) -> bytes:
        peer = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point)
        return priv.exchange(ec.ECDH(), peer)
    return device_key.EcdhKey("software", jwk, derive)


def _opens(wrap, priv, jwk, info) -> bytes:
    return zk.unwrap_ecdh_es_with_z(wrap, _ecdh(priv, jwk).derive(zk.wrap_epk_point(wrap)),
                                    _ecdh(priv, jwk).point, info)


def _endorse(signer, kind, target, key_jkt, by="7", email="jj@dimagi.com"):
    msg = zk.endorse_msg(AGENT_ID, kind, target, key_jkt).encode()
    r, s = decode_dss_signature(signer.sign(msg, ec.ECDSA(hashes.SHA256())))
    return {"kind": kind, "target": target, "key_jkt": key_jkt, "by": by, "by_email": email,
            "by_jkt": zk.jkt(signer.public_key()), "by_public_jwk": zk.jwk(signer.public_key()),
            "sig": zk.b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))}


ME_KEY, ME_JWK = _key()          # this keeper box's ECDH key
JJ_KEY, JJ_JWK = _key()          # a person who approves machines
ED_KEY, ED_JWK = _key()          # an editor waiting for the key
BOX_KEY, BOX_JWK = _key()        # a new machine waiting for the key


@pytest.fixture
def vk():
    return os.urandom(32)


def _work(vk, pending, endorsements=()):
    me = _ecdh(ME_KEY, ME_JWK)
    return {"agent": "ace", "agent_id": AGENT_ID, "kv": KV, "device_key": "dk-me",
            "wrap": zk.wrap_ecdh_es(vk, ME_JWK, zk.device_info(AGENT_ID, KV, me.jkt)),
            "pending": list(pending), "endorsements": list(endorsements),
            "_base": "/api/harness/runners/r1/vault-keeper"}


def _member(user="9", jwk=ED_JWK, email="ed@dimagi.com"):
    return {"kind": "member", "target": user, "public_jwk": jwk, "email": email, "label": email}


def _machine(key_id="dk-new", jwk=BOX_JWK):
    return {"kind": "device", "target": key_id, "public_jwk": jwk, "ecdh_public_jwk": jwk,
            "ecdh_jkt": zk.jwk_thumbprint(jwk), "label": "stewari-mbp-cdp"}


class Recorder:
    def __init__(self):
        self.posts = []

    def __call__(self, method, path, body=None):
        self.posts.append((method, path, body))
        return {"granted": len((body or {}).get("wraps") or [])}


def _pin(jwk, email):
    return {"jkt": zk.jwk_thumbprint(jwk), "email": email}


ED_PIN, JJ_PIN = _pin(ED_JWK, "ed@dimagi.com"), _pin(JJ_JWK, "jj@dimagi.com")


def test_a_pinned_waiting_member_gets_a_copy_they_can_open(vk):
    pins, call = {"9": dict(ED_PIN)}, Recorder()
    res = vault_keeper.keep_one(_work(vk, [_member()]), pins=pins, call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
    assert res.error == "" and len(res.granted) == 1 and res.refusals == []
    method, path, body = call.posts[0]
    assert (method, path) == ("POST", "/api/harness/runners/r1/vault-keeper/ace/wraps")
    [w] = body["wraps"]
    assert w["kind"] == "member" and w["target"] == "9"
    assert _opens(w["wrap"], ED_KEY, ED_JWK, zk.member_info(AGENT_ID, KV, "9")) == vk
    assert pins == {"9": ED_PIN}


def test_a_person_nobody_pinned_is_refused_and_not_pinned(vk):
    """canopy-web supplies the key: a keeper never trusts it on first sight."""
    pins, call = {}, Recorder()
    res = vault_keeper.keep_one(_work(vk, [_member()]), pins=pins, call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
    assert res.granted == [] and call.posts == [] and pins == {}
    assert "give them access once from their browser" in res.skipped[0]
    assert res.refusals == [{"vault": "ace", "user_id": 9, "reason": "not_pinned",
                             "pinned_jkt": "", "current_jkt": zk.jwk_thumbprint(ED_JWK)}]


def test_a_member_whose_pinned_key_changed_waits(vk):
    pins = {"9": {"jkt": "someone-elses-key", "email": "ed@dimagi.com"}}
    call = Recorder()
    res = vault_keeper.keep_one(_work(vk, [_member()]), pins=pins, call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
    assert res.granted == [] and call.posts == []
    assert "vault key changed" in res.skipped[0]


def test_a_machine_needs_an_endorsement_from_someone_trusted(vk):
    call = Recorder()
    res = vault_keeper.keep_one(_work(vk, [_machine()]), pins={"7": JJ_PIN}, call=call,
                                ecdh=_ecdh(ME_KEY, ME_JWK))
    assert res.granted == [] and call.posts == [] and "not endorsed" in res.skipped[0]

    box_jkt = zk.jwk_thumbprint(BOX_JWK)
    endorsed = [_endorse(JJ_KEY, "device", box_jkt, box_jkt)]
    res = vault_keeper.keep_one(_work(vk, [_machine()], endorsed), pins={"7": JJ_PIN}, call=call,
                                ecdh=_ecdh(ME_KEY, ME_JWK))
    assert len(res.granted) == 1
    [w] = call.posts[0][2]["wraps"]
    assert w == {**w, "kind": "device", "target": "dk-new"}
    assert _opens(w["wrap"], BOX_KEY, BOX_JWK, zk.device_info(AGENT_ID, KV, box_jkt)) == vk


def test_a_forged_or_misdirected_endorsement_is_not_trust(vk):
    box_jkt = zk.jwk_thumbprint(BOX_JWK)
    forged = dict(_endorse(JJ_KEY, "device", box_jkt, box_jkt), sig=_endorse(
        JJ_KEY, "device", "other", "other")["sig"])
    other_key = _endorse(JJ_KEY, "device", "another-machine", "another-machine")
    call = Recorder()
    res = vault_keeper.keep_one(_work(vk, [_machine()], [forged, other_key]), pins={"7": JJ_PIN},
                                call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
    assert res.granted == [] and call.posts == []


def test_an_endorser_nobody_pinned_is_not_trust(vk):
    box_jkt = zk.jwk_thumbprint(BOX_JWK)
    pins, call = {}, Recorder()
    res = vault_keeper.keep_one(_work(vk, [_machine()], [_endorse(JJ_KEY, "device", box_jkt, box_jkt)]),
                                pins=pins, call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
    assert res.granted == [] and call.posts == [] and pins == {}
    assert any(s.startswith("jj@dimagi.com: not in this vault's keepers' record") for s in res.skipped)
    assert res.refusals == []            # an endorser is not a waiting person


def _endorse_for(agent_id, signer, box_jkt, by="7", email="jj@dimagi.com", name=None):
    msg = zk.endorse_msg(agent_id, "device", box_jkt, box_jkt).encode()
    r, s = decode_dss_signature(signer.sign(msg, ec.ECDSA(hashes.SHA256())))
    e = {"kind": "device", "target": box_jkt, "key_jkt": box_jkt, "by": by, "by_email": email,
         "by_jkt": zk.jkt(signer.public_key()), "by_public_jwk": zk.jwk(signer.public_key()),
         "sig": zk.b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))}
    if name is not None:
        e["agent_id"] = name
    return e


def test_an_endorsement_signed_for_another_agent_does_not_count(vk):
    """A pinned person's genuine endorsement, but for another agent: not for this vault,
    whatever agent id canopy-web puts on the row."""
    box_jkt = zk.jwk_thumbprint(BOX_JWK)
    for name in (None, "99"):            # the row names nothing (verified as ours), or the other agent
        call = Recorder()
        res = vault_keeper.keep_one(_work(vk, [_machine()], [_endorse_for("99", JJ_KEY, box_jkt, name=name)]),
                                    pins={"7": JJ_PIN}, call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
        assert res.granted == [] and call.posts == []
    # The same person's endorsement for THIS agent counts, named or not.
    for name in (None, AGENT_ID):
        call = Recorder()
        res = vault_keeper.keep_one(_work(vk, [_machine()], [_endorse_for(AGENT_ID, JJ_KEY, box_jkt, name=name)]),
                                    pins={"7": JJ_PIN}, call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
        assert len(res.granted) == 1


def test_an_endorser_whose_pinned_key_changed_is_not_trust(vk):
    box_jkt = zk.jwk_thumbprint(BOX_JWK)
    pins = {"7": {"jkt": "jj-old-key", "email": "jj@dimagi.com"}}
    call = Recorder()
    res = vault_keeper.keep_one(_work(vk, [_machine()], [_endorse(JJ_KEY, "device", box_jkt, box_jkt)]),
                                pins=pins, call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
    assert res.granted == [] and call.posts == []


def test_render_names_every_outcome():
    r = vault_keeper.KeepResult("ace", granted=["user 9"], skipped=["machine: not endorsed"])
    out = vault_keeper.render([r])
    assert "granted: user 9" in out and "waiting: machine" in out and "first sight" not in out
    assert vault_keeper.render([]) == "nothing waiting for a vault key this runner holds"


BINDING = "vault:abc"


def _workspace_work(vk, endorsements, rec=None):
    import json
    me = _ecdh(ME_KEY, ME_JWK)
    work = {"agent": "Shared", "agent_id": BINDING, "kv": KV, "device_key": "dk-me",
            "wrap": zk.wrap_ecdh_es(vk, ME_JWK, zk.device_info(BINDING, KV, me.jkt)),
            "pending": [_machine()], "endorsements": list(endorsements), "vault_id": "abc",
            "grant_path": "/api/harness/runners/r1/vault-keeper/vaults/abc/wraps", "_base": "ignored"}
    if rec is not None:
        value = zk.encrypt_value(vk, BINDING, vault_keeper.PINS_NAME, KV, json.dumps({"v": 1, "people": rec}))
        work["pins"] = {"value": value, "kv": KV, "version": 1}
        work["pins_path"] = "/api/harness/runners/r1/vault-keeper/vaults/abc/pins"
    return work


def test_a_workspace_vault_takes_an_endorsement_by_someone_in_its_own_record(vk):
    """A workspace vault's machine endorsements were signed for an agent canopy-web says
    it serves. The box cannot check that, so the signer must be in THIS vault's record."""
    box_jkt = zk.jwk_thumbprint(BOX_JWK)
    e = _endorse_for("99", JJ_KEY, box_jkt, name="99")
    call = Recorder()
    res = vault_keeper.keep_one(_workspace_work(vk, [e], rec={"7": JJ_PIN}), pins={}, call=call,
                                ecdh=_ecdh(ME_KEY, ME_JWK))
    assert len(res.granted) == 1
    method, path, body = call.posts[0]
    assert path == "/api/harness/runners/r1/vault-keeper/vaults/abc/wraps"
    assert _opens(body["wraps"][0]["wrap"], BOX_KEY, BOX_JWK, zk.device_info(BINDING, KV, box_jkt)) == vk


def test_a_workspace_vault_refuses_a_signer_pinned_only_on_this_box(vk):
    box_jkt = zk.jwk_thumbprint(BOX_JWK)
    e = _endorse_for("99", JJ_KEY, box_jkt, name="99")
    for rec in (None, {}, {"9": ED_PIN}):
        call = Recorder()
        res = vault_keeper.keep_one(_workspace_work(vk, [e], rec=rec), pins={"7": JJ_PIN}, call=call,
                                    ecdh=_ecdh(ME_KEY, ME_JWK))
        assert res.granted == [] and call.posts == []


def test_a_workspace_vault_refuses_an_endorsement_naming_no_agent_or_a_vault(vk):
    box_jkt = zk.jwk_thumbprint(BOX_JWK)
    for e in (_endorse_for(BINDING, JJ_KEY, box_jkt), _endorse_for(BINDING, JJ_KEY, box_jkt, name=BINDING)):
        call = Recorder()
        res = vault_keeper.keep_one(_workspace_work(vk, [e], rec={"7": JJ_PIN}), pins={}, call=call,
                                    ecdh=_ecdh(ME_KEY, ME_JWK))
        assert res.granted == [] and call.posts == []


# ---- the keepers' shared record (canopy-web Vault.keeper_pins_zk) --------------------------

def _record(vk, people, kv=KV, version=3):
    import json
    value = zk.encrypt_value(vk, AGENT_ID, vault_keeper.PINS_NAME, kv, json.dumps({"v": 1, "people": people}))
    return {"value": value, "kv": kv, "version": version}


def _with_record(work, rec):
    return {**work, "pins": rec, "pins_path": "/api/harness/runners/r1/vault-keeper/ace/pins"}


def test_a_new_box_refuses_a_key_the_shared_record_pinned_differently(vk):
    # A brand-new cloud box (empty pin file) still knows ed's key from the vault itself.
    rec = _record(vk, {"9": {"jkt": "eds-real-key", "email": "ed@dimagi.com"}})
    call = Recorder()
    res = vault_keeper.keep_one(_with_record(_work(vk, [_member()]), rec), pins={}, call=call,
                                ecdh=_ecdh(ME_KEY, ME_JWK))
    assert res.granted == [] and call.posts == [] and "vault key changed" in res.skipped[0]


def test_a_fresh_box_grants_a_person_and_an_endorser_the_shared_record_pinned(vk):
    """A brand-new cloud box (empty pin file) trusts whom the vault itself recorded."""
    box_jkt = zk.jwk_thumbprint(BOX_JWK)
    rec = _record(vk, {"9": ED_PIN, "7": JJ_PIN})
    pins, call = {}, Recorder()
    work = _with_record(_work(vk, [_member(), _machine()], [_endorse(JJ_KEY, "device", box_jkt, box_jkt)]), rec)
    res = vault_keeper.keep_one(work, pins=pins, call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
    assert res.error == "" and len(res.granted) == 2 and res.refusals == []
    assert [p[0] for p in call.posts] == ["POST"]        # nothing new to write back
    assert pins == {}                                    # and nothing pinned on this box


def test_a_person_this_box_pinned_is_written_back_over_the_version_read(vk):
    import json
    call = Recorder()
    work = _with_record(_work(vk, [_member()]), {"value": "", "kv": 0, "version": 0})
    res = vault_keeper.keep_one(work, pins={"9": dict(ED_PIN)}, call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
    assert len(res.granted) == 1
    method, path, body = call.posts[1]
    assert (method, path, body["expected_version"], body["kv"]) == ("PUT", work["pins_path"], 0, KV)
    people = json.loads(zk.decrypt_value(vk, AGENT_ID, vault_keeper.PINS_NAME, KV, body["value"]))["people"]
    assert people["9"]["jkt"] == zk.jwk_thumbprint(ED_JWK)


def test_this_box_and_the_record_disagreeing_means_the_person_waits(vk):
    rec = _record(vk, {"9": {"jkt": zk.jwk_thumbprint(ED_JWK), "email": "ed@dimagi.com"}})
    pins = {"9": {"jkt": "what-this-box-saw", "email": "ed@dimagi.com"}}
    call = Recorder()
    res = vault_keeper.keep_one(_with_record(_work(vk, [_member()]), rec), pins=pins, call=call,
                                ecdh=_ecdh(ME_KEY, ME_JWK))
    assert res.granted == [] and call.posts == [] and "shared record pin different keys" in res.skipped[0]


def test_a_record_that_does_not_open_stops_every_grant(vk):
    rec = _record(os.urandom(32), {})          # not made with this vault's key: forged
    call = Recorder()
    res = vault_keeper.keep_one(_with_record(_work(vk, [_member()]), rec), pins={}, call=call,
                                ecdh=_ecdh(ME_KEY, ME_JWK))
    assert res.granted == [] and call.posts == [] and "does not open" in res.error


def test_a_record_from_an_older_vault_key_is_started_afresh(vk):
    rec = _record(os.urandom(32), {}, kv=KV - 1 if KV > 1 else 0)
    call = Recorder()
    res = vault_keeper.keep_one(_with_record(_work(vk, [_member()]), {**rec, "kv": 0}),
                                pins={"9": dict(ED_PIN)}, call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
    assert len(res.granted) == 1


# ---- a credential a person delegated to the agent ---------------------------------------

STRANGER_KEY, STRANGER_JWK = _key()


def _delegated_work(waiting=(), recipients=None, endorsements=()):
    me_jkt, box_jkt = zk.jwk_thumbprint(ME_JWK), zk.jwk_thumbprint(BOX_JWK)
    value = zk.seal_value(AGENT_ID, "github-token", KV, "github_pat_jj", [("device", me_jkt, ME_JWK)])
    rows = recipients if recipients is not None else [
        {"kind": "device", "target": me_jkt, "public_jwk": ME_JWK, "runner_name": "cloud-ec2-2"},
        {"kind": "device", "target": box_jkt, "public_jwk": BOX_JWK, "runner_name": "cloud-ec2-3"},
    ]
    return {"agent": "ace", "agent_id": AGENT_ID, "name": "github-token", "device_jkt": me_jkt,
            "value_zk": value, "expect": "digest", "recipients": rows, "waiting": list(waiting),
            "endorsements": list(endorsements),
            "reseal_path": "/api/harness/runners/r1/vault-keeper/ace/delegated/github-token"}


def _opens_sealed(value, priv, jwk) -> str:
    return zk.open_sealed(value, AGENT_ID, "github-token", "device", zk.jwk_thumbprint(jwk), priv)


def test_a_delegated_credential_is_resealed_for_an_endorsed_waiting_machine():
    box_jkt = zk.jwk_thumbprint(BOX_JWK)
    call = Recorder()
    res = vault_keeper.keep_delegated(
        _delegated_work([box_jkt], endorsements=[_endorse(JJ_KEY, "device", box_jkt, box_jkt)]),
        pins={"7": JJ_PIN}, call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
    assert res.error == "" and len(res.granted) == 1
    [(method, path, body)] = call.posts
    assert (method, path) == ("PUT", "/api/harness/runners/r1/vault-keeper/ace/delegated/github-token")
    assert body["expect"] == "digest"
    assert _opens_sealed(body["value_zk"], BOX_KEY, BOX_JWK) == "github_pat_jj"
    assert _opens_sealed(body["value_zk"], ME_KEY, ME_JWK) == "github_pat_jj"


def test_an_unendorsed_machine_waits_and_nothing_is_written():
    box_jkt = zk.jwk_thumbprint(BOX_JWK)
    call = Recorder()
    res = vault_keeper.keep_delegated(_delegated_work([box_jkt]), pins={}, call=call,
                                      ecdh=_ecdh(ME_KEY, ME_JWK))
    assert res.granted == [] and call.posts == [] and "not endorsed" in res.skipped[0]


def test_a_recipient_canopy_web_slips_in_is_never_sealed_to():
    """A server that lists a stranger as already holding it, or a key under the wrong
    thumbprint, gets nothing: only current holders and endorsed waiting machines."""
    me_jkt, box_jkt = zk.jwk_thumbprint(ME_JWK), zk.jwk_thumbprint(BOX_JWK)
    rows = [
        {"kind": "device", "target": me_jkt, "public_jwk": ME_JWK},
        {"kind": "device", "target": zk.jwk_thumbprint(STRANGER_JWK), "public_jwk": STRANGER_JWK},
        {"kind": "device", "target": box_jkt, "public_jwk": STRANGER_JWK},   # wrong key for the target
        {"kind": "device", "target": box_jkt, "public_jwk": BOX_JWK},
    ]
    call = Recorder()
    res = vault_keeper.keep_delegated(
        _delegated_work([box_jkt], rows, [_endorse(JJ_KEY, "device", box_jkt, box_jkt)]),
        pins={"7": JJ_PIN}, call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
    assert len(res.granted) == 1
    sealed_to = {r["target"] for r in zk.parse_sealed(call.posts[0][2]["value_zk"])["r"]}
    assert sealed_to == {me_jkt, box_jkt}
    with pytest.raises(Exception):
        _opens_sealed(call.posts[0][2]["value_zk"], STRANGER_KEY, STRANGER_JWK)


def test_a_delegated_credential_trusts_the_agents_record_read_this_pass():
    box_jkt = zk.jwk_thumbprint(BOX_JWK)
    work = _delegated_work([box_jkt], endorsements=[_endorse(JJ_KEY, "device", box_jkt, box_jkt)])
    res = vault_keeper.keep_delegated(work, pins={}, call=Recorder(), ecdh=_ecdh(ME_KEY, ME_JWK))
    assert res.granted == []                              # an endorser nobody pinned
    call = Recorder()
    res = vault_keeper.keep_delegated(work, pins={}, call=call, ecdh=_ecdh(ME_KEY, ME_JWK),
                                      records={AGENT_ID: {"7": JJ_PIN}})
    assert len(res.granted) == 1 and len(call.posts) == 1


def test_a_delegated_credential_sealed_to_an_unpinned_person_is_not_resealed():
    """Nobody who holds it is dropped, and it is not sealed to a key canopy-web supplied."""
    me_jkt, box_jkt = zk.jwk_thumbprint(ME_JWK), zk.jwk_thumbprint(BOX_JWK)
    value = zk.seal_value(AGENT_ID, "github-token", KV, "github_pat_jj",
                          [("device", me_jkt, ME_JWK), ("member", "9", ED_JWK)])
    rows = [{"kind": "device", "target": me_jkt, "public_jwk": ME_JWK},
            {"kind": "member", "target": "9", "public_jwk": STRANGER_JWK},
            {"kind": "device", "target": box_jkt, "public_jwk": BOX_JWK}]
    work = {**_delegated_work([box_jkt], rows, [_endorse(JJ_KEY, "device", box_jkt, box_jkt)]), "value_zk": value}
    call = Recorder()
    res = vault_keeper.keep_delegated(work, pins={"7": JJ_PIN}, call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
    assert res.granted == [] and call.posts == [] and any("re-sealing nothing" in s for s in res.skipped)
    # With ed's real key pinned, the same work re-seals to ed (their real key) and the machine.
    rows[1] = {"kind": "member", "target": "9", "public_jwk": ED_JWK}
    res = vault_keeper.keep_delegated(work, pins={"7": JJ_PIN, "9": ED_PIN}, call=call,
                                      ecdh=_ecdh(ME_KEY, ME_JWK))
    assert len(res.granted) == 1 and len(call.posts) == 1


def test_resolve_opens_each_delegated_credential_sealed_to_this_device():
    from orchestrator import cred_resolve

    me_jkt = zk.jwk_thumbprint(ME_JWK)
    mine = zk.seal_value(AGENT_ID, "github-token", KV, "github_pat_jj", [("device", me_jkt, ME_JWK)])
    other = zk.seal_value(AGENT_ID, "sf", KV, "x", [("device", zk.jwk_thumbprint(BOX_JWK), BOX_JWK)])
    opened, errors = cred_resolve.open_delegated(
        {"github-token": {"value_zk": mine}, "sf": {"value_zk": other}}, agent_id=AGENT_ID,
        ecdh=_ecdh(ME_KEY, ME_JWK))
    assert opened == {"github-token": "github_pat_jj"}
    assert list(errors) == ["sf"]


def test_a_credential_lent_to_the_agents_team_opens_under_the_teams_id_only():
    from orchestrator import cred_resolve

    me = [("device", zk.jwk_thumbprint(ME_JWK), ME_JWK)]
    lent = zk.seal_value("team:board-1a2b", "google-delegated-eva@x.com", KV, "tok", me)
    opened, errors = cred_resolve.open_delegated(
        {"google-delegated-eva@x.com": {"value_zk": lent, "binding_id": "team:board-1a2b"}}, agent_id=AGENT_ID,
        ecdh=_ecdh(ME_KEY, ME_JWK))
    assert opened == {"google-delegated-eva@x.com": "tok"} and not errors
    opened, errors = cred_resolve.open_delegated(  # without its binding, the agent's own id does not open it
        {"google-delegated-eva@x.com": {"value_zk": lent}}, agent_id=AGENT_ID, ecdh=_ecdh(ME_KEY, ME_JWK))
    assert not opened and list(errors) == ["google-delegated-eva@x.com"]


def test_a_team_credential_is_resealed_under_the_teams_id_trusting_the_agents_endorsements():
    box_jkt = zk.jwk_thumbprint(BOX_JWK)
    me_jkt = zk.jwk_thumbprint(ME_JWK)
    work = _delegated_work([box_jkt], endorsements=[_endorse(JJ_KEY, "device", box_jkt, box_jkt)])
    work.update(binding_id="team:board-1a2b",
                value_zk=zk.seal_value("team:board-1a2b", "github-token", KV, "github_pat_jj",
                                       [("device", me_jkt, ME_JWK)]))
    call = Recorder()
    res = vault_keeper.keep_delegated(work, pins={"7": JJ_PIN}, call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
    assert res.error == "" and len(res.granted) == 1
    value = call.posts[0][2]["value_zk"]
    assert zk.open_sealed(value, "team:board-1a2b", "github-token", "device", box_jkt, BOX_KEY) == "github_pat_jj"
    with pytest.raises(Exception):
        _opens_sealed(value, BOX_KEY, BOX_JWK)  # never under the agent's own id


def test_a_custodial_answer_with_a_delegated_credential_is_opened_too():
    """A delegated credential is sealed whatever the vault's mode: a custodial agent's
    answer still has to be opened, or its GitHub token reaches git as the envelope."""
    from orchestrator import cred_resolve

    mine = zk.seal_value(AGENT_ID, "github-token", KV, "github_pat_jj",
                         [("device", zk.jwk_thumbprint(ME_JWK), ME_JWK)])
    body = {"zk": False, "values": {"FOO": "plain"}, "delegated": {"github-token": {"value_zk": mine}}}
    assert cred_resolve.has_sealed(body)
    assert not cred_resolve.has_sealed({"zk": False, "values": {"FOO": "plain"}})
    out = cred_resolve.open_zk("echo", body, agent_id=AGENT_ID, ecdh=_ecdh(ME_KEY, ME_JWK))
    assert out["values"] == {"FOO": "plain"}
    assert out["delegated"] == {"github-token": "github_pat_jj"}


# ---- an unendorsed machine names its real fixer ----------

def test_an_unendorsed_machine_says_its_own_person_confirms_it(vk):
    row = {**_machine(), "label": "DIM-SA-W175 · tpm", "runner_name": "DIM-SA-W175"}
    res = vault_keeper.keep_one(_work(vk, [row]), pins={}, call=Recorder(), ecdh=_ecdh(ME_KEY, ME_JWK))
    [why] = res.skipped
    assert why.endswith(": not endorsed — no keeper grants it until its own person confirms it (canopy-web "
                        "Settings → Device keys → DIM-SA-W175 → Confirm access, passkey), or an admin of the "
                        "vault gives it access on the vault's page (Machines → Give access). Running "
                        "`canopy vault zk keep` elsewhere will not help")


def test_a_machine_signed_by_someone_untrusted_says_so_not_unendorsed(vk):
    box_jkt = zk.jwk_thumbprint(BOX_JWK)
    pins = {"7": {"jkt": "jj-old-key", "email": "jj@dimagi.com"}}
    res = vault_keeper.keep_one(_work(vk, [_machine()], [_endorse(JJ_KEY, "device", box_jkt, box_jkt)]),
                                pins=pins, call=Recorder(), ecdh=_ecdh(ME_KEY, ME_JWK))
    assert any("vault key changed" in s for s in res.skipped)
    [mine] = [s for s in res.skipped if s.startswith("device key dk-new")]
    assert "confirmed only by someone this box does not trust" in mine and "Confirm access" not in mine


def test_an_unendorsed_machine_waiting_for_a_delegated_credential_names_its_fixer():
    box_jkt = zk.jwk_thumbprint(BOX_JWK)
    res = vault_keeper.keep_delegated(_delegated_work([box_jkt]), pins={}, call=Recorder(),
                                      ecdh=_ecdh(ME_KEY, ME_JWK))
    assert "Confirm access" in res.skipped[0] and "will not help" in res.skipped[0]


# ---- refusals reported to canopy-web ------------------------------------------------------

def test_plan_records_a_changed_key_as_a_structured_refusal():
    pins = {"9": {"jkt": "pinned-thumb", "email": "ed@dimagi.com"}}
    work = {"agent": "ace", "agent_id": AGENT_ID, "pending": [_member()]}
    targets, res = vault_keeper.plan(work, pins)
    assert targets == [] and "vault key changed" in res.skipped[0]   # the human line is unchanged
    assert res.refusals == [{"vault": "ace", "user_id": 9, "reason": "key_changed",
                             "pinned_jkt": "pinned-thumb", "current_jkt": zk.jwk_thumbprint(ED_JWK)}]


def test_plan_records_a_pin_conflict_and_keeps_a_workspace_vault_name_as_is():
    pins = {"9": {"conflict": True, "email": "ed@dimagi.com"}}
    work = {"agent": "vault:5f2c", "agent_id": AGENT_ID, "pending": [_member()]}
    _, res = vault_keeper.plan(work, pins)
    assert res.refusals == [{"vault": "vault:5f2c", "user_id": 9, "reason": "pin_conflict",
                             "pinned_jkt": "", "current_jkt": zk.jwk_thumbprint(ED_JWK)}]


def test_plan_records_no_refusal_for_a_trusted_person_or_a_machine():
    me = zk.jwk_thumbprint(ED_JWK)
    # An endorser whose key changed leaves the machine waiting, but only waiting people
    # are reported, not machines and not endorsers.
    box_jkt = zk.jwk_thumbprint(BOX_JWK)
    work = {"agent": "ace", "agent_id": AGENT_ID, "pending": [_member(), _machine()],
            "endorsements": [_endorse(JJ_KEY, "device", box_jkt, box_jkt)]}
    targets, res = vault_keeper.plan(work, {"9": {"jkt": me}, "7": {"jkt": "jj-old-key"}})
    assert [t.kind for t in targets] == ["member"]
    assert res.refusals == []
    assert any("vault key changed" in s for s in res.skipped)


def test_the_refusal_trust_decision_is_unchanged(vk):
    # Same inputs, same grants and skips as before refusals existed: nothing granted.
    pins = {"9": {"jkt": "someone-elses-key", "email": "ed@dimagi.com"}}
    call = Recorder()
    res = vault_keeper.keep_one(_work(vk, [_member()]), pins=pins, call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
    assert res.granted == [] and call.posts == [] and len(res.refusals) == 1
    assert pins == {"9": {"jkt": "someone-elses-key", "email": "ed@dimagi.com"}}


def test_report_refusals_puts_the_full_set_for_this_runner():
    a = vault_keeper.KeepResult("ace", refusals=[{"vault": "ace", "user_id": 38, "reason": "key_changed",
                                                  "pinned_jkt": "p", "current_jkt": "c"}])
    b = vault_keeper.KeepResult("vault:u1", refusals=[{"vault": "vault:u1", "user_id": 38,
                                                       "reason": "pin_conflict", "pinned_jkt": "",
                                                       "current_jkt": "c"}])
    call = Recorder()
    assert vault_keeper.report_refusals(call, "r1", [a, vault_keeper.KeepResult("x"), b]) == 2
    [(method, path, body)] = call.posts
    assert (method, path) == ("PUT", "/api/harness/runners/r1/vault-keeper/refusals")
    assert body == {"refusals": a.refusals + b.refusals}


def test_report_refusals_sends_an_empty_list_so_stale_ones_clear():
    call = Recorder()
    assert vault_keeper.report_refusals(call, "r1", []) == 0
    assert call.posts == [("PUT", "/api/harness/runners/r1/vault-keeper/refusals", {"refusals": []})]


@pytest.mark.parametrize("err", [
    __import__("orchestrator.canopy_web", fromlist=["CanopyError"]).CanopyError("404 Not Found: no route"),
    RuntimeError("connection reset"),
])
def test_a_failed_report_is_swallowed_and_logged(err, caplog):
    def call(method, path, body=None):
        raise err
    res = vault_keeper.KeepResult("ace", refusals=[{"vault": "ace", "user_id": 9, "reason": "key_changed",
                                                    "pinned_jkt": "p", "current_jkt": "c"}])
    with caplog.at_level("WARNING", logger="orchestrator.vault_keeper"):
        assert vault_keeper.report_refusals(call, "r1", [res]) is None
    assert len(caplog.records) == 1 and "could not report 1 refusal" in caplog.records[0].getMessage()


@pytest.mark.parametrize("reported, line", [
    (2, "refused people: 2 reported to canopy-web"),
    (None, "refused people: not reported to canopy-web"),
])
def test_keep_cli_says_whether_refusals_reached_canopy_web(monkeypatch, reported, line):
    from click.testing import CliRunner

    from orchestrator import vault_zk_cli

    def run_keep(*, status):
        status["refusals_reported"] = reported
        return []
    monkeypatch.setattr(vault_keeper, "run_keep", run_keep)
    out = CliRunner().invoke(vault_zk_cli.zk_group, ["keep"])
    assert out.exit_code == 0, out.output
    assert line in out.output


# ---- the signed record (v2): roles, charters, rotation ----------------------------------

from orchestrator import vault_record  # noqa: E402


def _charter(signer, box_jkt, *, tree="dimagi", by="7", email="jj@dimagi.com", **over):
    c = {"tree_root": tree, "fleet_id": "f1", "ecdh_jkt": box_jkt, "aws_account": "123456789012",
         "role_arn": "arn:aws:iam::123456789012:role/canopy-fleet-dimagi", "owner": "jj@dimagi.com",
         "issued_at": "2026-12-09T12:00:00Z", "scope": "tree", "by": by, "by_email": email,
         "by_jkt": zk.jkt(signer.public_key()), "by_public_jwk": zk.jwk(signer.public_key())}
    c.update(over)
    r, s = decode_dss_signature(signer.sign(zk.charter_msg(c).encode(), ec.ECDSA(hashes.SHA256())))
    c["sig"] = zk.b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return c


def _person(key, email, role):
    return {"jkt": zk.jkt(key.public_key()), "email": email, "role": role, "jwk": zk.jwk(key.public_key())}


JJ_ADMIN = _person(JJ_KEY, "jj@dimagi.com", "admin")


def _signed(people, charters=(), *, seq=1, signer=JJ_KEY, by="7", binding=AGENT_ID, revoked=()):
    body = {"binding": binding, "seq": seq, "people": people, "charters": list(charters)}
    r, s = decode_dss_signature(signer.sign(vault_record.record_msg(binding, seq, body).encode(),
                                            ec.ECDSA(hashes.SHA256())))
    return {"v": 2, "body": body, "by": by, "by_jkt": zk.jkt(signer.public_key()),
            "sig": zk.b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big")), "revoked": list(revoked)}


def _sealed(vk, data, binding=AGENT_ID, kv=KV, version=3):
    import json
    return {"value": zk.encrypt_value(vk, binding, vault_keeper.PINS_NAME, kv, json.dumps(data)),
            "kv": kv, "version": version}


def _fleet_work(vk, data, **extra):
    return _with_record({**_work(vk, [_machine()]), **extra}, _sealed(vk, data))


BOX_JKT = zk.jwk_thumbprint(BOX_JWK)


def test_a_fleet_machine_whose_charter_is_in_the_vaults_signed_record_gets_a_copy(vk):
    data = _signed({"7": JJ_ADMIN}, [_charter(JJ_KEY, BOX_JKT)])
    call = Recorder()
    res = vault_keeper.keep_one(_fleet_work(vk, data), pins={}, call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
    assert len(res.granted) == 1, res.skipped
    [w] = call.posts[0][2]["wraps"]
    assert _opens(w["wrap"], BOX_KEY, BOX_JWK, zk.device_info(AGENT_ID, KV, BOX_JKT)) == vk
    assert [p[0] for p in call.posts] == ["POST"]          # a signed record is never written by a keeper


def test_a_charter_canopy_web_hands_over_outside_the_record_counts_for_nothing(vk):
    """canopy-web cannot add a charter: only the record (under the vault key) holds them."""
    work = {**_fleet_work(vk, _signed({"7": JJ_ADMIN})), "charters": [_charter(JJ_KEY, BOX_JKT)], "tree": "dimagi"}
    call = Recorder()
    res = vault_keeper.keep_one(work, pins={"7": JJ_PIN}, call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
    assert res.granted == [] and call.posts == []


def test_a_withdrawn_or_revoked_charter_counts_for_nothing(vk):
    c = _charter(JJ_KEY, BOX_JKT)
    for data, extra in ((_signed({"7": JJ_ADMIN}, [c]), {"withdrawn": [c["sig"]]}),
                        (_signed({"7": JJ_ADMIN}, [c], revoked=[c["sig"]]), {})):
        call = Recorder()
        res = vault_keeper.keep_one(_fleet_work(vk, data, **extra), pins={}, call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
        assert res.granted == [] and call.posts == []


def test_a_charter_by_a_member_or_by_someone_the_record_does_not_name_counts_for_nothing(vk):
    member = _person(ED_KEY, "ed@dimagi.com", "member")
    for people, c in (({"7": JJ_ADMIN, "9": member}, _charter(ED_KEY, BOX_JKT, by="9", email="ed@dimagi.com")),
                      ({"7": JJ_ADMIN}, _charter(ED_KEY, BOX_JKT, by="9", email="ed@dimagi.com")),
                      ({"7": JJ_ADMIN}, {**_charter(JJ_KEY, BOX_JKT), "role_arn": "changed"})):
        call = Recorder()
        res = vault_keeper.keep_one(_fleet_work(vk, _signed(people, [c])), pins={}, call=call,
                                    ecdh=_ecdh(ME_KEY, ME_JWK))
        assert res.granted == [] and call.posts == []


def test_a_record_not_signed_by_an_admin_it_names_is_not_trusted_at_all(vk):
    member = _person(ED_KEY, "ed@dimagi.com", "member")
    c = _charter(JJ_KEY, BOX_JKT)
    bad = [
        _signed({"7": JJ_ADMIN, "9": member}, [c], signer=ED_KEY, by="9"),   # a member signs
        {**_signed({"7": JJ_ADMIN}, [c]), "sig": _signed({"7": JJ_ADMIN})["sig"]},  # body changed
        _signed({"7": JJ_ADMIN}, [c], binding="another-vault"),               # another vault's
    ]
    for data in bad:
        call = Recorder()
        res = vault_keeper.keep_one(_fleet_work(vk, data), pins={}, call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
        assert res.granted == [] and call.posts == [] and "cannot be trusted" in res.error


def test_the_box_refuses_an_older_record_or_one_signed_by_someone_who_was_not_an_admin(vk, tmp_path):
    chain = vault_record.Chain(tmp_path / "records.json")
    c = _charter(JJ_KEY, BOX_JKT)
    ok = vault_keeper.keep_one(_fleet_work(vk, _signed({"7": JJ_ADMIN}, [c], seq=5)), pins={}, call=Recorder(),
                               ecdh=_ecdh(ME_KEY, ME_JWK), chain=chain)
    assert ok.granted
    # canopy-web replays an older version (say, from before a charter was taken out).
    old = vault_keeper.keep_one(_fleet_work(vk, _signed({"7": JJ_ADMIN}, [c], seq=4)), pins={},
                                call=Recorder(), ecdh=_ecdh(ME_KEY, ME_JWK),
                                chain=vault_record.Chain(tmp_path / "records.json"))
    assert old.granted == [] and "went back" in old.error
    # A new admin who signs their own promotion: not an admin of the record this box knew.
    ed_admin = _person(ED_KEY, "ed@dimagi.com", "admin")
    took = vault_keeper.keep_one(_fleet_work(vk, _signed({"9": ed_admin}, [_charter(ED_KEY, BOX_JKT, by="9")],
                                                         seq=6, signer=ED_KEY, by="9")),
                                 pins={}, call=Recorder(), ecdh=_ecdh(ME_KEY, ME_JWK), chain=chain)
    assert took.granted == [] and "not an owner or admin" in took.error
    # Nor may an unsigned record replace a signed one.
    v1 = vault_keeper.keep_one(_fleet_work(vk, {"v": 1, "people": {"7": JJ_PIN}}), pins={}, call=Recorder(),
                               ecdh=_ecdh(ME_KEY, ME_JWK), chain=chain)
    assert v1.granted == [] and v1.error


def test_people_in_a_signed_record_are_trusted_and_nothing_is_written_back(vk):
    data = _signed({"7": JJ_ADMIN, "9": _person(ED_KEY, "ed@dimagi.com", "member")})
    call = Recorder()
    work = _with_record(_work(vk, [_member()]), _sealed(vk, data))
    res = vault_keeper.keep_one(work, pins={"5": {"jkt": "x", "email": "x"}}, call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
    assert len(res.granted) == 1 and [p[0] for p in call.posts] == ["POST"]


def test_a_workspace_vault_takes_a_charter_from_its_own_signed_record(vk):
    c = _charter(JJ_KEY, BOX_JKT)
    work = _workspace_work(vk, [])
    work["pins"] = _sealed(vk, _signed({"7": JJ_ADMIN}, [c], binding=BINDING), binding=BINDING)
    work["pins_path"] = "/x/pins"
    call = Recorder()
    res = vault_keeper.keep_one(work, pins={}, call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
    assert len(res.granted) == 1


# -- rotation after a withdrawal --

def _rotation(vk, data, *, values, holders, leave_out=(BOX_JKT,), withdrawn=()):
    work = _fleet_work(vk, data, withdrawn=list(withdrawn))
    work["pending"] = []
    work["rotate"] = {"leave_out": list(leave_out), "values": values, "wraps": holders,
                      "path": "/api/harness/runners/r1/vault-keeper/ace/rotate"}
    return work


def _holder_member(key, jwk, uid, email):
    return {"kind": "member", "target": uid, "public_jwk": jwk, "email": email, "label": email}


def test_withdrawing_a_charter_rotates_the_vault_away_from_the_fleet(vk):
    import json
    c = _charter(JJ_KEY, BOX_JKT)
    data = _signed({"7": JJ_ADMIN}, [c])
    secret = zk.encrypt_value(vk, AGENT_ID, "GH_TOKEN", KV, "s3cret")
    holders = [_holder_member(JJ_KEY, JJ_JWK, "7", "jj@dimagi.com"), _machine(), _machine("dk-me", ME_JWK)]
    call = Recorder()
    res = vault_keeper.keep_one(_rotation(vk, data, values={"GH_TOKEN": secret}, holders=holders,
                                          withdrawn=[c["sig"]]),
                                pins={}, call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
    assert res.error == "" and res.done == [f"rotated to key version {KV + 1}"]
    [(method, path, body)] = call.posts
    assert path.endswith("/rotate") and body["new_kv"] == KV + 1
    targets = {(w["kind"], w["target"]) for w in body["wraps"]}
    assert targets == {("member", "7"), ("device", "dk-me")}   # the withdrawn fleet's machine is out
    [jj] = [w for w in body["wraps"] if w["kind"] == "member"]
    nvk = _opens(jj["wrap"], JJ_KEY, JJ_JWK, zk.member_info(AGENT_ID, KV + 1, "7"))
    assert nvk != vk
    [v] = body["values"]
    assert zk.decrypt_value(nvk, AGENT_ID, "GH_TOKEN", KV + 1, v["value_zk"]) == "s3cret"
    carried = json.loads(zk.decrypt_value(nvk, AGENT_ID, vault_keeper.PINS_NAME, KV + 1, body["pins"]))
    assert carried["revoked"] == [c["sig"]] and carried["body"] == data["body"]
    # The carried record verifies, and its revoked charter does not count.
    assert vault_record.parse(carried, AGENT_ID).charters == []


def test_a_rotation_keeps_this_box_and_vouched_for_machines_but_never_an_unvouched_key(vk):
    data = _signed({"7": JJ_ADMIN})
    holders = [_holder_member(ED_KEY, ED_JWK, "9", "ed@dimagi.com"), _machine("dk-me", ME_JWK), _machine()]
    call = Recorder()
    res = vault_keeper.keep_one(_rotation(vk, data, values={}, holders=holders, leave_out=["some-other-fleet"]),
                                pins={}, call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
    [(_, _, body)] = call.posts
    assert {(w["kind"], w["target"]) for w in body["wraps"]} == {("device", "dk-me")}
    assert any("left out" in s for s in res.skipped)


def test_a_vault_with_a_value_still_sealed_is_not_rotated_by_a_keeper(vk):
    call = Recorder()
    res = vault_keeper.keep_one(_rotation(vk, _signed({"7": JJ_ADMIN}), values={"X": "zks1:abc"}, holders=[]),
                                pins={}, call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
    assert call.posts == [] and "sealed" in res.error


def test_a_campaigns_rotation_leaves_out_a_holder_it_allows_no_key_for(vk):
    """A rotation campaign (canopy-web's `rotate.campaign`) puts its algs on every row: a P-256
    holder under an RSA-only campaign fails its wrap and is left out, never downgraded."""
    holders = [{**_holder_member(JJ_KEY, JJ_JWK, "7", "jj@dimagi.com"), "kem_algs": ["ecdh-es"]},
               {**_machine("dk-me", ME_JWK), "kem_algs": ["rsa-oaep-4096"]}]
    work = _rotation(vk, _signed({"7": JJ_ADMIN}), values={}, holders=holders, leave_out=[])
    work["rotate"].update(campaign="c1", entry="i1", reason="move to RSA-4096", required=True,
                          report_path="/api/harness/runners/r1/vault-keeper/rotation-entries/i1/report")
    call = Recorder()
    res = vault_keeper.keep_one(work, pins={}, call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
    [(_, path, body)] = call.posts
    assert path.endswith("/rotate") and {(w["kind"], w["target"]) for w in body["wraps"]} == {("member", "7")}
    assert any("dk-me" in s and "left out of the new key" in s for s in res.skipped)
    assert res.done == [f"rotated to key version {KV + 1} for rotation campaign c1 (move to RSA-4096)"]


def test_a_campaigns_rotation_a_keeper_cannot_do_is_reported(vk):
    work = _rotation(vk, _signed({"7": JJ_ADMIN}), values={"X": "zks1:abc"}, holders=[])
    work["rotate"].update(campaign="c1", entry="i1", report_path="/api/harness/runners/r1/vault-keeper/"
                                                                "rotation-entries/i1/report")
    call = Recorder()
    res = vault_keeper.keep_one(work, pins={}, call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
    [(method, path, body)] = call.posts
    assert path.endswith("/rotation-entries/i1/report") and body["ok"] is False and "sealed" in body["detail"]
    assert "sealed" in res.error


def test_a_keeper_on_the_withdrawn_fleet_leaves_itself_out(vk):
    me_jkt = zk.jwk_thumbprint(ME_JWK)
    holders = [_holder_member(JJ_KEY, JJ_JWK, "7", "jj@dimagi.com"), _machine("dk-me", ME_JWK)]
    call = Recorder()
    vault_keeper.keep_one(_rotation(vk, _signed({"7": JJ_ADMIN}), values={}, holders=holders, leave_out=[me_jkt]),
                          pins={}, call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
    [(_, _, body)] = call.posts
    assert {(w["kind"], w["target"]) for w in body["wraps"]} == {("member", "7")}


# ---- key succession: a new key the old one vouched for ---------------------------------------

def _succession(old, new_jwk, user="9", at="2026-12-09T12:00:00+00:00"):
    old_jkt, new_jkt = zk.jkt(old.public_key()), zk.jwk_thumbprint(new_jwk)
    msg = vault_record.succession_msg(user, old_jkt, new_jkt, at).encode()
    r, s = decode_dss_signature(old.sign(msg, ec.ECDSA(hashes.SHA256())))
    return {"user_id": user, "old_jkt": old_jkt, "new_jkt": new_jkt, "old_jwk": zk.jwk(old.public_key()),
            "issued_at": at, "sig": zk.b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))}


ED2_KEY, ED2_JWK = _key()       # ed's next key
ED3_KEY, ED3_JWK = _key()       # and the one after


def test_a_person_whose_pinned_key_signed_for_their_new_one_gets_a_copy_with_no_admin(vk):
    work = _with_record({**_work(vk, [_member(jwk=ED3_JWK)]),
                         "successions": {"9": [_succession(ED_KEY, ED2_JWK), _succession(ED2_KEY, ED3_JWK)]}},
                        {"value": "", "kv": 0, "version": 0})
    call = Recorder()
    res = vault_keeper.keep_one(work, pins={"9": dict(ED_PIN)}, call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
    assert len(res.granted) == 1 and res.refusals == [], res.skipped
    [w] = call.posts[0][2]["wraps"]
    assert _opens(w["wrap"], ED3_KEY, ED3_JWK, zk.member_info(AGENT_ID, KV, "9")) == vk
    # An unsigned record is brought up to date with the key it now trusts.
    method, _, body = call.posts[1]
    import json
    rec = json.loads(zk.decrypt_value(vk, AGENT_ID, vault_keeper.PINS_NAME, KV, body["value"]))
    assert method == "PUT" and rec["people"]["9"]["jkt"] == zk.jwk_thumbprint(ED3_JWK)


@pytest.mark.parametrize("bad", ["signed_by_another_key", "another_person", "tampered", "none"])
def test_a_changed_key_without_a_good_succession_still_waits_for_an_admin(vk, bad):
    link = _succession(ED_KEY, ED2_JWK)
    links = {"signed_by_another_key": [_succession(JJ_KEY, ED2_JWK) | {"old_jkt": ED_PIN["jkt"],
                                                                       "old_jwk": ED_JWK}],
             "another_person": [_succession(ED_KEY, ED2_JWK, user="7")],
             "tampered": [link | {"new_jkt": zk.jwk_thumbprint(BOX_JWK)}],
             "none": []}[bad]
    work = {**_work(vk, [_member(jwk=ED2_JWK)]), "successions": {"9": links}}
    call = Recorder()
    res = vault_keeper.keep_one(work, pins={"9": dict(ED_PIN)}, call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
    assert res.granted == [] and call.posts == []
    assert [r["reason"] for r in res.refusals] == ["key_changed"]


def test_a_box_pin_and_a_record_one_step_apart_by_succession_do_not_conflict(vk):
    work = _with_record({**_work(vk, [_member(jwk=ED2_JWK)]),
                         "successions": {"9": [_succession(ED_KEY, ED2_JWK)]}},
                        _sealed(vk, {"v": 1, "people": {"9": _pin(ED2_JWK, "ed@dimagi.com")}}))
    call = Recorder()
    res = vault_keeper.keep_one(work, pins={"9": dict(ED_PIN)}, call=call, ecdh=_ecdh(ME_KEY, ME_JWK))
    assert len(res.granted) == 1, res.skipped


def test_an_admin_who_replaced_their_key_keeps_their_charters_and_signs_the_next_record(vk):
    jj2, jj2_jwk = _key()
    link = _succession(JJ_KEY, jj2_jwk, user="7")
    chain = vault_record.Chain(memory=True)
    c = _charter(JJ_KEY, BOX_JKT)                                     # signed with the old key
    first = _signed({"7": JJ_ADMIN}, [c])
    vault_keeper.keep_one(_fleet_work(vk, first), pins={}, call=Recorder(), ecdh=_ecdh(ME_KEY, ME_JWK),
                          chain=chain)
    # The next version names jj's new key and is signed by it.
    nxt = _signed({"7": _person(jj2, "jj@dimagi.com", "admin")}, [c], seq=2, signer=jj2)
    for succ, granted in (({"7": [link]}, 1), ({}, 0)):
        call = Recorder()
        res = vault_keeper.keep_one(_fleet_work(vk, nxt, successions=succ), pins={}, call=call,
                                    ecdh=_ecdh(ME_KEY, ME_JWK), chain=vault_record.Chain(memory=True)
                                    if not succ else chain)
        assert len(res.granted) == granted, (res.error, res.skipped)
    # Without the link the box that saw version 1 refuses a version signed by an unknown key.
    res = vault_keeper.keep_one(_fleet_work(vk, nxt), pins={}, call=Recorder(),
                                ecdh=_ecdh(ME_KEY, ME_JWK), chain=_chain_at(first))
    assert "not an owner or admin" in res.error


def _chain_at(data):
    ch = vault_record.Chain(memory=True)
    ch.accept(AGENT_ID, vault_record.parse(data, AGENT_ID))
    return ch


def test_a_delegated_credential_follows_the_fleet_charter_in_the_agents_signed_record(vk):
    """A chartered fleet machine that runs the agent gets its delegated GitHub token too,
    on the charter the vault's own signed record holds (read in this pass), and on nothing
    canopy-web hands over beside it."""
    data = _signed({"7": JJ_ADMIN}, [_charter(JJ_KEY, BOX_JKT)])
    records, charters = {}, {}
    vault_keeper.keep_one(_fleet_work(vk, data), pins={}, call=Recorder(), ecdh=_ecdh(ME_KEY, ME_JWK),
                          records=records, charters=charters)
    assert [c["ecdh_jkt"] for c in charters[AGENT_ID]] == [BOX_JKT]
    work = _delegated_work([BOX_JKT])
    # Without this pass's record, the same machine waits.
    res = vault_keeper.keep_delegated(work, pins={}, call=Recorder(), ecdh=_ecdh(ME_KEY, ME_JWK),
                                      records=records)
    assert res.granted == []
    # A charter canopy-web lists beside the work counts for nothing.
    res = vault_keeper.keep_delegated({**work, "charters": [_charter(JJ_KEY, BOX_JKT)]}, pins={},
                                      call=Recorder(), ecdh=_ecdh(ME_KEY, ME_JWK), records=records)
    assert res.granted == []
    call = Recorder()
    res = vault_keeper.keep_delegated(work, pins={}, call=call, ecdh=_ecdh(ME_KEY, ME_JWK),
                                      records=records, charters=charters)
    assert len(res.granted) == 1
    assert _opens_sealed(call.posts[0][2]["value_zk"], BOX_KEY, BOX_JWK) == "github_pat_jj"
    # Withdrawn: the machine waits again.
    withdrawn = {**work, "withdrawn": [charters[AGENT_ID][0]["sig"]]}
    res = vault_keeper.keep_delegated(withdrawn, pins={}, call=Recorder(), ecdh=_ecdh(ME_KEY, ME_JWK),
                                      records=records, charters=charters)
    assert res.granted == []


def _delegated_with_record(vk, data, **rec):
    """A delegated credential's work carrying the agent vault's record, as canopy-web sends
    it to a box that holds the vault key but had no vault work for it this pass."""
    me = _ecdh(ME_KEY, ME_JWK)
    record = {"kv": KV, "device_key": "dk-me",
              "wrap": zk.wrap_ecdh_es(vk, ME_JWK, zk.device_info(AGENT_ID, KV, me.jkt)),
              "pins": _sealed(vk, data), "withdrawn": [], "successions": {}, **rec}
    return {**_delegated_work([BOX_JKT]), "record": record}


def test_a_delegated_credential_reads_the_agents_signed_record_itself_when_the_pass_did_not(vk):
    """The lender's box keeps no vault work for the agent (nobody waits for its key), yet
    the chartered fleet machine gets the credential: the box opens the record with its own
    copy of the vault key and verifies it as `keep_one` would."""
    data = _signed({"7": JJ_ADMIN}, [_charter(JJ_KEY, BOX_JKT)])
    call = Recorder()
    records, charters = {}, {}
    res = vault_keeper.keep_delegated(_delegated_with_record(vk, data), pins={}, call=call,
                                      ecdh=_ecdh(ME_KEY, ME_JWK), records=records, charters=charters)
    assert res.error == "" and len(res.granted) == 1, (res.error, res.skipped)
    assert _opens_sealed(call.posts[0][2]["value_zk"], BOX_KEY, BOX_JWK) == "github_pat_jj"
    assert [c["ecdh_jkt"] for c in charters[AGENT_ID]] == [BOX_JKT] and "7" in records[AGENT_ID]
    # Run with no dicts at all (as a single call would): the same.
    call = Recorder()
    res = vault_keeper.keep_delegated(_delegated_with_record(vk, data), pins={}, call=call,
                                      ecdh=_ecdh(ME_KEY, ME_JWK))
    assert len(res.granted) == 1


def test_a_delegated_record_that_is_withdrawn_revoked_or_unsigned_counts_for_nothing(vk):
    c = _charter(JJ_KEY, BOX_JKT)
    member = _person(ED_KEY, "ed@dimagi.com", "member")
    cases = [
        (_signed({"7": JJ_ADMIN}, [c]), {"withdrawn": [c["sig"]]}, ""),
        (_signed({"7": JJ_ADMIN}, [c], revoked=[c["sig"]]), {}, ""),
        (_signed({"7": JJ_ADMIN, "9": member}, [_charter(ED_KEY, BOX_JKT, by="9")]), {}, ""),
        (_signed({"7": JJ_ADMIN, "9": member}, [c], signer=ED_KEY, by="9"), {}, "cannot be trusted"),
        (_signed({"7": JJ_ADMIN}, [c], binding="another-vault"), {}, "cannot be trusted"),
    ]
    for data, rec, err in cases:
        call = Recorder()
        res = vault_keeper.keep_delegated(_delegated_with_record(vk, data, **rec), pins={}, call=call,
                                          ecdh=_ecdh(ME_KEY, ME_JWK))
        assert res.granted == [] and call.posts == [], (data, rec)
        assert err in res.error


def test_a_delegated_record_under_a_key_this_box_cannot_open_grants_on_endorsements_only(vk):
    """A wrap that is not to this box (or a record canopy-web made under another key) is no
    record at all: only an endorsement by a pinned person can still let the machine in."""
    data = _signed({"7": JJ_ADMIN}, [_charter(JJ_KEY, BOX_JKT)])
    stranger = zk.wrap_ecdh_es(vk, STRANGER_JWK, zk.device_info(AGENT_ID, KV, zk.jwk_thumbprint(STRANGER_JWK)))
    res = vault_keeper.keep_delegated(_delegated_with_record(vk, data, wrap=stranger), pins={},
                                      call=Recorder(), ecdh=_ecdh(ME_KEY, ME_JWK))
    assert res.granted == [] and res.error == ""
    other = os.urandom(32)
    res = vault_keeper.keep_delegated({**_delegated_with_record(vk, data), "record": {
        **_delegated_with_record(vk, data)["record"], "pins": _sealed(other, data)}},
        pins={}, call=Recorder(), ecdh=_ecdh(ME_KEY, ME_JWK))
    assert res.granted == [] and "does not open" in res.error


def test_a_delegated_record_rolled_back_below_what_this_box_accepted_is_refused(vk, tmp_path):
    chain = vault_record.Chain(tmp_path / "records.json")
    c = _charter(JJ_KEY, BOX_JKT)
    newer = _signed({"7": JJ_ADMIN}, [], seq=5)
    chain.accept(AGENT_ID, vault_record.parse(newer, AGENT_ID))
    res = vault_keeper.keep_delegated(_delegated_with_record(vk, _signed({"7": JJ_ADMIN}, [c], seq=2)),
                                      pins={}, call=Recorder(), ecdh=_ecdh(ME_KEY, ME_JWK), chain=chain)
    assert res.granted == [] and "cannot be trusted" in res.error


def test_this_pass_s_record_wins_over_the_one_beside_the_credential(vk):
    """When `keep_one` already read the vault, the copy sent beside the credential is not
    read again (and cannot add a charter the pass's record lacks)."""
    data = _signed({"7": JJ_ADMIN}, [_charter(JJ_KEY, BOX_JKT)])
    records, charters = {AGENT_ID: {"7": JJ_PIN}}, {AGENT_ID: []}
    res = vault_keeper.keep_delegated(_delegated_with_record(vk, data), pins={}, call=Recorder(),
                                      ecdh=_ecdh(ME_KEY, ME_JWK), records=records, charters=charters)
    assert res.granted == [] and charters[AGENT_ID] == []
