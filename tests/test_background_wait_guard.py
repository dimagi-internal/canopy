"""background_wait_guard: a one-shot runner turn may not end with its own background work running.

Evidence (cloud runner, canopy-web session 46ef08e9): pytest ran in the foreground three times,
each outlived the 120 s Bash timeout and Claude Code moved it to the background itself; the
model said "The tests are still running; I'll pick up as soon as they finish" and ended the turn.
The session closed with the turn, the completion notice had nobody to wake, and the session sat
idle under that promise. one_shot_turn_guard cannot see this: nothing asked for background.
The record shapes below are copied from real transcripts.
"""
import importlib.util
import io
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "plugins/canopy/hooks/background_wait_guard.py"
_SPEC = importlib.util.spec_from_file_location("background_wait_guard", _PATH)
g = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(g)

BASH_ID = "bza3dm8ea"
AGENT_ID = "a44bffecae0387a7c"
TIMED_OUT = (f"Command did not complete within its 120s timeout and was moved to the background "
             f"(ID: {BASH_ID}). Output is being written to: /tmp/x/tasks/{BASH_ID}.output. "
             f"You will be notified when it completes.")


def _bash_backgrounded(tid=BASH_ID):
    return json.dumps({
        "type": "user",
        "message": {"role": "user", "content": [
            {"tool_use_id": "toolu_1", "type": "tool_result", "content": TIMED_OUT.replace(BASH_ID, tid)}]},
        "toolUseResult": {"stdout": "", "stderr": "", "interrupted": False,
                          "backgroundTaskId": tid, "timedOutAfterMs": 120000},
    })


def _agent_backgrounded(aid=AGENT_ID):
    return json.dumps({
        "type": "user",
        "message": {"role": "user", "content": [
            {"tool_use_id": "toolu_2", "type": "tool_result", "content": "Async agent launched"}]},
        "toolUseResult": {"isAsync": True, "status": "async_launched", "agentId": aid},
    })


def _notice(tid, status="completed"):
    text = (f"<task-notification>\n<task-id>{tid}</task-id>\n<tool-use-id>toolu_1</tool-use-id>\n"
            f"<status>{status}</status>\n<summary>done</summary>\n</task-notification>")
    return json.dumps({"type": "user", "message": {"role": "user", "content": text}})


def _task_stop(tid):
    return json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": "toolu_9", "name": "TaskStop", "input": {"task_id": tid}}]}})


def _plain(text="hello"):
    return json.dumps({"type": "assistant", "message": {"role": "assistant",
                                                        "content": [{"type": "text", "text": text}]}})


@pytest.fixture()
def one_shot(monkeypatch, tmp_path):
    monkeypatch.setenv("CANOPY_ONE_SHOT_TURN", "1")
    monkeypatch.setattr(g.tempfile, "gettempdir", lambda: str(tmp_path))


def _stop(tmp_path, lines, session="s1", active=False):
    t = tmp_path / f"{session}.jsonl"
    t.write_text("\n".join(lines) + "\n")
    return g.on_stop({"hook_event_name": "Stop", "session_id": session,
                      "transcript_path": str(t), "stop_hook_active": active})


# -- what counts as backgrounded ------------------------------------------------------------

def test_a_timed_out_bash_call_is_backgrounded():
    assert g.backgrounded_id({"backgroundTaskId": BASH_ID, "timedOutAfterMs": 120000}) == BASH_ID
    assert g.backgrounded_id(TIMED_OUT) == BASH_ID


def test_an_async_agent_is_backgrounded():
    assert g.backgrounded_id({"isAsync": True, "agentId": AGENT_ID}) == AGENT_ID


def test_an_ordinary_result_is_not():
    assert g.backgrounded_id({"stdout": "ok", "interrupted": False}) == ""
    assert g.backgrounded_id({"isAsync": False, "agentId": AGENT_ID}) == ""
    assert g.backgrounded_id("all 12 passed") == ""


# -- Stop -----------------------------------------------------------------------------------

