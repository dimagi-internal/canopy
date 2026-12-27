"""sleep_cap_guard `repeated_check`: many short looks at one pull request are a wait, and use up the hourly
GitHub limit every session on the account shares. Run through the hook's own main(), with a transcript."""
import io
import json
from datetime import datetime, timedelta, timezone

import pytest

from tests.test_sleep_cap_guard import g

LOOK = "gh pr view 3696 -R o/r --json state,mergedAt -q .state"


@pytest.fixture
def ask(tmp_path, monkeypatch, capsys):
    def run(cmd, earlier, every=15):
        """The hook's exit code and words for `cmd`, after `earlier` commands `every` seconds apart."""
        now, path = datetime.now(timezone.utc), tmp_path / "t.jsonl"
        path.write_text("".join(json.dumps({
            "timestamp": (now - timedelta(seconds=every * (len(earlier) - k))).isoformat().replace("+00:00", "Z"),
            "message": {"content": [{"type": "tool_use", "name": "Bash", "id": f"t{k}", "input": {"command": c}}]},
        }) + "\n" for k, c in enumerate([*earlier, cmd])))
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({
            "tool_name": "Bash", "tool_use_id": f"t{len(earlier)}", "transcript_path": str(path),
            "tool_input": {"command": cmd}})))
        return g.main(), capsys.readouterr().err
    return run


def test_the_same_check_every_15_seconds_is_sent_to_canopy_wait(ask):
    code, said = ask(LOOK, [LOOK] * 6)
    assert code == 2 and "canopy wait pr 3696" in said and "-R o/r" in said


def test_a_first_and_an_occasional_check_pass(ask):
    assert ask(LOOK, [])[0] == 0
    assert ask(LOOK, [LOOK] * 5)[0] == 0
    assert ask(LOOK, [LOOK] * 40, every=240)[0] == 0


def test_changing_the_interface_does_not_reset_the_count(ask):
    graphql = "gh api graphql -f query='{repository(owner:\"o\",name:\"r\"){pullRequest(number:3696){state isInMergeQueue}}}'"
    code, said = ask(graphql, [LOOK, "gh pr checks 3696 | tail -5", "gh api repos/o/r/pulls/3696 --jq .merged"] * 2)
    assert code == 2 and "canopy wait pr 3696" in said


def test_a_wait_in_between_starts_the_count_again(ask):
    assert ask(LOOK, [LOOK] * 6 + ["canopy wait pr 3696 --merged -R o/r"])[0] == 0


def test_a_run_is_counted_and_reading_its_log_is_not(ask):
    code, said = ask("gh run view 123456 --json status", ["gh run view 123456 --json status"] * 6)
    assert code == 2 and "canopy wait run 123456" in said
    assert ask("gh run view 123456 --log-failed", ["gh run view 123456 --log-failed"] * 9)[0] == 0


@pytest.mark.parametrize("cmd", [
    "gh pr view 3696 --json title,body",                      # reads the text, not the state
    LOOK.replace("3696", "3700"),                             # another pull request
    "git push && " + LOOK,                                    # does something else as well
    "gh pr merge 3696 --auto",
    "canopy wait pr 3696 -R o/r --seconds 0",
])
def test_what_is_not_the_same_check_is_never_refused(ask, cmd):
    assert ask(cmd, [LOOK] * 9)[0] == 0


def test_different_pull_requests_are_counted_apart(ask):
    assert ask(LOOK, [LOOK.replace("3696", str(n)) for n in range(1, 20)])[0] == 0


def test_no_transcript_lets_it_through(monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({
        "tool_name": "Bash", "tool_input": {"command": LOOK}, "transcript_path": "/nowhere.jsonl"})))
    assert g.main() == 0
