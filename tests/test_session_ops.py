"""`canopy sessions reap | reaper | settle | settle-state | nudge-handoffs | doctor | smoke`.

Every automatic ownership behaviour on canopy-web can be triggered by hand, as a dry run by
default; `doctor` reads their health; `smoke` runs the whole child-session lifecycle end to end
through the real `canopy agent dispatch`. canopy-web is faked at the transport.
"""
import json
import re

import pytest
from click.testing import CliRunner

from orchestrator import session_ops as ops
from orchestrator import session_ownership as so
from orchestrator.cli import main

TURN = "b8489f84-bd40-4c33-bb0d-8868938d0c33"
PSESS = "a0000000-0000-4000-8000-0000000000aa"
KID = "5f0c1a2e-0000-4000-8000-000000000001"
CHILD_TURN = "c0000000-0000-4000-8000-0000000000cc"


@pytest.fixture(autouse=True)
def _quiet(monkeypatch, tmp_path):
    monkeypatch.setattr("orchestrator.agent_dispatch.local_use_note_for", lambda slug, call: "")
    monkeypatch.setattr(so, "CLOSED_ROOT", tmp_path / "closed")
    monkeypatch.setattr("orchestrator.canopy_web.resolve_base_url", lambda b=None: "https://x")
    monkeypatch.setattr("orchestrator.canopy_web.resolve_token", lambda t=None: "tok")
    monkeypatch.setattr("orchestrator.canopy_web.announce_identity", lambda *a, **k: None)
    monkeypatch.setattr(ops.time, "sleep", lambda s: None)


def _patch(monkeypatch, handler):
    calls = []

    def transport(method, url, headers, data):
        body = json.loads(data) if data else None
        calls.append((method, url.replace("https://x", ""), body))
        status, out = handler(method, url.replace("https://x", ""), body)
        return status, json.dumps(out)

    monkeypatch.setattr("orchestrator.canopy_web.urllib_transport", transport)
    return calls


def _routes(table):
    def handler(method, path, body):
        for (m, frag), resp in table.items():
            if m == method and frag in path:
                return resp
        return 404, {"detail": "not found"}
    return handler


ROWS = {"dry_run": True, "rows": [{"id": KID, "title": "t", "agent": "hal",
                                   "action": "archive", "why": "inert orphan"}]}


# --- triggers: dry run unless --apply --------------------------------------------------

def test_reap_is_a_dry_run_by_default(monkeypatch):
    calls = _patch(monkeypatch, _routes({("POST", "/reaper/run"): (200, ROWS)}))
    r = CliRunner().invoke(main, ["sessions", "reap"])
    assert r.exit_code == 0, r.output
    assert calls == [("POST", "/api/canopy-sessions/reaper/run", {"dry_run": True})]
    assert "DRY RUN" in r.output and KID in r.output and "inert orphan" in r.output


def test_reap_apply_one_session_ignoring_ttl(monkeypatch):
    calls = _patch(monkeypatch, _routes({("POST", "/reaper/run"): (200, ROWS)}))
    r = CliRunner().invoke(main, ["sessions", "reap", "--apply", "--session", KID,
                                  "--ignore-ttl", "--json-output"])
    assert r.exit_code == 0, r.output
    assert calls[0][2] == {"dry_run": False, "session_ids": [KID], "ignore_ttl": True}
    assert json.loads(r.output)["rows"][0]["action"] == "archive"


def test_reap_refused_while_paused(monkeypatch):
    _patch(monkeypatch, _routes({("POST", "/reaper/run"): (409, {"code": "reaper_paused"})}))
    r = CliRunner().invoke(main, ["sessions", "reap", "--apply"])
    assert r.exit_code != 0 and "paused" in r.output and "Nothing was changed" in r.output


@pytest.mark.parametrize("group,path", [("reaper", "/reaper/state"),
                                        ("settle-state", "/settle/state")])
