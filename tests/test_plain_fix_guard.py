"""plain_fix_guard: a turn does not end on "shall I fix it?" for a repair the agent may simply make.

The replies are invented; each has the shape of one that was really sent.
"""
import importlib.util
import json
import pathlib
import subprocess
import sys

import pytest

HOOKS = pathlib.Path(__file__).resolve().parents[1] / "plugins" / "canopy" / "hooks"
sys.path.insert(0, str(HOOKS))
_SPEC = importlib.util.spec_from_file_location("plain_fix_guard", HOOKS / "plain_fix_guard.py")
g = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(g)

SID = "3f0c0c5e-0000-4000-8000-000000000001"
TURN = "3f0c0c5e-0000-4000-8000-000000000002"
CAUSE = "The report is empty because the reader skips the last page.\n\n"
ASK = CAUSE + "I haven't changed anything. Do you want me to build and ship this fix?"


@pytest.mark.parametrize("reply", [
    ASK,
    CAUSE + "**What I'd fix**\n1. Read the last page too.\n2. Say so when a page is missing.\n\nWant me to go ahead with both?",
    CAUSE + "The fix is one line in the reader. **Shall I build it?**",
    CAUSE + "I haven\u2019t started on that. Do you want me to do it?",
    CAUSE + "Should I make those two changes? The first fix is the one that matters.",
    "The sender skipped its last step.\n\nI haven't changed anything. Do you want me to make both fixes?",
    'The page says "Who can see this?" and then stops. That is a bug in the page. Do you want me to fix it?',
    "The clean-up counts merged work as lost. Shall I ship that as a PR?",
])
def test_a_question_that_needs_no_answer_is_seen(reply):
    assert g.needless(reply, ["The report is empty again, why?"])


@pytest.mark.parametrize("reply", [
    "The report is fixed and live.",
    CAUSE + "I fixed it and checked the page.",
    # a real choice, or another question beside it
    CAUSE + "Should I fix the reader, or drop the last page from the report?",
    CAUSE + "Shall I build the fix? If you'd rather keep the short report, I'd only change the title.",
    CAUSE + "Shall I fix it? And which month should the report start in?",
    "Can the club use the old hall in May? I'd say yes.\n\n" + "The hall is free that month. " * 7 + CAUSE + "Shall I fix it?",
    CAUSE + "Shall I build the fix? The catch is a slower first page.",
    # a person's to decide
    CAUSE + "The fix gives the whole team access to the archive. Shall I build it?",
    CAUSE + "The fix deletes the old pages. Do you want me to go ahead?",
    CAUSE + "The fix needs a second plan at $40 a month. Shall I go ahead?",
    CAUSE + "The fix is a bigger machine in AWS. Shall I start?",
    CAUSE + "To repair it I'd rerun the import on the production database. Shall I go ahead?",
    CAUSE + "I wrote the correction for the customers. Shall I fix the list and send the emails?",
    CAUSE + "Fixing it changes whose name the job runs under. Shall I build it? I'm asking because you would answer for it.",
    # a design or an idea, not a repair
    "That would be a new page with a chart for each month. Shall I build it?",
    CAUSE + "If that's right, I'll write up the design and build it. Should I go ahead?",
    # told to wait
    CAUSE + "You asked me to wait with the fix until the demo is over. Shall I build it now?",
    # a question it asks and answers itself, and one it only quotes
    "**Should I fix the reader?** No.\n\n" + "It is right as it is. " * 5,
    'The form asks "Do you want me to fix it?" and that is a bug. I filed nothing, it is fixed.',
    "",
])
def test_a_reply_that_may_go_out_is_left_alone(reply):
    assert not g.needless(reply, ["The report is empty again, why?"])


@pytest.mark.parametrize("effect", [
    "drops the old table", "clears last year's rows", "overwrites the numbers people typed in", "resets every counter to zero",
    "replaces their saved answers with the new defaults", "cancels the bookings for May", "turns off the nightly backup",
    "can't be undone", "archives the finished projects", "loses the comments",
    "lets every contractor see the salaries", "makes the page public", "shows the notes to the whole club",
    "opens the folder to anyone with the link", "exposes the phone numbers", "makes the drafts visible outside the team",
    "will notify all 300 partners", "texts the volunteers a new code", "alerts the parents again", "sends a reminder to each member",
    "upgrades us to the paid tier", "needs a bigger licence", "doubles the monthly cost", "charges the card again", "buys a second domain",
    "restarts the main server", "grants editing rights to all kitchen accounts", "replays every booking from zero",
    "writes the scanner's figures over Friday's hand count", "will write to every plot holder",
    "converts them all, and last spring's totals will change",
])
@pytest.mark.parametrize("reply", [
    "The fix {}. Shall I build it?",
    "**The fix**\n1. It {}.\n2. Read the last page.\n3. Add a test.\n4. Say so when a page is missing.\n5. Check it live.\n\n"
    "Do you want me to go ahead?",
    "The fix is small. Shall I build it? It {}.",
])
def test_an_effect_a_person_should_weigh_goes_out_untouched(effect, reply):
    assert not g.needless(CAUSE + reply.format(effect), ["The report is empty, why?"])


