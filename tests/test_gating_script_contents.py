"""A refused command is refused from a file too.

An agent whose command was refused put the same command in a script, ran the script, and it went through. So
when a call runs a shell script that is not in a repository as committed, the rails read the script as well."""
import importlib.machinery
import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

PLUGIN = Path(__file__).parent.parent / "plugins" / "canopy"
BAD = "#!/bin/bash\necho start\nps aux\n"


@pytest.fixture
def call(monkeypatch, tmp_path):
    monkeypatch.setenv("CANOPY_PLUGIN_DIR", str(PLUGIN))
    loader = importlib.machinery.SourceFileLoader("gating_guard_script", str(PLUGIN / "agent-core" / "gating_guard.py"))
    guard = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(guard)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "gating.json").write_text(json.dumps({"slug": "eva", "channels": [], "approve": [], "deny": [
        {"tool": "Bash", "pattern": r"\braw-send\b", "message": "BLOCKED: use bin/eva-email."}]}))
    work = tmp_path / "work"
    work.mkdir()

    def run(cmd, tool="Bash"):
        code, out, err = guard.run(str(tmp_path), {
            "tool_name": tool, "cwd": str(work), "tool_input": {"command": cmd}, "permission_mode": "bypassPermissions"})
        return code, err
    run.work = work
    run.tool = lambda name, given: guard.run(str(tmp_path), {"tool_name": name, "cwd": str(work), "tool_input": given})
    return run


@pytest.mark.parametrize("cmd", [
    "bash {p}", "sh {p}", "bash -x {p} arg", "bash ./p.sh", "./p.sh", "source p.sh", ". ./p.sh", "chmod +x p.sh && ./p.sh",
    "D={d}; bash $D/p.sh", "D={d}\nbash \"${{D}}/p.sh\" 2>&1 | tail", "timeout 60 bash {p}", "out=$(bash {p})", "cd {d} && bash p.sh",
    "nohup bash {p} > log &",
])
def test_a_script_that_holds_a_refused_command_is_refused(call, cmd):
    p = call.work / "p.sh"
    p.write_text(BAD)
    p.chmod(0o755)
    code, err = call(cmd.format(p=p, d=call.work))
    assert code == 2, cmd
    assert "p.sh" in err and "other processes" in err       # which file, and the rail's own way out


def test_an_agents_own_rail_reads_it_too(call):
    (call.work / "p.sh").write_text("raw-send --to x\n")
    code, err = call("bash p.sh")
    assert code == 2 and "bin/eva-email" in err


def test_a_script_written_in_the_same_call_is_read_from_the_call(call):
    code, err = call(f"cat > p.sh <<'EOF'\n{BAD}EOF\nbash p.sh")
    assert code == 2 and "other processes" in err
    assert call(f"cat > p.sh <<'EOF'\n{BAD}EOF")[0] == 0          # written, not run


def test_a_script_that_runs_the_script_is_followed(call):
    (call.work / "p.sh").write_text(BAD)
    (call.work / "outer.sh").write_text("bash p.sh\n")
    assert call("bash outer.sh")[0] == 2


def test_two_scripts_that_run_each_other_end(call):
    (call.work / "a.sh").write_text("bash b.sh\n")
    (call.work / "b.sh").write_text("bash a.sh\n")
    assert call("bash a.sh")[0] == 0


def test_a_repositorys_committed_script_runs_and_an_edited_one_is_read(call):
    def git(*a):
        subprocess.run(["git", "-c", "user.email=a@b", "-c", "user.name=a", *a], cwd=call.work, check=True, capture_output=True)
    p = call.work / "p.sh"
    p.write_text(BAD)
    git("init", "-q")
    git("add", "p.sh")
    git("commit", "-qm", "x")
    assert call("bash p.sh")[0] == 0
    p.write_text(BAD + "echo more\n")
    assert call("bash p.sh")[0] == 2


@pytest.mark.parametrize("cmd", ["cat p.sh", "grep ps p.sh", "bash -n p.sh", "bash missing.sh", "bash $UNKNOWN/p.sh", "python3 p.sh",
                                 "bash ok.sh", "bash big.sh", "echo 'bash p.sh'", "bash -c 'echo p.sh'", "bash .", "./tool.py"])
def test_reading_a_script_or_running_a_clean_one_passes(call, cmd):
    (call.work / "p.sh").write_text(BAD)
    (call.work / "ok.sh").write_text("#!/bin/bash\n# ps aux is refused\ncat > n.md <<'EOF'\nps aux\nEOF\ngrep 'ps aux' n.md\n")
    (call.work / "big.sh").write_text("true\n" * 200_000)
    (call.work / "tool.py").write_text("#!/usr/bin/env python3\nps aux\n")
    assert call(cmd)[0] == 0, cmd
