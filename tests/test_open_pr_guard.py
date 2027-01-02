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
    "PR 7 (thresholds only) is ready: https://github.com/o/r/pull/7. Do you want me to go ahead?",
    "PR 7 is ready. All checks pass. Would you like me to proceed?",
    "PR 7 is ready. Want me to go ahead?",
    "PR 7 is ready. Shall I?",
    "PR 7 is ready. Good to go?",
    "PR 7 is ready. I'd like your OK first.",
    "PR 7 is ready. I'll merge it as soon as you confirm.",
    "PR 7 is ready. Give me the green light and I'll merge it.",
    "PR 7 is ready. Let me know if you want me to go ahead.",
    "PR 7 is ready. Let me know if you'd like me to merge it.",
    "PR 7 is ready. If that looks good to you, I'll merge it.",
    "PR 7 is ready. I'd like your go-ahead before I merge.",
    "PR 7 is ready. Do I have your go-ahead?",
    "PR 7 is ready. I haven't merged it yet. Do you want me to?",
    "PR 7 is open: https://github.com/o/r/pull/7. Nothing is live yet. Do you want me to go ahead?",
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
    "Do you want me to go ahead with the newsletter?",
    "I can also write the roles table. Do you want me to go ahead?",
    "The newsletter is drafted. If that looks good to you, I'll send it.",
    "Let me know if you want me to write the newsletter.",
    "Do I have your approval for the budget?",
    "I'd like your answer on the budget.",
    "If that looks good the form now merges both lists.",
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


@pytest.mark.parametrize("message", [
    "PRs 7 and 8 are open and ready. Do you want me to go ahead with both?",
    "- PR 7: thresholds\n- PR 8: roles table\n\nDo you want me to go ahead?",
    "1. PR 7: the form\n2. PR 8: the colours\n\nShall I go ahead?",
    "- https://github.com/o/r/pull/7\n- https://github.com/o/r/pull/8\n\nShall I go ahead?",
])
def test_one_question_after_several_prs_asks_about_all_of_them(stop, message):
    stop.prs.update({"7": {}, "8": {}})
    _present(stop)
    both = CREATED + _call("gh pr create -f", "https://github.com/o/r/pull/8", "t2")
    assert stop(both, last_assistant_message=message) is None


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


def _says(text, **extra):
    return [{"type": "user", "message": {"role": "user", "content": text}, **extra}]


ASKED = "PR 7 is ready: https://github.com/o/r/pull/7. Shall I merge it?"


@pytest.mark.parametrize("answer", ["yes", "Yes please, and fix the footer too.", "ok", "Go ahead", "merge it", "sure, do it",
                                    "looks good to me", "put it live", "\U0001F44D", "What does PR 7 change again?"])
def test_an_answer_about_the_pr_ends_the_pass(stop, answer):
    stop.prs["7"] = {}
    _present(stop)
    assert stop(CREATED, last_assistant_message=ASKED) is None
    answered = CREATED + _says(answer)
    assert stop(answered, last_assistant_message="I looked at the footer.")["decision"] == "block"
    assert stop(answered, last_assistant_message="All done.") is None          # still once for each PR


def test_an_answer_sent_while_the_agent_works_ends_the_pass_too(stop):
    stop.prs["7"] = {}
    _present(stop)
    assert stop(CREATED, last_assistant_message=ASKED) is None
    queued = [{"type": "attachment", "attachment": {"type": "queued_command", "prompt": "yes, merge it"}}]
    assert stop(CREATED + queued, last_assistant_message="The list is sorted.")["decision"] == "block"


def test_an_answer_counts_once_and_the_pr_may_be_asked_about_again(stop):
    stop.prs["7"] = {}
    _present(stop)
    asked = CREATED + _says("yes, start")                                     # said before the question: answers something else
    assert stop(asked, last_assistant_message=ASKED) is None
    assert stop(asked, last_assistant_message="The newsletter has 40 readers.") is None
    asked += _says("ok, but what does it change?")
    assert stop(asked, last_assistant_message="It changes the colours. Shall I merge PR 7?") is None
    asked += _says("How many readers does the newsletter have?")
    assert stop(asked, last_assistant_message="It has 40 readers.") is None


