"""lost_folder: after a relative `cd` that failed, the agent is told where that folder is."""
import importlib.util
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests._speed import limit

HOOKS = Path(__file__).resolve().parents[1] / "plugins/canopy/hooks"
SID = "082b8d26-9645-4d4a-a03e-27062aa5533f"


@pytest.fixture
def session(tmp_path, monkeypatch):
    """A session's folder with two clones in it, its scratch folder, and the hook as Claude Code starts it."""
    home, scratch = tmp_path / "home/work/sessions/s1", tmp_path / f"tmp/claude-{os.getuid()}/-s1/{SID}/scratchpad"
    for folder in (home / ".canopy-clones/cw/apps", home / ".canopy-clones/canopy", home / "my dir", scratch / "deck",
                   scratch / "helper-a1/site", home.parent / "s2/secret", home / ".canopy-scratch/w"):
        folder.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(home))
    monkeypatch.setenv("CLAUDE_CODE_TMPDIR", str(tmp_path / "tmp"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.syspath_prepend(str(HOOKS))
    spec = importlib.util.spec_from_file_location("credential_guard_for_folders", HOOKS / "credential_guard.py")
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)

    def tell(command, error, cwd=home, failed=False, **extra):
        data = {"session_id": SID, "tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd), **(
            {"hook_event_name": "PostToolUseFailure", "error": f"Exit code 1\n{error}"} if failed else
            {"hook_event_name": "PostToolUse", "tool_response": {"stdout": error, "stderr": "", "interrupted": False}}), **extra}
        said = io.StringIO()
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(data)))
        monkeypatch.setattr("sys.stdout", said)
        assert guard.main([]) == 0
        answer = json.loads(said.getvalue() or "{}").get("hookSpecificOutput", {})
        assert not answer or answer["hookEventName"] == data["hook_event_name"]
        return answer.get("additionalContext", "")

    tell.home, tell.scratch, tell.guard = home, scratch, guard
    return tell


def bash(folder):
    return f"/bin/bash: line 1: cd: {folder}: No such file or directory"


def test_a_cd_into_the_folder_the_shell_is_in_already_is_told_so(session):
    """One session tried the same relative folder eight times from inside it."""
    clone = session.home / ".canopy-clones/cw"
    for failed in (True, False):  # with `&&` the command fails; with a new line after the cd it goes on and ends well
        said = session("cd .canopy-clones/cw && ls", bash(".canopy-clones/cw"), clone, failed)
        assert f"cd {clone}" in said and "already" in said and "absolute" in said


@pytest.mark.parametrize("command, folder, cwd, found", [
    ("cd .canopy-clones/canopy", ".canopy-clones/canopy", ".canopy-clones/cw", ".canopy-clones/canopy"),
    ("cd .canopy-clones/cw/", ".canopy-clones/cw/", ".canopy-clones/cw/apps", ".canopy-clones/cw"),
    ("cd ../../.canopy-scratch/w", "../../.canopy-scratch/w", "my dir", ".canopy-scratch/w"),
    ("cd ./.canopy-scratch/w", "./.canopy-scratch/w", "my dir", ".canopy-scratch/w"),
    ("cd 'my dir'", "my dir", ".canopy-clones/cw", "my dir"),
    ("D=.canopy-scratch/w; cd $D", ".canopy-scratch/w", "my dir", ".canopy-scratch/w"),
    ("cd cw", "cw", "my dir", ".canopy-clones/cw"),
])
def test_the_folder_is_named_whole(session, command, folder, cwd, found):
    said = session(command, bash(folder), session.home / cwd)
    path = str(session.home / found)
    assert (f"cd '{path}'" if " " in path else f"cd {path}") in said


def test_a_folder_in_the_scratch_folder_or_a_helpers_is_found(session):
    assert f"cd {session.scratch}/deck" in session("cd deck", bash("deck"))
    assert f"cd {session.scratch}/helper-a1/site" in session("cd site", bash("site"))


