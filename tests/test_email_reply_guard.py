"""hooks/email_reply_guard.py, from its contract: what counts as an answer on the email thread, and what only looks like one."""
import importlib.util
import itertools
import json
import sys
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1] / "plugins/canopy/hooks"
T = "0b7f3c52-91de-4c1a-8a44-5d2f6f1e7a10"
OTHER = "c41d9a77-2e0b-4f63-b0c5-9a8e7d6c5b43"
SEND = f"canopy email send --repo . --reply-all --thread-id {T} --body-file reply.txt"
CLOSING = "The export is fixed. Which of the two date formats do you want?"
_ids = itertools.count(1)


@pytest.fixture(scope="module")
def guard():
    sys.path.insert(0, str(HOOKS))
    try:
        spec = importlib.util.spec_from_file_location("email_reply_guard", HOOKS / "email_reply_guard.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path.remove(str(HOOKS))


# --- transcript records, as Claude Code writes them -------------------------------------------

def user(text, *, blocks=False, **flags):
    content = [{"type": "text", "text": text}] if blocks else text
    return [{"type": "user", "message": {"role": "user", "content": content}, **flags}]


def says(text):
    return [{"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}]


def use(name, tool_input, tid, **flags):
    return {"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": tid, "name": name, "input": tool_input}]}, **flags}


def result(output, tid, error=False, blocks=False, **flags):
    content = [{"type": "text", "text": output}] if blocks else output
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": tid, "content": content, "is_error": error}]}, **flags}


def tool(name, tool_input, output="ok", error=False, blocks=False):
    tid = f"toolu_{next(_ids)}"
    return [use(name, tool_input, tid), result(output, tid, error, blocks)]


def bash(cmd, output="", error=False, blocks=False):
    return tool("Bash", {"command": cmd}, output, error, blocks)


def web(name, tool_input, output="{}", error=False):
    return tool(f"mcp__plugin_canopy_canopy-web__{name}", tool_input, output, error, blocks=True)


def queued(text, mode="prompt"):
    return [{"type": "attachment", "attachment": {"type": "queued_command", "prompt": text, "commandMode": mode}}]


def sent(thread=T, **more):
    return json.dumps({"backend": "ses", "account": "a@x.org", "thread_id": thread, "message_id": "m-1", **more}, indent=2)


DRY = json.dumps({"dry_run": True, "backend": "ses", "message_id": "", "thread_id": T}, indent=2)
RECEIPT = json.dumps({"recorded": True, "slug": "ada", "verdict": "clean"}, indent=2)
REFUSED = "Exit code 1\nError: NOT SENT: 1 message(s) landed on this thread since you read it."
MAIL = user("Email from sam@x.org\nSubject: Export\n\nCan you fix the export?")
WAIT_OVER = user("Automatic message from canopy: the wait you set here is over. https://github.com/o/r/pull/7 merged.")
MOVED = user("<!-- canopy:moved -->\nThis conversation continues on another machine.")
SUMMARY = user("This session is being continued from a previous conversation.", isCompactSummary=True)
NOTE = user("<task-notification>\n<task-id>b1</task-id>\n<status>completed</status>\n</task-notification>")
MARKED = "The checks of pull request 7 passed. (automatic: no person wrote it)"
ANSWER = bash(SEND, sent())
WAIT_PR = "canopy wait pr 7 --repo o/r --merged --wake"
WAITS = "PR 7: OPEN\nhttps://github.com/o/r/pull/7: canopy waits for it until 2999-01-01T00:00:00Z\nEnd your turn now."
NO_WAKE = "canopy will NOT start this conversation again: HTTP 403\nDo not end the turn on this wait."
CLEARED = "No reply due on the email thread: Sam only said thanks."

DOC = f"cat > notes.md <<'EOF'\nTo answer:\n{SEND}\nEOF"
BODY = f"cat > reply.txt <<'EOF'\nHi Sam, run it with --dry-run first, or --help for the options.\nEOF\n{SEND}"


def case(name, *records, mode="auto", last=CLOSING):
    return pytest.param([r for group in records for r in group], mode, last, id=name)


