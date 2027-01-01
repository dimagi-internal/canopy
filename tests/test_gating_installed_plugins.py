"""The rails, run over every script the plugins on this machine ship (scripts/sweep_rails.py).

A change to the rails passed this suite, went live, refused a script agents run and hung on four more: only canopy's own
scripts were tried. CI has no other plugin, so it asks for the record that a machine with them leaves instead."""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests._speed import limit

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import sweep_rails  # noqa: E402


@pytest.fixture
def guard(monkeypatch):
    monkeypatch.setenv("CANOPY_PLUGIN_DIR", str(sweep_rails.PLUGIN))
    return sweep_rails.load_guard()


def as_they_are(_work):
    return [("as they are here", {name: (sweep_rails.PLUGIN / name).read_bytes() for name in sweep_rails.RAILS})]


@pytest.fixture
def cache(tmp_path):
    """One agent's plugin: a script the rails refuse, one in each language that is fine, and a text."""
    scripts = tmp_path / "cache" / "ace" / "ace" / "1.0" / "bin"
    scripts.mkdir(parents=True)
    (scripts / "land").write_text("#!/usr/bin/env bash\nps aux\n")
    (scripts / "fine.sh").write_text("echo hello\n")
    (scripts / "fine").write_text("#!/usr/bin/env python3\nprint('hello')\n")
    (scripts / "notes.txt").write_text("ps aux\n")
    return tmp_path / "cache"


def test_the_sweep_sees_a_refused_script_and_a_slow_one(guard, cache, tmp_path):
    tried, found = sweep_rails.sweep(guard, cache, tmp_path)
    assert tried == 3 and len(found) == 1 and "/bin/land: " in found[0]
    assert len(sweep_rails.sweep(guard, cache, tmp_path, slow=-1)[1]) == 3


def test_a_rail_that_hangs_on_a_script_is_stopped_and_the_script_named(cache, tmp_path):
    class Hangs:
        """Backtracks for hours on one script, inside one call to the regex engine, as a rail once did."""
        @staticmethod
        def run(_repo, call):
            if "fine.sh" in call["tool_input"]["command"]:
                try:
                    re.match(r"(a+)+$", "a" * 60 + "b")
                except Exception:       # the rails let a script through when one of them breaks
                    pass
            return 0, "", ""

    began = time.monotonic()
    tried, found = sweep_rails.sweep(Hangs, cache, tmp_path, slow=0.3)
    assert time.monotonic() - began < limit(10) and tried == 3
    assert len(found) == 1 and "/bin/fine.sh: " in found[0] and "stopped after 0.3s" in found[0]


def test_python_without_a_first_line_is_tried_where_plugins_keep_what_agents_run(cache):
    plugin = cache / "ace" / "ace"
    for name in ("1.0/bin/report.py", "1.0/scripts/deep/load.py", "1.0/skills/x/scripts/one.py", "1.0/lib/not_run.py"):
        (plugin / name).parent.mkdir(parents=True, exist_ok=True)
        (plugin / name).write_text("print('hello')\n")
    python = {p.name for p, program in sweep_rails.scripts_of(plugin) if program == "python3"}
    assert python == {"fine", "report.py", "load.py", "one.py"}


def test_these_rails_were_tried_before_they_merge():
    """The one check of this that runs in CI: red until somebody ran the sweep on the rails as they are."""
    assert not (why := sweep_rails.untried()), why


def test_any_change_to_the_rails_needs_a_new_sweep(tmp_path):
    record, plugin = tmp_path / "swept", tmp_path / "plugin"
    (plugin / "agent-core").mkdir(parents=True)
    for name in sweep_rails.RAILS:
        (plugin / name).write_text("one\ntwo\n")
    assert "not tried" in sweep_rails.untried(record, plugin)               # no record at all
    record.mkdir()
    (record / sweep_rails.fingerprint(plugin)).write_text("")
    assert sweep_rails.untried(record, plugin) == ""
    for name in sweep_rails.RAILS:
        (plugin / name).write_bytes(b"one\r\ntwo\r\n")                      # the same rails on Windows
        assert sweep_rails.untried(record, plugin) == ""
        (plugin / name).write_text("one\nthree\n")
        assert "sweep_rails.py" in sweep_rails.untried(record, plugin)
        (plugin / name).write_text("one\ntwo\n")


