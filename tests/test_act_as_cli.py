"""`canopy act-as` — an agent acts as its turn's asker after a passkey approval.

Mocked canopy-web throughout. What must never regress: the credential is stored 0600 in a
0700 dir and never printed; it is reused until it expires and refused after; `stop`
deletes it; the wait loop ends cleanly on declined / expired / still pending; an old
canopy-web (404) says so instead of a traceback.
"""
from __future__ import annotations

import datetime as dt
import importlib.machinery
import importlib.util
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from orchestrator import act_as_cli

#: The real one; the `env` fixture replaces it.
AGENT_LOGIN = act_as_cli.agent_login
SECRET = "cat_SECRET-person-token-xyz"
BASE = "https://canopy.test"
ROOT = Path(__file__).parent.parent
PLUGIN = ROOT / "plugins" / "canopy"


def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat()


class Clock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self):
        return self.t


class Server:
    """A fake canopy-web transport: a queue of answers per (method, path)."""

    def __init__(self, routes):
        self.routes = {k: list(v) if isinstance(v, list) else [v] for k, v in routes.items()}
        self.calls = []

    def __call__(self, method, url, headers, body):
        path = url[len(BASE):]
        self.calls.append((method, path, headers.get("Authorization"),
                           json.loads(body) if body else None))
        queue = self.routes.get((method, path))
        if not queue:
            return 404, '{"detail": "Not Found"}'
        status, doc = queue[0] if len(queue) == 1 else queue.pop(0)
        return status, doc if isinstance(doc, str) else json.dumps(doc)


@pytest.fixture()
def env(monkeypatch, tmp_path):
    clock = Clock()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CANOPY_WEB_API_URL", BASE)
    monkeypatch.delenv("CANOPY_WEB_WORKSPACE", raising=False)
    monkeypatch.setattr(act_as_cli, "NOW", clock)
    monkeypatch.setattr(act_as_cli, "SLEEP", lambda s: setattr(clock, "t", clock.t + s))
    monkeypatch.setattr(act_as_cli, "agent_login", lambda: "agent-turn-login")
    monkeypatch.setattr(act_as_cli, "grant_key", lambda: "turn-1")
    monkeypatch.setattr(act_as_cli, "_claude_session", lambda: "claude-1")
    monkeypatch.setattr(act_as_cli.canopy_web, "agent_context_slug", lambda *a, **k: "ada")
    # Live this says yes on any Mac, and `request` would open a tab per test. The tests about
    # opening the page set it themselves.
    monkeypatch.setattr(act_as_cli, "on_a_desktop", lambda: False)

    def install(routes):
        srv = Server(routes)
        monkeypatch.setattr(act_as_cli, "TRANSPORT", srv)
        return srv
    install.clock = clock
    install.home = tmp_path
    return install


def run(*args):
    return CliRunner().invoke(act_as_cli.act_as_group, list(args))


POST = ("POST", "/api/me/act-as-requests/")
GET = ("GET", "/api/me/act-as-requests/7")


def pending(clock):
    return 201, {"id": 7, "status": "pending", "scope": "read",
                 "approve_url": f"{BASE}/act-as/7/approve", "expires_at": _iso(clock.t + 600)}


def approved(clock, token=True, scope="read"):
    doc = {"id": 7, "status": "approved", "scope": scope, "expires_at": _iso(clock.t + 1800)}
    if token:
        doc["token"] = SECRET
    return 200, doc


def token_file(home: Path) -> Path:
    return home / ".canopy" / "act-as" / "turn-1.token"


def test_request_wait_stores_token_0600_and_never_prints_it(env):
    c = env.clock
    srv = env({POST: pending(c),
               GET: [(200, {"id": 7, "status": "pending", "scope": "read"}), approved(c)]})
    r = run("request", "--reason", "Read your session 4328 to see why it stalled")
    assert r.exit_code == 0, r.output
    assert f"Approve at: {BASE}/act-as/7/approve" in r.output
    assert "Approved." in r.output
    assert SECRET not in r.output
    # The request went out with the agent's turn login and the contract body.
    assert [c for c in srv.calls if c[0] == "POST"][0] == ("POST", "/api/me/act-as-requests/", "Bearer agent-turn-login",
                            {"reason": "Read your session 4328 to see why it stalled",
                             "scope": "read"})
    f = token_file(env.home)
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    assert stat.S_IMODE(f.parent.stat().st_mode) == 0o700
    doc = json.loads(f.read_text())
    assert doc["token"] == SECRET and doc["id"] == 7 and doc["scope"] == "read"
    assert doc["claude_session_id"] == "claude-1"
    # status never prints it either.
    s = run("status")
    assert s.exit_code == 0 and SECRET not in s.output and "approved" in s.output
    sj = run("status", "--json-output")
    assert SECRET not in sj.output and json.loads(sj.output)["credential"] is True


def test_token_is_reused_until_expiry_then_refused(env):
    c = env.clock
    srv = env({POST: pending(c), GET: approved(c),
               ("GET", "/api/sessions/4328/?view=full"): (200, {"id": 4328, "title": "x"})})
    assert run("request", "--reason", "Read your session 4328 please").exit_code == 0
    posts = [x for x in srv.calls if x[0] == "POST"]
    # A second request reuses the live grant: nothing new is asked.
    again = run("request", "--reason", "Read your session 4328 please")
    assert again.exit_code == 0 and "reusing" in again.output
    assert [x for x in srv.calls if x[0] == "POST"] == posts
    g = run("get", "/api/sessions/4328/", "--param", "view=full")
    assert g.exit_code == 0, g.output
    assert '"id": 4328' in g.output
    assert srv.calls[-1][2] == f"Bearer {SECRET}"
    # Past expires_at: ignored, deleted, refused — nothing sent.
    c.t += 1801
    n = len(srv.calls)
    late = run("get", "/api/sessions/4328/")
    assert late.exit_code != 0 and "no live act-as grant" in late.output
    assert all(c[2] != f"Bearer {SECRET}" for c in srv.calls[n:])
    assert not token_file(env.home).exists()


def test_stop_posts_and_deletes(env):
    c = env.clock
    srv = env({POST: pending(c), GET: approved(c),
               ("POST", "/api/me/act-as-requests/7/stop"): (200, {"id": 7, "status": "stopped"})})
    assert run("request", "--reason", "Read your session 4328 please").exit_code == 0
    r = run("stop")
    assert r.exit_code == 0 and "stopped act-as #7" in r.output
    assert srv.calls[-1][:3] == ("POST", "/api/me/act-as-requests/7/stop", "Bearer agent-turn-login")
    assert not token_file(env.home).exists()
    assert "no live act-as grant" in run("get", "/api/x/").output


