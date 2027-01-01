"""`git push … ; gh pr merge --auto` in one command (agent-core/gating-baseline.json): GitHub can queue the commit from
before the push, and the merge queue then tests the old version. `--match-head-commit` binds the merge to the new one."""
import importlib.util
from pathlib import Path

import pytest

GUARD = Path(__file__).parent.parent / "plugins" / "canopy" / "agent-core" / "gating_guard.py"
_spec = importlib.util.spec_from_file_location("gating_guard_push_queue", GUARD)
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)

QUEUE = "gh pr merge 7 --repo o/r --auto"
BOUND = f'{QUEUE} --match-head-commit "$(git rev-parse HEAD)"'


def judge(command):
    return guard._evaluate({}, None, {"tool_name": "Bash", "cwd": "/", "permission_mode": "bypassPermissions",
                                      "tool_input": {"command": command}}, "ada", "Ada")


@pytest.mark.parametrize("command", [
    f"git push && {QUEUE}",
    f"git commit -qam x && git push -q 2>/dev/null; git status -sb | head -3\n{QUEUE} --merge; sleep 5",
    f"git push -q origin b 2>&1 | grep -v remote | tail -3; {QUEUE}",
    f"git -C /w/repo push origin b\n{QUEUE}",
    "git push && gh pr merge --auto 7",
    f"git push && {QUEUE} && echo --match-head-commit",
    f"canopy queue restack 7 && {QUEUE}",                           # it pushes too
    f"canopy queue restack 7 --repo o/r --after abc123; {QUEUE}",
])
def test_queueing_right_after_a_push_is_refused_with_the_bound_form(command):
    code, _, err = judge(command)
    assert code == 2 and "git push && canopy queue merge" in err


@pytest.mark.parametrize("command", [
    f"git push && {BOUND}",
    f"git push && gh pr merge 7 \\\n  --auto \\\n  --match-head-commit abc123",
    f"git push -u origin b && gh pr create --fill && {QUEUE}",       # a new pull request has no older commit
    f"git push && canopy wait pr 7 --repo o/r && {QUEUE}",           # waited for in between
    f"git push origin --delete old; {QUEUE}",
    QUEUE,
    f"{QUEUE}; git push origin other",
    "git push; gh pr view 7",
    "canopy queue restack 7 && canopy queue merge 7",
    f"canopy queue restack --help; {QUEUE}",
    f"git commit -m 'never git push; {QUEUE}'",
    f"cat > notes.md <<'EOF'\ngit push\n{QUEUE}\nEOF",
])
def test_everything_else_runs(command):
    assert judge(command)[0] == 0


def test_the_command_it_gives_runs():
    """It gave a shell loop, and the plain bound merge before that: both met GitHub's refusal of a push it had not taken in."""
    _, _, err = judge(f"git push && {QUEUE}")
    advice = next(line.strip() for line in err.splitlines() if line.strip().startswith("git push && "))
    assert advice == "git push && canopy queue merge <n> --repo <owner/repo>"
    assert judge(advice.replace("<n>", "7").replace("<owner/repo>", "o/r"))[0] == 0


# --- what a pattern cannot tell: `bash -c`, and a merge without `--auto` where the branch has a merge queue ------

@pytest.fixture
def rules(monkeypatch):
    says = {"rules": [{"type": "merge_queue"}], "asked": 0}

    def gh_json(args, cwd):
        says["asked"] += 1
        if args[0] == "pr":
            return {"baseRefName": "main", "headRefName": "fix", "url": "https://github.com/o/r/pull/7"}
        return says["rules"] if "/rules/branches/main" in args[1] else None
    monkeypatch.setattr(guard, "_gh_json", gh_json)
    return says


PLAIN = "gh pr merge 7 --repo o/r"


@pytest.mark.parametrize("command", [
    f"git push && {PLAIN}", f"git push; {PLAIN} --squash", f"bash -c 'git push && {PLAIN}'",
    f"bash -lc 'git push && {QUEUE}'", f"git push && bash -c '{QUEUE}'", f"bash -c 'git push'; {PLAIN}"])
def test_every_way_into_a_merge_queue_right_after_a_push_is_refused(rules, command):
    code, _, err = judge(command)
    assert code == 2 and "git push && canopy queue merge 7 --repo o/r" in err


@pytest.mark.parametrize("found", [[], [{"type": "deletion"}], None])
def test_without_a_merge_queue_or_when_that_is_not_known_the_plain_merge_runs(rules, found):
    rules["rules"] = found
    assert judge(f"git push && {PLAIN} --squash")[0] == 0


@pytest.mark.parametrize("command", [
    f"git push && {PLAIN} --match-head-commit abc", f"{PLAIN}; git push", f"git push -u origin b && gh pr create --fill && {PLAIN}",
    f"git push && canopy wait pr 7 --repo o/r && {PLAIN}", f"git push origin --delete old; {PLAIN}", PLAIN,
    f"git commit -m 'git push; {PLAIN}'", f"echo \"bash -c 'git push && {QUEUE}'\"", f"cat > n.md <<'EOF'\ngit push\n{PLAIN}\nEOF"])
def test_everything_else_runs_and_asks_github_nothing(rules, command):
    assert guard.merge_right_after_push_refusal(command, "/") == "" and not rules["asked"]


def test_a_landing_script_with_its_own_steps_in_between_runs(rules, tmp_path):
    script = tmp_path / "land.sh"
    script.write_text(f"push() {{ git push --quiet; }}\npush\nwait_for_checks\n{QUEUE} || true\n")
    assert judge(f"bash {script}")[0] == 0


@pytest.mark.parametrize("command", [
    f"git push origin :old-branch; {PLAIN}", f"git push origin +:old; {PLAIN}", f"git -C /usr push && {PLAIN}",
    f"cd /usr && git push && cd /tmp && {PLAIN}", f'cd "$A" && git push && cd "$B" && {PLAIN}', f"git push && gh pr checks 7 --watch && {PLAIN}",
    f"git push && gh run watch 5 && {PLAIN}", f"git push; sleep 20; {PLAIN}", f"git push origin other && {PLAIN}",
    f"git push origin fix:other && {PLAIN}"])
def test_a_push_of_something_else_or_long_before_does_not_hold_the_merge(rules, command):
    assert judge(command)[0] == 0


@pytest.mark.parametrize("push", ["git push origin fix", "git push -u origin HEAD", "git push origin HEAD:refs/heads/fix", "git push origin +fix"])
def test_a_push_of_its_own_branch_does(rules, push):
    assert judge(f"{push} && {PLAIN}")[0] == 2
