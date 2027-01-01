"""One-shot dispatch: record the work, then send an agent to do it.

The two halves already existed — `canopy agent add` writes a board task,
`POST /api/harness/turns/` enqueues a runner turn — but only as two raw calls,
with the sharp edges documented in prose inside Ada's conduct skill and nowhere
else. Anyone else wiring this up re-discovers them. These tests pin the edges
into the code:

  - a self-targeted turn without a `thread_key` types the prompt into the
    caller's OWN live session instead of a fresh one;
  - a `done` harness turn means SPAWNED, not WORKED, and must never be reported
    as a completed outcome;
  - a double-dispatch of the same work must not spawn two sessions.
"""
import datetime as dt
import json

import pytest
from click.testing import CliRunner

from orchestrator.agent_dispatch import (
    DispatchError,
    build_turn_payload,
    derive_idempotency_key,
    dispatched_by,
    summarize_turn,
)
from orchestrator.cli import main


@pytest.fixture(autouse=True)
def _no_local_use_note(request, monkeypatch):
    """The local-use note is its own concern (tests at the end of this file); every other
    test here pins dispatch's stdout, which the note must never touch."""
    if "local_use" not in request.node.name:
        monkeypatch.setattr("orchestrator.agent_dispatch.local_use_note_for", lambda slug, call: "")


# --- the payload -------------------------------------------------------------

def test_payload_carries_slug_prompt_and_origin():
    p = build_turn_payload("hal", prompt="fix the thing", ownership="managed", idempotency_key="k1")
    assert p["agent_slug"] == "hal"
    assert p["prompt"].startswith("fix the thing")
    assert p["origin"] == "api"
    assert p["idempotency_key"] == "k1"


def test_every_dispatch_gets_a_thread_key_so_it_lands_in_a_FRESH_session():
    """Without `origin_ref.thread_key` the runner keys the session as `<agent>:main` —
    which for a self-targeted turn IS the caller's own live session, so the prompt gets
    typed into the conversation that sent it instead of spawning a new one. A one-shot
    dispatch always wants isolation, so the key is unconditional rather than a rule the
    caller has to remember for the one case that bites."""
    p = build_turn_payload("ada", prompt="x", ownership="managed", idempotency_key="k1")
    assert p["origin_ref"]["thread_key"] == "k1"
    p2 = build_turn_payload("hal", prompt="x", ownership="managed", idempotency_key="k2")
    assert p2["origin_ref"]["thread_key"] == "k2", "non-self targets need it too"


def test_empty_prompt_is_omitted_not_sent_blank():
    """No prompt = default board drain. An empty string is a different instruction."""
    assert "prompt" not in build_turn_payload("hal", prompt="", ownership="managed", idempotency_key="k")


def test_task_ref_is_threaded_into_the_payload():
    p = build_turn_payload("hal", prompt="x", ownership="managed", idempotency_key="k", task_ext_id="T7")
    assert p["origin_ref"]["task_ext_id"] == "T7"


@pytest.mark.parametrize("slug", ["", "  ", None])
def test_a_dispatch_needs_a_target(slug):
    with pytest.raises(DispatchError):
        build_turn_payload(slug, prompt="x", ownership="managed", idempotency_key="k")


# --- idempotency -------------------------------------------------------------

def test_same_work_derives_the_same_key():
    """Re-running the same dispatch must not spawn a second session."""
    a = derive_idempotency_key("hal", "Fix the cursor", "2026-07-28")
    b = derive_idempotency_key("hal", "Fix the cursor", "2026-07-28")
    assert a == b


def test_different_work_or_day_derives_a_different_key():
    base = derive_idempotency_key("hal", "Fix the cursor", "2026-07-28")
    assert derive_idempotency_key("hal", "Fix something else", "2026-07-28") != base
    assert derive_idempotency_key("ada", "Fix the cursor", "2026-07-28") != base
    assert derive_idempotency_key("hal", "Fix the cursor", "2026-07-29") != base


# An untitled dispatch is keyed on its WHOLE prompt (a corrected re-dispatch
# to ace whose brief opened like the first must not return the earlier finished turn).
_BRIEF = "Fix the failing labs export test. " * 4          # > 80 chars of shared head


def test_untitled_dispatches_with_different_prompts_are_different_work():
    first = derive_idempotency_key("ace", "", "2026-10-04", prompt=_BRIEF + "Use the v1 API.")
    fixed = derive_idempotency_key("ace", "", "2026-10-04", prompt=_BRIEF + "Use the v2 API.")
    assert first != fixed


def test_an_identical_untitled_retry_still_dedupes():
    a = derive_idempotency_key("ace", "", "2026-10-04", prompt=_BRIEF, mode="auto")
    b = derive_idempotency_key("ace", "", "2026-10-04", prompt=_BRIEF, mode="auto")
    assert a == b
    assert derive_idempotency_key("ace", "", "2026-10-04", prompt=_BRIEF, mode="manual") != a


def test_a_titled_key_ignores_the_prompt_and_is_unchanged():
    base = derive_idempotency_key("hal", "Fix the cursor", "2026-07-28")
    assert derive_idempotency_key("hal", "Fix the cursor", "2026-07-28", prompt="anything") == base


def test_cli_untitled_redispatch_with_a_corrected_prompt_gets_a_new_key(monkeypatch):
    calls = []
    _patch(monkeypatch, _mode_transport(calls))
    keys = []
    for brief in (_BRIEF + "v1", _BRIEF + "v2", _BRIEF + "v2"):
        r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "hal", "--no-task",
                                      "--prompt", brief, "--json-output"])
        assert r.exit_code == 0, r.output
        keys.append(json.loads(r.output)["idempotency_key"])
    assert keys[0] != keys[1] and keys[1] == keys[2]


def test_key_is_filesystem_and_url_safe():
    k = derive_idempotency_key("hal", "Fix: the/cursor — now!", "2026-07-28")
    assert k.replace("-", "").isalnum()


# --- honest reporting --------------------------------------------------------

def test_a_done_turn_is_reported_as_LAUNCHED_not_completed():
    """The launch turn flips to `done` within seconds with result_note 'created
    session ...'. That is the RUNNER finishing, not the agent's work succeeding.
    Reporting it as a completed outcome would be a false claim."""
    s = summarize_turn({"id": "t1", "status": "done",
                        "result_note": "created session 'hal-api-abcd-0728-1400'"})
    assert s["state"] == "launched"
    assert s["verified"] is False
    assert "hal-api-abcd-0728-1400" in (s["session_name"] or "")
    assert "launched" in s["headline"].lower()
    assert "complete" not in s["headline"].lower()


def test_a_queued_turn_reports_as_queued():
    s = summarize_turn({"id": "t1", "status": "queued", "result_note": ""})
    assert s["state"] == "queued" and s["verified"] is False


def test_a_failed_turn_is_surfaced_as_failed():
    s = summarize_turn({"id": "t1", "status": "lost", "result_note": "lease expired"})
    assert s["state"] == "failed"
    assert "lease expired" in s["headline"]


# --- CLI ---------------------------------------------------------------------

def _fake_transport(calls, turn_status="done"):
    def transport(method, url, headers, data):
        body = json.loads(data) if data else None
        calls.append((method, url, body))
        if "/harness/turns/" in url and method == "POST":
            return 201, json.dumps({"id": "turn-123", "status": turn_status,
                                    "result_note": "created session 'hal-api-x-0728'"})
        if "/tasks" in url and method == "POST":  # canopy-web numbers a card sent without an ext_id
            return 201, json.dumps([{"ext_id": "T1", **t} for t in body])
        return 200, json.dumps([])
    return transport


def test_cli_dispatch_creates_the_task_then_enqueues_the_turn(monkeypatch):
    calls = []
    monkeypatch.setattr("orchestrator.canopy_web.resolve_base_url", lambda b=None: "https://x")
    monkeypatch.setattr("orchestrator.canopy_web.resolve_token", lambda t=None: "tok")
    monkeypatch.setattr("orchestrator.canopy_web.urllib_transport", _fake_transport(calls))

    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "hal",
                                  "--title", "Fix the cursor", "--prompt", "do it",
                                  "--json-output"])
    assert r.exit_code == 0, r.output
    out = json.loads(r.output)
    assert out["turn"]["state"] == "launched"
    assert out["turn"]["verified"] is False
    assert out["task_ext_id"]

    posts = [c for c in calls if c[0] == "POST" and "/harness/turns/" in c[1]]
    assert len(posts) == 1, "must enqueue exactly one turn"
    assert posts[0][2]["prompt"].startswith("do it")
    assert posts[0][2]["origin_ref"]["thread_key"]

    # The board record has to exist BEFORE the agent is sent at it, or the agent
    # arrives to work an item that isn't on its board yet.
    task_calls = [i for i, c in enumerate(calls) if "/tasks" in c[1]]
    turn_calls = [i for i, c in enumerate(calls) if "/harness/turns/" in c[1] and c[0] == "POST"]
    assert task_calls and turn_calls and min(task_calls) < min(turn_calls)


def test_cli_dispatch_names_the_task_by_its_key(monkeypatch):
    """T7 is the agent's own number; the key is what canopy's task tools take."""
    def transport(method, url, headers, data):
        if "/tasks" in url and method == "POST":
            return 200, json.dumps([{"key": "DIM-142", "ext_id": "T1"}])
        return _fake_transport([])(method, url, headers, data)
    _patch(monkeypatch, transport)
    args = ["agent", "dispatch", "--managed", "--slug", "hal", "--title", "Fix the cursor", "--prompt", "do it"]
    r = CliRunner().invoke(main, args)
    assert r.exit_code == 0, r.output
    assert "Task:   DIM-142 (T1 on hal's board)  Fix the cursor" in r.output
    assert json.loads(CliRunner().invoke(main, [*args, "--json-output"]).output)["task_key"] == "DIM-142"


def test_cli_dispatch_says_what_the_agent_already_has_open_on_the_same_thing(monkeypatch):
    """Two dispatches of one pull request never heard of each other."""
    other = {"turn_id": "11111111-2222-3333-4444-555555555555", "status": "running", "about": ["canopy#12"],
             "created_at": "2026-12-27T08:00:00Z", "canopy_session_id": "99999999-2222-3333-4444-555555555555"}

    def transport(method, url, headers, data):
        status, body = _fake_transport([])(method, url, headers, data)
        if "/harness/turns/" in url and method == "POST":
            body = json.dumps({**json.loads(body), "also_open": [other]})
        return status, body
    _patch(monkeypatch, transport)
    args = ["agent", "dispatch", "--managed", "--slug", "hal", "--title", "x", "--prompt", "Fix canopy#12"]
    r = CliRunner().invoke(main, args)
    assert r.exit_code == 0, r.output
    assert "canopy#12: turn 11111111" in r.output and f"canopy agent reply {other['canopy_session_id']}" in r.output
    assert json.loads(CliRunner().invoke(main, [*args, "--json-output"]).output)["also_open"] == [other]


