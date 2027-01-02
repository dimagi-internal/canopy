#!/usr/bin/env python3
"""Rail: a ONE-SHOT runner turn may not end while its own background work is still running.

`one_shot_turn_guard.py` refuses background work the agent ASKS for. Two kinds get past it,
because nothing is asked for:

  * a foreground Bash call that outlives its timeout (120 s by default) is moved to the
    background by Claude Code itself ("Command did not complete within its 120s timeout and
    was moved to the background (ID: …)") — a test suite, a build;
  * an Agent call that Claude Code runs in the background by default (`isAsync: true`).

Either way the model reads "you will be notified when it completes", says "I'll pick this up
when the tests finish" and ends its turn. In a one-shot turn the session closes with the turn
(see one_shot_turn_guard.py), so the notification has nobody to wake: the work is dropped and
the session sits idle under a promise. The next turn, if there is one, opens with "Background
shell command didn't finish before the previous session ended".

A `canopy long` run this session started and that still goes counts too: its result would reach nobody.

Two hooks, one file:

  PostToolUse (Bash|Agent|Task)  the moment a call comes back backgrounded, tell the model,
                                 in context, that this turn cannot be woken and it must wait
                                 for the task before it stops.
  Stop                           while a task this session backgrounded has no completion
                                 notice (`<task-id>X</task-id>`) and was not stopped
                                 (TaskStop/KillShell), block the stop with the list and the
                                 ways to wait. The turn keeps running — and so reads as
                                 running in canopy — until the work is really done.

The Stop block repeats while work is outstanding (Claude Code stops a background task itself
after 30 minutes and notifies, which ends it), but at most MAX_BLOCKS times per session, so a
broken transcript can never wedge a session. Only in a one-shot turn (same test as
one_shot_turn_guard.one_shot_turn); laptop and interactive sessions stay open after a turn
and are woken by the notice, so they are untouched. Fails open on anything unexpected.
Stdlib only (system python3, like every canopy hook).
"""
import json
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from send_back import send_back  # noqa: E402

#: Blocks per session before the guard lets a stop through regardless.
MAX_BLOCKS = 12
_ID = r"[A-Za-z0-9_-]{4,64}"
#: Claude Code's own result line for a backgrounded call. ANCHORED at the start of the result:
#: a result that merely quotes such a line (another session's transcript, a `brain_read` page)
#: is not backgrounded, and must never hold the turn for a task it does not own.
_BG_TEXT = re.compile(r"\s*Command (?:did not complete within its \S+ timeout and was moved to the background \(ID: "
                      r"|running in background with ID: )(" + _ID + r")")
_NOTICE = re.compile(r"<task-id>(" + _ID + r")</task-id>")
_STOP_TOOLS = {"TaskStop", "KillShell", "KillBash"}

WAIT = (
    "This is a ONE-SHOT canopy turn: when you stop, the session closes and nothing will wake "
    "it, so a background task's completion notice is never delivered and its result is lost. "
    "Do not end the turn saying you will pick it up later. Wait for it now, in the foreground, "
    "with single Bash calls of at most 270 s that loop short sleeps inside, the call's `timeout` "
    "covering the loop: `for i in $(seq 1 8); do grep -q '<a line it prints when done>' <output file> && break; sleep 30; done; tail -n 20 <output file>` with "
    "timeout: 270000 (not a leading `sleep N; ...`, which Claude Code refuses, and not Monitor), "
    "repeated until its completion notice arrives; or stop it (TaskStop) and run the work again with "
    "`canopy long -- <command>`, which no time limit cuts."
)


def one_shot_turn(env=None) -> bool:
    """The same test as one_shot_turn_guard.one_shot_turn."""
    env = os.environ if env is None else env
    flag = (env.get("CANOPY_ONE_SHOT_TURN") or "").strip().lower()
    if flag:
        return flag not in ("0", "false", "no", "off")
    return "CANOPY_REQUESTED_BY" in env


def backgrounded_id(tool_response) -> str:
    """The task id a tool call came back backgrounded as, or ""."""
    if isinstance(tool_response, dict):
        tid = tool_response.get("backgroundTaskId")
        if isinstance(tid, str) and re.fullmatch(_ID, tid):
            return tid
        if tool_response.get("isAsync") is True:
            aid = tool_response.get("agentId")
            if isinstance(aid, str) and re.fullmatch(_ID, aid):
                return aid
        return ""  # structured: its fields are the whole answer, never words in its output
    m = _BG_TEXT.match(str(tool_response or ""))
    return m.group(1) if m else ""