def test_kill_switches(monkeypatch, group, path):
    calls = _patch(monkeypatch, _routes({
        ("GET", path): (200, {"enabled": True, "reason": ""}),
        ("POST", path): (200, {"enabled": False, "reason": "investigating",
                               "changed_by": "ada@x"})}))
    r = CliRunner().invoke(main, ["sessions", group, "status"])
    assert r.exit_code == 0 and "ENABLED" in r.output
    r = CliRunner().invoke(main, ["sessions", group, "pause", "--reason", "investigating"])
    assert r.exit_code == 0 and "PAUSED" in r.output and "ada@x" in r.output
    assert calls[-1] == ("POST", f"/api/canopy-sessions{path}",
                         {"enabled": False, "reason": "investigating"})
    r = CliRunner().invoke(main, ["sessions", group, "pause"])
    assert r.exit_code == 2  # a pause must say why
    CliRunner().invoke(main, ["sessions", group, "resume"])
    assert calls[-1][2] == {"enabled": True, "reason": "resumed"}


def test_settle_one_and_sweep(monkeypatch):
    calls = _patch(monkeypatch, _routes({
        ("POST", f"/{KID}/settle"): (200, {"id": KID, "title": "t", "agent": "eva",
                                           "action": "handoff", "why": "asks Jonathan"}),
        ("POST", "/settle/run"): (200, ROWS)}))
    r = CliRunner().invoke(main, ["sessions", "settle", KID])
    assert r.exit_code == 0 and "handoff" in r.output and "asks Jonathan" in r.output
    assert calls[-1][2] == {"dry_run": True}
    r = CliRunner().invoke(main, ["sessions", "settle", "--apply", "--since", "2026-11-29T00:00:00Z",
                                  "--agent", "eva"])
    assert r.exit_code == 0, r.output
    assert calls[-1] == ("POST", "/api/canopy-sessions/settle/run",
                         {"dry_run": False, "since": "2026-11-29T00:00:00+00:00", "agent": "eva"})
    r = CliRunner().invoke(main, ["sessions", "settle", KID, "--agent", "eva"])
    assert r.exit_code == 2


def test_parse_since():
    import datetime as dt
    now = dt.datetime(2026, 11, 30, 12, tzinfo=dt.timezone.utc)
    assert ops.parse_since("24h", now=now) == "2026-11-29T12:00:00+00:00"
    assert ops.parse_since("7d", now=now).startswith("2026-11-23")
    assert ops.parse_since("") == ""
    with pytest.raises(Exception):
        ops.parse_since("yesterday")


def test_nudge_handoffs(monkeypatch):
    calls = _patch(monkeypatch, _routes({("POST", "/handoff-nudges/run"): (200, {"rows": []})}))
    r = CliRunner().invoke(main, ["sessions", "nudge-handoffs", "--apply"])
    assert r.exit_code == 0 and "APPLIED" in r.output
    assert calls == [("POST", "/api/canopy-sessions/handoff-nudges/run", {"dry_run": False})]


# --- doctor ----------------------------------------------------------------------------

def test_doctor_reads_everything_and_flags_old_runners(monkeypatch):
    _patch(monkeypatch, _routes({
        ("GET", "/reaper/state"): (200, {"enabled": True}),
        ("GET", "/settle/state"): (404, {"detail": "Not Found"}),
        ("GET", "/lineage-stats"): (200, {"since": "x", "agents": [
            {"agent_slug": "ada", "orphaned": 2, "needs_judgment": 1, "ownership_refusals": 3},
            {"agent_slug": "hal", "handoffs_open_stale": 1}]}),
        ("GET", "/api/harness/runners/"): (200, [
            {"name": "old-box", "status": "online", "canopy_version": "0.2.900",
             "canopy_behind": True},
            {"name": "new-box", "status": "online", "canopy_version": "0.2.930"},
            {"name": "laptop", "status": "stale", "canopy_version": None},
            {"name": "gone", "status": "retired", "canopy_version": "0.1.0"}])}))
    r = CliRunner().invoke(main, ["sessions", "doctor", "--json-output"])
    assert r.exit_code == 0, r.output
    doc = json.loads(r.output)
    assert doc["totals"]["orphaned"] == 2 and doc["totals"]["ownership_refusals"] == 3
    assert doc["totals"]["handoffs_open_stale"] == 1
    assert doc["runners_too_old"] == ["old-box"]
    assert {r["name"]: r["canopy_version"] for r in doc["runners"]} == {
        "old-box": "0.2.900", "new-box": "0.2.930", "laptop": "unknown"}
    assert "error" in doc["settle"]
    r = CliRunner().invoke(main, ["sessions", "doctor"])
    assert r.exit_code == 0
    assert "Settle: unavailable" in r.output and "older than ownership flags" in r.output
    assert re.search(r"laptop\s+stale\s+canopy unknown$", r.output, re.M)


