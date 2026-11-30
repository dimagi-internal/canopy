"""The fleet zsh-NOMATCH rail (agent-core/gating-baseline.json `always`).

WHY THIS FILE EXISTS. On a macOS runner the Bash tool runs zsh, whose NOMATCH option makes a glob
word that matches no file fatal to the WHOLE command: `grep -r --include=*.md`, `gh api
repos/x?per_page=5` and `curl https://h/p?a=1` all died with `no matches found` (7 sessions). The
rail matches only words whose glob is meant for the PROGRAM; the quoted spellings, and globs meant for
the shell, pass.
"""
import importlib.util
import json
from pathlib import Path

import pytest

AGENT_CORE = Path(__file__).parent.parent / "plugins" / "canopy" / "agent-core"
ALWAYS = json.loads((AGENT_CORE / "gating-baseline.json").read_text())["always"]
RAILS = [r for r in ALWAYS if "no matches found" in r.get("message", "")]

_spec = importlib.util.spec_from_file_location("gating_guard", AGENT_CORE / "gating_guard.py")
engine = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(engine)
REAL_IS_ZSH = engine.bash_tool_is_zsh


@pytest.fixture(autouse=True)
def zsh(monkeypatch):
    """A Mac: the Bash tool runs zsh."""
    monkeypatch.setattr(engine, "bash_tool_is_zsh", lambda env=None: True)


def blocks(cmd: str, tool: str = "Bash") -> bool:
    subject = engine.subject_for(tool, {"command": cmd})
    return any(engine.matches(r, tool, subject) for r in RAILS)


def test_the_rail_exists_and_is_about_the_shell():
    assert len(RAILS) == 1
    assert RAILS[0].get("bash_only") is True and RAILS[0].get("zsh_only") is True
    assert "requires_path" not in RAILS[0]
    assert not engine.tool_applies(RAILS[0], "PowerShell")


@pytest.mark.parametrize("cmd", [
    "grep -rn foo --include=*.md .",
    "grep -r --include=*.py --exclude-dir=node_modules TODO src",
    "rg x; grep -r --exclude=*.min.js y .",
    "gh api repos/dimagi/canopy/pulls?per_page=5",
    "gh api repos/o/r/actions/runs?status=failure&per_page=3 --jq '.workflow_runs[0].id'",
    "curl -s https://example.org/api/items?limit=5",
    "cd x && curl -fsS http://localhost:8000/health?verbose=1",
])
def test_unquoted_program_globs_are_blocked(cmd):
    assert blocks(cmd)


@pytest.mark.parametrize("cmd", [
    "grep -rn foo --include='*.md' .",
    'grep -rn foo --include="*.md" .',
    "grep -rn foo --include=\\*.md .",
    "grep -rn foo --include=README.md .",
    "gh api 'repos/dimagi/canopy/pulls?per_page=5'",
    'gh api "repos/o/r/pulls?per_page=5" --jq .[0].number',
    "gh api repos/o/r/pulls --jq '.[] | select(.draft == false)'",
    "curl -s 'https://example.org/api/items?limit=5'",
    'curl -s "$BASE/api/items?limit=5"',
    "curl -s https://example.org/api/items; echo $?",
    "ls shot-*.png",                                          # a shell glob: right when files exist
    "git log --format=%H -1",
])
def test_quoted_and_shell_globs_pass(cmd):
    assert not blocks(cmd)


def test_under_bash_the_rail_stays_out_of_the_way(monkeypatch):
    # A Linux runner: the same words reach the program unchanged and work.
    monkeypatch.setattr(engine, "bash_tool_is_zsh", lambda env=None: False)
    assert not blocks("gh api repos/o/r/pulls?per_page=5")
    assert not blocks("grep -rn foo --include=*.md .")


def _exe(tmp_path, name):
    p = tmp_path / name
    p.write_text("#!/bin/sh\n")
    p.chmod(0o755)
    return str(p)


def test_bash_tool_is_zsh_follows_claude_codes_choice(tmp_path):
    zsh, bash = _exe(tmp_path, "zsh"), _exe(tmp_path, "bash")
    assert REAL_IS_ZSH({"SHELL": zsh}) is True                      # a Mac's login shell
    assert REAL_IS_ZSH({"SHELL": bash}) is False                    # a Linux runner
    assert REAL_IS_ZSH({"SHELL": zsh, "CLAUDE_CODE_SHELL": bash}) is False   # the override wins
    assert REAL_IS_ZSH({"SHELL": bash, "CLAUDE_CODE_SHELL": str(tmp_path / "no" / "zsh")}) is False
