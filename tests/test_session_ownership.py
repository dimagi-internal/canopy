"""Session ownership: every child session canopy starts says who owns it.

`managed` — the dispatching turn drives it and closes it before it ends; `handoff` — a named
person takes it over, with why. There is no default (a default is how sessions came to sit
open with nobody's name on them), so the CLI refuses before anything is written, exactly as
canopy-web refuses with `ownership_required`.
"""
import json

import pytest
from click.testing import CliRunner

from orchestrator import session_ownership as so
from orchestrator.agent_dispatch import DispatchError, build_turn_payload, ownership_fields
from orchestrator.cli import main

TURN = "b8489f84-bd40-4c33-bb0d-8868938d0c33"
KID = "5f0c1a2e-0000-4000-8000-000000000001"
KID2 = "5f0c1a2e-0000-4000-8000-000000000002"


@pytest.fixture(autouse=True)
def _quiet(monkeypatch, tmp_path):
    monkeypatch.setattr("orchestrator.agent_dispatch.local_use_note_for", lambda slug, call: "")
    monkeypatch.setattr(so, "CLOSED_ROOT", tmp_path / "closed")
    monkeypatch.setattr("orchestrator.canopy_web.resolve_base_url", lambda b=None: "https://x")
    monkeypatch.setattr("orchestrator.canopy_web.resolve_token", lambda t=None: "tok")


def _transport(calls, routes):
    def transport(method, url, headers, data):
        body = json.loads(data) if data else None
        calls.append((method, url, body))
        for (m, frag), (status, out) in routes.items():
            if m == method and frag in url:
                return status, json.dumps(out)
        return 200, json.dumps([])
    return transport


def _patch(monkeypatch, calls, routes):
    monkeypatch.setattr("orchestrator.canopy_web.urllib_transport", _transport(calls, routes))


# --- the payload -----------------------------------------------------------------------

def test_no_mode_is_refused_naming_both():
    with pytest.raises(DispatchError) as e:
        ownership_fields(None)
    assert "--managed" in str(e.value) and "--handoff" in str(e.value)
    with pytest.raises(DispatchError):
        build_turn_payload("hal", prompt="x", idempotency_key="k")


def test_managed_and_handoff_shapes():
    assert ownership_fields("managed") == {"ownership": "managed"}
    assert ownership_fields("handoff", handoff_reason="she owns the budget") == {
        "ownership": "handoff", "handoff_reason": "she owns the budget"}
    assert ownership_fields("handoff", handoff_reason="r", handoff_to="a@b.c")["handoff_to"] == "a@b.c"
    p = build_turn_payload("hal", prompt="x", idempotency_key="k", ownership="handoff",
                           handoff_reason="why", handoff_to="a@b.c")
    assert (p["ownership"], p["handoff_reason"], p["handoff_to"]) == ("handoff", "why", "a@b.c")


@pytest.mark.parametrize("kw", [
    {"ownership": "handoff"},                                          # no reason
    {"ownership": "handoff", "handoff_reason": "a\nb"},                # not one line
    {"ownership": "handoff", "handoff_reason": "x" * 301},             # over 300: never cut
    {"ownership": "managed", "handoff_reason": "x"},                   # handoff fields on managed
    {"ownership": "managed", "handoff_to": "a@b.c"},
    {"ownership": "owned"},
])
def test_bad_ownership_is_refused(kw):
    mode = kw.pop("ownership")
    with pytest.raises(DispatchError):
        ownership_fields(mode, **kw)


# --- every child-creating command refuses without a mode, before it writes anything -----