# --- smoke -----------------------------------------------------------------------------

class FakeWeb:
    """canopy-web for one smoke run: a runner makes the child session on the 2nd poll."""

    def __init__(self, *, refuse_raw=True, parent_turn=TURN, owner="ada", reap_row=True):
        self.refuse_raw = refuse_raw
        self.parent_turn = parent_turn
        self.owner = owner
        self.reap_row = reap_row
        self.turn_polls = 0
        self.child_status = "active"
        self.turns = []
        self.cancelled = []
        self.closed = []
        self.ownership, self.handoff_to = "managed", None
        self.never = False   # the runner never reports a session
        # canopy-web's `staleness.unseen_q`: a finished auto-mode cloud child (it ran on its
        # own) is out of `state=active` the moment its turn is done — derived, nothing written.
        self.derived_retire = False
        self.ownership_log = []

    def child(self):
        return {"id": KID, "title": "Smoke", "status": self.child_status, "running": False,
                "ownership": self.ownership, "handoff_to": self.handoff_to,
                "owner_agent_slug": self.owner,
                "parent_turn_id": TURN, "parent_session_id": PSESS, "agent_slug": "hal"}

    def __call__(self, method, path, body):
        if method == "POST" and path == "/api/harness/turns/":
            self.turns.append(body)
            if "ownership" not in body:
                if self.refuse_raw:
                    return 422, {"code": "ownership_required", "detail": "say who owns it"}
                return 201, {"id": "raw-turn", "status": "queued"}
            return 201, {"id": CHILD_TURN, "status": "queued", "ownership": "managed"}
        if method == "POST" and path.endswith("/cancel"):
            self.cancelled.append(path)
            return 200, {}
        if method == "GET" and path.startswith(f"/api/harness/turns/{CHILD_TURN}"):
            self.turn_polls += 1
            out = {"id": CHILD_TURN, "status": "done", "ownership": "managed",
                   "parent_turn_id": self.parent_turn}
            if self.turn_polls > 2 and not self.never:
                out["canopy_session_id"] = KID
            return 200, out
        if method == "GET" and path.startswith("/api/canopy-sessions/?parent_turn="):
            if self.derived_retire and "state=all" not in path:
                return 200, []
            return 200, [self.child()] if self.turn_polls > 2 and not self.never else []
        if method == "GET" and path.startswith("/api/canopy-sessions/?limit="):
            return 200, [{"id": PSESS, "status": "active"}]
        if method == "GET" and path == f"/api/canopy-sessions/{KID}/info":
            return 200, {"session": self.child(), "ownership_log": self.ownership_log}
        if method == "POST" and path == "/api/canopy-sessions/reaper/run":
            assert body == {"dry_run": True, "session_ids": [KID], "ignore_ttl": True}
            rows = [{"id": KID, "action": "archive", "why": "inert"}] if self.reap_row else []
            return 200, {"rows": rows}
        if method == "POST" and path == f"/api/canopy-sessions/{KID}/close":
            self.closed.append(KID)
            self.child_status = "archived"
            return 200, {"ok": True}
        if method == "POST" and path == f"/api/canopy-sessions/{KID}/ownership":
            self.ownership, self.handoff_to = body["ownership"], body.get("handoff_to") or "jj@x"
            return 200, {}
        if method == "GET" and path == "/api/me/":
            return 200, {"email": "ada@x"}
        return 404, {"detail": f"unexpected {method} {path}"}


@pytest.fixture
def in_turn(monkeypatch):
    monkeypatch.setattr(ops, "current_turn_id", lambda: TURN)
    monkeypatch.setattr(so, "current_turn_id", lambda: TURN)
    monkeypatch.setattr("orchestrator.agent_dispatch.local_agent_slug", lambda *a: "ada")
    monkeypatch.setattr("orchestrator.agent_cli._dispatching_person", lambda cw: "")


