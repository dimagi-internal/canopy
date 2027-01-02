"""`canopy long`: a command that outlives the call it was started in. Real processes, each of a second or less."""
import json
import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from orchestrator import long_cli

pytestmark = pytest.mark.skipif(long_cli.fcntl is None, reason="no Windows")
PLUGIN = Path(__file__).resolve().parents[1] / "plugins" / "canopy"
RUN = [sys.executable, "-c", "from orchestrator.long_cli import long_cmd; long_cmd()"]


@pytest.fixture
def long(tmp_path, monkeypatch):
    monkeypatch.setattr(long_cli, "ROOT", tmp_path / "long")
    (tmp_path / "work").mkdir()
    monkeypatch.chdir(tmp_path / "work")
    for name in [n for n in os.environ if n.startswith(("CANOPY", "CLAUDE"))]:
        monkeypatch.delenv(name)

    def call(*args):
        r = CliRunner().invoke(long_cli.long_cmd, [str(a) for a in args])
        assert r.exception is None or isinstance(r.exception, SystemExit), r.exception
        return r.exit_code, r.output
    yield call
    for run in (tmp_path / "long").glob("*/run.json"):
        if group := json.loads(run.read_text()).get("group"):
            long_cli._end(group, signal.SIGKILL)


def _run(tmp_path) -> Path:
    run, = (p for p in (tmp_path / "long").iterdir() if p.is_dir())
    return run


def _until(true, seconds=10):
    end = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < end, "it did not happen"
        time.sleep(0.02)


def test_passed_and_failed_say_so_last_with_the_end_of_the_output(long):
    code, out = long("--", "sh", "-c", "echo 7 passed")
    assert code == 0 and "7 passed" in out and "PASSED" in out.splitlines()[-1]
    code, out = long("--", "sh", "-c", "echo 2 failed >&2; exit 5")
    assert code == 1 and "2 failed" in out and "FAILED (exit 5)" in out.splitlines()[-1]


