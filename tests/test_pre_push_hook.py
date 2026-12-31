"""scripts/hooks/pre-push: what CI would refuse for sure is said before the push, in a clone nobody set up."""
import os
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

    def git(*args):
        return subprocess.run(["git", *args], cwd=work, env=env, capture_output=True, text=True)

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


def test_changed_rails_nobody_tried_are_told_before_the_push(clone):
    """CI said it minutes later, after ten other test files had passed here."""
    work, git, commit = clone
    commit(RAILS, "two")
    said = git("push", "origin", "change")
    assert said.returncode and "python3 scripts/sweep_rails.py" in said.stderr
    tried = subprocess.run(["python3", "-c", "import sys; sys.path.insert(0, 'scripts'); import sweep_rails as s; print(s.fingerprint())"],
                           cwd=work, capture_output=True, text=True, check=True).stdout.strip()
    commit(f"tests/rails_swept/{tried}", tried)
    assert git("push", "origin", "change").returncode == 0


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