@pytest.mark.parametrize("command, error", [
    ("pushd cw", "bash: pushd: cw: No such file or directory"),
    ("git -C cw log", "fatal: cannot change to 'cw': No such file or directory"),
    ("cd cw", "(eval):cd:1: no such file or directory: cw"),
    ("cd cw", "zsh: cd: no such file or directory: cw"),
    ("cd cw", "sh: 1: cd: can't cd to cw"),
])
def test_other_shells_and_commands_say_it_their_way(session, command, error):
    assert str(session.home / ".canopy-clones/cw") in session(command, error)


def test_several_folders_of_that_name_are_all_named_and_none_is_picked(session):
    (session.scratch / "cw").mkdir()
    said = session("cd cw", bash("cw"))
    assert str(session.home / ".canopy-clones/cw") in said and str(session.scratch / "cw") in said and "Use `cd" not in said


def test_a_link_and_the_folder_it_leads_to_are_one(session):
    (session.scratch / "cw").symlink_to(session.home / ".canopy-clones/cw")
    assert session("cd cw", bash("cw")).count("/cw") == 1


@pytest.mark.parametrize("command, error, cwd", [
    ("cd nowhere", bash("nowhere"), "."),
    ("cd s2/secret", bash("s2/secret"), "."),                    # another session's
    ("cd /gone/cw", bash("/gone/cw"), "."),
    ("cat log", bash("cw"), "."),                                # a log that holds the line
    ("cd .canopy-clones/cw && cat x", "cat: x: No such file or directory", "."),
    ("cd cw/../../..", bash("cw/../../.."), "."),
    ("cd ..", bash(".."), "."),
    ("cd 'a\0b'", bash("a\0b"), "."),
])
def test_nothing_is_said_where_there_is_nothing_to_say(session, command, error, cwd):
    assert session(command, error, session.home / cwd) == ""


def test_nothing_is_looked_for_beside_or_above_the_sessions_own_folder(session, monkeypatch, tmp_path):
    assert session("cd work", bash("work")) == ""
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path / "home"))  # a session opened in the home folder
    (tmp_path / "home/Documents/plans").mkdir(parents=True)
    assert session("cd plans", bash("plans"), tmp_path / "home") == ""


def test_a_clone_outside_the_sessions_folder_is_known_while_the_shell_is_in_it(session, tmp_path):
    (tmp_path / "tmp.X/gg/src").mkdir(parents=True)
    (tmp_path / "tmp.X/cw").mkdir()
    assert f"cd {tmp_path}/tmp.X/cw" in session("cd cw", bash("cw"), tmp_path / "tmp.X/gg/src")


def test_a_folder_that_was_deleted_under_the_shell_or_no_folder_given_breaks_nothing(session):
    assert str(session.home / ".canopy-clones/cw") in session("cd cw", bash("cw"), "/gone/away")
    assert str(session.home / ".canopy-clones/cw") in session("cd cw", bash("cw"), "")


def test_many_folders_take_no_time(session):
    for i in range(3_000):
        (session.scratch / f"d{i}").mkdir()
    start = time.process_time()
    assert str(session.home / ".canopy-clones/cw") in session("cd cw", bash("cw") + "\n" + "x: cd: y\n" * 200_000)
    assert time.process_time() - start < limit(1)


def test_a_dead_login_in_the_same_answer_keeps_its_own_word(session, monkeypatch):
    stop = {"continue": False, "stopReason": "x"}
    monkeypatch.setattr(session.guard, "after_tool", lambda data: dict(stop))
    assert session("cd cw", bash("cw")) == ""
    told = {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "dead login."}}
    monkeypatch.setattr(session.guard, "after_tool", lambda data: told)
    said = session("cd cw", bash("cw"))
    assert said.startswith("dead login.") and ".canopy-clones/cw" in said


def test_as_claude_code_starts_it(session):
    data = {"session_id": SID, "hook_event_name": "PostToolUseFailure", "tool_name": "Bash", "cwd": str(session.home / "my dir"),
            "tool_input": {"command": "cd cw && ls"}, "error": "Exit code 1\n" + bash("cw")}
    ran = subprocess.run([sys.executable, str(HOOKS / "credential_guard.py")], input=json.dumps(data), capture_output=True, text=True)
    assert ran.returncode == 0 and str(session.home / ".canopy-clones/cw") in ran.stdout
