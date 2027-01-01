"""hooks/reply_check.py: the cases are what people were really sent (names and numbers changed)."""
import importlib.util
import json
import os
import pathlib
import subprocess
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
HOOK = REPO / "plugins" / "canopy" / "hooks" / "reply_check.py"
spec = importlib.util.spec_from_file_location("reply_check", HOOK)
rc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rc)


@pytest.mark.parametrize("check, reply", [
    ("no_link", "To approve it, go to Settings → Topology → Fleets → RSA keys and compare the print."),
    ("no_link", "One step is yours.\n\n1. Press **Give waiting machines a copy**."),
    ("no_link", "See [the pull request](https://x.org/1).\n\nThen open Settings › Teams and add them."),
    ("on_disk", "The spec is done, about four pages. It's in my scratchpad for now; say the word and I'll publish it."),
    ("on_disk", "The comparison is in ~/scratch/vendor-comparison.html, and you can open it in a browser."),
    ("own_call", "Both are merged. **Shall I deploy them?**"),
    ("own_call", "The queue is slow. Want me to deploy once it merges?"),
    ("own_call", "It has no migrations, so nothing locks up. Shall I deploy it now?"),
    ("own_call", 'It is ready. Reply "deploy" and I\'ll check the page.'),
    ("own_call", "The pull request is green. Should I stay until it merges?"),
    ("own_call", "The tests pass. Let me know if you'd like me to deploy this now or tomorrow."),
    ("own_call", "The tests pass. Are you OK with me merging this and rolling it out?"),
    ("own_call", "Once it merges, come back and tell me to deploy and I'll take it from there."),
    ("on_disk", "The full spec is saved on this machine; I can put it on a private page."),
    ("on_disk", "The draft is in `/tmp/a/move-email.md` and hasn't been sent."),
    ("no_followup", "Ask me here in about a week, when the bill shows a few days at the new level."),
    ("no_followup", "I haven't scheduled this, so it needs you to ask."),
    ("no_followup", "If a queue test fails, I won't see it unless you message me here."),
    ("no_followup", "I haven't seen it work on a real capped laptop yet; that will happen the next time one hits its limit."),
    ("no_followup", "We'll know tomorrow morning, when the nightly run goes through."),
    ("unfiled", "The queue failure was an unrelated flaky desktop test."),
    ("unfiled", "One other test in the suite also fails, but my change didn't cause it."),
    ("unfiled", "A desktop test timed out. That has nothing to do with this change, so I re-queued it."),
    ("no_link", 'Open "Members" and then Settings → Topology → Fleets and compare the print with "Key".'),
    ("unfiled", "I merged #412. The queue failure was an unrelated flaky desktop test."),
    ("unfiled", "One docs test fails, and it was already on main."),
    ("own_start", "Two of them are used by the live site. Do you want me to fix these too? I haven't started. I'd say yes, as it's low risk."),
    ("own_start", "**What I'd do:** split it.\n\nI haven't started any of this. Should I go ahead with all three?"),
    ("own_start", "I recommend both: they are small.\n\n**Shall I build these five fixes as v1?**"),
    ("own_start", "I haven't changed anything. Would you like me to correct the two counts?"),
    ("wrong_host", "It is on your list: https://canopy.dimagi-ai.com/w/dimagi/tasks/DIM-1."),
])
def test_a_reply_that_leaves_them_stuck_is_caught(check, reply):
    assert check in rc.text_problems(reply)


@pytest.mark.parametrize("reply", [
    "Open [Settings → Credentials](https://canopy.example.org/x) and press **Save**.",
    "Approve it here: https://canopy.example.org/a/1. Then press Approve.",
    "It is fixed and live. Nothing is waiting on you.",
    "The queue failure was an unrelated flaky test ([#12](https://x.org/12)).",
    "I haven't seen it work on a real laptop yet, so I booked a check for Friday that will read the next one.",
    "The unrelated test that was failing is now fixed.",
    "A desktop test in the queue is flaky and unrelated. Hal is already on it.",
    "You asked me to hold the deploy until the demo is over. Is it over, and shall I deploy it now?",
    "Your own pull request has passed its checks. Do you want me to merge it for you?",
    "Two contact records are for the same person. Should I merge them, or keep both?",
    "Shall I build and deploy that?",
    "It changes the IAM role, so it needs your yes. Shall I deploy it?",
    "I'll merge and deploy it once the tests pass.",
    "The error came from a stale lock in the worktree. I removed it and the build works.",
    "Press Enter to send. Choose Friday if you want it before the meeting.",
    "I haven't seen it happen since the fix, and I read all 40 runs from last night.",
    "The red banner is unrelated to the failed login: the second was an expired password.",
    "The queue failed on an unrelated flaky test. I filed it as CON-9.",
    'I sent it "The queue failure was an unrelated flaky desktop test." and it was stopped.',
    "Tell me when that's done and I'll check it.",
    "It reads a token saved on the machine. The press agency chose A.",
    "Run this:\n```\ncat /tmp/a/notes.md\n```",
    "The migration locks the visits table for a minute, so people would wait. Shall I deploy now or tonight?",
    "It was stopped on this example: 'The \"queue failure\" was an unrelated flaky desktop test, not mine.' That is a quote.",
    "Fixed now: a chat test that failed on main.",
    "Do you want me to fix these too?",                                                  # says nothing of its own view
    "I'd say yes, but it opens access to the older threads. Do you want me to fix that?",
    "I haven't started. Should I fix the list, or would you rather drop the page?",
    "I recommend it. It costs about $40 a month. Shall I go ahead?",
    "You asked me to wait for the demo. I haven't started. Shall I go ahead now?",
    "I'd do the second. Should I email the partner and fix the sheet?",
    "The address is https://canopy.dimagi.com/w/dimagi/tasks/DIM-1.",
])
def test_an_ordinary_reply_passes(reply):
    assert rc.text_problems(reply) == {}