def test_stop_deletes_even_when_server_refuses(env):
    c = env.clock
    env({POST: pending(c), GET: approved(c),
         ("POST", "/api/me/act-as-requests/7/stop"): (409, {"detail": "turn ended"})})
    assert run("request", "--reason", "Read your session 4328 please").exit_code == 0
    r = run("stop")
    assert r.exit_code == 0
    assert not token_file(env.home).exists()


@pytest.mark.parametrize("final", ["declined", "expired"])
def test_wait_ends_on_declined_or_expired(env, final):
    c = env.clock
    env({POST: pending(c), GET: (200, {"id": 7, "status": final, "scope": "read"})})
    r = run("request", "--reason", "Read your session 4328 please")
    assert r.exit_code == 1
    assert f"was {final}" in r.output and "do NOT act as them" in r.output
    assert not token_file(env.home).exists()


def test_still_pending_at_timeout_exits_4_and_status_resumes(env):
    c = env.clock
    srv = env({POST: pending(c), GET: (200, {"id": 7, "status": "pending", "scope": "read"})})
    r = run("request", "--reason", "Read your session 4328 please", "--timeout", "10")
    assert r.exit_code == act_as_cli.EXIT_STILL_PENDING, r.output
    assert "still pending" in r.output
    assert token_file(env.home).exists()  # kept, so `status --wait` can pick it up
    srv.routes[GET] = [approved(c)]
    s = run("status", "--wait")
    assert s.exit_code == 0 and "approved" in s.output and SECRET not in s.output
    assert len([x for x in srv.calls if x[0] == "POST"]) == 1


def test_no_wait_then_request_again_does_not_ask_twice(env):
    c = env.clock
    srv = env({POST: pending(c), GET: approved(c)})
    r = run("request", "--reason", "Read your session 4328 please", "--no-wait")
    assert r.exit_code == 0 and "Approve at:" in r.output
    r2 = run("request", "--reason", "Read your session 4328 please")
    assert r2.exit_code == 0 and "already waiting" in r2.output and "Approved." in r2.output
    assert len([x for x in srv.calls if x[0] == "POST"]) == 1


def test_old_canopy_web_404_says_so(env):
    env({})
    r = run("request", "--reason", "Read your session 4328 please")
    assert r.exit_code == act_as_cli.EXIT_NO_ACT_AS_API
    assert "doesn't support act-as yet" in r.output


def test_no_eligible_asker_403_is_verbatim(env):
    env({POST: (403, {"detail": "this turn has no verified human asker"})})
    r = run("request", "--reason", "Read your session 4328 please")
    assert r.exit_code == 1 and "this turn has no verified human asker" in r.output


def test_read_scope_refuses_writes_and_403_is_verbatim(env):
    c = env.clock
    srv = env({POST: pending(c), GET: approved(c),
               ("GET", "/api/admin/"): (403, {"detail": "act-as: route excluded for scope read"})})
    assert run("request", "--reason", "Read your session 4328 please").exit_code == 0
    n = len(srv.calls)
    w = run("call", "PATCH", "/api/sessions/4328/", "--json", '{"title": "x"}')
    assert w.exit_code == 1 and "read-only" in w.output and len(srv.calls) == n
    d = run("get", "/api/admin/")
    assert d.exit_code == 1 and "act-as: route excluded for scope read" in d.output


def test_write_scope_call_sends_body(env):
    c = env.clock
    srv = env({POST: pending(c), GET: approved(c, scope="write"),
               ("PATCH", "/api/sessions/4328/"): (200, {"ok": True})})
    assert run("request", "--reason", "Rename your session 4328 as asked",
               "--scope", "write").exit_code == 0
    r = run("call", "patch", "/api/sessions/4328/", "--json", '{"title": "x"}')
    assert r.exit_code == 0, r.output
    assert srv.calls[-1] == ("PATCH", "/api/sessions/4328/", f"Bearer {SECRET}", {"title": "x"})


def test_401_drops_the_credential(env):
    c = env.clock
    env({POST: pending(c), GET: approved(c),
         ("GET", "/api/x/"): (401, {"detail": "grant ended"})})
    assert run("request", "--reason", "Read your session 4328 please").exit_code == 0
    r = run("get", "/api/x/")
    assert r.exit_code == 1 and "grant ended" in r.output
    assert not token_file(env.home).exists()


@pytest.mark.parametrize("bad", ["https://evil.example/api/x/", "//evil.example/x", "api/x/"])
def test_credential_only_goes_to_canopy_web(env, bad):
    c = env.clock
    srv = env({POST: pending(c), GET: approved(c)})
    assert run("request", "--reason", "Read your session 4328 please").exit_code == 0
    n = len(srv.calls)
    r = run("get", bad)
    assert r.exit_code != 0 and len(srv.calls) == n


def test_workspace_pins_a_scoped_path(env):
    c = env.clock
    srv = env({POST: pending(c), GET: approved(c),
               ("GET", "/api/w/connect/projects/3/"): (200, {"id": 3})})
    assert run("request", "--reason", "Read your project 3 please").exit_code == 0
    assert run("get", "/api/projects/3/", "--workspace", "connect").exit_code == 0
    assert srv.calls[-1][1] == "/api/w/connect/projects/3/"


def test_a_named_workspace_reaches_canopy_sessions_and_the_environment_does_not(env, monkeypatch):
    c = env.clock
    pinned, flat = "/api/w/dimagi/canopy-sessions/search?q=x", "/api/canopy-sessions/search?q=x"
    srv = env({POST: pending(c), GET: approved(c), ("GET", pinned): (200, {}), ("GET", flat): (200, {})})
    assert run("request", "--reason", "Read your session 4328 please").exit_code == 0
    assert run("get", "/api/canopy-sessions/search", "--param", "q=x", "--workspace", "dimagi").exit_code == 0
    assert srv.calls[-1][1] == pinned
    monkeypatch.setenv("CANOPY_WEB_WORKSPACE", "dimagi")
    assert run("get", "/api/canopy-sessions/search", "--param", "q=x").exit_code == 0
    assert srv.calls[-1][1] == flat


def test_approved_without_token_is_not_silently_usable(env):
    c = env.clock
    env({POST: pending(c), GET: approved(c, token=False)})
    r = run("request", "--reason", "Read your session 4328 please")
    assert r.exit_code == 1 and "already handed out" in r.output
    # Kept (only 401 / expired / stopped / declined delete state), but never usable.
    assert "token" not in json.loads(token_file(env.home).read_text())
    assert "no live act-as grant" in run("get", "/api/x/").output


