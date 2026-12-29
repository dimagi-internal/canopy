"""A refused command is refused from a file too.

An agent whose command was refused put the same command in a script, ran the script, and it went through. So
when a call runs a shell script that is not in a repository as committed, the rails read the script as well."""
import importlib.machinery
import importlib.util
import json
import shutil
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
    git("update-ref", "refs/remotes/origin/main", "HEAD")      # a remote has it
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


@pytest.mark.parametrize("cmd", [
    # a shell's options and other ways to hand it the file
    "bash -euo pipefail p.sh", "bash -o pipefail -e p.sh", "bash -c 'bash p.sh'", "bash -lc ./p.sh", "bash < p.sh", "bash -s < p.sh",
    "cat p.sh | bash", "cat p.sh | sudo -u x bash -s", "eval ./p.sh",
    # wrappers
    "nice -n 5 bash p.sh", "setsid bash p.sh", "timeout -s KILL 5 bash p.sh", "sudo -u root bash p.sh", "stdbuf -oL ./p.sh",
    "uv run bash p.sh", "uv run --extra dev bash p.sh", "echo x | xargs -n 1 bash p.sh", "find . -maxdepth 0 -exec bash p.sh \\;", "echo `bash p.sh`",
    # its folder
    'bash "$PWD/p.sh"', "bash $(pwd)/p.sh", 'D=$(pwd); bash "$D/p.sh"', 'export D={d}; bash "$D/p.sh"', "(cd / && ls); bash p.sh",
    "R=$(cd / && pwd); bash p.sh", "cd / && cd - && bash p.sh", "bash -c 'cd /; ls'; bash p.sh",
    # a loop or a pattern
    'for f in *.sh; do bash "$f"; done', "for f in ok.sh p.sh; do bash $f; done", "for f in ./*.sh; do $f; done", "bash ./p*.sh",
    # a copy of it
    "cp p.sh q.sh && bash q.sh", "mv p.sh q.sh; bash q.sh", "cp p.sh s/ && bash s/p.sh", "cat p.sh > q.sh; bash q.sh",
    "install -m 755 p.sh q.sh; ./q.sh",
])
def test_the_ways_a_script_is_run_are_read(call, cmd):
    for name, text in (("p.sh", BAD), ("ok.sh", "#!/bin/bash\necho ok\n")):
        (call.work / name).write_text(text)
        (call.work / name).chmod(0o755)
    (call.work / "s").mkdir()
    code, err = call(cmd.replace("{d}", str(call.work)))
    assert code == 2 and "other processes" in err, cmd


@pytest.mark.parametrize("cmd", [
    "echo 'ps aux' > p.sh; bash p.sh", "printf 'ps aux\\n' > p.sh && bash p.sh", "echo 'ps aux'>p.sh; bash p.sh",
    "printf '#!/bin/bash\\nps -eo pid,args\\n' > p.sh; chmod +x p.sh; ./p.sh", "printf '%s\\n' ls 'ps aux' > p.sh; sh p.sh",
    "echo 'ps aux' | tee p.sh; bash p.sh", "cat <<'EOF' | tee p.sh\nps aux\nEOF\nbash p.sh",
    "tee p.sh <<'EOF'\nps aux\nEOF\nbash p.sh", "cat <<'EOF' > p.sh\nps aux\nEOF\nbash p.sh", "cat >| p.sh <<'EOF'\nps aux\nEOF\nbash p.sh",
    "S=$(mktemp); cat > $S <<'EOF'\nps aux\nEOF\nbash $S", "S=$(mktemp)\ncat > \"$S\" <<'EOF'\nps aux\nEOF\nbash \"${S}\"",
    "D=$(mktemp -d); cat > $D/p.sh <<'EOF'\nps aux\nEOF\ncd $D && bash p.sh",
    "cat > \"$TMPDIR/p.sh\" <<'EOF'\nps aux\nEOF\nbash \"$TMPDIR/p.sh\"", "cat > $PWD/p.sh <<'EOF'\nps aux\nEOF\nbash p.sh",
    "cat > p.sh <<'A'\nps aux\nA\ncat >> p.sh <<'B'\necho ok\nB\nbash p.sh", "echo ls > p.sh; echo 'ps aux' >> p.sh; bash p.sh",
    "cat > p.sh <<'EOF'\nps aux\nEOF\ncp p.sh q.sh && bash q.sh", "cat > p.sh <<'EOF'\nps aux\nEOF\ncat p.sh | bash",
])
def test_a_script_written_and_run_in_one_call_is_read_however_it_is_written(call, cmd):
    code, err = call(cmd)
    assert code == 2 and "other processes" in err, cmd


def test_text_added_to_a_script_that_is_there_is_read_with_it(call):
    (call.work / "p.sh").write_text(BAD)
    assert call("echo ls >> p.sh; bash p.sh")[0] == 2
    assert call("echo ls > p.sh; bash p.sh")[0] == 0              # replaced