def test_a_run_outlives_the_call_that_started_it(tmp_path):
    """The call and all below it are killed, as at a time limit. A plain run dies with it."""
    env = {**{k: v for k, v in os.environ.items() if not k.startswith(("CANOPY", "CLAUDE"))}, "HOME": str(tmp_path)}
    args = ["--seconds", "60", "--", "sh", "-c", "sleep 1.5; echo all of it; touch done"]
    call = subprocess.Popen([*RUN, *args], cwd=tmp_path, env=env, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _until(lambda: any("group" in p.read_text() for p in tmp_path.glob(".canopy/long/*/run.json")))
    os.killpg(call.pid, signal.SIGKILL)
    call.wait()
    assert not (tmp_path / "done").exists()
    r = subprocess.run([*RUN, *args], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and "all of it" in r.stdout


def test_still_running_is_its_own_answer_and_the_same_command_does_not_run_twice(long, tmp_path):
    cmd = ["--", "sh", "-c", "echo x >> starts; sleep 1; echo end"]
    code, out = long("--seconds", 0, *cmd)
    assert code == 3 and "STILL RUNNING" in out
    code, out = long("--seconds", 0, *cmd)
    assert code == 3
    assert long(*cmd)[0] == 0
    assert (tmp_path / "work/starts").read_text() == "x\n"
    assert long(*cmd)[0] == 0           # its result was shown: this is a new run
    assert (tmp_path / "work/starts").read_text() == "x\nx\n"


def test_two_calls_at_the_same_moment_start_it_once(tmp_path):
    env = {**{k: v for k, v in os.environ.items() if not k.startswith(("CANOPY", "CLAUDE"))}, "HOME": str(tmp_path)}
    both = [subprocess.Popen([*RUN, "--", "sh", "-c", "echo x >> starts; sleep 2"], cwd=tmp_path, env=env, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL) for _ in range(2)]
    assert [p.wait(30) for p in both] == [0, 0]
    assert (tmp_path / "starts").read_text() == "x\n"


def test_another_folder_or_command_is_another_run(long, tmp_path, monkeypatch):
    long("--", "true")
    long("--", "echo")
    (tmp_path / "b").mkdir()
    monkeypatch.chdir(tmp_path / "b")
    long("--", "true")
    assert len([p for p in (tmp_path / "long").iterdir() if p.is_dir()]) == 3


def test_a_result_nobody_was_shown_is_given_to_the_next_call(long, tmp_path):
    cmd = ["--", "sh", "-c", "echo x >> starts; exit 1"]
    long("--seconds", 0, *cmd)
    run = _run(tmp_path)
    _until(lambda: (run / "result.json").exists())
    (run / "told").unlink(missing_ok=True)
    assert long(*cmd)[0] == 1
    assert (tmp_path / "work/starts").read_text() == "x\n"
    (run / "told").unlink()
    result = json.loads((run / "result.json").read_text())
    (run / "result.json").write_text(json.dumps({**result, "ended": time.time() - long_cli.FRESH - 1}))
    long(*cmd)                          # too old to be about the code as it is
    assert (tmp_path / "work/starts").read_text() == "x\nx\n"


def test_ask_works_from_any_folder_and_again(long, tmp_path, monkeypatch):
    long("--", "sh", "-c", "echo hello; exit 1")
    monkeypatch.chdir(tmp_path)
    for _ in range(2):
        code, out = long("--ask", _run(tmp_path).name)
        assert code == 1 and "hello" in out
    for none in ("nosuch", "../work", "."):
        assert long("--ask", none)[0] == 4


def test_a_run_whose_processes_are_gone_is_lost_not_passed(long, tmp_path):
    """A machine restart: no result, and nobody holds the lock."""
    cmd = ["--", "sh", "-c", "echo 100%; sleep 60"]
    long("--seconds", 1, *cmd)
    run = _run(tmp_path)
    group = json.loads((run / "run.json").read_text())["group"]
    watcher = int(subprocess.run(["ps", "-o", "ppid=", "-p", str(group)], capture_output=True, text=True).stdout)
    os.kill(watcher, signal.SIGKILL)
    assert long("--seconds", 0, "--ask", run.name)[0] == 3      # the command itself still runs
    os.killpg(group, signal.SIGKILL)
    _until(lambda: not long_cli._alive(run))
    code, out = long(*cmd)
    assert code == 4 and "LOST" in out and "did not pass" in out
    assert long("--seconds", 0, *cmd)[0] == 3                   # told once; now it starts again


@pytest.mark.parametrize("how", [signal.SIGKILL, signal.SIGTERM])
def test_a_killed_command_has_no_result(long, tmp_path, how):
    long("--seconds", 1, "--", "sleep", "60")
    os.killpg(json.loads((_run(tmp_path) / "run.json").read_text())["group"], how)
    code, out = long("--ask", _run(tmp_path).name)
    assert code == 4 and f"killed (signal {how.value}" in out


def test_a_shell_whose_command_was_killed_has_no_result(long):
    assert long("--", "sh", "-c", "sh -c 'kill -9 $$'; exit $?")[0] == 4


def test_stop_ends_all_of_it(long, tmp_path):
    long("--seconds", 1, "--", "sh", "-c", "sh -c 'sleep 2; touch later'; true")
    code, out = long("--stop", _run(tmp_path).name)
    assert code == 4 and "stopped with --stop" in out
    time.sleep(2)
    assert not (tmp_path / "work/later").exists()


def test_a_run_ends_at_its_limit_even_when_it_ignores_being_asked(long, tmp_path, monkeypatch):
    monkeypatch.setattr(long_cli, "GRACE", 0.3)
    monkeypatch.setattr(subprocess.Popen, "wait", lambda self, timeout=None, _wait=subprocess.Popen.wait: _wait(
        self, 0.5 if timeout == 60 else timeout))
    code, out = long("--limit", 1, "--", "sh", "-c", "trap '' TERM; while :; do sleep 0.1; done")
    assert code == 4 and "limit of 1 minutes" in out


@pytest.mark.parametrize("before", [["bash", "-c"], ["bash", "-ec"], ["bash", "-l", "-c"], ["A=1", "bash", "-c"], ["timeout", "9", "bash", "-c"],
                                    ["env", "B=2", "bash", "-c"], ["/bin/bash", "-c"], ["bash", "-o", "errexit", "-c"],
                                    ["bash", "-O", "extglob", "-c"], ["bash", "+x", "-c"], ["bash", "--rcfile", "F", "-c"], ["bash", "--norc", "-euo", "nounset", "-c"],
                                    ["bash", "-c", "--"], ["time", "bash", "-c"]])
def test_a_failure_inside_a_pipe_counts(long, before):
    assert long("--", *before, "false | tail -1")[0] == 1


def test_words_that_only_name_bash_are_left_alone():
    for words in (["echo", "bash", "-c", "x"], ["bash", "a.sh", "-c"], ["sh", "-c", "x"]):
        assert long_cli._argv(words) == words


def test_another_environment_is_another_run(long, tmp_path, monkeypatch):
    """The good run's PASSED must not answer for the bad one, while it runs or after."""
    cmd = ["--", "sh", "-c", "sleep 1; test $M = good"]
    monkeypatch.setenv("M", "good")
    assert long("--seconds", 0, *cmd)[0] == 3
    monkeypatch.setenv("M", "bad")
    code, out = long(*cmd)
    assert code == 1 and "another environment" in out
    monkeypatch.setenv("M", "good")
    assert long(*cmd)[0] == 0
    monkeypatch.setenv("M", "secret-value-1")
    long(*cmd)
    assert not any("secret-value-1" in p.read_text() for p in (tmp_path / "long").rglob("*") if p.is_file())


def test_what_changes_from_call_to_call_does_not_start_a_second_run(long, tmp_path, monkeypatch):
    cmd = ["--", "sh", "-c", "echo x >> starts; sleep 1"]
    for n in range(3):
        for name in ("CLAUDE_PID", "SHLVL", "OLDPWD", "COLUMNS", "CANOPY_CALLER"):
            monkeypatch.setenv(name, str(n))
        assert long("--seconds", 0, *cmd)[0] == 3
    assert long(*cmd)[0] == 0
    assert (tmp_path / "work/starts").read_text() == "x\n"


@pytest.mark.parametrize("name", ["TERM", "CLAUDE_MODEL", "AI_AGENT", "CLAUDE_CODE_NEW", "CANOPY_TURN_NEW", "BASH_ENV"])
def test_any_other_setting_counts(long, monkeypatch, name):
    cmd = ["--", "sh", "-c", f'test "${name}" = good']
    for value, code in (("good", 0), ("bad", 1)):
        monkeypatch.setenv(name, value)
        assert long("--seconds", 20, *cmd)[0] == code
    assert long_cli._id("/r", ["x"]) != (monkeypatch.setenv(name, "good"), long_cli._id("/r", ["x"]))[1]


@pytest.fixture
def rails(long, tmp_path, monkeypatch):
    """An agent's turn with canopy's own rails, and a rule of that agent against `frobnicate`, which does no harm."""
    repo = tmp_path / "work"
    (repo / "config").mkdir()
    (repo / "config/agent.json").write_text(json.dumps({"slug": "someagent"}))
    (repo / "config/gating.json").write_text(json.dumps({"slug": "someagent", "channels": [], "approve": [], "deny": [
        {"tool": "Bash", "pattern": r"(?:^|[\n;&|(])\s*frobnicate\b", "message": "someagent never frobnicates"}]}))
    monkeypatch.setenv("CANOPY_AGENT", "someagent")
    monkeypatch.setenv("CANOPY_AGENT_REPO", str(repo))
    monkeypatch.setattr(long_cli.rails_cli, "_installed_plugin_dir", lambda home: PLUGIN)
    return long


@pytest.mark.parametrize("words", [["frobnicate", "now"], ["bash", "-c", "true; frobnicate now"], ["bash", "-lc", "frobnicate"], ["bash", "-o", "errexit", "-c", "frobnicate"], ["bash", "+x", "-c", "frobnicate"], ["env", "A=b c", "frobnicate"],
                                   ["A=b c", "frobnicate"], ["time", "bash", "--rcfile", "F", "-c", "frobnicate"]])
def test_the_rails_are_asked_about_the_exact_words_before_anything_starts(rails, tmp_path, words, monkeypatch):
    monkeypatch.setattr(long_cli, "_start", lambda *a: pytest.fail("it was started"))
    code, out = rails("--", *words)
    assert code == 2 and "NOT STARTED" in out and "never frobnicates" in out


def test_what_the_rails_let_through_runs(rails):
    assert rails("--", "echo", "frobnicate")[0] == 0
    assert rails("--", "bash", "-c", "for i in 1 2; do echo $i; done | tail -1")[0] == 0


def test_a_turn_with_another_home_is_told_how_to_give_it_to_the_command_alone(rails, tmp_path, monkeypatch):
    monkeypatch.setattr(long_cli.rails_cli, "_installed_plugin_dir", lambda home: None if home == tmp_path / "other" else PLUGIN)
    assert rails("--", "env", f"HOME={tmp_path / 'other'}", "sh", "-c", f"test $HOME = {tmp_path / 'other'}")[0] == 0
    monkeypatch.setenv("HOME", str(tmp_path / "other"))
    code, out = rails("--", "true")
    assert code == 2 and str(tmp_path / "other") in out and "canopy long -- env HOME=" in out


@pytest.mark.parametrize("plugin", [None, "empty", "broken"])
def test_in_a_turn_nothing_starts_when_the_rails_cannot_be_asked(rails, tmp_path, monkeypatch, plugin):
    folder = tmp_path / "plugin"
    (folder / "hooks").mkdir(parents=True)
    if plugin == "broken":
        (folder / "hooks/hooks.json").write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [
            {"type": "command", "command": f"true {name}; exit 1"} for name in long_cli.RAILS]}]}}))
    monkeypatch.setattr(long_cli.rails_cli, "_installed_plugin_dir", lambda home: plugin and folder)
    code, out = rails("--", "true")
    assert code == 2 and "could not be asked" in out
    monkeypatch.delenv("CANOPY_AGENT")
    assert rails("--", "true")[0] == 0          # a person's terminal


