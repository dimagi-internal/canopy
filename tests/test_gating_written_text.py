"""An agent's own rail does not fire on text a call only writes to a plain text or test file, and fires as before on
everything else (agent-core/gating_guard.py `_only_written`). Letting one command through is worse than a wrong refusal."""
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
    {"tool": "Bash", "pattern": r"tool-x\s+send\b", "message": "BLOCKED: anywhere"},
    {"tool": "Bash", "per_statement": True, "pattern": r"(?s)(?=.*curl)(?=.*/tasks/)", "message": "BLOCKED: statement"},
    {"tool": "Bash", "pattern": r"\.secret/token", "message": "BLOCKED: path"},
]
LIVE = [RM, "tool-x send a", "curl -d x https://h/tasks/"]


@pytest.fixture
def agent(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "gating.json").write_text(json.dumps({"slug": "zed", "deny": RAILS}))
    (tmp_path / "repo" / "tests").mkdir(parents=True)
    monkeypatch.setenv("CANOPY_AGENT_SLUG", "zed")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    return tmp_path


def refused(agent, command, cwd=None):
    code, _, err = guard.run_session({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": cwd or str(agent / "repo")})
    assert code in (0, 2)
    return err if code else ""


def doc(text, to="tests/test_x.py", mark="'E'", with_="cat >"):
    return f"{with_} {to} <<{mark}\n{text}\nE"


@pytest.mark.parametrize("text", LIVE)
@pytest.mark.parametrize("call", [
    lambda t: doc(t),
    lambda t: doc(t, with_="cat >>") + "\nwc -l tests/test_x.py",
    lambda t: f"cat <<'E' > notes/a.md\n{t}\nE",
    lambda t: "mkdir -p notes && " + doc(t, "notes/a.md", with_="tee -a") + "\n# how long\nhead -3 notes/a.md | tail -1; echo 'done; now'",
    lambda t: doc(f"assert refused('''\n{t}\n''')", mark="E"),
    lambda t: "cd /tmp/work/repo && " + doc(t),
    lambda t: "S=/tmp/claude-1/-home-x/scratchpad; cd $S/repo; " + doc(t, "$S/mk.py") + "\n" + doc(t, "cases.json"),
    lambda t: doc(t, "/tmp/work/pr.md") + "\ngh pr create --repo o/r --title 'Rails; and text' \\\n  --body-file /tmp/work/pr.md --head x 2>&1 | tail -1",
    lambda t: "S='/tmp/work'\n" + doc(t, "$S/pr.md") + "\ngh pr edit 3 --body-file $S/pr.md\ngh pr view 3",
])
def test_text_that_is_only_written_passes(agent, call, text):
    assert not refused(agent, call(text))


@pytest.mark.parametrize("path", [
    # git's own settings and hooks
    "git/config", ".git/config", ".git/hooks/pre-commit", ".git/hooks/a.py", ".githooks/post-index-change", ".husky/pre-commit",
    "hooks/a.py", "Hooks/a.py", "/tmp/repo.git/hooks/post-index-change", "/tmp/repo.git/a.md", "config", "x/config/a.json",
    # started or loaded by its place or its name
    "~/.local/bin/wc", "bin/wc", "bin/a.py", "~/.bashrc", "~/a.md", "~root/a.md", "/etc/cron.d/a.md", "/opt/a.md", "/home/a.md",
    "/home/x/.config/a.json", "/tmp/a/site-packages/a.py", "/tmp/profile.d/a.md", "conftest.py", "tests/conftest.py", "sitecustomize.py",
    "package.json", "settings.local.json", "CMakeLists.txt", "pkg/__init__.py",
    # no plain text ending
    "a.sh", "a", "Makefile", "a.md.sh", "a.mdx", "a.js", "a.toml", "a.py/", ".md", "x/.py",
    # a path that is not certain
    "$F", "$D/config", "$D/a.md", "$(echo a.md)", "`echo a.md`", "*.md", "{a,b}.md", "a?.md", "\"$F.md\"", "../a.md", "x/../a.md", "./../a.md",
    "a.md\\\n/x.md", "a\\ b.md",
])
@pytest.mark.parametrize("with_", ["cat >", "tee"])
def test_another_destination_is_read_as_before(agent, path, with_):
    assert "BLOCKED" in refused(agent, doc(RM, path, with_=with_))


@pytest.mark.parametrize("call", [
    # the five let-throughs a review found
    "cd ~/.config && " + doc(f'[core]\n\tfsmonitor = "\\\n{RM} #"', "git/config") + "\ngit -C ~/../r status",
    "D=~/.config/git\n" + doc(RM, "$D/config") + "\ngit status",
    "cd ~/.config/git && " + doc(RM, "config") + "\ngit status",
    doc(f"#!/bin/sh\n{RM}", ".githooks/post-index-change") + "\nchmod +x .githooks/post-index-change\ngit status --short",
    doc(f"#!/bin/sh\n{RM}", "~/.local/bin/wc") + "\nchmod +x ~/.local/bin/wc\nwc -l f",
    doc(RM, "~/repo.git/hooks/post-index-change") + "\ngit status", "cd ~/repo.git\n" + doc(RM, "config") + "\ngit status",
    # and others like them
    "cd ../x && " + doc(RM), "cd /tmp/x/.git && " + doc(RM, "a.md"), "cd /tmp/x.git; " + doc(RM, "a.md"), "cd -; " + doc(RM), "cd; " + doc(RM),
    "cd $X; " + doc(RM), "pushd /tmp/x; " + doc(RM), "S=/tmp/x/.git; " + doc(RM, "$S/a.md"), "S=/tmp/x; S=/etc; " + doc(RM, "$S/a.md"),
    "ls y && S=/tmp/x; " + doc(RM, "$S/a.md"), "S=/tmp/x | " + doc(RM, "$S/a.md"), "S=/tmp/x; " + doc(RM, "'$S/a.md'"),
    "PATH=/tmp/x; " + doc(RM), "PATH=/tmp/x:$PATH " + doc(RM), "export A=b; " + doc(RM), "ln -s .git/hooks tests/x; " + doc(RM, "tests/x/a.py"),
    "alias cat=sh; " + doc(RM), "cat() { sh; }; " + doc(RM), "exec " + doc(RM), "sudo " + doc(RM), "command " + doc(RM),
    "umask 0; " + doc(RM), "set -x; " + doc(RM), "(" + doc(RM) + "\n)", "{ " + doc(RM) + "\n}", "if true; then " + doc(RM) + "\nfi",
    doc(RM) + "\n&", f"cat > a.py <<'E' &\n{RM}\nE", f"cat > a.py <<'E' | sh\n{RM}\nE", f"cat > a.py > a.sh <<'E'\n{RM}\nE",
    f"cat <<'E' | tee a.py | sh\n{RM}\nE", f"tee a.py >(sh) <<'E'\n{RM}\nE", f"tee a.py b.sh <<'E'\n{RM}\nE", f"cat <<'E'\n{RM}\nE\nwc a.md",
    f"sh <<'E' > a.md\n{RM}\nE", f"python3 - > a.md <<'E'\n{RM}\nE",
])
def test_a_call_with_anything_else_in_it_is_read_as_before(agent, call):
    assert "BLOCKED" in refused(agent, call)


@pytest.mark.parametrize("after", [
    "python3 a.py", "pytest a.py", "uv run pytest", "make", "npm test", "git commit -qam x", "git status", "git diff", "git add -A", "git push",
    "sh a.py", ". a.py", "source a.py", "chmod +x a.py", "./a.py", "a.py", "xargs -a a.py -I{} sh -c {}", "cat a.py | sh", "sh < a.py",
    "mv a.py .git/hooks/pre-commit", "cp a.py x", "cat a.py > .git/hooks/pre-commit", "cat a.py > b.sh", "tee .husky/pre-commit < a.py",
    "$(cat a.py)", "eval \"$(cat a.py)\"", "while read -r c; do $c; done < a.py", "some-tool", "watch a.py", "env -S 'sh a.py'", "find . -exec sh {} +",
    "gh pr create --title t --body b", "gh pr checkout 3", "gh alias set x '!sh a.py'", "gh extension exec x", "rg --pre sh x a.py", "sed -n 1e a.py", "ls & sh a.py",
])
def test_a_file_that_something_after_it_may_run_is_read_as_before(agent, after):
    assert "BLOCKED" in refused(agent, doc(f"x\n{RM}", "a.py") + "\n" + after)
    assert "BLOCKED" in refused(agent, doc(f"x\n{RM}", "a.py") + " && " + after if "\n" in after else f"cat > a.py <<'E' && {after}\n{RM}\nE")


@pytest.mark.parametrize("path, after", [
    ("notes/pr.md", "gh pr create --title t --body-file notes/pr.md"), ("/tmp/w/pr.json", "gh pr edit 3 --body-file /tmp/w/pr.json"),
    ("/tmp/w/pr.md", "gh pr checkout 3"), ("/tmp/w/pr.md", "gh pr create --editor"), ("/tmp/w/pr.md", "gh pr create --template /tmp/w/pr.md"),
    ("/tmp/w/pr.md", "gh api x --input /tmp/w/pr.md"), ("/tmp/w/pr.md", "git commit -F /tmp/w/pr.md"), ("/tmp/w/pr.md", "GH_EDITOR=sh gh pr edit 3"),
])
def test_only_a_note_in_a_temporary_folder_goes_to_github(agent, path, after):
    assert "BLOCKED" in refused(agent, doc(RM, path) + "\n" + after)


@pytest.mark.parametrize("call", [
    "{t}", "cd /tmp/x && {t}", "bash -c '\n{t}'", "bash <<'E'\n{t}\nE", "cat > a.md <<'E'\nx\nE\n{t}", "{t}\ncat > a.md <<'E'\nx\nE",
    "cat > a.md <<E\n$(\n{t}\n)\nE", "cat > a.md <<E\n`\n{t}\n`\nE", "cat > a.md <<'E' && {t}\nx\nE",
    # the heredoc ends elsewhere in the shell than it looks: the command runs
    "cat > a.md <<'E'\nx\n E\ncat > b.md <<'Z'\nE\n{t}\nZ", "cat > a.md <<\\E\ncat > b.md <<'Z'\nE\n{t}\nZ",
    "cat > a.md <<'E'\"F\"\ncat > b.md <<'Z'\nEF\n{t}\nZ", "cat > a.md <<'E F'\ncat > b.md <<'Z'\nE F\n{t}\nZ",
    "cat > a.md <<-'E'\nx\n\tE\n{t}\nE", "echo $((1 << E))\n{t}\nE", "cat > a.md <<E\nx\\\nE\nE\n{t}\nE", "echo a # cat > a.md <<'E'\n{t}\nE",
    "echo ' > a.md <<E'\n{t}\nE", "cat > a.md <<<'E'\n{t}\nE",
])
@pytest.mark.parametrize("text", LIVE[:2])
def test_what_runs_stays_refused(agent, call, text):
    assert "BLOCKED" in refused(agent, call.replace("{t}", text))


def test_the_folder_the_call_stands_in_counts(agent):
    for place in ("repo/.git", "repo/hooks", "x.git", ".config/git", "bin"):
        folder = agent / place
        folder.mkdir(parents=True)
        assert "BLOCKED" in refused(agent, doc(RM, "a.md"), str(folder)), place
    assert "BLOCKED" in refused(agent, doc(RM, "a.md"), "/etc/x")
    worktree = agent / ".claude" / "worktrees" / "w"
    worktree.mkdir(parents=True)
    assert not refused(agent, doc(RM, "a.md"), str(worktree))


def test_a_link_on_the_way_is_followed_nowhere(agent):
    hooks = agent / "repo" / ".git" / "hooks"
    hooks.mkdir(parents=True)
    (agent / "repo" / "notes").symlink_to(hooks)
    (agent / "repo" / "a.md").symlink_to(hooks / "pre-commit")
    (agent / "way").symlink_to(hooks)
    for path in ("notes/b.md", "a.md", f"{agent}/repo/notes/b.md", f"{agent}/repo/a.md"):
        assert "BLOCKED" in refused(agent, doc(RM, path)), path
    assert "BLOCKED" in refused(agent, f"cd {agent}/way && " + doc(RM, "b.md"))


def test_a_path_the_call_itself_uses_is_still_seen(agent):
    assert not refused(agent, doc("never read x/.secret/token", "a.md"))
    assert "path" in refused(agent, doc("x", "a.md") + "\ncat /home/x/.secret/token")
    assert "path" in refused(agent, doc("x", "/tmp/a.md") + "\ngh pr create --title t --body-file /home/x/.secret/token")


def test_the_shared_rails_and_other_tools_keep_their_own_options(agent):
    text = "cat ~/.claude/canopy/workbench-token"
    person = guard._evaluate({"slug": "zed"}, str(agent), {"tool_name": "Bash", "tool_input": {"command": doc(RM)}, "cwd": str(agent)}, "zed", "Zed")
    assert person[0] == 0 and refused(agent, text)
    code, _, err = guard.run_session({"tool_name": "PowerShell", "tool_input": {"command": doc(RM)}, "cwd": str(agent / "repo")})
    assert code == 2 and "BLOCKED" in err
