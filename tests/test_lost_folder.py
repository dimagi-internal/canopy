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
                   home / ".canopy-clones/a clone", home.parent / "s2/secret", home / ".canopy-scratch/w"):
        folder.mkdir(parents=True)
    for clone in (home, *(home / ".canopy-clones").iterdir(), scratch / "deck"):
        (clone / ".git").touch()  # a file, as in a worktree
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
    for command, failed in (("cd .canopy-clones/cw && ls", True), ("cd .canopy-clones/cw\nls", False)):  # the second goes on
        said = session(command, bash(".canopy-clones/cw"), clone, failed)
        assert f"cd {clone}" in said and "already" in said and "absolute" in said


@pytest.mark.parametrize("command, folder, cwd, found", [
    ("cd .canopy-clones/canopy", ".canopy-clones/canopy", ".canopy-clones/cw", ".canopy-clones/canopy"),
    ("cd .canopy-clones/cw/", ".canopy-clones/cw/", ".canopy-clones/cw/apps", ".canopy-clones/cw"),
    ("cd ../../.canopy-scratch/w", "../../.canopy-scratch/w", "my dir", ".canopy-scratch/w"),
    ("cd ./.canopy-scratch/w", "./.canopy-scratch/w", "my dir", ".canopy-scratch/w"),
    ("cd 'a clone'", "a clone", ".canopy-clones/cw", ".canopy-clones/a clone"),
    ("D=.canopy-scratch/w; cd $D", ".canopy-scratch/w", "my dir", ".canopy-scratch/w"),
    ("cd cw", "cw", "my dir", ".canopy-clones/cw"),
    ('cd .canopy-clones/"cw"; ls', ".canopy-clones/cw", "my dir", ".canopy-clones/cw"),
    ("cd a\\ clone; ls", "a clone", ".canopy-clones/cw", ".canopy-clones/a clone"),
    ("cd cw; python3 - <<'E'\nprint(\"it's\")\nE", "cw", "my dir", ".canopy-clones/cw"),
    ("canopy agent list >/dev/null; cd canopy", "canopy", "my dir", ".canopy-clones/canopy"),
    ("(cd cw && ls)", "cw", "my dir", ".canopy-clones/cw"),
])
def test_the_folder_is_named_whole(session, command, folder, cwd, found):
    said = session(command, bash(folder), session.home / cwd)
    assert f": {session.home / found}. " in said and "already" not in said


def test_a_path_made_with_pwd_is_understood(session):
    at = session.home / ".canopy-clones/cw"
    for written in ('"$PWD/.canopy-clones/cw"', "${PWD}/.canopy-clones/cw"):
        assert f"cd {at}`" in session(f"cd {written}; ls", bash(f"{at}/.canopy-clones/cw"), at)


@pytest.mark.parametrize("command, output, failed, cwd", [
    ("cd {home}/.canopy-clones/cw && cat log", bash("cw"), False, ".canopy-clones/cw"),
    ('cd .canopy-clones/cw && grep -n "cd: cw" log', "12:" + bash(".canopy-clones/cw"), False, ".canopy-clones/cw"),
    ('cd cw; grep -h "cd: cw" log', bash("cw"), False, ".canopy-clones/cw"),
    ("cd cw && cat log", bash("cw"), False, ".canopy-clones/cw"),               # had it failed, the whole would have
    ("cd cw && cat log x", bash("cw") + "\ncat: x: No such file or directory", True, ".canopy-clones/cw"),
    ("cd cw; cat log", "starting\n" + bash("cw"), False, ".canopy-clones/cw"),  # its error would have come first
    ("git -C cw log | cat - log", bash("cw"), False, ".canopy-clones"),         # the folder is there
    ("cd cw; ./build.sh", "./build.sh: line 3: cd: cw: No such file or directory", False, ".canopy-clones/cw"),
    ("echo cd cw; cat log", bash("cw"), False, "my dir"),
])
def test_an_error_the_output_only_quotes_is_no_failed_cd(session, command, output, failed, cwd):
    assert session(command.format(home=session.home), output, session.home / cwd, failed) == ""


def test_a_folder_above_the_shell_does_not_hide_another_that_fits(session):
    (session.home / ".canopy-clones/cw/canopy").mkdir()
    said = session("cd canopy", bash("canopy"), session.home / ".canopy-clones/cw/apps")
    assert f"{session.home}/.canopy-clones/cw/canopy" in said and f"{session.home}/.canopy-clones/canopy" in said
    assert "`cd /" not in said


def test_the_one_the_shell_is_in_is_marked_among_several(session):
    (session.scratch / "cw/.git").mkdir(parents=True)
    assert f"{session.home}/.canopy-clones/cw (the shell was in it)" in session("cd cw", bash("cw"), session.home / ".canopy-clones/cw")