@pytest.mark.parametrize("args", [[], ["--"], ["--foo", "pytest"], ["pytest -q"], ["--ask", "x", "--", "true"], ["--seconds", "271", "--", "true"]])
def test_a_wrong_call_is_a_usage_error(long, args):
    assert long(*args)[0] == 2


def test_a_command_that_is_not_there_failed(long):
    code, out = long("--", "no-such-program-here")
    assert code == 1 and "could not start" in out


def test_words_and_settings_reach_the_command_as_typed(long):
    out = long("--", "X=a b", "sh", "-c", 'echo "$X|$1|$#"', "-", "c  d", "--seconds")[1]
    assert "a b|c  d|2" in out


@pytest.fixture
def checkout(long, tmp_path):
    git = lambda *args: subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a@b", *args], check=True, capture_output=True)  # noqa: E731
    (tmp_path / "work/code.py").write_text("good")
    for args in (["init", "-q"], ["add", "."], ["commit", "-q", "-m", "x"]):
        git(*args)
    return git


@pytest.mark.parametrize("change", ["echo bad > code.py", "echo x > new.py", "rm code.py"])
@pytest.mark.parametrize("code", [0, 1])
def test_a_result_for_other_files_is_no_result(long, checkout, tmp_path, change, code):
    cmd = ["--", "sh", "-c", f"echo x >> ../starts; exit {code}"]
    assert long(*cmd)[0] == code
    subprocess.run(change, shell=True, check=True)
    got, out = long("--ask", _run(tmp_path).name)
    assert got == 4 and "NO RESULT for the files as they are" in out and ("new.py" in out or "code.py" in out)
    assert long(*cmd)[0] == code                                # it starts anew
    assert (tmp_path / "starts").read_text() == "x\nx\n"


