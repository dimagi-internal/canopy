"""`git push … ; gh pr merge --auto` in one command (agent-core/gating-baseline.json): GitHub can queue the commit from
before the push, and the merge queue then tests the old version. `--match-head-commit` binds the merge to the new one."""
import importlib.util
import json
import os
import subprocess
import sys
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
])
def test_queueing_right_after_a_push_is_refused_with_the_bound_form(command):
    code, _, err = judge(command)
    assert code == 2 and "--match-head-commit" in err


@pytest.mark.parametrize("command", [
    f"git push && {BOUND}",
    f"git push && gh pr merge 7 \\\n  --auto \\\n  --match-head-commit abc123",
    f"git push -u origin b && gh pr create --fill && {QUEUE}",       # a new pull request has no older commit
    f"git push && canopy wait pr 7 --repo o/r && {QUEUE}",           # waited for in between
    f"git push origin --delete old; {QUEUE}",
    QUEUE,
    f"{QUEUE}; git push origin other",
    "git push; gh pr view 7",
    f"git commit -m 'never git push; {QUEUE}'",
    f"cat > notes.md <<'EOF'\ngit push\n{QUEUE}\nEOF",
])
def test_everything_else_runs(command):
    assert judge(command)[0] == 0


def test_the_command_it_gives_runs_and_outlasts_a_github_that_is_late(tmp_path):
    """GitHub refused the bound merge too when it had not taken in the push: the advice failed the first time."""
    _, _, err = judge(f"git push && {QUEUE}")
    advice = next(line.strip() for line in err.splitlines() if line.strip().startswith("git push && "))
    command = advice.replace("<n>", "7").replace("<owner/repo>", "o/r")
    assert judge(command)[0] == 0
    hook = GUARD.parent.parent / "hooks" / "sleep_cap_guard.py"
    said = subprocess.run([sys.executable, str(hook)], capture_output=True, text=True, input=json.dumps(
        {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(tmp_path), "session_id": "s"}))
    assert (said.returncode, said.stdout, said.stderr) == (0, "", "")
    for name, body in {"git": "echo abc", "sleep": ":",
                       "gh": 'echo x >> "$0.calls"; [ "$(wc -l < "$0.calls")" -ge 3 ]'}.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / name).chmod(0o755)
    subprocess.run(["bash", "-c", command], env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}, check=True)
    assert (tmp_path / "gh.calls").read_text() == "x\n" * 3      # refused twice, queued, and no more