TAIL = "Exit code 0\nError: NOT SENT: no review receipt for this body."
DONE = "The export is deployed."


def done(name, *records):
    """Ends on a result: a question at the end is held beside these, as it reaches nobody."""
    return case(name, *records, last=DONE)


SLASH = user(f"<command-message>ada:turn</command-message>\n<command-name>/ada:turn</command-name>\n<command-args>--thread {T}</command-args>")
EXPANDED = user("Do a turn of work as Ada.", isMeta=True)
DISPATCH = bash("canopy agent dispatch --slug bailey --managed --title Export --prompt-file b.md", "Turn: 7b29 queued")
WORK = [r for _ in range(15) for r in bash("git status", "clean")]

SELF_CHECK = "The export is filed.\n\nDid I create or improve a skill this turn? No, nothing repeatable.\nAnything needed from you? No."

HELD = [
    case("'on it', then a child's report", MAIL, ANSWER, DISPATCH, user(MARKED), last=DONE),
    *[case(f"asks without a question mark, {how!r}", MAIL, bash(WAIT_PR, WAITS, error=True), last=how) for how in
      ("Let me know which date format you want.", "Tell me which of the two to use.", "Waiting on your decision about the format.")],
    case("nothing to watch", MAIL, tool("mcp__plugin_canopy_canopy-web__watch_pull_request", {"number": 7}, '{"watching": false, "outcome": "merged"}'), last=DONE),
    case("a send that failed out of sight", MAIL, bash(SEND + ' > out.json 2>&1; echo "exit $?"', "exit 1"), last=DONE),
    case("the mail's turn starts as a slash command", SLASH, EXPANDED, last=DONE),
    case("said 'on it', then worked and asked here", SLASH, ANSWER, WORK),
    case("a question without 'you' beside a wait", MAIL, bash(WAIT_PR, WAITS, error=True), last="Which date format should it use?"),
    case("needs an approval, beside a wait", MAIL, bash(WAIT_PR, WAITS, error=True), last="I need your approval to publish."),
    case("no such command, hidden", MAIL, bash(SEND + " | tail", "bash: canopy: command not found"), last=DONE),
    case("a send in the background", MAIL, tool("Bash", {"command": SEND, "run_in_background": True}, "started"), last=DONE),
    case("the child reported in the same turn", MAIL, DISPATCH, queued(MARKED), last=DONE),
    # found by an agent that tried to break it
    case("refused, its failure hidden by a pipe", MAIL, bash(SEND + " 2>&1 | tail -3", TAIL), last=DONE),
    case("refused, its failure hidden by || true", MAIL, bash(SEND + " || true", TAIL), last=DONE),
    case("dry run named in a variable", MAIL, bash(f"D=--dry-run; {SEND} $D", DRY), last=DONE),
    case("the wrapper lists threads", MAIL, bash("bin/hal-email list", f"{T}  Export  sam@x.org"), last=DONE),
    case("a question beside a wait", MAIL, bash(WAIT_PR, WAITS, error=True)),
    case("a question beside one of two waits", MAIL, bash("canopy wait pr 7 --merged --wake; canopy wait pr 8 --merged --wake",
         WAITS + "\n" + WAITS.replace("7", "8"), error=True), WAIT_OVER),
    case("a question, and the mail only marked read", MAIL, bash(f"canopy email mark-read {T} --repo .", f"{T} -> read")),
    case("a question, and says none is due", MAIL, last="Shall I delete the old export?\n\nNo reply due on the email thread: I asked here."),
    case("the third turn of the incident", MAIL, WAIT_OVER, WAIT_OVER, last="⏸ Session paused — waiting on you for: `your OK to publish`"),
    case("nothing sent", MAIL),
    case("list-shaped prompt", user("Can you fix the export?", blocks=True)),
    case("only worked", MAIL, bash("git push", "ok")),
    case("only read the thread", MAIL, bash(f"canopy email thread {T} --repo .", f"Thread {T}\nMessages: 1")),
    case("the incident: three turns and no mail", MAIL, says("Waiting."), WAIT_OVER, says("Deployed."), WAIT_OVER),
    case("child's report after the send", MAIL, ANSWER, user("Report from the session you opened: the fix is merged.")),
    # sends that did not go out
    case("send refused", MAIL, bash(SEND, REFUSED, error=True)),
    case("send refused, list-shaped result", MAIL, bash(SEND, REFUSED, error=True, blocks=True)),
    case("send refused, error names the thread", MAIL, bash(SEND, f"Exit code 1\nError: thread {T} not found", error=True)),
    case("dry run", MAIL, bash(SEND + " --dry-run", DRY)),
    case("dry run through the wrapper", MAIL, bash(f"bin/ada-email --reply-all --thread-id {T} --body-file b --dry-run", DRY)),
    case("dry run, flag before the thread", MAIL, bash(f"canopy email send --dry-run --reply-all --thread-id {T} --body-file b", DRY)),
    case("dry run, then the send refused", MAIL, bash(SEND + " --dry-run", DRY), bash(SEND, REFUSED, error=True)),
    case("dry run and a receipt in an auto turn", MAIL, bash(SEND + " --dry-run", DRY),
         bash("canopy email review-receipt --repo . --body-file reply.txt", RECEIPT)),
    case("help", MAIL, bash("canopy email send --help", "Usage: canopy email send [OPTIONS]")),
    case("reply tool failed", MAIL, web("reply_mail_thread", {"workspace": "w", "uuid": T, "text": "Hi"}, "HTTP 403", error=True)),
    case("failed send beside a read that worked", MAIL,
         [use("Bash", {"command": SEND}, "p1"), use("Bash", {"command": f"canopy email thread {T}"}, "p2"),
          result(f"Thread {T}\nMessages: 1", "p2"), result(REFUSED, "p1", error=True)]),
    # other threads
    case("send on another thread", MAIL, bash(SEND.replace(T, OTHER), sent(OTHER))),
    case("new thread to somebody else", MAIL, bash("canopy email send --to lee@x.org --subject Hi --body-file b", sent(OTHER))),
    case("thread whose id only begins the same", MAIL, bash(SEND.replace(T, T + "0"), sent(T + "0"))),
    case("reply tool on another thread", MAIL, web("reply_mail_thread", {"workspace": "w", "uuid": OTHER, "text": "Hi"}, sent(OTHER))),
    case("send_mail started another thread", MAIL,
         web("send_mail", {"workspace": "w", "to": ["lee@x.org"], "subject": "Hi", "text": "Hi"}, sent(OTHER))),
    # a send that an earlier prompt got
    case("sent before the wait ended, none after", MAIL, ANSWER, says("Told Sam it is coming."), WAIT_OVER),
    case("two mails, the first answered", MAIL, ANSWER, user("Email from sam@x.org\n\nAnd the import?")),
    case("no reply was due to the first mail only", MAIL, says(CLEARED), WAIT_OVER),
    # commands that only mention a send
    case("grep", MAIL, bash(f"grep -rn 'canopy email send --reply-all --thread-id {T}' logs/", f"logs/a:3:{SEND}")),
    case("echo", MAIL, bash(f'echo "{SEND}"', SEND)),
    case("heredoc into a file", MAIL, bash(DOC)),
    case("commit message", MAIL, bash(f'git commit -m "Say how to answer: {SEND}"', "[main 1a2b3c] Say how to answer")),
    case("comment", MAIL, bash(f"# {SEND}\nls", "reply.txt")),
    case("a file that holds the command", MAIL, tool("Write", {"file_path": "/w/send.sh", "content": SEND}, "File created")),
    case("prose", MAIL, says(f"I will run `{SEND}`.")),
    # read and archived
    case("mark-read after a wait, no reason", MAIL, WAIT_OVER, bash(f"canopy email mark-read {T} --repo .", f"{T} -> read")),
    case("archive after a wait, no reason", MAIL, WAIT_OVER, bash(f"canopy email archive {T} --repo .", f"{T} -> archived")),
    case("mark-read after a wait and a move", MAIL, WAIT_OVER, MOVED, bash(f"canopy email mark-read {T}", f"{T} -> read")),
    case("mark-read refused in the mail's turn", MAIL, bash(f"canopy email mark-read {T} --repo .",
         f"Exit code 1\n{T} -> ERROR refused: the newest message is from sam@x.org, not you.", error=True)),
    case("mark-read with a reason, another thread", MAIL, bash(f'canopy email mark-read {OTHER} --no-reply "an advert"', f"{OTHER} -> read")),
    case("mark-read in the mail's turn, another thread", MAIL, bash(f"canopy email mark-read {OTHER}", f"{OTHER} -> read")),
    case("archived with a reason before the wait ended", MAIL,
         bash(f'canopy email archive {T} --no-reply "thanks only"', f"{T} -> archived (no reply: thanks only)"), WAIT_OVER),
    # drafts
    case("manual: nothing prepared", MAIL, mode="manual"),
    case("manual: draft for another thread", MAIL, bash(SEND.replace(T, OTHER) + " --dry-run", DRY.replace(T, OTHER)), mode="manual"),
    case("manual: dry run refused", MAIL, bash(SEND + " --dry-run", REFUSED, error=True), mode="manual"),
    case("manual: receipt refused", MAIL, bash("canopy email review-receipt --body-file reply.txt",
         "Exit code 1\nError: unruled commitment phrases", error=True), mode="manual"),
    case("manual: draft from before the wait ended", MAIL, bash(SEND + " --dry-run", DRY), WAIT_OVER, mode="manual"),
    case("approval for something else", MAIL, web("file_approval", {"kind": "workspace.member.add", "params": {"email": "a@x.org"}})),
    case("approval not filed", MAIL, web("file_approval", {"kind": "agent.outbound", "params": {"thread_id": T}}, "HTTP 422", error=True)),
    case("saved draft for another thread", MAIL, web("save_mail_draft", {"workspace": "w", "draft_id": "d", "thread_id": OTHER, "text": "Hi"})),
    # wake-ups
    case("wake-up could not be set", MAIL, bash(WAIT_PR, "Exit code 3\nPR 7: OPEN\n" + NO_WAKE, error=True)),
    case("timed wake-up could not be set", MAIL, bash("canopy wait time 30", "Exit code 3\n" + NO_WAKE, error=True)),
    case("both waits are over", MAIL, bash("canopy wait pr 7 --merged --wake; canopy wait pr 8 --merged --wake",
         WAITS + "\n" + WAITS.replace("7", "8"), error=True), WAIT_OVER,
         user("Automatic message from canopy: the wait you set here is over. https://github.com/o/r/pull/8 merged.")),
    case("held once for the mail, then a wait ended", MAIL,
         user("Stop hook feedback:\n- canopy email_reply_guard: this work was asked for by email", isMeta=True), WAIT_OVER),
    case("wake-up of an earlier turn", MAIL, bash(WAIT_PR, WAITS, error=True), WAIT_OVER),
    case("words of a wake-up read from a file", MAIL, bash("cat notes.md", WAITS)),
    case("words of a wake-up found by grep", MAIL, bash(f"grep -n '{WAIT_PR}' -A3 log.txt", WAITS)),
    case("abort only mentioned", MAIL, bash('echo "or run canopy turn abort"', "or run canopy turn abort")),
    # the closing message
    case("says no reply was sent yet", MAIL, last="The export is fixed. No reply sent yet on the email thread."),
    case("quotes the phrase as it is written in the rule", MAIL,
         last='I did not write "No reply due on the email thread: <why>", because Sam still waits for an answer.'),
    case("the phrase without a reason", MAIL, last="No reply due on the email thread:"),
    case("the phrase in an earlier turn's closing message", MAIL, says(CLEARED), WAIT_OVER, says("Deployed."), last="Deployed."),
    # prompts that change nothing, with an answer still owed
    case("moved, still owed", MAIL, MOVED),
    case("compacted, still owed", MAIL, SUMMARY),
    case("summary that tells of a send", MAIL, WAIT_OVER, user(f"Summary: I ran `{SEND}` and it printed {sent()}", isCompactSummary=True)),
    case("task notification, still owed", MAIL, NOTE),
]