def _transcript(tmp_path):
    use = {"type": "tool_use", "id": "a", "name": "Bash", "input": {"command": "gh pr create -R dimagi-internal/canopy-web"}}
    res = {"type": "tool_result", "tool_use_id": "a", "content": "https://github.com/dimagi-internal/canopy-web/pull/9"}
    p = tmp_path / "t.jsonl"
    p.write_text("".join(json.dumps({"message": {"content": [b]}}) + "\n" for b in (use, res)))
    return str(p)


def _github(status, conclusion="success", merged="2026-01-01"):
    def api(path):
        if "/pulls/" in path:
            return {"state": "closed" if merged else "open", "merged_at": merged, "merge_commit_sha": "abc"}
        if "/runs" in path:
            return {"workflow_runs": [{"head_sha": "def", "conclusion": conclusion}]}
        return {"status": status}
    return api


def _ask(tmp_path, monkeypatch, reply, api, session="s"):
    monkeypatch.setattr(rc.tempfile, "gettempdir", lambda: str(tmp_path))
    return rc.problems({"last_assistant_message": reply, "transcript_path": _transcript(tmp_path), "session_id": session}, api)


def test_a_merged_change_no_deploy_carries_is_caught_once(tmp_path, monkeypatch):
    late = _github("behind")
    assert _ask(tmp_path, monkeypatch, "Merged, all done.", late) == {"not_live": "#9"}
    assert _ask(tmp_path, monkeypatch, "Merged, all done.", late) == {}


@pytest.mark.parametrize("reply, api", [
    ("Merged, all done.", _github("ahead")),                        # a deploy has it
    ("Merged, all done.", _github("ahead", conclusion=None)),       # one is running with it
    ("It isn't live yet; I'll deploy it once it merges.", _github("behind", merged=None)),
    ("It goes live with the 17:00 deploy.", _github("behind")),
    ("It will not be live until someone starts a deploy.", _github("behind")),
    ("Merged. It isn't live: Hal deploys it.", _github("behind")),  # said so
])
def test_a_change_that_is_live_or_said_not_to_be_passes(tmp_path, monkeypatch, reply, api):
    assert _ask(tmp_path, monkeypatch, reply, api) == {}


def test_saying_it_deploys_itself_does_not_count_as_saying_so(tmp_path, monkeypatch):
    reply = "It isn't live yet, but it will merge and deploy without anything from you."
    assert _ask(tmp_path, monkeypatch, reply, _github("behind")) == {"not_live": "#9"}


def test_a_change_still_in_the_queue_said_to_deploy_itself_is_caught(tmp_path, monkeypatch):
    waiting = _github("behind", merged=None)
    for i, reply in enumerate(("It is 7th in the queue, so it will merge and deploy without anything from you.",
                               "It's in the merge queue and will be live in about 20 minutes.",
                               "Auto-merge is on. Refresh the page in 30 minutes and the error will be gone.",
                               "It merges and deploys itself from here.")):
        assert _ask(tmp_path, monkeypatch, reply, waiting, f"q{i}") == {"not_live": "#9 (not merged yet)"}
    # and once more when that same change has merged and nobody deployed it
    assert _ask(tmp_path, monkeypatch, "Merged, all done.", _github("behind"), "q0") == {"not_live": "#9"}
    assert _ask(tmp_path, monkeypatch, "It does not deploy by itself, so I will deploy it once it merges.", waiting, "q9") == {}


@pytest.mark.parametrize("command, printed", [
    ("gh pr merge 9 -R dimagi-internal/canopy-web --squash", ""),
    ("gh -R dimagi-internal/canopy-web pr merge --auto 9", ""),
    ("gh api -X PUT repos/dimagi-internal/canopy-web/pulls/9/merge", ""),
    ("gh pr merge", "Squashed and merged pull request dimagi-internal/canopy-web#9"),
])
def test_other_ways_to_merge_are_seen(command, printed):
    lines = [json.dumps({"message": {"content": [b]}}) for b in (
        {"type": "tool_use", "id": "a", "input": {"command": command}},
        {"type": "tool_result", "tool_use_id": "a", "content": printed})]
    assert rc.web_prs(lines) == ["9"]


def _call(command, printed):
    return [json.dumps({"message": {"content": [b]}}) for b in (
        {"type": "tool_use", "id": "a", "input": {"command": command}},
        {"type": "tool_result", "tool_use_id": "a", "content": printed})]


OPENED = "https://github.com/dimagi-internal/canopy-web/pull/9"


@pytest.mark.parametrize("command, printed", [
    ("python3 - <<'E'\nrun('gh pr create -R dimagi-internal/canopy-web')\nE", OPENED),
    ("cat > t.sh <<E\ngh pr merge 9 -R dimagi-internal/canopy-web\nE", ""),
    ('grep -rn "gh pr merge 9 -R dimagi-internal/canopy-web" docs', "docs/a.md: dimagi-internal/canopy-web#9"),
])
def test_a_script_that_only_mentions_a_merge_is_not_one(command, printed):
    assert rc.web_prs(_call(command, printed)) == []