@pytest.mark.parametrize("args", [
    ["agent", "dispatch", "--slug", "hal", "--title", "t", "--prompt", "p"],
    ["agent", "dispatch", "--slug", "hal", "--title", "t", "--prompt", "p", "--managed",
     "--handoff", "--handoff-reason", "r"],
    ["agent", "dispatch", "--slug", "hal", "--title", "t", "--prompt", "p", "--handoff"],
    ["agent", "dispatch", "--slug", "hal", "--title", "t", "--prompt", "p", "--managed",
     "--handoff-to", "a@b.c"],
    ["project", "dispatch", "connect-labs", "--prompt", "p"],
])
def test_dispatch_without_a_clear_mode_touches_nothing(monkeypatch, args):
    calls = []
    _patch(monkeypatch, calls, {})
    r = CliRunner().invoke(main, args)
    assert r.exit_code == 2, r.output
    assert calls == [], "a refused dispatch must not reach canopy-web (no card, no turn)"


def test_dispatch_handoff_sends_the_fields_and_reports_them(monkeypatch):
    calls = []
    _patch(monkeypatch, calls, {("POST", "/harness/turns/"): (201, {
        "id": "turn-9", "status": "queued", "ownership": "handoff", "handoff_to": "jj@x.org"})})
    r = CliRunner().invoke(main, ["agent", "dispatch", "--slug", "hal", "--no-task", "--prompt",
                                  "draft it", "--handoff", "--handoff-reason",
                                  "Jonathan decides the wording", "--json-output"])
    assert r.exit_code == 0, r.output
    body = [c for c in calls if c[0] == "POST" and "/harness/turns/" in c[1]][0][2]
    assert body["ownership"] == "handoff"
    assert body["handoff_reason"] == "Jonathan decides the wording"
    assert "handoff_to" not in body                       # the server defaults it
    out = json.loads(r.output)["ownership"]
    assert out == {"requested": "handoff", "recorded": "handoff", "handoff_to": "jj@x.org",
                   "handoff_reason": "Jonathan decides the wording"}


def test_dispatch_managed_says_whose_it_is(monkeypatch):
    calls = []
    _patch(monkeypatch, calls, {("POST", "/harness/turns/"): (201, {
        "id": "turn-9", "status": "queued", "ownership": "managed"})})
    r = CliRunner().invoke(main, ["agent", "dispatch", "--slug", "hal", "--no-task", "--prompt",
                                  "go", "--managed"])
    assert r.exit_code == 0, r.output
    assert "managed" in r.output and "canopy sessions close" in r.output


def test_thread_messages_are_managed(monkeypatch):
    """The moderator drives a thread (huddle rounds: tests/test_huddle_cli.py)."""
    import datetime as dt

    from orchestrator import thread_cli
    sent = []
    monkeypatch.setattr(thread_cli, "_call",
                        lambda m, path, body=None: sent.append(body) or {"id": "t1"})
    monkeypatch.setattr(thread_cli.T, "render_message_prompt", lambda *a: "hello")
    thread_cli.send_message({"id": "th1", "moderator": "ada"}, "eva", 1, "none",
                            dt.datetime.now(dt.timezone.utc))
    assert sent[0]["ownership"] == "managed"


# --- canopy sessions children / close / handoff / take-over ----------------------------

def _row(sid, *, ownership="managed", running=False, status="active", parent=TURN, **kw):
    return {"id": sid, "title": "t", "agent_slug": "hal", "status": status, "running": running,
            "ownership": ownership, "parent_turn_id": parent, **kw}


def test_children_lists_and_flags_what_needs_finishing(monkeypatch):
    calls = []
    rows = [_row(KID), _row(KID2, running=True),
            _row("5f0c1a2e-0000-4000-8000-000000000003", ownership="handoff",
                 handoff_to="jj@x.org", handoff_reason="his call"),
            _row("5f0c1a2e-0000-4000-8000-000000000004", parent="someone-else")]
    _patch(monkeypatch, calls, {("GET", "/api/canopy-sessions/"): (200, rows)})
    r = CliRunner().invoke(main, ["sessions", "children", "--turn", TURN, "--json-output"])
    assert r.exit_code == 0, r.output
    out = json.loads(r.output)
    assert "parent_turn=" + TURN in calls[-1][1]
    # A server that ignored the filter must not make another turn's session ours.
    assert [k["id"] for k in out["children"]] == [KID, KID2,
                                                 "5f0c1a2e-0000-4000-8000-000000000003"]
    assert out["needs_action"] == [KID]
    assert [k["state"] for k in out["children"]] == ["idle", "running", "idle"]