def test_stop_is_blocked_while_a_timed_out_command_runs(one_shot, tmp_path):
    out = _stop(tmp_path, [_plain(), _bash_backgrounded(), _plain("I'll pick up when they finish")])
    assert out["decision"] == "block"
    assert BASH_ID in out["reason"] and "ONE-SHOT" in out["reason"]


def test_stop_is_blocked_while_a_background_agent_runs(one_shot, tmp_path):
    assert _stop(tmp_path, [_agent_backgrounded()])["decision"] == "block"


def test_blocking_continues_past_the_first_block(one_shot, tmp_path):
    """Unlike a once-only reminder, the work is still dropped on the second stop."""
    assert _stop(tmp_path, [_bash_backgrounded()], active=True)["decision"] == "block"


def test_a_completion_notice_lets_the_turn_end(one_shot, tmp_path):
    assert _stop(tmp_path, [_bash_backgrounded(), _notice(BASH_ID)]) is None
    assert _stop(tmp_path, [_agent_backgrounded(), _notice(AGENT_ID)]) is None


def test_a_stopped_task_lets_the_turn_end(one_shot, tmp_path):
    assert _stop(tmp_path, [_bash_backgrounded(), _task_stop(BASH_ID)]) is None


def test_only_the_unfinished_tasks_are_named(one_shot, tmp_path):
    out = _stop(tmp_path, [_bash_backgrounded("bdone0001"), _notice("bdone0001"),
                           _bash_backgrounded("bleft0002")])
    assert "bleft0002" in out["reason"] and "bdone0001" not in out["reason"]


def test_never_wedges_a_session(one_shot, tmp_path):
    lines = [_bash_backgrounded()]
    for _ in range(g.MAX_BLOCKS):
        assert _stop(tmp_path, lines)["decision"] == "block"
    assert _stop(tmp_path, lines) is None


def test_nothing_backgrounded_never_blocks(one_shot, tmp_path):
    assert _stop(tmp_path, [_plain(), "not json", _plain()]) is None


# -- PostToolUse ----------------------------------------------------------------------------

def test_the_moment_it_backgrounds_the_model_is_told(one_shot):
    out = g.on_post_tool_use({"hook_event_name": "PostToolUse", "tool_name": "Bash",
                              "tool_response": {"backgroundTaskId": BASH_ID, "timedOutAfterMs": 120000}})
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert BASH_ID in ctx and "Do not end the turn" in ctx


def test_a_finished_call_gets_nothing(one_shot):
    assert g.on_post_tool_use({"tool_name": "Bash", "tool_response": {"stdout": "ok"}}) is None


# -- end to end, as Claude Code runs it ------------------------------------------------------

def _run(payload, env):
    return subprocess.run([sys.executable, str(_PATH)], input=json.dumps(payload),
                          capture_output=True, text=True, env=env, timeout=20)


def test_runs_as_a_hook_only_in_a_one_shot_turn(tmp_path):
    t = tmp_path / "t.jsonl"
    t.write_text(_bash_backgrounded() + "\n")
    payload = {"hook_event_name": "Stop", "session_id": "e2e", "transcript_path": str(t)}
    base = {"PATH": "/usr/bin:/bin", "TMPDIR": str(tmp_path)}
    blocked = _run(payload, {**base, "CANOPY_ONE_SHOT_TURN": "1"})
    assert blocked.returncode == 0 and json.loads(blocked.stdout)["decision"] == "block"
    laptop = _run(payload, base)
    assert laptop.returncode == 0 and laptop.stdout == ""


def test_fails_open_on_garbage(tmp_path):
    p = subprocess.run([sys.executable, str(_PATH)], input="{not json", capture_output=True,
                       text=True, env={"CANOPY_ONE_SHOT_TURN": "1", "PATH": "/usr/bin:/bin"}, timeout=20)
    assert p.returncode == 0 and p.stdout == ""


