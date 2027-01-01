#!/usr/bin/env python3
"""No ending a turn with a PR it opened still open and nothing carrying it.

Nobody reviews an agent's PR, so one left open is not waiting for anyone: it goes stale and
conflicts. `agent-core/turn.md` says a turn that opened a PR does not close without its merge
state read. This Stop hook reads the session's transcript for the PRs `gh pr create` made, asks
GitHub about each, and blocks the stop once when one is open, not a draft and not in the merge
queue. Auto-merge alone is not enough: it waits for checks that may fail after the turn is gone.
With `canopy wait pr <n> --merged --wake` set it is, and so with canopy-web's tool `watch_pull_request`: canopy starts the
conversation again when the PR merges, fails or gets stuck, so a PR it still waits for is not held (`waited_for`), and the
person is not told the same thing twice.

A turn that ends by asking a person who is in the conversation whether to merge or publish it, or by
telling them it waits for their word, is not held (`pr_words.told`): they already have what the reminder asks for, and
answering the reminder sent them the same thing twice. With nobody there a question reaches nobody, so that is still held;
a report that names the person's decision or the board card the PR waits for is not.

Holds a stop at most once per PR: `stop_hook_active` lets the next stop through, and the PRs
already named are remembered per session, so a later turn in the same session is not held for
them again. One that passed is remembered with its commit and with how much people had written by then:
a later reply about something else is not held for it. That ends with new commits, with an answer about the PR
(the "yes" that nobody acted on), and with a closing message that says the work is done. Silent (exit 0) outside a canopy turn, and whenever the transcript or GitHub cannot
be read.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from managed_children_guard import current_turn  # noqa: E402
from pr_words import answers, claims_done, told  # noqa: E402
from status_line_guard import last_assistant_text, presence  # noqa: E402

GH_TIMEOUT = 5
MAX_READ = 3
_CREATE = re.compile(r"\bgh\s+pr\s+create\b")
#: `gh pr create` prints the new PR's address on a line of its own.
_PR_LINE = re.compile(r"^\s*https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)\s*$", re.M)
#: Without `--wake` too: a second wait in a turn sets the wake-up itself.
_WAKE = re.compile(r"\bcanopy\s+wait\s+(?:pr|deploy)\b")
#: What `canopy wait` prints once canopy waits for the PR (`src/orchestrator/wait_cli.py`).
_WAITS = re.compile(r"^\s*https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+): canopy waits for it until (\S+)\s*$", re.M)
#: The same when canopy-web says there is nothing to wait for. It has taken back a wait set earlier, and the PR may be open still.
_NO_WAIT = re.compile(r"^\s*https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+): (?:merged|closed|conflict|check_failed)\s*$", re.M)
_NO_WAKE_UP = "canopy sets no wake-up for this ("
_WAITED_PR = re.compile(r"\bcanopy\s+wait\s+(?:pr|deploy)\b[^;&|\n]*?\s(\d+)\b")
#: canopy's message when that wait has ended (canopy-web `apps/canopy_sessions/pr_watches.py`), and what it adds for a second one.
_WAIT_OVER = re.compile(r"(?:Automatic message from canopy: the wait you set here is over|Another wait you set here is over too)\. "
                        r"https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)")
#: canopy-web's own tools for it, whatever the server is called (`apps/canopy_sessions/pr_watch_api.py`). `wake_me_later`
#: and `watch_workflow_run` are not here: a time and a run name no PR, so they end whatever becomes of this one.
_WATCH_TOOL = re.compile(r"mcp__.+__(watch_pull_request|stop_watching_pull_request|saw_pull_request)")
_PR_LINK = re.compile(r"https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)")
#: What a wait may be for. Both also end when the PR is closed, conflicts, fails a check it must pass or leaves the queue.
_UNTIL = ("merged", "deployed")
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


def _same(owner, repo, number) -> tuple:
    return owner.lower(), repo.lower(), number   # canopy-web keeps a repository's name in lower case


def _is_ahead(when: str) -> bool:
    try:
        return datetime.fromisoformat(when.replace("Z", "+00:00")) > datetime.now(timezone.utc)
    except (ValueError, TypeError):
        return False


def _by_command(command: str, said: str, waits: dict) -> None:
    """What the answer of a `canopy wait` changes in ``waits``."""
    for m in _NO_WAIT.findall(said):
        waits.pop(_same(*m), None)
    if _NO_WAKE_UP in said:
        numbers = set(_WAITED_PR.findall(command))
        for pr in [pr for pr in waits if pr[2] in numbers]:
            del waits[pr]
    waits.update((_same(*m[:3]), m[3]) for m in _WAITS.findall(said))


def _by_tool(tool: str, asked: dict, said: str, waits: dict) -> None:
    """The same for one of canopy-web's tools. An answer that is no JSON object is a refusal, which changes nothing."""
    try:
        answer = json.loads(said)
    except ValueError:
        return
    if not isinstance(answer, dict):
        return
    if tool != "watch_pull_request":
        # After a stop there is no wait, whether there was one or not. `saw` may leave one for the deploy as it is.
        if answer.get("stopped") is True or (tool == "stop_watching_pull_request" and answer.get("stopped") is False):
            owner, _, repo = str(asked.get("repo") or "").strip().partition("/")
            waits.pop(_same(owner, repo, str(asked.get("number"))), None)
        return
    link = _PR_LINK.fullmatch(str(answer.get("link") or ""))
    if not link:
        return
    waits.pop(_same(*link.groups()), None)      # a new answer takes the place of the wait there was, also "nothing to wait for"
    if answer.get("watching") is True and answer.get("until") in _UNTIL:
        waits[_same(*link.groups())] = str(answer.get("expires_at"))