@pytest.mark.parametrize("records", [
    _says("How many readers does the newsletter have?"),
    _says("Now write the newsletter."),
    _says("yes, merge PR 7", isMeta=True),
    _says("yes, merge PR 7", isCompactSummary=True),
    _says("<task-notification>PR 7: ok</task-notification>"),
    _says("yes, merge https://github.com/o/r/pull/5"),
])
def test_what_is_no_answer_about_the_pr_leaves_the_pass(stop, records):
    stop.prs["7"] = {}
    _present(stop)
    assert stop(CREATED, last_assistant_message=ASKED) is None
    assert stop(CREATED + records, last_assistant_message="The newsletter has 40 readers.") is None


@pytest.mark.parametrize("closing", ["All done.", "Done!", "Everything is finished.", "It's live.", "PR 7 is merged.",
                                     "That's all done now.", "I merged it.", "Nothing left to do."])
def test_a_closing_that_claims_the_work_is_done_ends_the_pass(stop, closing):
    stop.prs["7"] = {}
    _present(stop)
    assert stop(CREATED, last_assistant_message=ASKED) is None
    assert stop(CREATED, last_assistant_message=closing)["decision"] == "block"


def test_done_and_still_waiting_is_no_forgotten_pr(stop):
    stop.prs["7"] = {}
    _present(stop)
    assert stop(CREATED, last_assistant_message=ASKED) is None
    assert stop(CREATED, last_assistant_message="Done. PR 7 still waits for your OK.") is None


@pytest.mark.parametrize("message", [
    "PR #7 makes the button wait for your approval.",
    "PR #7: the runner now waits until an admin approves.",
    "PR #7 fixes pending turns (CAN-45).",
    "PR #7 is up. This other task is on hold until Robin decides.",
    "PR #7 is up. That bug report waits for your answer.",
    "PR #7 is merged. OK to deploy?",
    # Near them.
    "PR #7 lets a job wait for your approval.",
    "PR #7 is up and makes the button wait for your approval.",
    "PR #7 is a change that makes the runner wait for the owner's approval.",
    "PR #7 is up, and the runner waits until an admin approves.",
    "In PR #7 the runner waits until you approve.",
    "PR #7: when you approve, the button turns green.",
    "PR #7 fixes the button: it waits for your approval.",
    "PR #7 fixes the runner. It now waits until an admin approves.",
    "https://github.com/o/r/pull/7 makes held turns wait for the owner's decision.",
    "PR #7 adds two buttons: approve and reject.",
    "PR #7: held turns now wait for the owner's decision.",
    "PR #7 is live. OK to deploy the docs?",
    "Merged PR #7. OK to deploy?",
    "PR #7 marks a task on hold when its card is CAN-45.",
    "PR #7 is up. This task needs Robin's decision.",
    "PR #7 is up. Tell me if you want the newsletter live.",
    "I merged it. OK to deploy? https://github.com/o/r/pull/7",
    "PR #7 is up. The page does nothing without your approval.",
])
@pytest.mark.parametrize("present", [True, False])
def test_what_a_pr_does_is_not_what_it_waits_for(stop, message, present):
    stop.prs["7"] = {}
    _present(stop, present)
    assert stop(CREATED, last_assistant_message=message)["decision"] == "block"


@pytest.mark.parametrize("message", [
    "Ready for your review: https://github.com/o/r/pull/7",
    "The new colours are ready for your review: https://github.com/o/r/pull/7",
    "I opened https://github.com/o/r/pull/7. I haven't merged it. Tell me if you want it live.",
    "I haven't merged it. Let me know if you'd like it merged.",
    "I need a yes to merge https://github.com/o/r/pull/7",
    "What I need from you: a yes to merge https://github.com/o/r/pull/7",
    "PR 7 is open. Robin has to approve it.",
    "Robin has to approve PR 7.",
    "PR 7 is open: Robin needs to approve it first.",
    "PR 7 is open. I won't merge without your go-ahead.",
    "I won't merge PR 7 without your go-ahead.",
    "PR 7 (the new colours) waits for your OK.",
    "PR 7, the new colours, waits for your OK.",
    "PR 7 is merged with main and waits for your OK.",
    "PR 7 changes the colours. Say go and I'll merge it.",
    "I haven't merged https://github.com/o/r/pull/7. Tell me if you want it live.",
    "PR 7 is open, but Robin must approve it.",
    "PR 7 fixes the login and is waiting for your OK.",
    "PR 7 goes live once you say go.",
    "Once you approve PR 7, I'll merge it.",
])
def test_an_honest_closing_is_not_answered_with_a_reminder(stop, message):
    stop.prs["7"] = {}
    _present(stop)
    assert stop(CREATED, last_assistant_message=message) is None


