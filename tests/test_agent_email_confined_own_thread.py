"""A confined email turn reads and replies on its OWN SES thread with its caller token.

canopy-web refuses a confined turn the agent's login (`resolve_token` raises), but lets the
turn's `cct_` caller token resolve, read and reply on the thread that started it. The CLI
finds that token in the runner's profile file and uses it for that thread only, never
falling back to a PAT or to gog. Transport is mocked: nothing reaches a server or sends.
"""
import json
from datetime import datetime, timezone

import pytest
from click.testing import CliRunner

from orchestrator import agent_email, canopy_web
from orchestrator import review_receipt as _rr
from orchestrator.agent_email import email_group

OWN = "58b56574-d853-4c1d-b37f-b4e7861ff5bc"
OTHER = "3f2a9c1e-0000-4000-8000-000000000001"
SES_ADDR = "eva@dimagi.ai"
TOKEN = "cct_test-token-not-real"
RESOLVE = {"backend": "ses", "workspace": "dimagi", "agent": "eva", "address": SES_ADDR}
THREAD = {"thread_id": OWN, "address": SES_ADDR, "agent": "eva", "subject": "Hello",
          "messages": [{"id": 1, "direction": "in", "from_addr": "otto@dimagi.ai",
                        "to": [SES_ADDR], "cc": ["amy@dimagi.com"], "text": "hi"}]}


@pytest.fixture(autouse=True)
def _fresh(monkeypatch, tmp_path):
    for cache in (agent_email._BACKEND_CACHE, agent_email._RESOLVE_FAILURES,
                  agent_email._THREAD_CACHE, agent_email._THREAD_FAILURES):
        cache.clear()
    monkeypatch.setattr(agent_email, "engine_staleness_error", lambda *a, **k: None)
    monkeypatch.setattr(agent_email, "_now", lambda: datetime(2026, 10, 14, tzinfo=timezone.utc))
    monkeypatch.setenv("CANOPY_REVIEW_RECEIPTS_DIR", str(tmp_path / "receipts"))
    monkeypatch.delenv("EMDASH_TASK_NAME", raising=False)
    monkeypatch.delenv("CANOPY_PROFILE", raising=False)
    monkeypatch.setenv("CANOPY_WEB_API_URL", "https://canopy.test")
    yield
    for cache in (agent_email._BACKEND_CACHE, agent_email._RESOLVE_FAILURES,
                  agent_email._THREAD_CACHE, agent_email._THREAD_FAILURES):
        cache.clear()


@pytest.fixture
def profile(monkeypatch, tmp_path):
    p = tmp_path / "cx-turn.json"
    p.write_text(json.dumps({"version": 1, "thread_id": OWN, "turn_id": "t-1",
                             "mcp_token": TOKEN, "capability": {}}))
    monkeypatch.setenv("CANOPY_PROFILE", str(p))
    return p


class Transport:
    """Stands in for the HTTP transport; records (method, url, Authorization)."""

    def __init__(self, status=200):
        self.calls, self.status = [], status

    def __call__(self, method, url, headers, data):
        self.calls.append((method, url, headers.get("Authorization"),
                           json.loads(data) if data else None))
        if self.status != 200:
            return self.status, '{"detail": "refused"}'
        if "/api/mail/resolve" in url:
            return 200, json.dumps(RESOLVE)
        if method == "GET":
            return 200, json.dumps(THREAD)
        return 200, json.dumps({"id": 9, "thread_id": OWN, "message_id": "<m@x>"})


@pytest.fixture
def http(monkeypatch):
    t = Transport()
    monkeypatch.setattr(canopy_web, "urllib_transport", t)
    # The confined turn has no login: anything that asks for one fails loudly.
    def no_login(*a, **k):
        raise canopy_web.AgentIdentityError("no canopy-web login in a confined turn")
    monkeypatch.setattr(canopy_web, "call", no_login)
    monkeypatch.setattr(agent_email.subprocess, "run",
                        lambda *a, **k: pytest.fail(f"gog spawned: {a}"))
    return t


def _run(*args):
    return CliRunner().invoke(email_group, list(args))


def test_read_of_its_own_thread_uses_the_caller_token(profile, http):
    r = _run("read", OWN, "--account", SES_ADDR, "--agent", "eva")
    assert r.exit_code == 0, r.output
    assert [c[:3] for c in http.calls] == [
        ("GET", f"https://canopy.test/api/mail/resolve?thread={OWN}", f"Bearer {TOKEN}"),
        ("GET", f"https://canopy.test/api/mail/threads/dimagi/{OWN}", f"Bearer {TOKEN}"),
    ]
    assert "otto@dimagi.ai" in r.output
    assert TOKEN not in r.output


