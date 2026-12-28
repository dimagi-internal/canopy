"""A `Requested-by:` line that would publish an email address (agent-core/gating_guard.py
`requester_address_refusal`). Commits and PR history in a public repo cannot be recalled."""
import importlib.util
import re
import subprocess
from pathlib import Path

import pytest

CORE = Path(__file__).parent.parent / "plugins" / "canopy" / "agent-core"
_spec = importlib.util.spec_from_file_location("gating_guard_requested_by", CORE / "gating_guard.py")
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)

FULL = {"CANOPY_REQUESTED_BY": "Sam Example <sam@example.org>"}
BARE = {"CANOPY_REQUESTED_BY": "sam@example.org"}

COMMANDS = ["git commit -m 'Fix' -m \"{}\"", "git -C /x commit --trailer \"{}\"",
            "git add . && git commit -m \"$(cat <<EOF\nFix\n\n{}\nEOF\n)\"",
            "git commit -m $'Fix\\n\\n{}\\nCo-Authored-By: C <noreply@example.com>'",
            "gh pr create --title t --body \"{}\"", "gh pr edit 4 -R o/r --body \"{}\"",
            "gh issue comment 4 -b \"{}\"", "gh api repos/o/r/pulls -f body=\"{}\""]


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("line", ["Requested-by: Sam Example <sam@example.org>", "requested-by: sam@example.org",
                                  "**Requested-by:** sam@example.org", "Requested-by: $CANOPY_REQUESTED_BY",
                                  "Requested-by: ${CANOPY_REQUESTED_BY}", "Requested-by=${CANOPY_REQUESTED_BY:-nobody}"])
def test_an_address_is_refused(command, line):
    said = guard.requester_address_refusal(command.replace("{}", line), "/", {})
    assert said.startswith("BLOCKED") and "first name" in said and "example.org" not in said


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("line", ["Requested-by: Sam", "Requested-by: ${CANOPY_REQUESTED_BY%% *}", "No trailer"])
def test_a_first_name_goes_through(command, line):
    assert guard.requester_address_refusal(command.replace("{}", line), "/", FULL) == ""


def test_the_first_word_is_refused_when_it_is_the_address():
    command = 'git commit -m "Requested-by: ${CANOPY_REQUESTED_BY%% *}"'
    assert guard.requester_address_refusal(command, "/", BARE)


def test_the_message_file_is_read(tmp_path):
    (tmp_path / "m.md").write_text("Notes.\n\nRequested-by: Sam <sam@example.org>\n")
    for command in ("git commit -F m.md", "git commit -aF m.md", "git commit --file=m.md", f"git -C {tmp_path} commit -F m.md",
                    "gh pr create --body-file m.md", "gh pr edit 4 -F m.md", "gh api repos/o/r/issues -F body=@m.md"):
        assert guard.requester_address_refusal(command, str(tmp_path), {}), command
    assert guard.requester_address_refusal(f"cd {tmp_path} && git commit -F m.md", "/", {})
    assert guard.requester_address_refusal("git commit -F gone.md", str(tmp_path), {}) == ""


@pytest.mark.parametrize("command", ["git log --grep 'Requested-by: sam@example.org'", "echo 'Requested-by: sam@example.org'",
                                     "gh pr view 4", "git commit -m 'Requested-by: Sam' --author 'A <a@example.org>'",
                                     "git commit -m 'Requested-by: Sam\nCo-Authored-By: C <noreply@example.com>'"])
def test_other_commands_and_other_lines_go_through(command):
    assert guard.requester_address_refusal(command, "/", {}) == ""


def test_the_session_hook_applies_it():
    payload = {"tool_name": "Bash", "cwd": "/", "tool_input": {"command": 'git commit -m "Requested-by: $CANOPY_REQUESTED_BY"'}}
    code, _, err = guard._evaluate({}, None, payload, "ada", "Ada")
    assert code == 2 and "first name" in err


@pytest.mark.parametrize("value, line", [(FULL["CANOPY_REQUESTED_BY"], "Requested-by: Sam\n"), ("Sam", "Requested-by: Sam\n"),
                                         (BARE["CANOPY_REQUESTED_BY"], ""), ("", "")])
def test_the_line_shipping_md_teaches_never_prints_an_address(value, line):
    taught = re.search(r"^\s*(first=\$\{CANOPY_REQUESTED_BY.*)$", (CORE / "shipping.md").read_text(), re.M)[1]
    out = subprocess.run(["bash", "-c", taught], env={"CANOPY_REQUESTED_BY": value, "PATH": "/usr/bin:/bin"},
                         capture_output=True, text=True, check=True).stdout
    assert out == line