def test_cli_dispatch_sends_the_agent_to_the_card_canopy_web_numbered(monkeypatch):
    calls = []

    def transport(method, url, headers, data):
        if "/tasks" in url and method == "POST":
            calls.append(json.loads(data)[0])
            return 201, json.dumps([{"ext_id": "T58"}])
        return _fake_transport([])(method, url, headers, data)
    _patch(monkeypatch, transport)
    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "hal", "--title", "x",
                                  "--prompt", "do it", "--json-output"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.output)["task_ext_id"] == "T58"
    assert "ext_id" not in calls[0]


def test_cli_no_task_skips_the_board_write(monkeypatch):
    calls = []
    monkeypatch.setattr("orchestrator.canopy_web.resolve_base_url", lambda b=None: "https://x")
    monkeypatch.setattr("orchestrator.canopy_web.resolve_token", lambda t=None: "tok")
    monkeypatch.setattr("orchestrator.canopy_web.urllib_transport", _fake_transport(calls))

    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "hal",
                                  "--prompt", "just go", "--no-task", "--json-output"])
    assert r.exit_code == 0, r.output
    assert not [c for c in calls if "/tasks" in c[1] and c[0] == "POST"]
    assert json.loads(r.output)["task_ext_id"] is None


def test_cli_requires_a_title_when_creating_a_task(monkeypatch):
    monkeypatch.setattr("orchestrator.canopy_web.resolve_base_url", lambda b=None: "https://x")
    monkeypatch.setattr("orchestrator.canopy_web.resolve_token", lambda t=None: "tok")
    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "hal", "--prompt", "x"])
    assert r.exit_code != 0
    assert "--title" in r.output


def test_cli_human_output_says_launched_and_how_to_check(monkeypatch):
    """The whole point of 'launched (unverified)' is that the reader needs a next step."""
    calls = []
    monkeypatch.setattr("orchestrator.canopy_web.resolve_base_url", lambda b=None: "https://x")
    monkeypatch.setattr("orchestrator.canopy_web.resolve_token", lambda t=None: "tok")
    monkeypatch.setattr("orchestrator.canopy_web.urllib_transport", _fake_transport(calls))

    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "hal",
                                  "--title", "T", "--prompt", "p"])
    assert r.exit_code == 0, r.output
    assert "launched" in r.output.lower()
    assert "canopy agent turns" in r.output, "must name the verification command"


def test_cli_turns_lists_recent_turns(monkeypatch):
    def transport(method, url, headers, data):
        return 200, json.dumps([{"id": "t1", "agent_slug": "hal", "status": "done",
                                 "created_at": "2026-07-28T13:00:00Z",
                                 "result_note": "created session 'hal-api-x'",
                                 "prompt": "fix the cursor"}])
    monkeypatch.setattr("orchestrator.canopy_web.resolve_base_url", lambda b=None: "https://x")
    monkeypatch.setattr("orchestrator.canopy_web.resolve_token", lambda t=None: "tok")
    monkeypatch.setattr("orchestrator.canopy_web.urllib_transport", transport)

    r = CliRunner().invoke(main, ["agent", "turns", "--slug", "hal"])
    assert r.exit_code == 0, r.output
    assert "t1" in r.output and "launched" in r.output.lower()


def test_a_claimed_or_running_turn_does_not_report_it_was_never_spawned():
    """`queued`, `claimed` and `running` share the pending bucket — none has finished
    spawning, so none may claim LAUNCHED. But they are not the same claim to a human:
    rendering `running` as "the runner has not spawned it yet" states the exact
    falsehood `canopy project turns` exists to disprove."""
    from orchestrator.agent_dispatch import summarize_turn

    unclaimed = summarize_turn({"id": "t", "status": "queued"})
    assert unclaimed["state"] == "queued"
    assert "no runner has claimed it yet" in unclaimed["headline"]

    for status in ("claimed", "running"):
        s = summarize_turn({"id": "t", "status": status})
        assert s["state"] == "queued", "still pending — must not be promoted to launched"
        assert "has not spawned" not in s["headline"], (
            f"{status} reported as never-spawned: {s['headline']!r}")
        assert "executing" in s["headline"]


# --- a dispatched prompt must SAY it was dispatched ---------------------
#
# The runner hands the prompt to Claude Code as input, so the transcript records it as
# typed by a human — truthfully, from the harness's point of view. This layer is the only
# one that knows better, so it is the only one that can say so.

def test_build_turn_payload_stamps_the_dispatch_marker():
    from orchestrator.agent_dispatch import DISPATCH_MARKER, build_turn_payload

    payload = build_turn_payload("hal", prompt="do the thing", ownership="managed", idempotency_key="k")
    assert payload["prompt"].startswith("do the thing")
    assert payload["prompt"].endswith(DISPATCH_MARKER)


def test_build_turn_payload_still_omits_an_absent_prompt():
    """An absent prompt means "drain your board" — stamping must not invent one."""
    from orchestrator.agent_dispatch import build_turn_payload

    assert "prompt" not in build_turn_payload("hal", prompt="", ownership="managed", idempotency_key="k")
    assert "prompt" not in build_turn_payload("hal", prompt="   ", ownership="managed", idempotency_key="k")


def test_dispatched_prompt_names_the_receivers_own_card():
    """The card `agent dispatch` filed must be named IN the prompt, or the session never closes it."""
    from orchestrator.agent_dispatch import DISPATCH_MARKER

    p = build_turn_payload("hal", prompt="review the repo", ownership="managed", idempotency_key="k",
                           task_ext_id="T179", sender="otto")["prompt"]
    assert "Your board card for this work is T179 on hal's board" in p
    assert "canopy agent set --slug hal --task-id T179 --status done" in p
    assert p.startswith("review the repo")          # the ask still comes first
    assert DISPATCH_MARKER in p and p.count(DISPATCH_MARKER) == 1
    assert "<!-- canopy:dispatched-by=otto -->" in p


def test_no_card_line_without_a_card():
    p = build_turn_payload("hal", prompt="x", ownership="managed", idempotency_key="k", sender="otto")["prompt"]
    assert "Your board card" not in p


def test_stamp_dispatched_is_idempotent():
    """A prompt built by one helper and passed through another must not collect two."""
    from orchestrator.agent_dispatch import DISPATCH_MARKER, stamp_dispatched

    once = stamp_dispatched("brief")
    assert stamp_dispatched(once) == once
    assert once.count(DISPATCH_MARKER) == 1


def test_project_dispatch_payload_stamps_too():
    from orchestrator.agent_dispatch import DISPATCH_MARKER
    from orchestrator.project_dispatch import build_project_turn_payload

    payload = build_project_turn_payload("canopy", prompt="fix it", ownership="managed", idempotency_key="k")
    assert payload["prompt"].endswith(DISPATCH_MARKER)


# --- dispatcher lineage: origin_ref.dispatched_by ---------------------------
# The provenance line and the `canopy:dispatched-by=` marker both live inside the
# PROMPT, so the sender is legible to the receiving agent and invisible to anything
# querying the queue. "Which turns did I dispatch?" had no answer.

def test_origin_ref_records_who_dispatched():
    p = build_turn_payload("hal", prompt="fix the thing", ownership="managed", idempotency_key="k1",
                           sender="ada")
    assert p["origin_ref"]["dispatched_by"] == "ada"


def test_a_board_drain_carries_lineage_even_with_no_prompt():
    """The prompt-less drain has NO marker at all — it is the case with the least
    provenance, so it is exactly the one that must carry the field."""
    p = build_turn_payload("echo", prompt="", ownership="managed", idempotency_key="k2", sender="ada")
    assert "prompt" not in p
    assert p["origin_ref"]["dispatched_by"] == "ada"


def test_lineage_is_the_sender_not_the_target():
    """thread_key encodes the TARGET, which is why it cannot answer this question:
    two agents dispatching to the same target produce the same-shaped key."""
    p = build_turn_payload("ace", prompt="x", ownership="managed", idempotency_key="dispatch-ace-abc",
                           sender="hal")
    assert p["origin_ref"]["dispatched_by"] == "hal"
    assert "ace" in p["origin_ref"]["thread_key"]


def test_lineage_is_omitted_rather_than_blank_when_unknown():
    """An empty slug must not write dispatched_by:'' — a reader filtering on the key
    would then match a turn whose sender is genuinely unknown."""
    p = build_turn_payload("hal", prompt="x", ownership="managed", idempotency_key="k3", sender="")
    assert "dispatched_by" not in p["origin_ref"]


def test_the_prompt_marker_and_the_field_agree():
    p = build_turn_payload("hal", prompt="do it", ownership="managed", idempotency_key="k4", sender="ada")
    assert dispatched_by(p["prompt"]) == p["origin_ref"]["dispatched_by"] == "ada"


# --- --runner: pin the turn to one box ---------------------------------------
#
# Server semantics these mirror (canopy-web apps/harness/services.py::claim_next_turn):
# only the pinned runner may claim; the online guard sits ABOVE pin matching, so a
# paused/stale runner leaves the turn QUEUED; a pin bypasses target matching, so the
# server would hand an agent turn to a box that never declared that agent.

from orchestrator.agent_dispatch import PinVerdict, check_runner_pin, resolve_runner  # noqa: E402

OK = PinVerdict(answered=True)

JJ_ID = "cb9d5262-52da-4d4d-a294-c59c47cd3e15"
HAL_ID = "7421b48c-2516-4cfe-8cf8-53d3b43332e9"
FLEET = ["ace", "ada", "echo", "eva", "hal"]


def _runner(name, rid, *, status="online", paused=False, agents=FLEET, ready=True,
            paused_note="", ready_note=""):
    caps = {"projects": []}
    if agents is not None:
        caps["agents"] = agents
    return {"id": rid, "name": name, "status": status, "paused": paused,
            "paused_note": paused_note, "ready": ready, "ready_note": ready_note,
            "capabilities": caps}


RUNNERS = [
    _runner("jj-mbp-cdp", JJ_ID),
    _runner("haldimagi-mbp-cdp", HAL_ID),
    _runner("cloud-ec2-1", "117ee3fb-979c-41d3-988f-58420bc422f3", agents=None),
]


def test_resolve_runner_by_name_or_uuid():
    assert resolve_runner(RUNNERS, "jj-mbp-cdp")["id"] == JJ_ID
    assert resolve_runner(RUNNERS, JJ_ID)["name"] == "jj-mbp-cdp"
    assert resolve_runner(RUNNERS, JJ_ID.upper())["name"] == "jj-mbp-cdp"


def test_resolve_runner_unknown_lists_what_is_visible():
    with pytest.raises(DispatchError) as e:
        resolve_runner(RUNNERS, "jj-mbp")  # a prefix is NOT a match — wrong box is the failure
    msg = str(e.value)
    assert "no runner named 'jj-mbp'" in msg
    for r in RUNNERS:
        assert r["name"] in msg


