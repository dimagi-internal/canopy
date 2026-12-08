#!/usr/bin/env python3
"""Launch a canopy hook on Windows exec form — python.sh's job, without `sh`.

    <python> hook_launch.py [--guard] <script.py> [args...]

On a Windows box where `sh` does not run, the fleet updater installs hooks.json in `cmd.exe`
exec form (see fleet_session_start_update.py, "Windows: hooks.json in exec form"), each line
`if exist <this file> <python> <this file> [--guard] <script> [args]`. The `if exist` makes a
session that outlives its version dir exit 0, as `sh` failing to find python.sh did; so when
this file runs, its version dir is there.

--guard: the guard must answer 0 (allow) or 2 (block); any other exit, an uncaught exception,
an answer on stdout that could not be written, or a guard script missing from a version dir
that exists, becomes 2 with the reason — python.sh's fail-closed rule. Without --guard a
missing script is skipped and the hook's own exit code passes through, as python.sh's `exec` did.

If the interpreter running THIS file is missing, cmd.exe fails with a non-2 exit, which is
non-blocking: rails off, never a lockout. `canopy doctor`'s Hook launch check reports it.

The hook runs in the launcher's interpreter (runpy, as `__main__`, with its argv and its own
directory first on sys.path), never a second one: each Python start is costly on Windows.
The launcher then leaves with the guard's verdict through `os._exit`, so no leftover thread or
atexit handler can change it. A guard that itself calls `os._exit`, or crashes natively, leaves
with its own code instead (a non-2 one is non-blocking), so a guard must not call `os._exit`,
and must not leave work to atexit handlers or background threads, which never run.
python.sh never starts a second Python, so none of this applies on POSIX. stdlib only.
"""
from __future__ import annotations

import os
import runpy
import sys
import traceback

BLOCK_HINT = "Run /canopy:canopy-doctor; if it persists, report the guard's error above."


def _say(message: object) -> None:
    """Report on the process's real stderr, whatever the hook did to `sys.stderr`; never raises,
    so a report can never decide the exit."""
    text = f"{message}\n"
    try:
        sys.__stderr__.write(text)
        sys.__stderr__.flush()
        return
    except Exception:  # noqa: BLE001 — closed or missing: fall back to the descriptor
        pass
    try:
        os.write(2, text.encode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        pass


def _flush() -> bool:
    """Flush the hook's output, the real streams included (os._exit skips the interpreter's own
    flush). False when stdout could not be written: a guard's answer can be on it (an "ask")."""
    for err in {id(s): s for s in (sys.stderr, sys.__stderr__) if s is not None}.values():
        try:
            err.flush()
        except BaseException:  # noqa: BLE001 — stderr is only diagnostics; a hook's stream may raise anything
            pass
    ok = True
    for out in {id(s): s for s in (sys.stdout, sys.__stdout__) if s is not None}.values():
        try:
            if getattr(out, "closed", False) is True:
                continue           # closed by the hook, which flushed it; as `python` skips it
            out.flush()
        except BaseException:  # noqa: BLE001
            ok = False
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
    """Run `script` as `__main__` in this interpreter and return its exit status: SystemExit's
    code as the interpreter maps it, 1 for an uncaught exception (traceback on stderr), and 1 for
    a clean finish whose stdout could not be written."""
    sys.argv = [script, *args]
    there = os.path.dirname(os.path.abspath(script))
    here = os.path.dirname(os.path.abspath(__file__))
    if sys.path and os.path.normcase(os.path.abspath(sys.path[0] or ".")) == os.path.normcase(here):
        sys.path[0] = there        # as `python <script>` sets it
    else:
        sys.path.insert(0, there)  # started with -P/-I: keep the first entry (it may be the stdlib)
    try:
        runpy.run_path(script, run_name="__main__")
        rc = 0
    except SystemExit as exc:
        rc = _exit_code(exc.code)
    except BaseException:  # noqa: BLE001 — the hook's own failure, reported like the interpreter does
        try:
            _say(traceback.format_exc().rstrip())
        except BaseException:  # noqa: BLE001 — e.g. MemoryError while formatting
            pass
        rc = 1
    if not _flush() and rc == 0:
        rc = 1
    return rc


def main(argv: list[str], guard: bool) -> int:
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
    if guard:
        argv = argv[1:]
    try:
        rc = main(argv, guard)
    except BaseException:  # noqa: BLE001 — the launcher's own failure must not decide a guard
        rc = 2 if guard else 1
        try:
            _say(f"canopy: hook_launch.py failed:\n{traceback.format_exc().rstrip()}"
                 + (f"\nBlocking this tool call rather than running unguarded. {BLOCK_HINT}" if guard else ""))
        except BaseException:  # noqa: BLE001
            pass
    if guard:
        try:
            if not _flush() and rc == 0:
                rc = 2
        except BaseException:  # noqa: BLE001 — e.g. Ctrl+C here: still leave with a verdict
            rc = 2
        os._exit(rc)
    sys.exit(rc)


if __name__ == "__main__":
    _entry(sys.argv[1:])