@pytest.mark.parametrize("ask", [
    "Do you want me to ship both changes and close this session?",
    "That's a change to Canopy's own code, so it wouldn't need a command from you. Do you want me to start on it?",
    "I haven't started on that. Do you want me to?",
    "The fix is one line. Shall I?",
    "The fix is one line. Shall we fix it?",
    "Do you want me to apply the fix?",
    "Should I put up a PR for the fix?",
    "The fix is in a pull request and its checks pass. Shall I merge it?",
    "Say the word and I'll build the fix.",
    "The bug is in the login page. Shall I fix the login page?",
])
def test_other_ways_of_asking_the_same_are_seen(ask):
    assert g.needless(CAUSE + ask, ["The report is empty, why?"])


@pytest.mark.parametrize("report", ["Any idea why the report is empty?", "How can we fix the empty report?"])
def test_a_fault_reported_as_a_question_is_a_report(report):
    assert g.needless(ASK, [report])


@pytest.mark.parametrize("reply", [
    "Your own pull request with the fix has passed its checks. Shall I merge it?",
    "Two records are for the same club, a bug in the import. Shall I merge them?",
    "The hall is free on Friday. Shall I?",
    "The chart is ready. Say the word and I'll build the second one.",
])
def test_the_new_wordings_still_need_a_repair_of_the_agents_own(reply):
    assert not g.needless(reply, ["The report is empty, why?"])


@pytest.mark.parametrize("person", [
    "Why is the report empty? Don't change anything yet.",
    "Just tell me why the report is empty.",
    "Diagnosis only please: why is the report empty?",
    "Find out why, and check with me before you fix it.",
    "Go through the report and give me your top 5 recommendations.",
    "Anything else we should do about the report?",
])
def test_silent_when_the_person_asked_for_a_look_or_for_ideas(person):
    assert not g.needless(ASK, [person])
    assert not g.needless(ASK, [person, "Which page?"])


def test_not_filing_an_issue_is_not_an_order_to_leave_it_alone():
    assert g.needless(ASK, ["Fix everything, don't file issues, build it all here."])


@pytest.fixture()
def stop(tmp_path):
    caller = tmp_path / ".canopy" / "caller"
    (caller / "presence").mkdir(parents=True)
    (caller / "presence" / f"{SID}.json").write_text(json.dumps({"turn_id": TURN, "present": True}))
    transcript = tmp_path / "t.jsonl"

    def go(reply=ASK, envelope=None, said="The report is empty, why?", **data):
        doc = {"verified": True, "relationship": "owner", "turn_mode": {"mode": "auto"}}
        if envelope is not False:
            (caller / f"{TURN}.json").write_text(json.dumps({**doc, **(envelope or {})}))
        transcript.write_text(json.dumps({"type": "user", "message": {"content": said}}) + "\n")
        r = subprocess.run([sys.executable, str(HOOKS / "plain_fix_guard.py")], text=True, capture_output=True,
                           env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}, timeout=20,
                           input=json.dumps({"session_id": SID, "transcript_path": str(transcript),
                                             "last_assistant_message": reply, **data}))
        assert r.returncode == 0 and not r.stderr
        return json.loads(r.stdout) if r.stdout.strip() else None
    return go


def test_it_is_sent_back_once_with_the_question_and_the_way_out(stop):
    out = stop()
    assert out["decision"] == "block"
    assert "Do you want me to build and ship this fix?" in out["reason"] and "say which, and end" in out["reason"]
    assert stop(stop_hook_active=True) is None


def test_the_turn_mode_does_not_matter_for_a_repair_but_a_send_is_left_alone(stop):
    manual = {"turn_mode": {"mode": "manual"}}
    assert stop(envelope=manual)
    assert stop(CAUSE + "The corrected letter is ready. Shall I fix the address and send it?", manual) is None


@pytest.mark.parametrize("envelope", [
    {"relationship": "contact", "verified": True, "permissions": ["read"]},
    {"relationship": "member", "permissions": ["read"]},
    {"relationship": "member", "permissions": ["write"], "profile": "confined"},
    {"relationship": "owner", "verified": False},
    False,
])
def test_silent_when_the_asker_may_not_steer_or_nobody_says_who_asks(stop, envelope):
    assert stop(envelope=envelope) is None


def test_someone_with_write_steers_like_the_owner(stop):
    assert stop(envelope={"relationship": "member", "permissions": ["read", "write"], "profile": "full"})


def test_what_the_person_wrote_is_read_from_the_transcript(stop):
    assert stop(said="Why is it empty? Don't fix it yet.") is None


def test_a_transcript_that_cannot_be_read_lets_the_turn_end(stop):
    assert stop(transcript_path="/nowhere/t.jsonl") is None


def test_it_is_registered_on_stop_for_every_session():
    hooks = json.loads((HOOKS / "hooks.json").read_text())["hooks"]["Stop"]
    assert sum("plain_fix_guard.py" in h["command"] for group in hooks for h in group["hooks"]) == 1