def test_resolve_runner_ambiguous_name_demands_the_id():
    dupes = RUNNERS + [_runner("jj-mbp-cdp", "00000000-0000-0000-0000-000000000001")]
    with pytest.raises(DispatchError) as e:
        resolve_runner(dupes, "jj-mbp-cdp")
    assert "matches 2 runners" in str(e.value) and JJ_ID in str(e.value)


def test_pin_to_online_runner_the_server_clears_is_clean():
    assert check_runner_pin(_runner("jj-mbp-cdp", JJ_ID), "eva", OK) == ([], [], [])


def test_pin_refusal_is_the_servers_reason_verbatim():
    reason = ("jj-mbp-cdp's owner is not an admin of eva: the agent's owner or an owner of "
              "'dimagi' makes them one")
    problems, _, _ = check_runner_pin(_runner("jj-mbp-cdp", JJ_ID), "eva",
                                      PinVerdict(answered=True, cannot_run=reason))
    assert problems == [reason]


def test_the_boxs_self_declared_agent_list_decides_nothing():
    # A box declaring only hal, or nothing, is not refused when canopy-web clears it.
    assert check_runner_pin(_runner("x", "1", agents=["hal"]), "eva", OK) == ([], [], [])
    assert check_runner_pin(RUNNERS[2], "eva", OK) == ([], [], [])


@pytest.mark.parametrize("verdict", [None, PinVerdict(answered=False, error="HTTP 503")])
def test_no_server_answer_warns_and_never_refuses(verdict):
    problems, not_ready, warnings = check_runner_pin(_runner("x", "1", agents=["hal"]), "eva",
                                                     verdict)
    assert problems == [] and not_ready == []
    assert len(warnings) == 1 and "could not check with canopy-web" in warnings[0]
    assert "dispatching anyway" in warnings[0]
    assert "capabilities.agents" not in warnings[0]
    if verdict is not None:
        assert "HTTP 503" in warnings[0]


def test_pin_refuses_a_retired_runner():
    problems, not_ready, _ = check_runner_pin(_runner("x", "1", status="retired"), "eva", OK)
    assert any("retired" in p for p in problems)
    assert not_ready == [], "retired is permanent, never 'wait for it'"


@pytest.mark.parametrize("status,paused", [("paused", True), ("stale", False),
                                           ("disconnected", False), ("degraded", False)])
def test_a_runner_that_is_not_online_would_leave_the_turn_queued(status, paused):
    problems, not_ready, _ = check_runner_pin(
        _runner("jj-mbp-cdp", JJ_ID, status=status, paused=paused, paused_note="token cap"),
        "eva", OK)
    assert problems == []
    assert not_ready and "stays QUEUED" in not_ready[0]
    if paused:
        assert "canopy runner unpause jj-mbp-cdp" in not_ready[0]
        assert "token cap" in not_ready[0]


def test_online_but_not_ready_is_a_warning_not_a_hold():
    _, not_ready, warnings = check_runner_pin(
        _runner("x", "1", ready=False, ready_note="emdash CDP unreachable"), "eva", OK)
    assert not_ready == []
    assert warnings and "CDP unreachable" in warnings[0]


def test_payload_carries_runner_id_only_when_pinned():
    unpinned = build_turn_payload("eva", prompt="p", ownership="managed", idempotency_key="k")
    assert "runner_id" not in unpinned
    pinned = build_turn_payload("eva", prompt="p", ownership="managed", idempotency_key="k", runner_id=JJ_ID)
    assert pinned["runner_id"] == JJ_ID
    # everything else identical — the pin changes WHERE, not what
    assert {k: v for k, v in pinned.items() if k != "runner_id"} == unpinned


def test_a_pinned_key_never_dedupes_onto_an_unpinned_one():
    base = derive_idempotency_key("eva", "Copy allowlist", "2026-09-28")
    assert derive_idempotency_key("eva", "Copy allowlist", "2026-09-28", runner_id="") == base
    on_jj = derive_idempotency_key("eva", "Copy allowlist", "2026-09-28", runner_id=JJ_ID)
    on_hal = derive_idempotency_key("eva", "Copy allowlist", "2026-09-28", runner_id=HAL_ID)
    assert len({base, on_jj, on_hal}) == 3
    assert derive_idempotency_key("eva", "Copy allowlist", "2026-09-28",
                                  runner_id=JJ_ID.upper()) == on_jj


def _pin_transport(calls, runners=RUNNERS):
    inner = _fake_transport(calls, turn_status="queued")

    def transport(method, url, headers, data):
        if method == "GET" and "/harness/runners/" in url:
            calls.append((method, url, None))
            return 200, json.dumps(runners)
        return inner(method, url, headers, data)
    return transport


def _patch(monkeypatch, transport):
    monkeypatch.setattr("orchestrator.canopy_web.resolve_base_url", lambda b=None: "https://x")
    monkeypatch.setattr("orchestrator.canopy_web.resolve_token", lambda t=None: "tok")
    monkeypatch.setattr("orchestrator.canopy_web.urllib_transport", transport)


def test_cli_runner_by_name_pins_the_turn_by_uuid(monkeypatch):
    calls = []
    _patch(monkeypatch, _pin_transport(calls))
    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "eva", "--title", "Copy allowlist",
                                  "--prompt", "read ~/.eva/allowlist.txt", "--runner", "jj-mbp-cdp",
                                  "--json-output"])
    assert r.exit_code == 0, r.output
    out = json.loads(r.output)
    assert out["runner"]["id"] == JJ_ID and out["runner"]["warnings"] == []
    posts = [c for c in calls if c[0] == "POST" and "/harness/turns/" in c[1]]
    assert len(posts) == 1
    body = posts[0][2]
    assert body["runner_id"] == JJ_ID
    # stamp + thread_key kept; key folds the runner in
    assert "canopy:dispatched-prompt" in body["prompt"]
    assert body["origin_ref"]["thread_key"] == body["idempotency_key"] == out["idempotency_key"]
    day = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    assert out["idempotency_key"] == derive_idempotency_key(
        "eva", "Copy allowlist", day, runner_id=JJ_ID)
    assert out["idempotency_key"] != derive_idempotency_key("eva", "Copy allowlist", day)


def test_cli_unknown_runner_fails_before_touching_the_board(monkeypatch):
    calls = []
    _patch(monkeypatch, _pin_transport(calls))
    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "eva", "--title", "T",
                                  "--prompt", "p", "--runner", "nope"])
    assert r.exit_code != 0
    assert "no runner named 'nope'" in r.output and "jj-mbp-cdp" in r.output
    assert not [c for c in calls if c[0] == "POST"], "a refused pin must write nothing"


CLOUD_ID = "117ee3fb-979c-41d3-988f-58420bc422f3"
NOT_SERVED = ("cloud-ec2-1 does not serve 'dimagi', eva's workspace: its owner must be an "
              "editor or above there")


def test_cli_refuses_a_runner_the_server_says_cannot_run_the_agent(monkeypatch):
    calls = []
    inner = _pin_transport(calls)

    def transport(method, url, headers, data):
        if method == "GET" and url.endswith("/api/agents/eva/default-order"):
            calls.append((method, url, None))
            return 200, json.dumps({"own": True, "runners": [
                {"runner_id": CLOUD_ID, "runner_name": "cloud-ec2-1", "kind": "cloud", "rank": 0,
                 "online": True, "ready": True, "enabled": True, "cannot_run": NOT_SERVED}]})
        return inner(method, url, headers, data)
    _patch(monkeypatch, transport)
    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "eva", "--title", "T",
                                  "--prompt", "p", "--runner", "cloud-ec2-1",
                                  "--queue-if-not-ready"])
    assert r.exit_code != 0
    assert NOT_SERVED in r.output and "capabilities.agents" not in r.output
    assert not [c for c in calls if c[0] == "POST"]


def test_cli_dispatches_with_a_warning_when_the_server_cannot_be_asked(monkeypatch):
    calls = []
    inner = _pin_transport(calls)

    def transport(method, url, headers, data):
        if method == "GET" and ("/pinnable-runners" in url or "/default-order" in url):
            calls.append((method, url, None))
            return 503, json.dumps({"detail": "unavailable"})
        return inner(method, url, headers, data)
    _patch(monkeypatch, transport)
    # cloud-ec2-1 declares no agents, which is never a reason to refuse.
    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "eva", "--title", "T",
                                  "--prompt", "p", "--runner", "cloud-ec2-1", "--json-output"])
    assert r.exit_code == 0, r.output
    out = json.loads(r.output)
    assert any("could not check with canopy-web" in w for w in out["runner"]["warnings"])
    posts = [c for c in calls if c[0] == "POST" and "/harness/turns/" in c[1]]
    assert len(posts) == 1 and posts[0][2]["runner_id"] == CLOUD_ID


def test_cli_paused_runner_is_refused_without_the_escape(monkeypatch):
    calls = []
    paused = [_runner("jj-mbp-cdp", JJ_ID, status="paused", paused=True)]
    _patch(monkeypatch, _pin_transport(calls, paused))
    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "eva", "--title", "T",
                                  "--prompt", "p", "--runner", "jj-mbp-cdp"])
    assert r.exit_code != 0
    assert "stays QUEUED" in r.output and "--queue-if-not-ready" in r.output
    assert not [c for c in calls if c[0] == "POST"]


def test_cli_paused_runner_with_the_escape_enqueues_and_says_so(monkeypatch):
    calls = []
    paused = [_runner("jj-mbp-cdp", JJ_ID, status="paused", paused=True)]
    _patch(monkeypatch, _pin_transport(calls, paused))
    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "eva", "--title", "T",
                                  "--prompt", "p", "--runner", "jj-mbp-cdp",
                                  "--queue-if-not-ready"])
    assert r.exit_code == 0, r.output
    assert "warning:" in r.output and "stays QUEUED" in r.output
    assert "Runner: jj-mbp-cdp" in r.output
    posts = [c for c in calls if c[0] == "POST" and "/harness/turns/" in c[1]]
    assert posts and posts[0][2]["runner_id"] == JJ_ID


def test_cli_queue_if_not_ready_needs_a_runner(monkeypatch):
    _patch(monkeypatch, _pin_transport([]))
    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "eva", "--no-task",
                                  "--prompt", "p", "--queue-if-not-ready"])
    assert r.exit_code != 0 and "only applies with --runner" in r.output


def test_cli_unpinned_dispatch_sends_no_runner_and_lists_no_runners(monkeypatch):
    calls = []
    _patch(monkeypatch, _pin_transport(calls))
    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "eva", "--no-task",
                                  "--prompt", "p", "--json-output"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.output)["runner"] is None
    assert not [c for c in calls if "/harness/runners/" in c[1]]
    posts = [c for c in calls if c[0] == "POST" and "/harness/turns/" in c[1]]
    assert "runner_id" not in posts[0][2]