def waited_for(lines) -> set:
    """The PRs canopy will start this conversation again for: a wait was set here, and has neither ended nor run out."""
    calls, waits = {}, {}
    for line in lines:
        if "canopy" not in line and "tool_result" not in line and "pull_request" not in line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        blocks = _blocks(rec)
        for b in blocks:
            if b.get("type") == "tool_use":
                ti = b.get("input")
                if not isinstance(ti, dict):
                    continue
                tool = _WATCH_TOOL.fullmatch(str(b.get("name") or ""))
                if tool:
                    calls[b.get("id")] = (_by_tool, tool[1], ti)
                elif _WAKE.search(str(ti.get("command") or "")):
                    calls[b.get("id")] = (_by_command, str(ti["command"]))
            elif b.get("type") == "tool_result" and b.get("tool_use_id") in calls:
                read, *asked = calls[b["tool_use_id"]]
                read(*asked, _text(b.get("content")), waits)
        if waits and not any(b.get("type") == "tool_result" for b in blocks):
            for said in written([line]):
                for m in _WAIT_OVER.findall(said):
                    waits.pop(_same(*m), None)
    return {pr for pr, until in waits.items() if _is_ahead(until)}


def written(lines) -> list:
    """What people wrote in this transcript, in order: prompts, and messages sent while the agent worked."""
    said = []
    for line in lines:
        if '"user"' not in line and "queued_command" not in line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict) or any(rec.get(k) for k in ("isMeta", "isCompactSummary", "isSidechain")):
            continue
        sent = rec.get("attachment")
        if isinstance(sent, dict) and sent.get("type") == "queued_command":
            content = sent.get("prompt") if sent.get("commandMode") in (None, "prompt") else None
        elif rec.get("type") == "user" and not any(b.get("type") == "tool_result" for b in _blocks(rec)):
            content = (rec.get("message") or {}).get("content")
        else:
            continue
        text = _text(content).strip()
        if text and not text.startswith(("<task-notification", "<system-reminder")):
            said.append(text)
    return said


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


def _seen(session_id: str) -> list:
    """What earlier stops wrote, oldest first: a PR's name when it was held, name@commit@messages when it passed."""
    try:
        with open(_seen_path(session_id), encoding="utf-8") as fh:
            return fh.read().split()
    except OSError:
        return []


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
        lines = fh.readlines()
    prs = opened(lines)
    seen = _seen(sid)
    carried = waited_for(lines) if prs else set()
    fresh = [pr for pr in reversed(prs) if name_of(pr) not in seen and _same(*pr) not in carried]
    text = last_assistant_text(data) if fresh else ""
    people = written(lines) if fresh else []
    # The commit of each PR whose pass still stands: nobody has answered about it since, and nothing is called done.
    stands = {}
    for name, head, count in (s.split("@") for s in seen if s.count("@") == 2):
        stands[name] = (head, int(count))
    stands = {name_of(pr): stands[name_of(pr)][0] for pr in fresh if name_of(pr) in stands
              and not claims_done(text, pr, prs)
              and not any(answers(said, pr, prs) for said in people[stands[name_of(pr)][1]:])}
    # Newest first, and before those whose pass stands, which are read only for new commits.
    fresh = sorted(fresh, key=lambda pr: name_of(pr) in stands)[:MAX_READ]
    here = presence(sid, root=current_turn.__globals__["CALLER_ROOT"]) or {}
    names, passed = [], []
    for pr in fresh:
        head = left_open(pr)
        if head is None or stands.get(name_of(pr)) == head:
            continue
        if told(text, pr, prs, bool(here.get("present"))):
            passed.append(f"{name_of(pr)}@{head}@{len(people)}")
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
