"""An agent's stored canopy login is traded for one this machine signed for, and any miss
uses the stored login as before (`orchestrator.machine_login`)."""
import json
import stat

import pytest
from click.testing import CliRunner

from orchestrator import canopy_web as cw
from orchestrator import device_key, machine_login, private_runner_session, turn_agent_token

BASE = "https://x.test"
URL = f"{BASE}/api/agents/hal/machine-login"
GRANT = {"token": "signed-tok", "agent_slug": "hal", "machine": "box", "expires_at": "2099-01-01T00:00:00Z"}


@pytest.fixture
def box(monkeypatch, tmp_path):
    """A machine with an approved key, outside any turn, holding hal's stored login."""
    monkeypatch.setenv("CANOPY_WEB_API_URL", BASE)
    monkeypatch.setenv("CANOPY_AGENT", "hal")
    for var in ("CANOPY_WEB_PAT", "CANOPY_TURN_ID", "CANOPY_TURN_AGENT_TOKEN", "CANOPY_LOGIN_FALLBACK"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(turn_agent_token, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(turn_agent_token, "_CODE", {})
    monkeypatch.setattr(cw, "_SIGNED_FOR", {})
    monkeypatch.setattr(cw, "_slug_env_pat", lambda slug: "stored-pat" if slug == "hal" else "")
    monkeypatch.setattr(device_key, "proof_headers", lambda method, url: {"DPoP": f"{method} {url}"})
    seen = []

    def serve(status=201, body=GRANT, other=(200, {})):
        def fake(method, url, headers, data):
            seen.append((method, url, headers.get("Authorization"), headers.get("DPoP")))
            st, b = (status, body) if url == URL else other
            return st, json.dumps(b)
        monkeypatch.setattr(cw, "urllib_transport", fake)

    serve()
    return serve, seen


def test_the_stored_login_is_traded_once_with_a_proof_for_that_url(box):
    _, seen = box
    assert cw.resolve_token(None) == "signed-tok"
    assert cw.resolve_token(None) == "signed-tok"
    assert seen == [("POST", URL, "Bearer stored-pat", f"POST {URL}")]   # then cached
    cached = turn_agent_token.CACHE_DIR / "machine-hal.json"
    assert stat.S_IMODE(cached.stat().st_mode) == 0o600
    assert "stored-pat" not in cached.read_text()


def test_a_traded_login_is_not_reported_as_a_stored_login_use(box):
    from orchestrator import provenance

    cw.resolve_token(None)
    assert provenance.login_fallback() == ""


@pytest.mark.parametrize("status,body", [
    (401, {"detail": "device_proof_required"}), (404, {"detail": "Not Found"}), (500, {}),
    (201, {**GRANT, "agent_slug": "eva"}),
])
def test_any_miss_uses_the_stored_login_and_is_remembered(box, status, body):
    serve, seen = box
    serve(status, body)
    assert cw.resolve_token(None) == "stored-pat"
    assert cw.resolve_token(None) == "stored-pat"
    assert len(seen) == 1


def test_no_key_on_this_machine_asks_nothing(box, monkeypatch):
    _, seen = box
    monkeypatch.setattr(device_key, "proof_headers", lambda method, url: {})
    assert cw.resolve_token(None) == "stored-pat"
    assert seen == []


def test_an_unreachable_canopy_web_never_breaks_the_call(box, monkeypatch):
    def down(*a):
        raise cw.CanopyNetworkError("no answer")
    monkeypatch.setattr(cw, "urllib_transport", down)
    assert cw.resolve_token(None) == "stored-pat"


def test_a_rotated_stored_login_is_traded_again(box, monkeypatch):
    _, seen = box
    cw.resolve_token(None)
    monkeypatch.setattr(cw, "_slug_env_pat", lambda slug: "new-pat")
    cw.resolve_token(None)
    assert [s[2] for s in seen] == ["Bearer stored-pat", "Bearer new-pat"]


def test_an_env_login_is_traded_only_when_it_is_the_stored_one(box, monkeypatch):
    _, seen = box
    monkeypatch.setenv("CANOPY_WEB_PAT", "turn-login")          # a runner pinned this turn's own
    assert cw.resolve_token(None) == "turn-login" and seen == []
    monkeypatch.setenv("CANOPY_LOGIN_FALLBACK", "turn-token-error")   # a runner that fell back says so
    assert cw.resolve_token(None) == "signed-tok"
    monkeypatch.delenv("CANOPY_LOGIN_FALLBACK")
    monkeypatch.setenv("CANOPY_WEB_PAT", "stored-pat")          # a script exported the stored one
    assert cw.resolve_token(None) == "signed-tok"


@pytest.mark.parametrize("how", ["cli", "mcp"])
def test_a_turn_canopy_refused_a_login_gets_none_this_way(box, monkeypatch, how):
    _, seen = box
    if how == "cli":
        monkeypatch.setattr(turn_agent_token, "refusal", lambda slug, **k: "a confined turn")
    else:
        turn_agent_token._CODE["hal"] = "turn-token-refused-409"
    assert machine_login.resolve("hal", "stored-pat") == ""
    assert seen == []


def test_opt_out(box, monkeypatch):
    _, seen = box
    monkeypatch.setenv("CANOPY_TURN_AGENT_TOKEN", "0")
    assert cw.resolve_token(None) == "stored-pat" and seen == []


def test_a_login_canopy_web_refuses_is_traded_again(box):
    serve, seen = box
    serve(other=(401, {"detail": "revoked"}))
    with pytest.raises(cw.CanopyError):
        cw.call("GET", "/api/me/")
    serve()
    cw.call("GET", "/api/me/")
    assert [s[0] for s in seen if s[1] == URL] == ["POST", "POST"]


def test_the_mcp_helper_gets_the_signed_login_when_the_session_has_none(box, monkeypatch):
    from orchestrator.agent_cli import agent

    def ask():
        return CliRunner().invoke(agent, ["session-token", "--slug", "hal"]).output.strip()

    assert ask() == "signed-tok"
    monkeypatch.setattr(private_runner_session, "in_local_turn", lambda: True)
    assert ask() == ""      # a person's local turn acts as the person
