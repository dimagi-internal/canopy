"""A refused call says which of its commands were refused, and never that the others are safe to send without them
(agent-core/gating_guard.py `_judged`)."""
import importlib.util
import json
from pathlib import Path

import pytest

GUARD = Path(__file__).parent.parent / "plugins" / "canopy" / "agent-core" / "gating_guard.py"
_spec = importlib.util.spec_from_file_location("gating_guard_refused_line", GUARD)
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


@pytest.fixture
def agent(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "gating.json").write_text(json.dumps({"slug": "zed", "deny": RAILS}))
    monkeypatch.setenv("CANOPY_AGENT_SLUG", "zed")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))

    def judge(command, tool="Bash"):
        return guard.run_session({"tool_name": tool, "tool_input": {"command": command}, "cwd": str(tmp_path)})
    return judge


@pytest.mark.parametrize("command, named", [
    (f"git add -A && git commit -qm x\n{RM}\nmake test", [RM]),
    (f"cd x; {READ} | head -3; make b", [f"{READ} | head -3"]),
    (f"(cd x && make a)\n{READ}\nmake b", [READ]),
    (f"for x in a b; do {READ}; done; make", [READ]),
    (f"{RM}\nmake\ntool-x send a\nls", [RM, "tool-x send a"]),
    (f"env | cut -d= -f1; {READ}; make", [READ]),                # `env` alone is refused, this is not
    (f"set -e\n{RM}\nrm -rf data", [RM]),
    (f"cat > a.sh <<'E'\none; two\nE\n{READ}", [READ]),
    (f"cat <<'E' | bash\n{READ}\nE\nmake", ["cat <<'E' | bash", READ]),
    (f"tee x <<'E'\n{READ}\nE\nmake", ["tee x <<'E'"]),       # refused for the text it is given
])
def test_the_refused_commands_are_named_and_nothing_else_is_offered(agent, command, named):
    code, _, err = agent(command)
    assert code == 2 and "None of the commands in this call ran." in err
    assert "Refused here: " + ", ".join(f"`{n}`" for n in named) + ". " in err
    assert "make" not in err and "data" not in err and "does not need it" not in err and "as it is" not in err
    assert "check whether they need it" in err


@pytest.mark.parametrize("command", [
    RM,                                                   # the whole call
    "tool-y push\ntool-y merge 3",                        # each may go alone, only together not
])
def test_nothing_is_named_where_no_command_is_refused_by_itself(agent, command):
    code, _, err = agent(command)
    assert code == 2 and "Refused here" not in err


def test_a_command_is_judged_in_the_folder_and_with_the_variables_before_it(agent, tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "x.sh").write_text(READ + "\n")
    assert "Refused here: `bash x.sh`." in agent("make\ncd sub\nbash x.sh\nmake 2")[2]


def test_what_is_named_stays_short(agent):
    err = agent(f"cat ~/.secret/{'y' * 5000}\nmake")[2]
    assert "..." in err and len(err) < 1000
    assert "and 2 more." in agent("\n".join(f"cat ~/.secret/{k}" for k in range(5)))[2]
    assert "Refused here" not in agent("\n".join([RM] + ["make"] * 60))[2]


def test_it_stops_looking_after_a_few_seconds(agent, monkeypatch):
    monkeypatch.setattr(guard, "_NAMED_SECONDS", -1)
    code, _, err = agent(f"{RM}\nmake")
    assert code == 2 and "BLOCKED: removal." in err and "Refused here" not in err


def test_a_person_s_session_says_it_too(monkeypatch, tmp_path):
    for name in ("CANOPY_AGENT_SLUG", "CANOPY_AGENT", "CLAUDE_PROJECT_DIR"):
        monkeypatch.delenv(name, raising=False)
    code, _, err = guard.run_session({"tool_name": "Bash", "tool_input": {"command": "ps auxww\nmake test"}, "cwd": str(tmp_path)})
    assert code == 2 and "Refused here: `ps auxww`." in err


def test_other_tools_are_left_alone(agent):
    code, _, err = agent(f"{RM}\nmake", "PowerShell")
    assert code == 2 and "Refused here" not in err
