"""The `gh pr create` without --head rail (agent-core/gating_guard.py `pr_create_refusal`).

A `git clone --depth N` fetches one branch only, so a pushed branch gets no remote-tracking ref
and gh aborts with "you must first push the current branch to a remote, or use the --head flag".
Where every branch is fetched the plain command works, so the rail must stay quiet there.
"""
import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest

GUARD = Path(__file__).parent.parent / "plugins" / "canopy" / "agent-core" / "gating_guard.py"
_spec = importlib.util.spec_from_file_location("gating_guard_pr_create", GUARD)
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)


def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                   cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def clones(tmp_path):
    """(single-branch clone, full clone), each on a pushed branch `fix/x`."""
    origin, seed = tmp_path / "origin.git", tmp_path / "seed"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "init", "-q", "-b", "main", str(seed))
    _git(seed, "commit", "-q", "--allow-empty", "-m", "one")
    _git(seed, "push", "-q", str(origin), "main")
    out = []
    for name, extra in (("narrow", ["--depth", "1"]), ("full", [])):
        _git(tmp_path, "clone", "-q", *extra, origin.as_uri(), name)
        _git(tmp_path / name, "checkout", "-q", "-b", "fix/x")
        _git(tmp_path / name, "push", "-q", "-u", "origin", "fix/x")
        out.append(tmp_path / name)
    return out


@pytest.mark.parametrize("cmd", [
    "gh pr create --title t --body b",
    "git push -u origin fix/x && gh pr create --fill",
    "gh pr create -R o/r --title t --body b",
])
def test_refused_in_a_single_branch_clone_with_the_corrected_flag(clones, cmd):
    message = guard.pr_create_refusal(cmd, str(clones[0]))
    assert message.startswith("BLOCKED")
    assert "--head fix/x" in message
    assert "Nothing in this command ran" in message


def test_the_directory_the_command_moves_to_is_the_one_checked(clones):
    narrow, full = clones
    assert guard.pr_create_refusal(f"cd {narrow} && gh pr create --fill", str(full))
    assert not guard.pr_create_refusal(f"cd {full} && gh pr create --fill", str(narrow))


@pytest.mark.parametrize("cmd", [
    "gh pr create --head fix/x --fill",
    "gh pr create --head=fix/x --fill",
    "gh pr create -H fix/x --fill",
    "gh pr create -Hfix/x --fill",
    "gh pr create --help",
    "gh pr list",
    "echo 'gh pr create --fill'",
    "cat <<'EOF'\ngh pr create --fill\nEOF",
    'cd "$WT" && gh pr create --fill',
])
def test_not_refused(clones, cmd):
    assert guard.pr_create_refusal(cmd, str(clones[0])) == ""


def test_not_refused_where_every_branch_is_fetched(clones):
    assert guard.pr_create_refusal("gh pr create --fill", str(clones[1])) == ""


def test_not_refused_outside_a_repository(tmp_path):
    assert guard.pr_create_refusal("gh pr create --fill", str(tmp_path)) == ""


def test_the_session_hook_applies_it(clones):
    payload = {"tool_name": "Bash", "cwd": str(clones[0]),
               "tool_input": {"command": "gh pr create --fill"}}
    code, _, err = guard._evaluate({}, None, payload, "ada", "Ada")
    assert code == 2 and "--head fix/x" in err


# ── where every call runs without a prompt, the branch is filled in instead ──

def _judge(cwd, command, mode="bypassPermissions"):
    code, out, err = guard._evaluate({}, None, {"tool_name": "Bash", "cwd": str(cwd), "permission_mode": mode,
                                                "tool_input": {"command": command, "timeout": 5000}}, "ada", "Ada")
    return code, json.loads(out)["hookSpecificOutput"] if out else {}, err


@pytest.fixture
def gh(tmp_path, monkeypatch):
    """A `gh` that prints each of its arguments on a line; returns what a command makes it print."""
    (tmp_path / "bin").mkdir()
    fake = tmp_path / "bin" / "gh"
    fake.write_text('#!/bin/sh\nfor a in "$@"; do echo "$a"; done\n')
    fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"}

    def run(cwd, command):
        r = subprocess.run(["bash", "-c", command], cwd=cwd, env=env, capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, r.stderr
        return r.stdout.splitlines()
    return run


def test_the_whole_command_runs_with_the_branch_filled_in(clones, gh):
    code, out, err = _judge(clones[0], "git switch -q -c fix/new && gh pr create --title 'a b' --body x")
    assert (code, err) == (0, "")
    assert set(out) == {"hookEventName", "updatedInput"}, "no decision: every permission rule still judges it"
    assert out["updatedInput"]["timeout"] == 5000
    assert gh(clones[0], out["updatedInput"]["command"]) == [
        "pr", "create", "--title", "a b", "--body", "x", "--head", "fix/new"]


def test_other_gh_calls_in_it_are_left_alone(clones, gh):
    _, out, _ = _judge(clones[0], "gh pr create --fill; gh pr list; gh pr create --fill -H mine")
    assert gh(clones[0], out["updatedInput"]["command"]) == [
        "pr", "create", "--fill", "--head", "fix/x", "pr", "list", "pr", "create", "--fill", "-H", "mine"]


@pytest.mark.parametrize("command", ["timeout 60 gh pr create --fill", "gh -R o/r pr create --fill",
                                     "env A=1 gh pr create --fill",
                                     "bash -c 'gh pr create --fill'; gh pr create --fill"])
def test_a_spelling_it_cannot_fill_in_is_still_refused(clones, command):
    assert _judge(clones[0], command)[0] == 2


def test_a_session_that_asks_before_it_runs_is_still_refused(clones):
    assert _judge(clones[0], "gh pr create --fill", mode="default")[0] == 2


# ── the directory cannot be told from the command: the clone is looked at as it runs ──

@pytest.mark.parametrize("move", ['cd "$WT"', "cd made-by-this-command"])
def test_a_directory_only_known_as_it_runs_gets_the_branch_only_when_the_clone_needs_it(clones, gh, tmp_path, move):
    for clone, extra in zip(clones, (["--head", "fix/x"], [])):
        code, out, err = _judge(tmp_path, f"ln -sfn {clone} made-by-this-command; WT={clone}; {move} && gh pr create --fill")
        assert (code, err) == (0, "")
        assert gh(tmp_path, out["updatedInput"]["command"]) == ["pr", "create", "--fill", *extra]


def test_a_directory_not_known_is_never_a_refusal(tmp_path):
    for command, mode in (('cd "$WT" && gh pr create --fill', "default"), ('cd "$WT" && timeout 9 gh pr create', "bypassPermissions")):
        assert _judge(tmp_path, command, mode) == (0, {}, "")
