"""On a shared runner an agent's lent GitHub token may not read a private repo's check results: GitHub cannot
grant it. So `gh pr checks`, and a `gh pr view` or `gh pr list` that asks for them, runs as the canopy command that takes
the same arguments and falls back to the workflow jobs, in every form and behind any prefix."""
import json

import pytest

from tests.test_gating_drop import guard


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


@pytest.mark.parametrize("command", [
    "gh pr checks", "gh pr checks 403 -R o/ada", "gh pr checks -R o/ada 403", "gh pr checks --watch",
    "gh pr checks my-branch -R o/r", "gh pr checks 7 --json name,state -q '.[].name'", "gh pr checks 7 --required",
    "gh pr checks https://github.com/o/r/pull/7", "gh pr checks 7 -R o/$r",
    "gh pr checks 393 2>&1 | tail -5; gh pr view 393 --json state",
    "for p in 1 2; do gh pr checks $p --repo o/r; done", "cd x && gh pr checks 7 && gh pr checks 8",
    "s=$(gh pr checks 7)", "sleep 45; gh pr checks 2>&1 | tail -5; gh pr checks 7",
    "GH_PAGER=cat gh pr checks 7", "timeout 60 gh pr checks 7 --watch", "NO_COLOR=1 timeout -k 5 60s gh pr checks 7",
    "bash -c 'gh pr checks 7'", "until gh pr checks 7; do sleep 9; done", "if ! gh pr checks 7; then echo no; fi",
])
def test_every_form_of_the_check_runs_as_the_command_that_can_read_it(command, monkeypatch):
    assert judge(command, monkeypatch) == (0, command.replace("gh pr checks", "canopy pr-checks"), "")


@pytest.mark.parametrize("command", [
    "grep -rn 'gh pr checks 3' docs",
    'git commit -m "stop using gh pr checks 3"',
    "gh pr view 7 --json state,mergeStateStatus",
    "gh pr create --head b --title t --body 'reads statusCheckRollup'",
    "canopy wait pr 7 --seconds 0",
    "cat > t.py <<'E'\nrun('s=$(gh pr checks 7)')\ngh pr checks 7\nE",
    "git commit -m 'what to do gh pr checks 7 (gh pr checks 8)'",
    "python3 - <<'E'\nx = \"`gh pr checks 7`\"\nE",
])
def test_naming_it_or_another_read_passes_unchanged(command, monkeypatch):
    code, ran, _ = judge(command, monkeypatch)
    assert (code, ran) == (0, command)


def test_a_persons_own_machine_is_left_alone(monkeypatch):
    assert judge("gh pr checks 403", monkeypatch, runner=False)[:2] == (0, "gh pr checks 403")


def test_it_is_never_a_reason_to_refuse(monkeypatch):
    assert judge("gh pr checks 403", monkeypatch, mode="default") == (0, "gh pr checks 403", "")


def test_another_rail_still_judges_the_command_that_runs(monkeypatch):
    secret = {"tool": "Bash", "pattern": r"\bsecret\b", "message": "BLOCKED: secret."}
    code, _, err = judge("gh pr checks 7; cat secret", monkeypatch, deny=[secret])
    assert code == 2 and "BLOCKED: secret" in err


@pytest.mark.parametrize("command, runs", [
    ("gh pr view 7 --json state,statusCheckRollup -q .state", "canopy pr-view 7 --json state,statusCheckRollup -q .state"),
    ("s=$(gh pr view 7 -R o/r --json=statusCheckRollup --jq '[.statusCheckRollup[]|.name]|length'); echo $s",
     "s=$(canopy pr-view 7 -R o/r --json=statusCheckRollup --jq '[.statusCheckRollup[]|.name]|length'); echo $s"),
    ("for n in 1 2; do gh pr view $n --json title,statusCheckRollup,files | head -5; done; gh pr view 3 --json state",
     "for n in 1 2; do canopy pr-view $n --json title,statusCheckRollup,files | head -5; done; gh pr view 3 --json state"),
    ("gh pr list --json number,statusCheckRollup", "canopy pr-list --json number,statusCheckRollup"),
    ("GH_PAGER=cat timeout 60 gh pr view 7 --json 'statusCheckRollup'",
     "GH_PAGER=cat timeout 60 canopy pr-view 7 --json 'statusCheckRollup'"),
])
def test_a_view_that_asks_for_the_checks_runs_as_the_command_that_can_read_them(command, runs, monkeypatch):
    assert judge(command, monkeypatch) == (0, runs, "")


@pytest.mark.parametrize("command", [
    "gh pr view 7 --json state -q .statusCheckRollup",
    "gh pr list --json number,state",
    "gh pr view 7 --json title && echo --json statusCheckRollup",
    'git commit -m "gh pr view 7 --json statusCheckRollup is refused"',
])
def test_a_view_that_does_not_ask_for_them_is_left_alone(command, monkeypatch):
    assert judge(command, monkeypatch) == (0, command, "")