@pytest.mark.parametrize("command", [
    "cd /w && gh pr create -R dimagi-internal/canopy-web --body \"$(cat <<'E'\nWhat it does\nE\n)\"",
    "GH_TOKEN=x gh pr create -R dimagi-internal/canopy-web",
    "url=$(gh pr create -R dimagi-internal/canopy-web --fill); echo $url",
    'url="$(gh pr create -R dimagi-internal/canopy-web --fill)"; echo $url',
    "if true; then gh pr create -R dimagi-internal/canopy-web; fi",
    "timeout 60 gh pr create -R dimagi-internal/canopy-web",
    "git push -u origin HEAD 2>&1 | tail -3\ngh pr create --title 'Fleet: moves' --body-file b.md",
    'git commit -m "a chat\'s rows"\ngit push\ngh pr create --title "A chat\'s rows are stored once" --body "It showed two."',
    "cat > pr.md <<'E'\nIt's done.\nE\ngh pr create -R dimagi-internal/canopy-web --body-file pr.md",
    'for n in 9; do gh pr merge $n -R "dimagi-internal/canopy-web" --auto; done',
    'gh api -X PUT "repos/dimagi-internal/canopy-web/pulls/9/merge"',
])
def test_the_usual_ways_to_open_one_still_count(command):
    assert rc.web_prs(_call(command, OPENED)) == ["9"]


def test_a_question_kept_after_being_sent_back_is_not_sent_back_again(tmp_path, monkeypatch):
    monkeypatch.setattr(rc.tempfile, "gettempdir", lambda: str(tmp_path))

    def ask(reply, session="s"):
        return rc.problems({"last_assistant_message": reply, "session_id": session})
    assert "own_call" in ask("The tests pass. Still waiting on you: can I merge the change to the chat notes page?")
    assert ask("The tests pass. Your call: can I merge the change to the chat notes page?") == {}
    assert "own_call" in ask("The tests pass. Can I merge the new report?")                # another question
    assert "own_call" in ask("The tests pass. Can I merge the change to the chat notes page?", "other")


@pytest.mark.parametrize("reply", [
    "**Needs you:** please recreate the two schedules under your own login.",
    "**Decision for you:** should the schedule be set up again under your account? I recommend yes.",
    "Opening the older ones would widen access, so that needs Jonathan's yes.",
    "One thing here does need you: the billing question at the end.",
    "**For Jonathan to decide:** should the two trial listings be removed? I left both alone.",
    "- **Sign-in asking for mail:** the rest changes what a person consents to, so it needs Jonathan's decision.",
])
def test_an_unattended_run_does_not_leave_a_decision_in_its_last_message(reply):
    assert "unasked" in rc.unasked("The check is done.\n\n" + reply)


@pytest.mark.parametrize("reply", [
    "Nothing here needs you.",
    "It needs nothing from Jonathan.",
    "**Needs you**\n\n1. Make a new key: [DIM-705](https://canopy.dimagi.com/w/dimagi/tasks/DIM-705).",
    "This needs your yes: https://canopy.dimagi.com/approvals/12.",
    "T273 stays open, waiting on Jonathan's answer.",
    "| #249 | Jonathan's decision, already recorded on the finding |",
    "I closed the session and sent Jonathan nothing.",
    "> **Needs you:** an example of a bad ending",
])
def test_an_unattended_run_that_filed_it_or_needs_nothing_passes(reply):
    assert rc.unasked("The check is done.\n\n" + reply) == {}


def test_only_a_run_nobody_watches_is_held_to_it(tmp_path, monkeypatch):
    monkeypatch.setattr(rc.tempfile, "gettempdir", lambda: str(tmp_path))
    envelope = tmp_path / "turn.json"
    monkeypatch.setenv("CANOPY_CALLER", str(envelope))
    ask = {"last_assistant_message": "**Needs you:** please recreate the schedule."}
    said = {"present": True}, {"present": False}
    # (this session's presence record, where the turn came from, held to it?)
    for i, (record, origin, caught) in enumerate((
            (None, None, False), (said[0], "canopy_scheduler", False), (said[1], "canopy_scheduler", True),
            (None, "canopy_web_chat", False), (None, "", False), (None, "canopy_scheduler", True), (None, "email", True))):
        monkeypatch.setattr(rc, "presence", lambda _session: record)
        envelope.write_text("not json" if origin is None else json.dumps({"trigger": {"origin": origin}}))
        assert ("unasked" in rc.problems({**ask, "session_id": f"s{i}"})) is caught, (record, origin)


def _agent(tmp_path, **config):
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "agent.json").write_text(json.dumps(config))
    return {**os.environ, "CANOPY_AGENT": "eva", "CLAUDE_PROJECT_DIR": str(tmp_path)}


def _run(payload, env):
    r = subprocess.run([sys.executable, str(HOOK)], input=payload, capture_output=True, text=True, env=env)
    assert r.returncode == 0
    return r.stdout


BAD = {"last_assistant_message": "Go to Settings → Teams."}


def test_the_hook_blocks_once_and_never_fails_a_stop(tmp_path):
    env = _agent(tmp_path, reply_check=True)
    assert json.loads(_run(json.dumps(BAD), env))["decision"] == "block"
    assert _run(json.dumps({**BAD, "stop_hook_active": True}), env) == "" and _run("not json", env) == ""


