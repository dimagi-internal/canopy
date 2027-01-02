#!/usr/bin/env python3
"""No ending a turn with an idle MANAGED child session it never closed or handed off.

Every session an agent starts as a child says who owns it (agent-core/turn.md § Spawning
sessions: managed or handoff). `managed` means the parent turn drives it, reads its result and
closes it — a parent does not finish with live children (structured concurrency). Agents that
dispatch and move on leave sessions open for days in a person's list with nobody's name on
them. So this Stop hook asks canopy-web for this turn's managed children (through the canopy
CLI, `canopy sessions children --turn <id> --json-output`, so auth and transport stay in
`orchestrator/canopy_web.py`) and, when any is open and NOT running, blocks the stop once
with the list and the three moves:

  close it        canopy sessions close <id>
  hand it off     canopy sessions handoff <id> --reason "..." [--to EMAIL]
  leave it        only a RUNNING one — the turn may end, and canopy-web's reaper owns it then

Blocks at most once per stop: `stop_hook_active` (the stop is already continuing because a
Stop hook blocked) lets it through, so the guard can never wedge a session. Silent (exit 0) when
the session is not in a canopy turn (no presence record naming a turn, no `CANOPY_TURN_ID`), when
no `canopy` CLI is on PATH or it is too old to know the command, when canopy-web cannot be read,
and on any error: the reaper is the backstop, this only saves it the work.
"""
import json
import os
import re
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from send_back import send_back  # noqa: E402

CALLER_ROOT = os.path.expanduser("~/.canopy/caller")
CLI_TIMEOUT = 15
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")
_UUID = re.compile(r"^[0-9a-fA-F-]{8,64}$")
MAX_LISTED = 10

REASON = (
    "canopy managed_children_guard: this turn started {n} managed child session(s) that are "
    "still open and not running:\n{rows}\n"
    "A managed child is yours to finish before the turn ends. For each, either\n"
    "  - close it once you have its result:  canopy sessions close <id>\n"
    "  - hand it to the person who should take it over, with why:\n"
    "      canopy sessions handoff <id> --reason \"<one line: why them>\" [--to EMAIL]\n"
    "  - or, only if it is still RUNNING, leave it: the turn may end and canopy-web's reaper "
    "owns it then.\n"
    "`canopy sessions children` shows them again. This reminder fires once; it will not block "
    "the next stop."
)


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            rec = json.load(fh)
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) else None


def current_turn(session_id: str, *, root=None, env=None) -> str:
    """The canopy turn this session runs: its presence record (`caller_context.py`), else the
    runner's `CANOPY_TURN_ID`. "" when it is not in a canopy turn."""
    env = os.environ if env is None else env
    if session_id and _ID.match(session_id):
        pres = _read_json(os.path.join(root or CALLER_ROOT, "presence",
                                       f"{session_id}.json")) or {}
        tid = str(pres.get("turn_id") or "")
        if tid and _UUID.match(tid):
            return tid
    tid = str(env.get("CANOPY_TURN_ID") or "").strip()
    return tid if _UUID.match(tid) else ""


def children(turn_id: str):
    """The CLI's JSON for this turn's managed children, or None when it cannot be read."""
    exe = shutil.which("canopy")
    if not exe:
        return None
    try:
        done = subprocess.run([exe, "sessions", "children", "--turn", turn_id,
                               "--ownership", "managed", "--json-output"],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=CLI_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    try:
        out = json.loads(done.stdout or "{}")
    except ValueError:
        return None
    return out if isinstance(out, dict) else None


def to_finish(doc: dict) -> list:
    """Managed children that are open and not running (closed-from-here ones excluded)."""
    kids = [k for k in (doc.get("children") or []) if isinstance(k, dict)]
    return [k for k in kids if k.get("ownership") == "managed"
            and k.get("state") in ("idle", "waiting") and not k.get("running")]


def reason_for(kids: list) -> str:
    rows = [f"  - {k.get('id')}  {k.get('state')}  {k.get('agent_slug') or ''}  "
            f"{str(k.get('title') or '')[:60]}" for k in kids[:MAX_LISTED]]
    if len(kids) > MAX_LISTED:
        rows.append(f"  … and {len(kids) - MAX_LISTED} more")
    return REASON.format(n=len(kids), rows="\n".join(rows))


def main() -> int:
    try:
        data = json.load(sys.stdin)
        if not isinstance(data, dict) or data.get("stop_hook_active"):
            return 0
        tid = current_turn(str(data.get("session_id") or ""))
        if not tid:
            return 0
        doc = children(tid)
        if not doc:
            return 0
        kids = to_finish(doc)
        if not kids:
            return 0
        print(json.dumps(send_back(reason_for(kids), "managed-children")))
    except Exception:  # noqa: BLE001 — never wedge a session on a broken guard
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
