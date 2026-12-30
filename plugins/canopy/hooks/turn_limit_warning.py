#!/usr/bin/env python3
"""Tell a scheduled one-shot turn that its time limit is near, before canopy releases it.

canopy-web releases a scheduled turn once it has held its agent for its schedule's `grace_minutes`,
counted from when a runner claimed it (canopy-web `apps/harness/schedule_turns.py`). The turn's canopy
login ends then, so results it had finished and not yet recorded are lost to the next run. Nothing in
the session shows the limit, so this says it after a tool call, twice: with an hour left and with 15
minutes left (a quarter and an eighth of the limit when that is less). The main agent and each helper
are told once each time.

Only for a turn that names a schedule (`origin_ref.schedule_id`: a fired slot, a "Run now", a learning
run, whatever its origin is called), on a one-shot runner. A chat has no such limit, and a laptop's
session stays open. canopy-web is asked once, then again before each warning, as a person may have
changed the limit. No answer means no warning, never a refused tool call.

Stdlib only (system python3, like every canopy hook).
"""
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from one_shot_turn_guard import one_shot_turn  # noqa: E402

#: How long to leave canopy-web alone after it gave no answer.
RETRY_SECONDS = 600
NO_LIMIT = (0, 0)

WORDS = (
    "canopy: this scheduled turn is released in about {left} minutes, {limit} minutes after it started. Its canopy "
    "login ends then, and what is not recorded by then is lost. {todo}")
MAIN = ("Record every result you have finished now, before anything else. Start no new piece of work that you cannot "
        "finish and record in that time. Write down what is left for the next run, then close the turn.")
LAST = "Record what you have now, write down what is left, and close the turn."
HELPER = "Finish the piece you are on, start no new one, and report what you have to the agent that started you."


def _get(path: str):
    import shutil          # here, not above: nearly every call ends before it needs them
    import subprocess
    exe = shutil.which("canopy")
    if not exe:
        return None
    try:
        done = subprocess.run([exe, "api", path], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=8)
        return json.loads(done.stdout) if done.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def look_up(turn_id: str):
    """(when the turn is released, its limit in minutes), NO_LIMIT, or None when canopy-web did not say."""
    import datetime
    turn = _get(f"/api/harness/turns/{turn_id}")
    if isinstance(turn, dict) and turn.get("id") == turn_id and not (turn.get("origin_ref") or {}).get("schedule_id"):
        return NO_LIMIT
    try:
        began = datetime.datetime.fromisoformat(turn["claimed_at"].replace("Z", "+00:00")).timestamp()
        wanted, slug = turn["origin_ref"]["schedule_id"], turn["agent_slug"] or os.environ.get("CANOPY_AGENT", "")
        rows = _get(f"/api/agents/{slug}/schedules/")
        rows = rows if isinstance(rows, list) else rows["items"]
        limit = next((float(row["grace_minutes"]) for row in rows if row["id"] == wanted), 0)
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    return (began + limit * 60, limit) if limit > 0 else NO_LIMIT


def step(left: float, limit: float) -> int:
    """0: too early or too late to say. 1: the first warning is due. 2: the last."""
    if left <= 0:
        return 0
    if left <= min(15, limit / 8):
        return 2
    return 1 if left <= min(60, limit / 4) else 0


def warning(turn_id: str, who: str, now: float, folder: str) -> str:
    """The words to say now, or "". Keeps what it knows of this turn in one file."""
    path = os.path.join(folder, f"canopy-turn-limit-{getattr(os, 'getuid', lambda: 0)()}-{turn_id}.json")
    try:
        with open(path, encoding="utf-8") as fh:
            known = json.load(fh)
        end, limit, again, told = known["end"], known["limit"], known["again"], dict(known["told"])
    except (OSError, ValueError, KeyError, TypeError):
        end, limit, again, told = 0, 0, 0, {}

    def keep():
        tmp = f"{path}.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"end": end, "limit": limit, "again": again, "told": told}, fh)
        os.replace(tmp, path)

    due = step((end - now) / 60, limit) if end else 0
    if end and due <= told.get(who, 0):
        return ""
    if not end and now < again:
        return ""
    found = look_up(turn_id)
    if found:
        end, limit = found
        again = 0 if end else now + 10 * 365 * 86400       # none to wait for: never asked again
    else:
        again = now + RETRY_SECONDS
    due = step((end - now) / 60, limit) if end else 0
    fresh = due > told.get(who, 0)
    if fresh:
        told[who] = due
    keep()
    if not fresh:
        return ""
    todo = HELPER if who else (LAST if due == 2 else MAIN)
    return WORDS.format(left=max(1, round((end - now) / 60)), limit=round(limit), todo=todo)


def main() -> int:
    try:
        data = json.load(sys.stdin)
        turn_id = os.environ.get("CANOPY_TURN_ID", "").strip()
        if not re.fullmatch(r"[\w-]{1,64}", turn_id) or not one_shot_turn():
            return 0
        said = warning(turn_id, str(data.get("agent_id") or ""), time.time(), os.environ.get("TMPDIR") or "/tmp")
    except Exception:  # a reminder never breaks a tool call
        return 0
    if said:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": said}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