def test_only_an_agent_that_asks_for_it_is_checked(tmp_path):
    asked = _agent(tmp_path, reply_check=True)
    assert _run(json.dumps(BAD), {**asked, "CANOPY_AGENT": ""}) == ""            # a person's own session
    assert _run(json.dumps(BAD), {**asked, "CLAUDE_PROJECT_DIR": str(tmp_path / "none")}) == ""
    assert _run(json.dumps(BAD), _agent(tmp_path, name="Eva")) == ""


def test_canopy_runs_it_at_every_stop():
    stop = json.loads((HOOK.parent / "hooks.json").read_text())["hooks"]["Stop"]
    assert any("hooks/reply_check.py" in h["command"] for e in stop for h in e["hooks"])


def test_a_command_of_many_prefixes_does_not_hang_the_check():
    """The code scan's case: `00` read two ways doubled the work with every repeat."""
    assert not rc._CREATE.search("env " + "00 env " * 200 + "\n" * 20000)
    assert rc._CREATE.search("timeout 60s env A=1 gh pr create --fill")
    assert rc._CREATE.search("cd x &&\n  gh pr create --fill")


# --- what a fresh reader got past the first version (31 Dec 2026) ---

@pytest.mark.parametrize("reply", [
    "The card already has Jonathan's approval, so I merged it.", "I have your approval from yesterday, so I went ahead.",
    "Jonathan's decision from 12 December stands: the page stays.", "With Jonathan's yes from this morning, I switched the setting.",
    "Following your decision on Monday, I removed the old page.", "I acted on Jonathan's decision: the limit stays at $50.",
    "Eva's question for you was answered on Tuesday.", "The old email listed two decisions for you; both are settled now.",
    "The reminder now tells people when a task needs your approval.", 'I fixed the page that said "needs you" when nothing did.',
    'The label "Needs your approval" now shows on every card.', "Each session that needs your attention now shows a dot.",
    "Done. The app needs your browser to be Chrome 120 or later.", "Hal needs your repo's config to have the flag; I added it.",
    "It needs your yes: https://canopy.dimagi.com/w/dimagi/attention", "It needs your yes. I filed it on your list as card 412.",
    "Waiting on Jonathan: the questions on #624 and #889 are already on his Home.", "Nothing here needs you.", "No decision for you in this run."])
def test_a_decision_already_made_listed_or_only_described_is_not_an_unasked_one(reply):
    assert not rc.unasked(reply)


@pytest.mark.parametrize("reply", [
    "Please decide whether the page stays.", "Your call: raise the limit or leave it.", "It's up to you.", "Only you can turn it on.",
    "The rest is waiting on your answer.", "The report was not sent, and Jonathan needs to choose how it goes.", "Not urgent, but this needs your yes: raise the limit.", "I found no card for it, so it needs you.",
    "**Needs you:** raise the limit.\n\nDone: PR-12 merged, UTF-8 kept."])
def test_a_decision_left_in_other_words_is_an_unasked_one(reply):
    assert rc.unasked(reply)


@pytest.mark.parametrize("reply", [
    "I recommend splitting the page in two. Shall I start?", "I recommend this. Shall I add it?", "I'd suggest the first. Do you want me to start?",
    "My recommendation: count per day. Shall I set it up?", "I think we should fix the count. Shall I fix it?"])
def test_asking_for_a_yes_in_other_words(reply):
    assert "own_start" in rc.text_problems(reply)


@pytest.mark.parametrize("reply", [
    "The address https://canopy.dimagi-ai.com does not exist; the real one is https://canopy.dimagi.com.",
    "I replaced the dead link https://canopy.dimagi-ai.com/w/x in the guide with https://canopy.dimagi.com/w/x.",
    "The queue test that failed on main has been fixed.", "The queue test failed on main; the fix is merged.",
    "The failing test was already on main, and Hal fixed it.", "The test failed on main before I started. It passes now.",
    "Fixed: the test that was failing on main.", "The broken test on main got fixed yesterday.",
    "All tests pass, and none is failing on main.", "No tests fail on main any more.",
    'The new check stops "Shall I deploy it?" in a reply about a pull request.', "It stops 'shall I merge it?' in a reply about a PR.",
    'The FAQ now answers "Can I merge two sheets?" and the tests pass.'])
def test_these_good_replies_are_not_sent_back(reply):
    assert not rc.text_problems(reply)


def test_every_canopy_link_is_looked_at():
    assert "wrong_host" in rc.text_problems("Good: https://canopy.dimagi.com/w/dimagi and here: https://canopy.dimagi-ai.com/w/dimagi")
    assert "wrong_host" in rc.text_problems("See https://canopy-web.dimagi.com/w/dimagi")


DEAD = "https://canopy-web.dimagi.com/w/dimagi/tasks"


@pytest.mark.parametrize("reply", [
    f"The board page is at {DEAD}. While reading I found that the log line names the wrong day.",
    f"It is on {DEAD}\nThe old check failed before that.", f"See {DEAD}. It never ran."])
def test_wrong_or_old_said_of_something_else_does_not_excuse_a_dead_address(reply):
    assert "wrong_host" in rc.text_problems(reply)


@pytest.mark.parametrize("reply", [
    f"{DEAD} does not exist.", f"I gave you {DEAD}. That address was wrong, sorry.", f"The dead link was {DEAD}.",
    f"The page linked to {DEAD}, which is the old host.", f"Before: {DEAD}"])
def test_a_reply_that_says_the_address_is_wrong_is_let_through(reply):
    assert "wrong_host" not in rc.text_problems(reply)