@pytest.mark.parametrize("enough, says", [(1, "stop 1 of 3"), (100, "stop 1 of 3")])
def test_a_sweep_that_stops_a_script_records_nothing(cache, tmp_path, monkeypatch, capsys, enough, says):
    monkeypatch.setattr(sweep_rails, "CACHE", cache)
    monkeypatch.setattr(sweep_rails, "RECORDS", tmp_path / "swept")
    monkeypatch.setattr(sweep_rails, "results", as_they_are)
    monkeypatch.setattr(sweep_rails, "ROOT", tmp_path)
    monkeypatch.setattr(sweep_rails, "ENOUGH", enough)
    assert sweep_rails.main([]) == 1 and says in capsys.readouterr().out
    assert not (tmp_path / "swept").exists()


def test_a_clean_sweep_of_enough_scripts_is_what_records_them(cache, tmp_path, monkeypatch, capsys):
    (cache / "ace" / "ace" / "1.0" / "bin" / "land").unlink()
    monkeypatch.setattr(sweep_rails, "CACHE", cache)
    monkeypatch.setattr(sweep_rails, "RECORDS", tmp_path / "swept")
    monkeypatch.setattr(sweep_rails, "results", as_they_are)
    monkeypatch.setattr(sweep_rails, "ROOT", tmp_path)
    assert sweep_rails.main([]) == 1 and "only 2 scripts" in capsys.readouterr().out
    assert not (tmp_path / "swept").exists()
    monkeypatch.setattr(sweep_rails, "ENOUGH", 2)
    assert sweep_rails.main([]) == 0
    assert [p.name for p in (tmp_path / "swept").iterdir()] == [sweep_rails.fingerprint()]


INSTALLED = Path(os.environ["TESTS_REAL_HOME"]) / ".claude" / "plugins" / "cache"


@pytest.mark.skipif(not INSTALLED.is_dir(), reason="no plugins are installed here")
def test_the_rails_let_installed_plugins_scripts_run(guard, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", os.environ["TESTS_REAL_HOME"])       # the one test here that is about this machine
    _, found = sweep_rails.sweep(guard, INSTALLED, tmp_path)
    assert not found, "\n".join(found)


@pytest.mark.parametrize("before", [None, "/some/other/plugin"])
def test_a_sweep_leaves_the_environment_as_it_was(cache, tmp_path, monkeypatch, before):
    """A folder left in CANOPY_PLUGIN_DIR reached every later test, and every process they start."""
    monkeypatch.setattr(sweep_rails, "CACHE", cache)
    monkeypatch.setattr(sweep_rails, "RECORDS", tmp_path / "swept")
    monkeypatch.setattr(sweep_rails, "results", as_they_are)
    monkeypatch.setenv("CANOPY_PLUGIN_DIR", before or "")
    if before is None:
        monkeypatch.delenv("CANOPY_PLUGIN_DIR")
    during = []
    swept = sweep_rails.sweep
    monkeypatch.setattr(sweep_rails, "sweep", lambda *a: during.append(os.environ.get("CANOPY_PLUGIN_DIR")) or swept(*a))
    sweep_rails.load_guard()
    assert os.environ.get("CANOPY_PLUGIN_DIR") == before
    assert sweep_rails.main([]) == 1
    assert len(during) == 1 and during[0] not in (before, None)             # another plugin's rails are not the ones tried
    assert os.environ.get("CANOPY_PLUGIN_DIR") == before


# --- two changes to the rails, one merged after the other ------------------------------------------------------------

GUARD = """FIRST = 0
#
#
#
SECOND = 0


def run(repo, payload):
    return (2, "", "refused") if FIRST and SECOND else (0, "", "")
"""


@pytest.fixture
def repo(tmp_path, cache, monkeypatch):
    """A clone whose rails refuse every script once both FIRST and SECOND are set. `git` runs in it; `opened` is the
    other branches with an open pull request."""
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(name, raising=False)
    origin, root = tmp_path / "origin", tmp_path / "clone"

    def git(*args):
        r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=root,
                           capture_output=True, text=True)
        assert r.returncode == 0, r.stdout + r.stderr
        return r.stdout.strip()

    root.mkdir()
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    git("init", "-q", "-b", "main")
    git("remote", "add", "origin", str(origin))
    core = root / "plugin" / "agent-core"
    core.mkdir(parents=True)
    (core / "gating_guard.py").write_text(GUARD)
    (core / "gating-baseline.json").write_text("{}\n")
    opened = []
    for name, value in {"ROOT": root, "PLUGIN": root / "plugin", "RECORDS": root / "tests" / "rails_swept", "CACHE": cache,
                        "ENOUGH": 1}.items():
        monkeypatch.setattr(sweep_rails, name, value)
    monkeypatch.setattr(sweep_rails, "open_rail_changes", lambda: [
        (f"#{i}", git("rev-parse", branch)) for i, branch in enumerate(opened, 1)])
    git.opened, git.guard = opened, core / "gating_guard.py"
    git("add", "-A")
    git("commit", "-qm", "start")
    git("push", "-q", "origin", "main")
    assert sweep_rails.main([]) == 0
    git("add", "-A")
    git("commit", "-qm", "swept")
    git("push", "-q", "origin", "main")
    return git


