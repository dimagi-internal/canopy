"""Pull requests that look like the same change as the one in a clone: open now, or merged since its branch left main.

`plugins/canopy/hooks/same_work.py` asks this after a commit, a push and a `gh pr create`, and tells the agent what it finds. It is a note: nothing waits for it and nothing is refused.

A shared file alone is not named. In the last 60 merged pull requests of a busy repo a third shared one with another
that was going on, and nearly all of those did something else. So one of two things has to come with it: what
`dispatch_overlap.why_same` goes by (a finding, an issue, unusual words), or lines that both take out or both add, as
long as those are a fair part of the smaller change. With no file in common, only two that close one issue are named.

Read by `python -m orchestrator.same_change`, a question as JSON on stdin and the answer as JSON: starting the whole CLI
takes longer than the look. Standard library only.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from orchestrator import dispatch_overlap as overlap

#: The most time it may take, in seconds.
BUDGET_S = 4.0
#: The newest pull requests whose files are read, of the open ones and of those merged since.
MAX_EACH = 12
MAX_NAMED = 3
#: A line says something when it has this many letters and digits: `return None` stands everywhere.
_TELLING = 12
#: An import, or a name or a few in a list of them: two changes that need the same thing both touch it.
_IMPORT = re.compile(r"(?:from\s+\S+\s+import|import|#include|use)\b|(?:export\b.*|\})\s*from\s*['\"]|(?:const|let|var)\b.*=\s*require\("
                     r"|[\w$*]+(?:\s+as\s+[\w$]+)?(?:,\s*[\w$*]+(?:\s+as\s+[\w$]+)?)*,?$")
#: The lines alike are at least one in this many of the smaller change. Of 21 fixes written twice those that had any had one in
#: 13 or more; of nine pairs that only met in a file, eight had one in 33 or fewer.
_ONE_IN = 20
#: The unusual words that are enough beside a file in common. Fewer need a line alike too: without one they named 22
#: more of 600 pull requests, and not one more of 21 fixes written twice.
WORDS_ALONE = 3
#: The most added lines the repo is searched for.
_MAX_SOUGHT = 40
#: Lines tools and agents add to every message.
_TRAILER = re.compile(r"^(?:[A-Za-z]+(?:-[A-Za-z]+)+:\s.*|.*Generated with \[?Claude Code.*)$", re.M)
_ORIGIN = re.compile(r"github\.com[:/]+([\w.-]+/[\w.-]+?)(?:\.git)?/?$", re.I)


def _git(folder: str, *args: str) -> str:
    """What git printed, "" when it failed."""
    try:
        r = subprocess.run(["git", "-C", folder, *args], capture_output=True, text=True, errors="replace", timeout=3,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout if r.returncode == 0 else ""


def telling(patch: str, sign: str) -> dict:
    """The lines a patch adds ("+") or removes ("-") that say something: each without its indent, and as it stands."""
    lines = {" ".join(ln[1:].split()): ln[1:].strip() for ln in (patch or "").splitlines()
             if ln.startswith(sign) and not ln.startswith(f"{sign * 3} ")}
    return {ln: full for ln, full in lines.items() if len(re.sub(r"[\W_]", "", ln)) >= _TELLING and not _IMPORT.match(ln)}


def _held(folder: str, base: str, lines: dict) -> set:
    """Those of `lines` that stand somewhere in the repo at `base`; all of them when it cannot be searched."""
    sought = dict(list(lines.items())[:_MAX_SOUGHT])
    try:
        r = subprocess.run(["git", "-C", folder, "grep", "-hIF", "--no-color", *(a for ln in sought.values() for a in ("-e", ln)), base],
                           capture_output=True, text=True, errors="replace", timeout=2, stdin=subprocess.DEVNULL,
                           env={**os.environ, "GIT_NO_LAZY_FETCH": "1"})
    except (OSError, subprocess.SubprocessError):
        return set(lines)
    if r.returncode not in (0, 1):
        return set(lines)
    return (set(lines) - set(sought)) | {" ".join(ln.split()) for ln in r.stdout.splitlines()} & set(sought)


def read_clone(folder: str) -> "dict | None":
    """The change of the branch checked out in `folder`, None when there is none to compare or it is not GitHub's."""
    where = _ORIGIN.search(_git(folder, "remote", "get-url", "origin").strip())
    if not where:
        return None
    named = _git(folder, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD").strip()
    main = next((b for b in (named, "origin/main", "origin/master") if b and _git(folder, "rev-parse", "-q", "--verify", b)), "")
    base = _git(folder, "merge-base", "HEAD", main).strip() if main else ""
    if not base:
        return None
    patches = {}
    diff = _git(folder, "-c", "core.quotePath=false", "diff", "--no-color", "--no-ext-diff", "--no-renames", "--src-prefix=a/", "--dst-prefix=b/", base, "HEAD")
    for part in re.split(r"^diff --git ", diff, flags=re.M)[1:]:
        path = part.split("\n", 1)[0].rpartition(" b/")[2]
        if overlap._counts(path):
            patches[path] = part
    if not patches:
        return None
    return {"repo": where[1], "branch": _git(folder, "branch", "--show-current").strip(), "main": main.partition("/")[2],
            "base": base, "since": _git(folder, "show", "-s", "--format=%cI", base).strip(), "patches": patches,
            "text": _git(folder, "log", "--format=%B", f"{base}..HEAD"),
            "held": lambda lines: _held(folder, base, lines),
            "holds": lambda sha: bool(sha) and _git(folder, "merge-base", sha, "HEAD").strip() == sha}


def read_pull(repo: str, number: int, get, until: float) -> "dict | None":
    """The same of pull request `number` of `repo`, for one opened from a clone nobody knows the place of."""
    pr = get(f"repos/{repo}/pulls/{number}", until - time.monotonic()) or {}
    main, head = (pr.get("base") or {}).get("ref") or "", (pr.get("head") or {}).get("sha") or ""
    both = get(f"repos/{repo}/compare/{overlap.quote(main)}...{head}", until - time.monotonic()) or {} if main and head else {}
    base, commits = both.get("merge_base_commit") or {}, [c for c in both.get("commits") or [] if isinstance(c, dict)]
    patches = {f["filename"]: f.get("patch") or "" for f in both.get("files") or [] if overlap._counts(f["filename"])}
    if not base or not patches:
        return None
    return {"repo": repo, "branch": pr["head"]["ref"], "main": main, "base": base["sha"], "since": base["commit"]["committer"]["date"],
            "patches": patches, "text": "\n".join(c["commit"]["message"] for c in commits),
            # Whether the repo has a line already is not known here, so one alike is not enough.
            "held": lambda lines: set(lines) if len(lines) < 2 else set(),
            "holds": {c.get("sha") for c in commits}.__contains__}


def _why(mine: dict, brief, pr: dict, files: list, words: set) -> str:
    patches = {f.get("filename") or "": f.get("patch") or "" for f in files if isinstance(f, dict)}
    patches = {p: patch for p, patch in patches.items() if overlap._counts(p)}
    both = [p for p in mine["patches"] if p in patches]

    def alike(sign):
        theirs = {p: telling(patches[p], sign) for p in both}
        return {p: {ln: full for ln, full in telling(mine["patches"][p], sign).items() if ln in theirs[p]} for p in both}

    gone, new = ({p: lines for p, lines in alike(sign).items() if lines} for sign in "-+")
    if not gone and not new and len(overlap._unusual(words - overlap._path_words(both))) < WORDS_ALONE:
        words = set()
    why = overlap.why_same(brief, mine["repo"], pr, list(patches), words, named="as yours does", fewest=2)
    if why and (both or _both_close(brief, mine["repo"], pr)):
        return why

    def enough(found):
        size = min(sum(len(telling(patch, sign)) for patch in side.values() for sign in "+-") for side in (mine["patches"], patches))
        return sum(map(len, found)) * _ONE_IN >= size

    if gone and enough(gone.values()):
        return f"both of you change the same lines of {overlap._few(list(gone))}"
    lines = {ln: full for found in new.values() for ln, full in found.items()}
    if not lines or not enough([lines, *gone.values()]):
        return ""
    held = mine["held"](lines)
    new = {p: found.keys() - held for p, found in new.items() if found.keys() - held}
    return f"both of you add the same lines to {overlap._few(list(new))}" if new and enough([*new.values(), *gone.values()]) else ""


def _both_close(brief, repo: str, pr: dict) -> bool:
    """Whether both say they close one issue. "Part of #77" closes nothing: two parts of one job are two changes."""
    mine, theirs = ({int(n) for n in overlap._CLOSES.findall(text)} for text in (brief.text, f"{pr.get('title') or ''}\n{pr.get('body') or ''}"))
    return bool(mine & theirs & overlap.numbers_in(brief, repo))


def find(mine: dict, *, skip=(), get=None, until: float) -> list:
    """The pull requests that look like the same change as `mine`, a row each. `skip`: "owner/repo#N", not to be named."""
    def ask(path: str):
        try:
            return (get or overlap.gh_get)(f"repos/{mine['repo']}/{path}", until - time.monotonic())
        except overlap.GithubUnread:
            return None

    def key(pr):
        return f"{mine['repo']}#{pr['number']}".lower()

    skip = {s.lower() for s in skip}
    with ThreadPoolExecutor(8) as pool:
        asked = [pool.submit(ask, path) for path in (
            "pulls?state=open&sort=created&direction=desc&per_page=100", "pulls?state=closed&sort=updated&direction=desc&per_page=100",
            f"commits?sha={overlap.quote(mine['main'])}&since={overlap.quote(mine['since'])}&per_page=100")]
        opened, closed, landed = ([r for r in a.result() or [] if isinstance(r, dict)] for a in asked)
        closed = [p for p in closed if p.get("merged_at")]
        since = {c.get("sha") for c in landed} - {mine["base"]}
        own = [p for p in opened if (p.get("head") or {}).get("ref") == mine["branch"]]
        text = _TRAILER.sub("", "\n".join([mine["text"], *(f"{p.get('title') or ''}\n{p.get('body') or ''}" for p in own)]))
        brief = overlap.read_brief(text)._replace(files=tuple(mine["patches"]))
        others = [p for p in opened if overlap._is_ours(p, mine["repo"])][:MAX_EACH + len(own)]
        others += [p for p in closed if p.get("merge_commit_sha") in since][:MAX_EACH]
        others = [p for p in others if (p.get("head") or {}).get("ref") != mine["branch"] and key(p) not in skip
                  and (p.get("user") or {}).get("login") not in overlap._BOTS and not overlap.names_pr(brief, mine["repo"], p)]
        seen = Counter(w for p in closed for w in overlap._words(p.get("title")))
        files = [pool.submit(ask, f"pulls/{p['number']}/files?per_page=100") for p in others]
        rows = []
        for p, got in zip(others, files):
            words = overlap.shared_words(brief, p.get("title"), seen, len(closed), counted=bool(p.get("merged_at")))
            why = _why(mine, brief, p, got.result() or [], words)
            # A branch made on top of another holds that one's commits: its changes are in both.
            if why and not mine["holds"]((p.get("head") or {}).get("sha")):
                rows.append({"key": key(p), "url": p.get("html_url") or "", "title": overlap._line(p.get("title")), "why": overlap._line(why, 300),
                             "state": "merged" if p.get("merged_at") else "open", "when": p.get("merged_at") or p.get("created_at") or ""})
    return rows


def note(rows: list) -> str:
    """What the agent is told."""
    if not rows:
        return ""
    lines = [f"- {r['url']} ({'merged' if r['state'] == 'merged' else 'open since'} {overlap._ago(r['when'])}), \"{r['title']}\": {r['why']}."
             for r in rows[:MAX_NAMED]]
    return ("canopy: somebody else may have made this change already. Look at it before you go on:\n" + "\n".join(lines)
            + "\nIf it does what yours does, help that one and drop yours. If not, go on; where both change the same lines, the "
              "second to merge has a conflict. Nothing was stopped, and this is said once.")


def look(folder: str, skip=(), *, pull: str = "", get=None, budget: float = BUDGET_S) -> dict:
    """{"note": what to tell, "named": the pull requests in it}, for the clone in `folder` or, without one, the pull request
    `pull` (owner/repo#N); with "slow" when GitHub used up the time. Never raises, never takes longer than about `budget` seconds."""
    from orchestrator import trial

    if get is None and trial.mode() == "offline":
        return {"note": "", "named": []}
    until, box = time.monotonic() + budget, []

    def work():
        try:
            repo, _, number = pull.partition("#")
            mine = read_clone(folder) if folder else read_pull(repo, int(number), get or overlap.gh_get, until)
            box.append(find(mine, skip=skip, get=get, until=until) if mine else [])
        except Exception:  # noqa: BLE001 — a note is never worth an error
            pass
    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(budget + 0.3)
    rows = box[0][:MAX_NAMED] if box else []
    return {"note": note(rows), "named": [r["key"] for r in rows], **({"slow": True} if time.monotonic() >= until else {})}


def main() -> int:
    asked = json.load(sys.stdin)
    print(json.dumps(look(asked.get("folder") or "", asked.get("skip") or (), pull=asked.get("pull") or "")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
