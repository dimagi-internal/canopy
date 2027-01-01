"""The rails end a heredoc where bash ends it (agent-core/gating_guard.py `_heredoc_end`). Read one line early or late, a
command that runs is taken for text and no rail sees it. Each layout is run by bash itself, with a harmless `echo`, and
the rails must say the same."""
import pathlib
import subprocess
import sys
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "plugins/canopy/agent-core"))
import gating_guard  # noqa: E402

from tests.test_gating_baseline_own_repo import EDITOR, _built_world, envelope, hook, world  # noqa: E402,F401

#: A second heredoc that swallows what follows, for a reader that thought the first one was over.
HIDES = "\ncat <<'X' >/dev/null\nEOF\n{}\nX"
LAYOUTS = {
    "spaces before the end word": "cat <<'EOF' >/dev/null\n  EOF" + HIDES,
    "a space after it": "cat <<'EOF' >/dev/null\nEOF " + HIDES,
    "a carriage return after it": "cat <<'EOF' >/dev/null\nEOF\r" + HIDES,
    "a tab, and no dash": "cat <<'EOF' >/dev/null\n\tEOF" + HIDES,
    "a dash, and spaces": "cat <<-'EOF' >/dev/null\n  EOF" + HIDES,
    "a dash, and a tab": "cat <<-'EOF' >/dev/null\n\t\tEOF\n{}",
    "the line before goes on": "cat <<EOF >/dev/null\nfoo\\\nEOF" + HIDES,
    "the end word in two halves": "cat <<EOF >/dev/null\nE\\\nOF\n{}",
    "only a backslash before it": "cat <<EOF >/dev/null\n\\\nEOF\n{}",
    "two backslashes before it": "cat <<EOF >/dev/null\nfoo\\\\\nEOF\n{}",
    "a backslash in quoted text": "cat <<'EOF' >/dev/null\nfoo\\\nEOF\n{}",
    "two on one line": "cat <<'A' <<'B' >/dev/null\n B\nA\nB\n{}",
    "two on one line, first faked": "cat <<'EOF' <<'B' >/dev/null\n  EOF\nB\nEOF\nB\n{}",
    "a shift, no heredoc": "x=2\n((a = 1 << x))\n{}",
    "in a substitution": "a=$(cat <<'EOF'\n  EOF\n)'\nEOF\n)\n{} #'",
    "a substitution closed after a space": "a=$(cat <<'EOF'\ndon't\nEOF )\n{}",
    "the same, with a dash and a tab": "a=$(cat <<-'EOF'\nsay \"hi\n\tEOF )\n{}",
    "the same, in double quotes": "a=\"$(cat <<'EOF'\ndon't\nEOF )\"\n{}",
    "an end word with a sign in it": "cat <<EOF! >/dev/null\nEOF\ncat <<'X' >/dev/null\nEOF!\n{}\nX",
    "an end word quoted in part": "cat <<E'O'F >/dev/null\ndon't\nEOF\n{}",
    "an end word after a backslash": "cat <<\\EOF >/dev/null\ndon't\nEOF\n{}",
    "an end word with a space": "cat <<'E F' >/dev/null\ndon't\nE F\n{}",
    "an empty end word": "cat <<'' >/dev/null\ndon't\n\n{}",
    "an end word over two lines": "cat <<EO\\\nF >/dev/null\nEO\ncat <<'X' >/dev/null\nEOF\n{}\nX",
    "a carriage return in the end word": "cat <<EOF\r >/dev/null\nhi\nEOF\r\n{}\nEOF",
    "a form feed in it": "true <<EOF\f\nEOF\f\n{}\nEOF",
    "a no-break space in it": "cat <<EOF\u00a0>/dev/null\nEOF\u00a0\n{}\nEOF",
    "a line break before the dash": "cat <<\\\n-'EOF' >/dev/null\n\tEOF\n{}\n-EOF",
    "an end word in $'...'": "cat <<$'E\\x4fF' >/dev/null\nEOF\n{}\nE\\x4fF",
    "a shift by a variable": "b=1; ((a = 1 << $b))\n{}\n$b",
    "a shift, and its name after it": "x=2\n((a = 1 << x))\n{}\nx",
    "a shift in a test": "n=3\nif ((mask = 1 << n)); then :; fi\n{}\nnext=1",
    "a shift in a loop": "s=1; for ((i=0; i < 1 << s; i++)); do :; done\n{}\nsleep 0",
    "two brackets that open no sum": "( (cat <<'EOF' >/dev/null\ndon't\nEOF\n) )\n{}",
    "an empty here-string": "cat <<< \"\" >/dev/null\n{}\n\necho done",
    "a here-string of a variable": "x=true\ncat <<< \"$x\" >/dev/null\n{}\n$x",
    "a shift in a sum over lines": "bits=3\nmask=$((\n  (1 << bits) - 1\n))\n{}\nbits=4",
    "subshells that look like a sum": "((true); (cat <<EOF >/dev/null))\ndon't\nEOF\n{} #'",
    "a shell, and no space": "bash<<'EOF'\n{}\nEOF",
    "a shell, no space, a backslash": "bash<<\\EOF\n{}\nEOF",
    "written": "cat <<'EOF' >/dev/null\n{}\nEOF",
    "written, a fake end before it": "cat <<'EOF' >/dev/null\n  EOF\n{}\nEOF",
}


