"""`canopy test-person create|token` and `canopy agent rotate-own-login`: canopy-web locks the value
it makes to this machine; the command opens it, encrypts it `zk1` under the agent's vault key and
stores it, in one step, giving it up when anything fails (canopy-web: agent_mints.py)."""
from __future__ import annotations

import json
import os

import pytest
from click.testing import CliRunner
from cryptography.hazmat.primitives.asymmetric import ec

from orchestrator import canopy_web, device_key, vault_mint_cli
from orchestrator import vault_zk as zk

AGENT_ID = "6f1c0d2e-agent"
TOKEN = "cpat_SENTINEL-never-printed"


def _ecdh(priv) -> device_key.EcdhKey:
    jwk = zk.jwk(priv.public_key())

    def derive(point: bytes) -> bytes:
        return priv.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point))
    return device_key.EcdhKey("software", jwk, derive)


class Box:
    """This machine: its ECDH key, the agent's vault key, and a fake canopy-web."""

    def __init__(self, monkeypatch, *, name="VIEWER_TEST_PAT", kv=1, put_status=200):
        self.me = _ecdh(ec.generate_private_key(ec.SECP256R1()))
        self.vk = os.urandom(32)
        self.name, self.kv, self.put_status = name, kv, put_status
        self.calls: list[tuple] = []
        monkeypatch.setattr(canopy_web, "call", self.call)
        monkeypatch.setattr(device_key, "proof_or_reason", lambda method, url: ({"DPoP": f"proof:{method}:{url}"}, ""))
        monkeypatch.setattr(device_key, "load_ecdh", lambda *a, **kw: self.me)
        monkeypatch.setattr(device_key, "load_rsa", lambda *a, **kw: None)

    def mint(self) -> dict:
        return {"id": "m-1", "agent": "scout", "agent_id": AGENT_ID, "name": self.name, "kv": self.kv,
                "value_sealed": zk.seal_value(AGENT_ID, self.name, self.kv, TOKEN,
                                              [("device", self.me.jkt, self.me.public_jwk)]),
                "wrap": zk.wrap_ecdh_es(self.vk, self.me.public_jwk,
                                        zk.device_info(AGENT_ID, self.kv, self.me.jkt)),
                "replaces": False, "expires_at": "2026-12-21T12:15:00Z"}

    def call(self, method, path, body=None, *, headers=None, **kw):
        self.calls.append((method, path, body, dict(headers or {})))
        if method == "POST":
            return {"user_id": 7, "email": "viewer-test@family.example", "role": "viewer", "agent": "scout",
                    "vault_name": self.name, "expires_at": "2027-01-20", "mint": self.mint()}
        if method == "PUT":
            if self.put_status != 200:
                raise canopy_web.CanopyError(f"PUT {path} -> {self.put_status}: refused")
            return {"name": self.name, "kv": body["kv"], "stored_at": "now"}
        return {}

    def stored(self) -> str:
        put = next(c for c in self.calls if c[0] == "PUT")
        return put[2]["value_zk"]


@pytest.fixture
def box(monkeypatch):
    return Box(monkeypatch)


def _create(*extra):
    return CliRunner().invoke(vault_mint_cli.test_person_group, [
        "create", "--workspace", "family", "--email", "viewer-test@family.example", "--role", "viewer",
        "--vault-name", "VIEWER_TEST_PAT", *extra])


def test_create_stores_the_token_under_the_vault_key_and_never_prints_it(box):
    res = _create()
    assert res.exit_code == 0, res.output
    post, put = box.calls[0], box.calls[1]
    assert post[:2] == ("POST", "/api/workspaces/family/test-people/")
    assert post[3]["DPoP"].startswith("proof:POST:") and put[3]["DPoP"].startswith("proof:PUT:")
    assert put[1] == "/api/agents/scout/vault/mints/m-1" and put[2]["kv"] == 1
    value_zk = box.stored()
    assert value_zk.startswith("zk1:")
    assert zk.decrypt_value(box.vk, AGENT_ID, "VIEWER_TEST_PAT", 1, value_zk) == TOKEN
    assert TOKEN not in res.output and "under the vault key" in res.output


def test_json_output_carries_no_sealed_value_and_no_wrap(box):
    res = _create("--json-output")
    out = json.loads(res.output)
    assert "value_sealed" not in out["mint"] and "wrap" not in out["mint"] and TOKEN not in res.output
    assert out["stored"]["name"] == "VIEWER_TEST_PAT"


def test_a_refused_store_gives_the_value_up(monkeypatch):
    box = Box(monkeypatch, put_status=409)
    res = _create()
    assert res.exit_code != 0
    assert [c[0] for c in box.calls] == ["POST", "PUT", "DELETE"]
    assert box.calls[2][1] == "/api/agents/scout/vault/mints/m-1"
    assert "was not stored" in res.output and "undid what it made" in res.output and TOKEN not in res.output


def test_a_value_this_machine_cannot_open_is_given_up_without_storing(monkeypatch):
    box = Box(monkeypatch)
    other = _ecdh(ec.generate_private_key(ec.SECP256R1()))
    monkeypatch.setattr(device_key, "load_ecdh", lambda *a, **kw: other)
    res = _create()
    assert res.exit_code != 0
    assert [c[0] for c in box.calls] == ["POST", "DELETE"]


def test_without_a_device_proof_nothing_is_asked(monkeypatch, box):
    monkeypatch.setattr(device_key, "proof_or_reason", lambda method, url: ({}, "no enrolled device key"))
    res = _create()
    assert res.exit_code != 0 and box.calls == []
    assert "machine that runs the agent" in res.output


def test_token_stores_an_adopted_accounts_token(box):
    res = CliRunner().invoke(vault_mint_cli.test_person_group, ["token", "--workspace", "family", "7"])
    assert res.exit_code == 0, res.output
    assert box.calls[0][:2] == ("POST", "/api/workspaces/family/test-people/7/token")
    assert box.stored().startswith("zk1:")


def test_rotate_own_login_stores_the_new_login(monkeypatch):
    box = Box(monkeypatch, name="CANOPY_WEB_PAT")
    res = CliRunner().invoke(vault_mint_cli.rotate_own_login_cmd,
                             ["--agent", "scout", "--reason", "pasted into a public chat log"])
    assert res.exit_code == 0, res.output
    assert box.calls[0][:3] == ("POST", "/api/agents/scout/pat-rotation/own", {"reason": "pasted into a public chat log"})
    assert zk.decrypt_value(box.vk, AGENT_ID, "CANOPY_WEB_PAT", 1, box.stored()) == TOKEN
    assert TOKEN not in res.output


def test_an_older_canopy_web_that_makes_nothing_to_store_is_said_plainly(monkeypatch, box):
    monkeypatch.setattr(canopy_web, "call", lambda *a, **kw: {"rotated_at": "x", "detail": "rotated"})
    res = CliRunner().invoke(vault_mint_cli.rotate_own_login_cmd, ["--agent", "scout", "--reason", "x" * 12])
    assert res.exit_code != 0 and "older canopy-web" in res.output
