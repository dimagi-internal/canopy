"""scripts/hooks/pre-push: what CI would refuse for sure is said before the push, in a clone nobody set up."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from scripts import install_pre_push

RAILS = "plugins/canopy/agent-core/gating_guard.py"
pytestmark = pytest.mark.skipif(os.name == "nt", reason="a bash hook")


@pytest.fixture
def clone(tmp_path, monkeypatch):
    """A clone with this repository's hook and sweep, whose main holds rails nobody recorded as tried."""
    monkeypatch.delenv("CI", raising=False)
    work = tmp_path / "work"
    who = {f"GIT_{role}_{what}": "t@example.com" for role in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")}
    env = {**os.environ, **who, "GIT_CONFIG_GLOBAL": "/dev/null"}

    def git(*args, cwd=work, **more):
        return subprocess.run(["git", *args], cwd=cwd, env={**env, **more}, capture_output=True, text=True)

    def commit(path, text):
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        (work / path).write_text(text)
        git("add", "-A")
        git("commit", "-qm", "x")

    subprocess.run(["git", "init", "-q", "--bare", str(tmp_path / "remote")], check=True)
    work.mkdir()
    git("init", "-q", "-b", "main")
    git("remote", "add", "origin", str(tmp_path / "remote"))
    for path in (install_pre_push.HOOK, "scripts/sweep_rails.py"):
        commit(path, (install_pre_push.ROOT / path).read_text())
    commit(RAILS, "one")
    commit("plugins/canopy/agent-core/gating-baseline.json", "{}")
    git("push", "-q", "origin", "main")
    git("fetch", "-q", "origin")
    git("checkout", "-qb", "change")
    assert install_pre_push.install(work) and not install_pre_push.install(work)
    return work, git, commit


def record(folder: Path) -> Path:
    """What a clean sweep of the rails in this folder leaves there, not committed."""
    tried = subprocess.run(["python3", "-c", "import sys; sys.path.insert(0, 'scripts'); import sweep_rails as s; print(s.fingerprint())"],
                           cwd=folder, capture_output=True, text=True, check=True).stdout.strip()
    path = folder / "tests/rails_swept" / tried
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(tried)
    return path


def test_changed_rails_nobody_tried_are_told_before_the_push(clone):
    """CI said it minutes later, after ten other test files had passed here."""
    work, git, commit = clone
    commit(RAILS, "two")
    said = git("push", "origin", "change")
    assert said.returncode and "python3 scripts/sweep_rails.py" in said.stderr
    record(work)
    git("add", "-A")
    git("commit", "-qm", "x")
    assert git("push", "origin", "change").returncode == 0


def test_a_record_that_is_not_committed_is_refused_and_said(clone):
    work, git, commit = clone
    commit(RAILS, "two")
    made = record(work)
    said = git("push", "origin", "change")
    assert said.returncode and "not committed" in said.stderr and made.name in said.stderr
    git("add", "-A")
    assert git("push", "origin", "change").returncode, "staged is not committed either"
    git("commit", "-qm", "x")
    assert git("push", "origin", "change").returncode == 0


def test_rails_edited_after_the_commit_do_not_count_either_way(clone):
    work, git, commit = clone
    commit(RAILS, "two")
    (work / RAILS).write_text("three")
    made = record(work)
    git("add", "tests")
    git("commit", "-qm", "the record, not the rails it is of")
    said = git("push", "origin", "change")
    assert said.returncode and "not committed" in said.stderr and RAILS in said.stderr
    git("checkout", "-q", RAILS)
    made.unlink()
    record(work)
    git("add", "-A")
    git("commit", "-qm", "x")
    (work / RAILS).write_text("four, not finished")
    assert git("push", "origin", "change").returncode == 0


def test_the_branch_pushed_counts_not_the_one_checked_out(clone):
    _, git, commit = clone
    git("branch", "fine")
    commit(RAILS, "two")
    git("tag", "kept")
    assert git("push", "origin", "fine").returncode == 0
    assert git("push", "origin", "kept").returncode == 0, "a tag is no pull request"
    assert git("push", "origin", "--delete", "fine").returncode == 0
    git("checkout", "-q", "fine")
    assert "python3 scripts/sweep_rails.py" in git("push", "origin", "change").stderr
    assert git("push", "origin", "fine", "change").returncode, "one of several"


def test_a_worktree_is_checked_by_what_it_pushes(clone, tmp_path):
    work, git, commit = clone
    tree = tmp_path / "tree"
    git("worktree", "add", "-q", "-b", "other", str(tree))
    commit(RAILS, "two")
    assert git("push", "origin", "other", cwd=tree).returncode == 0
    (tree / RAILS).write_text("three")
    git("commit", "-qam", "x", cwd=tree)
    assert "python3 scripts/sweep_rails.py" in git("push", "origin", "other", cwd=tree).stderr
    made = record(tree)
    said = git("push", "origin", "other", cwd=tree)
    assert said.returncode and made.name in said.stderr
    git("add", "-A", cwd=tree)
    git("commit", "-qm", "x", cwd=tree)
    assert git("push", "origin", "other", cwd=tree).returncode == 0


@pytest.mark.parametrize("sweep", [None, "raise SystemExit(1)", "not python"])
def test_a_check_that_is_not_there_or_breaks_lets_the_push_go(clone, sweep):
    work, git, commit = clone
    commit(RAILS, "two")
    if sweep is None:
        git("rm", "-q", "scripts/sweep_rails.py")
        git("commit", "-qm", "x")
    else:
        commit("scripts/sweep_rails.py", sweep)
    assert git("push", "origin", "change").returncode == 0


def test_no_python_no_main_or_no_verify_lets_the_push_go(clone, tmp_path):
    _, git, commit = clone
    commit(RAILS, "two")
    few = tmp_path / "few"
    few.mkdir()
    for name in ("git", "bash", "env"):
        (few / name).symlink_to(shutil.which(name))
    assert git("push", "origin", "change:a", PATH=str(few)).returncode == 0
    assert git("push", "origin", "change:b").returncode
    assert git("push", "--no-verify", "origin", "change:b").returncode == 0
    git("update-ref", "-d", "refs/remotes/origin/main")
    assert git("push", "origin", "change:c").returncode == 0


def test_another_change_is_pushed_whatever_the_rails_on_main_are(clone):
    _, git, commit = clone
    commit("README.md", "hello")
    assert git("push", "origin", "change").returncode == 0
    assert "refusing direct push to main" in git("push", "origin", "change:main").stderr


def test_a_hook_somebody_chose_is_left_alone(clone, monkeypatch):
    work, git, _ = clone
    hook: Path = work / ".git/hooks/pre-push"
    hook.write_text("#!/bin/sh\n")
    assert not install_pre_push.install(work) and hook.read_text() == "#!/bin/sh\n"
    hook.unlink()
    monkeypatch.setenv("CI", "true")
    assert not install_pre_push.install(work)
    monkeypatch.delenv("CI")
    git("config", "core.hooksPath", "elsewhere")
    assert not install_pre_push.install(work)
