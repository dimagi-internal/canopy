"""A refused call says which line was refused, and prints the rest when it is certain that it may go and does not need
that line (agent-core/gating_guard.py `_judged`)."""
import importlib.util
import json
from pathlib import Path

import pytest

GUARD = Path(__file__).parent.parent / "plugins" / "canopy" / "agent-core" / "gating_guard.py"
_spec = importlib.util.spec_from_file_location("gating_guard_rest_of_call", GUARD)
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)

RAILS = [
    {"tool": "Bash", "pattern": r"(?:^|[\n;&|(])\s*git\b[^\n]*\bworktree\s+remove\b[^\n;&|]*\s--force\b", "message": "BLOCKED: removal."},
    {"tool": "Bash", "pattern": r"tool-x\s+send\b", "message": "BLOCKED: send."},
    {"tool": "Bash", "pattern": r"cat ~/\.secret", "message": "BLOCKED: secret."},
    {"tool": "Bash", "pattern": r"tool-y push[\s\S]*tool-y merge", "message": "BLOCKED: push then merge."},
]
RM = "git worktree remove --force ../old"
READ = "cat ~/.secret/x"
SEND = "Send it as it is:\n"


@pytest.fixture
def agent(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "gating.json").write_text(json.dumps({
        "slug": "zed", "deny": RAILS, "approve": [{"tool": "Bash", "pattern": "tool-z", "message": "ask"}]}))
    monkeypatch.setenv("CANOPY_AGENT_SLUG", "zed")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))

    def judge(command, tool="Bash"):
        return guard.run_session({"tool_name": tool, "tool_input": {"command": command}, "cwd": str(tmp_path)})
    return judge


def rest(err):
    return err.partition(SEND)[2].strip()


@pytest.mark.parametrize("command, left", [
    (f"cd x\n{RM}\ngit status --short\nmake test", "cd x\ngit status --short\nmake test"),
    (f"cd x; {RM}; make test | tail -3", "cd x; make test | tail -3"),
    (f"make test; {RM}", "make test;"),
    (f"{RM}\ncat > a.md <<'E'\none; two\n\nthree\nE\ngit add -A && git commit -qF a.md",
     "cat > a.md <<'E'\none; two\n\nthree\nE\ngit add -A && git commit -qF a.md"),
    ("make a  # it's; one\ncat ~/.secret/x | head -3\nS='a;b'\nmake \\\n  $S", "make a  # it's; one\nS='a;b'\nmake \\\n  $S"),
    (f"{RM}\nmake a\ncat ~/.secret/x 2>/dev/null\nmake b", "make a\nmake b"),
])
def test_the_rest_is_printed_and_goes_through(agent, command, left):
    code, _, err = agent(command)
    assert code == 2 and "Refused here: `" in err and "None of the commands in this call ran." in err
    assert rest(err) == left
    assert agent(left) == (0, "", "")


@pytest.mark.parametrize("command", [
    f"{RM} && make test\nls", f"make a && {RM}\nmake b\nls".replace("make b\nls", "git worktree add ../old"),
    f"{RM}\ngit worktree add ../old", f"{RM}\nls /srv/old", f"{RM}; echo $?; make", f"{RM}\nmake\necho ${{PIPESTATUS[0]}}",
    "git worktree remove --force $O\nmake", f"set -e\n{RM}\nmake", f"set -euo pipefail\n{RM}\nmake",
    "tool-x send a\nmake", "cat ~/.secret/x > y\nmake", "cat ~/.secret/x | tee y\nmake", "X=$(cat ~/.secret/x)\nmake $X",
    "X=1 cat ~/.secret/x\nmake", "cd $(cat ~/.secret/x)\nmake", "cat ~/.secret/x | xargs kill\nmake",
    f"{RM}\ntool-z go", f"{RM}\ncd y", f"{RM}\necho done",
])
def test_only_the_refused_line_is_named_when_the_rest_may_need_it(agent, command):
    code, _, err = agent(command)
    assert code == 2 and SEND not in err and "The rest of the call" not in err
    assert "Refused here: `" in err


@pytest.mark.parametrize("command", [
    RM, f"for x in a b; do {READ}; done; make", f"({READ}); make", f"if true; then\n{READ}\nfi\nmake", f"f() {{ {READ}; }}\nf\nmake",
    f"{{ {READ}; }}\nmake", f"case x in x) {READ};; esac\nmake", "make 'a\ncat ~/.secret/x", f"cat <<'E' | bash\n{READ}\nE\n(make)",
    "tool-y push\ntool-y merge 3",                        # each may go alone, only together not
    f"make <<'E'\n{READ}",
])
def test_nothing_is_added_where_the_lines_cannot_be_told_apart(agent, command):
    code, _, err = agent(command)
    assert code == 2 and "Refused here" not in err and SEND not in err


def test_two_rules_are_named_at_once(agent):
    err = agent(f"{RM}\nmake\ntool-x send a\nls")[2]
    assert f"Refused here: `{RM}`, `tool-x send a`" in err and SEND not in err


def test_the_line_is_judged_where_it_stands(agent, tmp_path):
    """In the folder and with the variables that the lines before it leave."""
    err = agent("make\nC='tool-x'\ncd sub\ncat ~/.secret/x\nmake 2")[2]
    assert rest(err) == "make\nC='tool-x'\ncd sub\nmake 2"


def test_what_is_printed_stays_short(agent):
    long = "\n".join(f"make target-{k} {'x' * 200}" for k in range(30))
    err = agent(f"{RM}\n{long}")[2]
    assert "send the same call without that part" in err and len(err) < 1000
    err = agent(f"cat ~/.secret/{'y' * 5000}\nmake")[2]
    assert "..." in err and len(err) < 1000
    assert "Refused here" not in agent("\n".join([RM] + ["make"] * 60))[2]


def test_it_stops_looking_after_a_few_seconds(agent, monkeypatch):
    monkeypatch.setattr(guard, "_REST_SECONDS", -1)
    code, _, err = agent(f"{RM}\nmake")
    assert code == 2 and "BLOCKED: removal." in err and "Refused here" not in err


def test_a_shared_rail_and_a_person_s_session_say_it_too(monkeypatch, tmp_path):
    for name in ("CANOPY_AGENT_SLUG", "CANOPY_AGENT", "CLAUDE_PROJECT_DIR"):
        monkeypatch.delenv(name, raising=False)
    code, _, err = guard.run_session({"tool_name": "Bash", "tool_input": {"command": "ps auxww\nmake test"}, "cwd": str(tmp_path)})
    assert code == 2 and "Refused here: `ps auxww`" in err and rest(err) == "make test"


def test_other_tools_are_left_alone(agent):
    code, _, err = agent(f"{RM}\nmake", "PowerShell")
    assert code == 2 and "Refused here" not in err