def change(git, branch, old, new, start="main"):
    """Change the rails on a branch, sweep them, push it and open its pull request."""
    git("checkout", "-qB", branch, start)
    git.guard.write_text(git.guard.read_text().replace(old, new))
    assert sweep_rails.main([]) == 0
    git("add", "-A")
    git("commit", "-qm", branch)
    git("push", "-qf", "origin", branch, f"{branch}:refs/pull/{len(git.opened) + 1}/head")
    git.opened.append(branch)


def merge(git, *branches):
    """Squash each onto main as the merge queue does; a conflict fails here."""
    git("checkout", "-q", "main")
    for branch in branches:
        git("merge", "--squash", "-q", branch)
        git("commit", "-qm", f"merge {branch}")


@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
def test_two_changes_merge_one_after_the_other_with_no_conflict_and_no_second_sweep(repo, order):
    """Both rewrote one record, so the second conflicted, got no checks, and was merged and swept by hand."""
    change(repo, "a", "FIRST = 0", "FIRST = 1")
    change(repo, "b", "return (2", "return (3 - 1")
    merge(repo, *order)
    assert "FIRST = 1" in repo.guard.read_text() and "3 - 1" in repo.guard.read_text()
    assert sweep_rails.untried() == ""


@pytest.mark.parametrize("order", [("a", "b", "c"), ("c", "a", "b"), ("b", "c", "a")])
def test_three_open_changes_merge_in_any_order(repo, order):
    change(repo, "a", "FIRST = 0", "FIRST = 1")
    change(repo, "b", "return (2", "return (3 - 1")
    change(repo, "c", "SECOND = 0", "SECOND = 0.0")
    for branch in order:
        merge(repo, branch)
        assert sweep_rails.untried() == "", branch


def test_a_sweep_counts_what_main_gained_without_merging_it(repo):
    change(repo, "a", "FIRST = 0", "FIRST = 1")
    repo("checkout", "-q", "main")
    repo("branch", "-q", "before")
    merge(repo, "a")
    repo("push", "-q", "origin", "main")
    repo.opened.clear()
    change(repo, "b", "return (2", "return (3 - 1", start="before")
    merge(repo, "b")
    assert sweep_rails.untried() == ""


def test_two_changes_that_break_a_script_only_together_are_caught(repo, capsys):
    change(repo, "a", "FIRST = 0", "FIRST = 1")
    change(repo, "b", "SECOND = 0", "SECOND = 1")
    out = capsys.readouterr().out
    assert "merged with main and #1 stop" in out and "not recorded" in out
    merge(repo, "a")
    assert sweep_rails.untried() == ""
    merge(repo, "b")
    assert "not tried" in sweep_rails.untried()


def test_changes_nobody_tried_together_do_not_conflict_and_are_not_taken_for_tried(repo):
    change(repo, "a", "FIRST = 0", "FIRST = 1")
    repo.opened.clear()                             # neither saw the other
    change(repo, "b", "return (2", "return (3 - 1")
    merge(repo, "a", "b")
    assert "not tried" in sweep_rails.untried()


