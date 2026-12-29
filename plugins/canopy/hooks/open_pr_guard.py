#!/usr/bin/env python3
"""No ending a turn with a PR it opened still open and nothing carrying it.

Nobody reviews an agent's PR, so one left open is not waiting for anyone: it goes stale and
conflicts. `agent-core/turn.md` says a turn that opened a PR does not close without its merge
state read. This Stop hook reads the session's transcript for the PRs `gh pr create` made, asks
GitHub about each, and blocks the stop once when one is open, not a draft and not in the merge
queue. Auto-merge alone is not enough: it waits for checks that may fail after the turn is gone.

A turn that ends by asking a person who is in the conversation whether to merge or publish it, or by
telling them it waits for their word, is not held (`pr_words.told`): they already have what the reminder asks for, and
answering the reminder sent them the same thing twice. With nobody there a question reaches nobody, so that is still held;
a report that names the person's decision or the board card the PR waits for is not.

Holds a stop at most once per PR: `stop_hook_active` lets the next stop through, and the PRs
already named are remembered per session, so a later turn in the same session is not held for
them again. One that passed is remembered with its commit: a later reply about something else is
not held for it, unless it has new commits. Silent (exit 0) outside a canopy turn, and whenever the transcript or GitHub cannot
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
from pr_words import told  # noqa: E402
from status_line_guard import last_assistant_text, presence  # noqa: E402

GH_TIMEOUT = 5
MAX_READ = 3
_CREATE = re.compile(r"\bgh\s+pr\s+create\b")
#: `gh pr create` prints the new PR's address on a line of its own.
_PR_LINE = re.compile(r"^\s*https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)\s*$", re.M)
_QUERY = ("query($o:String!,$n:String!,$p:Int!){repository(owner:$o,name:$n)"
          "{pullRequest(number:$p){state isDraft isInMergeQueue headRefOid}}}")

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


def left_open(pr):
    """The PR's last commit when GitHub says it is open, not a draft and not queued. None otherwise, or when it cannot be read."""
    owner, repo, number = pr
    try:
        r = subprocess.run(["gh", "api", "graphql", "-f", "query=" + _QUERY, "-f", "o=" + owner,
                            "-f", "n=" + repo, "-F", "p=" + number], stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=GH_TIMEOUT)
        doc = json.loads(r.stdout)["data"]["repository"]["pullRequest"]
        waits = doc["state"] == "OPEN" and not doc["isDraft"] and not doc["isInMergeQueue"]
        return str(doc.get("headRefOid") or "") if waits else None
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return None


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


def decide(data: dict):
    sid = str(data.get("session_id") or "")
    path = data.get("transcript_path")
    if data.get("stop_hook_active") or not path or not current_turn(sid):
        return None
    with open(path, encoding="utf-8", errors="replace") as fh:
        prs = opened(fh)
    seen = _seen(sid)
    # Newest first, and before those that passed at an earlier stop, which are read only for new commits.
    fresh = [pr for pr in reversed(prs) if name_of(pr) not in seen]
    passed_once = {s.partition("@")[0] for s in seen if "@" in s}
    fresh = sorted(fresh, key=lambda pr: name_of(pr) in passed_once)[:MAX_READ]
    here = presence(sid, root=current_turn.__globals__["CALLER_ROOT"]) or {}
    text = last_assistant_text(data) if fresh else ""
    names, passed = [], []
    for pr in fresh:
        head = left_open(pr)
        if head is None or f"{name_of(pr)}@{head}" in seen:
            continue
        if told(text, pr, prs, bool(here.get("present"))):
            passed.append(f"{name_of(pr)}@{head}")
        else:
            names.append(name_of(pr))
    if passed:
        _remember(sid, passed)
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