def test_a_word_inside_a_path_is_not_the_persons_choice():
    assert "own_start" in rc.text_problems("The log line in bin/ada-close names the wrong day. I recommend fixing it. Shall I fix it?")
    assert "own_start" not in rc.text_problems("It has two open cards. I recommend closing and fixing. Shall I fix it and close the card?")


def _prs(command, answer="https://github.com/dimagi-internal/canopy-web/pull/9"):
    def line(block):
        return json.dumps({"message": {"content": [block]}})
    return rc.web_prs([line({"type": "tool_use", "id": "a", "input": {"command": command}}),
                       line({"type": "tool_result", "tool_use_id": "a", "content": answer})])


@pytest.mark.parametrize("command", [
    'bash -c "gh pr merge 9 --squash"', 'for p in 9; do echo "$p $(gh pr merge $p --auto 2>&1)"; done', "bash <<'E'\ngh pr merge 9\nE", "nohup gh pr merge 9", "GH_TOKEN=$(cat t) gh pr merge 9",
    "while ! gh pr merge 9; do sleep 5; done", "if gh pr create --fill; then echo ok; fi",
    "gh api -X PUT repos/dimagi-internal/canopy-web/pulls/9/merge", "gh api repos/dimagi-internal/canopy-web/pulls -f title=x"])
def test_a_merge_or_create_is_seen_however_it_is_run(command):
    assert _prs(command) == ["9"]


@pytest.mark.parametrize("command", [
    "cat > n <<\\EOF\ngh pr merge 9\nEOF", "cat > n <<'END-NOTE'\ngh pr merge 9\nEND-NOTE", "ls  # then; gh pr merge 9",
    "gh api repos/dimagi-internal/canopy-web/pulls/9", "gh api repos/dimagi-internal/canopy-web/pulls/9/files",
    "gh api 'repos/dimagi-internal/canopy-web/pulls?state=open'"])
def test_a_read_or_a_note_is_not_a_merge(command):
    assert _prs(command) == []


def test_a_link_in_the_text_of_another_repos_change_is_not_ours():
    assert _prs('gh pr create -R dimagi-internal/canopy --body "see https://github.com/dimagi-internal/canopy-web/pull/9"', "ok") == []


def test_one_endless_word_is_read_quickly():
    import time
    began = time.time()
    rc.text_problems("https://x.org/" + "a" * 100_000)
    rc.unasked("https://x.org/" + "a" * 100_000)
    assert time.time() - began < 3


# --- second fresh reader (31 Dec 2026) ---

@pytest.mark.parametrize("reply", [
    "I recommend a separate workspace for the partner. That gives twelve people a new role, so it's yours to choose. Should I set it up?",
    "I'd recommend the bigger machine. It adds roughly 90 dollars each month. Shall I go ahead?",
    "I recommend turning off the public page. Visitors would see a 404 from then on. Shall I go ahead?",
    "I recommend publishing the post on Tuesday. Shall I go ahead?", "I recommend sharing the deck with the Gates team. Shall I do that now?",
    "I haven't touched the production data. Fixing it rewrites 4,000 rows and can't be undone. Shall I go ahead?",
    "I recommend moving the fleet. It means an outage of about ten minutes for everyone. Shall I start?",
    "I haven't built the export. It's a new feature you didn't ask for, so it is your choice: should I build it?",
    "I recommend it, but this is new scope. Shall I start?", "I recommend a 30 day limit. It is a policy question. Shall I set it up?",
    "The staging copy is up at https://canopy-staging.dimagi.com/healthz and answers 200.",
    "The preview for this branch is https://canopy-web-pr-1650.labs.dimagi.com/w/demo.",
    "The bug: agents wrote links to https://canopy.dimagi-ai.com/w/dimagi/tasks/. That host has never been set up, so people got an error page.",
    "The redirect works: https://canopy.dimagi-ai.com/w/dimagi now sends you to the same page on canopy.dimagi.com.",
    "The mail domain check looks up https://canopy.dimagi-ai.com/.well-known/mta-sts.txt, which is right for mail."])
def test_the_owners_real_choices_and_told_addresses_pass(reply):
    assert not rc.text_problems(reply)


@pytest.mark.parametrize("reply", [
    "The most common problem: agents stop and wait for your answer when they could go on.", "Two sessions were waiting on Jonathan. Both had been answered.",
    "The page groups cards by state: working, waiting on you, done.", "I changed the heading from Waiting for you to Needs you.",
    "Cards marked Needs you now sort first.", "Before, a card could say it needs your approval and show no button.",
    "The settings page now has one switch, and only you can see it. Live.", "Only you can read these notes.",
    "The queue held four turns, all waiting for you to come back online; they ran at 07:30.",
    "The runner needs you to be signed in before it can open Chrome, so the drill skips that step.",
    "If you want it back, it is up to you.", "The transcript shows the agent wrote: It needs your approval.",
    "The old wording was *needs your input*; the new wording is *waiting on you*.", "The status `needs your input` is now shown in amber."])
def test_a_report_about_such_words_is_not_an_unasked_decision(reply):
    assert not rc.unasked(reply)


@pytest.mark.parametrize("command", [
    "U=`gh pr create --fill`; echo $U", "{ gh pr create --fill; }", "echo 9 | xargs -I{} gh pr merge {}", "timeout -k 5 60 gh pr merge 9",
    "/usr/bin/gh pr merge 9", "sudo -u bot gh pr merge 9", "gh api -XPUT repos/dimagi-internal/canopy-web/pulls/9/merge",
    "git commit -m don\\'t; gh pr merge 9 -t 'x'", 'eval "gh pr merge 9"', "bash -euo pipefail -c 'gh pr merge 9'", "sh -ec 'gh pr merge 9'",
    "case x in x) gh pr merge 9;; esac", "gh pr \\\n  create --fill"])
