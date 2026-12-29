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
        pr = {"state": "OPEN", "isDraft": False, "isInMergeQueue": False, "headRefOid": "aaa", **prs[number]}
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


@pytest.mark.parametrize("message", [
    "PR #7 is waiting on you.",
    "PR 7 awaits your approval.",
    "PR 7 is ready. Approve it and I'll merge.",
    "Approve it and I'll merge.",
    "Tell me when to merge.",
    "PR 7 is ready: https://github.com/o/r/pull/7. All checks pass. Shall I go ahead?",
    "**PR #7** is open. It changes the colours. It waits for your OK.",
    "I left PR 7 unmerged, as you asked.",
    "PR 7 is ready for you to review.",
    "https://github.com/o/r/pull/7\n\nSay yes or no.",
    "I'll merge PR 7 once you've confirmed the wording.",
    "PR 7 is open and needs a yes from you.",
    "I need you to approve PR 7.",
    "PR 7 is blocked on you.",
    "Shall I go ahead? The change is in PR 7.",
    # Said about somebody else's word, which the person here can read as well.
    "PR 7 waits for the owner's approval.",
])
def test_a_person_plainly_told_is_not_told_again(stop, message):
    stop.prs["7"] = {}
    _present(stop)
    assert stop(CREATED, last_assistant_message=message) is None


@pytest.mark.parametrize("unrelated", [
    "Once you have given me access to the drive I can finish.",
    "I will send the summary after you confirm the address.",
    "The form now says answer yes or no.",
    "The form now says: answer yes or no.",
    "Shall I go ahead with the newsletter?",
    "Should I publish the newsletter?",
    "I need your approval of the budget.",
    "The newsletter is drafted. It waits for your OK.",
    "I'm waiting on you for the list of names.",
    "PR 5 waits for your OK.",
    "I merged the base branch in after you said yes.",
    "The card is up to date.",
    "Say yes and I'll send the newsletter.",
    "Let me know when to send the summary.",
    "I'll release the list after you confirm the names.",
])
def test_an_unrelated_sentence_does_not_excuse_a_forgotten_pr(stop, unrelated):
    stop.prs["7"] = {}
    _present(stop)
    for message in (unrelated, f"I opened PR 7. {unrelated}", f"{unrelated} I opened https://github.com/o/r/pull/7."):
        assert stop(CREATED, last_assistant_message=message)["decision"] == "block", message
        g.os.unlink(g._seen_path(SID))


def test_each_pr_needs_its_own_word(stop):
    stop.prs.update({"7": {}, "8": {}})
    _present(stop)
    both = CREATED + _call("gh pr create -f", "https://github.com/o/r/pull/8", "t2")
    held = stop(both, last_assistant_message="PR 7 is open. PR 8 is ready. Shall I merge it?")
    assert "o/r#7" in held["reason"] and "o/r#8" not in held["reason"]
    g.os.unlink(g._seen_path(SID))
    assert stop(both, last_assistant_message="I'm leaving #7 and #8 open on purpose.") is None
    assert stop(both, last_assistant_message="PRs 7 and 8 are ready. Shall I merge them?") is None


def test_a_pr_that_passed_is_not_asked_about_again_until_it_changes(stop):
    stop.prs["7"] = {"headRefOid": "aaa"}
    _present(stop)
    assert stop(CREATED, last_assistant_message="PR 7 is ready. Shall I merge it?") is None
    assert stop(CREATED, last_assistant_message="The newsletter has 40 readers.") is None
    stop.prs["7"]["headRefOid"] = "bbb"
    assert stop(CREATED, last_assistant_message="Done.")["decision"] == "block"
    assert stop(CREATED, last_assistant_message="Done.") is None


@pytest.mark.parametrize("message, accepted", [
    ("PR 7 waits for the owner's decision.", True),
    ("PR 7 is left open on purpose: the board card asks for a yes.", True),
    ("PR 7 stays open until Robin approves it.", True),
    ("PR 7 is on hold. The ask is on card T-12.", True),
    ("PR 7 needs a person's yes; it is on the board task.", True),
    ("PR 7 is open. The card is up to date.", False),
    ("PR 7 waits for CI. The card is up to date.", False),
    ("PR 7 waits for the checks' result.", False),
    ("PR 7 stays open until the merge queue merges it.", False),
    ("PR 7 is open. The budget waits for the owner's decision.", False),
    ("Shall I merge PR 7?", False),
    ("PR 7 is open.", False),
])
def test_with_nobody_there_a_report_must_name_who_or_what_carries_it(stop, message, accepted):
    stop.prs["7"] = {}
    _present(stop, False)
    assert (stop(CREATED, last_assistant_message=message) is None) is accepted