# --- --mode: choose this turn's mode ------------------------------------------
#
# canopy-web's TurnIn.turn_mode is the top rung of its turn-mode ladder; `auto` is
# owner/admin-only server-side. The CLI passes it through, folds it into the key, and
# reports what the server RECORDED rather than what was asked.

def _mode_transport(calls, *, record=True, runners=RUNNERS):
    def transport(method, url, headers, data):
        body = json.loads(data) if data else None
        calls.append((method, url, body))
        if method == "GET" and "/harness/runners/" in url:
            return 200, json.dumps(runners)
        if "/harness/turns/" in url and method == "POST":
            out = {"id": "turn-9", "status": "queued", "result_note": ""}
            if record:
                out["requested_turn_mode"] = (body or {}).get("turn_mode") or ""
            return 201, json.dumps(out)
        if "/tasks" in url and method == "POST":  # canopy-web numbers a card sent without an ext_id
            return 201, json.dumps([{"ext_id": "T1", **t} for t in body])
        return 200, json.dumps([])
    return transport


def test_payload_carries_turn_mode_only_when_requested():
    plain = build_turn_payload("hal", prompt="p", ownership="managed", idempotency_key="k")
    assert "turn_mode" not in plain
    auto = build_turn_payload("hal", prompt="p", ownership="managed", idempotency_key="k", turn_mode="auto")
    assert auto["turn_mode"] == "auto"
    assert {k: v for k, v in auto.items() if k != "turn_mode"} == plain
    with pytest.raises(DispatchError):
        build_turn_payload("hal", prompt="p", ownership="managed", idempotency_key="k", turn_mode="yolo")


def test_payload_carries_acts_as_only_when_asked():
    plain = build_turn_payload("hal", prompt="p", ownership="managed", idempotency_key="k")
    assert "acts_as" not in plain
    capped = build_turn_payload("hal", prompt="p", ownership="managed", idempotency_key="k", acts_as="editor")
    assert capped["acts_as"] == "editor"
    assert {k: v for k, v in capped.items() if k != "acts_as"} == plain
    with pytest.raises(DispatchError):
        build_turn_payload("hal", prompt="p", ownership="managed", idempotency_key="k", acts_as="admin")


def test_a_moded_key_never_dedupes_onto_an_unmoded_one():
    base = derive_idempotency_key("hal", "Ping", "2026-10-04")
    assert derive_idempotency_key("hal", "Ping", "2026-10-04", mode="") == base
    auto = derive_idempotency_key("hal", "Ping", "2026-10-04", mode="auto")
    manual = derive_idempotency_key("hal", "Ping", "2026-10-04", mode="manual")
    assert len({base, auto, manual}) == 3


def test_cli_mode_and_runner_together(monkeypatch):
    calls = []
    _patch(monkeypatch, _mode_transport(calls))
    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "hal", "--no-task",
                                  "--prompt", "ping", "--mode", "manual",
                                  "--runner", "haldimagi-mbp-cdp"])
    assert r.exit_code == 0, r.output
    [post] = [c for c in calls if c[0] == "POST" and "/harness/turns/" in c[1]]
    assert post[2]["turn_mode"] == "manual" and post[2]["runner_id"] == HAL_ID
    assert "Runner: haldimagi-mbp-cdp" in r.output
    assert "Mode:   manual" in r.output
    assert "Turn:   turn-9" in r.output


def test_cli_mode_json_reports_what_the_server_recorded(monkeypatch):
    calls = []
    _patch(monkeypatch, _mode_transport(calls))
    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "hal", "--no-task",
                                  "--prompt", "ping", "--mode", "auto", "--json-output"])
    assert r.exit_code == 0, r.output
    out = json.loads(r.output)
    assert out["mode"] == {"requested": "auto", "recorded": "auto"}
    day = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    assert out["idempotency_key"] == derive_idempotency_key("hal", "", day, mode="auto",
                                                            prompt="ping")


def test_cli_mode_warns_when_an_older_server_drops_it(monkeypatch):
    calls = []
    _patch(monkeypatch, _mode_transport(calls, record=False))
    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "hal", "--no-task",
                                  "--prompt", "ping", "--mode", "auto"])
    assert r.exit_code == 0, r.output
    assert "did not report recording it" in r.output


def test_cli_unmoded_dispatch_says_the_rules_decide(monkeypatch):
    calls = []
    _patch(monkeypatch, _mode_transport(calls))
    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "hal", "--no-task",
                                  "--prompt", "ping"])
    assert r.exit_code == 0, r.output
    [post] = [c for c in calls if c[0] == "POST" and "/harness/turns/" in c[1]]
    assert "turn_mode" not in post[2]
    assert "not requested" in r.output and "not pinned" in r.output


def test_cli_rejects_an_unknown_mode(monkeypatch):
    calls = []
    _patch(monkeypatch, _mode_transport(calls))
    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "hal", "--no-task",
                                  "--prompt", "ping", "--mode", "yolo"])
    assert r.exit_code != 0
    assert not [c for c in calls if c[0] == "POST"]


def test_cli_surfaces_a_403_for_auto(monkeypatch):
    def transport(method, url, headers, data):
        if "/harness/turns/" in url and method == "POST":
            return 403, json.dumps({"detail": "turn_mode=auto is for hal's owner or admins"})
        return 200, json.dumps([])
    _patch(monkeypatch, transport)
    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "hal", "--no-task",
                                  "--prompt", "ping", "--mode", "auto"])
    assert r.exit_code != 0
    assert "owner or admins" in r.output or "403" in r.output


# --- a PERSON dispatching from their own Claude Code ------------------------
# A teammate's `canopy agent dispatch --slug ace` from outside any agent repo must not be
# stamped "Dispatched by another canopy agent" — that is false, and the receiving session
# would have to call who_is_asking to find out a human sent it.

def test_a_person_is_named_as_a_person_not_an_agent():
    p = build_turn_payload("ace", prompt="read-only test", ownership="managed", idempotency_key="k5",
                           sender="", person="someone@dimagi.com")
    assert "Sent by someone@dimagi.com" in p["prompt"]
    assert "not by a canopy agent" in p["prompt"]
    assert "NOT approval for any outbound action" in p["prompt"]
    assert p["origin_ref"]["dispatched_by_person"] == "someone@dimagi.com"
    assert "dispatched_by" not in p["origin_ref"]
    assert dispatched_by(p["prompt"]) == ""   # the agent-slug marker stays agents-only


def test_an_agent_sender_outranks_the_person_whose_token_it_uses():
    p = build_turn_payload("hal", prompt="x", ownership="managed", idempotency_key="k6",
                           sender="ada", person="jj@dimagi.com")
    assert "ada, a canopy agent" in p["prompt"]
    assert "jj@dimagi.com" not in p["prompt"]
    assert "dispatched_by_person" not in p["origin_ref"]


def test_cli_dispatch_from_outside_an_agent_repo_names_the_person(monkeypatch):
    """The outside-an-agent-repo path end to end: no agent repo underfoot, so the CLI reads /api/me/
    and the receiving agent is told a person sent it, by name."""
    calls = []
    inner = _fake_transport(calls)

    def transport(method, url, headers, data):
        if url.endswith("/api/me/"):
            calls.append((method, url, None))
            return 200, json.dumps({"email": "someone@dimagi.com"})
        return inner(method, url, headers, data)

    monkeypatch.setattr("orchestrator.canopy_web.resolve_base_url", lambda b=None: "https://x")
    monkeypatch.setattr("orchestrator.canopy_web.resolve_token", lambda t=None: "tok")
    monkeypatch.setattr("orchestrator.canopy_web.urllib_transport", transport)
    monkeypatch.setattr("orchestrator.agent_dispatch.local_agent_slug", lambda start=None: "")

    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "ace", "--no-task",
                                  "--prompt", "read-only test", "--json-output"])
    assert r.exit_code == 0, r.output
    post = [c for c in calls if c[0] == "POST" and "/harness/turns/" in c[1]][0][2]
    assert "Sent by someone@dimagi.com" in post["prompt"]
    assert post["origin_ref"]["dispatched_by_person"] == "someone@dimagi.com"


# --- acting on behalf of the person in the turn (canopy-web turn_asker) -------------

def _behalf_setup(monkeypatch, tmp_path, *, verified=True, kind="user"):
    seen = []

    def transport(method, url, headers, data):
        seen.append((method, url, dict(headers)))
        if "/harness/turns/" in url and method == "POST":
            return 201, json.dumps({"id": "t-9", "status": "queued", "origin_ref": {
                "on_behalf_of": {"email": "jj@dimagi.com", "decided": ["pin eva's turn to cloud-ec2-2"]}}})
        if "/tasks" in url and method == "POST":  # canopy-web numbers a card sent without an ext_id
            return 201, json.dumps([{"ext_id": "T1", **t} for t in json.loads(data)])
        return 200, json.dumps([])

    monkeypatch.setattr("orchestrator.canopy_web.resolve_base_url", lambda b=None: "https://x")
    monkeypatch.setattr("orchestrator.canopy_web.resolve_token", lambda t=None: "tok")
    monkeypatch.setattr("orchestrator.canopy_web.urllib_transport", transport)
    monkeypatch.setattr("orchestrator.provenance.CALLER_ROOT", tmp_path)
    monkeypatch.setenv("CANOPY_TURN_ID", "11111111-2222-3333-4444-555555555555")
    (tmp_path / "11111111-2222-3333-4444-555555555555.json").write_text(json.dumps({
        "verified": verified, "who": {"kind": kind, "user": {"email": "jj@dimagi.com"}}}))
    return seen


def test_on_behalf_of_caller_names_the_turns_verified_asker_and_reports_what_was_recorded(
        monkeypatch, tmp_path):
    seen = _behalf_setup(monkeypatch, tmp_path)
    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "eva", "--no-task", "--prompt", "go",
                                  "--on-behalf-of", "caller", "--json-output"])
    assert r.exit_code == 0, r.output
    post = [h for m, u, h in seen if m == "POST" and "/harness/turns/" in u][0]
    assert post["X-Canopy-On-Behalf-Of"] == "jj@dimagi.com"
    assert json.loads(r.output)["on_behalf_of"]["decided"] == ["pin eva's turn to cloud-ec2-2"]


def test_without_the_flag_the_agent_acts_for_itself(monkeypatch, tmp_path):
    seen = _behalf_setup(monkeypatch, tmp_path)
    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "eva", "--no-task", "--prompt", "go",
                                  "--json-output"])
    assert r.exit_code == 0, r.output
    assert all("X-Canopy-On-Behalf-Of" not in h for _, _, h in seen)
    assert json.loads(r.output)["on_behalf_of"] is None


