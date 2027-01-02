"""`canopy long -- <command>` — a command that outlives the Bash call it was started in.

A Bash call is cut at its time limit, and a whole test suite cut there has no result: it ran for nothing and is run
again in parts. This starts the command on its own, keeps what it prints in a file, and waits for it. When the wait is
over first, the same command (or `--ask <id>`) asks again.

    canopy long -- uv run pytest -q           start it, or ask about the one that runs in this folder
    canopy long -- bash -c 'make && make check'   more than one command
    canopy long --ask 3f9a2b71c0              ask from any folder; prints a finished one again
    canopy long --stop 3f9a2b71c0             end it

Exit: 0 it passed · 1 it failed · 3 still running, ask again · 4 no result: stopped, killed, over its limit, or lost
with the machine. 4 is never a pass and never a failure of the tests.

A failure inside a pipe counts with `bash -c`, also behind `X=1`, `env`, `timeout`, `nice`, `nohup`. Anywhere else (`sh -c`, a
script) the shell says only how the last command of a pipe ended.

One command in one folder with the same environment runs once at a time, whoever asks. Once its result was shown, the same command runs it anew.
Each run is a folder in ~/.canopy/long: `run.json`, `output.log`, `result.json`, and `alive`, a file the run keeps locked. The
lock goes with its processes, however they end, so "no lock and no result" is a lost run.

The rails judge the command after `--` as if it stood alone: on the Bash call (`agent-core/gating_guard.py`, `_apart`), and
again here on the exact words before anything starts (`_refusal`). Refused: exit 2, with the rail's words.
"""
from __future__ import annotations

import contextlib
import hashlib
import itertools
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import time
from pathlib import Path

import click

from orchestrator import rails_cli

try:
    import fcntl
except ImportError:  # Windows: the command says so, nothing else breaks
    fcntl = None

ROOT = Path.home() / ".canopy" / "long"
PASSED, FAILED, REFUSED, RUNNING, NO_RESULT = 0, 1, 2, 3, 4
MAX_WAIT = 270
LIMIT_MINUTES, MAX_LIMIT_MINUTES = 60, 240
#: A result nobody was shown is given to the next who asks only this long: later it is about other code.
FRESH = 3600
KEPT = 2 * 86400
#: How long a command has to end after it was asked to.
GRACE = 10
TAIL_LINES, TAIL_CHARS = 40, 8000


def _default_wait() -> int:
    """Seconds to wait that fit in a Bash call which names no time limit of its own."""
    try:
        call = int(os.environ.get("BASH_DEFAULT_TIMEOUT_MS") or 120_000) // 1000
    except ValueError:
        call = 120
    return max(10, min(240, call - 20))


def _read(path: Path) -> dict:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _write(path: Path, doc: dict) -> None:
    """Whole or not at all: a half-written result must not read as one."""
    new = path.with_suffix(".new")
    new.write_text(json.dumps(doc), encoding="utf-8")
    os.replace(new, path)


