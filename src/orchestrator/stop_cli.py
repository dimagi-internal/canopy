"""`canopy stop <name>` — stop the processes THIS Claude Code session started, and no others.

After a test run times out, its browser or server is often still there. The ways to find it by hand are
each refused for good reason (`plugins/canopy/agent-core/gating-baseline.json`): `pkill -f` matches the
agent's own shell, a listing of command lines prints credentials, and a bare name also matches the other
sessions that run on the machine as the same user. This does it safely: Claude Code puts its session id in
the environment of every command it runs, and whatever that command starts inherits it.

    canopy stop chrome            stop what this session started whose command line has "chrome"
    canopy stop chrome --list     only say what that would be

It prints process ids, ages and program names, never a command line or an environment. The command calling
it, and everything above that, is never matched. Linux only: elsewhere another process's environment is not
readable this way.
"""
from __future__ import annotations

import os
import signal
import time
from dataclasses import dataclass
from pathlib import Path

import click

from orchestrator.secret_cli import SESSION_ENV

PROC = Path("/proc")
#: How long a process gets to finish by itself before it is killed.
GRACE_S = 3.0


@dataclass(frozen=True)
class Found:
    pid: int
    started: str  # clock ticks since boot: with the pid, names this process and not a later one
    name: str
    age: int


def _stat(pid: int) -> tuple[str, list[str]]:
    """(program name, the fields after it) of `/proc/<pid>/stat`; the name may hold spaces and brackets."""
    text = (PROC / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
    return text[text.index("(") + 1:text.rindex(")")], text[text.rindex(")") + 2:].split()


def _above(pid: int) -> set[int]:
    """`pid` and every process above it."""
    seen: set[int] = set()
    while pid > 0 and pid not in seen:
        seen.add(pid)
        try:
            pid = int(_stat(pid)[1][1])
        except (OSError, ValueError, IndexError):
            break
    return seen


def started_here(session_id: str, wanted: str) -> list[Found]:
    """This session's processes whose command line contains `wanted`, oldest first."""
    mark, spare = f"{SESSION_ENV}={session_id}".encode(), _above(os.getpid())
    uptime = float((PROC / "uptime").read_text(encoding="utf-8").split()[0])
    found = []
    for entry in PROC.iterdir():
        if not entry.name.isdigit() or int(entry.name) in spare:
            continue
        try:
            if mark not in (entry / "environ").read_bytes().split(b"\0"):
                continue
            words = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            name, fields = _stat(int(entry.name))
        except (OSError, ValueError):
            continue  # gone meanwhile, or another user's
        if fields[0] == "Z" or wanted not in words:
            continue
        age = int(uptime - int(fields[19]) / os.sysconf("SC_CLK_TCK"))
        found.append(Found(int(entry.name), fields[19], name, age))
    return sorted(found, key=lambda f: -f.age)


def _alive(f: Found) -> bool:
    try:
        _, fields = _stat(f.pid)
    except (OSError, ValueError):
        return False
    return fields[19] == f.started and fields[0] != "Z"


def _signal(found: list[Found], sig: int) -> None:
    for f in found:
        if _alive(f):
            try:
                os.kill(f.pid, sig)
            except OSError:
                pass


def stop(found: list[Found], grace: float = GRACE_S) -> list[Found]:
    """End them, by force after `grace` seconds. Returns those still there."""
    _signal(found, signal.SIGTERM)
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline and any(map(_alive, found)):
        time.sleep(0.1)
    _signal(found, signal.SIGKILL)
    time.sleep(0.1)
    return [f for f in found if _alive(f)]


@click.command("stop")
@click.argument("name")
@click.option("--list", "only_list", is_flag=True, help="Say what would be stopped, and stop nothing.")
def stop_cmd(name: str, only_list: bool):
    """Stop the processes this session started whose command line contains NAME.

    Other sessions' processes, and the shell you run this from, are never touched. Exit 0 also when there was
    nothing to stop; 1 when something could not be stopped.
    """
    session_id = (os.environ.get(SESSION_ENV) or "").strip()
    if not session_id:
        raise click.ClickException(f"not in a Claude Code session (no {SESSION_ENV}), so nothing here is known to be yours")
    if not name.strip():
        raise click.ClickException("name what to stop, e.g. `canopy stop chrome`")
    if not (PROC / "self" / "environ").exists():
        raise click.ClickException("works on Linux only. Here, stop the PID you started, or `pkill -x <exact name>`")
    found = started_here(session_id, name)
    if not found:
        click.echo(f"nothing this session started matches '{name}'")
        return
    left = [] if only_list else stop(found)
    for f in found:
        click.echo(f"{'running' if only_list else 'NOT stopped' if f in left else 'stopped'}  {f.pid}  {f.name}  ({f.age}s old)")
    if left:
        raise SystemExit(1)
