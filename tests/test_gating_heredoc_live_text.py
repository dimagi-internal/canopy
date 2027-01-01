"""The text of a heredoc whose end word is not quoted is text, except a `$(…)` or backticks in it: bash runs those, so the
rails read them as commands (agent-core/gating_guard.py `_runs_in_text`). bash itself says which, with a harmless `echo`."""
import pathlib
import random
import subprocess
import sys
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "plugins/canopy/agent-core"))
import gating_guard  # noqa: E402

from tests._speed import limit  # noqa: E402
from tests.test_gating_baseline_own_repo import EDITOR, _built_world, envelope, hook, world  # noqa: E402,F401

HEAD, TAIL = "cat <<EOF >/dev/null\n", "\nEOF"
LAYOUTS = {
    "a substitution": HEAD + "a $({}) b" + TAIL,
    "backticks": HEAD + "a `{}` b" + TAIL,
    "the end word quoted": "cat <<'EOF' >/dev/null\na $({}) b\nEOF",
    "a dollar after a backslash": HEAD + "a \\$({}) b" + TAIL,
    "after two backslashes": HEAD + "a \\\\$({}) b" + TAIL,
    "backticks after backslashes": HEAD + "a \\`{}\\` b" + TAIL,
    "in single quotes": HEAD + "a '$({})' b" + TAIL,
    "after an apostrophe": HEAD + "don't $({}) b" + TAIL,
    "after a hash": HEAD + "# $({})" + TAIL,
    "as a default": HEAD + "${{x:-$({})}}" + TAIL,
    "in a sum": HEAD + "$((1 + $({}; echo 1)))" + TAIL,
    "in an old sum": HEAD + "$[1 + $({}; echo 1)]" + TAIL,
    "after a sum with a shift": HEAD + "$((1 << 2)) $({})" + TAIL,
    "a subshell first": HEAD + "$(({}); true)" + TAIL,
    "two subshells": HEAD + "$((true); ({}))" + TAIL,
    "a line break after the dollar": HEAD + "$\\\n({})" + TAIL,
    "backticks in backticks": HEAD + "`echo \\`{}\\``" + TAIL,
    "over lines": HEAD + "$(\n{}\n)" + TAIL,
    "a dash": "cat <<-EOF >/dev/null\n\t$({})\n\tEOF",
    "no command": "<<EOF\n$({})\nEOF",
    "given to a shell": "bash <<EOF\n: $({})\nEOF",
    "in a substitution": "a=$(cat <<EOF\n$({})\nEOF\n)",
    "in a quoted substitution": "a=\"$(cat <<EOF\n`{}`\nEOF\n)\"",
    "a heredoc in it": HEAD + "$(cat <<X\n$({})\nX\n)" + TAIL,
    "the second of two": "cat <<'A' <<B >/dev/null\n$(x)\nA\n$({})\nB",
    "only the first of two": "cat <<'A' <<B >/dev/null\n$({})\nA\nx\nB",
    "input to a command": HEAD + "<({})" + TAIL,
    "plain": HEAD + "{}" + TAIL,
    "the shell's number first": HEAD + "a $$({}) b" + TAIL,
    "the number, then a substitution": HEAD + "a $$$({}) b" + TAIL,
    "a backtick never closed": HEAD + "don`t\n{}" + TAIL,
    "a heredoc in backticks": "a=`cat <<EOF\n\\$({})\nEOF\n`",
    "the same, in double quotes": "a=\"`cat <<EOF\n\\$({})\nEOF\n`\"",
    "backticks in a heredoc in backticks": "a=`cat <<EOF\n\\`{}\\`\nEOF\n`",
    "a heredoc that never ends": HEAD + "a $({}) b",
}


def bash_runs(call):
    """What ran goes to a stream of its own: an error message repeats the text of a command."""
    done = subprocess.run(["bash", "-c", "exec 3>&1 >/dev/null 2>&1\n" + call], capture_output=True, text=True, timeout=20)
    return "RAN" in done.stdout


def rails_see(call):
    return any(line.split()[:2] == ["echo", "RAN"] for line in gating_guard._command_lines(call))


@pytest.mark.parametrize("name", LAYOUTS)
def test_the_rails_see_what_bash_runs_and_only_that(name):
    call = LAYOUTS[name].format("echo RAN >&3")
    assert rails_see(call) is bash_runs(call)


@pytest.mark.parametrize("name", [n for n in LAYOUTS if bash_runs(LAYOUTS[n].format("echo RAN >&3"))])
def test_a_refused_command_is_refused_in_it(world, name):  # noqa: F811
    envelope(world, EDITOR, relationship="owner")
    assert hook(world, LAYOUTS[name].format("CANOPY_TURN_ID=x canopy caller tier"))[0] == 2


@pytest.mark.parametrize("name", [n for n in LAYOUTS if "{}" in LAYOUTS[n]])
def test_a_rule_read_statement_by_statement_sees_it_too(name):
    call = LAYOUTS[name].format("echo RAN >&3")
    if bash_runs(call):
        assert any("echo RAN" in s for s in gating_guard._statements(call))