@pytest.mark.parametrize("verified,kind", [(False, "user"), (True, "agent")])
def test_caller_with_no_verified_person_is_refused_before_anything_is_sent(
        monkeypatch, tmp_path, verified, kind):
    seen = _behalf_setup(monkeypatch, tmp_path, verified=verified, kind=kind)
    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "eva", "--title", "x", "--prompt", "go",
                                  "--on-behalf-of", "caller"])
    assert r.exit_code != 0 and "no verified person" in r.output
    assert not [s for s in seen if s[0] == "POST"]  # no board card, no turn


# --- dispatch is for unattended work; local use is how a person works with an agent -------
# People must be told `canopy agent use` exists, or they ask questions as one-shot dispatches.

from orchestrator import agent_dispatch as AD  # noqa: E402

_NOTE_ENV = ("CANOPY_TURN_ID", "CANOPY_AGENT", "CANOPY_AGENT_SLUG")


def _as_person(monkeypatch, tmp_path):
    for var in _NOTE_ENV:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(tmp_path)  # no agent repo underfoot
    monkeypatch.setattr("orchestrator.canopy_web._dispatched_agent_slug", lambda: "")


def _web(licences=(), via=None, fail=()):
    calls = []

    def call(method, path, body=None, **kw):
        calls.append(path)
        if any(f in path for f in fail):
            raise RuntimeError("boom")
        if path == "/api/me/":
            return {"id": 7, "email": "member@dimagi.com"}
        if path.endswith("/licenses"):
            return list(licences)
        if path.endswith("/credentials/access"):
            return {"via": via}
        raise AssertionError(path)
    call.calls = calls
    return call


def test_local_use_note_names_canopy_agent_use_and_unattended():
    note = AD.local_use_note("ace")
    assert "canopy agent use ace" in note and "unattended" in note and "\n" not in note


def test_local_use_note_for_a_person_without_a_licence(monkeypatch, tmp_path):
    _as_person(monkeypatch, tmp_path)
    assert AD.local_use_note_for("ace", _web()) == AD.local_use_note("ace")


def test_local_use_note_silent_with_an_active_licence(monkeypatch, tmp_path):
    _as_person(monkeypatch, tmp_path)
    lic = [{"user_id": 7, "email": "member@dimagi.com", "status": "active"}]
    assert AD.local_use_note_for("ace", _web(licences=lic)) == ""
    # a requested (not yet approved) or revoked licence is not local use
    for st in ("requested", "revoked"):
        assert AD.local_use_note_for("ace", _web(licences=[{**lic[0], "status": st}]))


def test_local_use_note_silent_for_an_admin(monkeypatch, tmp_path):
    _as_person(monkeypatch, tmp_path)
    assert AD.local_use_note_for("ace", _web(via="admin")) == ""


def test_local_use_note_never_raises_when_canopy_web_fails(monkeypatch, tmp_path):
    _as_person(monkeypatch, tmp_path)
    web = _web(fail=("/api/me/", "/licenses", "/access"))
    assert AD.local_use_note_for("ace", web) == AD.local_use_note("ace")


@pytest.mark.parametrize("var", ["CANOPY_TURN_ID", "CANOPY_AGENT"])
def test_local_use_note_silent_inside_an_agents_turn(monkeypatch, tmp_path, var):
    """Agents dispatching to each other is what dispatch is for: no note, no extra calls."""
    _as_person(monkeypatch, tmp_path)
    monkeypatch.setenv(var, "hal" if var == "CANOPY_AGENT" else "turn-1")
    web = _web()
    assert AD.local_use_note_for("ace", web) == "" and web.calls == []


def test_local_use_note_silent_in_an_agent_repo(monkeypatch, tmp_path):
    _as_person(monkeypatch, tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "gating.json").write_text(json.dumps({"slug": "hal"}))
    assert AD.local_use_note_for("ace", _web()) == ""


def test_cli_dispatch_prints_the_local_use_note_on_stderr_only(monkeypatch):
    calls = []
    monkeypatch.setattr("orchestrator.canopy_web.resolve_base_url", lambda b=None: "https://x")
    monkeypatch.setattr("orchestrator.canopy_web.resolve_token", lambda t=None: "tok")
    monkeypatch.setattr("orchestrator.canopy_web.urllib_transport", _fake_transport(calls))
    monkeypatch.setattr("orchestrator.agent_dispatch.local_use_note_for",
                        lambda slug, call: AD.local_use_note(slug))
    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "ace", "--no-task",
                                  "--prompt", "q", "--json-output"])
    assert r.exit_code == 0, r.output
    json.loads(r.stdout)  # stdout stays pure JSON
    assert "canopy agent use ace" in r.stderr and "unattended" in r.stderr


def test_cli_dispatch_still_dispatches_when_the_note_check_blows_up(monkeypatch):
    calls = []
    monkeypatch.setattr("orchestrator.canopy_web.resolve_base_url", lambda b=None: "https://x")
    monkeypatch.setattr("orchestrator.canopy_web.resolve_token", lambda t=None: "tok")
    monkeypatch.setattr("orchestrator.canopy_web.urllib_transport", _fake_transport(calls))

    def boom(slug, call):
        raise RuntimeError("x")
    monkeypatch.setattr("orchestrator.agent_dispatch.local_use_note_for", boom)
    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "ace", "--no-task", "--prompt", "q"])
    assert r.exit_code == 0, r.output
    assert [c for c in calls if c[0] == "POST" and "/harness/turns/" in c[1]]


def test_dispatch_help_points_people_to_local_use_and_reply():
    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--help"])
    text = " ".join(r.output.split())
    assert "UNATTENDED" in text and "canopy agent use <slug>" in text
    assert "canopy agent reply" in text


# --- canopy agent reply: a follow-up reaches the session it follows ------------------------

SID = "1b4e28ba-2fa1-11d2-883f-0016d3cca427"


@pytest.mark.parametrize("ref", [SID, SID.upper(), f"https://canopy.dimagi.com/w/connect/chat/{SID}"])
def test_session_send_path_takes_an_id_or_a_link(ref):
    assert AD.session_send_path(ref) == f"/api/canopy-sessions/{SID}/send"


@pytest.mark.parametrize("ref", ["", "ace-main", "turn-123"])
def test_session_send_path_refuses_anything_else(ref):
    with pytest.raises(DispatchError):
        AD.session_send_path(ref)


def test_cli_reply_sends_into_the_existing_session(monkeypatch):
    calls = []

    def transport(method, url, headers, data):
        calls.append((method, url, json.loads(data) if data else None))
        return 200, json.dumps({"turn_id": "turn-9", "message": {"id": "m1"}})
    monkeypatch.setattr("orchestrator.canopy_web.resolve_base_url", lambda b=None: "https://x")
    monkeypatch.setattr("orchestrator.canopy_web.resolve_token", lambda t=None: "tok")
    monkeypatch.setattr("orchestrator.canopy_web.urllib_transport", transport)
    r = CliRunner().invoke(main, ["agent", "reply", f"https://x/w/connect/chat/{SID}",
                                  "--prompt", "and the rest?", "--json-output"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.output) == {"session": SID, "turn_id": "turn-9", "message_id": "m1"}
    assert calls == [("POST", f"https://x/api/canopy-sessions/{SID}/send", {"text": "and the rest?"})]
    # never a new turn: a reply must not touch the harness turn queue or the board
    assert not [c for c in calls if "/harness/turns/" in c[1] or "/tasks" in c[1]]


def test_cli_reply_marks_a_message_the_running_turn_needs(monkeypatch):
    calls = _reply_world(monkeypatch, {"id": TID, "status": "running", "agent_slug": "ace", "canopy_session_id": SID},
                         note="Queued: it waits for the running turn.")
    r = CliRunner().invoke(main, ["agent", "reply", TID, "--prompt", "hold the merge", "--before-turn-ends"])
    assert r.exit_code == 0, r.output
    assert calls[-1][2] == {"text": "hold the merge", "before_turn_ends": True}
    assert "Queued: it waits for the running turn." in r.output, "the sender hears when it waits all the same"


def test_cli_reply_needs_a_prompt_and_a_real_session(monkeypatch):
    monkeypatch.setattr("orchestrator.canopy_web.resolve_token", lambda t=None: "tok")
    r = CliRunner().invoke(main, ["agent", "reply", SID])
    assert r.exit_code != 0 and "--prompt" in r.output
    r = CliRunner().invoke(main, ["agent", "reply", "not-a-session", "--prompt", "x"])
    assert r.exit_code != 0 and "not a canopy session id" in r.output


# --- reply by TURN id: dispatch prints only a turn id ---------------------

TID = "7f3523ba-0000-4000-8000-000000000001"


def _reply_world(monkeypatch, turn=None, turn_status=200, note=""):
    calls = []

    def transport(method, url, headers, data):
        calls.append((method, url, json.loads(data) if data else None))
        if method == "GET" and "/api/harness/turns/" in url:
            if turn_status != 200:
                return turn_status, json.dumps({"detail": "turn not found"})
            return 200, json.dumps(turn)
        return 200, json.dumps({"turn_id": "turn-9", "message": {"id": "m1"}, "note": note})
    monkeypatch.setattr("orchestrator.canopy_web.resolve_base_url", lambda b=None: "https://x")
    monkeypatch.setattr("orchestrator.canopy_web.resolve_token", lambda t=None: "tok")
    monkeypatch.setattr("orchestrator.canopy_web.urllib_transport", transport)
    return calls


def test_cli_reply_follows_a_turn_id_to_its_session(monkeypatch):
    calls = _reply_world(monkeypatch, {"id": TID, "status": "running", "agent_slug": "ace",
                                       "canopy_session_id": SID})
    r = CliRunner().invoke(main, ["agent", "reply", TID, "--prompt", "more", "--json-output"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.output)["session"] == SID
    assert calls[-1] == ("POST", f"https://x/api/canopy-sessions/{SID}/send", {"text": "more"})


def test_cli_reply_to_a_queued_turn_says_there_is_no_session_yet(monkeypatch):
    calls = _reply_world(monkeypatch, {"id": TID, "status": "queued", "agent_slug": "ace",
                                       "canopy_session_id": None})
    r = CliRunner().invoke(main, ["agent", "reply", TID, "--prompt", "more"])
    assert r.exit_code != 0
    text = " ".join(r.output.split())
    assert "no session yet" in text and "queued" in text and "canopy agent turns --slug ace" in text
    assert not [c for c in calls if c[0] == "POST"], "nothing may be sent anywhere"


def test_cli_reply_bare_session_id_still_works_when_it_is_no_turn(monkeypatch):
    calls = _reply_world(monkeypatch, turn_status=404)
    r = CliRunner().invoke(main, ["agent", "reply", SID, "--prompt", "more"])
    assert r.exit_code == 0, r.output
    assert calls[-1][1] == f"https://x/api/canopy-sessions/{SID}/send"


def test_cli_reply_on_an_older_canopy_web_names_the_gap(monkeypatch):
    calls = _reply_world(monkeypatch, {"id": TID, "status": "done", "agent_slug": "ace"})
    r = CliRunner().invoke(main, ["agent", "reply", TID, "--prompt", "more"])
    assert r.exit_code != 0
    assert "does not say which session" in " ".join(r.output.split())
    assert not [c for c in calls if c[0] == "POST"]


def test_cli_reply_with_a_link_never_probes_the_turn_api(monkeypatch):
    calls = _reply_world(monkeypatch, turn_status=500)
    r = CliRunner().invoke(main, ["agent", "reply", f"https://x/w/connect/chat/{SID}",
                                  "--prompt", "more"])
    assert r.exit_code == 0, r.output
    assert not [c for c in calls if "/harness/turns/" in c[1]]


def test_cli_dispatch_tells_how_to_follow_up_without_polling(monkeypatch):
    calls = []
    monkeypatch.setattr("orchestrator.canopy_web.resolve_base_url", lambda b=None: "https://x")
    monkeypatch.setattr("orchestrator.canopy_web.resolve_token", lambda t=None: "tok")
    monkeypatch.setattr("orchestrator.canopy_web.urllib_transport",
                        _fake_transport(calls, turn_status="queued"))
    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "hal", "--no-task", "--prompt", "p"])
    assert r.exit_code == 0, r.output
    assert "canopy agent reply turn-123" in r.output
    # One enqueue, and no re-reads of the turn waiting for its session.
    assert not [c for c in calls if c[0] == "GET" and "/harness/turns/" in c[1]]