@contextlib.contextmanager
def _only_one(run: Path):
    """Two calls that start the same thing at once take turns."""
    with open(run.with_suffix(".lock"), "w", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


def _alive(run: Path) -> bool:
    try:
        with open(run / "alive", encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        pass
    return False


def _end(group: int, how: int = signal.SIGTERM) -> None:
    with contextlib.suppress(OSError):
        os.killpg(group, how)


def _files_now(cwd: str) -> str:
    """A mark that changes when the code in this folder does; "" outside a git checkout."""
    try:
        said = [subprocess.run(["git", "--no-optional-locks", *args], cwd=cwd, capture_output=True, timeout=20, check=True).stdout
                for args in (["rev-parse", "HEAD"], ["status", "--porcelain"], ["diff", "HEAD"],
                             ["ls-files", "--others", "--exclude-standard", "-z", "--full-name", ":/"], ["rev-parse", "--show-toplevel"])]
    except (OSError, subprocess.SubprocessError):
        return ""
    *said, new, top = said
    for name in filter(None, new.split(b"\0")):       # git does not say when a file it does not follow changes
        with contextlib.suppress(OSError):
            about = os.stat(os.path.join(top.rstrip(b"\n"), name))
            said.append(b"%s %d %d" % (name, about.st_size, about.st_mtime_ns))
    return hashlib.sha256(b"\0".join(said)).hexdigest()


def _state(run: Path) -> tuple[str, dict]:
    """("none" | "running" | "done" | "lost", its result)."""
    if not (about := _read(run / "run.json")):
        return "none", {}
    alive = _alive(run)
    if result := _read(run / "result.json"):        # read after the lock, which is let go after it is written
        return "done", result
    if not alive:
        return "lost", {}
    if time.time() > about["started"] + about["limit"] * 60 + 3 * GRACE and about.get("group"):
        _end(about["group"], signal.SIGKILL)        # what watched it is gone, and it runs on
    return "running", {}


# ── the run itself ──

def _start(run: Path, words: list[str], cwd: str, limit: int) -> None:
    shutil.rmtree(run, ignore_errors=True)
    run.mkdir(mode=0o700)
    (run / "output.log").touch(mode=0o600)
    about = {"command": words, "cwd": cwd, "started": time.time(), "limit": limit, "files": _files_now(cwd),
             "session": os.environ.get("CLAUDE_CODE_SESSION_ID", "")}
    lock = os.open(run / "alive", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX)
    _write(run / "run.json", about)
    # Twice, so that the run is nobody's child: a cut call ends the processes below it too.
    if child := os.fork():
        os.close(lock)
        os.waitpid(child, 0)
        return
    try:
        os.setsid()
        if os.fork() == 0:
            null = os.open(os.devnull, os.O_RDWR)
            for fd in (0, 1, 2):
                os.dup2(null, fd)
            # Nothing of the caller's stays open, least of all the lock of `_only_one`.
            os.closerange(3, lock)
            os.closerange(lock + 1, 1024)
            _watch(run, about, lock)
    finally:
        os._exit(0)


def _watch(run: Path, about: dict, lock: int) -> None:
    """Run the command to its end or its limit, and write down how it ended."""
    with open(run / "output.log", "ab") as out:
        try:
            # It holds the lock too: should this process be killed, the command still counts as running while it does.
            command = subprocess.Popen(about["command"], cwd=about["cwd"], stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                                       start_new_session=True, pass_fds=(lock,), env={"PYTHONUNBUFFERED": "1", **os.environ})
        except OSError as exc:
            out.write(f"canopy long: could not start it: {exc}\n".encode())
            _write(run / "result.json", {"code": 127, "ended": time.time()})
            return
    _write(run / "run.json", {**about, "group": command.pid})
    over = ""
    try:
        code = command.wait(about["limit"] * 60)
    except subprocess.TimeoutExpired:
        over = f"it was stopped at its limit of {about['limit']} minutes"
        _end(command.pid)
        try:
            code = command.wait(GRACE)
        except subprocess.TimeoutExpired:
            _end(command.pid, signal.SIGKILL)
            code = command.wait()
    _end(command.pid)       # what it left behind in its own group
    if (run / "stopped").exists():
        over = "it was stopped with --stop"
    elif not over and (by := -code if code < 0 else code - 128 if code in (128 + 9, 128 + 15) else 0):
        over = f"it was killed (signal {by}" + (", often for want of memory)" if by == 9 else ")")
    _write(run / "result.json", {"code": code, "ended": time.time(), "over": over})


# ── what is told ──

def _tail(run: Path, lines: int) -> str:
    try:
        with open(run / "output.log", "rb") as fh:
            fh.seek(max(0, os.fstat(fh.fileno()).st_size - 4 * TAIL_CHARS))
            text = fh.read().decode("utf-8", "replace")
    except OSError:
        return ""
    return "\n".join(text.rstrip().splitlines()[-lines:])[-TAIL_CHARS:]


def _minutes(seconds: float) -> str:
    return f"{int(seconds) // 60}m{int(seconds) % 60:02d}s"


def _tell(run: Path) -> int:
    """Print how it stands, the verdict last (a caller often cuts the output to its last lines); the exit code."""
    state, result = _state(run)
    about = _read(run / "run.json")
    name, log = f"`{shlex.join(about['command'])}` in {about['cwd']}", run / "output.log"
    if text := _tail(run, 5 if state == "running" else TAIL_LINES):
        click.echo(text)
    click.echo(f"canopy long: all it printed: {log}")
    if about["files"] and _files_now(about["cwd"]) != about["files"]:
        click.echo("canopy long: the files in that folder changed after it started, so this may not be about them as they are now.")
    if state == "running":
        quiet = time.time() - log.stat().st_mtime
        click.echo(f"canopy long: STILL RUNNING after {_minutes(time.time() - about['started'])}, its last output {_minutes(quiet)} ago: "
                   f"{name}. Ask again: canopy long --ask {run.name} (to end it: --stop {run.name})")
        return RUNNING
    (run / "told").touch()
    again = "the same `canopy long` command starts it again."
    if state == "lost":
        click.echo(f"canopy long: LOST, no result: its processes are gone (killed, or the machine restarted): {name}. It did not pass; {again}")
        return NO_RESULT
    took = _minutes(result["ended"] - about["started"])
    if result.get("over"):
        click.echo(f"canopy long: NO RESULT: {result['over']}, after {took}: {name}. It did not pass; {again}")
        return NO_RESULT
    verdict = "PASSED" if result["code"] == 0 else f"FAILED (exit {result['code']})"
    ago = time.time() - result["ended"]
    click.echo(f"canopy long: {verdict} in {took}{f', {_minutes(ago)} ago' if ago > 60 else ''}: {name}")
    return PASSED if result["code"] == 0 else FAILED


def _wait(run: Path, seconds: float) -> None:
    until = time.monotonic() + seconds
    while _state(run)[0] == "running" and time.monotonic() < until:
        time.sleep(0.5)


def _stop(run: Path) -> None:
    group = _read(run / "run.json").get("group")
    if _state(run)[0] != "running" or not group:
        return
    (run / "stopped").touch()
    _end(group)
    _wait(run, GRACE)
    if _state(run)[0] == "running":
        _end(group, signal.SIGKILL)
        _wait(run, 2)


def _forget_old() -> None:
    for run in ROOT.iterdir():
        with contextlib.suppress(OSError):
            if run.is_dir() and time.time() - (run / "output.log").stat().st_mtime > KEPT and _state(run)[0] != "running":
                shutil.rmtree(run, ignore_errors=True)


#: What starts another command and leaves its words as they are.
_BEFORE_BASH = {"env", "timeout", "nice", "nohup", "stdbuf", "setsid"}


def _argv(words: list[str]) -> list[str]:
    """`words` as they are started: `X=1 cmd` as the shell reads it, and `bash -c` with a failure inside a pipe counted."""
    if "=" in words[0] and words[0].partition("=")[0].isidentifier():
        words = ["env", *words]
    at = next((i for i, w in enumerate(words) if os.path.basename(w) == "bash"), None)
    if at is not None and (at == 0 or os.path.basename(words[0]) in _BEFORE_BASH):
        options = itertools.takewhile(lambda w: w.startswith("-"), words[at + 1:])
        if any(re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", w) for w in options):
            return [*words[:at + 1], "-o", "pipefail", *words[at + 1:]]
    return words


#: Names that differ between two calls that mean the same: the shell's own, Claude Code's, and which turn this is.
_PASSING = re.compile(r"_|PWD|OLDPWD|SHLVL|COLUMNS|LINES|TERM(?:_\w+)?|AI_AGENT|CLAUDE\w*|CANOPY_(?:CALLER|REQUESTED_BY|ON_USE_FILE|TURN_\w+)")


def _id(cwd: str, words: list[str]) -> str:
    """One name for the same words in the same folder with the same settings. A hash: no value is kept."""
    settings = [f"{k}={v}" for k, v in sorted(os.environ.items()) if not _PASSING.fullmatch(k)]
    return hashlib.sha256("\0".join([cwd, *words, "", *settings]).encode("utf-8", "surrogateescape")).hexdigest()[:10]


#: The rails that judge what a command may do. The others judge how a call waits, and this one's wait is its own.
RAILS = ("gating_guard.py", "profile_guard.py")


def _forms(words: list[str]) -> list[str]:
    """`words` as a shell call: whole, without `env X=1`, `timeout 9` before them, and the text a shell in them is given. A
    rail that looks for a command where a command begins sees it in one of these."""
    bare = list(words)
    while len(bare) > 1 and (os.path.basename(bare[0]) in _BEFORE_BASH or re.match(r"-|\w+=|[\d.]+[smhd]?$", bare[0])):
        bare.pop(0)
    text = []
    if os.path.basename(bare[0]) in ("bash", "sh", "zsh", "dash", "ksh"):
        given = next((i for i, w in enumerate(bare) if re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", w)), len(bare))
        text = bare[given + 1:given + 2]
    return list(dict.fromkeys([shlex.join(words), shlex.join(bare), *text]))


def _refusal(words: list[str], cwd: str) -> str:
    """Why canopy's rails refuse these words, or "". Asked here, where the words are exact: the rails on the Bash call read
    them out of its text, and a text can always be spelled in one more way."""
    session = os.environ.get(rails_cli.SESSION_ENV, "").strip()
    in_turn = any(os.environ.get(k) for k in ("CANOPY_TURN_ID", "CANOPY_AGENT", "CANOPY_AGENT_SLUG", "CANOPY_ONE_SHOT_TURN")) \
        or "CANOPY_REQUESTED_BY" in os.environ
    if not session and not in_turn:
        return ""           # a person's own terminal, which has no rails
    unasked = "canopy's rails could not be asked about this command, and in an agent's turn nothing runs without them" if in_turn else ""
    plugin = rails_cli._installed_plugin_dir(Path.home())
    try:
        hooks = [h for h in rails_cli.hooks_for(plugin, "Bash") if rails_cli._name(h) in RAILS] if plugin else []
    except (OSError, ValueError, KeyError):
        hooks = []
    if {rails_cli._name(h) for h in hooks} != set(RAILS):
        return unasked and f"{unasked} (no canopy plugin with them is installed here)"
    log = rails_cli.transcript_of(session)
    # Another mode than a runner's: there a rail may correct a call instead of refusing it, and these words stay as they are.
    payload = {"session_id": session, "transcript_path": log, "cwd": cwd, "permission_mode": "default", "hook_event_name": "PreToolUse",
               "tool_name": "Bash", "tool_use_id": "toolu_canopy_long"}
    for command, hook in itertools.product(_forms(words), hooks):
        kind, said = rails_cli.ask(hook, plugin, {**payload, "tool_input": {"command": command}}, rails_cli.start_folder(log) or cwd)
        if kind == "refused":
            return said or f"{rails_cli._name(hook)} refuses it"
        if kind == "asks":
            return f"it needs a person's yes first, which a run of its own cannot wait for: {said}"
        if kind == "broke" and unasked:
            return f"{unasked} ({rails_cli._name(hook)}: {said})"
    return ""


@click.command("long", context_settings={"ignore_unknown_options": True, "allow_interspersed_args": False})
@click.option("--ask", metavar="ID", help="Wait for that run, or print its result again.")
@click.option("--stop", metavar="ID", help="End that run.")
@click.option("--limit", default=LIMIT_MINUTES, show_default=True, type=click.IntRange(1, MAX_LIMIT_MINUTES),
              help="Minutes after which it is ended.")
@click.option("--seconds", default=None, type=click.IntRange(0, MAX_WAIT),
              help="How long this call waits. Default: what fits in a Bash call, 240 at most.")
@click.argument("command", nargs=-1, type=click.UNPROCESSED)
def long_cmd(ask, stop, limit, seconds, command):
    """Run a long command (a whole test suite) so that no cut call loses it.

    \b
    canopy long -- uv run pytest -q    start it, or ask about the one running here
    canopy long --ask ID               ask again, from any folder
    Exit: 0 passed, 1 failed, 2 refused by a rail, 3 still running (ask again), 4 no result (stopped, killed, lost).
    """
    if fcntl is None:
        raise click.UsageError("not available on Windows")
    if sum(map(bool, (ask, stop, command))) != 1:
        raise click.UsageError("give a command after `--`, or --ask ID, or --stop ID")
    if command and command[0].startswith("-"):
        raise click.UsageError(f"no such option: {command[0]}")
    if command and len(command) == 1 and " " in command[0]:
        raise click.UsageError("give the command as words, not as one quoted text; for more than one: -- bash -c '…'")
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    seconds = _default_wait() if seconds is None else seconds
    if ask or stop:
        run = ROOT / (ask or stop)
        if run.parent != ROOT or _state(run)[0] == "none":
            click.echo(f"canopy long: no run {ask or stop} on this machine. `canopy long -- <command>` starts one.", err=True)
            raise SystemExit(NO_RESULT)
        if stop:
            _stop(run)
        else:
            _wait(run, seconds)
        raise SystemExit(_tell(run))
    words, cwd = _argv(list(command)), os.path.realpath(os.getcwd())
    if said := _refusal(words, cwd):
        click.echo(f"canopy long: NOT STARTED: {said}", err=True)
        raise SystemExit(REFUSED)
    run = ROOT / _id(cwd, words)
    with _only_one(run):
        state, result = _state(run)
        unseen = state in ("done", "lost") and not (run / "told").exists() \
            and time.time() - (result.get("ended") or _read(run / "run.json")["started"]) < FRESH
        if state != "running" and not unseen:
            _forget_old()
            for other in ROOT.glob("*/run.json"):
                about = _read(other)
                if about.get("command") == words and about.get("cwd") == cwd and other.parent != run and _state(other.parent)[0] == "running":
                    click.echo(f"canopy long: the same command runs here with another environment (id {other.parent.name}); this is a run of its own", err=True)
            _start(run, words, cwd, limit)
            click.echo(f"canopy long: started, for {limit} minutes at most (id {run.name})", err=True)
    _wait(run, seconds)
    raise SystemExit(_tell(run))