def _results(rec: dict):
    """What one transcript record says a tool call came back as: its structured
    `toolUseResult` when it has one (authoritative), else its tool_result text."""
    tur = rec.get("toolUseResult")
    if isinstance(tur, dict):
        yield tur
        return
    msg = rec.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and part.get("type") == "tool_result" and isinstance(part.get("content"), str):
                yield part.get("content")


def _stopped(rec: dict):
    msg = rec.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if not isinstance(content, list):
        return
    for part in content:
        if isinstance(part, dict) and part.get("type") == "tool_use" and part.get("name") in _STOP_TOOLS:
            ti = part.get("input") or {}
            for key in ("task_id", "shell_id", "bash_id"):
                if isinstance(ti.get(key), str):
                    yield ti[key]


def outstanding(lines) -> list:
    """Task ids backgrounded in this transcript with no completion notice and no stop, in order."""
    started, done = [], set()
    for line in lines:
        done.update(_NOTICE.findall(line))
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        done.update(_stopped(rec))
        for res in _results(rec):
            tid = backgrounded_id(res)
            if tid and tid not in started:
                started.append(tid)
    return [t for t in started if t not in done]


def long_runs(session_id: str) -> list:
    """The `canopy long` runs (src/orchestrator/long_cli.py) this session started that still go: each keeps `alive` locked."""
    import fcntl
    import glob
    going = []
    for path in glob.glob(os.path.join(os.path.expanduser("~"), ".canopy", "long", "*", "run.json")):
        run = os.path.dirname(path)
        try:
            with open(path, encoding="utf-8") as fh:
                if not session_id or json.load(fh).get("session") != session_id or os.path.exists(os.path.join(run, "result.json")):
                    continue
            with open(os.path.join(run, "alive"), encoding="utf-8") as fh:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            going.append(os.path.basename(run))
        except (OSError, ValueError):
            continue
    return going


def _count_path(session_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", session_id)[:80] or "unknown"
    return os.path.join(tempfile.gettempdir(), "canopy-background-wait", safe)


def _bump(session_id: str) -> int:
    """How many times this session's stop has been blocked, counting this one."""
    path = _count_path(session_id)
    try:
        with open(path, encoding="utf-8") as fh:
            n = int(fh.read().strip() or 0)
    except (OSError, ValueError):
        n = 0
    n += 1
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(str(n))
    except OSError:
        pass
    return n


def on_post_tool_use(data: dict):
    tid = backgrounded_id(data.get("tool_response"))
    if not tid:
        return None
    return {"hookSpecificOutput": {
        "hookEventName": "PostToolUse",
        "additionalContext": f"canopy: task {tid} is now running in the background. {WAIT}",
    }}


def on_stop(data: dict):
    session, path, left = str(data.get("session_id") or ""), data.get("transcript_path"), []
    if isinstance(path, str) and path:
        with open(path, encoding="utf-8", errors="replace") as fh:
            left = outstanding(fh)
    try:
        long = long_runs(session)
    except Exception:  # noqa: BLE001 — no fcntl on Windows; the tasks above still count
        long = []
    if not left and not long or _bump(session) > MAX_BLOCKS:
        return None
    said = []
    if left:
        ids = ", ".join(left[:10]) + (" …" if len(left) > 10 else "")
        said.append(f"background work is still running ({ids}). {WAIT}")
    if long:
        said.append("what `canopy long` started is still running, and when this turn ends nobody hears its result. Ask for it ("
                    + "; ".join(f"`canopy long --ask {run}`" for run in long[:10])
                    + "; exit 3: ask again), or end it with `--stop` and the same id.")
    return send_back("canopy background_wait_guard: " + " Also, ".join(said), "background-wait")


def main() -> int:
    try:
        data = json.load(sys.stdin)
        if not isinstance(data, dict) or not one_shot_turn():
            return 0
        event = data.get("hook_event_name")
        out = on_stop(data) if event == "Stop" else on_post_tool_use(data) if event == "PostToolUse" else None
        if out:
            print(json.dumps(out))
    except Exception:  # noqa: BLE001 — never wedge a session on a broken guard
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