def test_a_merge_is_seen_behind_any_prefix(command):
    assert _prs(command) == ["9"]


def test_no_command_or_reply_takes_long():
    import time
    began = time.time()
    for text in ("A=$(date) " * 5000, "gh api " * 7000, "env 00 " * 7000, "'" * 50_000, "sh -c " * 8000, "x <<A " * 8000):
        rc._CREATE.search(rc._run(text))
    for text in ("and the count is right " * 900, "should I " * 2000, "needs you " * 2000, "I recommend it. Shall I " * 1000):
        rc.text_problems(text), rc.unasked(text)
    assert time.time() - began < 8


# --- third fresh reader (31 Dec 2026) ---

@pytest.mark.parametrize("reply", [
    "Needs you: nothing.", "**Needs you:** none", "**Waiting on you:** nothing", "## Needs your decision\n\nNone.", "| Needs you | 0 |",
    "The three cards waiting on you are done, so there is nothing left.", "The new screen shows cards waiting for you first, then the rest.",
    "The rule stays: spending over $50 needs your approval. Nothing this week came near it.",
    "Hal's session is waiting for your answer: https://canopy.dimagi.com/w/dimagi/sessions/4e81ab70"])
def test_an_ending_with_nothing_waiting_passes(reply):
    assert not rc.unasked(reply)


@pytest.mark.parametrize("reply", [
    "The fix is a full rewrite of the scheduler, about two weeks. I recommend it. Shall I start?",
    "I haven't started. Do you want me to fix the first one now, the second one, both?",
    "The link is 'https://canopy.dimagi.com/w/dimagi/settings/members'. Open Settings → Members and add her."])
def test_more_good_replies_are_not_sent_back(reply):
    assert not rc.text_problems(reply)


@pytest.mark.parametrize("command", [
    "cat <<< hello\ngh pr merge 9", "n=$((1 << 3))\necho hi\ngh pr merge 9", "n=$((a << b))\ngh pr merge 9", "ssh box 'gh pr merge 9'",
    "su bot -c 'gh pr merge 9'", 'flock /tmp/l -c "gh pr merge 9"', 'out="$(\n  gh pr merge 9 2>&1\n)"; echo $out', 'echo "the pr is $(gh pr merge 9)"',
    'gh api "repos/$R/pulls/9/merge" -X PUT', "gh api graphql -f query='mutation { mergePullRequest(input:{}) { clientMutationId } }'"])
def test_a_merge_after_or_inside_anything_is_seen(command):
    assert _prs(command) == ["9"]


@pytest.mark.parametrize("command", [
    'canopy send --text "run $(cat f) then gh pr merge 9"', "cat > a <<A; cat > b <<B\ngh pr merge 9\nA\ngh pr merge 9\nB"])
def test_more_mentions_are_not_merges(command):
    assert _prs(command) == []


def test_every_input_is_read_in_time():
    import time
    for text in ("sh sh <<a " * 5000, "sh <<< a " * 5000, "<<a\n" + "\n" * 49_000 + "x", "<<" + "a" * 49_000, "xxd <<< " + "0123456789abcdef" * 3000,
                 "gh '" * 12_000, 'gh sh "' * 7000, "gh <<a\n" * 7000, "gh ssh a b c d " * 3000):
        began = time.time()
        for _ in range(3):
            _prs(text + "\ngh"), rc._CREATE.search(rc._run(text))
        assert time.time() - began < 4, text[:20]
    for text in ("card 1 " + "needs you " * 5000, "needs your yes on card 1 and more words here. " * 1500, "x\n\n" + "\n" * 100_000, "x\n" + " \n" * 40_000):
        began = time.time()
        rc.text_problems(text), rc.unasked(text)
        assert time.time() - began < 4, text[:20]


# --- hands_commands: shell commands left for the person (1 Jan 2027; every example is invented) ---

def _sh(commands="aws s3 mb s3://demo-bucket", lang=""):
    return f"\n\n```{lang}\n{commands}\n```\n"


@pytest.mark.parametrize("reply", [
    "The bucket is missing. Once the change has merged, please run this on your laptop, from an up-to-date checkout:" + _sh(),
    "**To install it, run this in your demo checkout.** Your login must be able to create roles:" + _sh("git pull\nbin/demo setup"),
    "Someone with admin access has to apply it by hand, and I have no AWS login here. From an up-to-date `main`:" + _sh("python3 deploy/roles.py"),
    "Two steps are left:\n\n3. From an up-to-date demo checkout, run:\n   ```bash\n   gh auth refresh -s repo\n   bin/demo setup\n   ```\n4. Delete the key.",
    "You need to run these two commands:" + _sh("$ gcloud auth login\n$ gcloud projects list", "console"),
    "Paste this into your terminal:" + _sh("export TOKEN=x\ncurl -H \"A: $TOKEN\" https://x.org", "zsh"),
    "The last step:" + _sh("sudo systemctl restart demo", "sh") + "\nRun that in your terminal and paste the output here.",
    "On your laptop, from the repo:\n~~~\nuv run demo migrate\n~~~",
    "Merged. Now run the following command:" + _sh("git pull"),
    "I can't do it from here, so run this:" + _sh(),                                     # says neither what was tried nor why
    "Run this, and say yes if it asks:" + _sh("npm run release"),
    "Run these in order:\r\n\r\n```\r\ngit fetch\r\ngit push origin main\r\n```\r\n",
    "An admin needs to run this:" + _sh("me@laptop ~ % docker compose up -d"),
    "Run this:" + _sh("# the bucket first\nREGION=eu aws s3 mb s3://demo"),
    "Please run this:\n```\ncd demo\n./up.sh",                                             # the fence is never closed
])
def test_commands_handed_to_the_person_are_caught(reply):
    assert "hands_commands" in rc.hands_commands(reply)


