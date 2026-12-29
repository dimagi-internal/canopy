#!/usr/bin/env python3
"""No ending a turn with a PR it opened still open and nothing carrying it.

Nobody reviews an agent's PR, so one left open is not waiting for anyone: it goes stale and
conflicts. `agent-core/turn.md` says a turn that opened a PR does not close without its merge
state read. This Stop hook reads the session's transcript for the PRs `gh pr create` made, asks
GitHub about each, and blocks the stop once when one is open, not a draft and not in the merge
queue. Auto-merge alone is not enough: it waits for checks that may fail after the turn is gone.

A turn that ends by asking a person who is in the conversation whether to merge or publish it, or by
telling them it waits for their word, is not held (`asked`): they already have what the reminder asks for, and answering the reminder sent
them the same thing twice. With nobody there, a question reaches nobody, so that is still held.

Holds a stop at most once per PR: `stop_hook_active` lets the next stop through, and the PRs
already named are remembered per session, so a later turn in the same session is not held for
them again. Silent (exit 0) outside a canopy turn, and whenever the transcript or GitHub cannot
be read.
"""
import json
import os
import re
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from managed_children_guard import current_turn  # noqa: E402
from status_line_guard import last_assistant_text, presence  # noqa: E402

GH_TIMEOUT = 5
MAX_READ = 3
_CREATE = re.compile(r"\bgh\s+pr\s+create\b")
#: `gh pr create` prints the new PR's address on a line of its own.
_PR_LINE = re.compile(r"^\s*https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)\s*$", re.M)
_QUERY = ("query($o:String!,$n:String!,$p:Int!){repository(owner:$o,name:$n)"
          "{pullRequest(number:$p){state isDraft isInMergeQueue}}}")

#: A question about letting the change out: "Do you want me to put it live?", "Should I merge it?".
_ASKS_TO_SHIP = re.compile(r"\b(?:merg\w+|live|publish\w*|deploy\w*|releas\w+|ship|pull request|PR)\b[^.!?\n]*\?", re.I)
#: The same said without a question: "stays open until you say go", "waits for your OK", "say go and I'll merge it".
_SAY = r"(?:go(?: ahead)?|yes|ok(?:ay)?|the word|merge|ship|publish|deploy|put it live)"
_WAITS_FOR_THEM = re.compile(
    r"\bopen on purpose\b"
    r"|\b(?:once|when|until|after|before|unless) you(?:['’]ve| have)? (?:say|said|tell|told|give|gave|given|approved?|confirm(?:ed)?|agreed?|ok(?:ay)?|are happy|answer(?:ed)?)\b"
    r"|\b(?:wait(?:s|ing)?|need(?:s|ed)?|hold(?:s|ing)?|held)\b[^.!?\n]{0,40}\byour (?:go(?:-ahead| ahead)?|yes|ok(?:ay)?|approval|word|say-so)\b"
    r"|\byours to (?:approve|merge|decide)\b"
    r"|\b(?:say|reply|answer|(?:tell|ask) me to|give me) (?:with )?[\"“'*]*" + _SAY + r"\b", re.I)

REASON = (
    "canopy open_pr_guard: this session opened {what} still open and not in the merge queue:\n{rows}\n"
    "Nobody reviews it for you. For each, either\n"
    "  - merge or queue it (`gh pr merge`), then `canopy wait pr <n> --repo <owner>/<repo> --merged`,\n"
    "    or, with nothing left to do until then, `canopy wait pr <n> --repo <owner>/<repo> --merged --wake` and end the turn;\n"
    "  - close it if it is not wanted;\n"
    "  - or leave it open on purpose (you were told not to merge, or it needs a person's yes): say so, "
    "and who acts next, in your closing message and on the board task.\n"
    "This reminder fires once for each PR; it will not block the next stop."
)


def _blocks(rec):
    msg = rec.get("message") if isinstance(rec, dict) else None
    content = msg.get("content") if isinstance(msg, dict) else None
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def _text(content) -> str:
    if isinstance(content, list):
        return "\n".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    return str(content or "")


def opened(lines) -> list:
    """(owner, repo, number) of every PR a `gh pr create` call in this transcript made."""
    calls, prs = set(), []
    for line in lines:
        if "tool_result" not in line and "tool_use" not in line:
            continue
        try:
            blocks = _blocks(json.loads(line))
        except ValueError:
            continue
        for b in blocks:
            if b.get("type") == "tool_use":
                ti = b.get("input")
                if isinstance(ti, dict) and _CREATE.search(str(ti.get("command") or "")):
                    calls.add(b.get("id"))
            elif b.get("type") == "tool_result" and b.get("tool_use_id") in calls:
                prs += [m for m in _PR_LINE.findall(_text(b.get("content"))) if m not in prs]
    return prs


def left_open(pr) -> bool:
    """GitHub says this PR is open, not a draft and not queued. False when it cannot be read."""
    owner, repo, number = pr
    try:
        r = subprocess.run(["gh", "api", "graphql", "-f", "query=" + _QUERY, "-f", "o=" + owner,
                            "-f", "n=" + repo, "-F", "p=" + number], stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=GH_TIMEOUT)
        doc = json.loads(r.stdout)["data"]["repository"]["pullRequest"]
        return doc["state"] == "OPEN" and not doc["isDraft"] and not doc["isInMergeQueue"]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return False


def _seen_path(session_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", session_id)[:80] or "unknown"
    return os.path.join(tempfile.gettempdir(), "canopy-open-pr", safe)


def _seen(session_id: str) -> set:
    try:
        with open(_seen_path(session_id), encoding="utf-8") as fh:
            return set(fh.read().split())
    except OSError:
        return set()


def _remember(session_id: str, names) -> bool:
    path = _seen_path(session_id)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(names) + "\n")
        return True
    except OSError:
        return False


def name_of(pr) -> str:
    return "%s/%s#%s" % pr


def asked(data: dict, sid: str) -> bool:
    """The person is in the conversation and the closing message asks them whether to let it out, or says it waits for them."""
    here = presence(sid, root=current_turn.__globals__["CALLER_ROOT"])
    return bool(here and here.get("present")) and any(
        rx.search(last_assistant_text(data)) for rx in (_ASKS_TO_SHIP, _WAITS_FOR_THEM))


def decide(data: dict):
    sid = str(data.get("session_id") or "")
    path = data.get("transcript_path")
    if data.get("stop_hook_active") or not path or not current_turn(sid) or asked(data, sid):
        return None
    with open(path, encoding="utf-8", errors="replace") as fh:
        prs = opened(fh)
    seen = _seen(sid)
    # Newest first: an older one was read at an earlier stop.
    fresh = [pr for pr in reversed(prs) if name_of(pr) not in seen][:MAX_READ]
    names = [name_of(pr) for pr in fresh if left_open(pr)]
    if not names or not _remember(sid, names):
        return None
    return {"decision": "block", "reason": REASON.format(
        what="a PR that is" if len(names) == 1 else "%d PRs that are" % len(names),
        rows="\n".join("  - " + n for n in names))}


def main() -> int:
    try:
        data = json.load(sys.stdin)
        out = decide(data) if isinstance(data, dict) else None
        if out:
            print(json.dumps(out))
    except Exception:  # noqa: BLE001 — never wedge a session on a broken guard
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