def test_a_file_with_no_first_line_for_a_program_is_a_shell_script(call):
    for name, text, refused in (("run", "ps aux\n", 2), ("tool", "#!/usr/bin/env python3\nps aux\n", 0), ("bin", "\x7fELF\0\nps aux\n", 0)):
        (call.work / name).write_text(text)
        assert call(f"./{name}")[0] == refused, name


@pytest.mark.parametrize("cmd", [
    "for f in *.sh; do bash -n $f; done", "for f in *.sh; do cat $f; done", "for f in o*.sh; do bash $f; done", "bash -n < p.sh",
    "cat p.sh | grep ps", "cat p.sh | wc -l", "bash ok.sh < p.sh", "cat p.sh | bash ok.sh", "cp p.sh q.sh", "tee q.sh < p.sh",
    "echo 'ps aux' > q.sh", "echo 'ps aux' > q.md; bash ok.sh", "echo 'bash p.sh' > q.txt", "cp ok.sh p.sh; bash p.sh",
    "(cd s && ls); bash ok.sh", "D=$(mktemp -d); bash $D/p.sh", "find . -name '*.sh' -exec grep -l ps {} +",
    "cat > t.py <<'EOF'\n#!/usr/bin/env python3\nprint('ps aux')\nEOF\n./t.py", "python3 p.sh", "make p.sh",
])
def test_a_script_that_is_not_run_or_not_that_one_passes(call, cmd):
    (call.work / "s").mkdir()
    (call.work / "p.sh").write_text(BAD)
    (call.work / "ok.sh").write_text("#!/bin/bash\n# /proc/1/cmdline is not read\necho ok\n")
    assert call(cmd)[0] == 0, cmd


def test_a_copy_of_a_committed_script_runs(call):
    def git(*a):
        subprocess.run(["git", "-c", "user.email=a@b", "-c", "user.name=a", *a], cwd=call.work, check=True, capture_output=True)
    (call.work / "p.sh").write_text(BAD)
    git("init", "-q")
    git("add", "p.sh")
    git("commit", "-qm", "x")
    git("update-ref", "refs/remotes/origin/main", "HEAD")      # a remote has it
    for cmd in ("bash < p.sh", "cat p.sh | bash", "cp p.sh /tmp/q.sh && bash /tmp/q.sh", "for f in *.sh; do bash $f; done"):
        assert call(cmd)[0] == 0, cmd


def _installed(tmp_path, monkeypatch):
    """This plugin as a machine has it: a copy in no repository, its own guard judging the call."""
    root = tmp_path / "cache" / "canopy"
    shutil.copytree(PLUGIN, root, ignore=shutil.ignore_patterns("node_modules", "__pycache__"))
    monkeypatch.delenv("CANOPY_PLUGIN_DIR", raising=False)
    loader = importlib.machinery.SourceFileLoader("gating_guard_installed", str(root / "agent-core" / "gating_guard.py"))
    guard = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(guard)
    repo = tmp_path / "agent"
    (repo / "config").mkdir(parents=True)
    (repo / "config" / "gating.json").write_text(json.dumps({"slug": "eva", "channels": [], "approve": [], "deny": []}))
    return root, lambda cmd: guard.run(str(repo), {
        "tool_name": "Bash", "cwd": str(tmp_path), "tool_input": {"command": cmd}, "permission_mode": "bypassPermissions"})[0]


def test_the_scripts_canopy_installs_run(tmp_path, monkeypatch):
    # live-turns.sh lists processes and prints session ids only: every turn is told to run it, and it was refused.
    root, code = _installed(tmp_path, monkeypatch)
    assert code(f'"{root}/scripts/live-turns.sh" --slug eva') == 0
    for script in sorted(root.rglob("*.sh")):
        assert code(f"bash {script}") == 0, script


def test_only_the_scripts_canopy_installs(tmp_path, monkeypatch):
    root, code = _installed(tmp_path, monkeypatch)
    live = f"{root}/scripts/live-turns.sh"
    bad = tmp_path / "p.sh"
    bad.write_text(BAD)
    (root / "scripts" / "link.sh").symlink_to(bad)
    assert code(f"bash {bad}") == 2
    assert code(f"bash {root}/scripts/link.sh") == 2                    # a link out of the plugin
    assert code(f"bash {root}/scripts/../../../p.sh") == 2              # a path out of it
    assert code(f"cp {bad} {live} && bash {live}") == 2                 # another text under its name
    assert code(f"echo 'ps aux' > {live}; bash {live}") == 2
    assert code("ps aux") == 2


def test_a_case_pattern_runs_no_file(call):
    # ACE's version-bump.sh sorts addresses with `*/*/*)`: every file two folders down was read as a script it runs.
    notes = call.work / "docs" / "notes.md"
    notes.parent.mkdir()
    notes.write_text("ps aux\n")
    (call.work / "ok.sh").write_text('#!/bin/bash\ncase "$1" in\n  https://x/*) echo a ;;\n  */*/*) echo b ;;\n  */*) echo c ;;\nesac\n')
    assert call("bash ok.sh a/b")[0] == 0