THROUGH = [
    *[case(f"answers its own questions in the close, {n}", MAIL, call, last=SELF_CHECK) for n, call in
      (("wait", bash(WAIT_PR, WAITS, error=True)), ("child", DISPATCH), ("archived", bash(f'canopy email archive {T} --no-reply "advert"', f"{T} -> archived (no reply: advert)")))],
    case("a recorded reason stands beside the sender's own question", MAIL,
         bash(f'canopy email archive {T} --no-reply "advert"', f"{T} -> archived (no reply: advert)"), last="The mail asks: can you fix the export?"),
    case("waits for a deploy", MAIL, bash("canopy deploy 7 --repo o/r --wake", WAITS), last=DONE),
    case("another session has the thread", MAIL, bash(f"bash $C/live-turns.sh --ref {T} --require-solo", "COUNT=2 OTHERS=1"), last="Another session has this one."),
    case("a child started by tool", MAIL, tool("mcp__plugin_canopy_canopy-web__create_session", {"ownership": "managed"}, "{}"), last=DONE),
    case("a child with a long brief", MAIL, bash("canopy agent dispatch --slug bailey --prompt \"$(cat <<'EOF'\nDo it.\nEOF\n)\" --managed", "Turn: 7b29"), last=DONE),
    case("names the thread", MAIL, last='No reply due on the email thread "Export": Sam only said thanks.'),
    case("the word here in the reason", MAIL, last="No reply due on the email thread: nothing new here for Sam."),
    case("a long close that retells what the mail asked", MAIL, WORK, WORK, ANSWER, WORK, last="Sent. I asked Sam: which date format should it use?"),
    case("slash command, answered", SLASH, EXPANDED, ANSWER),
    done("handed to a child that reports back", MAIL, DISPATCH),
    *[case(f"none due, {how!r}", MAIL, last=f"Done.\n\nNo reply due on the email thread{how}") for how in
      (" — cc'd only", ". Sam only said thanks.", ", cc'd only", " (cc'd only)", ": already asked there.\n\n⏸ Session paused — waiting on you for: `Sam`")],
    case("parked on the card", MAIL, bash(f'canopy agent set --task-id T1 --append-notes "PARKED REPLY (thread {T}): Hi"', "ok")),
    case("thread in a variable, output cut to the message id", MAIL,
         bash('canopy email send --reply-all --thread-id "$TH" --body-file b | jq -r .message_id', "m-1")),
    *[case(f"sent through {how}", MAIL, bash(f"{how} --reply-all --thread-id {T} --body-file b > out.json"))
      for how in ("nohup canopy email send", "env -u GOG_TOKEN canopy email send", "uv run --project /w/canopy canopy email send",
                  "python3 bin/ada-email", "timeout 60 bin/ada-email")],
    case("says why none is due, in code marks", MAIL, last="Done.\n\n`No reply due on the email thread: Sam only said thanks.`"),
    case("a question that went out on the thread", MAIL, ANSWER, last="I asked Sam: do you want the old format kept?"),
    # sends that worked
    case("sent", MAIL, ANSWER),
    case("sent, list-shaped result", MAIL, bash(SEND, sent(), blocks=True)),
    case("sent, list-shaped prompt", user("Can you fix the export?", blocks=True), ANSWER),
    case("sent through the wrapper", MAIL, bash(f"bin/ada-email --reply-all --thread-id {T} --body-file reply.txt", sent())),
    case("sent through the wrapper by its full path", MAIL, bash(f"/w/ada/bin/ada-email --reply-all --thread-id {T} --body-file b", sent())),
    case("sent after cd and &&", MAIL, bash(f"cd /w/ada && {SEND}", sent())),
    case("sent over several lines", MAIL, bash(f"canopy email send --repo . \\\n  --reply-all \\\n  --thread-id {T} \\\n  --body-file b", sent())),
    case("body written in the same command, naming --dry-run and --help", MAIL, bash(BODY, sent())),
    case("thread id in a variable of the command", MAIL,
         bash(f'T={T}\ncanopy email send --reply-all --thread-id "$T" --body-file b', sent())),
    case("thread id in a variable, only printed", MAIL,
         bash('canopy email send --reply-all --thread-id "$(cat thread.txt)" --body-file b', sent())),
    case("output went to a file", MAIL, bash(SEND + " > sent.json")),
    case("new mail that landed on the thread", MAIL, bash("canopy email send --to sam@x.org --subject Export --body-file b", sent())),
    case("dry run and then the send", MAIL, bash(SEND + " --dry-run", DRY), ANSWER),
    case("dry run and the send in one command", MAIL, bash(f"{SEND} --dry-run && {SEND}", DRY + "\n" + sent())),
    case("refused and then sent", MAIL, bash(SEND, REFUSED, error=True), ANSWER),
    case("sent, and a second one refused", MAIL, ANSWER, bash(SEND, REFUSED, error=True)),
    case("sent on both threads", MAIL, ANSWER, bash(SEND.replace(T, OTHER), sent(OTHER))),
    case("sent beside another call", MAIL,
         [use("Bash", {"command": "ls nope"}, "q1"), use("Bash", {"command": SEND}, "q2"),
          result("Exit code 2\nls: nope", "q1", error=True), result(sent(), "q2")]),
    case("reply tool", MAIL, web("reply_mail_thread", {"workspace": "w", "uuid": T, "text": "Hi"}, sent())),
    case("send_mail that landed on the thread", MAIL,
         web("send_mail", {"workspace": "w", "to": ["sam@x.org"], "subject": "Export", "text": "Hi"}, sent())),
    case("sent after the wait ended", MAIL, WAIT_OVER, ANSWER),
    case("two mails, answered after the second", MAIL, user("Email from sam@x.org\n\nAnd the import?"), ANSWER),
    # prompts that change nothing, after the answer
    case("moved after the send", MAIL, ANSWER, MOVED),
    case("compacted after the send", MAIL, ANSWER,
         [{"type": "system", "subtype": "compact_boundary", "content": "Conversation compacted"}], SUMMARY),
    case("meta line after the send", MAIL, ANSWER, user("Stop hook feedback:\nname the pull request", isMeta=True)),
    case("task notification after the send", MAIL, ANSWER, NOTE),
    case("queued task notification after the send", MAIL, ANSWER,
         queued("<task-notification>\n<task-id>b1</task-id>\n</task-notification>", mode="task-notification")),
    case("canopy's message into the running turn", MAIL, ANSWER, user(MARKED)),
    case("canopy's queued message into the running turn", MAIL, ANSWER, queued(MARKED)),
    case("more work after the send", MAIL, ANSWER, bash("git push", "ok"), says("Pushed.")),
    # read and archived
    done("mark-read with a reason", MAIL, bash(f'canopy email mark-read {T} --no-reply "thanks only"', f"{T} -> read (no reply: thanks only)")),
    done("reason before the thread", MAIL, bash(f'canopy email archive --repo . --no-reply "thanks only" {T}', f"{T} -> archived (no reply: thanks only)")),
    done("archived with a reason after a wait", MAIL, WAIT_OVER,
         bash(f'canopy email archive {T} --no-reply "told Sam in the last turn"', f"{T} -> archived (no reply: told Sam in the last turn)")),
    done("one of two threads marked read with a reason", MAIL,
         bash(f'canopy email mark-read {OTHER} {T} --no-reply "adverts"', f"{OTHER} -> read (no reply: adverts)\n{T} -> read (no reply: adverts)")),
    done("mark-read in the mail's turn", MAIL, bash(f"canopy email mark-read {T} --repo .", f"{T} -> read")),
    done("archive in the mail's turn", MAIL, bash(f"canopy email archive {T} --repo .", f"{T} -> archived")),
    done("mark-read in the mail's turn, after a move", MAIL, MOVED, bash(f"canopy email mark-read {T}", f"{T} -> read")),
    done("mark-read in the mail's turn, after a compaction", MAIL, SUMMARY, bash(f"canopy email mark-read {T}", f"{T} -> read")),
    # drafts
    case("manual: dry run", MAIL, bash(SEND + " --dry-run", DRY), mode="manual"),
    case("manual: dry run through the wrapper", MAIL,
         bash(f"bin/ada-email --reply-all --thread-id {T} --body-file b --dry-run", DRY), mode="manual"),
    case("manual: receipt", MAIL, bash("canopy email review-receipt --repo . --body-file reply.txt", RECEIPT), mode="manual"),
    case("manual: dry run after the wait ended", MAIL, WAIT_OVER, bash(SEND + " --dry-run", DRY), mode="manual"),
    case("manual: sent", MAIL, ANSWER, mode="manual"),
    *[case(f"{mode}: approval filed, thread deep in its input", MAIL,
           web("file_approval", {"kind": "agent.outbound", "params": {"act": {"thread": T}, "text": "Hi"}}, '{"id": "a1"}'), mode=mode)
      for mode in ("auto", "manual")],
    *[case(f"{mode}: saved draft", MAIL,
           web("save_mail_draft", {"workspace": "w", "draft_id": "d", "thread_id": T, "text": "Hi"}, '{"id": "d"}'), mode=mode)
      for mode in ("auto", "manual")],
    # wake-ups: the command exits 3 when it has set one, which Claude Code records as an error
    done("wake-up set", MAIL, bash(WAIT_PR, "Exit code 3\n" + WAITS, error=True)),
    *[done(f"wake-up set by {how}", MAIL, bash(f"{how} wait pr 7 --merged", "Exit code 3\n" + WAITS, error=True)) for how in
      ('"$HOME/.local/bin/canopy"', '"$CANOPY_BIN"', "canopy \\\n ", "C=canopy; $C", "python -m orchestrator.cli")],
    done("wake-up set, no error flag", MAIL, bash(WAIT_PR + " | tail -5", WAITS)),
    done("wake-up set after the last one ended", MAIL, WAIT_OVER, bash(WAIT_PR, "Exit code 3\n" + WAITS, error=True, blocks=True)),
    done("timed wake-up set", MAIL, bash("canopy wait time 30",
         "Exit code 3\ncanopy starts this conversation again at 2999-01-01T00:00:00Z\nEnd your turn now.", error=True)),
    done("one of two waits is over", MAIL, bash("canopy wait pr 7 --merged --wake; canopy wait pr 8 --merged --wake",
         WAITS + "\n" + WAITS.replace("7", "8"), error=True), WAIT_OVER),
    # as agents really write it
    case("sent, and a later part of the same command failed", MAIL, bash(SEND + " && ls nope", sent() + "\nls: nope", error=True)),
    case("sent, with a wait for a pull request in the same command", MAIL,
         bash(SEND + "; canopy wait pr 7 --merged --seconds 60", sent() + "\nnot settled yet: run this again")),
    done("a wrapper of its own for mark-read", MAIL, bash(f"bin/ace-mark-read --no-reply 'the question is for Lee' {T}", f"{T} -> read")),
    case("a wrapper before the wrapper", MAIL, bash(f"bin/ace-env bin/ace-email --reply-all --thread-id {T} --body-file b > out.json")),
    case("held once for this request already, then moved", MAIL,
         user("Stop hook feedback:\n- canopy email_reply_guard: this work was asked for by email", isMeta=True), MOVED),
    done("no reply was due, then moved", MAIL, says(CLEARED), MOVED),
    case("aborted", MAIL, bash('canopy turn abort --reason "gog is signed out"', '{"filed": true, "status": "failed"}')),
    # the closing message
    case("says why none is due", MAIL, last=CLEARED),
    case("says why none is due, after its report", MAIL, WAIT_OVER, last="Everything is deployed.\n\n" + CLEARED),
]