def bash_runs(layout):
    done = subprocess.run(["bash", "-c", layout.format("echo RAN")], capture_output=True, text=True, timeout=20)
    return "RAN" in done.stdout


@pytest.mark.parametrize("name", LAYOUTS)
def test_the_rails_see_what_bash_runs_and_only_that(name):
    call = LAYOUTS[name].format("echo RAN")
    runs = bash_runs(LAYOUTS[name])
    assert any(s.split(" #")[0] == "echo RAN" for s in gating_guard._statements(call)) is runs
    assert any(line.startswith("echo RAN") for line in gating_guard._command_lines(call)) is runs
    text = gating_guard._text_call(call)
    assert not (runs and text is not None and "RAN" not in text)
    if name != "subshells that look like a sum":        # `_blank_inert` reads no heredoc opened in a bracket it has left
        assert not runs or "\necho RAN" in gating_guard._blank_inert(call)


@pytest.mark.parametrize("name", [n for n in LAYOUTS if bash_runs(LAYOUTS[n])])
def test_a_refused_command_is_refused_in_every_layout(world, name):  # noqa: F811
    envelope(world, EDITOR, relationship="owner")
    assert hook(world, LAYOUTS[name].format("CANOPY_TURN_ID=x canopy caller tier"))[0] == 2


@pytest.mark.parametrize("call", ["cat > /tmp/a <<'EOF'\n  EOF\necho RAN", "cat > /tmp/a <<'EOF'\necho RAN"])
def test_what_follows_a_heredoc_that_never_ends_is_still_read(call):
    """bash runs nothing there, but the same `<<` can be a shift: the stricter reading."""
    assert "echo RAN" in gating_guard._statements(call)


@pytest.mark.parametrize("call", [
    "python3 - <<'EOF'\nimport os\nos.system('tool-z go')\n", "cat <<'EOF' | python3\nimport os\nos.system('tool-z go')\n",
    "bash <<'EOF'\ntool-z go\n"])
def test_a_program_given_a_heredoc_that_never_ends_is_still_read(call):
    assert any("tool-z go" in body for words in gating_guard._scan_commands(call) for body in words.bodies)


@pytest.mark.parametrize("call", ["cat <<$(x) >/dev/null\n$(x)\n{}\n$", "cat <<${a b} >/dev/null\n${a b}\n{}\n${a",
                                  "cat <<a$(x) >/dev/null\na$(x)\n{}\na$"])
def test_an_end_word_with_a_substitution_is_not_guessed_at(call):
    assert "echo RAN" in gating_guard._statements(call.replace("{}", "echo RAN"))


@pytest.mark.parametrize("call", ["\n".join(f"bash <<A{k}" for k in range(60)), "((a = 1 << x))\n" * 1500,
                                  "\n".join(f"cat <<A{k}" for k in range(1500)), "cat <<A; " * 1500])
def test_many_heredocs_take_no_time(call):
    """Work that doubles with each line would never end here; the limit is far above what these take (under 1 s)."""
    began = time.process_time()
    for read in (gating_guard._statements, gating_guard._scan_commands, gating_guard._blank_inert):
        read(call)
    assert time.process_time() - began < 20


HINT = "Edit or Write tool"
NAMES_IT = "export CANOPY_TURN_ID=abc"


@pytest.mark.parametrize("call, told", [
    ("python3 - <<'EOF'\nimport os\nopen('README.md', 'a').write('" + NAMES_IT + "')\nEOF", True),
    ("python3 - <<'EOF'\np = '/home/u/.other/.env'\ns = open('README.md').read()\n"
     "open('README.md', 'w').write(s.replace(p, 'x'))\nEOF\ngit diff --stat", True),
    ("python3 - <<'EOF'\nimport os\nos.system('" + NAMES_IT + "')\nEOF", False),
    ("cat <<'EOF' | $BASH\n" + NAMES_IT + "\nEOF", False),
    ("cat <<'EOF' | perl\n" + NAMES_IT + "\nEOF", False),
    ("cat <<'EOF' | python3\n" + NAMES_IT + "\nEOF", False),
    ("tee >(bash) <<'EOF' >/dev/null\n" + NAMES_IT + "\nEOF", False),
    ("cat > f.sh <<'EOF'\n" + NAMES_IT + "\nEOF\nchmod +x f.sh; ./f.sh", False),
    ("python3 run.py <<'EOF'\n" + NAMES_IT + "\nEOF", False),
    ("cat > f <<'EOF'\n" + NAMES_IT + "\nEOF\nsed '1e bash f' f", False),
    ("cat > .git/hooks/post-checkout <<'EOF'\n" + NAMES_IT + "\nEOF\ngit add .", False),
    ("cat > f <<'EOF'\n" + NAMES_IT + "\nEOF\ngit -c core.pager=./f log", False),
    ("cat > f.md <<EOF\n$(" + NAMES_IT + ")\nEOF", False),
    ("bash <<'EOF'\n" + NAMES_IT + "\nEOF", False),
    ("cat <<'EOF' | bash\n" + NAMES_IT + "\nEOF", False),
    (NAMES_IT + "\ncat > README.md <<'EOF'\nhello\nEOF", False),
    (NAMES_IT, False),
])
def test_a_refusal_over_written_text_names_the_tool_to_write_it_with(world, call, told):  # noqa: F811
    envelope(world, EDITOR, relationship="owner")
    code, err = hook(world, call)
    assert code == 2
    assert (HINT in err) is told, err
