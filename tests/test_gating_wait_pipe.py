"""`canopy wait … | tail && gh pr merge` (agent-core/gating-baseline.json): the pipe answers for the wait, so the merge
runs whatever the checks said. A pipe that only trims the text is taken out; any other is refused."""
import importlib.util
import json
from pathlib import Path

import pytest

GUARD = Path(__file__).parent.parent / "plugins" / "canopy" / "agent-core" / "gating_guard.py"
_spec = importlib.util.spec_from_file_location("gating_guard_wait_pipe", GUARD)
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)

MERGE = "gh pr merge 7 --repo o/r --squash"


def judge(command, mode="bypassPermissions"):
    """The command as it will run, or the refusal."""
    code, out, err = guard._evaluate({}, None, {"tool_name": "Bash", "cwd": "/", "permission_mode": mode,
                                                "tool_input": {"command": command}}, "ada", "Ada")
    if code:
        return err
    return json.loads(out)["hookSpecificOutput"]["updatedInput"]["command"] if out else command


@pytest.mark.parametrize("command, runs", [
    (f"canopy wait pr 7 --repo o/r | tail -2 && {MERGE}", f"canopy wait pr 7 --repo o/r && {MERGE}"),
    (f"canopy wait pr 7 2>&1 | tail -n 3 | head -1 && {MERGE}", f"canopy wait pr 7 2>&1 && {MERGE}"),
    (f"git log | head -1; canopy wait pr 7 |tail -2 &&\n  {MERGE}", f"git log | head -1; canopy wait pr 7 &&\n  {MERGE}"),
    (f"canopy wait checks 7 | tail -2 && {MERGE}", f"canopy wait checks 7 && {MERGE}"),
    (f"canopy wait run 5 | cat && echo ok && {MERGE} --auto", f"canopy wait run 5 && echo ok && {MERGE} --auto"),
])
def test_a_pipe_that_only_trims_is_taken_out(command, runs):
    assert judge(command) == runs


@pytest.mark.parametrize("command", [f"canopy wait pr 7 | tee /tmp/x && {MERGE}",
                                     f"canopy wait checks 7 | tee /tmp/x && {MERGE}",
                                     f"canopy pr-checks 7 -R o/r 2>&1 | grep -q pass && {MERGE}",
                                     f"canopy wait pr 7 | grep settled && {MERGE}",
                                     f"canopy wait pr 7 | tail -3 | grep settled && {MERGE}"])
def test_any_other_pipe_is_refused_with_the_plain_form(command):
    said = judge(command)
    assert said.startswith("BLOCKED") and "canopy wait pr <n> --repo <owner/repo> && gh pr merge" in said


def test_it_is_refused_where_a_person_would_be_asked():
    assert judge(f"canopy wait pr 7 | tail -2 && {MERGE}", mode="default").startswith("BLOCKED")


@pytest.mark.parametrize("command", [
    f"canopy wait pr 7 --repo o/r && {MERGE}",
    f"canopy wait pr 7 --repo o/r >/tmp/x 2>&1 && {MERGE}",
    "canopy wait pr 7 | tail -2",
    "canopy wait pr 7 | tail -2 && gh pr view 7",
    f"git log | tail -2 && canopy wait pr 7 && {MERGE}",
    f"git commit -m 'never canopy wait pr 7 | tail -2 && {MERGE}'",
])
def test_everything_else_runs_as_written(command):
    assert judge(command) == command
