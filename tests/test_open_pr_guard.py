"""open_pr_guard: a turn may not end with a PR it opened still open and nothing carrying it."""
import importlib.util
import io
import json
import subprocess
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1] / "plugins/canopy/hooks"
_SPEC = importlib.util.spec_from_file_location("open_pr_guard", HOOKS / "open_pr_guard.py")
g = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(g)

SID = "632136fd-ed49-4fb6-bcac-1df69e0c597f"
TURN = "b8489f84-bd40-4c33-bb0d-8868938d0c33"


def _call(cmd, output, tid="t1"):
    return [{"message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": cmd}}]}},
            {"message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tid, "content": output}]}}]


CREATED = _call("git push && gh pr create --title x --body-file b",
                "remote: ok\nhttps://github.com/o/r/pull/7\n")


@pytest.fixture()
def stop(tmp_path, monkeypatch, capsys):
    """Run one stop in a turn. `stop.prs` is what GitHub says about each PR number."""
    presence = tmp_path / "presence" / f"{SID}.json"
    presence.parent.mkdir()
    presence.write_text(json.dumps({"turn_id": TURN}))
    monkeypatch.setitem(g.current_turn.__globals__, "CALLER_ROOT", str(tmp_path))
    monkeypatch.delenv("CANOPY_TURN_ID", raising=False)
    monkeypatch.setattr(g.tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    prs = {}

    def run(cmd, **kw):
        number = cmd[-1].split("=")[1]
        if number not in prs:
            return subprocess.CompletedProcess(cmd, 1, "", "HTTP 401")
        pr = {"state": "OPEN", "isDraft": False, "isInMergeQueue": False, **prs[number]}
        return subprocess.CompletedProcess(
            cmd, 0, json.dumps({"data": {"repository": {"pullRequest": pr}}}), "")

    monkeypatch.setattr(g.subprocess, "run", run)

    def go(records, **extra):
        t = tmp_path / "t.jsonl"
        t.write_text("\n".join(json.dumps(r) for r in records))
        payload = {"session_id": SID, "transcript_path": str(t), **extra}
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
        assert g.main() == 0
        out = capsys.readouterr().out
        return json.loads(out) if out else None

    go.prs, go.presence = prs, presence
    return go


def test_an_open_pr_holds_the_stop_once_and_is_named(stop):
    stop.prs["7"] = {}
    assert stop(CREATED, stop_hook_active=True) is None
    out = stop(CREATED)
    assert out["decision"] == "block" and "o/r#7" in out["reason"]
    assert stop(CREATED) is None                  # a later turn in the same session
    stop.prs["8"] = {}
    second = stop(CREATED + _call("gh pr create -f", "https://github.com/o/r/pull/8", "t2"))
    assert "o/r#8" in second["reason"] and "o/r#7" not in second["reason"]


@pytest.mark.parametrize("state", [{"state": "MERGED"}, {"state": "CLOSED"}, {"isDraft": True},
                                   {"isInMergeQueue": True}])
def test_a_pr_that_is_settled_queued_or_a_draft_does_not_hold(stop, state):
    stop.prs["7"] = state
    assert stop(CREATED) is None


def test_only_prs_this_session_created_count(stop):
    stop.prs["7"] = {}
    assert stop(_call("gh pr view 7 --json url -q .url", "https://github.com/o/r/pull/7")) is None
    assert stop(_call("gh pr create -f", "see https://github.com/o/r/pull/7 for the old one")) is None


def test_silent_outside_a_turn_and_when_github_cannot_be_read(stop):
    assert stop(CREATED) is None                  # the fixture answers 401
    stop.prs["7"] = {}
    stop.presence.unlink()
    assert stop(CREATED) is None


def test_it_is_registered_on_stop_with_time_for_its_reads():
    hooks = json.loads((HOOKS / "hooks.json").read_text())["hooks"]["Stop"]
    entry = [h for group in hooks for h in group["hooks"] if "open_pr_guard.py" in h["command"]]
    assert len(entry) == 1 and entry[0]["timeout"] > g.GH_TIMEOUT * g.MAX_READ


def _present(stop, present=True):
    stop.presence.write_text(json.dumps({"turn_id": TURN, "present": present}))


@pytest.mark.parametrize("message", [
    "The update is ready: https://github.com/o/r/pull/7\n\nDo you want me to put it live?",
    "The snow looks better now. Do you want me to put it live on the games site?",
    "It passes. Should I merge PR 7, or do you want to try it first?",
    # A report that says it waits, and on whose word, asks just as plainly without a question mark.
    "The report is done. PR 7 stays open until you say go.",
    "Thresholds are in PR 7. Say go and I'll merge it.",
    "Everything passes. I need your go-ahead before I merge PR 7.",
    "It is ready in https://github.com/o/r/pull/7 and waits for your OK.",
    "I'm leaving PR 7 open on purpose: it changes who can see the page, so it is yours to approve.",
    "Tell me to merge and I will.",
    "Once you’ve approved it, I'll put it live.",
])
def test_a_person_just_asked_about_it_is_not_told_a_second_time(stop, message):
    stop.prs["7"] = {}
    _present(stop)
    assert stop(CREATED, last_assistant_message=message) is None


@pytest.mark.parametrize("message", [
    "I opened https://github.com/o/r/pull/7.",
    "I opened https://github.com/o/r/pull/7. Anything else you want to know?",
    "Did it work? Yes. The pull request is open and I left it there.",
    "PR 7 is open. It waits for CI.",
    "PR 7 is open until the checks pass.",
    "I went ahead and opened PR 7. Your approval of the plan is on the card.",
    "PR 7 is open. Tell me if you want the numbers by month.",
    "PR 7 is open, and I'm waiting for your list of names for the other task.",
    "",
])
def test_a_message_that_asks_nothing_about_it_still_holds_the_stop(stop, message):
    stop.prs["7"] = {}
    _present(stop)
    assert stop(CREATED, last_assistant_message=message)["decision"] == "block"


def test_a_question_nobody_is_there_to_answer_still_holds_the_stop(stop):
    stop.prs["7"] = {}
    _present(stop, False)
    assert stop(CREATED, last_assistant_message="Do you want me to merge it?")["decision"] == "block"


def test_an_answered_question_does_not_cover_a_later_stop(stop):
    stop.prs["7"] = {}
    _present(stop)
    assert stop(CREATED, last_assistant_message="Shall I put it live?") is None
    assert stop(CREATED, last_assistant_message="Done.")["decision"] == "block"