def test_a_change_under_way_is_said_at_once_and_counts_at_the_end(long, checkout, tmp_path):
    cmd = ["--", "sh", "-c", "sleep 1"]
    assert long("--seconds", 0, *cmd)[0] == 3
    (tmp_path / "work/code.py").write_text("best")              # as long as before
    code, out = long("--seconds", 0, *cmd)
    assert code == 3 and "changed since it started (code.py)" in out
    assert long(*cmd)[0] == 4
    assert long(*cmd)[0] == 0


def test_a_commit_or_an_ignored_file_changes_nothing(long, checkout, tmp_path):
    (tmp_path / "work/.git/info/exclude").write_text("out.log")
    (tmp_path / "work/new.py").write_text("x")
    before = subprocess.run(["git", "status", "--porcelain"], capture_output=True).stdout
    assert long("--", "sh", "-c", "echo a > out.log")[0] == 0
    assert subprocess.run(["git", "status", "--porcelain"], capture_output=True).stdout == before      # its own index, not the repo's
    checkout("add", ".")
    checkout("commit", "-q", "-m", "y")
    code, out = long("--ask", _run(tmp_path).name)
    assert code == 0 and "changed" not in out


def test_where_changes_cannot_be_seen_it_says_so(long, checkout, tmp_path, monkeypatch):
    (tmp_path / "work/.git/info/exclude").write_text("build/")
    for folder in (tmp_path / "plain", tmp_path / "work/build"):
        folder.mkdir()
        monkeypatch.chdir(folder)
        code, out = long("--", "true")
        assert code == 0 and "cannot be seen here" in out


