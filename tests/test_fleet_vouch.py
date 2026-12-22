"""A chartered fleet's machine vouches for the fleet's RSA key (`fleet_vouch`)."""
from __future__ import annotations

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from orchestrator import device_key, fleet_vouch
from orchestrator import vault_zk as zk

def _ec(d: int):
    return ec.derive_private_key(d, ec.SECP256R1())


FLEET, SIGNER = _ec(0x1111), _ec(0x2222)


def _pem(priv) -> bytes:
    return priv.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                              serialization.NoEncryption())


@pytest.fixture(scope="module")
def rsa_pem():
    return _pem(device_key._generate_rsa())


def _rsa(pem, store=device_key.RSA_STORE_KMS):
    k = device_key._sw_rsa_key(pem)
    return device_key.RsaKey(k.kind, k.public_jwk, k._decrypt, store)


def _sign(priv, msg: str) -> str:
    r, s = decode_dss_signature(priv.sign(msg.encode(), ec.ECDSA(hashes.SHA256())))
    return zk.b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))


def _charter(rsa_kid, *, signer=SIGNER, fleet=FLEET, **over) -> dict:
    c = {"id": "c1", "tree_root": "dimagi", "fleet_id": "f1", "ecdh_jkt": zk.jkt(fleet.public_key()),
         "aws_account": "1", "role_arn": "arn:aws:iam::1:role/r", "owner": "o@example.org",
         "issued_at": "2026-12-10T12:00:00Z", "by_jkt": zk.jkt(signer.public_key()),
         "by_public_jwk": zk.jwk(signer.public_key()), "rsa_kid": rsa_kid}
    c["sig"] = _sign(signer, zk.charter_msg(c))
    return {**c, **over}


def _answer(rows, rsa, *, fleet=FLEET):
    calls = []
    n = fleet_vouch.answer(rows, call=lambda *a: calls.append(a), runner_id="r1",
                           ecdh=device_key._sw_ecdh_key(_pem(fleet)), load_rsa=lambda: rsa)
    assert n == len(calls)
    return calls


def test_the_vouch_is_the_one_the_signers_browser_computes():
    """The same fixed values as canopy-web's `charterVouch.test.ts`."""
    fp, sp = zk.point(FLEET.public_key()), zk.point(SIGNER.public_key())
    c = {"tree_root": "dimagi", "fleet_id": "f1", "ecdh_jkt": zk.jkt(FLEET.public_key()),
         "by_jkt": zk.jkt(SIGNER.public_key()), "sig": "S1"}
    z = FLEET.exchange(ec.ECDH(), SIGNER.public_key())
    assert z == SIGNER.exchange(ec.ECDH(), FLEET.public_key())
    assert zk.charter_vouch_msg(c, "RK") == (
        f"canopy-vault/v3/charter-rsa-vouch|dimagi|f1|{c['ecdh_jkt']}|rsa-oaep-4096|RK|{c['by_jkt']}|S1")
    assert zk.charter_vouch_mac(z, fp, sp, c, "RK") == "sF0M4FrSs-FCh6h5rQkPtIp6ONe1XOpk4-jYRso7Xus"


def test_a_fleet_machine_vouches_for_its_own_rsa_key_to_the_signer(rsa_pem):
    rsa = _rsa(rsa_pem)
    c = _charter(rsa.kid)
    [(method, path, body)] = _answer([c], rsa)
    assert (method, path) == ("PUT", "/api/harness/runners/r1/vault-keeper/fleet-vouches/c1")
    z = SIGNER.exchange(ec.ECDH(), FLEET.public_key())
    assert body == {"rsa_kid": rsa.kid, "mac": zk.charter_vouch_mac(
        z, zk.point(FLEET.public_key()), zk.point(SIGNER.public_key()), c, rsa.kid)}


def test_it_vouches_for_no_key_but_its_own(rsa_pem):
    assert _answer([_charter("another-kid")], _rsa(rsa_pem)) == []


def test_it_answers_only_the_person_who_signed_the_charter(rsa_pem):
    """canopy-web naming another key as the signer's gets nothing computed with it."""
    rsa = _rsa(rsa_pem)
    other = _ec(0x3333)
    swapped = _charter(rsa.kid, by_public_jwk=zk.jwk(other.public_key()), by_jkt=zk.jkt(other.public_key()))
    assert _answer([swapped, _charter(rsa.kid, tree_root="other")], rsa) == []


def test_a_charter_for_another_fleets_key_is_not_answered(rsa_pem):
    rsa = _rsa(rsa_pem)
    assert _answer([_charter(rsa.kid, fleet=_ec(0x4444))], rsa) == []


def test_a_key_kept_in_a_file_is_no_fleets(rsa_pem):
    rsa = _rsa(rsa_pem, store=device_key.RSA_STORE_SOFTWARE)
    assert _answer([_charter(rsa.kid)], rsa) == []


def test_a_public_key_this_box_cannot_open_is_not_vouched_for(rsa_pem):
    mine, other = _rsa(rsa_pem), _rsa(_pem(device_key._generate_rsa()))
    swapped = device_key.RsaKey(mine.kind, other.public_jwk, mine._decrypt, mine.store)
    assert _answer([_charter(swapped.kid)], swapped) == []


def test_one_bad_row_or_a_refused_send_costs_nothing_else(rsa_pem):
    rsa = _rsa(rsa_pem)

    def refuse(*_a):
        raise RuntimeError("503")
    assert fleet_vouch.answer([{}, _charter(rsa.kid)], call=refuse, runner_id="r1",
                              ecdh=device_key._sw_ecdh_key(_pem(FLEET)), load_rsa=lambda: rsa) == 0

    def broken():
        raise device_key.DeviceKeyError("no KMS")
    assert fleet_vouch.answer([_charter(rsa.kid)], call=refuse, runner_id="r1",
                              ecdh=device_key._sw_ecdh_key(_pem(FLEET)), load_rsa=broken) == 0
