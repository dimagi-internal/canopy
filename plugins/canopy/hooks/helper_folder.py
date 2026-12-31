"""SubagentStart hook: gives each helper a folder of its own inside the session's scratch folder.

Every helper of a session is told the same scratch folder. Helpers that run side by side and pick the same plain
file name (`body.md`, `run.py`) overwrite each other's work, and neither sees it happen. This makes
`<scratch folder>/helper-<agent id>` and tells the helper to keep its files there.

Advisory: anything it cannot read or make leaves the helper as it was. Stdlib only, Python 3.9.
"""
import glob
import json
import os
import re
import sys
import tempfile

_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")


def scratch_folder(session_id, roots=None):
    """The session's scratch folder, or None unless exactly one of this user's own exists.

    Found by the session id: the part before it is the folder Claude Code started in, which `cwd` may have left.
    """
    if roots is None:
        uid = os.getuid() if hasattr(os, "getuid") else None
        name = "claude" if uid is None else f"claude-{uid}"
        bases = {os.environ.get("CLAUDE_CODE_TMPDIR") or tempfile.gettempdir(), tempfile.gettempdir(), "/tmp"}
        roots = {os.path.realpath(os.path.join(b, name)) for b in bases}
    found = {os.path.realpath(p) for r in roots
             for p in glob.glob(os.path.join(glob.escape(r), "*", session_id, "scratchpad")) if os.path.isdir(p)}
    found = {p for p in found if not hasattr(os, "getuid") or os.stat(p).st_uid == os.getuid()}
    return found.pop() if len(found) == 1 else None


def own_folder(payload, roots=None):
    """Make this helper's folder and return it, or None when there is nothing to make it in."""
    session_id, agent_id = str(payload.get("session_id") or ""), str(payload.get("agent_id") or "")
    if not (_ID.match(session_id) and _ID.match(agent_id)):
        return None
    scratch = scratch_folder(session_id, roots)
    if not scratch:
        return None
    folder = os.path.join(scratch, f"helper-{agent_id}")
    os.makedirs(folder, mode=0o700, exist_ok=True)
    return folder


def message(folder):
    return (f"Your own scratch folder is {folder} (already made). Other helpers of this session may be running now and "
            "share the folder above it, so put every temporary file you make in yours. A path your task names is "
            "still the one to use.")


def main():
    try:
        folder = own_folder(json.load(sys.stdin))
        if folder:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "SubagentStart",
                                                     "additionalContext": message(folder)}}))
    except Exception:  # noqa: BLE001 - advisory: a helper must always start
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