def test_default_identity_never_reads_the_act_as_store():
    """act-as is explicit-only: the shared resolver and the MCP headers helper never pick it up."""
    for f in [ROOT / "src" / "orchestrator" / "canopy_web.py",
              ROOT / "src" / "orchestrator" / "turn_agent_token.py",
              *PLUGIN.rglob("canopy-web-mcp-headers*")]:
        text = f.read_text(encoding="utf-8")
        assert ".canopy/act-as" not in text and "act_as_cli" not in text, f


def test_agent_login_refuses_a_local_turn(monkeypatch):
    monkeypatch.setenv("CANOPY_LOCAL_TURN", "1")
    with pytest.raises(Exception, match="local turn"):
        act_as_cli.agent_login()


@pytest.fixture()
def no_agent(monkeypatch):
    """A session with no agent; returns the setter for its conversation's caller token."""
    monkeypatch.delenv("CANOPY_LOCAL_TURN", raising=False)
    monkeypatch.setattr(act_as_cli.canopy_web, "agent_context_slug", lambda *a, **k: "")

    def caller(scoped, token):
        monkeypatch.setattr(act_as_cli.canopy_web, "scoped_caller_token", lambda *a, **k: (scoped, token))
    return caller


def test_agent_login_refuses_a_person_session(no_agent):
    no_agent(False, "")
    with pytest.raises(Exception, match="belongs to neither"):
        act_as_cli.agent_login()


def test_a_scoped_chat_whose_token_is_missing_asks_with_nothing_else(no_agent):
    no_agent(True, "")
    with pytest.raises(Exception, match="caller token is missing"):
        act_as_cli.agent_login()


def test_an_agents_session_never_asks_with_the_caller_token(no_agent, monkeypatch):
    no_agent(True, "cct_chat")
    monkeypatch.setattr(act_as_cli.canopy_web, "agent_context_slug", lambda *a, **k: "ada")
    monkeypatch.setattr(act_as_cli.canopy_web, "resolve_token", lambda *a, **k: "ada-login")
    assert act_as_cli.agent_login() == "ada-login"


def test_a_chat_with_no_agent_asks_with_its_caller_token_and_still_waits_for_the_person(
        env, no_agent, monkeypatch):
    """The caller token asks and reads the status. Until the person approves with their passkey
    canopy-web returns no credential, so nothing is stored and `get` has nothing to use."""
    monkeypatch.setattr(act_as_cli, "agent_login", AGENT_LOGIN)
    no_agent(True, "cct_chat")
    grant = {"id": "g1", "status": "pending", "scope": None, "token": None, "person": "jj@dimagi.com",
             "expires_at": _iso(env.clock.t + 600), "approve_url": BASE + "/approve/g1"}
    srv = env({("POST", act_as_cli.API): (201, grant), ("GET", act_as_cli.API + "g1"): (200, grant)})
    r = CliRunner().invoke(act_as_cli.act_as_group, ["request", "--reason", "publish my drafts",
                                                     "--scope", "write", "--no-wait"])
    assert r.exit_code == 0, r.output
    assert {auth for _, _, auth, _ in srv.calls} == {"Bearer cct_chat"}
    sent = len(srv.calls)
    got = CliRunner().invoke(act_as_cli.act_as_group, ["get", "/api/me/"])
    assert got.exit_code != 0
    assert all(path != "/api/me/" for _, path, _, _ in srv.calls[sent:])


# --- SessionEnd cleanup -------------------------------------------------------