def test_children_keeps_a_finished_child_the_open_list_retired(monkeypatch):
    """canopy-web's `state=active` (the list's default) drops a finished auto-mode cloud child
    at once — a derived retirement that writes nothing. The parent must still see it, idle and
    to close, until someone closes it in writing; a child closed in writing reads closed."""
    calls = []
    gone = "5f0c1a2e-0000-4000-8000-000000000005"

    def transport(method, url, headers, data):
        calls.append((method, url, None))
        if "state=all" not in url:          # what `state=active` serves
            return 200, json.dumps([])
        return 200, json.dumps([_row(KID), _row(gone, status="archived")])

    monkeypatch.setattr("orchestrator.canopy_web.urllib_transport", transport)
    r = CliRunner().invoke(main, ["sessions", "children", "--turn", TURN,
                                  "--ownership", "managed", "--json-output"])
    assert r.exit_code == 0, r.output
    out = json.loads(r.output)
    assert "state=all" in calls[-1][1]
    assert {k["id"]: k["state"] for k in out["children"]} == {KID: "idle", gone: "closed"}
    assert out["needs_action"] == [KID]


def _two_organisations(monkeypatch, *, away=(200, None)):
    """A login in two organisations: `home` (with `home-team` below it) and `away`, where the
    child is. A flat list is refused, as canopy-web refuses it, and read from `home`."""
    monkeypatch.setenv("CANOPY_WEB_WORKSPACE", "home")
    calls = []

    def transport(method, url, headers, data):
        calls.append(url)
        if url.endswith("/api/workspaces/"):
            below = {"pinned_read_covers_descendants": True}
            return 200, json.dumps([{"slug": "home", "root": "home", **below},
                                    {"slug": "home-team", "parent": "home", "root": "home", **below},
                                    {"slug": "away", "root": "away", **below}])
        if "/api/w/away/canopy-sessions/" in url:
            return away[0], json.dumps([_row(KID)] if away[1] is None else away[1])
        if "/api/w/home/canopy-sessions/" in url:
            return 200, json.dumps([])
        return 422, json.dumps({"type": "https://x/workspace-required"})

    monkeypatch.setattr("orchestrator.canopy_web.urllib_transport", transport)
    return calls


def test_children_finds_one_started_in_another_organisation(monkeypatch):
    """A turn dispatched a managed session into another organisation, and was then told it
    had no child sessions: the list was read in the home organisation only."""
    calls = _two_organisations(monkeypatch)
    r = CliRunner().invoke(main, ["sessions", "children", "--turn", TURN, "--json-output"])
    assert r.exit_code == 0, r.output
    out = json.loads(r.output)
    assert [k["id"] for k in out["children"]] == [KID] and out["needs_action"] == [KID]
    assert out["not_read"] == []
    # One read per organisation: the workspace below `home` is covered by `home`'s.
    assert len([c for c in calls if "canopy-sessions" in c]) == 2


def test_children_names_an_organisation_it_could_not_look_in(monkeypatch):
    _two_organisations(monkeypatch, away=(403, {"detail": "no"}))
    r = CliRunner().invoke(main, ["sessions", "children", "--turn", TURN])
    assert r.exit_code == 0, r.output
    assert "Not looked in: away" in r.output and "no child sessions where it could look" in r.output


