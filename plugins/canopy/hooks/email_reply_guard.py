#!/usr/bin/env python3
"""No ending a turn on work asked for by email with nothing said on the thread.

What an agent writes in its session is mailed to nobody. Work that came by email often runs over several turns (canopy
starts the later ones itself, when a wait or an approval ends), and each could end on a status or a question that only
the session holds, while the sender hears nothing. This Stop hook holds such a turn once, until

  - a reply went out on that thread,
  - a draft of one waits for approval (an approval request or saved draft that names the thread; in a manual turn also
    the draft the send was prepared with),
  - the turn says why none is due ("No reply due on the email thread: <why>", or `canopy email mark-read|archive
    <thread> --no-reply "<why>"`), or
  - canopy will start the conversation again: the turn that follows answers.

The thread is the envelope's `conversation.mail_thread` (canopy-web `apps/canopy_sessions/mail_work.py`): the one the work
was last asked for on, null once somebody has written in the session itself. Every prompt makes an answer due, except one
that asks for nothing: a move to another machine, a summary, canopy's own message into a running turn.

Silent (exit 0) when somebody is in the conversation, when there is no such thread, and on any error.
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from caller_context import PRESENT_ORIGINS  # noqa: E402
from open_pr_guard import _blocks, _text  # noqa: E402
from reply_check import _run, own_words  # noqa: E402
from send_back import send_back  # noqa: E402
from status_line_guard import last_assistant_text, presence  # noqa: E402

CALLER_ROOT = os.path.expanduser("~/.canopy/caller")
_TURN = re.compile(r"[0-9a-fA-F-]{8,64}")
#: At the start of a command, after what may stand before one: `cd x && `, `VAR=x `, `if `, `timeout 60 `, `python3 `.
_AT = (r"(?:^|[\n;&|({]|\$\()\s*(?:(?:if|then|do|else|!|time|timeout\s+\S+|env(?:\s+-u\s+\w+)*|uv\s+run(?:\s+--\w+\s+\S+)*|uvx|command|nohup|python3?|bash|sh|\S*-env)\s+|[A-Za-z_]\w*=\S*\s+)*")
_SEND = re.compile(_AT + r"(?:\S*/)?(?:canopy\s+email\s+send|[\w-]+-email)\b(?P<args>[^\n;|&]*)")
#: The wrapper's other verbs (`bin/x-email read …`), and its flags that send nothing.
_NO_SEND = re.compile(r"^\s*(?!send\b)[a-z]|(?:^|\s)(?:--help|-h)(?:\s|$)")
#: What a send answers when nothing went out, in a command that hides its failure (`| tail`, `|| true`).
_NOTHING_WENT = re.compile(r"NOT SENT|command not found|No such file|^(?:Error|Usage|BLOCKED|Traceback)\b|\brefused\b|['\"]dry_run['\"]:\s*true|^exit(?: code)?[:= ]+[1-9]", re.M | re.I)
_DRY = re.compile(r"(?:^|\s)--dry-run\b")
_RECEIPT = re.compile(_AT + r"(?:\S*/)?(?:canopy\s+email|[\w-]+-email)\s+review-receipt\b")
_DISPOSE = re.compile(_AT + r"(?:\S*/)?(?:(?:canopy\s+email|[\w-]+-email)\s+|[\w]+-)(?:mark-read|archive)\b(?P<args>[^\n;|&]*)")
#: What a send prints once it has gone out, by either backend.
_WENT = re.compile(r"['\"]message_?id['\"]:\s*['\"][\w<]", re.I)
_WAIT = re.compile(_AT + r"(?:(?:\S*/)?canopy|\$\{?\w+\}?|-m\s+orchestrator\.cli)\s+(?:wait|deploy)\b")
_WAITS = re.compile(r"canopy waits for it until|canopy starts this conversation again at")
#: The page such a wait is about, in what sets it and in canopy's message that it is over.
_WAITS_FOR = re.compile(r"(https://\S+): canopy waits for it until")
_OVER = re.compile(re.escape("Automatic message from canopy: the wait you set here is over. ") + r"(https://\S+)")
_ABORT = re.compile(_AT + r"(?:\S*/)?canopy\s+turn\s+abort\b")
_TOOL = re.compile(r"(?:^|__)(reply_mail_thread|send_mail|file_approval|save_mail_draft|wake_me_later|watch_pull_request|watch_workflow_run)$")
#: The send's own options; `--attach-from-thread` names the thread a file comes from.
_TO_THREAD = re.compile(r"(?<![\w-])--thread-id[=\s]+['\"]?([^\s'\"]+)")
_NONE_DUE = re.compile(r"(?:^[ \t>*_`-]*|(?<![\"“'‘`\w]))No (?:email )?reply (?:is )?due on the (?:e-?mail )?thread(?: [\"“][^\n\"”]*[\"”])?[*`]*\s*[:.,(–—-]+[*`]*\s*(?!<)(?P<why>\w[^\n]*)", re.I | re.M)
#: The closing message asks its reader for something.
#: (not where the question is answered beside it, as in "Did I improve a skill? No").
_ASKS = re.compile(r"\w[^\n?]*\?(?=[\s*_)]|$)(?![ *_)]*(?:[—–-] *)?(?:no|yes|none|nothing|not)\b)|Session paused[^\n]*waiting on you|\bneeds? your (?:\w+ )?(?:approval|ok(?:ay)?|yes|decision|answer|go-ahead)\b"
                   r"|\bplease (?:confirm|approve|choose|decide)\b"
                   r"|\b(?:let me know|tell me) (?:which|what|whether|how|when)\b|\bwaiting (?:on|for) your\b", re.I | re.M)
_ASKED_HERE = re.compile(r"\b(?:ask(?:ed)?|said|told|answer(?:ed)?|question|written|wrote)\b[^\n]*\b(?:here|this session|this chat)\b", re.I)
#: A child's report starts the conversation again.
_CHILD = re.compile(_AT + r"(?:\S*/)?canopy\s+(?:(?:agent|project)\s+dispatch\b[^;|&]*\s--managed|agent\s+(?:reply|request-work))\b")
_CHILD_TOOL = re.compile(r"(?:^|__)(?:create_session|enqueue_turn|create_work_request)$")
#: Another session has this thread: the told close is to stand down (turn-inbox.md).
_TAKEN = re.compile(r"\bOTHERS=[1-9]")
#: More calls than this after the mail went out, and more than came before it, is the work itself: that mail was an
#: "on it", and a question at the end came later. Fewer is the close, which may retell what the mail asked.
CLOSE_CALLS = 12
_REMINDED = "canopy email_reply_guard: this work was asked"
_MOVED = "<!-- canopy:moved -->"
_CANOPYS = "Automatic message from canopy:"
_NOT_A_PROMPT = ("<task-notification", "<system-reminder", "<local-command", "This session is being continued from")

REASON = (
    "canopy email_reply_guard: this work was asked for by email (thread {thread}), and nothing has gone out on that thread "
    "since this turn began. What you write here is mailed to nobody, so the person who asked has not been told. Do one:\n"
    "  - answer on the thread, with the result or the question you end on, after your own pre-send review:\n"
    "      canopy email send --repo <agent repo> --reply-all --thread-id {thread} --subject \"Re: …\" --body-file <file>\n"
    "    (read the thread first: an earlier turn may have said it){manual};\n"
    "  - or, when they have nothing new to hear, end with the line: No reply due on the email thread: <why>\n"
    "A question for them belongs in that reply, not only here. Then close as you would have: this reminder fires once."
)
MANUAL = ".\n    This is a manual turn: prepare it with --dry-run and file it for approval (`file_approval`, naming the thread)"


def _envelope(session: str, env, root=None) -> dict:
    root = root or CALLER_ROOT
    path = env.get("CANOPY_CALLER") or ""
    if not path:
        turn = str((presence(session, root=root) or {}).get("turn_id") or "")
        path = os.path.join(root, turn + ".json") if _TURN.fullmatch(turn) else ""
    if not path:
        return {}
    with open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    return doc if isinstance(doc, dict) else {}


def thread_of(envelope: dict) -> str:
    talk, origin = envelope.get("conversation"), (envelope.get("trigger") or {}).get("origin")
    if not isinstance(talk, dict) or origin in PRESENT_ORIGINS or str(origin or "").startswith("relay:"):
        return ""
    if "mail_thread" in talk:
        return str(talk["mail_thread"] or "")
    return str(talk.get("thread_id") or "") if origin == "email" else ""    # a canopy-web that does not say yet


def _prompt(rec: dict) -> str:
    """What was written to the agent in this record, "" when it is none."""
    if any(rec.get(k) for k in ("isMeta", "isCompactSummary", "isSidechain")):
        return ""
    sent = rec.get("attachment")
    if isinstance(sent, dict):
        ours = sent.get("type") == "queued_command" and sent.get("commandMode") in (None, "prompt")
        text = _text(sent.get("prompt")) if ours else ""
    elif rec.get("type") == "user" and not any(b.get("type") == "tool_result" for b in _blocks(rec)):
        text = _text((rec.get("message") or {}).get("content"))
    else:
        return ""
    text = text.strip()
    return "" if text.startswith(_NOT_A_PROMPT) or "(automatic: no person wrote it" in text[:400] else text


def _says_none(text: str) -> bool:
    """Does it say why no reply is due? That it was asked or said here is no reason."""
    return any(not _ASKED_HERE.search(m["why"]) for m in _NONE_DUE.finditer(text))


def _names(thread: str, text: str) -> bool:
    return bool(re.search(r"(?<![\w-])" + re.escape(thread) + r"(?![\w-])", text))


#: What a call did about the answer that is due. TOLD: it went out, or waits for approval. LATER: nobody was told, and nobody
#: needs to be yet (the conversation starts again, or the mail was filed unread). It excuses no question. NONE: a reason is recorded why no reply is due, and that stands whatever the closing says.
TOLD, LATER, NONE = "told", "later", "none"


def _settles(name: str, given: dict, said: str, failed: bool, thread: str, manual: bool, by_mail: bool) -> str:
    """TOLD, LATER, or "" when this call, with what it answered, leaves the answer due."""
    if _CHILD_TOOL.search(name) and not failed and ("managed" in json.dumps(given) or name.endswith("work_request")):
        return LATER
    tool = _TOOL.search(name)
    if tool:
        kind, asked = tool.group(1), json.dumps(given, ensure_ascii=False)
        if failed:
            return ""
        if kind in ("wake_me_later", "watch_pull_request", "watch_workflow_run"):
            return "" if re.search(r'"watching":\s*false', said) else LATER
        return TOLD if _names(thread, said if kind == "send_mail" else asked) else ""
    command = str(given.get("command") or "") if name == "Bash" else ""
    if not re.search(r"email|canopy|mark-read|archive|live-turns|wait", command):
        return ""
    if given.get("run_in_background"):
        return ""
    if "PARKED REPLY" in command and _names(thread, command) and not failed:      # on the card, for approval (turn-inbox.md)
        return TOLD
    run, went = _run(command), bool(_WENT.search(said)) and _names(thread, said)
    nothing_went = not went and (failed or bool(_NOTHING_WENT.search(said)))      # a failure after it went out is none
    for m in _SEND.finditer(run):
        if _NO_SEND.search(m["args"]) or nothing_went and not manual:
            continue
        if _DRY.search(m["args"]) or nothing_went:
            if not (manual and not failed and _names(thread, m["args"] + said)):
                continue
        to = _TO_THREAD.search(m["args"])
        if to and "$" in to.group(1) and not re.search(r"thread_?id", said, re.I):       # a variable, and the output cut short
            return TOLD
        if to and _names(thread, to.group(1)) or _names(thread, said) and not (to and re.fullmatch(r"[\w-]{12,}", to.group(1))):
            return TOLD
    if _WAIT.search(run) and _WAITS.search(said):       # it exits 3 when it has set one, which reads as a failure
        return LATER
    if failed and not went:
        return ""
    if _CHILD.search(run):
        return LATER
    if "live-turns.sh" in run and _TAKEN.search(said):
        return LATER
    if _ABORT.search(run) or manual and _RECEIPT.search(run):
        return TOLD
    for m in _DISPOSE.finditer(run):
        if (by_mail or "--no-reply" in m["args"]) and (_names(thread, m["args"]) or _names(thread, said)):
            return NONE if "--no-reply" in m["args"] else LATER
    return ""


def owed(lines, thread: str, manual: bool, asks: bool = False) -> bool:
    """Is an answer on `thread` due, by this transcript? `asks`: the closing message has a question in it."""
    due, by_mail, calls, waits = False, True, {}, set()
    child = False                               # one works for this turn, and its report starts the conversation again
    did, before, since = "", 0, 0               # how the answer was settled, and the calls made before and since
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("isSidechain"):
            continue
        if (did == LATER or child) and "(automatic: no person wrote it" in line and rec.get("type") != "assistant" \
                and not any(b.get("type") == "tool_result" for b in _blocks(rec)):
            due, did, child = True, "", False   # a child's news, in the turn that waited for it
        if text := _prompt(rec):
            if not text.startswith(_MOVED):
                due, did, before, since, by_mail = True, "", 0, 0, not text.startswith(_CANOPYS)
                waits.difference_update(_OVER.findall(text))
            continue
        if due and _REMINDED in line and rec.get("isMeta"):       # once for one request, also over a move to another machine
            due = False
        for b in _blocks(rec):
            if b.get("type") == "text" and rec.get("type") == "assistant" and _says_none(str(b.get("text") or "")):
                due, did = False, ""
            if b.get("type") == "tool_use" and isinstance(b.get("input"), dict):
                since += 1
                calls[b.get("id")] = (str(b.get("name") or ""), b["input"])
            elif b.get("type") == "tool_result" and b.get("tool_use_id") in calls:
                (name, given), said = calls[b["tool_use_id"]], _text(b.get("content"))
                child = child or not b.get("is_error") and bool(
                    _CHILD_TOOL.search(name) or name == "Bash" and _CHILD.search(_run(str(given.get("command") or ""))))
                if not due:
                    continue
                did = _settles(name, given, said, bool(b.get("is_error")), thread, manual, by_mail)
                due = not did or asks and did == LATER
                if did:
                    before, since = before + since, 0
                if did == LATER and name == "Bash":
                    waits.update(_WAITS_FOR.findall(said))
    if asks and not manual and did == TOLD and since > max(CLOSE_CALLS, before):
        return True
    return due and (asks or not waits)      # one of several waits is over: canopy starts the conversation again for the others


def decide(data: dict, env=os.environ, root=None):
    """The words that hold this stop, or None."""
    try:
        if data.get("stop_hook_active"):
            return None
        envelope = _envelope(str(data.get("session_id") or ""), env, root)
        here = presence(str(data.get("session_id") or ""), root=root or CALLER_ROOT) or {}
        thread = "" if here.get("present") else thread_of(envelope)
        if not thread:
            return None
        closing = last_assistant_text(data)
        asks = bool(_ASKS.search(own_words(closing)))
        if _says_none(closing):
            return None
        manual = (envelope.get("turn_mode") or {}).get("mode") == "manual"
        with open(data["transcript_path"], encoding="utf-8", errors="replace") as fh:
            due = owed(fh, thread, manual, asks)
        return REASON.format(thread=thread, manual=MANUAL if manual else "") if due else None
    except Exception:  # noqa: BLE001 -- a broken check never keeps a turn from ending
        return None


def main() -> int:
    try:
        reason = decide(json.load(sys.stdin))
        if reason:
            print(json.dumps(send_back(reason, "email-reply")))
    except Exception:  # noqa: BLE001
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
