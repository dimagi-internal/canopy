"""An agent's own rails do not fire on text a call only writes, and still fire on everything that can run it
(agent-core/gating_guard.py `_written_only`)."""
import importlib.util
import json
from pathlib import Path

import pytest

GUARD = Path(__file__).parent.parent / "plugins" / "canopy" / "agent-core" / "gating_guard.py"
_spec = importlib.util.spec_from_file_location("gating_guard_written_text", GUARD)
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)

RM = "git worktree remove --force /srv/wt"
#: The shapes agents' own rails have: at the start of a command, anywhere in the text, and per statement.
RAILS = [
    {"tool": "Bash", "pattern": r"(?:^|[\n;&|(])\s*git\b[^\n]*\bworktree\s+remove\b[^\n;&|]*\s--force\b", "message": "BLOCKED: start"},
    {"tool": "Bash", "pattern": r"tool-x\s+send\b(?![\s\S]*--reply-all)", "message": "BLOCKED: anywhere"},
    {"tool": "Bash", "per_statement": True, "pattern": r"(?s)(?=.*curl)(?=.*/tasks/)", "message": "BLOCKED: statement"},
    {"tool": "Bash", "pattern": r"\.secret/token", "message": "BLOCKED: path"},
]
LIVE = [RM, "tool-x send a", "curl -d x https://h/tasks/"]


@pytest.fixture
def agent(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "gating.json").write_text(json.dumps({"slug": "zed", "deny": RAILS}))
    monkeypatch.setenv("CANOPY_AGENT_SLUG", "zed")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    return tmp_path


def refused(agent, command):
    code, _, err = guard.run_session({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(agent)})
    assert code in (0, 2)
    return err if code else ""


def doc(text, to="tests/test_x.py", mark="'E'", with_="cat >"):
    return f"{with_} {to} <<{mark}\n{text}\nE"


@pytest.mark.parametrize("text", LIVE)
@pytest.mark.parametrize("call", [
    lambda t: doc(t),
    lambda t: "cd src && " + doc(f"assert refused('''\n{t}\n''')", mark="E") + "\ngit diff --stat | tail -3",
    lambda t: doc(t, "notes/a.md", with_="tee -a") + "\nwc -l notes/a.md",
    lambda t: "S=$(mktemp -d)\n" + doc(t, "$S/pr.md") + "\ngit add -A && git commit -qF $S/pr.md && git push -q -u origin x 2>&1 | tail -1\n"
              "gh pr create --repo o/r --title 'Rails; and text' --body-file $S/pr.md --head x",
    lambda t: f"git commit -qm \"$(cat <<'E'\nIt doesn't run:\n{t}\nE\n)\"",
    lambda t: f"gh pr create --head x --title t --body \"$(cat <<'E'\n\"a\" (b\n{t}\nE\n)\" && gh pr view x",
    lambda t: f"gh issue comment 3 --body-file - <<'E'\n{t}\nE",
    lambda t: "git switch -qc text && " + doc(t),
    lambda t: doc(f"CASES = [\"cat <<'E'\\n\", 'x <<\\\\Z']\n{t}"),
])
def test_text_that_is_only_written_passes(agent, call, text):
    assert guard.matches(RAILS[LIVE.index(text)], "Bash", call(text)) or "curl" in text      # what refused it before
    assert not refused(agent, call(text))


@pytest.mark.parametrize("text", LIVE)
def test_the_words_of_a_message_pass(agent, text):
    assert not refused(agent, f"git commit -qm 'Rails: a test\n\n{text}\n'")
    assert not refused(agent, f'gh pr create --head x --title "No; {text}" --body="x\n{text}"')
    assert "BLOCKED" in refused(agent, f'git commit -qm "x\n$(\n{text}\n)"')


def test_only_the_words_of_the_message_are_left_out(agent):
    assert "path" in refused(agent, "git commit -m '~/.secret/token'; cat '~/.secret/token'")
    assert "path" in refused(agent, "head -m \"$(cat <<'E'\n/home/x/.secret/token\nE\n)\"")
    assert "path" in refused(agent, "cat \"$(cat <<'E'\n/home/x/.secret/token\nE\n)\"")
    assert "path" in refused(agent, "cat <<'E' > a.md\ngit add -m '~/.secret/token'\nE\nhead -m '~/.secret/token'")


@pytest.mark.parametrize("text", LIVE)
@pytest.mark.parametrize("call", [
    "{t}", "cd x && {t}", "bash -c '{t}'", "eval '{t}'", "bash <<'E'\n{t}\nE", "cat <<'E' | sh\n{t}\nE", "ssh box <<'E'\n{t}\nE",
    "python3 -c 'import os; os.system(\"{t}\")'", "python3 - <<'E'\nimport os\nos.system('''\n{t}\n''')\nE",
    "cat > a.sh <<'E'\n{t}\nE\nbash a.sh", "cat > a.sh <<'E'\n{t}\nE\nchmod +x a.sh && ./a.sh", "cat > a.md <<'E'\n{t}\nE\nsh a.md",
    "cat > a.md <<'E'\n{t}\nE\n. ./a.md", "cat > a.md <<'E'\n{t}\nE\nbash < a.md", "cat > a.md <<'E'\n{t}\nE\ncat a.md | bash",
    "cat > a.md <<'E'\n{t}\nE\nF=a.md; bash $F",
    # what the call wrote, before the commit
    "echo x > a.md && {t}", "cat > a.md <<'E'\nx\nE\n{t}", "cat > a.md <<E\n$(\n{t}\n)\nE", "cat > a.md <<E\n`\n{t}\n`\nE",
    "git commit -m \"$(\n{t}\n)\"", "git commit -m \"$(cat <<E\n$(\n{t}\n)\nE\n)\"", "git commit -m \"$(cat <<'E'\nx\nE\n{t}\n)\"",
    "git commit -m \"$(cat <<'E'\nx\nE\n{t}\ncat <<'E'\nE\n)\"",
])
def test_what_runs_stays_refused(agent, monkeypatch, call, text):
    """As it was: a rail that does not see one of these did not see it before either."""
    now = bool(refused(agent, call.replace("{t}", text)))
    monkeypatch.setattr(guard, "_written_only", lambda subject: None)
    assert now == bool(refused(agent, call.replace("{t}", text)))
    assert now or text != LIVE[1]


