#!/usr/bin/env python3
"""Run canopy's rails over every script the agents' plugins on this machine ship, and record that it was done.

    python3 scripts/sweep_rails.py            # try them, and record these rails as tried
    python3 scripts/sweep_rails.py --check    # were the rails as they are now tried? (what CI asks)

CI has no plugin but canopy's own, and canopy is public while most agents' repos are not, so CI cannot try the rails on
their scripts. It can tell that somebody did: a clean sweep leaves a file in `tests/rails_swept/`, named by the
fingerprint of the rails it tried and holding nothing about the plugins, and rails without one fail.

What merges is seldom what one branch holds, so a sweep also tries these rails merged with main and with every open pull
request that changes the rails, in each combination, and records each. Whichever merges first, the other's result was
then tried already. Each is a file of its own, so two changes never conflict in the record. Rails that merge into
something nobody tried still fail: sweep again, there is no need to merge main first.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.machinery
import importlib.util
import itertools
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins" / "canopy"
#: One file for each version of the rails that was tried, named by its fingerprint.
RECORDS = ROOT / "tests" / "rails_swept"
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
BASE = "main"
#: Open pull requests tried in every combination. Each one more doubles the sweeps, of some seven seconds each.
TOGETHER = 3
NOT_TOGETHER = "not recorded. Yours passes without it: whichever merges second must be put right first, and CI is red until it is"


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


def untried(records: Path | None = None, plugin: Path | None = None) -> str:
    """Why the rails as they are now do not count as tried, or ""."""
    records = records or RECORDS
    if (records / fingerprint(plugin or PLUGIN)).is_file():
        return ""
    return (f"the rails ({', '.join(RAILS)}) as they are here were not tried on the scripts agents' plugins ship: they changed, "
            "or merged with another change nobody tried them with. On a machine that has those plugins (a runner, or a laptop "
            f"that runs agents): `{COMMAND}`, then commit tests/rails_swept/. It tries them merged with main too, so "
            "there is no need to merge main first. It takes a minute at most and names each script the rails would stop.")


class NotMerged(Exception):
    """Another version of the rails could not be read, or does not merge with these."""


def _run(*args: str) -> bytes:
    try:
        r = subprocess.run(args, capture_output=True, cwd=ROOT, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise NotMerged(str(exc)) from exc
    if r.returncode:
        raise NotMerged((r.stderr or r.stdout).decode("utf-8", "replace").strip()[:200] or f"{args[0]} exited {r.returncode}")
    return r.stdout


def _at(commit: str) -> dict:
    """The rails at a commit."""
    return {name: _run("git", "show", f"{commit}:{(PLUGIN / name).relative_to(ROOT).as_posix()}") for name in RAILS}


def merged(ours: dict, base: dict, theirs: dict, work: Path) -> dict:
    """``ours`` with what changed from ``base`` to ``theirs`` put in, as git merges it."""
    out = {}
    for name in RAILS:
        files = []
        for side, rails in (("ours", ours), ("base", base), ("theirs", theirs)):
            files.append(work / side)
            files[-1].write_bytes(rails[name].replace(b"\r\n", b"\n"))
        out[name] = _run("git", "merge-file", "-p", "--quiet", *map(str, files))
    return out


def open_rail_changes() -> list[tuple[str, str]]:
    """(what to call it, its commit) of each other open pull request that changes the rails, oldest first. Only from this
    repository's own branches: trying rails runs them, and anybody may open a pull request from a fork."""
    found = json.loads(_run("gh", "pr", "list", "--state", "open", "--base", BASE, "--limit", "100", "--json",
                            "number,headRefName,headRefOid,isCrossRepository,files"))
    here = _run("git", "branch", "--show-current").decode().strip()
    paths = {(PLUGIN / name).relative_to(ROOT).as_posix() for name in RAILS}
    return [(f"#{pr['number']}", pr["headRefOid"]) for pr in sorted(found, key=lambda pr: pr["number"])
            if not pr["isCrossRepository"] and pr["headRefName"] != here and paths & {f["path"] for f in pr["files"]}]


