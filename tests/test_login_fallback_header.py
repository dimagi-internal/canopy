"""When a client acts with an agent's STORED canopy login instead of the login canopy-web
issued for its turn or session, every request says why in `X-Canopy-Login-Fallback`:
canopy-web records each use of the stored login, with this reason, while that fallback is
under review. Logging only — which token is used does not change."""
import json
import os
import subprocess
from pathlib import Path

import pytest

from orchestrator import canopy_web as cw
from orchestrator import device_key, provenance, runner_session, turn_agent_token

TID = "3f2b8c1e-0000-4000-8000-00000000000a"
BASE = "https://x.test"
HEADER = "X-Canopy-Login-Fallback"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in ("CANOPY_LOGIN_FALLBACK", "CANOPY_WEB_PAT", "CANOPY_TURN_AGENT_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    provenance.note_login_fallback("")
    turn_agent_token._CODE.clear()
    yield
    provenance.note_login_fallback("")


@pytest.fixture
def box(monkeypatch):
    monkeypatch.setenv("CANOPY_WEB_API_URL", BASE)
    monkeypatch.setenv("CANOPY_TURN_ID", TID)
    monkeypatch.setenv("CANOPY_AGENT", "hal")
    monkeypatch.setattr(device_key, "runner_id_from_config", lambda path=None: "r-1")
    monkeypatch.setattr(runner_session, "token", lambda base, transport=None: "crt_box")
    monkeypatch.setattr(cw, "_slug_env_pat", lambda slug: "stored-pat")

    def serve(status, body=None):
        monkeypatch.setattr(cw, "urllib_transport",
                            lambda m, u, h, d: (status, json.dumps(body) if body is not None else ""))
    return serve


def test_the_runners_reason_rides_on_every_request(monkeypatch):
    assert HEADER not in provenance.provenance_headers()
    monkeypatch.setenv("CANOPY_LOGIN_FALLBACK", "turn-token-refused-409")
    assert provenance.provenance_headers()[HEADER] == "turn-token-refused-409"
    monkeypatch.setenv("CANOPY_LOGIN_FALLBACK", "")  # the runner gave the turn its own login
    assert HEADER not in provenance.provenance_headers()


def test_a_reason_that_is_not_a_short_code_is_not_sent(monkeypatch):
    monkeypatch.setenv("CANOPY_LOGIN_FALLBACK", "two words\r\nX-Evil: 1")
    assert HEADER not in provenance.provenance_headers()


def test_a_refused_turn_login_falls_back_and_says_so(box):
    box(409, {"detail": "confined"})
    assert cw.resolve_token(None) == "stored-pat"
    assert provenance.provenance_headers()[HEADER] == "turn-token-refused-409"


def test_a_failing_canopy_web_is_an_error_not_a_refusal(box):
    box(503)
    assert cw.resolve_token(None) == "stored-pat"
    assert provenance.provenance_headers()[HEADER] == "turn-token-error"


def test_the_turns_own_login_sends_no_reason(box):
    box(200, {"token": "turn-tok", "agent_slug": "hal", "turn_id": TID,
              "expires_at": "2099-01-01T00:00:00Z"})
    provenance.note_login_fallback("no-turn")  # an earlier fallback in this process
    assert cw.resolve_token(None) == "turn-tok"
    assert HEADER not in provenance.provenance_headers()


def test_outside_a_turn_on_a_runner_is_no_turn_and_elsewhere_admin_local(box, monkeypatch):
    monkeypatch.delenv("CANOPY_TURN_ID")
    monkeypatch.setattr(provenance, "resolve_parent", lambda cwd=None: {})
    assert cw.resolve_token(None) == "stored-pat"
    assert provenance.provenance_headers()[HEADER] == "no-turn"
    monkeypatch.setattr(device_key, "runner_id_from_config", lambda path=None: "")
    monkeypatch.setattr(device_key, "read_status", lambda: {})
    assert cw.resolve_token(None) == "stored-pat"
    assert provenance.provenance_headers()[HEADER] == "admin-local"


def test_opted_out(box, monkeypatch):
    monkeypatch.setenv("CANOPY_TURN_AGENT_TOKEN", "0")
    assert cw.resolve_token(None) == "stored-pat"
    assert provenance.provenance_headers()[HEADER] == "opted-out"


# ---- the MCP headers helper ---------------------------------------------------------

SCRIPT = Path(__file__).resolve().parents[1] / "plugins/canopy/scripts/canopy-web-mcp-headers.js"


def _helper(home, env):
    bin_ = home / ".local" / "bin"
    bin_.mkdir(parents=True, exist_ok=True)
    cli = bin_ / "canopy"  # the session-login ask: this home's CLI, which has none
    cli.write_text("#!/bin/sh\nprintf ''\n")
    cli.chmod(0o755)
    e = {"PATH": os.environ["PATH"], "HOME": str(home), **env}
    r = subprocess.run(["node", str(SCRIPT)], cwd=str(home), env=e, capture_output=True,
                       text=True, timeout=20)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    (h / ".hal").mkdir(parents=True)
    (h / ".hal" / ".env").write_text("CANOPY_WEB_PAT=stored-pat\n")
    return h


def test_the_helper_names_the_runners_reason(home):
    out = _helper(home, {"CANOPY_AGENT": "hal", "CANOPY_TURN_ID": TID,
                         "CANOPY_LOGIN_FALLBACK": "no-runner-token"})
    assert out["Authorization"] == "Bearer stored-pat"
    assert out[HEADER] == "no-runner-token"


def test_the_helper_says_what_it_missed(home):
    assert _helper(home, {"CANOPY_AGENT": "hal", "CANOPY_TURN_ID": TID})[HEADER] == "turn-token-file-miss"
    assert _helper(home, {"CANOPY_AGENT": "hal"})[HEADER] == "session-token-miss"


def test_the_helper_sends_no_reason_with_the_turns_own_login(home):
    d = home / ".canopy" / "agent-token" / "turn"
    d.mkdir(parents=True)
    (d / f"{TID}.token").write_text("turn-tok\n")
    out = _helper(home, {"CANOPY_AGENT": "hal", "CANOPY_TURN_ID": TID,
                         "CANOPY_LOGIN_FALLBACK": "turn-token-error"})
    assert out["Authorization"] == "Bearer turn-tok"
    assert HEADER not in out


def test_the_helper_sends_no_reason_with_the_operators_token(tmp_path):
    h = tmp_path / "op"
    (h / ".claude" / "canopy").mkdir(parents=True)
    (h / ".claude" / "canopy" / "workbench-token").write_text("operator")
    out = _helper(h, {})
    assert out["Authorization"] == "Bearer operator"
    assert HEADER not in out