def test_cli_dispatch_prints_the_session_link_when_the_server_has_one(monkeypatch):
    def transport(method, url, headers, data):
        if "/harness/turns/" in url and method == "POST":
            return 200, json.dumps({"id": "turn-123", "status": "running",
                                    "canopy_session_id": SID,
                                    "canopy_session_url": f"https://x/w/connect/chat/{SID}"})
        return 200, json.dumps([])
    monkeypatch.setattr("orchestrator.canopy_web.resolve_base_url", lambda b=None: "https://x")
    monkeypatch.setattr("orchestrator.canopy_web.resolve_token", lambda t=None: "tok")
    monkeypatch.setattr("orchestrator.canopy_web.urllib_transport", transport)
    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "hal", "--no-task", "--prompt", "p"])
    assert r.exit_code == 0, r.output
    assert f"Session: https://x/w/connect/chat/{SID}" in r.output
    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "hal", "--no-task", "--prompt", "p",
                                  "--json-output"])
    out = json.loads(r.output[:r.output.rindex("}") + 1])  # a stderr note may follow the JSON
    assert out["turn"]["canopy_session_id"] == SID


def test_cli_turns_shows_each_turns_session(monkeypatch):
    def transport(method, url, headers, data):
        return 200, json.dumps([{"id": "t1", "agent_slug": "hal", "status": "done",
                                 "created_at": "2026-07-28T13:00:00Z", "prompt": "x",
                                 "canopy_session_id": SID,
                                 "canopy_session_url": f"https://x/w/connect/chat/{SID}"},
                                {"id": "t2", "agent_slug": "hal", "status": "queued",
                                 "created_at": "2026-07-28T13:01:00Z", "prompt": "y",
                                 "canopy_session_id": None, "canopy_session_url": None}])
    monkeypatch.setattr("orchestrator.canopy_web.resolve_base_url", lambda b=None: "https://x")
    monkeypatch.setattr("orchestrator.canopy_web.resolve_token", lambda t=None: "tok")
    monkeypatch.setattr("orchestrator.canopy_web.urllib_transport", transport)
    r = CliRunner().invoke(main, ["agent", "turns", "--slug", "hal"])
    assert r.exit_code == 0, r.output
    assert f"session: https://x/w/connect/chat/{SID}" in r.output
    assert r.output.count("session: ") == 1
    r = CliRunner().invoke(main, ["agent", "turns", "--slug", "hal", "--json-output"])
    rows = json.loads(r.output)
    assert rows[0]["canopy_session_id"] == SID and rows[1]["canopy_session_id"] is None


# --- the card carries the brief's GitHub refs ----------------------------------

def test_github_links_in_picks_up_issue_and_pr_urls_once():
    from orchestrator.agent_dispatch import github_links_in

    brief = ("Fix https://github.com/dimagi-internal/canopy-web/issues/2092 — see also "
             "https://github.com/dimagi-internal/canopy-web/pull/2096 and again "
             "https://github.com/dimagi-internal/canopy-web/issues/2092. Shorthand #2100 "
             "and https://github.com/dimagi-internal/canopy-web/blob/main/x.py are not refs.")
    assert github_links_in(brief) == [
        {"label": "dimagi-internal/canopy-web#2092",
         "url": "https://github.com/dimagi-internal/canopy-web/issues/2092"},
        {"label": "dimagi-internal/canopy-web#2096",
         "url": "https://github.com/dimagi-internal/canopy-web/pull/2096"},
    ]


def test_github_links_in_skips_a_url_already_linked():
    from orchestrator.agent_dispatch import github_links_in

    url = "https://github.com/o/r/issues/7"
    assert github_links_in(f"do {url}", [{"label": "the issue", "url": url}]) == []


def test_cli_dispatch_card_links_the_briefs_issue_so_project_audit_can_see_it(monkeypatch):
    """A 'Fix <repo>#<n>' card must carry the issue as a link, not only in the notes,
    because check (f) reads links: otherwise the card sits in progress after the issue closes."""
    from orchestrator.project_audit import github_refs

    calls = []
    monkeypatch.setattr("orchestrator.canopy_web.resolve_base_url", lambda b=None: "https://x")
    monkeypatch.setattr("orchestrator.canopy_web.resolve_token", lambda t=None: "tok")
    monkeypatch.setattr("orchestrator.canopy_web.urllib_transport", _fake_transport(calls))

    r = CliRunner().invoke(main, [
        "agent", "dispatch", "--managed", "--slug", "hal", "--title", "Fix it",
        "--links", "spec|https://example.com/spec",
        "--prompt", "Ship https://github.com/dimagi-internal/canopy-web/issues/2092",
        "--json-output"])
    assert r.exit_code == 0, r.output
    created = [c[2] for c in calls if c[0] == "POST" and "/tasks" in c[1]]
    card = created[0][0]  # create_tasks posts a bare list
    assert card["links"][0] == {"label": "spec", "url": "https://example.com/spec"}
    assert github_refs(card) == ["dimagi-internal/canopy-web#2092"]


def test_a_queued_turn_says_why_it_is_waiting(monkeypatch):
    """canopy-web writes `waiting` events on a queued turn; `agent turns` shows
    the newest, instead of the bare 'no runner has claimed it yet'."""
    def transport(method, url, headers, data):
        if url.endswith("/events"):
            return 200, json.dumps({"events": [
                {"kind": "waiting", "payload": {"why": "older explanation"}},
                {"kind": "waiting", "payload": {"why": "jj-mbp-cdp is online but has not asked for work for 5h16m"}},
            ]})
        return 200, json.dumps([
            {"id": "q1", "agent_slug": "ace", "status": "queued", "created_at": "2026-10-30T06:02:00Z",
             "prompt": "do it"},
            {"id": "d1", "agent_slug": "ace", "status": "done", "created_at": "2026-10-30T05:00:00Z",
             "result_note": "created session 'x'", "prompt": "old"}])
    monkeypatch.setattr("orchestrator.canopy_web.resolve_base_url", lambda b=None: "https://x")
    monkeypatch.setattr("orchestrator.canopy_web.resolve_token", lambda t=None: "tok")
    monkeypatch.setattr("orchestrator.canopy_web.urllib_transport", transport)

    r = CliRunner().invoke(main, ["agent", "turns", "--slug", "ace"])
    assert r.exit_code == 0, r.output
    assert "why it is waiting: jj-mbp-cdp is online but has not asked for work for 5h16m" in r.output
    assert "older explanation" not in r.output
    # Only the QUEUED turn is asked about -- the finished one has nothing to wait for.
    assert r.output.count("why it is waiting") == 1
    j = CliRunner().invoke(main, ["agent", "turns", "--slug", "ace", "--json-output"])
    rows = json.loads(j.output)
    assert rows[0]["waiting_why"].startswith("jj-mbp-cdp is online") and rows[1]["waiting_why"] == ""


def test_a_turn_whose_events_cannot_be_read_is_listed_without_a_reason(monkeypatch):
    def transport(method, url, headers, data):
        if url.endswith("/events"):
            return 404, json.dumps({"detail": "not found"})  # someone else's private chat
        return 200, json.dumps([{"id": "q1", "agent_slug": "ace", "status": "queued",
                                 "created_at": "2026-10-30T06:02:00Z", "prompt": "x"}])
    monkeypatch.setattr("orchestrator.canopy_web.resolve_base_url", lambda b=None: "https://x")
    monkeypatch.setattr("orchestrator.canopy_web.resolve_token", lambda t=None: "tok")
    monkeypatch.setattr("orchestrator.canopy_web.urllib_transport", transport)
    r = CliRunner().invoke(main, ["agent", "turns", "--slug", "ace"])
    assert r.exit_code == 0 and "q1" in r.output and "why it is waiting" not in r.output


def test_reads_for_goes_in_the_body_only_when_named():
    assert "reads_for" not in build_turn_payload("trellis", prompt="x", ownership="managed", idempotency_key="k", sender="trellis")
    body = build_turn_payload("trellis", prompt="x", ownership="managed", idempotency_key="k", sender="trellis",
                              reads_for=" Lili@Dimagi.com ")
    assert body["reads_for"] == "lili@dimagi.com"
    # Never as a client's own stamp: canopy-web writes that, and drops a client's copy.
    assert "reads_for" not in body["origin_ref"]


# --- the pin check asks canopy-web, not the box's stale self-report -------------------------
# A box paired for one fleet declares only that fleet's agents, yet canopy-web routes and
# pins another workspace's agent to it; the server's pinnable list must let that pin through.

from orchestrator.agent_dispatch import pin_verdict  # noqa: E402


def _server(pinnable=None, order=None, fail=()):
    """A canopy-web `call` answering the two pin reads; a route in `fail` raises."""
    seen = []

    def call(method, path):
        seen.append((method, path))
        if any(path.endswith(f) for f in fail):
            raise RuntimeError(f"503 on {path}")
        if path.endswith("/pinnable-runners"):
            return pinnable if pinnable is not None else []
        if path.endswith("/default-order"):
            return {"own": True, "runners": order or []}
        raise AssertionError(path)
    call.seen = seen
    return call


def test_a_box_on_the_servers_pinnable_list_is_cleared():
    call = _server(pinnable=[{"runner_id": JJ_ID.upper(), "runner_name": "jj-mbp-cdp"}])
    assert pin_verdict("bailey", JJ_ID, call) == PinVerdict(answered=True)
    assert call.seen == [("GET", "/api/agents/bailey/pinnable-runners")]
    # and the box's stale self-report does not undo it
    assert check_runner_pin(_runner("jj-mbp-cdp", JJ_ID), "bailey",
                            pin_verdict("bailey", JJ_ID, call)) == ([], [], [])


