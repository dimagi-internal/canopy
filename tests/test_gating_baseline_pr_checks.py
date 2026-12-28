"""On a shared runner an agent's lent GitHub token may not read a private repo's check results: GitHub cannot
grant it. So `gh pr checks`, with a number or for the current branch, runs as the canopy command that falls back to the workflow runs. Any other form
runs as written, since in a public repo it works."""
import json

import pytest

from tests.test_gating_drop import guard


THIS_BRANCH = '"$(gh pr view --json number -q .number)"'


def judge(command, monkeypatch, runner=True, mode="bypassPermissions", deny=()):
    if runner:
        monkeypatch.setenv("CANOPY_REQUESTED_BY", "")
    else:
        monkeypatch.delenv("CANOPY_REQUESTED_BY", raising=False)
    code, out, err = guard._evaluate({"deny": list(deny), "approve": []}, None, {
        "tool_name": "Bash", "cwd": "/", "permission_mode": mode,
        "tool_input": {"command": command}}, "ada", "Ada")
    ran = json.loads(out)["hookSpecificOutput"]["updatedInput"]["command"] if out else command
    return code, ran, err


@pytest.mark.parametrize("command, runs", [
    ("gh pr checks 403 -R o/ada", "canopy wait pr 403 -R o/ada --seconds 0"),
    ("gh pr checks -R o/ada 403", "canopy wait pr 403 -R o/ada --seconds 0"),
    ("gh pr checks 393 2>&1 | tail -5; gh pr view 393 --json state",
     "canopy wait pr 393 --seconds 0 2>&1 | tail -5; gh pr view 393 --json state"),
    ("for p in 1 2; do gh pr checks $p --repo o/r; done",
     "for p in 1 2; do canopy wait pr $p --repo o/r --seconds 0; done"),
    ("cd x && gh pr checks 7 && gh pr checks 8", "cd x && canopy wait pr 7 --seconds 0 && canopy wait pr 8 --seconds 0"),
    ("s=$(gh pr checks 7)", "s=$(canopy wait pr 7 --seconds 0)"),
    ("gh pr checks", f"canopy wait pr {THIS_BRANCH} --seconds 0"),
    ("sleep 45; gh pr checks 2>&1 | tail -5; gh pr checks 7",
     f"sleep 45; canopy wait pr {THIS_BRANCH} --seconds 0 2>&1 | tail -5; canopy wait pr 7 --seconds 0"),
])
def test_the_check_is_read_with_the_command_that_can(command, runs, monkeypatch):
    assert judge(command, monkeypatch) == (0, runs, "")


@pytest.mark.parametrize("command", [
    "gh pr checks --watch",
    "gh pr checks my-branch -R o/r",
    "gh pr checks 7 --json name,state",
    "gh pr checks 7 --required",
    "gh pr view 7 --json state,statusCheckRollup -q .state",
])
def test_a_form_with_no_plain_equivalent_runs_as_written(command, monkeypatch):
    assert judge(command, monkeypatch) == (0, command, "")


@pytest.mark.parametrize("command", [
    "grep -rn 'gh pr checks 3' docs",
    'git commit -m "stop using gh pr checks 3"',
    "gh pr view 7 --json state,mergeStateStatus",
    "gh pr create --head b --title t --body 'reads statusCheckRollup'",
    "canopy wait pr 7 --seconds 0",
])
def test_naming_it_or_another_read_passes_unchanged(command, monkeypatch):
    code, ran, _ = judge(command, monkeypatch)
    assert (code, ran) == (0, command)


@pytest.mark.parametrize("command", ["gh pr checks 2>&1", "gh pr checks 2>/dev/null", "gh pr checks 2> err.txt",
                                     "gh pr checks -R o/r 2>&1", "gh pr checks 22>&1"])
def test_the_number_of_a_redirect_is_not_a_pull_request(command, monkeypatch):
    """Else the checks of pull request 2 are read as this one's."""
    ran = judge(command, monkeypatch)[1]
    assert "wait pr 2" not in ran and command[command.index("2"):] in ran


def test_a_persons_own_machine_is_left_alone(monkeypatch):
    assert judge("gh pr checks 403", monkeypatch, runner=False)[:2] == (0, "gh pr checks 403")


def test_it_is_never_a_reason_to_refuse(monkeypatch):
    assert judge("gh pr checks 403", monkeypatch, mode="default") == (0, "gh pr checks 403", "")


def test_another_rail_still_judges_the_command_that_runs(monkeypatch):
    secret = {"tool": "Bash", "pattern": r"\bsecret\b", "message": "BLOCKED: secret."}
    code, _, err = judge("gh pr checks 7; cat secret", monkeypatch, deny=[secret])
    assert code == 2 and "BLOCKED: secret" in err
