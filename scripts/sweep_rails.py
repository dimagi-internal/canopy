#!/usr/bin/env python3
"""Run canopy's rails over every script the agents' plugins on this machine ship, and record that it was done.

    python3 scripts/sweep_rails.py            # try them, and record these rails as tried
    python3 scripts/sweep_rails.py --check    # were the rails as they are now tried? (what CI asks)

CI has no plugin but canopy's own, and canopy is public while most agents' repos are not, so CI cannot try the rails on
their scripts. It can tell that somebody did: a clean sweep writes the rails' fingerprint to `tests/rails_swept.json`,
and a pull request whose rails do not match it fails. The record holds the fingerprint and nothing about the plugins.
Two changes to the rails that merge into something neither was tried as fail the same way: sweep the merged rails.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import signal
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins" / "canopy"
RECORD = ROOT / "tests" / "rails_swept.json"
RAILS = ("agent-core/gating_guard.py", "agent-core/gating-baseline.json")
CACHE = Path.home() / ".claude" / "plugins" / "cache"
#: The hook is stopped long after this; a script that takes more on a quiet machine is one a rail stumbles on. It is
#: stopped there and named, so one that would take hours does not keep the others from being tried.
SLOW = 5.0
#: Fewer scripts than this is not the fleet: a machine with a plugin or two proves little.
ENOUGH = 100
#: Run before an agent starts (a session hook, a machine's setup), never by one: they write credentials, so the rails
#: are right to refuse them.
NOT_FOR_AGENTS = {"hal": {"cloud-session-start.sh", "cloud-setup.sh"}}
COMMAND = "python3 scripts/sweep_rails.py"


def fingerprint(plugin: Path = PLUGIN) -> str:
    """The rails as they are now. Line endings do not count, so a Windows checkout reads the same."""
    both = hashlib.sha256()
    for name in RAILS:
        both.update((plugin / name).read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return both.hexdigest()


def load_guard(plugin: Path = PLUGIN):
    """This checkout's rails. They look for their baseline in `CANOPY_PLUGIN_DIR` when it is set (`looking_in`)."""
    loader = importlib.machinery.SourceFileLoader("gating_guard_sweep", str(plugin / "agent-core" / "gating_guard.py"))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


@contextmanager
def looking_in(plugin: Path):
    """The rails read ``plugin``'s baseline in here, and the environment is as it was after."""
    before = os.environ.get("CANOPY_PLUGIN_DIR")
    os.environ["CANOPY_PLUGIN_DIR"] = str(plugin)
    try:
        yield
    finally:
        if before is None:
            del os.environ["CANOPY_PLUGIN_DIR"]
        else:
            os.environ["CANOPY_PLUGIN_DIR"] = before


class TooSlow(BaseException):
    """Not an Exception: the rails let a script through when one of them breaks, and would take this for that."""


@contextmanager
def time_limit(seconds: float):
    """Raise TooSlow in the work after ``seconds``, inside a regex too. No limit where there is no such signal (Windows)."""
    def stop(*_):
        raise TooSlow
    if not hasattr(signal, "setitimer") or seconds <= 0:
        yield
        return
    before = signal.signal(signal.SIGALRM, stop)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)


def scripts_of(folder: Path):
    """(script, the program that runs it) for every shell script, and every Python file made to be run: one that says so on
    its first line, or is where plugins keep what agents run (`python3 scripts/x.py` needs no first line)."""
    for path in sorted(folder.rglob("*")):
        if {"node_modules", ".git"} & set(path.parts) or path.is_symlink() or not path.is_file():
            continue
        with path.open("rb") as f:
            first = f.readline(80)
        ran_by = first.split()[-1] if first.startswith(b"#!") else b""
        if path.suffix == ".sh" or ran_by.endswith(b"sh"):
            yield path, "bash"
        elif (b"python" in first if first.startswith(b"#!") else
              path.suffix == ".py" and {"bin", "scripts"} & set(path.relative_to(folder).parts[:-1])):
            yield path, "python3"


def sweep(guard, cache: Path, work: Path, slow: float = SLOW) -> tuple[int, list[str]]:
    """How many scripts were tried, and each one its own agent could not run: the script, and why. Canopy's own
    are in tests/test_gating_script_contents.py, judged by the copy they ship with."""
    tried, stopped = 0, []
    for plugin in sorted(p for p in cache.glob("*/*") if p.is_dir() and p.name != "canopy"):
        repo = work / "agents" / plugin.name
        (repo / "config").mkdir(parents=True, exist_ok=True)
        (repo / "config" / "gating.json").write_text(json.dumps(
            {"slug": plugin.name, "channels": [], "approve": [], "deny": []}))
        for script, program in scripts_of(plugin):
            if script.name in NOT_FOR_AGENTS.get(plugin.name, ()):
                continue
            tried += 1
            began = time.monotonic()
            try:
                with time_limit(slow):
                    code, _, err = guard.run(str(repo), {
                        "tool_name": "Bash", "cwd": str(repo), "tool_input": {"command": f"{program} '{script}'"},
                        "permission_mode": "bypassPermissions"})
            except TooSlow:
                stopped.append(f"{script.relative_to(cache)}: the rails were still reading it and were stopped after {slow:g}s")
                continue
            took = time.monotonic() - began
            if code or took > slow:
                stopped.append(f"{script.relative_to(cache)}: "
                               + (err.strip() if code else f"the rails took {took:.1f}s"))
    return tried, stopped


def untried(record: Path = RECORD, plugin: Path = PLUGIN) -> str:
    """Why the rails as they are now do not count as tried, or ""."""
    try:
        recorded = json.loads(record.read_text(encoding="utf-8"))["rails_sha256"]
    except (OSError, ValueError, KeyError, TypeError):
        recorded = None
    if recorded == fingerprint(plugin):
        return ""
    return (f"the rails ({', '.join(RAILS)}) changed and were not tried on the scripts agents' plugins ship. On a machine "
            f"that has those plugins (a runner, or a laptop that runs agents), after merging main: `{COMMAND}`, then commit "
            f"{RECORD.relative_to(ROOT)}. It takes seconds and names each script the rails would stop.")


def main(argv: list[str] | None = None) -> int:
    args = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    args.add_argument("--check", action="store_true", help="only say whether the rails as they are now were tried")
    if args.parse_args(argv).check:
        why = untried()
        print(why or "these rails were tried")
        return 1 if why else 0
    before = fingerprint()
    with tempfile.TemporaryDirectory() as work, looking_in(PLUGIN):
        tried, stopped = sweep(load_guard(), CACHE, Path(work))
    if stopped:
        print("\n".join(stopped))
        print(f"\nthe rails stop {len(stopped)} of {tried} scripts agents run: nothing recorded")
        return 1
    if tried < ENOUGH:
        print(f"only {tried} scripts from agents' plugins here, under {ENOUGH}: nothing recorded. Run it on a machine that "
              "runs the fleet's agents.")
        return 1
    if fingerprint() != before:
        print("the rails changed while they were being tried: nothing recorded, run it again")
        return 1
    RECORD.write_text(json.dumps({"rails_sha256": before}, indent=2) + "\n", encoding="utf-8")
    print(f"the rails let all {tried} scripts run. Recorded in {RECORD.relative_to(ROOT)}: commit it with the change")
    return 0


if __name__ == "__main__":
    sys.exit(main())
