"""A Bash call with a `<` in it gets an empty input (agent-core/gating_guard.py `with_empty_input`).

Claude Code gives a call /dev/null as its input, except one with a `<` that it takes for a redirect: there every other
command of the call inherits an open socket nobody writes to, and a `cat` with no file waits until the time limit.
"""
import importlib.util
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

PLUGIN = Path(__file__).parent.parent / "plugins" / "canopy"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, PLUGIN / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = _load("gating_guard_empty_input", "agent-core/gating_guard.py")
waits = _load("sleep_cap_empty_input", "hooks/sleep_cap_guard.py")
credentials = _load("credential_guard_empty_input", "hooks/credential_guard.py")
LONG = 600_000


def hook(monkeypatch, capsys, command, argv=("--session",), mode="bypassPermissions", tool="Bash", **given):
    """The tool input the real hook leaves the call with, None when it changes nothing."""
    for name in ("CANOPY_AGENT_SLUG", "CANOPY_AGENT", "CLAUDE_PROJECT_DIR"):
        monkeypatch.delenv(name, raising=False)
    payload = {"tool_name": tool, "tool_input": {"command": command, **given}, "permission_mode": mode, "cwd": "/"}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    with pytest.raises(SystemExit) as end:
        guard.main(argv=list(argv))
    said = capsys.readouterr()
    assert end.value.code == 0, said.err
    return json.loads(said.out)["hookSpecificOutput"]["updatedInput"] if said.out else None


def shell(command, cwd, limit=20):
    """(exit, output) of `command` run as Claude Code runs it, its input held open by somebody who never writes. The
    folder it ends in is the last line of the output."""
    p = subprocess.Popen(["bash", "-c", 'eval "$1"; rc=$?; pwd; exit $rc', "bash", command], cwd=cwd, text=True,
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        p.wait(limit)
        return p.returncode, p.stdout.read()
    except subprocess.TimeoutExpired:
        return "hung", ""
    finally:
        p.kill()
        p.stdin.close()
        p.stdout.close()


DOC = "cat > doc <<'E'\ntext\nE\n"


@pytest.mark.parametrize("command, code, output", [
    (DOC + "cat; echo after", 0, "after\n"),
    (DOC + "cat | head -3; echo after", 0, "after\n"),
    (DOC + "read x; echo \"$?\"", 0, "1\n"),
    (DOC + "python3; echo after", 0, "after\n"),
    (DOC + "(cat); { cat; }; bash -c cat; echo after", 0, "after\n"),
    ("wc -l < seed; cat -", 0, "2\n"),
    ("echo 'a << b'; cat", 0, "a << b\n"),
])
def test_a_command_that_waits_for_typed_input_ends(monkeypatch, capsys, tmp_path, command, code, output):
    (tmp_path / "seed").write_text("1\n2\n")
    assert shell(command, tmp_path, 1.5)[0] == "hung"
    changed = hook(monkeypatch, capsys, command, description="d", timeout=5000)
    assert {k: v for k, v in changed.items() if k != "command"} == {"description": "d", "timeout": 5000}
    assert shell(changed["command"], tmp_path) == (code, f"{output}{tmp_path}\n")


@pytest.mark.parametrize("command", [
    "cat <<'E'\ntext\nE",
    "cat <<'E' | tr a-z A-Z\ntext\nE",
    "cat <<< word",
    "wc -l < seed",
    "echo piped | cat; cat < seed",
    "while read -r x; do echo \"[$x]\"; done < seed",
    "while read -r x; do echo \"[$x]\"; done <<E\n$HOME\nE",
    "python3 - <<'E'\nprint(input.__name__)\nE",
    "diff <(echo a) <(echo a) && cat < seed",
    "exec 3< seed; read -u 3 x; echo $x",
    "exec < seed; cat",
    "(cat < seed; exit 3)",
    "cat < seed; false",
    "cat < missing",
    "# a < b\ncat < seed",
    "mkdir -p sub && cd sub && cat <<'E'\nx\nE",
    "x=$((1 << 3)); echo $x < seed",
    "set -eu; cat < seed; false; echo not",
])
def test_everything_else_runs_as_before(monkeypatch, capsys, tmp_path, command):
    (tmp_path / "seed").write_text("1\n2\n")
    was = shell(command, tmp_path)
    changed = hook(monkeypatch, capsys, command)["command"]
    assert was[0] != "hung"
    assert shell(changed, tmp_path) == was


@pytest.mark.parametrize("command, given", [
    ("cat; echo after", {}),                              # Claude Code gives this one an empty input itself
    ("cat < x", {"mode": "default"}),                     # a changed command could miss an allow rule
    ("cat < x", {"tool": "PowerShell"}),
    ("cat < x", {"argv": ()}),                            # an agent's own loader, next to the session's hook
])
def test_left_alone(monkeypatch, capsys, command, given):
    assert hook(monkeypatch, capsys, command, **given) is None


def test_a_call_changed_for_another_reason_gets_it_too():
    was = json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "updatedInput": {"command": "f() { :; }\ncat <<E\nE", "timeout": 1}}})
    payload = {"tool_name": "Bash", "tool_input": {"command": "cat <<E\nE"}, "permission_mode": "bypassPermissions"}
    now = json.loads(guard.with_empty_input(payload, was))["hookSpecificOutput"]["updatedInput"]
    assert now == {"command": "exec </dev/null; f() { :; }\ncat <<E\nE", "timeout": 1}
    ask = json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask"}})
    assert guard.with_empty_input(payload, ask) == ask


def test_a_wait_that_the_wait_hook_cuts_is_changed_there_alone(monkeypatch, capsys, tmp_path):
    """Of two changes to one call only one is taken, so the hook that stops the wait gives the empty input as well."""
    command = "cat < seed; while true; do sleep 5; done"
    assert hook(monkeypatch, capsys, command, timeout=LONG) is None
    changed = waits.bounded("Bash", {"command": command, "timeout": LONG}, "bypassPermissions", {})["command"]
    assert changed.startswith(guard.EMPTY_INPUT)
    without = waits.bounded("Bash", {"command": "while true; do sleep 5; done", "timeout": LONG}, "bypassPermissions", {})["command"]
    assert not without.startswith(guard.EMPTY_INPUT)
    assert hook(monkeypatch, capsys, "cat < seed; sleep 5", timeout=LONG)["command"].startswith(guard.EMPTY_INPUT)


def test_the_one_call_allowed_after_a_refused_login_is_still_known():
    assert credentials.is_abort(guard.EMPTY_INPUT + "canopy turn abort --reason 'a << b' | tail -3")