@pytest.fixture
def other(checkout, tmp_path, monkeypatch):
    """A second checkout, which the command reads from the first."""
    (tmp_path / "other/sub").mkdir(parents=True)
    (tmp_path / "other/sub/t.py").write_text("good")
    for args in (["init", "-q"], ["add", "."], ["commit", "-q", "-m", "x"]):
        checkout("-C", str(tmp_path / "other"), *args)
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path / "other"


@pytest.mark.parametrize("words", [["--directory", "{o}"], ["--directory={o}"], ["--prefix", "../other", "test"], ["-C", "{o}"], ["-C{o}"], ["{o}/sub/t.py"],
                                   ["bash -c 'cd {o} && uv run pytest -q'"], ["cd {o};pytest"], ["cd ~/other && pytest"], ["cd ../other\nmake -C sub"],
                                   ["PYTHONPATH=/x:{o} pytest"], ["cd link && pytest"]])
@pytest.mark.parametrize("code", [0, 1])
def test_a_change_in_another_checkout_it_names_counts(long, other, tmp_path, words, code):
    (tmp_path / "link").symlink_to(other)
    (tmp_path / "work/link").symlink_to(other)
    cmd = ["--", "sh", "-c", f"exit {code}", *[w.format(o=other) for w in words]]
    got, out = long(*cmd)
    assert got == code and "cannot be seen" not in out
    (other / "sub/t.py").write_text("bad!")
    (_run(tmp_path) / "told").unlink()                          # finished with nobody waiting for it
    got, out = long(*cmd)
    assert got == 4 and "other/sub/t.py changed" in out
    assert long(*cmd)[0] == code


@pytest.mark.parametrize("words", [["cd $D && pytest"], ["cd $(mktemp -d); pytest"], ['cd "$(pwd)/x y" && pytest'], ["make -C $D test"], ["pytest --rootdir=$D"],
                                   ["cd - && pytest"], ["cd; pytest"], ["cd no-such-folder; pytest"], ["pytest $D/tests"], ["--directory", "/"]])