def envelope(**over):
    return {"turn_mode": {"mode": "auto"}, "trigger": {"origin": "email"},
            "conversation": {"mail_thread": T, "thread_id": T}, **over}


@pytest.fixture()
def decide(guard, tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))      # whatever the hook remembers stays in this test

    def go(records, env=None, last=CLOSING, lines=None, **extra):
        caller, transcript = tmp_path / "caller.json", tmp_path / "t.jsonl"
        caller.write_text(json.dumps(envelope() if env is None else env))
        transcript.write_text("\n".join(lines if lines is not None else map(json.dumps, records)) + "\n")
        return guard.decide({"session_id": "632136fd-ed49-4fb6-bcac-1df69e0c597f", "transcript_path": str(transcript),
                             "last_assistant_message": last, "stop_hook_active": False, **extra},
                            {"CANOPY_CALLER": str(caller)})
    go.tmp = tmp_path
    return go


@pytest.mark.parametrize("records, mode, last", HELD)
def test_held(decide, records, mode, last):
    words = decide(records + says(last), envelope(turn_mode={"mode": mode}), last)
    assert isinstance(words, str) and words.strip()


@pytest.mark.parametrize("records, mode, last", THROUGH)
def test_let_through(decide, records, mode, last):
    assert decide(records + says(last), envelope(turn_mode={"mode": mode}), last) is None


