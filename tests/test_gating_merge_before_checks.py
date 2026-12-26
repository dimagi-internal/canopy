"""`gh pr merge` while the PR's tests are running or failed (agent-core/gating_guard.py `merge_before_checks_refusal`).
Agents merged their own private repos' PRs that way: those repos have no required checks to hold a merge back."""
import importlib.util
import json
from pathlib import Path

import pytest

GUARD = Path(__file__).parent.parent / "plugins" / "canopy" / "agent-core" / "gating_guard.py"
_spec = importlib.util.spec_from_file_location("gating_guard_merge", GUARD)
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)

GREEN = {"name": "tests", "workflow_id": 1, "event": "pull_request", "status": "completed", "conclusion": "success"}
GOING = {**GREEN, "status": "in_progress", "conclusion": None}
FAILED = {**GREEN, "conclusion": "failure"}
MERGE = "gh pr merge 7 --repo o/r --squash"


@pytest.fixture
def github(monkeypatch):
    """What GitHub answers: `runs` (None: it cannot be read) and the PR's `state`; `asked` is every gh call."""
    says = {"runs": [GREEN], "state": "OPEN", "asked": []}

    def gh_json(args, cwd):
        says["asked"].append(args)
        if args[0] == "pr":
            return {"number": 7, "headRefOid": "abc", "url": "https://github.com/o/r/pull/7", "state": says["state"]}
        assert "head_sha=abc" in args[1]
        return None if says["runs"] is None else {"workflow_runs": says["runs"]}
    monkeypatch.setattr(guard, "_gh_json", gh_json)
    return says


@pytest.mark.parametrize("runs, said", [([GOING], "still running: tests"), ([FAILED], "failed: tests"),
                                        ([GOING, FAILED], "still running: tests")])
def test_a_merge_before_the_tests_are_green_is_refused_with_the_command_that_waits(github, runs, said):
    github["runs"] = runs
    message = guard.merge_before_checks_refusal(f"git push && {MERGE}", "/")
    assert message.startswith("BLOCKED") and said in message
    assert "canopy wait pr 7 --repo o/r && gh pr merge 7 --repo o/r --squash" in message


@pytest.mark.parametrize("runs", [[GREEN], [], None, [GREEN, FAILED], [{**GREEN, "conclusion": "cancelled"}]])
def test_green_none_unreadable_or_run_again_goes_through(github, runs):
    github["runs"] = runs
    assert guard.merge_before_checks_refusal(MERGE, "/") == ""


@pytest.mark.parametrize("command", [
    "gh pr merge 7 --repo o/r --auto", "gh pr merge 7 --disable-auto", f"canopy wait pr 7 --repo o/r && {MERGE}",
    "gh pr view 7", "git merge main", f"git commit -m '{MERGE}'"])
def test_a_merge_that_waits_and_other_commands_never_ask_github(github, command):
    github["runs"] = [GOING]
    assert guard.merge_before_checks_refusal(command, "/") == "" and not github["asked"]


def test_a_merged_pr_is_left_to_gh(github):
    github.update(runs=[GOING], state="MERGED")
    assert guard.merge_before_checks_refusal(MERGE, "/") == ""


def test_the_session_hook_applies_it_to_an_agent_only(github):
    github["runs"] = [GOING]
    payload = {"tool_name": "Bash", "cwd": "/", "tool_input": {"command": MERGE}}
    code, out, err = guard._evaluate({}, None, payload, "ada", "Ada")
    assert code == 2 and "still running" in err and not out
    assert guard._evaluate({}, None, payload, "ada", "Ada", agent=False)[0] == 0
