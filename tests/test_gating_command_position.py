"""Rails fire on what a command RUNS, not on text that only names it.

WHY: a rail matched over command TEXT blocked an agent for naming a script or a workflow file
(a grep, a `cat`, a commit message), and an SSH-key rail anchored at the statement start blocked
its own commit message and a grep building its regex. The anchored rail was right; the
statement splitter was not: it split at a `;` or `|` INSIDE quotes, so
`git commit -m "x; ssh-keygen -t ed25519"` produced a "statement" starting `ssh-keygen`.

Two engine fixes, pinned here against the real engine:
  * `per_statement` splits only outside quotes, `$(…)`, backticks and heredoc bodies (a body
    fed to a shell, `bash <<EOF`, is still statements);
  * `command_position` matches a rail at the command word of each simple command, after
    sudo/env/exec/time and VAR=value prefixes, with quotes removed and `$(…)` and `bash -c`
    scanned.

Run: uv run pytest tests/test_gating_command_position.py
"""
import importlib.util
from pathlib import Path

import pytest

AGENT_CORE = Path(__file__).parent.parent / "plugins" / "canopy" / "agent-core"
_spec = importlib.util.spec_from_file_location("gating_guard_cmdpos", AGENT_CORE / "gating_guard.py")
engine = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(engine)

KEYGEN = "ssh-" + "keygen"
# An agent's statement-anchored SSH-key rail, in the shape it ships in (any `-t` but rsa).
ANCHORED = {"tool": "Bash", "per_statement": True,
            "pattern": r"^(?:sudo\s+(?:-\S+\s+)*|command\s+|exec\s+|env\s+(?:\S+=\S*\s+)*)?"
                       r"(?:\S*/)?" + KEYGEN + r"\b(?=[^\n]*\s-t\s*['\"]?(?!rsa\b)\S)"}
# The same rail declared at command position: no hand-written wrapper prefix needed.
AT_COMMAND = {"tool": "Bash", "command_position": True,
              "pattern": r"(?:\S*/)?" + KEYGEN + r"\b(?=.*\s-t\s*(?!rsa\b)\S)"}
RULES = [ANCHORED, AT_COMMAND]


def fires(rule, cmd):
    return engine.matches(rule, "Bash", engine.subject_for("Bash", {"command": cmd}))


MENTIONS = [
    # a commit message (with the separator that used to split it)
    f'git commit -m "docs: never {KEYGEN} -t ed25519; use rsa" && git push',
    f"git commit -m \"$(cat <<'EOF'\npolicy: no {KEYGEN} -t ecdsa; \"quoted\" too\nEOF\n)\"",
    # a grep building its regex (the `|` used to split it)
    f"grep -rnE 'id_ed25519|{KEYGEN} -t ed25519' . | head -20",
    f"git grep -n '{KEYGEN} -t dsa\\|ed25519' -- docs",
    # heredoc bodies being written, not run
    f"cat > setup.sh <<'EOF'\n{KEYGEN} -t ed25519 -f k\nEOF\nchmod +x setup.sh",
    f"gh pr create --title t --body-file - <<'EOF'\n- {KEYGEN} -t ed25519 is refused\nEOF",
    # echo / printf strings
    f"echo 'run: {KEYGEN} -t ed25519'; echo done",
    f'printf "%s\\n" "x | {KEYGEN} -t ed25519"',
]

RUNS = [
    f"{KEYGEN} -t ed25519 -f k",
    f"cd ~/.ssh && {KEYGEN} -t ed25519 -f k",
    f"sudo {KEYGEN} -t ecdsa -f k",
    f"/usr/bin/{KEYGEN} -t ed25519 -f k; ls",
    f"bash <<'EOF'\n{KEYGEN} -t ed25519 -f k\nEOF",
]


@pytest.mark.parametrize("rule", RULES, ids=["per_statement-anchored", "command_position"])
@pytest.mark.parametrize("cmd", MENTIONS)
def test_text_that_only_names_the_command_passes(rule, cmd):
    assert not fires(rule, cmd), cmd


@pytest.mark.parametrize("rule", RULES, ids=["per_statement-anchored", "command_position"])
@pytest.mark.parametrize("cmd", RUNS)
def test_the_real_command_still_fires(rule, cmd):
    assert fires(rule, cmd), cmd


@pytest.mark.parametrize("cmd", [
    f"env A=1 time nohup {KEYGEN} -t ed25519",
    f"x=$({KEYGEN} -t ed25519 -f k -N '')",
    f"bash -c '{KEYGEN} -t ed25519 -f k'",
    f"if true; then {KEYGEN} -t ed25519; fi",
    f'echo "$({KEYGEN} -t ed25519 -f k)"',
])
def test_command_position_sees_through_wrappers_and_nesting(cmd):
    assert fires(AT_COMMAND, cmd), cmd


def test_statements_split_only_outside_quotes_and_heredocs():
    assert engine._statements("a 'x;y' && b \"p|q\" | c; d") == ["a 'x;y'", 'b "p|q"', "c", "d"]
    assert engine._statements("cat <<EOF\nx; y\nEOF\nz") == ["cat <<EOF", "z"]
    assert engine._statements("sh <<EOF\nx; y\nEOF") == ["sh <<EOF", "x", "y"]
    # redirections are not a background `&`
    assert engine._statements("make 2>&1 | tail; ls &>/dev/null") == ["make 2>&1", "tail", "ls &>/dev/null"]


@pytest.mark.parametrize("cmd,blocked", [
    ('grep -nE "(task|set|new|add)" f.py', False),
    ("awk '/(task|set|new|add)/' f.py", False),
    ("cat > notes.md <<'EOF'\nuse\nset\nor (task|set|new)\nEOF", False),
    ("set", True),
    ("cd x; set | sort", True),
])
def test_a_bare_set_rail_ignores_the_word_in_a_pattern_or_heredoc(cmd, blocked):
    rule = {"tool": "Bash", "per_statement": True, "pattern": r"^(?:export|set)\s*$"}
    assert fires(rule, cmd) is blocked, cmd


def test_statements_a_pipe_hands_to_a_shell_are_statements():
    assert engine._statements("cat <<EOF | sudo bash\nx; y\nEOF") == ["cat <<EOF", "sudo bash", "x", "y"]
    assert engine._statements("cat <<EOF | tee f\nx; y\nEOF\nbash g") == ["cat <<EOF", "tee f", "bash g"]
    assert engine._statements("echo x >| f; ls") == ["echo x >| f", "ls"]


def test_a_cd_in_a_subshell_or_a_substitution_ends_with_it():
    def folder_of_the_last(cmd):
        folders, cwd = engine._Folders(), "/w"
        for words in engine._scan_commands(cmd):
            cwd = folders.at(words, cwd)
            if words[0] == "cd":
                cwd = engine._chdir(cwd, words[1])
        return cwd
    assert folder_of_the_last("(cd /a && ls); git push") == "/w"
    assert folder_of_the_last("(cd /a); (git push)") == "/w"
    assert folder_of_the_last('x="$(cd /a && pwd)"; git push') == "/w"
    assert folder_of_the_last("cd /a && (cd b; ls) && git push") == "/a"
    assert folder_of_the_last("(cd /a && git push)") == "/a"