def results(work: Path, say=print) -> list[tuple[str, dict]]:
    """(what it is, the rails) of what a merge of these may give: these as they are, merged with main, and that with each
    combination of the other open changes. One that cannot be made is said, and left to the check in CI."""
    ours = {name: (PLUGIN / name).read_bytes() for name in RAILS}
    out = [("as they are here", ours)]
    try:
        _run("git", "fetch", "--quiet", "origin", BASE)
        main = _run("git", "rev-parse", "FETCH_HEAD").decode().strip()
        fork = _run("git", "merge-base", "HEAD", main).decode().strip()
        on_main = merged(ours, _at(fork), _at(main), work)
    except NotMerged as exc:
        say(f"not tried merged with {BASE}: {exc or 'they conflict'}")
        return out
    out.append((f"merged with {BASE}", on_main))
    try:
        others = open_rail_changes()
    except (NotMerged, ValueError) as exc:
        say(f"not tried with the other open changes to the rails, which could not be listed: {exc}")
        return out
    if len(others) > TOGETHER:
        say(f"not tried with {', '.join(name for name, _ in others[TOGETHER:])}: more than {TOGETHER} open changes to the rails")
    changes = []
    for name, head in others[:TOGETHER]:
        try:
            _run("git", "fetch", "--quiet", "origin", f"refs/pull/{name[1:]}/head")
            changes.append((name, _at(_run("git", "merge-base", main, head).decode().strip()), _at(head)))
        except NotMerged as exc:
            say(f"not tried with {name}: {exc}")
    for size in range(1, len(changes) + 1):
        for some in itertools.combinations(changes, size):
            what, rails = " and ".join(name for name, _, _ in some), on_main
            try:
                for _, base, theirs in some:
                    rails = merged(rails, base, theirs, work)
            except NotMerged:
                say(f"not tried with {what}: they conflict, so whichever merges second is merged by hand and swept again")
                continue
            out.append((f"merged with {BASE} and {what}", rails))
    return out


class Crashed(Exception):
    """Rails that do not load, or that break on a script."""


def try_rails(rails: dict, work: Path) -> tuple[str, int, list[str]]:
    """(the fingerprint, how many scripts were tried, those the rails stop), or Crashed."""
    plugin = work / "plugin"
    (plugin / "agent-core").mkdir(parents=True)
    for name in RAILS:
        (plugin / name).write_bytes(rails[name])
    try:
        json.loads(rails[RAILS[1]])         # rails without a baseline let everything through
        with looking_in(plugin):
            with time_limit(SLOW):
                guard = load_guard(plugin)
            return (fingerprint(plugin), *sweep(guard, CACHE, work))
    except (Exception, SystemExit, TooSlow) as exc:     # another change's code may do anything
        raise Crashed(f"{type(exc).__name__}: {exc}"[:300]) from exc


def main(argv: list[str] | None = None) -> int:
    args = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    args.add_argument("--check", action="store_true", help="only say whether the rails as they are now were tried")
    if args.parse_args(argv).check:
        why = untried()
        print(why or "these rails were tried")
        return 1 if why else 0
    done: dict = {}
    with tempfile.TemporaryDirectory() as tmp:
        for i, (what, rails) in enumerate(results(Path(tmp))):
            key = tuple(rails[name].replace(b"\r\n", b"\n") for name in RAILS)
            if key in done:
                continue
            done[key] = ""
            work = Path(tmp) / str(i)
            work.mkdir()
            try:
                print_, tried, stopped = try_rails(rails, work)
            except Crashed as exc:
                print(f"the rails {what} crash ({exc}): " + ("nothing recorded" if i < 2 else NOT_TOGETHER))
                if i < 2:
                    return 1
                continue
            if stopped:
                print("\n".join(stopped))
                print(f"\nthe rails {what} stop {len(stopped)} of {tried} scripts agents run: "
                      + ("nothing recorded" if i < 2 else NOT_TOGETHER))
                if i < 2:
                    return 1
                continue
            if tried < ENOUGH:
                print(f"only {tried} scripts from agents' plugins here, under {ENOUGH}: nothing recorded. Run it on a machine that "
                      "runs the fleet's agents.")
                return 1
            done[key] = print_
            print(f"the rails {what} let all {tried} scripts run")
    prints = set(filter(None, done.values()))
    if fingerprint(PLUGIN) not in prints:
        print("the rails changed while they were being tried: nothing recorded, run it again")
        return 1
    RECORDS.mkdir(parents=True, exist_ok=True)
    for old in RECORDS.iterdir():
        if old.name not in prints:
            old.unlink()
    for name in prints:     # git takes files that say the same for one that moved, so each says its own name
        (RECORDS / name).write_text(name + "\n", encoding="utf-8")
    print(f"Recorded in {RECORDS.relative_to(ROOT).as_posix()}/: commit it with the change")
    return 0


if __name__ == "__main__":
    sys.exit(main())
