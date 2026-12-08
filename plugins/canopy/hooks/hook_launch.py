#!/usr/bin/env python3
"""Launch a canopy hook on Windows exec form — python.sh's job, without `sh`.

    <python> hook_launch.py [--guard] <script.py> [args...]

On a Windows box where `sh` does not run, the fleet updater installs hooks.json in `cmd.exe`
exec form (see fleet_session_start_update.py, "Windows: hooks.json in exec form"), each line
`if exist <this file> <python> <this file> [--guard] <script> [args]`. The `if exist` makes a
session that outlives its version dir exit 0, as `sh` failing to find python.sh did; so when
this file runs, its version dir is there.

--guard: the guard must answer 0 (allow) or 2 (block); any other exit, a guard that cannot be
started, or a guard script missing from a version dir that exists, becomes 2 with the reason —
python.sh's fail-closed rule. Without --guard a missing script is skipped and the hook's own
exit code passes through, as python.sh's `exec` did.

If the interpreter running THIS file is missing, cmd.exe fails with a non-2 exit, which is
non-blocking: rails off, never a lockout. `canopy doctor`'s Hook launch check reports it.

The hook runs in this interpreter (runpy, as `python <script>` would: `__main__`, its argv, its
own directory first on sys.path), not in a second one. Every tool call starts several of these,
and on a Windows box where each Python start costs most of a second, a second interpreter per
hook pushed a 5 s guard past its limit, so Claude Code ran the tool unchecked.
stdlib only.
"""
from __future__ import annotations

import os
import runpy
import sys
import traceback

BLOCK_HINT = "Run /canopy:canopy-doctor; if it persists, report the guard's error above."


def _exit_code(code: object) -> int:
    """The status `python <script>` exits with for `SystemExit(code)`."""
    if code is None:
        return 0
    if isinstance(code, int):
        return int(code)
    print(code, file=sys.stderr)  # sys.exit("message"): the interpreter prints it and exits 1
    return 1


def run_script(script: str, args: list[str]) -> int:
    """Run `script` as `__main__` in this interpreter; its exit status, as a fresh `python
    <script> args` would give it (an uncaught exception prints its traceback and is 1)."""
    sys.argv = [script, *args]
    sys.path[0] = os.path.dirname(os.path.abspath(script))
    try:
        runpy.run_path(script, run_name="__main__")
        rc = 0
    except SystemExit as exc:
        rc = _exit_code(exc.code)
    except BaseException:  # noqa: BLE001 — the guard's own failure, reported like the interpreter does
        traceback.print_exc()
        rc = 1
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (OSError, ValueError):
            pass
    return rc


def main(argv: list[str]) -> int:
    guard = argv[:1] == ["--guard"]
    if guard:
        argv = argv[1:]
    if not argv:
        print("canopy: hook_launch.py needs a hook script", file=sys.stderr)
        return 2 if guard else 0
    script = argv[0]
    if not os.path.isfile(script):
        if guard:
            print(f"canopy: the guard {script} is missing from its plugin version, so it did not "
                  f"check this tool call — blocking it rather than running unguarded. {BLOCK_HINT}",
                  file=sys.stderr)
            return 2
        print(f"canopy: hook {script} not found — skipped", file=sys.stderr)
        return 0
    rc = run_script(script, argv[1:])
    if not guard or rc in (0, 2):
        return rc
    print(f"canopy: the guard {script} exited {rc} instead of answering allow (0) or block (2), "
          f"so it did not check this tool call — blocking it rather than running unguarded. "
          f"{BLOCK_HINT}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
