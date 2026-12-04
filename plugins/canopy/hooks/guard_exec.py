#!/usr/bin/env python3
"""Run a PreToolUse guard and make it fail CLOSED — python.sh's `--guard`, for Windows exec form.

    <python> guard_exec.py <guard.py> [args...]

On Windows the fleet updater installs hooks.json in `cmd.exe` exec form (see
fleet_session_start_update.py, "Windows: hooks.json in exec form"), which bypasses
python.sh. A guard must answer 0 (allow) or 2 (block); Claude Code reads anything else as
allow, so a guard that crashes would silently stop checking. This maps every other exit,
and a guard that cannot be started, to 2 with the reason — as python.sh does.

If the interpreter running THIS file is missing, cmd.exe exits 9009, which is
non-blocking: a frozen interpreter path that later disappears turns the rails off rather
than locking every session out.

stdlib only.
"""
from __future__ import annotations

import subprocess
import sys


def main(argv: list[str]) -> int:
    if not argv:
        print("canopy: guard_exec.py needs a guard script — blocking this tool call.", file=sys.stderr)
        return 2
    script = argv[0]
    try:
        rc = subprocess.run([sys.executable, *argv]).returncode
    except OSError as exc:
        rc = f"did not start ({exc})"
    if rc in (0, 2):
        return rc
    print(f"canopy: the guard {script} exited {rc} instead of answering allow (0) or block (2), "
          "so it did not check this tool call — blocking it rather than running unguarded. "
          "Run /canopy:canopy-doctor or /canopy:update; if it persists, report the guard's "
          "error above.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