def test_children_defaults_to_this_turn_and_refuses_outside_one(monkeypatch):
    calls = []
    _patch(monkeypatch, calls, {})
    monkeypatch.setattr(so, "current_turn_id", lambda: "")
    r = CliRunner().invoke(main, ["sessions", "children"])
    assert r.exit_code != 0 and "--turn" in r.output and calls == []
    monkeypatch.setattr(so, "current_turn_id", lambda: TURN)
    r = CliRunner().invoke(main, ["sessions", "children", "--current"])
    assert r.exit_code == 0 and "no child sessions" in r.output


def test_a_session_somebody_is_using_is_refused_with_what_to_pass(monkeypatch):
    calls = []
    _patch(monkeypatch, calls, {("POST", "/close?take_reports=true"): (200, {"ok": False, "closing": False, "reason": "in_use"})})
    r = CliRunner().invoke(main, ["sessions", "close", KID])
    assert r.exit_code != 0 and f"canopy sessions close {KID} --even-if-in-use" in r.output
    _patch(monkeypatch, calls, {("POST", "/close?take_reports=true&even_if_in_use=true"): (200, {"ok": True, "closing": False,
                                                                               "reason": ""})})
    r = CliRunner().invoke(main, ["sessions", "close", KID, "--even-if-in-use"])
    assert r.exit_code == 0, r.output
    assert calls[-1][1].endswith("/close?take_reports=true&even_if_in_use=true")


def test_a_refused_close_says_why_in_canopy_webs_words(monkeypatch):
    calls = []
    _patch(monkeypatch, calls, {("POST", "/close?take_reports=true"): (200, {
        "ok": False, "closing": False, "reason": "out_of_reach", "detail": "canopy closes it once its work is done."})})
    r = CliRunner().invoke(main, ["sessions", "close", KID])
    assert r.exit_code == 1 and "canopy closes it once its work is done." in r.output


def test_close_posts_and_remembers_it_for_the_guard(monkeypatch):
    calls = []
    monkeypatch.setattr(so, "current_turn_id", lambda: TURN)
    _patch(monkeypatch, calls, {("POST", "/close?take_reports=true"): (200, {"ok": True, "closing": True,
                                                           "reason": ""}),
                                ("GET", "/api/canopy-sessions/"): (200, [_row(KID)])})
    r = CliRunner().invoke(main, ["sessions", "close", f"https://canopy/x/{KID}"])
    assert r.exit_code == 0, r.output
    assert calls[0][:2] == ("POST", f"https://x/api/canopy-sessions/{KID}/close?take_reports=true")
    assert so.closed_here(TURN) == {KID}
    # Listed while its runner deletes it, and not something to finish.
    r = CliRunner().invoke(main, ["sessions", "children", "--json-output"])
    out = json.loads(r.output)
    assert out["children"][0]["state"] == "closing" and out["needs_action"] == []


def test_close_prints_what_the_child_had_reported_unread(monkeypatch):
    _patch(monkeypatch, [], {("POST", "/close?take_reports=true"): (200, {"ok": True, "closing": False, "reason": "",
                                                        "reports": ["REPORT BACK. All three done"]})})
    r = CliRunner().invoke(main, ["sessions", "close", KID])
    assert r.exit_code == 0 and "All three done" in r.output and "will not come as a message" in r.output


def test_close_refused_says_why(monkeypatch):
    _patch(monkeypatch, [], {("POST", "/close?take_reports=true"): (200, {"ok": False, "reason": "unavailable"})})
    r = CliRunner().invoke(main, ["sessions", "close", KID])
    assert r.exit_code != 0 and "unavailable" in r.output


def test_handoff_posts_the_transition(monkeypatch):
    calls = []
    _patch(monkeypatch, calls, {("POST", "/ownership"): (200, {"handoff_to": "jj@x.org"})})
    r = CliRunner().invoke(main, ["sessions", "handoff", KID, "--reason", "his decision",
                                  "--to", "jj@x.org"])
    assert r.exit_code == 0, r.output
    assert calls[0] == ("POST", f"https://x/api/canopy-sessions/{KID}/ownership",
                        {"ownership": "handoff", "reason": "his decision",
                         "handoff_to": "jj@x.org"})
    r = CliRunner().invoke(main, ["sessions", "handoff", KID, "--reason", "x" * 301])
    assert r.exit_code == 2 and "--reason" in r.output