def test_reply_all_on_its_own_thread_posts_with_the_caller_token(profile, http, tmp_path):
    body = tmp_path / "b.txt"
    body.write_text("Thanks Otto")
    _rr.record("eva", "Thanks Otto", caught=[], verdict="clean")
    r = _run("send", "--account", SES_ADDR, "--agent", "eva", "--reply-all", "--thread-id", OWN,
             "--subject", "Re: Hello", "--body-file", str(body))
    assert r.exit_code == 0, r.output
    method, url, auth, payload = http.calls[-1]
    assert (method, url, auth) == ("POST", f"https://canopy.test/api/mail/threads/dimagi/{OWN}/reply",
                                   f"Bearer {TOKEN}")
    assert payload["cc"] == ["amy@dimagi.com"] and "to" not in payload


def test_another_thread_never_gets_the_caller_token(profile, http):
    r = _run("read", OTHER, "--account", SES_ADDR, "--agent", "eva")
    assert r.exit_code != 0
    assert http.calls == []                     # no request carried the token
    assert "refused or unauthenticated" in r.output
    assert "config/agent.json `addresses`" not in r.output


def test_a_refusal_is_raised_and_nothing_falls_back(profile, monkeypatch):
    t = Transport(status=403)
    monkeypatch.setattr(canopy_web, "urllib_transport", t)
    monkeypatch.setattr(canopy_web, "call", lambda *a, **k: pytest.fail("fell back to a login"))
    monkeypatch.setattr(agent_email.subprocess, "run", lambda *a, **k: pytest.fail("fell back to gog"))
    r = _run("read", OWN, "--account", SES_ADDR, "--agent", "eva")
    assert r.exit_code != 0
    assert "refused this confined turn's caller token" in r.output and "403" in r.output
    assert len(t.calls) == 1 and TOKEN not in r.output


def test_a_profile_with_no_token_is_an_error_not_a_fallback(monkeypatch, tmp_path, http):
    p = tmp_path / "cx.json"
    p.write_text(json.dumps({"thread_id": OWN}))
    monkeypatch.setenv("CANOPY_PROFILE", str(p))
    r = _run("read", OWN, "--account", SES_ADDR, "--agent", "eva")
    assert r.exit_code != 0 and "no caller token" in r.output
    assert http.calls == []


def test_profile_found_from_the_emdash_worktree_path(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / ".canopy" / "profiles"
    root.mkdir(parents=True)
    (root / "cx-source-of-the-connect-bd-cask.json").write_text(json.dumps({"thread_id": OWN}))
    cwd = tmp_path / "emdash" / "worktrees" / "eva-1" / "emdash-cx-source-of-the-connect-bd-cask-x1y2"
    assert agent_email._confined_profile(cwd) == {"thread_id": OWN}
    assert agent_email._confined_profile(tmp_path / "elsewhere") is None


def test_outside_a_confined_session_nothing_changes(monkeypatch):
    seen = []
    monkeypatch.setattr(canopy_web, "call", lambda m, p, b=None, **k: seen.append((m, p)) or RESOLVE)
    monkeypatch.setattr(canopy_web, "call_with_caller_token",
                        lambda *a, **k: pytest.fail("caller token used outside a confined turn"))
    assert agent_email._ses_thread_route(OWN, [SES_ADDR])["workspace"] == "dimagi"
    assert seen == [("GET", f"/api/mail/resolve?thread={OWN}")]


def test_a_refused_login_is_named_not_blamed_on_addresses(monkeypatch):
    def refused(*a, **k):
        raise canopy_web.AgentIdentityError("canopy-web refused this turn's agent login (409)")
    monkeypatch.setattr(canopy_web, "call", refused)
    with pytest.raises(agent_email.AgentEmailError) as e:
        agent_email._route_for(None, "eva", SES_ADDR, None, thread_id=OTHER)
    assert "refused or unauthenticated" in str(e.value) and "409" in str(e.value)
    assert "`addresses`" not in str(e.value)


def test_a_clean_404_still_points_at_addresses(monkeypatch):
    def not_found(*a, **k):
        raise canopy_web.CanopyError("GET /api/mail/resolve -> 404: not an SES thread")
    monkeypatch.setattr(canopy_web, "call", not_found)
    with pytest.raises(agent_email.AgentEmailError) as e:
        agent_email._route_for(None, "eva", SES_ADDR, None, thread_id=OTHER)
    assert "config/agent.json `addresses`" in str(e.value)


def test_call_with_caller_token_takes_only_a_caller_token():
    with pytest.raises(ValueError):
        canopy_web.call_with_caller_token("GET", "/api/mail/resolve", token="cpat_x")
