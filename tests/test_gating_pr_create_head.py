"""The `gh pr create` without --head rail (agent-core/gating_guard.py `pr_create_refusal`).

A `git clone --depth N` fetches one branch only, so a pushed branch gets no remote-tracking ref
and gh aborts with "you must first push the current branch to a remote, or use the --head flag".
Where every branch is fetched the plain command works, so the rail must stay quiet there.
"""
import importlib.util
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


@pytest.mark.parametrize("make", ["git checkout -q -b fix/new", "git switch -c fix/new", "git -C . checkout -B fix/new"])
def test_the_hint_names_the_branch_the_same_command_creates(clones, make):
    narrow = clones[0]
    _git(narrow, "checkout", "-q", "main")
    message = guard.pr_create_refusal(f"{make} && git push -u origin fix/new && gh pr create --fill", str(narrow))
    assert "--head fix/new" in message


@pytest.mark.parametrize("cmd", ["gh pr create --fill", 'git checkout -b "$B" && gh pr create --fill'])
def test_the_hint_never_names_the_default_branch(clones, cmd):
    _git(clones[0], "checkout", "-q", "main")
    message = guard.pr_create_refusal(cmd, str(clones[0]))
    assert "--head <your pushed branch>" in message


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
