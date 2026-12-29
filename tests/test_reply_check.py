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