def test_a_quoted_heredoc_stays_text():
    call = "cat > notes.md <<'EOF'\nrun `tool-z go` or $(tool-z go)\nEOF"
    assert gating_guard._statements(call) == ["cat > notes.md <<'EOF'"]
    assert not any(line.startswith("tool-z") for line in gating_guard._command_lines(call))


def test_a_folder_it_changes_to_ends_with_it():
    call = "cd /tmp\ncat <<EOF\n$(cd /proc/1; true)\nEOF\ncat environ"
    assert "cat environ" in gating_guard._command_lines(call)


@pytest.mark.parametrize("call, folder", [
    ("cd /a; cat <<EOF; cd /b\n$(tool-z)\nEOF", "/a"), ("(cd /a; cat <<EOF)\n$(tool-z)\nEOF", "/a"),
    ("cd /a\ncat <<EOF\n$(cd /b; tool-z)\nEOF", "/b"), ("cd /a; cat <<EOF | cat; cd /b\n`tool-z`\nEOF", "/a"),
    ("cd /a; { cat; } <<EOF; cd /b\n$(tool-z)\nEOF", "/a"), ("cd /a; (cat) <<EOF; cd /b\n$(tool-z)\nEOF", "/a"),
    ("cd /a; <<EOF; cd /b\n$(tool-z)\nEOF", "/a"), ("a[1<<2]=x\ncd /a\ny=$(tool-z)", "/a"),
    ("cat <<A; cd /a; cat <<B; cd /b\n$(x; y)\nA\n$(tool-z)\nB", "/a")])
def test_it_runs_in_the_folder_of_its_command(call, folder):
    folders, cwd = gating_guard._Folders(), "/"
    for words in gating_guard._scan_commands(call):
        cwd = folders.at(words, cwd)
        if words[0] == "cd":
            cwd = words[1]
        elif words[0] == "tool-z":
            assert cwd == folder
            return
    pytest.fail("not read")


@pytest.mark.parametrize("call, refused", [
    ("cat <<EOF\n$(cat /var/www/app/.env)\nEOF", True), ("tee /tmp/x <<EOF\n`cat /var/www/app/.env`\nEOF", True),
    ("cat <<'EOF'\n$(cat /var/www/app/.env)\nEOF", False), ("cat <<EOF\n$(ls -l /var/www/app/.env)\nEOF", False),
    ("echo hi <<EOF\n$(cat /var/www/app/.env)\nEOF", False), ("cat /tmp/x <<EOF\n$(cat /var/www/app/.env)\nEOF", False),
    ("cat - <<EOF\n$(cat /var/www/app/.env)\nEOF", True)])
def test_a_servers_settings_printed_by_way_of_it(call, refused):
    assert bool(gating_guard.settings_lines_refusal(call, "/tmp")) is refused


PIECES = ["$(echo RAN >&3)", "`echo RAN >&3`", "\\", "$", "(", "'", '"', "`", "#", "${x:-", "}", "$((", "))", " ", "\n", "a",
          "1", "\\\n", "echo RAN >&3", "$(true)", "<<X", "EOF ", "$$"]


def test_random_text_is_read_as_bash_reads_it():
    """One direction only: where bash runs something and the rails miss it. Text bash gives up on may be read as more."""
    pick, missed = random.Random(7), []
    for _ in range(400):
        call = HEAD + "".join(pick.choice(PIECES) for _ in range(pick.randint(1, 9))) + TAIL
        if bash_runs(call) and not rails_see(call):
            missed.append(call)
    assert not missed, missed[:3]


def nested(rounds, call="echo hi"):
    for k in range(rounds):
        call = f"bash <<A{k}\nbash <<B{k}\n$({call}\n)\nB{k}\nA{k}"
    return call


@pytest.mark.parametrize("call", [
    nested(24), "cat <<E\n$(" * 60, HEAD + "$((" * 2000 + "1" + "))" * 2000 + TAIL, HEAD + "$((1) " * 5000 + TAIL,
    HEAD + "$(" * 3000 + "x" + ")" * 3000 + TAIL], ids=range(5))
def test_nested_text_takes_no_time(world, call):  # noqa: F811
    """The whole hook, as it runs before every call: one that takes too long stops nothing."""
    envelope(world, EDITOR, relationship="owner")
    began = time.process_time()
    assert hook(world, call + "\nCANOPY_TURN_ID=x canopy caller tier")[0] == 2
    assert time.process_time() - began < limit(4)


@pytest.mark.parametrize("text", ["$(" * 20000, "`" * 20001, "$((" * 15000, "$(x) " * 5000, "`x` " * 5000, "\\" * 50000])
def test_long_text_takes_no_time(text):
    began = time.process_time()
    for read in (gating_guard._statements, gating_guard._scan_commands):
        read(HEAD + text + TAIL)
    assert time.process_time() - began < limit(4)