@pytest.mark.parametrize("reply", [
    # what was tried, or why only they can
    "**I can't run this one, even with your approval.** I checked both ways: the role you can approve blocks it. Please run this:" + _sh(),
    "I asked for the role and AWS refused me. Please run this on your laptop:" + _sh(),
    "I tried it with the role you approved, and it was denied. Run this on your laptop:" + _sh(),
    "Agents are blocked from changing their own access, so this has to be you. Run this:" + _sh(),
    "Only you can do this, because it asks for your fingerprint. Run this on your laptop:" + _sh(),
    # shown, not handed over
    "Agents can't change their own roles, so this needs your sign-in. Run this:" + _sh(),
    "I ran this, and it returned at once:" + _sh(),
    "The fix is live. Agents now run this at every start:" + _sh("git pull"),
    "You can now run it from any checkout:" + _sh("uv run demo sync"),
    "Here is the new README section:\n\n## Setup\nRun this:" + _sh("uv sync"),
    "From a clean checkout of main I ran:" + _sh("uv run pytest"),
    "I check out main and then run:" + _sh("uv run pytest"),
    "**The command it now uses**" + _sh("git push origin main"),
    "The error now says: run this:" + _sh("canopy login"),
    "For example, run this:" + _sh("canopy projects list"),
    "The nightly job will pull main, then run:" + _sh("uv run demo sync"),
    "> Please run this:\n> ```\n> git pull\n> ```\n\nThat is the note I sent to the team's page.",
    # for another day, or as they like
    "It is fixed. If it ever goes missing again, run this to restore it:" + _sh("uv tool install demo"),
    "**If it breaks again**\n\nRun this:" + _sh("uv tool install demo"),
    "All done. To undo it, run this:" + _sh("git revert abc123"),
    "Nothing is needed. If you want to look yourself, run:" + _sh("git log -3"),
    # not shell
    "Paste this into the page:" + _sh('{"a": 1}', "json"),
    "Run this in the notebook:" + _sh("import os\nprint(os.getcwd())", "python"),
    "Run this query on your copy:" + _sh("select * from visits", "sql"),
    "Paste this into your chat with Hal:" + _sh("Please look at the demo page and tell me what is wrong."),
    "Run this in Claude Code:" + _sh("/plugin update demo"),
    "Please run this:" + _sh("# nothing here yet", "bash"),
    "Paste this over the old text:" + _sh("git is a tool for versions.\nMake your own copy.", "text"),
    # the tip for switching agents
    "To talk to her here, run this:" + _sh("canopy agent use eva"),
    # not a block: out of this check's reach, kept so on purpose
    "1. Run `git pull`.\n2. Run `bin/demo setup`.",
    "| Step | Run this |\n|---|---|\n| 1 | `git pull` |",
    "", "```", "Run this:\n```\n```",
])
def test_commands_shown_explained_or_not_shell_pass(reply):
    assert rc.hands_commands(reply) == {}


@pytest.mark.parametrize("lead", [
    "What's left for you is the bake and deploy:", "Just run this:", "Apply it with:", "What's left is one command:", "## Next steps for you",
    "Next steps for you", "**Next steps for you:**", "Your turn:", "Use these commands to bake and deploy:", "It has to be kicked off from your laptop:",
    "Ready for you to deploy:", "Do the following on your Mac mini:", "You can finish the upgrade with:", "Enter these in your terminal:",
    "If you have a minute, run this on your laptop:", "When you're next at your laptop, run this:", "The last step:",
    # an excuse that is none
    "I tried the tests and they pass. Please run this on your laptop:", "I tried the tests and they pass. This needs your laptop. Run this:",
    "Only you can do this:", "Only you can do this. Run this on your laptop:", "Only you can do this: run this on your laptop:",
])
def test_commands_led_into_with_words_to_the_person_are_caught(lead):
    assert "hands_commands" in rc.hands_commands("The demo change is merged.\n\n" + lead + _sh("make bake\nmake deploy"))


@pytest.mark.parametrize("lead", [
    # a record, or how it works
    "I deployed it with:", "The release was done with these two commands:", "The runner on your laptop uses this command:", "Nothing is left for you. What I ran:",
    "This is the last command the script ran:", "The docs now tell people to use this:", "Your change makes the hook run this:", "It failed on your laptop at this line:",
    "**Commands I used**", "Deploy log:", "Here is what your laptop runs at night:", "Anyone can install it with:",
    # not now, or not at all
    "You don't have to run this:", "Never run this on your laptop:", "No need to run this yourself:", "You can always check it with:", "You can now deploy with:",
    "To see the log later, use this:", "When you set up a new laptop, run this:", "The rollback, should you need it:", "For reference, this is the deploy:",
])
def test_commands_told_of_pass(lead):
    assert rc.hands_commands("The demo change is merged.\n\n" + lead + _sh("make bake\nmake deploy")) == {}


