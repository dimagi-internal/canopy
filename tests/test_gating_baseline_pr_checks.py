"""On a shared runner an agent's lent GitHub token may not read a private repo's check results: GitHub cannot
grant it. So `gh pr checks`, and a `gh pr view` or `gh pr list` that asks for them, runs as the canopy command that takes
the same arguments and falls back to the workflow jobs, in every form and behind any prefix."""
import json
import re
import time

import pytest

from tests.test_gating_drop import guard
from tests._speed import limit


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


@pytest.mark.parametrize("command, runs", [
    ("gh -R o/r pr checks 7", "canopy pr-checks -R o/r 7"),
    ("gh --repo o/r pr checks 7 --watch", "canopy pr-checks --repo o/r 7 --watch"),
    ("gh --repo=o/r pr checks 7", "canopy pr-checks --repo=o/r 7"),
    ("gh pr -R o/r checks 7", "canopy pr-checks -R o/r 7"),
    ('gh -R "$repo" pr checks 7; gh pr checks 8', 'canopy pr-checks -R "$repo" 7; canopy pr-checks 8'),
    ("gh -R 'o/r' pr checks 7", "canopy pr-checks -R 'o/r' 7"),
    ("/usr/bin/gh pr checks 7", "canopy pr-checks 7"),
    ("s=$(timeout 60 /usr/bin/gh -R o/r pr checks 7)", "s=$(timeout 60 canopy pr-checks -R o/r 7)"),
    ("echo 7 | xargs gh pr checks", "echo 7 | xargs canopy pr-checks"),
    ("echo 7 8 | xargs -n 1 -P4 -I{} gh pr checks {} -R o/r",
     "echo 7 8 | xargs -n 1 -P4 -I{} canopy pr-checks {} -R o/r"),
    ("printf '7\\n' | xargs -I {} gh -R o/r pr checks {}", "printf '7\\n' | xargs -I {} canopy pr-checks -R o/r {}"),
    ("gh -R o/r pr view 7 --json statusCheckRollup", "canopy pr-view -R o/r 7 --json statusCheckRollup"),
    ("/usr/bin/gh pr --repo o/r list --json number,statusCheckRollup",
     "canopy pr-list --repo o/r --json number,statusCheckRollup"),
    ("echo 7 | xargs -I{} gh pr view {} --json statusCheckRollup",
     "echo 7 | xargs -I{} canopy pr-view {} --json statusCheckRollup"),
])
def test_the_repo_before_the_verb_a_full_path_and_xargs_are_the_same_command(command, runs, monkeypatch):
    assert judge(command, monkeypatch) == (0, runs, "")


@pytest.mark.parametrize("command", [
    "gh -R o/r pr view 7 --json state", "ls | xargs grep -n 'gh pr checks'", "echo gh -R o/r pr checks 7",
    "echo 'x\ngh -R \"$r\" pr checks 7'", "cat > t.sh <<'E'\ngh -R \"$r\" pr checks 7\nE",
    "gh -R o/r run list && echo pr checks", "gh api repos/o/r/pulls/7 --jq '.checks'", "xgh pr checks 7",
])
def test_what_only_looks_like_it_is_left_alone(command, monkeypatch):
    assert judge(command, monkeypatch) == (0, command, "")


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


@pytest.mark.parametrize("text", ["xargs " + "-n " * 4000 + "x", "xargs " * 4000, "xargs " + "-n 1 " * 4000,
                                  "gh " + "-R o/r " * 4000, "/a/" * 8000 + "gh", "gh pr view " + "a " * 8000])
def test_a_long_command_does_not_hold_these_rules(text):
    rules = [r for r in guard.load_baseline()["always"] if "canopy pr-" in r.get("put", "")]
    assert len(rules) == 2
    started = time.monotonic()
    assert not any(re.search(r["pattern"], text) for r in rules)
    assert time.monotonic() - started < limit(2)
