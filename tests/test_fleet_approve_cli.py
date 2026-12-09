"""`canopy fleet approve`: the fleet key is checked against KMS with the person's own AWS
sign-in, never taken from canopy-web; any disagreement approves nothing; the page it opens
carries the KMS key; the stored approval is checked against the person's vault key."""
from __future__ import annotations

import base64
import subprocess

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from orchestrator import fleet_approve_cli as fa
from orchestrator import vault_zk as zk

FLEET_KEY = ec.generate_private_key(ec.SECP256R1())
FLEET_JKT = zk.jkt(FLEET_KEY.public_key())
TREE_KEY = ec.generate_private_key(ec.SECP256R1())
ME = ec.generate_private_key(ec.SECP256R1())
ROLE = "arn:aws:iam::123456789012:role/canopy-fleet-dimagi"


def _der(key) -> str:
    return base64.b64encode(key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)).decode()


class FakeAws:
    def __init__(self, account="123456789012", role=ROLE, key=FLEET_KEY, tree_key=TREE_KEY):
        self.account, self.role, self.key, self.tree_key, self.calls = account, role, key, tree_key, []

    def __call__(self, argv, **_):
        self.calls.append(argv)
        out = ""
        if argv[1:3] == ["sts", "get-caller-identity"]:
            out = self.account
        elif argv[1:3] == ["cloudformation", "describe-stacks"]:
            stack = argv[argv.index("--stack-name") + 1]
            out = "arn:aws:kms:us-east-1:123456789012:key/k1" if stack.endswith("-ecdh") else self.role
        elif argv[1:3] == ["kms", "get-public-key"]:
            out = _der(self.tree_key if argv[argv.index("--key-id") + 1].startswith("alias/") else self.key)
        return subprocess.CompletedProcess(argv, 0, out + "\n", "")


def _offer(**over):
    o = {"tree": None, "fleet_name": "dimagi", "tree_root": "dimagi", "fleet_id": "f1", "ecdh_jkt": FLEET_JKT,
         "aws_account": "123456789012", "role_arn": ROLE, "owner": "jj@dimagi.com", "issued_at": "t0",
         "can_sign": True, "mine": None, "charters": []}
    o.update(over)
    return o


class Web:
    def __init__(self, offers):
        self.offers = offers

    def __call__(self, method, path, body=None):
        if path == f"{fa.FLEETS}/":
            return [{"id": "f1", "name": "dimagi", "workspace": "dimagi", "status": "active", "region": "us-east-1"}]
        if path == f"{fa.FLEETS}/f1/charter":
            return self.offers
        if path == f"{fa.FLEETS}/trees/t2":
            return {"workspace": "marshellis"}
        raise AssertionError(path)


def _check(offers, aws=None, **kw):
    return fa.check("dimagi", tree=kw.pop("tree", None), aws=fa.Aws(run=aws or FakeAws()), call=Web(offers),
                    base_url="https://canopy.example", **kw)


def test_the_page_it_opens_names_the_key_kms_holds():
    c = _check([_offer()])
    assert c.kms_jkt == FLEET_JKT
    assert c.url == f"https://canopy.example/w/dimagi/settings/topology/fleets/f1?kms={FLEET_JKT}&tree=own"


def test_another_trees_key_is_read_from_its_own_kms_alias():
    aws = FakeAws()
    c = _check([_offer(tree="t2", tree_root="marshellis", ecdh_jkt=zk.jkt(TREE_KEY.public_key()))], aws=aws)
    assert c.url.endswith("&tree=t2")
    assert ["alias/canopy-runner-ecdh/canopy-fleet-dimagi/marshellis"] == [
        a[a.index("--key-id") + 1] for a in aws.calls if a[1:3] == ["kms", "get-public-key"]]


@pytest.mark.parametrize("aws,offer,says", [
    (FakeAws(key=ec.generate_private_key(ec.SECP256R1())), {}, "NOT the key in the fleet's KMS key"),
    (FakeAws(account="999999999999"), {}, "sign in to the fleet's account"),
    (FakeAws(role="arn:aws:iam::123456789012:role/other"), {}, "names role"),
    (FakeAws(), {"can_sign": False}, "only an admin"),
])
def test_any_disagreement_approves_nothing(aws, offer, says):
    with pytest.raises(fa.ApproveError, match=says):
        _check([_offer(**offer)], aws=aws)


def _signed_mine(signer, **over):
    o = _offer()
    c = {**{k: o[k] for k in ("tree_root", "fleet_id", "aws_account", "role_arn", "owner")},
         "ecdh_jkt": FLEET_JKT, "issued_at": "t1", **over}
    r, s = decode_dss_signature(signer.sign(zk.charter_msg(c).encode(), ec.ECDSA(hashes.SHA256())))
    return {"ecdh_jkt": FLEET_JKT, "issued_at": "t1", "by_jkt": zk.jkt(signer.public_key()),
            "sig": zk.b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))}


def test_the_stored_approval_must_be_signed_by_my_vault_key_for_the_kms_key():
    c = _check([_offer()])
    mine = zk.jwk(ME.public_key())
    assert fa.stored_approval(c, Web([_offer()]), mine) is None
    assert fa.stored_approval(c, Web([_offer(mine=_signed_mine(ME))]), mine)["issued_at"] == "t1"
    with pytest.raises(fa.ApproveError, match="not your vault key"):
        fa.stored_approval(c, Web([_offer(mine=_signed_mine(ec.generate_private_key(ec.SECP256R1())))]), mine)