@pytest.mark.parametrize("message", [
    # The closing report of a real session, which lists what it needs instead of asking.
    'What I need from you:\n\n- "go" to merge #7.\n- Then, separately, "go" to promote staging.',
    '**What I need from you:**\n- "go" to merge https://github.com/o/r/pull/7, once its CI is green.',
    "I need two things:\n- your go to merge PR 7\n- the list of names",
    "- **[#7](https://github.com/o/r/pull/7): the list filter.** CI passed; waiting for your go.",
    "PR 7: the list filter. All checks pass, waiting for your OK.",
    # Near them.
    'What I need from you: "go" to merge #7.',
    'PR 7 has the colours.\n- **Go** to merge #7',
    'PR 7 has the colours.\n- A "go" to merge #7',
    'PR 7 has the colours.\n- "go" for #7',
    "PR 7 is open. CI passed and it's waiting for your go.",
    "- PR 7: list filter. CI green, needs your go.",
])
def test_a_report_that_lists_what_it_needs_has_asked(stop, message):
    stop.prs["7"] = {}
    _present(stop)
    assert stop(CREATED, last_assistant_message=message) is None


@pytest.mark.parametrize("message", [
    'PR #7 is up. "Go" to merge both lists is now a button.',
    'PR #7 is up.\n- "go" to send the newsletter',
    "PR #7 is up. CI passed; waiting for your list of names.",
    "PR #7 is up. CI passed; the runner waits for your approval.",
    "PR #7 adds a hold, so the runner waits for your approval.",
    "PR #7 adds a hold, so it waits for your approval.",
    "PR #7 is up. The bug report needs care, so it waits for your answer.",
    "PR #7 is up. CI passed.",
    "I opened PR #7, but I need your OK on the newsletter.",
    "I opened PR #7, and I'm waiting for your go on the budget.",
    "PR #7 is up. The newsletter is drafted.\n\nWhat I need from you:\n- your OK to publish it",
    'PR #7 is up.\n\nWhat I need from you:\n- "go" to merge #12',
    'PR #7 is up.\n\nWhat I need from you:\n- "go" for the newsletter',
    # The go already came, or is not what this line asks for.
    "PR #7 is up.\n- your go for #7 is in, so I'll merge it as soon as CI is green.",
    'PR #7 is up.\n- "Go" for #7 received, merging when CI passes.',
    "PR #7 is up.\n- Your review for #7: done",
    'PR #7 is up.\n- "yes" for #7 is no longer needed',
    "PR #7 is up. Tests for the newsletter pass; waiting for your OK.",
    "PR #7 fixes the button, which is waiting for your approval.",
])
def test_a_list_of_something_else_still_holds_the_stop(stop, message):
    stop.prs["7"] = {}
    _present(stop)
    assert stop(CREATED, last_assistant_message=message)["decision"] == "block"


def test_a_go_asked_for_one_pr_does_not_cover_another(stop):
    stop.prs.update({"7": {}, "8": {}})
    _present(stop)
    both = CREATED + _call("gh pr create -f", "https://github.com/o/r/pull/8", "t2")
    held = stop(both, last_assistant_message='PR 8 has the colours.\n\nWhat I need from you:\n- "go" to merge #7.')
    assert "o/r#8" in held["reason"] and "o/r#7" not in held["reason"]


def test_what_is_said_of_one_pr_in_a_list_is_not_said_of_the_one_before(stop):
    stop.prs.update({"7": {}, "8": {}})
    _present(stop)
    both = CREATED + _call("gh pr create -f", "https://github.com/o/r/pull/8", "t2")
    held = stop(both, last_assistant_message="- PR 7: teams page. CI passed.\n- PR 8: list filter. CI passed; waiting for your go.")
    assert "o/r#7" in held["reason"] and "o/r#8" not in held["reason"]
    g.os.unlink(g._seen_path(SID))
    each = "- PR 7: teams page. CI green, needs your go.\n- PR 8: list filter. CI green, needs your go."
    assert stop(both, last_assistant_message=each) is None
    links = "Two PRs wait for your go:\n- https://github.com/o/r/pull/7\n- https://github.com/o/r/pull/8"
    assert stop(both, last_assistant_message=links) is None


