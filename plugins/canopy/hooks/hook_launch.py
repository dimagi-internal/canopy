#!/usr/bin/env python3
"""Launch a canopy hook on Windows exec form — python.sh's job, without `sh`.

    <python> hook_launch.py [--guard] <script.py> [args...]

On a Windows box where `sh` does not run, the fleet updater installs hooks.json in `cmd.exe`
exec form (see fleet_session_start_update.py, "Windows: hooks.json in exec form"), each line
`if exist <this file> <python> <this file> [--guard] <script> [args]`. The `if exist` makes a
session that outlives its version dir exit 0, as `sh` failing to find python.sh did; so when
this file runs, its version dir is there.

--guard: the guard must answer 0 (allow) or 2 (block); any other exit, an uncaught exception,
or a guard script missing from a version dir that exists, becomes 2 with the reason —
python.sh's fail-closed rule. Without --guard a missing script is skipped and the hook's own
exit code passes through, as python.sh's `exec` did.

If the interpreter running THIS file is missing, cmd.exe fails with a non-2 exit, which is
non-blocking: rails off, never a lockout. `canopy doctor`'s Hook launch check reports it.

The hook runs in the launcher's interpreter (runpy, as `python <script>` would: `__main__`, its
argv, its own directory first on sys.path), never a second one: each Python start is costly on
Windows. The fail-closed rule therefore covers what Python can catch (any exit code, any
exception, a guard's stdout that cannot be written); a guard leaves with exactly its verdict
(`os._exit`, so no leftover thread or atexit handler can change it). What ends the process from
inside the guard — `os._exit`, a native crash — leaves with its own code, and a non-2 one is
non-blocking. A guard must not call `os._exit`. On POSIX, python.sh
never starts a second Python, so this is a Windows exec-form matter only. stdlib only.
"""
from __future__ import annotations

import os
import runpy
import sys
import traceback

BLOCK_HINT = "Run /canopy:canopy-doctor; if it persists, report the guard's error above."


def _say(message: object) -> None:
    """Best-effort report on stderr: a hook may have closed or replaced sys.stderr, and the
    launcher must still reach its verdict rather than crash (a crash is a non-2 exit: fail open).
    Falls back to fd 2 itself, which closing sys.stderr's Python object leaves open."""
    for stream in (sys.stderr, sys.__stderr__):
        try:
            print(message, file=stream)
            stream.flush()
            return
        except Exception:  # noqa: BLE001 — never let a report decide the exit
            continue
    try:
        os.write(2, (str(message) + "\n").encode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        pass


def _flush() -> bool:
    """Flush the hook's output; False when stdout could not be written (a guard's stdout can carry
    its decision, e.g. an "ask", so a guard whose answer was lost is blocked)."""
    ok = True
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:  # noqa: BLE001
            ok = ok and stream is not sys.stdout
    return ok


def _exit_code(code: object) -> int:
    """The status `python <script>` exits with for `SystemExit(code)`."""
    if code is None:
        return 0
    if isinstance(code, int):
        return int(code)
    _say(code)  # sys.exit("message"): the interpreter prints it and exits 1
    return 1


def run_script(script: str, args: list[str]) -> int:
    """Run `script` as `__main__` in this interpreter; its exit status, as a fresh `python
    <script> args` would give it (an uncaught exception prints its traceback and is 1)."""
    sys.argv = [script, *args]
    here = os.path.dirname(os.path.abspath(__file__))
    there = os.path.dirname(os.path.abspath(script))
    if sys.path and os.path.normcase(os.path.abspath(sys.path[0] or ".")) == os.path.normcase(here):
        sys.path[0] = there        # as `python <script>` sets it
    elif not getattr(sys.flags, "safe_path", False):
        sys.path.insert(0, there)  # sys.path[0] is something else: keep it
    try:
        runpy.run_path(script, run_name="__main__")
        rc = 0
    except SystemExit as exc:
        rc = _exit_code(exc.code)
    except BaseException:  # noqa: BLE001 — the hook's own failure, reported like the interpreter does
        try:
            _say(traceback.format_exc().rstrip())
        except BaseException:  # noqa: BLE001
            pass
        rc = 1
    if not _flush() and rc == 0:
        rc = 1  # its output (and with it a guard's answer) did not get out
    return rc


def main(argv: list[str]) -> int:
    guard = argv[:1] == ["--guard"]
    if guard:
        argv = argv[1:]
    if not argv:
        _say("canopy: hook_launch.py needs a hook script")
        return 2 if guard else 0
    script = argv[0]
    if not os.path.isfile(script):
        if guard:
            _say(f"canopy: the guard {script} is missing from its plugin version, so it did not "
                 f"check this tool call — blocking it rather than running unguarded. {BLOCK_HINT}")
            return 2
        _say(f"canopy: hook {script} not found — skipped")
        return 0
    rc = run_script(script, argv[1:])
    if not guard or rc in (0, 2):
        return rc
    _say(f"canopy: the guard {script} exited {rc} instead of answering allow (0) or block (2), "
         f"so it did not check this tool call — blocking it rather than running unguarded. "
         f"{BLOCK_HINT}")
    return 2


def _entry(argv: list[str]) -> None:
    guard = argv[:1] == ["--guard"]
    try:
        rc = main(argv)
    except BaseException:  # noqa: BLE001 — the launcher's own failure must not decide a guard
        rc = 2 if guard else 1
    if guard:
        # Leave with exactly the verdict: interpreter shutdown can still fail a flush or run a
        # hook's leftover thread or atexit handler, and either would change the exit code.
        _flush()
        os._exit(rc)
    sys.exit(rc)


if __name__ == "__main__":
    _entry(sys.argv[1:])