@pytest.mark.parametrize("command", [
    "git clone -q https://host/o/deck 2>/dev/null; cd deck", "git clone git@host:o/deck.git 2>/dev/null\ncd deck/src",
    "gh repo clone o/x deck 2>/dev/null; cd deck", "git worktree add -q ../deck main 2>/dev/null; cd ../deck",
    "D=deck; git clone -q u $D 2>/dev/null; cd $D",
])
def test_a_folder_this_command_failed_to_make_is_not_looked_for(session, command):
    (session.scratch / "deck/src").mkdir()
    assert session(command, bash(command.split("cd ")[-1].replace("$D", "deck"))) == ""


def test_a_failed_clone_that_said_so_is_not_answered_with_an_old_folder(session):
    assert session("git clone https://host/o/deck; cd deck", "fatal: repository not found\n" + bash("deck")) == ""


def test_the_reset_claude_code_reports_does_not_hide_the_error(session):
    for error in (f"Shell cwd was reset to /x\n{bash('cw')}", f"{bash('cw')}\nShell cwd was reset to /x"):
        assert str(session.home / ".canopy-clones/cw") in session("cd cw && ls", error, failed=True)


def test_a_clone_in_the_scratch_folder_is_found(session):
    assert f"{session.scratch}/deck" in session("cd deck", bash("deck"))


@pytest.mark.parametrize("command, output", [
    ("ssh host 'cd .canopy-clones/cw && git pull'", bash(".canopy-clones/cw")),
    ("ssh host <<'EOF'\ncd .canopy-clones/cw\nEOF", bash(".canopy-clones/cw")),
    ("cd .canopy-clones/cw; ssh host 'cd .canopy-clones/cw; ls'", bash(".canopy-clones/cw")),
    ("timeout 60 /usr/bin/ssh -T host <<EOF\ncd .canopy-clones/cw\nEOF", bash(".canopy-clones/cw")),
    ("H=host; $SSH $H cd .canopy-clones/cw \\; ls\ncd .canopy-clones/cw", bash(".canopy-clones/cw")),
    ("docker exec -i box sh <<EOF\ncd .canopy-clones/cw\nEOF", "sh: 1: cd: can't cd to .canopy-clones/cw"),
    ("docker compose exec web sh -c 'x'; cd .canopy-clones/cw", "sh: 1: cd: can't cd to .canopy-clones/cw"),
    ("kubectl exec -i pod -- sh <<EOF\ncd .canopy-clones/cw\nEOF", "sh: 1: cd: can't cd to .canopy-clones/cw"),
    ("gcloud compute ssh box <<EOF\ncd .canopy-clones/cw\nEOF", bash(".canopy-clones/cw")),
    ("bin/on-the-box <<EOF\ncd .canopy-clones/cw\nEOF", bash(".canopy-clones/cw")),
])
def test_a_cd_on_another_machine_gets_no_word_about_a_folder_here(session, command, output):
    assert session(command, output, session.home / "my dir") == ""


@pytest.mark.parametrize("command, cwd", [
    ("cd out", "."), ("cd tests", "."), ("cd tests", ".canopy-clones/cw/apps"), ("cd ../tests", ".canopy-clones/cw/apps"),
    ("cd docs", ".canopy-clones/cw"), ("cd 'my dir'", ".canopy-clones/cw"), ("cd src", "my dir"),
])
def test_a_common_name_elsewhere_is_not_recommended(session, command, cwd):
    """`cd out` was sent to other/out, and `cd tests` to vendor/tests."""
    for folder in ("other/out", "vendor/.git", "vendor/tests", "docs", ".canopy-clones/canopy/tests", ".canopy-clones/src", ".canopy-scratch/src"):
        (session.home / folder).mkdir(parents=True, exist_ok=True)
    folder = command[3:].strip("'")
    assert session(command, bash(folder), session.home / cwd) == ""


def test_a_folder_of_the_shells_own_clone_is_named_not_recommended(session):
    (session.home / ".canopy-clones/cw/tests").mkdir()
    said = session("cd tests", bash("tests"), session.home / ".canopy-clones/cw/apps")
    assert f"There is a folder of that name: {session.home}/.canopy-clones/cw/tests." in said and "`cd /" not in said


def test_nothing_is_claimed_about_the_next_command(session):
    """A helper's shell goes back to its first folder after each command, the session's own does not."""
    for cwd in ("my dir", ".canopy-clones/cw"):
        said = session("cd .canopy-clones/cw", bash(".canopy-clones/cw"), session.home / cwd)
        assert said and "keeps its folder" not in said and " is in it" not in said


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
    (session.scratch / "cw/.git").mkdir(parents=True)
    said = session("cd cw", bash("cw"))
    assert str(session.home / ".canopy-clones/cw") in said and str(session.scratch / "cw") in said and "`cd /" not in said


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
    (tmp_path / "tmp.X/cw/.git").mkdir(parents=True)
    assert f"{tmp_path}/tmp.X/cw" in session("cd cw", bash("cw"), tmp_path / "tmp.X/gg/src")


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