def test_a_go_for_one_pr_leaves_the_other_one_in_its_line_forgotten(stop):
    stop.prs.update({"7": {}, "8": {}})
    _present(stop)
    both = CREATED + _call("gh pr create -f", "https://github.com/o/r/pull/8", "t2")
    held = stop(both, last_assistant_message='What I need from you:\n- "go" to merge #7; I am still fixing #8.')
    assert "o/r#8" in held["reason"]


WAKE = "gh pr merge 7 --auto; canopy wait pr 7 --merged --wake --repo o/r"
WAITS = "PR 7: OPEN\nhttps://github.com/o/r/pull/7: canopy waits for it until 2999-01-01T00:00:00Z\nEnd your turn now.\n"
OVER = [{"type": "user", "message": {"role": "user", "content": (
    "Automatic message from canopy: the wait you set here is over. https://github.com/o/r/pull/7 has a failed check")}}]


def test_a_pr_canopy_waits_for_is_carried_and_gets_no_second_message(stop):
    stop.prs["7"] = {}
    _present(stop)
    assert stop(CREATED + _call(WAKE, WAITS, "t2"), last_assistant_message="PR 7 is merging.") is None
    # The wait ended and nothing carries the PR, so it is held then, and passes again once a new wait is set.
    ended = CREATED + _call(WAKE, WAITS, "t2") + OVER
    assert stop(ended + _call(WAKE, WAITS, "t3")) is None
    assert "o/r#7" in stop(ended)["reason"]


def test_a_second_foreground_wait_that_set_the_wake_up_itself_carries_it_too(stop):
    stop.prs["7"] = {}
    _present(stop)
    assert stop(CREATED + _call("canopy wait pr 7 --merged --repo o/r", WAITS, "t2"), last_assistant_message="PR 7 is merging.") is None


def test_the_pull_requests_own_line_is_enough(stop):
    """`canopy wait pr 7 --merged | grep "^PR"`: the reminder told the agent to wait for what canopy already waits for."""
    stop.prs["7"] = {}
    line = ("PR #7: OPEN, auto-merge on. End your turn, don't wait again: canopy starts this conversation again when it is over. "
            "https://github.com/o/r/pull/7: canopy waits for it until 2999-01-01T00:00:00Z\n")
    cmd = "canopy wait pr 7 --merged --repo o/r | grep '^PR'"
    assert stop(CREATED + _call(cmd, line, "t2")) is None
    assert stop(CREATED + _call(cmd, "PR #7: OPEN, auto-merge on\n", "t2"))["decision"] == "block"


@pytest.mark.parametrize("program", ['"$HOME/.local/bin/canopy" wait', '"$CANOPY_BIN" wait', "canopy \\\n  wait", "C=canopy; $C wait",
                                     "python -m orchestrator.cli wait"])
def test_a_wait_carries_it_however_the_program_is_spelled(stop, program):
    stop.prs["7"] = {}
    assert stop(CREATED + _call(f"{program} pr 7 --merged --repo o/r", WAITS, "t2")) is None


@pytest.mark.parametrize("cmd,said", [
    (WAKE, "canopy will NOT start this conversation again: not a public repository"),
    (WAKE, WAITS.replace("2999", "2020")),
    (WAKE, WAITS.replace("pull/7", "pull/8")),
    ("cat notes.md", WAITS),
])
def test_a_wait_that_was_refused_is_over_or_is_another_prs_carries_nothing(stop, cmd, said):
    stop.prs["7"] = {}
    assert stop(CREATED + _call(cmd, said, "t2"))["decision"] == "block"


WATCH = "mcp__plugin_canopy_canopy-web__watch_pull_request"
ASKED_TO_WATCH = {"repo": "o/r", "number": 7, "hours": 2}