@pytest.mark.parametrize("env, held", [
    (envelope(trigger={"origin": "canopy_scheduler"}), True),           # a later turn of the mail's session
    (envelope(conversation={"thread_id": T}), True),                    # an older canopy-web
    (envelope(conversation={"mail_thread": T, "thread_id": OTHER}), True),
    (envelope(conversation={"thread_id": T}, trigger={"origin": "canopy_scheduler"}), False),
    (envelope(conversation={"mail_thread": None, "thread_id": T}), False),      # the key is there and says: no thread
    (envelope(conversation={"mail_thread": "", "thread_id": T}), False),
    (envelope(conversation={}), False),
    (envelope(conversation=None), False),
    ({"trigger": {"origin": "email"}}, False),
    ([], False),
    *[(envelope(trigger={"origin": o}), False) for o in
      ("canopy_web_chat", "slack", "ace_web", "local", "keyboard", "site_message")],
])
def test_which_turns_have_a_thread_to_answer(decide, env, held):
    assert bool(decide(MAIL, env)) is held


def test_the_mail_thread_wins_over_the_thread_id(decide):
    env = envelope(conversation={"mail_thread": T, "thread_id": OTHER})
    assert decide(MAIL + bash(SEND.replace(T, OTHER), sent(OTHER)), env)
    assert decide(MAIL + ANSWER, env) is None