@pytest.mark.parametrize("before, after", [
    ("`canopy aws request` answered 'not allowed for agents', acting as you needs a passkey, and no page does this. Please run this on your laptop:", ""),
    ("Please run this on your laptop:", "\nMy own try came back with AccessDenied, and there is no page for it."),
    ("The rules block agents from this database, so this has to come from you. Run this:", ""),
    ("- **Quickest:** run this on your laptop:", "\n- **Or have me do it:** approve https://canopy.dimagi.com/w/demo/approvals/12 and tell me here."),
])
def test_commands_with_what_was_tried_beside_them_pass(before, after):
    assert rc.hands_commands(before + _sh() + after) == {}


@pytest.mark.parametrize("reply, person", [
    ("### Install. Run this in a terminal:" + _sh("brew install demo"), "Write a help page for new volunteers"),
    ("### Install\n\nRun this in a terminal:" + _sh("brew install demo"), "Draft the help page for volunteers, please"),
    ("Here's the help page:\n\n**Install.** Run this in a terminal:" + _sh("brew install demo"), ""),
])
def test_commands_in_a_text_for_others_pass(reply, person):
    assert rc.hands_commands(reply, person) == {}


def test_a_text_asked_for_does_not_excuse_their_own_next_step():
    assert rc.hands_commands("The page is written.\n\n## Your step\n\nRun this on your laptop:" + _sh(), "Write a help page for new volunteers")


def test_only_a_sign_in_passes():
    assert rc.hands_commands("My AWS sign-in has expired. Please run this here:" + _sh("! aws sso login --profile demo")) == {}
    assert rc.hands_commands("Please run this here:" + _sh("aws sso login --profile demo\naws s3 mb s3://demo"))


@pytest.mark.parametrize("person, passes", [
    ("Tell me how to rebase this by hand, I want to do it", True), ("Write me a shell script I can use to tidy my Downloads", True),
    ("How do I know the upgrade worked?", False), ("How can we stop this from happening?", False), ("I'd rather do this at the team level", False),
    ("<bash-stderr>Error: token has expired</bash-stderr>", True), ("Reply with the branch and the exact steps", True),
    ("I don't want to do it, and never asked for a script", False),
    ("Give me the command and I'll do it", True), ("what do I run?", True), ("What two aws commands?", True),
    ("give Sam one block to paste into Terminal (not a Claude session)", True),
    ("How do I install it on my other laptop?", True), ("give Sam one block to paste into a Terminal window", True),
    ("sam@Sams-MacBook ~ % demo --version\nzsh: command not found: demo", True),            # already at the terminal with it
    ("Why am I running commands? Don't we have a page for this?", False), ("Stop giving me commands", False),
    ("I don't want commands", False), ("Can you ask for permission and run the command?", False), ("go ahead", False), ("", False),
])
def test_commands_the_person_asked_for_pass(person, passes):
    assert (rc.hands_commands("Run this on your laptop:" + _sh(), person) == {}) is passes


def test_the_hook_reads_who_asked_and_sends_the_same_commands_back_once(tmp_path, monkeypatch):
    monkeypatch.setattr(rc.tempfile, "gettempdir", lambda: str(tmp_path))
    said = tmp_path / "t.jsonl"

    def ask(person, session, reply="Run this on your laptop:" + _sh()):
        said.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": person}}) + "\n")
        return rc.problems({"last_assistant_message": reply, "transcript_path": str(said), "session_id": session})
    assert ask("Give me the command", "a") == {}
    said.write_text("".join(json.dumps({"type": "user", "message": {"role": "user", "content": p}}) + "\n" for p in ("What do I run?", "yes")))
    assert rc.hands_commands("Run this:" + _sh(), rc._last_said({"transcript_path": str(said)})) == {}
    assert "s3 mb" in ask("go ahead", "a")["hands_commands"]
    assert ask("go ahead", "a", "It is still yours, for the reason I gave. Run this on your laptop:" + _sh()) == {}
    assert ask("go ahead", "a", "Run this on your laptop:" + _sh("git push origin main"))
    gone = {"last_assistant_message": "Run this on your laptop:" + _sh(), "transcript_path": str(tmp_path / "none"), "session_id": "b"}
    assert "hands_commands" in rc.problems(gone)
    assert "aws request" in rc.SAY["hands_commands"] and rc.SAY["hands_commands"].format(what="x")


def test_a_long_reply_is_read_for_commands_in_time():
    import time
    for text in ("run this " * 11_000, "```\n" * 25_000, "```\ngit pull\n```\n" * 6000, "Run this:\n```\ngit pull\n```\n" * 4000, "a" * 100_000,
                 "`" * 100_000, " " * 100_000 + "```\ngit x", "Run this:\n```\n" + "A=1 " * 25_000, "Run this:\n```\n" + "x@y " * 25_000, "\n" * 100_000,
                 "I will and then " * 6000 + ":\n```\ngit pull\n```", "If you, run this. " * 5500 + "\n```\ngit pull\n```", "I tried it. That " * 6000 + "\n```\ngit pull\n```",
                 "if you have a " * 7000 + "\n```\ngit pull\n```", "only you can do " * 6000, "write a " * 12_000, "how do I " * 11_000, "came back or " * 8000,
                 "here is the " * 8000 + ":\n```\ngit pull\n```", ("x " * 250 + "\n") * 200 + "Your turn:\n```\ngit pull\n```"):
        began = time.time()
        rc.hands_commands(text, text)
        assert time.time() - began < 2, text[:20]