def test_take_over_names_you(monkeypatch):
    calls = []
    _patch(monkeypatch, calls, {("GET", "/api/me/"): (200, {"email": "me@x.org"}),
                                ("POST", "/ownership"): (200, {})})
    r = CliRunner().invoke(main, ["sessions", "take-over", KID])
    assert r.exit_code == 0, r.output
    post = [c for c in calls if c[0] == "POST"][0]
    assert post[2] == {"ownership": "handoff", "handoff_to": "me@x.org", "reason": "taken over"}


def test_take_over_refuses_when_it_cannot_name_you(monkeypatch):
    calls = []
    _patch(monkeypatch, calls, {("GET", "/api/me/"): (200, {})})
    r = CliRunner().invoke(main, ["sessions", "take-over", KID])
    assert r.exit_code != 0 and not [c for c in calls if c[0] == "POST"]


# --- a close that changed nothing, and the children of a conversation's other turns -----

CLOSE = ("POST", "/close?take_reports=true")
AGAIN = (200, {"ok": False, "closing": False, "reason": "already_closed"})


def _event(kind, at, actor):
    return {"kind": kind, "at": at, "actor": actor}


@pytest.mark.parametrize("log, says", [
    ([_event("closed", "2026-12-30T01:00:00Z", "ada")], " at 2026-12-30 01:00 UTC, by ada"),
    ([_event("created", "2026-12-29T09:00:00Z", "ada"), _event("reaped", "2026-12-29T15:09:25Z", "system:reaper")],
     " at 2026-12-29 15:09 UTC, by system:reaper"),
    # Closed, opened again and closed again: the last time. A second close logged late: the first.
    ([_event("closed", "2026-12-28T01:00:00Z", "ada"), _event("take_over", "2026-12-28T02:00:00Z", "pat"),
      _event("settled", "2026-12-28T03:00:00Z", "system:settle"), _event("closed", "2026-12-28T04:00:00Z", "hal")],
     " at 2026-12-28 03:00 UTC, by system:settle"),
    # Only this very close is on record, or nothing is: when and who are not made up.
    ([_event("closed", "2999-01-01T00:00:00Z", "ada")], ""),
    ([], ""),
])
def test_closing_a_closed_session_says_so_and_when(monkeypatch, log, says):
    _patch(monkeypatch, [], {CLOSE: AGAIN, ("GET", f"{KID}/info"): (200, {"ownership_log": log})})
    r = CliRunner().invoke(main, ["sessions", "close", KID])
    assert r.exit_code == 0, r.output
    assert f"{KID} was already closed{says}. Nothing changed." in r.output and "Closed" not in r.output


def test_closing_a_closed_session_it_cannot_read_still_says_already_closed(monkeypatch):
    _patch(monkeypatch, [], {CLOSE: AGAIN, ("GET", f"{KID}/info"): (404, {"detail": "no"})})
    r = CliRunner().invoke(main, ["sessions", "close", KID])
    assert r.exit_code == 0 and "was already closed. Nothing changed." in r.output


CONVERSATION = "c0c1a2e0-0000-4000-8000-000000000009"
EARLIER = "a0c1a2e0-0000-4000-8000-00000000000a"


def _other(sid, **kw):
    return {**_row(sid), "parent_session_id": CONVERSATION, "parent_turn_id": EARLIER, **kw}


def _conversation(monkeypatch, rows, calls=None, turn=None):
    monkeypatch.setattr(so, "current_turn_id", lambda: TURN)
    _patch(monkeypatch, [] if calls is None else calls, {
        ("GET", f"/api/harness/turns/{TURN}"): turn or (200, {"canopy_session_id": CONVERSATION}),
        ("GET", f"parent_session={CONVERSATION}"): (200, rows)})