def test_the_orders_cannot_run_is_the_verdict_verbatim():
    reason = "jj-mbp-cdp's owner is not an admin of bailey"
    call = _server(order=[{"runner_id": JJ_ID, "runner_name": "jj-mbp-cdp", "cannot_run": reason}])
    v = pin_verdict("bailey", JJ_ID, call)
    assert v == PinVerdict(answered=True, cannot_run=reason)
    assert ("GET", "/api/agents/bailey/default-order") in call.seen
    clear = _server(order=[{"runner_id": JJ_ID, "runner_name": "jj-mbp-cdp", "cannot_run": ""}])
    assert pin_verdict("bailey", JJ_ID, clear) == PinVerdict(answered=True)


def test_a_box_the_server_lists_nowhere_is_not_refused():
    # the pinnable list is chat-only and the order may not name the box: canopy-web
    # decides at dispatch, so the CLI neither refuses nor warns
    call = _server(pinnable=[{"runner_id": HAL_ID}], order=[{"runner_id": HAL_ID, "cannot_run": ""}])
    assert pin_verdict("bailey", JJ_ID, call) == PinVerdict(answered=True)


def test_one_read_failing_still_lets_the_other_answer():
    reason = "retired"
    call = _server(order=[{"runner_id": JJ_ID, "cannot_run": reason}], fail=("/pinnable-runners",))
    assert pin_verdict("bailey", JJ_ID, call).cannot_run == reason


def test_no_usable_answer_is_unanswered_never_a_refusal():
    v = pin_verdict("bailey", JJ_ID, _server(fail=("/pinnable-runners", "/default-order")))
    assert v.answered is False and "503" in v.error and v.cannot_run == ""
    # a reply in some other shape (e.g. a runner list) is not an answer, never "no box"
    v = pin_verdict("bailey", JJ_ID, lambda m, p: [{"id": JJ_ID}] if "pinnable" in p else {"x": 1})
    assert v.answered is False


def test_cli_pins_bailey_to_a_box_the_server_lists(monkeypatch):
    calls = []
    inner = _pin_transport(calls)

    def transport(method, url, headers, data):
        if method == "GET" and "/pinnable-runners" in url:
            calls.append((method, url, None))
            return 200, json.dumps([{"runner_id": JJ_ID, "runner_name": "jj-mbp-cdp",
                                     "kind": "emdash", "online": True, "ready": True, "rank": 0}])
        return inner(method, url, headers, data)
    _patch(monkeypatch, transport)
    r = CliRunner().invoke(main, ["agent", "dispatch", "--handoff", "--handoff-reason", "live",
                                  "--slug", "bailey", "--title", "Remix", "--prompt", "p",
                                  "--runner", "jj-mbp-cdp", "--json-output"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.output)["runner"]["id"] == JJ_ID


# ── --title names the session (titled_prompt) ─────────────────────────────────────────

def test_titled_prompt_puts_the_title_first():
    from orchestrator.agent_dispatch import titled_prompt
    out = titled_prompt("KC recipe v3: Niger", "This is one blind run of the recipe.\nMore.")
    assert out.splitlines()[0] == "# KC recipe v3: Niger"
    assert out.endswith("This is one blind run of the recipe.\nMore.")


def test_titled_prompt_leaves_an_already_titled_prompt_alone():
    from orchestrator.agent_dispatch import titled_prompt
    assert titled_prompt("Fix the build", "# Fix the build\n\nbody") == "# Fix the build\n\nbody"
    assert titled_prompt("Fix the build", "Fix the build\nbody") == "Fix the build\nbody"


def test_titled_prompt_without_title_or_prompt_is_unchanged():
    from orchestrator.agent_dispatch import titled_prompt
    assert titled_prompt("", "brief") == "brief"
    assert titled_prompt("A title", "") == ""   # a board drain sends no prompt


def test_managed_help_allows_outliving_the_turn_and_handoff_is_for_a_person():
    from click.testing import CliRunner
    from orchestrator.cli import main
    out = CliRunner().invoke(main, ["agent", "dispatch", "--help"]).output
    flat = " ".join(out.split())
    assert "before your turn ends" not in flat
    assert "still running when your turn ends stays managed" in flat
    assert "ONLY when a PERSON must act" in flat


def test_cli_dispatch_no_task_title_names_the_session(monkeypatch):
    """`--no-task --title X`: the brief opens with X, the line every runner titles from."""
    from orchestrator import agent_cli
    calls = []

    def fake_call(method, path, body=None, **kw):
        calls.append((method, path, body))
        return {"id": "t-1", "status": "queued", "ownership": "managed"}

    monkeypatch.setattr("orchestrator.canopy_web.call", fake_call)
    monkeypatch.setattr("orchestrator.agent_dispatch.local_agent_slug", lambda *a: "ace")
    from orchestrator.cli import main
    res = CliRunner().invoke(main, ["agent", "dispatch", "--slug", "ace", "--no-task",
                                    "--title", "Recipe v3: Niger", "--prompt", "do it",
                                    "--managed", "--json-output"])
    assert res.exit_code == 0, res.output
    posts = [c for c in calls if c[0] == "POST" and "/harness/turns/" in c[1]]
    assert posts[0][2]["prompt"].startswith("# Recipe v3: Niger\n\ndo it")


# --- reading one card, one turn -------------------------------------------------

def _reads(monkeypatch, answers):
    """canopy-web answering GETs from `answers` ({path: body}); anything else is a 404."""
    seen = []

    def transport(method, url, headers, body):
        path = url.removeprefix("https://x")
        seen.append(path)
        return (200, json.dumps(answers[path])) if path in answers else (404, "{}")
    monkeypatch.setattr("orchestrator.canopy_web.resolve_base_url", lambda b=None: "https://x")
    monkeypatch.setattr("orchestrator.canopy_web.resolve_token", lambda t=None: "tok")
    monkeypatch.setattr("orchestrator.canopy_web.urllib_transport", transport)
    return seen


@pytest.mark.parametrize("verb", ["task", "get"])
def test_one_task_is_read_by_key_or_by_number_without_the_board(monkeypatch, verb):
    seen = _reads(monkeypatch, {"/api/tasks/DIM-7/": {"key": "DIM-7"},
                                "/api/agents/hal/tasks/T191/": {"ext_id": "T191"}})
    r = CliRunner().invoke(main, ["agent", verb, "dim-7"])
    assert r.exit_code == 0 and json.loads(r.output) == {"key": "DIM-7"}, r.output
    r = CliRunner().invoke(main, ["agent", verb, "T191", "--slug", "hal", "--json"])
    assert r.exit_code == 0 and json.loads(r.output) == {"ext_id": "T191"}, r.output
    assert seen == ["/api/tasks/DIM-7/", "/api/agents/hal/tasks/T191/"]
    r = CliRunner().invoke(main, ["agent", verb, "T9", "--slug", "hal"])
    assert r.exit_code == 1 and "no task 'T9'" in r.output


def test_one_task_is_read_by_the_option_agent_set_uses(monkeypatch):
    _reads(monkeypatch, {"/api/tasks/DIM-7/": {"key": "DIM-7"}})
    r = CliRunner().invoke(main, ["agent", "task", "--task-id", "DIM-7"])
    assert r.exit_code == 0 and json.loads(r.output) == {"key": "DIM-7"}, r.output
    assert CliRunner().invoke(main, ["agent", "task"]).exit_code == 2
    assert CliRunner().invoke(main, ["agent", "task", "DIM-7", "--task-id", "DIM-8"]).exit_code == 2


def test_a_task_number_needs_to_know_whose_board(monkeypatch):
    monkeypatch.setattr("orchestrator.canopy_web.agent_context_slug", lambda *a: "")
    r = CliRunner().invoke(main, ["agent", "task", "T191"])
    assert r.exit_code == 2 and "--slug" in r.output


def test_one_turns_status_is_read_by_id(monkeypatch):
    tid = "3f2b8c1e-0000-4000-8000-000000000009"
    _reads(monkeypatch, {f"/api/harness/turns/{tid}": {
        "id": tid, "status": "done", "result_note": "created session 'hal-x'", "prompt": "fix it"}})
    r = CliRunner().invoke(main, ["agent", "turn-status", tid])
    assert r.exit_code == 0 and "launched" in r.output and "fix it" in r.output, r.output
    r = CliRunner().invoke(main, ["agent", "turn-status", tid, "--json"])
    assert json.loads(r.output)["state"] == "launched"
    assert CliRunner().invoke(main, ["agent", "turn-status", "T9"]).exit_code == 2


def test_approved_is_sent_as_the_scope_and_omitted_when_unset():
    from orchestrator.agent_dispatch import DispatchError, build_turn_payload
    p = build_turn_payload("hal", prompt="x", ownership="managed", idempotency_key="k",
                           approved="  build and\n deploy the labs fixes ")
    assert p["approved"] == "build and deploy the labs fixes"
    assert "approved" not in build_turn_payload("hal", prompt="x", ownership="managed", idempotency_key="k")
    with pytest.raises(DispatchError):
        build_turn_payload("hal", prompt="x", ownership="managed", idempotency_key="k", approved="y" * 301)


def test_dispatch_help_offers_approved():
    from click.testing import CliRunner
    from orchestrator.cli import main
    out = " ".join(CliRunner().invoke(main, ["agent", "dispatch", "--help"]).output.split())
    assert "--approved" in out and "NOT human approval" in out


def _dispatch_from_a_turn(monkeypatch, *flags, present=True, in_agent=True):
    calls = []
    _patch(monkeypatch, _mode_transport(calls))
    monkeypatch.setattr("orchestrator.act_as_cli.person_present", lambda: present)
    monkeypatch.setattr("orchestrator.agent_dispatch.in_agent_context", lambda *a: in_agent)
    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "hal", "--no-task",
                                  "--prompt", "ping", *flags])
    assert r.exit_code == 0, r.output
    return r.output


def test_a_dispatch_with_a_person_present_says_no_approval_was_carried(monkeypatch):
    out = _dispatch_from_a_turn(monkeypatch)
    assert "no approval carried" in out and "--approved" in out


@pytest.mark.parametrize("kw,flags", [
    ({}, ("--approved", "ship the fix")),
    ({}, ("--mode", "manual")),
    ({"present": False}, ()),
    ({"present": None}, ()),
    ({"in_agent": False}, ()),
])
def test_the_approval_note_stays_quiet_when_it_does_not_apply(monkeypatch, kw, flags):
    assert "no approval carried" not in _dispatch_from_a_turn(monkeypatch, *flags, **kw)