def _smoke(monkeypatch, web, *extra):
    _patch(monkeypatch, web)
    return CliRunner().invoke(main, ["sessions", "smoke", "--agent", "hal", "--timeout", "5",
                                     "--poll", "0", *extra])


def test_smoke_passes_end_to_end_and_closes_its_child(monkeypatch, in_turn):
    web = FakeWeb()
    r = _smoke(monkeypatch, web)
    assert r.exit_code == 0, r.output
    for step in ("a.client", "a.server", "b.dispatch", "c.turn-ownership", "d.children",
                 "e.not-top-level", "f.stop-hook", "g.reap-dry-run", "h.close"):
        assert f"[PASS] {step}" in r.output, (step, r.output)
    assert "0 failed" in r.output
    # The real dispatch: the client refusal sent nothing; the managed one went through
    # build_turn_payload (provenance stamped on the prompt, a thread key).
    real = [t for t in web.turns if t.get("ownership") == "managed"]
    assert len(real) == 1 and real[0]["origin_ref"]["thread_key"].startswith("smoke-")
    assert "Smoke test: reply 'ok'" in real[0]["prompt"]
    assert web.closed == [KID]


def test_smoke_stop_hook_holds_a_finished_child_the_open_list_retired(monkeypatch, in_turn):
    """Ada's f.stop-hook failure (2026-12): a finished auto-mode cloud child drops out of
    `state=active` at once, so a parent asking with the list's default saw no children and
    the Stop hook never asked for the close. The parent asks with `state=all`."""
    web = FakeWeb()
    web.derived_retire = True
    r = _smoke(monkeypatch, web)
    assert r.exit_code == 0, r.output
    assert "[PASS] f.stop-hook" in r.output and f"includes {KID}" in r.output
    assert "[PASS] e.not-top-level" in r.output
    assert web.closed == [KID]


def test_smoke_stop_hook_failure_says_what_closed_the_child(monkeypatch, in_turn):
    """When f fails, the next trace gets who closed the child and when (canopy-web's
    ownership_log), not a bare status=archived."""
    web = FakeWeb()
    web.child_status = "archived"
    web.ownership_log = [{"kind": "reaped", "at": "2026-12-21T19:10:00Z", "actor": "reaper"}]
    r = _smoke(monkeypatch, web)
    assert "[FAIL] f.stop-hook" in r.output
    assert "written status='archived'" in r.output
    assert "reaped by reaper at 2026-12-21T19:10:00Z" in r.output


def test_smoke_fails_loudly_and_still_cleans_up(monkeypatch, in_turn):
    web = FakeWeb(refuse_raw=False, reap_row=False, owner="eva")
    r = _smoke(monkeypatch, web)
    assert r.exit_code == 1, r.output
    assert "[FAIL] a.server" in r.output and "raw-turn" in r.output
    assert any("raw-turn/cancel" in c for c in web.cancelled)   # the stray turn is taken back
    assert "[FAIL] d.children" in r.output                      # owner is not this agent
    assert "[FAIL] g.reap-dry-run" in r.output
    assert web.closed == [KID]


def test_smoke_keep_hands_off_and_takes_over_without_closing(monkeypatch, in_turn):
    web = FakeWeb()
    r = _smoke(monkeypatch, web, "--keep")
    assert r.exit_code == 0, r.output
    assert "[PASS] h.handoff" in r.output and "[PASS] h.take-over" in r.output
    assert web.closed == [] and web.handoff_to == "ada@x"


def test_smoke_outside_a_turn_fails_without_touching_anything(monkeypatch):
    monkeypatch.setattr(ops, "current_turn_id", lambda: "")
    web = FakeWeb()
    r = _smoke(monkeypatch, web)
    assert r.exit_code == 1 and "not in a canopy turn" in r.output
    assert web.turns == []


def test_smoke_child_never_appears_cancels_its_turn(monkeypatch, in_turn):
    web = FakeWeb()
    web.never = True
    _patch(monkeypatch, web)
    r = CliRunner().invoke(main, ["sessions", "smoke", "--agent", "hal", "--timeout", "1",
                                  "--poll", "0"])
    assert r.exit_code == 1 and "no child session appeared" in r.output
    assert any(CHILD_TURN in c for c in web.cancelled)