def test_children_names_those_earlier_turns_left_open(monkeypatch):
    closed = "5f0c1a2e-0000-4000-8000-000000000003"
    _conversation(monkeypatch, [_other(KID), _other(closed, status="archived"),
                                _other(KID2, parent_turn_id=TURN),
                                _other("5f0c1a2e-0000-4000-8000-000000000004", parent_session_id="someone-else")])
    r = CliRunner().invoke(main, ["sessions", "children"])
    assert r.exit_code == 0, r.output
    assert "1 still open from other turns of this conversation" in r.output
    assert KID in r.output and f"started by turn {EARLIER}" in r.output and closed not in r.output
    out = json.loads(CliRunner().invoke(main, ["sessions", "children", "--json-output"]).output)
    assert [(k["id"], k["turn_id"]) for k in out["open_from_other_turns"]] == [(KID, EARLIER)]
    # What the Stop hook reads is this turn's own, as before.
    assert out["children"] == [] and out["needs_action"] == []


def test_children_of_a_named_turn_are_that_turns_alone(monkeypatch):
    calls = []
    _conversation(monkeypatch, [_other(KID)], calls)
    r = CliRunner().invoke(main, ["sessions", "children", "--turn", TURN])
    assert r.exit_code == 0 and KID not in r.output
    assert not [u for _, u, _ in calls if "parent_session" in u or "/turns/" in u]


def test_children_says_when_it_could_not_look_at_the_other_turns(monkeypatch):
    _conversation(monkeypatch, [], turn=(500, {"detail": "down"}))
    r = CliRunner().invoke(main, ["sessions", "children"])
    assert r.exit_code == 0 and "Could not look for children of this conversation's other turns" in r.output


def test_children_of_a_mail_turn_are_looked_for_under_its_thread_too(monkeypatch):
    """A mail turn runs in one session; its children are filed under its mail thread's."""
    thread = "d0c1a2e0-0000-4000-8000-00000000000d"
    calls = []
    monkeypatch.setattr(so, "current_turn_id", lambda: TURN)
    _patch(monkeypatch, calls, {
        ("GET", f"/turns/{TURN}/caller-context"): (200, {"envelope": {"conversation": {"session_id": thread}}}),
        ("GET", f"/turns/{TURN}"): (200, {"canopy_session_id": CONVERSATION, "origin": "email"}),
        ("GET", f"parent_session={CONVERSATION}"): (200, [_other(KID2)]),
        ("GET", f"parent_session={thread}"): (200, [_other(KID, parent_session_id=thread)])})
    out = json.loads(CliRunner().invoke(main, ["sessions", "children", "--json-output"]).output)
    assert {k["id"] for k in out["open_from_other_turns"]} == {KID, KID2}


@pytest.mark.parametrize("log, says", [
    ([_event("closed", "2026-12-30T01:00:00Z", "ada"), _event("closed", "2026-12-30T01:05:00Z", "ada")],
     "a close was already asked for at 2026-12-30 01:00 UTC, by ada"),
    ([_event("created", "2026-12-30T00:00:00Z", "ada"), _event("closed", "2026-12-30T01:05:00Z", "ada")],
     "relayed to its runner, which"),
    ([], "relayed to its runner, which"),
])
def test_a_relayed_close_says_when_one_was_already_asked_for(monkeypatch, log, says):
    _patch(monkeypatch, [], {CLOSE: (200, {"ok": True, "closing": True, "reason": ""}),
                             ("GET", f"{KID}/info"): (200, {"ownership_log": log})})
    r = CliRunner().invoke(main, ["sessions", "close", KID])
    assert r.exit_code == 0 and f"Closing {KID}: {says}" in r.output, r.output
