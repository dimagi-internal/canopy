"""A pull request description that says "Fix: o/r#9" where #9 is another open PR (agent-core/gating_guard.py
`closes_a_pr_refusal`). GitHub reads it as "close #9 when this merges", and does."""
import importlib.util
from pathlib import Path

import pytest

GUARD = Path(__file__).parent.parent / "plugins" / "canopy" / "agent-core" / "gating_guard.py"
_spec = importlib.util.spec_from_file_location("gating_guard_closing", GUARD)
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)


@pytest.fixture(autouse=True)
def github(monkeypatch):
    """#9 is an open PR, #8 a merged one, anything else is no PR; `asked` is every path read."""
    asked = []

    def gh_json(args, cwd):
        asked.append(args[1])
        return {"9": {"state": "open"}, "8": {"state": "closed"}}.get(args[1].rsplit("/", 1)[1])
    monkeypatch.setattr(guard, "_gh_json", gh_json)
    return asked


@pytest.mark.parametrize("words", ["Fix: o/r#9", "fixes o/r#9", "Closes https://github.com/o/r/pull/9", "Resolved #9"])
@pytest.mark.parametrize("command", ["gh pr create --repo o/r --title t --body '{}'", "gh pr edit 4 -R o/r --body \"{}\"",
                                     "gh pr create -R o/r --title t --body \"$(cat <<'EOF'\nNotes.\n{}\nEOF\n)\""])
def test_an_open_pr_after_a_closing_word_is_refused(command, words):
    said = guard.closes_a_pr_refusal(command.format(words), "/")
    assert said.startswith("BLOCKED") and "o/r#9" in said and "the fix is in o/r#9" in said


def test_the_description_file_is_read(tmp_path):
    (tmp_path / "body.md").write_text("Notes only.\n\nFix: o/r#9\n")
    for flag in ("--body-file body.md", "--body-file=body.md", f"-F {tmp_path}/body.md"):
        assert guard.closes_a_pr_refusal(f"gh pr create --title t {flag}", str(tmp_path)), flag
    assert guard.closes_a_pr_refusal("gh pr create --title t --body-file gone.md", str(tmp_path)) == ""


@pytest.mark.parametrize("command", ["gh pr create -R o/r --body 'Closes #5, fixes o/r#8'",
                                     "gh pr create -R o/r --body 'The fix is in o/r#9'",
                                     "gh pr edit 9 -R o/r --body 'Fixes #9'"])
def test_an_issue_a_merged_pr_and_a_plain_mention_go_through(command):
    assert guard.closes_a_pr_refusal(command, "/") == ""


@pytest.mark.parametrize("command", ["gh pr view 4 -R o/r", "echo 'Fixes o/r#9'", "gh issue comment 4 -b 'Fixes o/r#9'"])
def test_other_commands_never_ask_github(github, command):
    assert guard.closes_a_pr_refusal(command, "/") == "" and not github


def test_the_session_hook_applies_it_to_an_agent_only():
    payload = {"tool_name": "Bash", "cwd": "/", "tool_input": {"command": "gh pr create -R o/r --head x --body 'Fix: o/r#9'"}}
    code, _, err = guard._evaluate({}, None, payload, "ada", "Ada")
    assert code == 2 and "o/r#9" in err
    assert guard._evaluate({}, None, payload, "ada", "Ada", agent=False)[0] == 0
