"""A deny rule with a `drop` pattern: the one wrong piece is taken out and the command runs, instead of the
whole call being refused and sent again (agent-core/gating_guard.py `without_dropped`)."""
import importlib.util
import json
from pathlib import Path

import pytest

GUARD = Path(__file__).parent.parent / "plugins" / "canopy" / "agent-core" / "gating_guard.py"
_spec = importlib.util.spec_from_file_location("gating_guard_drop", GUARD)
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)

JSON_PARSER = {"tool": "Bash", "drop": r"2>&1", "message": "BLOCKED: never merge stderr into a JSON parser.",
               "pattern": r"2>&1\s*\|(?:[^|\n]*json\.loads?\s*\(\s*sys\.stdin|[^|;&\n]*(?<![-\w])jq\b)"}
SECRET = {"tool": "Bash", "pattern": r"\bsecret\b", "message": "BLOCKED: secret."}


def judge(command, *rules, mode="bypassPermissions", approve=()):
    code, out, err = guard._evaluate({"deny": [JSON_PARSER, *rules], "approve": list(approve)}, None, {
        "tool_name": "Bash", "cwd": "/", "permission_mode": mode,
        "tool_input": {"command": command, "timeout": 5000}}, "ada", "Ada")
    return code, json.loads(out)["hookSpecificOutput"] if out else {}, err


@pytest.mark.parametrize("command, runs", [
    ("a --json 2>&1 | jq .x", "a --json  | jq .x"),
    ("a 2>&1 | tail -1; b 2>&1 | jq .x; c 2>&1|jq .y", "a 2>&1 | tail -1; b  | jq .x; c |jq .y"),
    ('a 2>&1 | python3 -c "import json,sys; d=json.load(sys.stdin)"',
     'a  | python3 -c "import json,sys; d=json.load(sys.stdin)"'),
])
def test_the_command_runs_without_the_dropped_piece(command, runs):
    code, out, err = judge(command)
    assert (code, err) == (0, "")
    assert out == {"hookEventName": "PreToolUse", "updatedInput": {"command": runs, "timeout": 5000}}


def test_another_rail_still_refuses_the_corrected_command():
    code, out, err = judge("cat secret 2>&1 | jq .", SECRET)
    assert code == 2 and "BLOCKED: secret" in err and not out


@pytest.mark.parametrize("kw", [{"mode": "default"}, {"approve": [{"tool": "Bash", "pattern": r"\bjq\b"}]}])
def test_it_is_refused_where_a_person_would_be_asked(kw):
    code, out, err = judge("a 2>&1 | jq .", **kw)
    assert code == 2 and "JSON parser" in err and not out


def test_quoted_text_is_never_changed():
    assert judge('git commit -m "never a 2>&1 | jq ."') == (0, {}, "")     # only a message: it runs as written
    assert judge('git commit -m "never a 2>&1 | jq ." && a | b')[0] == 2
    assert judge('git commit -m "never a 2>&1 | jq ." && a 2>&1 | jq .')[0] == 2


def test_a_rule_without_it_refuses_as_before():
    assert judge("cat secret", SECRET)[0] == 2