def test_wired_for_post_tool_use_and_stop():
    hooks = json.loads((_PATH.parent / "hooks.json").read_text())["hooks"]
    def cmds(event, matcher=None):
        return [h["command"] for m in hooks[event] if matcher is None or m.get("matcher") == matcher
                for h in m["hooks"]]
    assert any("background_wait_guard.py" in c for c in cmds("PostToolUse", "Bash|Agent|Task"))
    assert any("background_wait_guard.py" in c for c in cmds("Stop"))


def test_output_that_quotes_a_backgrounded_line_is_not_backgrounded(one_shot, tmp_path):
    """Regression: a turn that READ another session's transcript (jq over its messages)
    printed that session's "moved to the background (ID: bza3dm8ea)" line in its own command
    output, and the guard held this turn's stop for a task it never had."""
    quoted = json.dumps({
        "type": "user",
        "message": {"role": "user", "content": [
            {"tool_use_id": "toolu_q", "type": "tool_result",
             "content": f"2026-11-29T19:04:10Z tool_result  :: {TIMED_OUT}"}]},
        "toolUseResult": {"stdout": f"2026-11-29T19:04:10Z tool_result  :: {TIMED_OUT}",
                          "stderr": "", "interrupted": False},
    })
    text_only = json.dumps({"type": "user", "message": {"role": "user", "content": [
        {"tool_use_id": "toolu_r", "type": "tool_result", "content": f"grep hit: {TIMED_OUT}"}]}})
    assert _stop(tmp_path, [quoted, text_only]) is None
    assert g.backgrounded_id({"stdout": TIMED_OUT}) == ""


@pytest.mark.parametrize("line", [TIMED_OUT, f"Command running in background with ID: {BASH_ID}. Output is being written to: /x"])
def test_a_tool_that_serves_other_sessions_words_never_holds_the_turn(one_shot, tmp_path, line):
    """An MCP answer (`brain_read`) carries whole sessions, their background tasks' lines included. Claude Code
    records it as a list of text blocks or as one string, with `toolUseResult` in the same shape."""
    page = json.dumps({"sources": [{"source": 37, "messages": [{"index": 4, "role": "tool", "text": line}]}]})
    blocks = [{"type": "text", "text": page}]
    recs = [json.dumps({"type": "user", "message": {"role": "user", "content": [
        {"tool_use_id": "toolu_m", "type": "tool_result", "content": content}]}, "toolUseResult": content})
        for content in (blocks, page)]
    assert _stop(tmp_path, recs) is None


def test_a_text_only_backgrounded_result_still_holds_the_turn(one_shot, tmp_path):
    for i, line in enumerate((TIMED_OUT, f"Command running in background with ID: {BASH_ID}. Output is being written to: /x")):
        rec = json.dumps({"type": "user", "message": {"role": "user", "content": [
            {"tool_use_id": "toolu_t", "type": "tool_result", "content": line}]}})
        assert BASH_ID in _stop(tmp_path, [rec], session=f"t{i}")["reason"]


def test_a_canopy_long_run_of_this_session_holds_the_stop(one_shot, tmp_path, monkeypatch):
    """`canopy long` leaves no background task in the transcript, and its result would be lost with the turn all the same."""
    from orchestrator import long_cli
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(long_cli, "ROOT", home / ".canopy/long")
    (home / ".canopy/long").mkdir(parents=True)
    for session, name in (("s1", "mine"), ("s2", "other")):
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)
        long_cli._start(home / ".canopy/long" / name, ["sleep", "60"], str(tmp_path), 1)
    reason = _stop(tmp_path, [_plain()])["reason"]
    assert "canopy long --ask mine" in reason and "other" not in reason
    for name in ("mine", "other"):
        deadline = time.monotonic() + 10
        while "group" not in long_cli._read(home / ".canopy/long" / name / "run.json"):
            assert time.monotonic() < deadline
            time.sleep(0.02)
        long_cli._stop(home / ".canopy/long" / name)
    assert _stop(tmp_path, [_plain()]) is None
