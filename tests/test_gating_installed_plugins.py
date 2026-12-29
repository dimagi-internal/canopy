"""The rails, run over every script the plugins on this machine ship.

A change to the rails passed this suite, went live, refused a script agents run and hung on four more: only canopy's own
scripts were tried. CI has no other plugin, so the sweep of real ones runs where agents work on the rails, a fleet
machine or a laptop, and is skipped elsewhere."""
import importlib.machinery
import importlib.util
import json
import time
from pathlib import Path

import pytest

PLUGIN = Path(__file__).parent.parent / "plugins" / "canopy"
CACHE = Path.home() / ".claude" / "plugins" / "cache"
#: The hook is stopped long after this; a script that takes more on a quiet machine is one a rail stumbles on.
SLOW = 5.0
#: Run before an agent starts (a session hook, a machine's setup), never by one: they write credentials, so the rails
#: are right to refuse them.
NOT_FOR_AGENTS = {"hal": {"cloud-session-start.sh", "cloud-setup.sh"}}


@pytest.fixture
def guard(monkeypatch):
    monkeypatch.setenv("CANOPY_PLUGIN_DIR", str(PLUGIN))
    loader = importlib.machinery.SourceFileLoader("gating_guard_installed_plugins", str(PLUGIN / "agent-core" / "gating_guard.py"))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def _shell_scripts(folder):
    for path in sorted(folder.rglob("*")):
        if {"node_modules", ".git"} & set(path.parts) or path.is_symlink() or not path.is_file():
            continue
        with path.open("rb") as f:
            first = f.readline(80)
        if path.suffix == ".sh" or (first.startswith(b"#!") and first.split()[-1].endswith(b"sh")):
            yield path


def _stopped(guard, cache, tmp_path, slow=SLOW):
    """Each plugin's shell scripts its own agent could not run: the script, and why. Canopy's own are in
    test_gating_script_contents.py, judged by the copy they ship with."""
    out = []
    for plugin in sorted(p for p in cache.glob("*/*") if p.is_dir() and p.name != "canopy"):
        repo = tmp_path / "agents" / plugin.name
        (repo / "config").mkdir(parents=True, exist_ok=True)
        (repo / "config" / "gating.json").write_text(json.dumps(
            {"slug": plugin.name, "channels": [], "approve": [], "deny": []}))
        for script in _shell_scripts(plugin):
            if script.name in NOT_FOR_AGENTS.get(plugin.name, ()):
                continue
            began = time.monotonic()
            code, _, err = guard.run(str(repo), {
                "tool_name": "Bash", "cwd": str(repo), "tool_input": {"command": f"bash '{script}'"},
                "permission_mode": "bypassPermissions"})
            took = time.monotonic() - began
            if code or took > slow:
                out.append(f"{script.relative_to(cache)}: " + (err.strip() if code else f"the rails took {took:.1f}s"))
    return out


def test_the_sweep_sees_a_refused_script_and_a_slow_one(guard, tmp_path):
    scripts = tmp_path / "cache" / "ace" / "ace" / "1.0" / "bin"
    scripts.mkdir(parents=True)
    (scripts / "land").write_text("#!/usr/bin/env bash\nps aux\n")
    (scripts / "fine.sh").write_text("echo hello\n")
    (scripts / "notes.txt").write_text("ps aux\n")
    found = _stopped(guard, tmp_path / "cache", tmp_path)
    assert len(found) == 1 and "/bin/land: " in found[0]
    assert len(_stopped(guard, tmp_path / "cache", tmp_path, slow=-1)) == 2


@pytest.mark.skipif(not CACHE.is_dir(), reason="no plugins are installed here")
def test_the_rails_let_installed_plugins_scripts_run(guard, tmp_path):
    assert not (found := _stopped(guard, CACHE, tmp_path)), "\n".join(found)