def test_these_rails_failing_merged_with_main_records_nothing(repo, capsys):
    change(repo, "a", "FIRST = 0", "FIRST = 1")
    repo("branch", "-q", "before", "main")
    merge(repo, "a")
    repo("push", "-q", "origin", "main")
    repo("checkout", "-qB", "b", "before")
    repo.guard.write_text(repo.guard.read_text().replace("SECOND = 0", "SECOND = 1"))
    assert sweep_rails.main([]) == 1 and "merged with main stop" in capsys.readouterr().out
    assert not repo("status", "--porcelain", "tests")


def test_a_pull_request_from_a_fork_is_never_run(monkeypatch):
    """Trying rails runs their code, and anybody may open a pull request from a fork."""
    path = "plugins/canopy/agent-core/gating_guard.py"

    def pr(number, **over):
        return {"number": number, "headRefName": f"b{number}", "headRefOid": f"o{number}", "isCrossRepository": False,
                "files": [{"path": path}], **over}

    prs = [pr(5), pr(4, isCrossRepository=True), pr(3, headRefName="mine"), pr(2, files=[{"path": "README.md"}]), pr(1)]
    monkeypatch.setattr(sweep_rails, "_run", lambda *a: json.dumps(prs).encode() if a[0] == "gh" else b"mine\n")
    assert sweep_rails.open_rail_changes() == [("#1", "o1"), ("#5", "o5")]


def test_without_github_or_main_the_rails_here_are_still_recorded(repo, monkeypatch, capsys):
    def no_gh():
        raise sweep_rails.NotMerged("gh: not signed in")
    monkeypatch.setattr(sweep_rails, "open_rail_changes", no_gh)
    assert sweep_rails.main([]) == 0 and "could not be listed: gh: not signed in" in capsys.readouterr().out
    repo("remote", "remove", "origin")
    assert sweep_rails.main([]) == 0 and "not tried merged with main" in capsys.readouterr().out
    assert sweep_rails.untried() == ""


@pytest.mark.parametrize("broken", ["return (2, \"\"", "0, \"\", \"\")\n", "FIRST = 0"])
def test_another_change_that_crashes_does_not_stop_this_sweep(repo, capsys, broken):
    """Everybody's sweep died with a traceback, and recorded nothing, while one open change did not load or run."""
    with_ = {"return (2, \"\"": "return ((2, \"\"", "0, \"\", \"\")\n": "0, \"\", nobody)\n", "FIRST = 0": "raise SystemExit(3)"}[broken]
    repo("checkout", "-qb", "other")
    repo.guard.write_text(repo.guard.read_text().replace(broken, with_))
    repo("commit", "-qam", "other")
    repo("push", "-q", "origin", "other:refs/pull/1/head")
    repo.opened.append("other")
    change(repo, "b", "SECOND = 0", "SECOND = 0.0")
    out = capsys.readouterr().out
    assert "merged with main and #1 crash" in out and "not recorded" in out
    assert sweep_rails.untried() == ""


def test_two_changes_that_only_crash_together_are_said_and_not_recorded(repo, capsys):
    """One renames a helper that the other starts to call."""
    repo.guard.write_text(GUARD.replace("#\n#\n#\n", "#\n\n\ndef old():\n    return 0\n\n\n#\n#\n#\n"))
    assert sweep_rails.main([]) == 0
    repo("add", "-A")
    repo("commit", "-qm", "helper")
    repo("push", "-q", "origin", "main")
    change(repo, "a", "def old", "def new")
    change(repo, "b", "(0, \"\", \"\")", "(old(), \"\", \"\")")
    out = capsys.readouterr().out
    assert "merged with main and #1 crash" in out and "NameError" in out
    assert sweep_rails.untried() == ""
    merge(repo, "a", "b")
    assert "not tried" in sweep_rails.untried()


@pytest.mark.parametrize("file, text", [("gating_guard.py", "def ("), ("gating-baseline.json", "{")])
def test_rails_here_that_crash_or_have_no_baseline_record_nothing(repo, capsys, file, text):
    (repo.guard.parent / file).write_text(text)
    assert sweep_rails.main([]) == 1 and "the rails as they are here crash" in capsys.readouterr().out
    assert not repo("status", "--porcelain", "tests")