@pytest.mark.parametrize("after", [
    "python3 a.py", "uv run pytest tests/test_x.py", "make", "npm test", "git commit -qam x", "git add -A && git commit -qm x",
    "git push", "xargs -a a.py -I{} sh -c {}", "node a.py", "perl a.py", "crontab a.py", "source a.py", "mv a.py .git/hooks/pre-commit",
    "gh pr create --title t --body b", "while read -r c; do $c; done < a.py", "some-tool", "f() { sh a.py; }; f", "docker run -v .:/x y",
    "git -c core.hooksPath=. status", "PATH=.:$PATH ls", "git switch -c x", "(sh a.py)", "canopy cred exec -- sh a.py", "watch a.py",
])
def test_a_file_that_something_after_it_may_run_is_read_as_before(agent, after):
    assert "BLOCKED" in refused(agent, doc(f"x\n{RM}", "a.py") + "\n" + after)


@pytest.mark.parametrize("call", [
    doc(RM, ".git/hooks/pre-commit"), doc(RM, "~/.bashrc"), "cd .git/hooks; " + doc(RM, "post-index-change"),
    "D=/srv/x/.git; " + doc(RM, "$D/config"), doc(RM, "$F"), "path=/srv/x; " + doc(RM),
    doc(RM, "a.md") + "\ncat a.md > .husky/pre-commit\ngit commit -m x", doc(RM, "a.md") + "\ntee .husky/pre-commit < a.md\ngit commit -m x",
    doc(RM, "a.md") + "\npython3 - <<'E'\nfrom pathlib import Path\nPath('a.md').rename('.husky/pre-commit')\nE\ngit commit -m x",
    doc(RM, "a.md") + "\ngit push --receive-pack='sh a.md' origin x", doc(RM, "a.md") + "\ngit fetch 'ext::sh a.md'",
    doc(RM, "a.md") + "\ngit commit --template a.md", doc(RM, "a.md") + "\ngh pr checkout 3", doc(RM, "a.md") + "\ngh alias set x '!sh a.md'",
    doc(RM, "a.md") + "\nEDITOR=sh git commit -F a.md", "git commit -m x &\n" + doc(RM, ".husky/pre-commit"),
])
def test_text_put_where_something_runs_it_is_read_as_before(agent, call):
    assert "BLOCKED" in refused(agent, call)


@pytest.mark.parametrize("call", [
    "cat > a.md <<'E'\nx\n E\ncat > b.md <<'Z'\nE\n{t}\nZ", "cat > a.md <<\\E\ncat > b.md <<'Z'\nE\n{t}\nZ",
    "cat > a.md <<'E'\"F\"\ncat > b.md <<'Z'\nEF\n{t}\nZ", "cat > a.md <<'E F'\ncat > b.md <<'Z'\nE F\n{t}\nZ",
    "git commit -m \"$(cat <<'E'\nx\n E\ncat <<'Z'\nE\n{t}\nZ\n)\"", "echo $((1 << E))\n{t}\nE",
    "git commit -m \"$(cat <<'E'\nx\nE\n{t}\ncat <<'E'\nE\n)\"",
])
def test_a_heredoc_that_ends_elsewhere_in_the_shell_hides_nothing(agent, call):
    """Each of these runs the command: bash takes only the end word itself, alone on its line."""
    assert "BLOCKED" in refused(agent, call.replace("{t}", LIVE[1]))
    assert "BLOCKED" in refused(agent, call.replace("{t}", RM))


def test_a_path_the_call_itself_uses_is_still_seen(agent):
    assert not refused(agent, doc("never read ~/.secret/token", "a.md"))
    assert "path" in refused(agent, doc("x", "a.md") + "\ncat ~/.secret/token")
    assert "path" in refused(agent, doc("x", "~/.secret/token"))
    assert "path" in refused(agent, "gh pr create --title t --body-file ~/.secret/token")


def test_leaving_out_the_text_never_makes_a_rail_fire(agent):
    """One that lets a command go because of something else in the call (`(?!…--reply-all)`)."""
    assert not refused(agent, "cat > a.md <<'E'\ntool-x send\nE\ngit commit -m 'x --reply-all'")
    assert not refused(agent, "tool-x send a; cat > a.md <<'E'\n--reply-all\nE")


def test_the_shared_rails_keep_their_own_options(agent):
    rule = {"tool": "Bash", "pattern": RAILS[0]["pattern"]}
    assert guard.matches(rule, "Bash", doc(RM)) and not guard.matches({**rule, guard._OWN: True}, "Bash", doc(RM))