def test_it_holds_once(decide):
    assert decide(MAIL, stop_hook_active=True) is None


def test_broken_lines_do_not_hide_the_send(decide):
    good = [json.dumps(r) for r in MAIL + ANSWER]
    junk = ["", "{", "null", "[]", '"canopy email send"', "7", '{"type": "user"}', '{"type": "user", "message": null}',
            '{"type": "assistant", "message": {"content": [null, "x", {"type": "tool_use"}]}}']
    assert decide(None, lines=[good[0], *junk, *good[1:], *junk, good[-1][:40]]) is None


def test_any_error_lets_the_turn_end(decide, guard):
    assert decide(MAIL)                                                  # the control: this turn is held
    caller = decide.tmp / "caller.json"
    data = {"session_id": "s", "transcript_path": str(decide.tmp / "t.jsonl"), "last_assistant_message": CLOSING}
    assert guard.decide(data, {}) is None
    assert guard.decide(data, {"CANOPY_CALLER": ""}) is None
    assert guard.decide(data, {"CANOPY_CALLER": str(decide.tmp / "none.json")}) is None
    for path in (None, "", str(decide.tmp / "none.jsonl"), str(decide.tmp)):
        assert guard.decide({**data, "transcript_path": path}, {"CANOPY_CALLER": str(caller)}) is None
    assert guard.decide({}, {"CANOPY_CALLER": str(caller)}) is None
    caller.write_text("{not json")
    assert guard.decide(data, {"CANOPY_CALLER": str(caller)}) is None