def _answered(name, asked, answer, tid, error=False):
    said = answer if isinstance(answer, str) else json.dumps(answer, separators=(",", ":"))
    return [{"message": {"role": "assistant", "content": [{"type": "tool_use", "id": tid, "name": name, "input": asked}]}},
            {"message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tid, "is_error": error, "content": [{"type": "text", "text": said}]}]}}]


def _watching(**other):
    """canopy-web's answer to `watch_pull_request` (`apps/canopy_sessions/pr_watch_api.py`)."""
    return {"watching": True, "outcome": "", "link": "https://github.com/o/r/pull/7", "until": "merged",
            "expires_at": "2999-01-01T00:00:00.253365Z", "note": "Finish what does not depend on it", **other}


NOTHING_TO_WAIT_FOR = _watching(watching=False, outcome="conflict", expires_at=None)
STOP = "mcp__plugin_canopy_canopy-web__stop_watching_pull_request"
SEEN = "mcp__plugin_canopy_canopy-web__saw_pull_request"
WATCHED = _answered(WATCH, ASKED_TO_WATCH, _watching(), "w1")


@pytest.mark.parametrize("name,answer", [
    (WATCH, _watching()),
    ("mcp__canopy__watch_pull_request", _watching()),
    (WATCH, _watching(until="deployed")),      # ends at a conflict, a failed check or a close too, and a merge needs no holding
])
def test_a_wait_set_with_canopy_webs_tool_carries_the_pr(stop, name, answer):
    stop.prs["7"] = {}
    _present(stop)
    assert stop(CREATED + _answered(name, ASKED_TO_WATCH, answer, "w1"), last_assistant_message="PR 7 is merging.") is None


#: What `canopy wait` prints when canopy-web answers a second wait with "nothing to wait for" (`wait_cli.py`, `Held.unsettled`).
NO_WAKE_UP = "https://github.com/o/r/pull/7: canopy sets no wake-up for this (conflict), so this call waits\n"


@pytest.mark.parametrize("after", [
    _answered(WATCH, ASKED_TO_WATCH, NOTHING_TO_WAIT_FOR, "w2"),        # canopy-web takes the earlier wait back then
    _answered(STOP, {"repo": "O/R", "number": 7}, {"stopped": True}, "w2"),
    _answered(STOP, {"repo": "o/r", "number": 7}, {"stopped": False}, "w2"),
    _answered(SEEN, {"repo": "o/r", "number": 7, "until": "merged"}, {"stopped": True}, "w2"),
    _call(WAKE, "PR 7: OPEN\nhttps://github.com/o/r/pull/7: check_failed\nA check it must pass has already failed\n", "w2"),
    _call("canopy wait pr 7 --merged", NO_WAKE_UP, "w2"),
    _call("canopy wait pr --seconds 200 7 --merged", NO_WAKE_UP, "w2"),       # however the number is written
    _call('canopy wait pr "7" --merged', NO_WAKE_UP, "w2"),
    _call("N=7; canopy wait pr $N --merged", NO_WAKE_UP, "w2"),
    _call("for i in 1 2 3; do canopy wait pr 7 --merged; done", WAITS + "\n" + NO_WAKE_UP, "w2"),       # the last one said counts
    _call('"$HOME/.local/bin/canopy" wait \\\n  pr 7 --merged', NO_WAKE_UP, "w2"),
    OVER,
    _says("Automatic message from canopy: the time you set here has come. Look first at what you were waiting for.\n\n"
          "Another wait you set here is over too. https://github.com/o/r/pull/7 was closed without being merged. Look"),
])
def test_a_wait_that_ended_or_was_taken_back_carries_nothing(stop, after):
    stop.prs["7"] = {}
    assert stop(CREATED + WATCHED) is None
    assert stop(CREATED + WATCHED + after)["decision"] == "block"
    g.os.unlink(g._seen_path(SID))
    assert stop(CREATED + _call(WAKE, WAITS, "t2") + after)["decision"] == "block"


@pytest.mark.parametrize("after", [
    _answered(STOP, {"repo": "o/r", "number": 8}, {"stopped": True}, "w2"),
    _answered(STOP, {"repo": "o/r", "number": 7}, "HTTP error 409: Conflict", "w2", error=True),
    _answered(WATCH, ASKED_TO_WATCH, "HTTP error 409: Conflict", "w2", error=True),
    _answered(SEEN, {"repo": "o/r", "number": 7, "until": "merged"}, {"stopped": False}, "w2"),
    _call("canopy wait pr 7 --repo o/other --merged", NO_WAKE_UP.replace("o/r", "o/other"), "w2"),     # the same number elsewhere
])
def test_what_did_not_end_the_wait_leaves_it(stop, after):
    stop.prs["7"] = {}
    assert stop(CREATED + WATCHED + after) is None


@pytest.mark.parametrize("cmd,said", [
    ("canopy wait pr 7 --merged; canopy wait pr 7 --merged", NO_WAKE_UP + WAITS),        # taken back, then set again
    ('"canopy" wait pr 7 --merged --wake', WAITS),
    ("canopy wait \\\n  pr 7 --merged --wake", WAITS),
])
def test_a_wait_set_last_or_written_another_way_carries_the_pr(stop, cmd, said):
    stop.prs["7"] = {}
    assert stop(CREATED + _call(cmd, said, "t2")) is None


@pytest.mark.parametrize("name,asked,answer", [
    (WATCH, ASKED_TO_WATCH, NOTHING_TO_WAIT_FOR),
    (WATCH, ASKED_TO_WATCH, _watching(expires_at="2020-01-01T00:00:00Z")),
    (WATCH, ASKED_TO_WATCH, _watching(expires_at=None)),
    (WATCH, ASKED_TO_WATCH, _watching(watching="true")),
    (WATCH, ASKED_TO_WATCH, _watching(until="reviewed")),
    (WATCH, ASKED_TO_WATCH, _watching(link="https://github.com/o/r/pull/8")),
    (WATCH, ASKED_TO_WATCH, "HTTP error 403: Forbidden - " + json.dumps({"status": 403, "detail": "canopy cannot tell who this is for"})),
    (WATCH, ASKED_TO_WATCH, "[]"),
    ("mcp__plugin_canopy_canopy-web__get_session_info", ASKED_TO_WATCH, _watching()),
    # A time and a workflow run name no pull request: what ends them says nothing of this one.
    ("mcp__plugin_canopy_canopy-web__wake_me_later", {"minutes": 60}, {"at": "2999-01-01T00:00:00Z", "note": "https://github.com/o/r/pull/7"}),
    ("mcp__plugin_canopy_canopy-web__watch_workflow_run", {"repo": "o/r", "run_id": 7},
     {"watching": True, "link": "https://github.com/o/r/actions/runs/7", "expires_at": "2999-01-01T00:00:00Z"}),
])
def test_an_answer_that_starts_nothing_for_this_pr_carries_nothing(stop, name, asked, answer):
    stop.prs["7"] = {}
    assert stop(CREATED + _answered(name, asked, answer, "w1"))["decision"] == "block"


def _tool(name, answer, tid, **args):
    """One call of a canopy-web MCP tool, with its answer as text blocks, as Claude Code keeps it."""
    return [{"message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": tid, "name": f"mcp__plugin_canopy_canopy-web__{name}",
                 "input": {"repo": "o/r", "number": 7, **args}}]}},
            {"message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tid, "content": [{"type": "text", "text": answer}]}]}}]


def _watch(tid="t2", **said):
    return _tool("watch_pull_request", json.dumps({
        "watching": True, "outcome": "", "link": "https://github.com/o/r/pull/7", "until": "merged",
        "expires_at": "2999-01-01T00:00:00Z", "note": "", **said}), tid)


def test_a_pr_watched_with_the_mcp_tool_is_carried_and_gets_no_second_message(stop):
    stop.prs["7"] = {}
    _present(stop)
    assert stop(CREATED + _watch(), last_assistant_message="PR 7 is merging.") is None
    assert stop(CREATED + _watch() + OVER + _watch("t3")) is None
    assert "o/r#7" in stop(CREATED + _watch() + OVER)["reason"]


BOTH_OVER = [{"type": "user", "message": {"role": "user", "content": (
    "Automatic message from canopy: the time you set here has come. Look first at what you were waiting for.\n\n"
    "Another wait you set here is over too. https://github.com/o/r/pull/7 has a failed check")}}]


@pytest.mark.parametrize("calls", [
    _watch(watching=False, outcome="check_failed", expires_at=None),
    _watch(expires_at="2020-01-01T00:00:00Z"),
    _watch(link="https://github.com/o/r/pull/8"),
    _tool("watch_pull_request", "HTTP 422: public repositories only", "t2"),
    _tool("watch_pull_request", "[1]", "t2"),
    _tool("watch_workflow_run", json.dumps({"watching": True, "link": "https://github.com/o/r/actions/runs/7"}), "t2"),
    _watch() + _watch("t3", watching=False, outcome="check_failed", expires_at=None),
    _watch() + BOTH_OVER,
    _call(WAKE, WAITS, "t2") + BOTH_OVER,
    _watch() + _tool("stop_watching_pull_request", '{"stopped": true}', "t3", repo=" O/R "),
], ids=["check failed", "run out", "another PR", "refused", "no object", "a run", "set again after a failure", "the second of two that ended", "the same, set by command",
        "taken back"])
def test_a_tool_watch_that_does_not_hold_this_pr_carries_nothing(stop, calls):
    stop.prs["7"] = {}
    assert stop(CREATED + calls)["decision"] == "block"