def test_session_end_hook_deletes_this_sessions_and_expired_grants(tmp_path):
    store = tmp_path / ".canopy" / "act-as"
    store.mkdir(parents=True)
    future = _iso(dt.datetime.now(dt.timezone.utc).timestamp() + 900)
    past = _iso(dt.datetime.now(dt.timezone.utc).timestamp() - 5)
    (store / "turn-a.token").write_text(json.dumps({"claude_session_id": "s-1", "expires_at": future}))
    (store / "turn-b.token").write_text(json.dumps({"claude_session_id": "s-2", "expires_at": future}))
    (store / "turn-c.token").write_text(json.dumps({"claude_session_id": "s-3", "expires_at": past}))
    r = subprocess.run([sys.executable, str(PLUGIN / "hooks" / "act_as_cleanup.py")],
                       input=json.dumps({"session_id": "s-1"}), text=True,
                       capture_output=True, env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"})
    assert r.returncode == 0, r.stderr
    assert sorted(p.name for p in store.iterdir()) == ["turn-b.token"]


def test_session_end_hook_is_registered():
    hooks = json.loads((PLUGIN / "hooks" / "hooks.json").read_text())["hooks"]
    cmds = [h["command"] for entry in hooks["SessionEnd"] for h in entry["hooks"]]
    assert any("act_as_cleanup.py" in c for c in cmds)


# --- the deny rail ------------------------------------------------------------

STORE = "/.canopy/" + "act-as"  # built at runtime so the literal never sits on a scanned line


@pytest.fixture
def guard(monkeypatch, tmp_path):
    monkeypatch.setenv("CANOPY_PLUGIN_DIR", str(PLUGIN))
    loader = importlib.machinery.SourceFileLoader(
        "gating_guard_act_as", str(PLUGIN / "agent-core" / "gating_guard.py"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "gating.json").write_text(
        json.dumps({"slug": "ada", "channels": [], "deny": [], "approve": []}))
    return lambda tool, tool_input: mod.run(str(tmp_path), {"tool_name": tool, "tool_input": tool_input})


@pytest.mark.parametrize("cmd", [
    "cat ~" + STORE + "/turn-1.token",
    'curl -H "Authorization: Bearer $(jq -r .token ~' + STORE + '/t.token)" https://x/api/',
    "ls $HOME" + STORE,
    "python3 -c 'print(1)' < /Users/ada" + STORE + "/t.token",
])
def test_rail_blocks_hand_rolled_use(guard, cmd):
    code, _, err = guard("Bash", {"command": cmd})
    assert code == 2, cmd
    assert "canopy act-as call" in err


def test_rail_blocks_file_tools(guard):
    assert guard("Read", {"file_path": "/Users/ada" + STORE + "/turn-1.token"})[0] == 2


@pytest.mark.parametrize("cmd", [
    "canopy act-as get /api/sessions/4328/",
    "canopy act-as call POST /api/x/ --json '{}'",
    "canopy act-as stop",
    "canopy act-as add-credentials --json-file /tmp/v.json",
    'grep -rn "' + STORE.lstrip("/") + '" src/',
    "cat plugins/canopy/skills/act-as-you/SKILL.md",
])
def test_rail_lets_the_cli_and_repo_greps_pass(guard, cmd):
    assert guard("Bash", {"command": cmd})[0] == 0, cmd


# --- the skill names the CLI it runs -----------------------------------------

def test_skill_names_every_verb():
    text = (PLUGIN / "skills" / "act-as-you" / "SKILL.md").read_text()
    for verb in ("request", "status", "stop", "get", "call", "add-credentials"):
        assert f"canopy act-as {verb}" in text, verb
        assert verb in act_as_cli.act_as_group.commands, verb
    assert "as <person>" in text


# --- a canopy-web whose status read says the token is ready, and hands it out by its own call ---

COLLECT = ("POST", "/api/me/act-as-requests/7/collect")


def ready(clock, **more):
    status, doc = approved(clock, token=False)
    return status, {**doc, "token": None, "token_ready": True, **more}


def test_a_ready_token_is_collected_by_its_own_call_and_never_printed(env):
    c = env.clock
    srv = env({POST: pending(c), GET: ready(c), COLLECT: approved(c), ("GET", "/api/x/"): (200, {"ok": 1})})
    assert run("request", "--reason", "Read your session 4328 please", "--no-wait").exit_code == 0
    s = run("status")
    assert s.exit_code == 0 and "credential stored" in s.output and SECRET not in s.output
    assert json.loads(token_file(env.home).read_text())["token"] == SECRET
    assert [x[2] for x in srv.calls if x[:2] == COLLECT] == ["Bearer agent-turn-login"]
    assert run("get", "/api/x/").exit_code == 0 and srv.calls[-1][2] == f"Bearer {SECRET}"
    run("status")
    assert len([x for x in srv.calls if x[:2] == COLLECT]) == 1


def test_a_read_that_carries_the_token_makes_no_collect_call(env):
    c = env.clock
    srv = env({POST: pending(c), GET: approved(c)})
    assert run("request", "--reason", "Read your session 4328 please").exit_code == 0
    assert not [x for x in srv.calls if x[:2] == COLLECT]


@pytest.mark.parametrize("no_such_call", [404, 405])
def test_a_server_without_the_collect_call_says_what_it_said_before(env, no_such_call):
    c = env.clock
    env({POST: pending(c), GET: ready(c), COLLECT: (no_such_call, {"detail": "no"})})
    r = run("request", "--reason", "Read your session 4328 please")
    assert r.exit_code == 1 and "already handed out" in r.output


def test_only_a_409_means_the_credential_is_gone(env):
    c = env.clock
    env({POST: pending(c), GET: ready(c), COLLECT: (409, {"detail": "already collected"})})
    r = run("request", "--reason", "Read your session 4328 please")
    assert r.exit_code == 1 and "already collected" in r.output and "Ask again" in r.output
    # Anything else keeps the request pending here, so the next status collects it.
    env({GET: ready(c), COLLECT: [(403, {"detail": "this turn runs unreviewed"}), approved(c)],
               LIST: (200, [{"id": 7, "status": "approved", "expires_at": ready(c)[1]["expires_at"]}])})
    token_file(env.home).unlink(missing_ok=True)
    r = run("status")
    assert r.exit_code == 1 and "unreviewed" in r.output and "handed out" not in r.output
    r = run("status")
    assert r.exit_code == 0 and json.loads(token_file(env.home).read_text())["token"] == SECRET


def test_a_collect_that_fails_on_the_way_is_tried_again_by_the_wait(env):
    c = env.clock
    env({POST: pending(c), GET: ready(c), COLLECT: [(503, "busy"), approved(c)]})
    r = run("request", "--reason", "Read your session 4328 please")
    assert r.exit_code == 0 and json.loads(token_file(env.home).read_text())["token"] == SECRET


# --- chat flow, recovery, flaky network ----------

LIST = ("GET", "/api/me/act-as-requests/")


def test_grant_is_keyed_by_the_claude_session_not_the_turn(monkeypatch):
    """In a canopy-web chat every message is a new turn; the session is what persists."""
    monkeypatch.undo()
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.setenv("CANOPY_TURN_ID", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    assert act_as_cli.grant_key() == "11111111-2222-3333-4444-555555555555"
    monkeypatch.setenv("CANOPY_TURN_ID", "ffffffff-bbbb-cccc-dddd-eeeeeeeeeeee")
    assert act_as_cli.grant_key() == "11111111-2222-3333-4444-555555555555"


def test_chat_flow_request_no_wait_then_next_turn_status_collects(env):
    c = env.clock
    srv = env({POST: pending(c), GET: approved(c),
               ("GET", "/api/sessions/4328/"): (200, {"id": 4328})})
    r = run("request", "--reason", "Read your session 4328 please", "--no-wait")
    assert r.exit_code == 0 and "Approve at:" in r.output and "end your turn" in r.output
    # Next turn: the person approved meanwhile.
    s = run("status")
    assert s.exit_code == 0 and "approved" in s.output and SECRET not in s.output
    assert json.loads(token_file(env.home).read_text())["token"] == SECRET
    assert run("get", "/api/sessions/4328/").exit_code == 0
    assert srv.calls[-1][2] == f"Bearer {SECRET}"


def test_get_collects_a_pending_grant_approved_since(env):
    c = env.clock
    env({POST: pending(c), GET: approved(c), ("GET", "/api/x/"): (200, {"ok": 1})})
    assert run("request", "--reason", "Read your session 4328 please", "--no-wait").exit_code == 0
    assert run("get", "/api/x/").exit_code == 0


def test_lost_local_state_is_recovered_from_the_list(env):
    c = env.clock
    _, p = pending(c)
    srv = env({LIST: (200, [{"id": 5, "status": "expired", "expires_at": _iso(c.t - 1)},
                            {**p, "created_at": "2026-10-28T10:00:00Z"}]),
               GET: approved(c)})
    assert not token_file(env.home).exists()
    s = run("status")
    assert s.exit_code == 0, s.output
    assert "approved" in s.output and SECRET not in s.output
    assert json.loads(token_file(env.home).read_text())["token"] == SECRET
    assert not [x for x in srv.calls if x[0] == "POST"]


def test_request_recovers_instead_of_asking_twice(env):
    c = env.clock
    _, p = pending(c)
    srv = env({LIST: (200, {"results": [p]}), POST: pending(c), GET: approved(c)})
    r = run("request", "--reason", "Read your session 4328 please")
    assert r.exit_code == 0 and "already waiting" in r.output
    assert not [x for x in srv.calls if x[0] == "POST"]


def test_stop_from_a_later_turn_uses_the_list(env):
    c = env.clock
    _, p = pending(c)
    srv = env({LIST: (200, [p]), ("POST", "/api/me/act-as-requests/7/stop"): (200, {})})
    r = run("stop")
    assert r.exit_code == 0 and "stopped act-as #7" in r.output
    assert not token_file(env.home).exists()


class Flaky:
    """Raises a DNS failure the first N times, then delegates."""

    def __init__(self, inner, n):
        self.inner, self.n = inner, n

    def __call__(self, *a):
        if self.n:
            self.n -= 1
            import urllib.error
            raise urllib.error.URLError(OSError(8, "nodename nor servname provided, or not known"))
        return self.inner(*a)


def test_wait_retries_transient_dns_failures_without_traceback(env, monkeypatch):
    c = env.clock
    srv = env({POST: pending(c), GET: approved(c)})
    assert run("request", "--reason", "Read your session 4328 please", "--no-wait").exit_code == 0
    monkeypatch.setattr(act_as_cli, "TRANSPORT", Flaky(srv, 3))
    r = run("status", "--wait")
    assert r.exit_code == 0, r.output
    assert "approved" in r.output and "Traceback" not in r.output
    assert json.loads(token_file(env.home).read_text())["token"] == SECRET


def test_network_failure_keeps_state_and_is_clean(env, monkeypatch):
    c = env.clock
    srv = env({POST: pending(c), GET: (200, {"id": 7, "status": "pending", "scope": "read"})})
    assert run("request", "--reason", "Read your session 4328 please", "--no-wait").exit_code == 0
    monkeypatch.setattr(act_as_cli, "TRANSPORT", Flaky(srv, 10_000))
    r = run("status")
    assert r.exit_code == 1 and "could not reach canopy-web" in r.output
    assert r.exception is None or isinstance(r.exception, SystemExit)
    w = run("status", "--wait", "--timeout", "20")
    assert w.exit_code == act_as_cli.EXIT_STILL_PENDING and "Traceback" not in w.output
    assert json.loads(token_file(env.home).read_text())["id"] == 7  # state survived


def test_server_5xx_keeps_state(env):
    c = env.clock
    srv = env({POST: pending(c), GET: (502, "<html>bad gateway</html>")})
    assert run("request", "--reason", "Read your session 4328 please", "--no-wait").exit_code == 0
    assert run("status").exit_code == 1
    assert token_file(env.home).exists()


# --- waiting for the person, and putting the page in front of them ---------------------------

def _presence(home: Path, present: bool, sid: str = "claude-1") -> None:
    d = home / ".canopy" / "caller" / "presence"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{sid}.json").write_text(json.dumps({"origin": "x", "present": present}))


def _gets(srv):
    """Status polls of request #7 (not the recover-list call a fresh request starts with)."""
    return [c for c in srv.calls if c[0] == "GET" and c[1] == "/api/me/act-as-requests/7"]


def test_the_request_hands_over_a_line_to_say_and_the_link(env):
    c = env.clock
    env({POST: pending(c)})
    r = run("request", "--reason", "Read your session 4328 to see why it stalled", "--no-wait")
    assert r.exit_code == 0, r.output
    assert f"Approve at: {BASE}/act-as/7/approve" in r.output
    assert f'"Tap to approve — it asks for your passkey: {BASE}/act-as/7/approve"' in r.output
    # Not waiting yet, and it says the next step is the same-turn wait, not ending the turn.
    assert "run `canopy act-as status --wait`" in r.output


def test_nobody_in_the_conversation_means_not_waiting_by_default(env):
    c = env.clock
    srv = env({POST: pending(c)})
    _presence(env.home, False)
    r = run("request", "--reason", "Read your session 4328 to see why it stalled")
    assert r.exit_code == 0, r.output
    assert _gets(srv) == []  # it never polled: nobody is there to tap
    assert "nobody is in this conversation now" in r.output
    assert "Tap to approve" not in r.output  # nothing to tell a person who is not here


def test_an_explicit_wait_still_waits_when_nobody_is_recorded_as_there(env):
    c = env.clock
    srv = env({POST: pending(c), GET: approved(c)})
    _presence(env.home, False)
    r = run("request", "--reason", "Read your session 4328 to see why it stalled", "--wait")
    assert r.exit_code == 0 and "Approved." in r.output
    assert _gets(srv)


def test_a_person_who_is_there_is_waited_for(env):
    c = env.clock
    srv = env({POST: pending(c), GET: approved(c)})
    _presence(env.home, True)
    r = run("request", "--reason", "Read your session 4328 to see why it stalled")
    assert r.exit_code == 0 and "Approved." in r.output and _gets(srv)


def test_the_page_opens_for_the_person_on_their_own_computer(env, monkeypatch):
    c = env.clock
    env({POST: pending(c)})
    opened = []
    monkeypatch.setattr(act_as_cli, "OPEN_URL", lambda url: opened.append(url) or True)
    monkeypatch.setattr(act_as_cli, "on_a_desktop", lambda: True)
    r = run("request", "--reason", "Read your session 4328 to see why it stalled", "--no-wait")
    assert opened == [f"{BASE}/act-as/7/approve"]
    assert "Opened the approval page in their browser" in r.output


def test_the_page_is_not_opened_on_a_cloud_runner_or_when_told_not_to(env, monkeypatch):
    c = env.clock
    env({POST: pending(c)})
    opened = []
    monkeypatch.setattr(act_as_cli, "OPEN_URL", lambda url: opened.append(url) or True)
    monkeypatch.setattr(act_as_cli, "on_a_desktop", lambda: False)  # a cloud box: no screen
    run("request", "--reason", "Read your session 4328 to see why it stalled", "--no-wait")
    assert opened == []
    monkeypatch.setattr(act_as_cli, "on_a_desktop", lambda: True)
    run("request", "--reason", "Read your session 4328 to see why it stalled", "--no-wait", "--no-open")
    assert opened == []


def test_a_browser_that_will_not_open_does_not_fail_the_request(env, monkeypatch):
    c = env.clock
    env({POST: pending(c)})

    def boom(url):
        raise RuntimeError("no browser")
    monkeypatch.setattr(act_as_cli, "OPEN_URL", boom)
    r = run("request", "--reason", "Read your session 4328 to see why it stalled", "--no-wait", "--open")
    assert r.exit_code == 0 and "Opened the approval page" not in r.output


def test_a_long_wait_says_it_is_still_waiting(env):
    c = env.clock
    pend = (200, {"id": 7, "status": "pending", "scope": "read"})
    env({POST: pending(c), GET: [pend] * 25 + [approved(c)]})
    r = run("request", "--reason", "Read your session 4328 to see why it stalled")
    assert r.exit_code == 0 and "Approved." in r.output
    assert "still waiting for the person to approve" in r.output


def test_the_same_turn_flow_request_then_status_wait(env):
    """The flow the skill teaches: request --no-wait, say the link, then status --wait."""
    c = env.clock
    srv = env({POST: pending(c),
               GET: [(200, {"id": 7, "status": "pending", "scope": "read"}), approved(c)]})
    first = run("request", "--reason", "Read your session 4328 to see why it stalled", "--no-wait")
    assert first.exit_code == 0 and not _gets(srv)
    second = run("status", "--wait")
    assert second.exit_code == 0, second.output
    assert "approved" in second.output and SECRET not in second.output
    assert token_file(env.home).exists()


# --- bound requests (--add-credentials / --bind) ---------------------------------------------

ADD = {"kind": "agent_credentials_add", "agent": "ada", "keys": ["IHME_GBD_EMAIL", "IHME_GBD_PASSWORD"]}
ONLY = "add new credentials IHME_GBD_EMAIL, IHME_GBD_PASSWORD to ada's vault (cannot change existing ones)"
STOP = ("POST", "/api/me/act-as-requests/7/stop")


def bound_pending(clock, actions=(ADD,), summary=ONLY):
    code, doc = pending(clock)
    return code, {**doc, "scope": "", "bound_actions": list(actions), "bound_summary": summary}


def test_add_credentials_binds_this_agents_vault_implies_write_and_says_what_they_will_see(env):
    c = env.clock
    srv = env({POST: bound_pending(c)})
    r = run("request", "--reason", "Store the IHME account I just made", "--no-wait",
            "--add-credentials", "IHME_GBD_PASSWORD,IHME_GBD_EMAIL")
    assert r.exit_code == 0, r.output
    sent = [x for x in srv.calls if x[0] == "POST"][0][3]
    assert sent == {"reason": "Store the IHME account I just made", "scope": "write", "bound_actions": [ADD]}
    assert f"Only this: {ONLY}" in r.output and "nothing else" in r.output
    doc = json.loads(token_file(env.home).read_text())
    assert doc["bound_actions"] == [ADD] and doc["bound_summary"] == ONLY


def test_a_canopy_web_that_does_not_bind_gets_the_request_stopped_and_exits_5(env):
    c = env.clock
    srv = env({POST: pending(c), STOP: (200, {"id": 7, "status": "stopped"})})
    r = run("request", "--reason", "Store the IHME account I just made", "--no-wait",
            "--add-credentials", "IHME_GBD_EMAIL")
    assert r.exit_code == act_as_cli.EXIT_NO_BOUND_API, r.output
    assert "GENERAL permission" in r.output and "stopped" in r.output
    assert srv.calls[-1][:3] == ("POST", "/api/me/act-as-requests/7/stop", "Bearer agent-turn-login")
    assert not token_file(env.home).exists()


@pytest.mark.parametrize("args,says", [
    (["--add-credentials", "ihme-email"], "environment-variable"),
    (["--add-credentials", "A,A"], "twice"),
    (["--add-credentials", ","], "at least one"),
    (["--add-credentials", "A", "--scope", "read"], "--scope write"),
    (["--bind", "GET"], "METHOD /api/path"),
    (["--bind", "FETCH /api/x"], "METHOD /api/path"),
    (["--bind", "GET https://evil/api"], "METHOD /api/path"),
])
def test_a_bad_binding_is_refused_before_anything_is_sent(env, args, says):
    srv = env({})
    r = run("request", "--reason", "Store the IHME account I just made", "--no-wait", *args)
    assert r.exit_code == 2 and says in r.output, r.output
    assert srv.calls == []


@pytest.mark.parametrize("bind,scope", [("GET /api/agents/ada/", "read"), ("put /api/agents/ada/turn-mode", "write")])
def test_bind_asks_for_the_scope_its_routes_need(env, bind, scope):
    c = env.clock
    method, path = bind.split()
    action = {"kind": "route", "method": method.upper(), "path": path}
    srv = env({POST: bound_pending(c, (action,), f"{method.upper()} {path}")})
    r = run("request", "--reason", "Look at one thing for you please", "--no-wait", "--bind", bind)
    assert r.exit_code == 0, r.output
    sent = [x for x in srv.calls if x[0] == "POST"][0][3]
    assert sent["scope"] == scope and sent["bound_actions"] == [action]


def test_a_held_grant_bound_differently_is_not_reused(env):
    c = env.clock
    srv = env({POST: pending(c), GET: approved(c)})
    assert run("request", "--reason", "Read your session 4328 please").exit_code == 0
    posts = len([x for x in srv.calls if x[0] == "POST"])
    r = run("request", "--reason", "Store the IHME account I just made", "--add-credentials", "IHME_GBD_EMAIL")
    assert r.exit_code == 1 and "act-as stop" in r.output and "general" in r.output
    assert len([x for x in srv.calls if x[0] == "POST"]) == posts


def test_call_reads_the_body_from_stdin_so_a_value_stays_off_the_command_line(env):
    c = env.clock
    put = ("PUT", "/api/agents/ada/credentials")
    srv = env({POST: bound_pending(c), GET: approved(c, scope="write"), put: (200, [])})
    assert run("request", "--reason", "Store the IHME account I just made",
               "--add-credentials", "IHME_GBD_EMAIL,IHME_GBD_PASSWORD").exit_code == 0
    r = CliRunner().invoke(act_as_cli.act_as_group, ["call", "PUT", "/api/agents/ada/credentials",
                                                     "--json-file", "-"],
                           input='{"values": {"IHME_GBD_EMAIL": "hidden-value"}}')
    assert r.exit_code == 0, r.output
    assert srv.calls[-1] == ("PUT", "/api/agents/ada/credentials", f"Bearer {SECRET}",
                             {"values": {"IHME_GBD_EMAIL": "hidden-value"}})
    assert "hidden-value" not in r.output


# --- add-credentials: the machine writes zk1 under the vault key it holds a copy of ------------

PUT_CREDS = ("PUT", "/api/agents/ada/credentials")
ADD1 = {"kind": "agent_credentials_add", "agent": "ada", "keys": ["IHME_GBD_EMAIL"]}
ONLY1 = "add new credentials IHME_GBD_EMAIL to ada's vault (cannot change existing ones)"


def _resolver(kv, vk, agent_id="42", calls=None):
    """A `cred_resolve.resolve` stand-in: the machine's copy of the vault key, as resolve answers."""
    from orchestrator import cred_resolve

    def resolve(slug, **kw):
        if calls is not None:
            calls.append((slug, kw))
        return {"kv": kv, "agent_id": agent_id, "values": {}, "wrap": {"vk": vk} if kv else None}
    return resolve, cred_resolve


def test_add_credentials_encrypts_under_the_vault_key_and_sends_only_ciphertext(env, monkeypatch, tmp_path):
    from orchestrator import vault_zk
    c = env.clock
    srv = env({POST: bound_pending(c, actions=(ADD1,), summary=ONLY1), GET: approved(c, scope="write"),
               PUT_CREDS: (200, [])})
    vk, calls = os.urandom(32), []
    resolve, cred_resolve = _resolver(3, vk, calls=calls)
    monkeypatch.setattr(cred_resolve, "resolve", resolve)
    monkeypatch.setattr(cred_resolve, "unwrap_device_vk", lambda wrap, **kw: wrap["vk"])
    assert run("request", "--reason", "Store the IHME account I created",
               "--add-credentials", "IHME_GBD_EMAIL").exit_code == 0
    f = tmp_path / "v.json"
    f.write_text(json.dumps({"IHME_GBD_EMAIL": "me@x.org"}))
    r = run("add-credentials", "--json-file", str(f))
    assert r.exit_code == 0, r.output
    assert "me@x.org" not in r.output and "IHME_GBD_EMAIL" in r.output and "kv 3" in r.output
    assert calls == [("ada", {"refs": ["IHME_GBD_EMAIL"], "raw": True, "fallback": False})]
    method, path, auth, body = srv.calls[-1]
    assert (method, path, auth, body["kv"]) == ("PUT", PUT_CREDS[1], f"Bearer {SECRET}", 3)
    value = body["values"]["IHME_GBD_EMAIL"]
    assert value.startswith("zk1:") and "me@x.org" not in json.dumps(body)
    assert vault_zk.decrypt_value(vk, "42", "IHME_GBD_EMAIL", 3, value) == "me@x.org"


def test_add_credentials_before_the_vault_has_a_key_sends_plaintext_for_canopy_web_to_seal(env, monkeypatch, tmp_path):
    c = env.clock
    srv = env({POST: bound_pending(c, actions=(ADD1,), summary=ONLY1), GET: approved(c, scope="write"),
               PUT_CREDS: (200, [])})
    resolve, cred_resolve = _resolver(0, None)
    monkeypatch.setattr(cred_resolve, "resolve", resolve)
    assert run("request", "--reason", "Store the IHME account I created",
               "--add-credentials", "IHME_GBD_EMAIL").exit_code == 0
    f = tmp_path / "v.json"
    f.write_text(json.dumps({"values": {"IHME_GBD_EMAIL": "me@x.org"}}))
    r = run("add-credentials", "--json-file", str(f))
    assert r.exit_code == 0, r.output
    assert srv.calls[-1][3] == {"values": {"IHME_GBD_EMAIL": "me@x.org"}}


def test_add_credentials_without_a_copy_of_the_key_sends_nothing(env, monkeypatch, tmp_path):
    c = env.clock
    srv = env({POST: bound_pending(c, actions=(ADD1,), summary=ONLY1), GET: approved(c, scope="write"),
               PUT_CREDS: (200, [])})
    from orchestrator import cred_resolve
    monkeypatch.setattr(cred_resolve, "resolve", lambda slug, **kw: {"kv": 2, "agent_id": "42", "wrap": None})
    assert run("request", "--reason", "Store the IHME account I created",
               "--add-credentials", "IHME_GBD_EMAIL").exit_code == 0
    f = tmp_path / "v.json"
    f.write_text(json.dumps({"IHME_GBD_EMAIL": "me@x.org"}))
    r = run("add-credentials", "--json-file", str(f))
    assert r.exit_code == 1 and "no copy" in r.output and "me@x.org" not in r.output
    assert not [x for x in srv.calls if x[0] == "PUT"]


def test_a_list_refused_for_naming_no_workspace_says_the_permission_is_not_used_up(env):
    refused = {"type": "https://canopy-web.dimagi.com/problems/workspace-required", "detail": "name one"}
    srv = env({POST: pending(env.clock), GET: approved(env.clock),
               ("GET", "/api/canopy-sessions/search"): (422, refused),
               ("GET", "/api/w/dimagi/canopy-sessions/search"): (200, {"items": []})})
    assert run("request", "--reason", "read your sessions list").exit_code == 0
    r = run("get", "/api/canopy-sessions/search")
    assert r.exit_code != 0 and "not used up" in r.output and "--workspace" in r.output
    assert token_file(env.home).exists()
    assert run("get", "/api/canopy-sessions/search", "--workspace", "dimagi").exit_code == 0
    assert srv.calls[-1][1] == "/api/w/dimagi/canopy-sessions/search"


def test_a_bound_list_that_names_its_workspace_is_printed_as_the_call_to_make(env):
    named = "/api/w/dimagi/canopy-sessions/search"
    kept = [{"kind": "route", "method": "GET", "path": "/api/canopy-sessions/search"}]
    status, doc = pending(env.clock)
    srv = env({POST: (status, {**doc, "bound_actions": kept})})
    r = run("request", "--reason", "read your sessions list", "--bind", f"GET {named}", "--no-wait")
    assert r.exit_code == 0, r.output
    assert srv.calls[-1][3]["bound_actions"][0]["path"] == named
    assert f"canopy act-as call GET {named}" in r.output


# --- a bound approval belongs to the workspace it was asked for ------------------------------

SEARCH = "/api/canopy-sessions/search"


def pinned(ws, path=SEARCH):
    return f"/api/w/{ws}{path.removeprefix('/api')}"


def bound_env(env, *paths, echo=None, state="approved", more=None):
    """This session holds act-as #7, bound to a GET of each of `paths`. `echo`: the paths canopy-web answers with,
    when they are not the ones asked for."""
    c = env.clock
    kept = [{"kind": "route", "method": "GET", "path": p} for p in echo or paths]
    srv = env({POST: bound_pending(c, kept, "; ".join(f"GET {a['path']}" for a in kept)),
               GET: approved(c) if state == "approved" else (200, {"id": 7, "status": "pending"}), **(more or {})})
    r = ask(*paths, wait=state == "approved")
    assert r.exit_code == 0, r.output
    return srv


def ask(*paths, wait=False):
    return run("request", "--reason", "read your sessions list", "--wait" if wait else "--no-wait",
               *(x for p in paths for x in ("--bind", f"GET {p}")))


def posts(srv):
    return [c[1] for c in srv.calls if c[0] == "POST" and not c[1].endswith("/collect")]


@pytest.mark.parametrize("state", ["approved", "pending"])
@pytest.mark.parametrize("held,asked", [
    (pinned("one"), pinned("two")),
    (pinned("one"), SEARCH),
    (SEARCH, pinned("one")),
])
def test_an_approval_for_another_workspace_is_not_reused_and_not_ended(env, state, held, asked):
    srv = bound_env(env, held, state=state)
    kept = token_file(env.home).read_text()
    r = ask(asked)
    assert r.exit_code == 1, r.output
    assert "workspace" in r.output and f"GET {held}" in r.output and f"GET {asked}" in r.output
    assert "not ended" in r.output
    assert posts(srv) == [POST[1]], "asked or stopped something"
    assert token_file(env.home).read_text() == kept


@pytest.mark.parametrize("state,says", [("approved", "reusing"), ("pending", "already waiting")])
@pytest.mark.parametrize("held,asked,reused", [("read", "write", False), ("write", "read", True), ("write", "write", True)])
def test_a_read_only_approval_is_not_reused_for_a_change(env, state, says, held, asked, reused):
    c = env.clock
    srv = env({POST: (201, {**pending(c)[1], "scope": held}),
               GET: approved(c, scope=held) if state == "approved" else (200, {"id": 7, "status": "pending", "scope": held})})
    what = ("request", "--reason", "rename your project as you asked", "--wait" if state == "approved" else "--no-wait", "--scope")
    assert run(*what, held).exit_code in (0, 3)
    kept = token_file(env.home).read_text()
    r = run(*what, asked)
    if reused:
        assert says in r.output, r.output
    else:
        assert r.exit_code == 1 and "only read" in r.output and "not ended" in r.output, r.output
        assert token_file(env.home).read_text() == kept
    assert posts(srv) == [POST[1]], "asked or stopped something"


@pytest.mark.parametrize("state,says", [("approved", "reusing"), ("pending", "already waiting")])
def test_the_same_calls_in_the_same_workspaces_are_reused_in_any_order(env, state, says):
    a, b = pinned("one"), pinned("two", "/api/people/1/")
    srv = bound_env(env, a, b, state=state)
    r = ask(b.rstrip("/"), a)
    assert r.exit_code == 0 and says in r.output, r.output
    assert posts(srv) == [POST[1]]
    # The same routes with the two workspaces swapped are other calls.
    assert ask(pinned("two"), pinned("one", "/api/people/1/")).exit_code == 1


def test_the_environments_workspace_is_never_taken_for_the_one_asked(env, monkeypatch):
    srv = bound_env(env, pinned("one"))
    monkeypatch.setenv("CANOPY_WEB_WORKSPACE", "one")
    assert ask(SEARCH).exit_code == 1
    monkeypatch.setenv("CANOPY_WEB_WORKSPACE", "two")
    assert ask(pinned("one")).exit_code == 0
    assert posts(srv) == [POST[1]]


def test_a_canopy_web_that_does_not_echo_the_workspace_still_holds_the_one_asked(env):
    srv = bound_env(env, pinned("one"), echo=[SEARCH], more={("GET", pinned("one")): (200, {})})
    assert ask(pinned("one")).exit_code == 0
    r = ask(pinned("two"))
    assert r.exit_code == 1 and pinned("one") in r.output, r.output
    assert posts(srv) == [POST[1]]
    assert run("get", SEARCH).exit_code == 0 and srv.calls[-1][1] == pinned("one")


def test_a_canopy_web_that_binds_another_workspace_gets_the_request_stopped(env):
    action = {"kind": "route", "method": "GET", "path": pinned("two")}
    srv = env({POST: bound_pending(env.clock, (action,), ""), STOP: (200, {})})
    assert ask(pinned("one")).exit_code == act_as_cli.EXIT_NO_BOUND_API
    assert srv.calls[-1][:2] == STOP and not token_file(env.home).exists()


def test_an_unbound_approval_is_not_reused_for_a_bound_call_and_a_call_with_it_is_as_before(env, monkeypatch):
    srv = env({POST: pending(env.clock), GET: approved(env.clock), ("GET", SEARCH): (200, {}),
               ("GET", pinned("env", "/api/projects/3/")): (200, {})})
    assert run("request", "--reason", "read your sessions list").exit_code == 0
    r = ask(pinned("one"))
    assert r.exit_code == 1 and "a general one" in r.output and "not ended" in r.output
    assert posts(srv) == [POST[1]]
    monkeypatch.setenv("CANOPY_WEB_WORKSPACE", "env")
    assert run("get", SEARCH).exit_code == 0 and srv.calls[-1][1] == SEARCH
    assert run("get", "/api/projects/3/").exit_code == 0 and srv.calls[-1][1] == pinned("env", "/api/projects/3/")


@pytest.mark.parametrize("path", [SEARCH, "/api/projects"])  # the environment pins only the second kind
def test_a_bound_call_naming_no_workspace_goes_to_the_approved_one_not_the_environments(env, monkeypatch, path):
    monkeypatch.setenv("CANOPY_WEB_WORKSPACE", "two")
    srv = bound_env(env, pinned("one", path), pinned("three", "/api/people/1/"))
    for args in (("get", path, "--param", "q=x"), ("call", "GET", f"{path}?q=x")):
        run(*args)
        assert srv.calls[-1][1] == pinned("one", path) + "?q=x"


def test_a_workspace_the_caller_names_is_sent_as_named_for_canopy_web_to_judge(env):
    srv = bound_env(env, pinned("one"))
    for args, sent in ((("--workspace", "two"), pinned("two")), (("--param", "workspace=two"), f"{SEARCH}?workspace=two")):
        run("get", SEARCH, *args)
        assert srv.calls[-1][1] == sent


def test_a_route_bound_in_two_workspaces_is_not_guessed(env):
    srv = bound_env(env, pinned("one"), pinned("two"))
    run("get", SEARCH)
    assert srv.calls[-1][1] == SEARCH


def test_a_path_and_an_option_naming_two_workspaces_send_nothing(env):
    srv = bound_env(env, pinned("one"), more={("GET", pinned("one")): (200, {})})
    n = len(srv.calls)
    r = run("get", pinned("one"), "--workspace", "two")
    assert r.exit_code != 0 and "one" in r.output and "two" in r.output and len(srv.calls) == n
    assert run("get", pinned("one"), "--workspace", "one").exit_code == 0