def test_dispatching_again_with_the_approval_is_a_new_turn():
    plain = derive_idempotency_key("hal", "Fix it", "2026-12-25")
    assert plain == derive_idempotency_key("hal", "Fix it", "2026-12-25", approved=" ")
    assert plain != derive_idempotency_key("hal", "Fix it", "2026-12-25", approved="ship it")


# --- a refused turn leaves no card -------------------------------------------------

def _dispatch_answering(monkeypatch, status, *args, patch_status=200):
    calls = []
    ok = _fake_transport(calls)

    def transport(method, url, headers, data):
        if "/harness/turns/" in url and method == "POST":
            calls.append((method, url, json.loads(data)))
            if status is None:
                raise RuntimeError("could not reach canopy-web: timed out")
            return status, json.dumps({"detail": "only an agent's own login may scope a turn to one person"})
        if method == "PATCH":
            calls.append((method, url, json.loads(data)))
            return patch_status, json.dumps({"detail": "x"})
        return ok(method, url, headers, data)
    monkeypatch.setattr("orchestrator.canopy_web.resolve_base_url", lambda b=None: "https://x")
    monkeypatch.setattr("orchestrator.canopy_web.resolve_token", lambda t=None: "tok")
    monkeypatch.setattr("orchestrator.canopy_web.urllib_transport", transport)
    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "hal", "--prompt", "do it", *args])
    return r, [c for c in calls if c[0] == "PATCH"]


@pytest.mark.parametrize("status", [403, 422, 409, 429])
def test_a_refused_turn_declines_the_card_it_made(monkeypatch, status):
    r, patches = _dispatch_answering(monkeypatch, status, "--title", "Fix it")
    assert r.exit_code != 0 and str(status) in r.output and "T1 was declined" in r.output
    [(_, url, body)] = patches
    assert url.endswith("/api/agents/hal/tasks/T1/")
    assert body["status"] == "declined" and body["next_action"] == "" and "refused" in body["review"]


@pytest.mark.parametrize("status", [500, 502, 408, None])
def test_a_turn_that_may_exist_keeps_its_card(monkeypatch, status):
    r, patches = _dispatch_answering(monkeypatch, status, "--title", "Fix it")
    assert r.exit_code != 0 and patches == []


def test_a_refused_turn_leaves_a_card_it_did_not_make_alone(monkeypatch):
    r, patches = _dispatch_answering(monkeypatch, 403, "--task", "T9")
    assert r.exit_code != 0 and patches == []
    r, patches = _dispatch_answering(monkeypatch, 403, "--no-task")
    assert r.exit_code != 0 and patches == []


def test_a_card_that_cannot_be_declined_is_named(monkeypatch):
    r, _ = _dispatch_answering(monkeypatch, 403, "--title", "Fix it", patch_status=500)
    assert r.exit_code != 0 and "card T1 is still open" in r.output


def test_a_brief_refused_here_leaves_no_card(monkeypatch):
    r, patches = _dispatch_answering(monkeypatch, 201, "--title", "Fix it", "--approved", "x" * 301)
    assert r.exit_code != 0 and "max 300" in r.output and patches == []


def test_what_is_refused_here_after_the_card_declines_it(monkeypatch):
    def refuse(*_a, **_k):
        raise DispatchError("not this turn")
    monkeypatch.setattr("orchestrator.agent_dispatch.build_turn_payload", refuse)
    r, patches = _dispatch_answering(monkeypatch, 201, "--title", "Fix it")
    assert r.exit_code != 0 and "not this turn" in r.output and "T1 was declined" in r.output and len(patches) == 1


# --- which card the work is on is said, not guessed --------------------------------

def _board(monkeypatch, cards, turns=()):
    """A canopy-web whose board has `cards` ({name: status}) and whose turns are `turns`. Returns what was POSTed."""
    calls = []
    ok = _fake_transport(calls)

    def transport(method, url, headers, data):
        if method == "GET" and "/tasks/" in url:
            name = url.rstrip("/").rsplit("/", 1)[1]
            if name == "EVA-9":  # canopy-web finds a key from any agent's address
                return 200, json.dumps({"ext_id": "T9", "key": name, "status": "todo", "agent_slug": "eva",
                                        "assigned": "eva", "created_by_agent_slug": "eva"})
            if name in cards:
                return 200, json.dumps({"ext_id": name, "key": f"ACM-{name[1:]}", "title": "Send the test error",
                                        "status": cards[name]})
            return 404, json.dumps({"detail": f"task '{name}' not found"})
        if method == "GET" and "/harness/turns/" in url:
            return 200, json.dumps(list(turns))
        if method == "GET" and url.endswith("/api/agents/"):
            return 200, json.dumps([{"slug": "hal"}, {"slug": "eva", "name": "Eva"}, {"slug": "coachy", "name": "Connect Coach"}])
        return ok(method, url, headers, data)
    _patch(monkeypatch, transport)
    monkeypatch.delenv("CANOPY_TURN_ID", raising=False)
    return calls


def _send(*args):
    return CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "hal", *args])


@pytest.mark.parametrize("brief", ["Finish T27: send the test error.", "finish t27", "Close T27 on hal's board",
                                   "hal's T27 is the card", "Do it.\n\nCard: T27",
                                   "#T27 please", "Finish card 27", "Finish task #27", "Do hal/T27",
                                   "Finish Jonathan's T27", "it's T27 on hal's board",
                                   "eva's T27 is hers. Finish T27", "https://x.test/w/acme/tasks/T27", "https://x.test/tasks/T27/",
                                   "Finish T27 using eva's notes", "From Eva: finish T27", "From Eva: T27 is next",
                                   "Eva: T27", "Finish T27 from Eva", "task-27", "task id 27", "ticket 27", "card number 27",
                                   "card: 27", "cards 27 and 28", "T-27"])
@pytest.mark.parametrize("board", [["--title", "Send it"], ["--no-task"]])
def test_a_brief_naming_an_open_card_is_asked_which_card_it_is_work_on(monkeypatch, brief, board):
    calls = _board(monkeypatch, {"T27": "in_progress"})
    r = _send(*board, "--prompt", brief)
    assert r.exit_code != 0 and "--task T27" in r.output and "--only-mentions" in r.output
    assert not [c for c in calls if c[0] == "POST"]


def test_saying_which_card_or_that_it_is_only_a_mention_sends_it(monkeypatch):
    for args in (["--task", "T27"], ["--title", "Other work", "--only-mentions"], ["--no-task", "--only-mentions"]):
        calls = _board(monkeypatch, {"T27": "in_progress"})
        r = _send(*args, "--prompt", "Finish T27")
        assert r.exit_code == 0, r.output
        assert len([c for c in calls if c[0] == "POST" and "/harness/turns/" in c[1]]) == 1


@pytest.mark.parametrize("brief", ["After T27 (done), do this", "See eva's T27", "T27 on eva's board waits",
                                   "Connect Coach's T27", "see x.test/agents/eva/tasks/T27", "T27 belongs to eva",
                                   "T27 on the eva board", "T27 is on eva's board", "eva's open T27",
                                   "See eva's EVA-9",
                                   "Save it as UTF-8 on a t3.medium", "https://x.test/T27/a", "Nothing named"])
def test_what_names_no_open_card_of_that_agent_is_not_asked_about(monkeypatch, brief):
    _board(monkeypatch, {"T27": "done"} if "done" in brief else
           {"T27": "in_progress"} if "eva" in brief.lower() or "Coach" in brief or "http" in brief else {})
    r = _send("--title", "New work", "--prompt", brief)
    assert r.exit_code == 0, r.output


@pytest.mark.parametrize("extra", [["--next-action", "Finish T27"], ["--links", "card|https://x.test/tasks/T27"]])
def test_a_card_named_beside_the_brief_is_asked_about_too(monkeypatch, extra):
    _board(monkeypatch, {"T27": "in_progress"})
    assert "--task T27" in _send("--title", "Send it", "--prompt", "Do it", *extra).output


def test_a_card_being_worked_through_its_own_approval_counts_as_being_worked(monkeypatch):
    _board(monkeypatch, {"T27": "in_progress"}, [{**_going(), "raised_from_task_ext_id": "T27"}])
    assert "already working on T27" in _send("--task", "T27", "--prompt", "x").output


def _going(**ref):
    return {"id": "11111111-2222-3333-4444-555555555555", "status": "running", "created_at": "2026-12-29T08:00:00Z",
            "origin_ref": {"thread_key": "dispatch-hal-other", **ref}}


@pytest.mark.parametrize("named", ["T27", "t27", "ACM-27"])
def test_a_second_dispatch_onto_a_card_being_worked_stops_and_points_at_the_first(monkeypatch, named):
    calls = _board(monkeypatch, {"T27": "in_progress"}, [_going(task_ext_id=named)])
    r = _send("--task", "T27", "--prompt", "Send the test error")
    assert r.exit_code != 0 and "canopy agent reply 11111111" in r.output and "--alongside" in r.output
    assert not [c for c in calls if c[0] == "POST"]
    assert _send("--task", "T27", "--prompt", "Send the test error", "--alongside").exit_code == 0


@pytest.mark.parametrize("note, stopped", [("created session 'hal-x'", True), ("Sent the test error.", False)])
def test_a_turn_that_only_launched_its_session_is_still_at_work(monkeypatch, note, stopped):
    _board(monkeypatch, {"T27": "in_progress"}, [{**_going(task_ext_id="T27"), "status": "done", "result_note": note}])
    assert ("already working on T27" in _send("--task", "T27", "--prompt", "x").output) is stopped


def test_the_same_dispatch_again_another_card_or_the_turn_itself_is_no_second_one(monkeypatch):
    same = _going(task_ext_id="T27", thread_key="k1")
    for turn, args in ((same, ["--idempotency-key", "k1"]), (_going(task_ext_id="T28"), []), (_going(), []),
                       ({**_going(task_ext_id="T27"), "status": "done"}, [])):
        _board(monkeypatch, {"T27": "in_progress"}, [turn])
        assert _send("--task", "T27", "--prompt", "x", *args).exit_code == 0
    _board(monkeypatch, {"T27": "in_progress"}, [_going(task_ext_id="T27")])
    monkeypatch.setenv("CANOPY_TURN_ID", _going()["id"])
    assert _send("--task", "T27", "--prompt", "x").exit_code == 0


def test_a_board_or_turn_list_that_cannot_be_read_stops_nothing(monkeypatch):
    ok = _fake_transport([])
    _patch(monkeypatch, lambda m, u, h, d: ok(m, u, h, d) if m == "POST" else (500, json.dumps({"detail": "down"})))
    assert _send("--title", "x", "--prompt", "Finish T27").exit_code == 0
    assert _send("--task", "T27", "--prompt", "x").exit_code == 0


def test_flags_that_say_nothing_are_refused(monkeypatch):
    _board(monkeypatch, {"T27": "in_progress"})
    assert _send("--task", "T27", "--only-mentions").exit_code != 0
    assert _send("--title", "x", "--alongside").exit_code != 0
