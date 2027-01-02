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
RUN = [sys.executable, "-c", "from orchestrator.long_cli import long_cmd; long_cmd()"]


@pytest.fixture
def long(tmp_path, monkeypatch):
    monkeypatch.setattr(long_cli, "ROOT", tmp_path / "long")
    (tmp_path / "work").mkdir()
    monkeypatch.chdir(tmp_path / "work")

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
    env = {**os.environ, "HOME": str(tmp_path)}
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
    env = {**os.environ, "HOME": str(tmp_path)}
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


def test_a_failure_inside_a_pipe_counts(long):
    assert long("--", "bash", "-c", "false | tail -1")[0] == 1


@pytest.mark.parametrize("args", [[], ["--"], ["--foo", "pytest"], ["pytest -q"], ["--ask", "x", "--", "true"], ["--seconds", "271", "--", "true"]])
def test_a_wrong_call_is_a_usage_error(long, args):
    assert long(*args)[0] == 2


def test_a_command_that_is_not_there_failed(long):
    code, out = long("--", "no-such-program-here")
    assert code == 1 and "could not start" in out


def test_words_and_settings_reach_the_command_as_typed(long):
    out = long("--", "X=a b", "sh", "-c", 'echo "$X|$1|$#"', "-", "c  d", "--seconds")[1]
    assert "a b|c  d|2" in out


def test_it_says_when_the_files_changed_after_the_start(long, tmp_path):
    for args in (["init", "-q"], ["-c", "user.name=a", "-c", "user.email=a@b", "commit", "-q", "--allow-empty", "-m", "x"]):
        subprocess.run(["git", *args], check=True)
    assert "changed" not in long("--", "sh", "-c", "exit 0")[1]
    (tmp_path / "work/new.py").write_text("x")
    assert "files in that folder changed" in long("--ask", _run(tmp_path).name)[1]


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
