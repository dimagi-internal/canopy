"""The fleet self-kill rails (agent-core/gating-baseline.json `always`): `pkill -f` and `kill`
fed by `pgrep -f`.

WHY THIS FILE EXISTS. `-f` matches a pattern against FULL command lines, and the shell Claude Code
runs a Bash call in carries the whole call on its own command line. So `pkill -f RidgeRally.x86_64;
./build.sh` kills the agent's own shell: exit 144, and the build (and any edit in the same call) is
silently dropped. Even a lone `pkill -f X` kills the calling shell (verified in a live session: exit
144). The safe spellings -- `pkill -x`, `pgrep -x`, the bracket trick `'[R]idgeRally'` -- must pass,
and so must every other use of pkill/pgrep/kill.

Drives the real engine (`gating_guard.subject_for` + `matches`) against the shipped baseline.
"""
import importlib.util
import json
from pathlib import Path

import pytest

AGENT_CORE = Path(__file__).parent.parent / "plugins" / "canopy" / "agent-core"
ALWAYS = json.loads((AGENT_CORE / "gating-baseline.json").read_text())["always"]
RAILS = [r for r in ALWAYS if "OWN shell" in r.get("message", "")]

_spec = importlib.util.spec_from_file_location("gating_guard", AGENT_CORE / "gating_guard.py")
engine = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(engine)


def blocks(cmd: str, tool: str = "Bash") -> bool:
    subject = engine.subject_for(tool, {"command": cmd})
    return any(engine.matches(r, tool, subject) for r in RAILS)


def test_the_rails_exist_for_everyone():
    assert len(RAILS) == 2
    for r in RAILS:
        assert "requires_path" not in r and not r.get("agent_only")
        for safe in ("pkill -x", "pgrep -x", "[R]idgeRally"):
            assert safe in r["message"]


@pytest.mark.parametrize("cmd", [
    "pkill -f RidgeRally.x86_64; ./build.sh",                 # the finding, verbatim
    "pkill -f RidgeRally.x86_64",                             # alone: still kills the shell
    "pkill -f 'node server.js' && npm start",
    'pkill -9 -f "uvicorn app:main"',
    "pkill -fl godot",
    "pkill --full chrome-headless",
    "sudo pkill -f gunicorn",
    "cd game && pkill -f RidgeRally || true",
    "if pgrep -x foo; then pkill -f foo; fi",
    "kill $(pgrep -f RidgeRally)",
    "kill -9 `pgrep -f RidgeRally`",
    "pgrep -f RidgeRally | xargs kill",
    "pgrep -f RidgeRally | xargs -r kill -9; ./build.sh",
])
def test_self_killing_forms_are_blocked(cmd):
    assert blocks(cmd)


@pytest.mark.parametrize("cmd", [
    "pkill -x RidgeRally.x86_64; ./build.sh",
    "pkill RidgeRally",                                       # name match, not the command line
    "pkill -f '[R]idgeRally'; ./build.sh",                    # the bracket trick
    'pkill -f "[u]vicorn app:main"',
    "pkill -f [R]idgeRally",
    "kill $(pgrep -x RidgeRally)",
    "pgrep -f RidgeRally",                                    # just looking
    "pgrep -fl node | head",
    "pgrep -f '[R]idge' | xargs kill",
    "killall -r Ridge",                                       # killall matches names only
    "kill 1234",
    "git commit -m 'stop using pkill -f in scripts'",         # a mention, not a statement
    "grep -rn 'pkill -f' docs/",
])
def test_safe_forms_and_mentions_pass(cmd):
    assert not blocks(cmd)


def test_powershell_parity():
    # pkill is a command, not shell syntax: the rail follows it into PowerShell (pwsh on a Mac).
    for r in RAILS:
        assert engine.tool_applies(r, "PowerShell")
    assert blocks("pkill -f RidgeRally; ./build.ps1", tool="PowerShell")
    assert not blocks("Stop-Process -Name RidgeRally", tool="PowerShell")