def test_a_folder_that_cannot_be_told_is_said(long, other, words):
    code, out = long("--", "sh", "-c", "exit 0", *words)
    assert code == 0 and "cannot be seen here" in out


def test_words_that_go_nowhere_else_say_nothing(long, other):
    for words in (["tests", "-k", "a and b"], ["for i in 1 2; do echo $i; done > /dev/null"], ["--cov-report=term"]):
        code, out = long("--", "sh", "-c", "exit 0", *words)
        assert code == 0 and "cannot be seen" not in out


def test_an_empty_nested_repository_is_left_out_alone(long, checkout, tmp_path):
    checkout("init", "-q", "nested")
    code, out = long("--", "true")
    assert code == 0 and "cannot be seen" not in out
    (tmp_path / "work/code.py").write_text("best")
    assert long("--ask", _run(tmp_path).name)[0] == 4


def test_a_reader_that_closed_the_pipe_is_no_failed_test(long):
    code, out = long("--", "bash", "-c", "yes | head -1 && echo never")
    assert code == 4 and "such as `head`, closed it" in out and "sed -n" in out
    assert long("--", "bash", "-c", "seq 9999 | sed -n 1p && echo on")[0] == 0


@pytest.mark.parametrize("line", ["{} -- bash <<'E'\nexit 1\nE", "echo 'exit 1' | {} -- sh", "echo 'exit 1' > f; {} -- sh < f", "echo a | {} -- xargs false"])
def test_what_is_given_to_read_is_refused_not_dropped(tmp_path, line):
    env = {**{k: v for k, v in os.environ.items() if not k.startswith(("CANOPY", "CLAUDE"))}, "HOME": str(tmp_path)}
    r = subprocess.run(["bash", "-c", line.format(shlex.join(RUN))], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 2 and "was given input" in r.stderr and not list(tmp_path.glob(".canopy/long/*/run.json"))


@pytest.mark.parametrize("name", ["home", "runs", "run"])
def test_a_folder_that_cannot_be_written_is_no_failure_of_the_tests(long, tmp_path, monkeypatch, name):
    (tmp_path / "file").write_text("")                          # not a folder, so that root cannot write there either
    if name == "home":
        monkeypatch.setattr(long_cli, "ROOT", tmp_path / "file/long")
    elif name == "runs":
        monkeypatch.setattr(long_cli, "ROOT", tmp_path / "file")
    else:
        monkeypatch.setattr(long_cli, "_write", lambda *a: (_ for _ in ()).throw(OSError("No space left on device")))
    code, out = long("--", "true")
    assert code == 4 and "could not be kept" in out and "did not pass" in out


@pytest.mark.parametrize("env, seconds", [("270000", 240), ("120000", 100), (None, 100), ("x", 100), ("5000", 10)])
def test_a_call_returns_before_the_bash_call_is_cut(monkeypatch, env, seconds):
    monkeypatch.delenv("BASH_DEFAULT_TIMEOUT_MS", raising=False)
    if env:
        monkeypatch.setenv("BASH_DEFAULT_TIMEOUT_MS", env)
    assert long_cli._default_wait() == seconds


def test_old_runs_are_cleared_and_running_ones_kept(long, tmp_path):
    long("--", "true")
    old = _run(tmp_path)
    os.utime(old / "output.log", (1, 1))
    long("--seconds", 0, "--", "sleep", "60")
    going, = (p for p in (tmp_path / "long").iterdir() if p.is_dir() and p != old)
    os.utime(going / "output.log", (1, 1))
    long("--", "echo")
    assert not old.exists() and going.exists()


def test_the_name_printed_can_be_pasted(long):
    out = long("--", "sh", "-c", "echo 'a b'")[1]
    assert shlex.join(["sh", "-c", "echo 'a b'"]) in out
