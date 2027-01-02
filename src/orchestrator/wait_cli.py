"""`canopy wait pr|run|deploy|plugin` — one bounded wait on GitHub: the state table and a verdict.

An agent waits for CI in steps the prompt cache survives (`plugins/canopy/hooks/sleep_cap_guard.py`):
one foreground call of at most 270 s, then another if it is not done. This is that call, so nobody
writes the polling loop by hand. It reads, never merges.

    canopy wait pr 42             until every check has finished
    canopy wait pr 42 --merged    until the PR is merged, or nothing will merge it
    canopy wait run 1234567       until a workflow run has finished
    canopy wait deploy 42         until a deploy that carries that merged PR has finished, whichever run that is
    canopy wait plugin 1.2.3      is that canopy plugin version (or later) on this machine? Reads once
    canopy wait pr 42 --merged --wake   (deploy and run too) end your turn instead: canopy starts this conversation again when it is over
    canopy wait time 15                 the same for anything else that takes a while: again in 15 minutes

In an agent's turn a second wait on the same merge, deploy or run reads once and, not settled, does what `--wake` does (`Held`).

Exit: 0 settled and good · 1 settled and not good (a check failed, the PR closed or fell out of the
merge queue or is unmergeable in it, it conflicts with its base branch or must be brought up to date with it, a required check failed under
auto-merge or never started, the run failed) · 3 not settled yet, run it again · 4 GitHub could not be read.
A PR with no checks at all is never 0: no checks is also what a dropped event looks like
(agent-core/shipping.md Step 0). It is 3 for the first minutes after a push, then 1. Good also needs every workflow run on the head commit finished and
every check the base branch requires present. A bad verdict ends with the failed jobs' own error lines.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote

import click

DEFAULT_WAIT = 240
MAX_WAIT = 270
DEPLOY = "deploy-labs.yml"
INTERVAL = 15
#: After this long, read half as often: every session on the account shares one hourly GitHub allowance.
SLOW_AFTER = 60
#: A merge queue takes minutes, and each look at it asks GitHub twice, so a merge is read half as often as checks are.
MERGE_INTERVAL = 30
#: How long after a push a check may still be about to start.
START_GRACE = timedelta(minutes=5)
BAD, NOT_YET, UNREADABLE = 1, 3, 4
_FAILED = {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "STARTUP_FAILURE", "ACTION_REQUIRED"}
#: A commit status that has not reported yet. A check run still going has no conclusion at all.
_RUNNING = {"PENDING", "EXPECTED"}
#: Where the PR stands, and where its branch does: GitHub moves the first a moment after a push moved the second.
_PUSHED = "mergedAt headRefOid headRefName headRef{target{oid}} headRepository{nameWithOwner}"
_MERGE_QUERY = ("query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name)"
                "{pullRequest(number:$number){state isDraft mergeable mergeStateStatus isMergeQueueEnabled baseRefName " + _PUSHED +
                " isInMergeQueue "
                "autoMergeRequest{enabledAt} commits(last:1){nodes{commit{committedDate}}} "
                "timelineItems(itemTypes:[REMOVED_FROM_MERGE_QUEUE_EVENT],last:1){nodes{"
                "...on RemovedFromMergeQueueEvent{createdAt reason beforeCommit{statusCheckRollup{contexts(first:100){"
                "nodes{...on CheckRun{name conclusion detailsUrl}}}}}}}}}}}")
#: Everything on the PR's last commit, in one request (`gh pr checks` makes four). A check suite with a
#: workflow run says a run is going before any of its checks exist. `rules` and `refUpdateRule` are the
#: two places a required check is set (a ruleset, classic branch protection).
_HEAD_CHECKS_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name)"
    "{pullRequest(number:$number){" + _PUSHED + " state mergeable createdAt updatedAt baseRefName baseRef{refUpdateRule{requiredStatusCheckContexts} "
    "rules(first:100){nodes{parameters{...on RequiredStatusChecksParameters{requiredStatusChecks{context}}}}}} "
    "commits(last:1){nodes{commit{oid checkSuites(first:100){nodes{createdAt status workflowRun{workflow{name}}}} "
    "statusCheckRollup{state contexts(first:100){totalCount nodes{"
    "...on CheckRun{name conclusion startedAt detailsUrl isRequired(pullRequestNumber:$number) "
    "checkSuite{workflowRun{event workflow{name}}}}"
    "...on StatusContext{context state targetUrl isRequired(pullRequestNumber:$number)}}}}}}}}}}")

#: The checks on the commit the merge queue is testing now: the PR merged with main.
_QUEUE_CHECKS_QUERY = ("query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name)"
                       "{pullRequest(number:$number){id commits(last:1){nodes{commit{oid committedDate}}} "
                       "mergeQueueEntry{state headCommit{committedDate statusCheckRollup{contexts(first:100){"
                       "nodes{...on CheckRun{name conclusion detailsUrl}}}}}}}}}")

#: Which merged PRs brought the commits of this one.
_BUILT_ON_QUERY = ("query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name)"
                   "{pullRequest(number:$number){commits(last:100){nodes{commit{oid associatedPullRequests(first:5){"
                   "nodes{number state}}}}}}}}")

#: (verdict or None while it is unsettled, the text to print)
Reading = tuple[Optional[int], str]


class Unreadable(Exception):
    """GitHub did not answer the question."""


class SignInRefused(Unreadable):
    """GitHub refused the token itself, so asking again with it cannot help."""

    def __init__(self):
        super().__init__("GitHub refused this session's sign-in (401 Bad credentials): its token has expired or "
                         "was revoked. `gh auth status` says which token that is")


class RateLimited(Unreadable):
    """The account's allowance is used up, so asking again before it resets only gets refused.
    ``rest_has_room``: it is the GraphQL allowance, and the REST one, counted apart, is not used up."""

    def __init__(self, said: str):
        self.which, self.rest_has_room = _which_limit()
        rest = (" GitHub's REST side has its own limit, with room: `gh api repos/OWNER/REPO/pulls/N` reads a PR, `gh api "
                "repos/OWNER/REPO/pulls -f title=... -f head=BRANCH -f base=main -F body=@FILE` opens one."
                if self.rest_has_room else "")
        super().__init__(f"{self.which}. Every session on this GitHub account shares it, so stop reading until then.{rest} "
                         f"GitHub said: {said[:200]}")


def _which_limit() -> tuple[str, bool]:
    """The used-up allowance and when it resets, and whether REST still has room. Asking costs nothing against any limit."""
    try:
        r = subprocess.run(["gh", "api", "rate_limit"], capture_output=True, text=True, timeout=30)
        resources = json.loads(r.stdout)["resources"]
        used_up = {n: d for n, d in resources.items() if not d["remaining"]}
        rest_has_room = "graphql" in used_up and "core" not in used_up
        name = "graphql" if rest_has_room else max(used_up, key=lambda n: used_up[n]["reset"])
        spent = used_up[name]
        at = datetime.fromtimestamp(spent["reset"], timezone.utc)
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return "GitHub is refusing requests for now (its short-term limit on too many at once): wait a few minutes", False
    return f"GitHub's hourly `{name}` limit is used up ({spent['limit']} requests): it resets at {at:%H:%M} UTC", rest_has_room


#: GitHub's words for a token it does not accept at all (401).
_BAD_TOKEN = "Bad credentials"


def _is_rate_limit(said: str) -> bool:
    return "rate limit" in said.lower()


def gh_json(args: list, timeout: float = 30):
    try:
        r = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Unreadable(str(exc)) from exc
    try:
        doc = json.loads(r.stdout)
    except ValueError:
        said = (r.stderr or r.stdout).strip()
        if _BAD_TOKEN in said:
            raise SignInRefused() from None
        if _is_rate_limit(said):
            raise RateLimited(said) from None
        raise Unreadable(said[:300] or f"gh exited {r.returncode}") from None
    # `gh api` prints GitHub's refusal on stdout as JSON, which would read as an answer with nothing in it.
    if isinstance(doc, dict) and doc.get("message") == _BAD_TOKEN:
        raise SignInRefused()
    if isinstance(doc, dict):
        refusals = [str(doc.get("message") or ""), *(str(e.get("message") or "") for e in doc.get("errors") or [])]
        if limited := next(filter(_is_rate_limit, refusals), ""):
            raise RateLimited(limited)
    return doc


#: What GitHub says when a token may not read check runs. A fine-grained PAT cannot be granted
#: Checks at all, so for an agent lent one, statusCheckRollup is always refused. GitHub ends the sentence
#: "personal access token" for a PAT and "integration" for a GitHub App.
_TOKEN_REFUSED = "Resource not accessible by "


def _rows_from_actions(number: int, repo: str) -> tuple[list, str, Reading]:
    """The PR head's workflow runs and commit statuses, as rows, what was read, and `_last_push`. A fine-grained token can be given both;
    one refused the statuses still has its runs, and the answer says the statuses were not read;
    one that was not given Actions is Unreadable, never a PR with no runs. Check runs posted by other
    GitHub Apps are not in either."""
    pr = _view(number, repo, "state,mergedAt,baseRefName,headRefOid,headRefName,headRepository,headRepositoryOwner")
    sha, push = pr["headRefOid"], _last_push(number, pr, repo)
    where = repo or "{owner}/{repo}"   # gh fills the placeholders from the checkout
    listed = gh_json(["api", f"repos/{where}/actions/runs?head_sha={sha}&per_page=100"])
    if "workflow_runs" not in listed:       # `gh api` prints a refusal as JSON on stdout
        raise Unreadable(f"its workflow runs: {str(listed.get('message') or 'no answer')[:300]}")
    runs = listed["workflow_runs"] or []
    answer = gh_json(["api", f"repos/{where}/commits/{sha}/status"])
    statuses = answer.get("statuses") or []
    read = ("Actions runs only: this token may not read check runs or commit statuses" if "statuses" not in answer
            else "Actions runs + commit statuses: this token may not read check runs")
    rows = []
    for run in runs:
        if run.get("status") != "completed" or not run.get("conclusion"):       # over, and not said yet how
            rows.append({"name": run.get("name"), "state": (run.get("status") or "PENDING").upper(), "bucket": "pending",
                         "run": run})
        else:
            c = (run.get("conclusion") or "").lower()
            bucket = "pass" if c == "success" else "skipping" if c in ("skipped", "neutral") else "cancel" if c == "cancelled" else "fail"
            rows.append({"name": run.get("name"), "state": c.upper() or "UNKNOWN", "bucket": bucket, "run": run})
    for s in statuses:
        state = s.get("state") or "pending"
        bucket = {"success": "pass", "pending": "pending"}.get(state, "fail")
        rows.append({"name": s.get("context"), "state": state.upper(), "bucket": bucket, "url": s.get("target_url")})
    return rows, read, push


def _git(*args: str) -> str:
    """What a git read in this folder printed; "" when it failed."""
    try:
        r = subprocess.run(["git", *args], capture_output=True, text=True, timeout=30,
                           env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def _remote_of(pr: dict) -> str:
    """The remote of this folder that the PR's branch is pushed to, or ""."""
    source = pr.get("headRepository") or {}
    source = source.get("nameWithOwner") or f"{(pr.get('headRepositoryOwner') or {}).get('login')}/{source.get('name')}"
    remote = re.search(rf"^(\S+)\t\S*[/:]{re.escape(source)}(?:\.git)?/? \(push\)$", _git("remote", "-v"), re.M | re.I)
    return remote[1] if remote else ""


def _folder(pr: dict) -> Optional[tuple[str, str, str]]:
    """(its commit, the remote the PR's branch is on, what to call it) when this folder holds the PR's work: it is on that
    branch, on one that tracks it, or on no branch with commits on top of the PR's that are no other branch's. Else None:
    a branch of another name on top of it is the next change."""
    head, branch = pr.get("headRefOid") or "", pr.get("headRefName") or ""
    if not branch or not (mine := _git("rev-parse", "HEAD")):
        return None
    if not (remote := _remote_of(pr)):
        return None
    on = _git("branch", "--show-current")
    if on:
        tracks = _git("config", f"branch.{on}.merge")
        return (mine, remote, on) if branch == on or tracks == f"refs/heads/{branch}" else None
    if mine == head or _git("merge-base", head, mine) != head:
        return None
    others = [line.split("\t")[1] for line in _git("ls-remote", "--heads", remote).splitlines() if line.startswith(mine)]
    return None if others and f"refs/heads/{branch}" not in others else (mine, remote, "HEAD")


def _compared(head: str, sha: str, repo: str) -> str:
    """How GitHub relates ``sha`` to the PR's head: "behind" when the PR contains it, "404" when GitHub never had it. Only
    that last one proves it was not pushed: a commit GitHub knows and the PR lacks may be from before the branch was
    rewritten elsewhere, and pushing it would put old work over newer."""
    return str(gh_json(["api", f"repos/{repo or '{owner}/{repo}'}/compare/{head}...{sha}?per_page=1"]).get("status"))


def _last_push(number: int, pr: dict, repo: str) -> Reading:
    """Is the PR, as GitHub shows it, at the commit last pushed? What is read of it is about an older one otherwise.
    (0, "") when it is, or nothing says it is not. None: GitHub is still taking the push in. BAD: this folder holds the
    PR's work, with commits that were never pushed (or whose push was refused); for a merged PR, that it merged without."""
    head, state = pr.get("headRefOid") or "", pr.get("state")
    if state == "CLOSED":
        return 0, ""
    late = f"PR #{number}: GitHub has not taken in the last push yet: it still shows {head[:9]}, not "
    pushed = ((pr.get("headRef") or {}).get("target") or {}).get("oid") or head
    if pushed != head and state != "MERGED":
        return None, late + pushed[:9]
    if not (folder := _folder(pr)) or folder[0] == head:
        return 0, ""
    mine, remote, name = folder
    if (how := _compared(head, mine, repo)) in ("behind", "identical"):
        return 0, ""
    if state != "MERGED" and _git("ls-remote", remote, f"refs/heads/{pr['headRefName']}").split()[:1] == [mine]:
        return None, late + mine[:9]
    if how != "404":
        return 0, ""
    if state == "MERGED":
        return _left_out(number, pr, remote, repo)
    what = ("Push them" if _git("merge-base", head, mine) == head else
            "The PR has commits this folder lacks, so don't force: fetch its branch and put yours on top")
    return BAD, (f"PR #{number} is at {head[:9]}, and this folder's {name} at {mine[:9]}, which is not pushed (was the push "
                 f"refused?): this is not about your last commits. {what}. To go on with the PR as it is, run this in "
                 "another folder, with --repo")


def _left_out(number: int, pr: dict, remote: str, repo: str) -> Reading:
    """This folder's newest commits, never sent to GitHub, that a merged PR went without. Not those made after the merge, nor what came from the base branch."""
    known = [ref for ref in (pr["headRefOid"], f"refs/remotes/{remote}/{pr.get('baseRefName')}")
             if _git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")]
    merged = datetime.fromisoformat(pr["mergedAt"].replace("Z", "+00:00")).timestamp() if pr.get("mergedAt") else 0
    rows = [line.split() for line in _git("log", "--no-merges", "--format=%H %ct", "HEAD", *(["--not", *known] if known else ["-1"])
                                          ).splitlines()]
    missing = []
    for sha, made in rows[:20]:
        if _compared(pr["headRefOid"], sha, repo) != "404":
            break       # what is below a commit GitHub has, it has too
        if int(made) <= merged:
            missing.append(sha)
    if not missing:
        return 0, ""
    return BAD, (f"PR #{number} merged WITHOUT {len(missing)} of this folder's commits, which never reached it (was the push refused?): "
                 f"{', '.join(sha[:9] for sha in missing[:5])}. Put them on a new branch from the base and open another PR")


def _bucket(state: str) -> str:
    return ("pass" if state == "SUCCESS" else "skipping" if state in ("SKIPPED", "NEUTRAL") else
            "fail" if state in _FAILED else "pending")


def merged_below(number: int, repo: str) -> Optional[tuple[int, str, bool]]:
    """(the merged PR this one was built on, the last of this PR's commits that is that one's, is it the last of all), or None."""
    commits = ((_pull_request(_BUILT_ON_QUERY, number, repo).get("commits")) or {}).get("nodes") or []
    last = None
    for c in (n["commit"] for n in commits):
        for other in (c.get("associatedPullRequests") or {}).get("nodes") or []:
            if other["number"] != number and other["state"] == "MERGED":
                last = other["number"], c["oid"]
    return (*last, last[1] == commits[-1]["commit"]["oid"]) if last else None


def open_with(number: int, repo: str, commits: set[str]) -> list[int]:
    """The other open PRs that hold any of these commits of this PR."""
    nodes = ((_pull_request(_BUILT_ON_QUERY, number, repo).get("commits")) or {}).get("nodes") or []
    return sorted({other["number"] for c in (n["commit"] for n in nodes) if c["oid"] in commits
                   for other in (c.get("associatedPullRequests") or {}).get("nodes") or []
                   if other["number"] != number and other["state"] == "OPEN"})


def rebase_by_hand(base: str, last: str) -> str:
    """The raw form of `canopy queue restack`."""
    return f"git fetch origin {base} && git rebase --onto origin/{base} {last} && git push --force-with-lease"


def _built_on(number: int, pr: dict, repo: str) -> str:
    """For a PR that conflicts because it was built on another, merged since as one squashed commit: how to leave that
    one's commits out. "" when it was not, or that cannot be read."""
    try:
        below = merged_below(number, repo)
    except Unreadable:
        return ""
    if not below or below[2]:
        return ""
    base = pr.get("baseRefName") or "main"
    return (f"\n  It was built on #{below[0]}, which is merged as one new commit, and still carries that PR's old ones. Don't merge "
            f"{base} in; move only its own commits over and push them, in a checkout of the repo:\n  canopy queue restack {number}"
            f"{f' --repo {repo}' if repo else ''}\n  By hand, if that refuses: {rebase_by_hand(base, below[1])}")


def _conflict(number: int, pr: dict, repo: str) -> str:
    """The one line for a PR that conflicts with its base, or "". GitHub starts no CI on one and never merges it."""
    if pr.get("state") in ("MERGED", "CLOSED") or pr.get("mergeable") != "CONFLICTING":
        return ""
    return (f"PR #{number}: conflicts with {pr.get('baseRefName') or 'its base branch'}, so it cannot merge and GitHub "
            "starts no CI on it. " + (_built_on(number, pr, repo).lstrip() or "Merge the base branch in, resolve, push"))


class Head:
    """What GitHub knows about the PR's last commit: its checks (the newest run of each), the workflow runs
    that have not finished, and the checks the base branch requires that have not appeared."""

    def __init__(self, pr: dict):
        commit = ((next(iter((pr.get("commits") or {}).get("nodes") or []), None) or {}).get("commit")) or {}
        self.sha = (commit.get("oid") or "")[:9]
        # A check run again as a new run leaves the old one listed: only the newest of each counts. Two
        # workflows, or one workflow's push and pull_request runs, may each have a check of the same name.
        rollup = commit.get("statusCheckRollup") or {}
        contexts = rollup.get("contexts") or {}
        newest: dict = {}
        for c in filter(None, contexts.get("nodes") or []):
            c["name"] = c.get("name") or c.get("context")
            run = (c.get("checkSuite") or {}).get("workflowRun") or {}
            c["workflow"] = (run.get("workflow") or {}).get("name")
            key = (c["name"], c["workflow"], run.get("event"))
            if key not in newest or (c.get("startedAt") or "") >= (newest[key].get("startedAt") or ""):
                newest[key] = c
        self.checks = list(newest.values())
        for c in self.checks:
            c["state"] = c.get("conclusion") or c.get("state") or "PENDING"
        # More checks than one page: GitHub's own sum of them all still says whether any is unfinished or failed.
        if (contexts.get("totalCount") or 0) > len(contexts.get("nodes") or []) and rollup.get("state") != "SUCCESS":
            self.checks.append({"name": "one of the checks beyond the first 100", "state": rollup.get("state") or "PENDING"})
        # Merging ends an app's check that is still going: one the base does not require says nothing of a merged PR.
        cut_off = [c for c in self.checks
                   if pr.get("state") == "MERGED" and c["state"] == "CANCELLED" and not c.get("isRequired")]
        self.cut_off = sorted(c["name"] for c in cut_off)
        self.failed = [c for c in self.checks if c["state"] in _FAILED and c not in cut_off]
        suites = (commit.get("checkSuites") or {}).get("nodes") or []
        pending = [c for c in self.checks if _bucket(c["state"]) == "pending"]
        # A suite with no workflow run belongs to an app that may never report, so only runs count.
        unfinished = {((s["workflowRun"].get("workflow") or {}).get("name") or "a workflow")
                      for s in suites if s.get("workflowRun") and s.get("status") != "COMPLETED"}
        self.running = [c["name"] for c in pending] + [
            f"{name} (workflow run not finished)" for name in unfinished - {c.get("workflow") for c in pending}]
        base = pr.get("baseRef") or {}
        required = set((base.get("refUpdateRule") or {}).get("requiredStatusCheckContexts") or [])
        for rule in (base.get("rules") or {}).get("nodes") or []:
            for check in ((rule or {}).get("parameters") or {}).get("requiredStatusChecks") or []:
                required.add(check["context"])
        self.missing = sorted(required - {c["name"] for c in self.checks}) if pr.get("state", "OPEN") == "OPEN" else []
        # GitHub opens a commit's check suites when it is pushed; the commit's own date is when it was made.
        # With no suite to date it by, the PR's last change is never before the push.
        pushed = (max(min(s.get("createdAt") or "" for s in suites), pr.get("createdAt") or "") if suites
                  else pr.get("updatedAt") or "")
        overdue = bool(not self.running and pushed
                       and _now() - datetime.fromisoformat(pushed.replace("Z", "+00:00")) > START_GRACE)
        self.never_started = bool(self.missing) and overdue
        self.no_ci = not self.checks and overdue

    def missing_line(self) -> str:
        names = ", ".join(self.missing)
        if self.never_started:
            return (f"  required checks never started on {self.sha}: {names}. Start them: "
                    "git commit --allow-empty -m 'Start CI', then push")
        return f"  required checks not started yet: {names}" if self.missing else ""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _failed_line(c: dict) -> str:
    return (f"  {c['state']}{' (required)' if c.get('isRequired') else ''}: "
            f"{c['name']}  {c.get('detailsUrl') or c.get('targetUrl') or ''}").rstrip()


def read_checks(number: int, repo: str) -> Reading:
    via, extra, verdict, push = "", [], 0, (0, "")
    try:
        pr = _pull_request(_HEAD_CHECKS_QUERY, number, repo, checks=True, rest=True)
        if not pr:
            raise Unreadable(f"PR #{number} not found")
        push = _last_push(number, pr, repo)
        if push[0] is None:
            return push
        if conflict := _conflict(number, pr, repo):
            return BAD, conflict
        via = f" ({pr['over_rest']})" if pr.get("over_rest") else ""
        head = Head(pr)
        rows = [{"name": c["name"], "state": c["state"], "bucket": _bucket(c["state"])} for c in head.checks]
        extra = [_failed_line(c) for c in head.failed]
        if head.running:
            verdict = None
            extra.append(f"  still running: {', '.join(sorted(head.running))}")
        elif head.failed:
            verdict = BAD
        elif head.missing:
            verdict = BAD if head.never_started else None
        elif head.no_ci:
            verdict = BAD
            extra.append(f"  its last push ({head.sha}) was over {START_GRACE.seconds // 60} minutes ago and nothing is running: "
                         "waiting will not start any. No CI covers this change: nothing to wait for. "
                         "CI should have run: git commit --allow-empty -m 'Start CI', then push")
        elif pr.get("mergeable") == "UNKNOWN" and pr.get("state") == "OPEN":
            verdict = None      # main just moved: asking makes GitHub work it out, so the next read knows
            extra.append("  GitHub is still working out whether it conflicts with its base branch")
        if head.cut_off:
            extra.append(f"  not required, and the PR merged without it: {', '.join(head.cut_off)}")
        extra += filter(None, [head.missing_line()])
    except Unreadable as exc:
        if _TOKEN_REFUSED not in str(exc):
            raise
        rows, read, push = _rows_from_actions(number, repo)
        if push[0] is None:
            return push
        via = f" (from {read})"
        buckets = {row["bucket"] for row in rows}
        verdict = None if "pending" in buckets else BAD if buckets & {"fail", "cancel"} else 0
    if push[0] == BAD:      # settled: no check of an older commit makes this one good
        verdict = BAD
        extra.append(push[1])
    if not rows:
        return verdict or None, "\n".join([f"PR #{number}: no checks reported (none here, or a dropped event: "
                                          "shipping.md Step 0)", *extra])
    by_state: dict = {}
    for row in rows:
        by_state.setdefault(row["state"], []).append(row["name"])
    table = [f"{state}: {len(names)}" + ("" if state in ("SUCCESS", "SKIPPED") else f"  ({', '.join(sorted(names))})")
             for state, names in sorted(by_state.items())]
    return verdict, "\n".join([f"PR #{number} checks{via}", *table, *extra])


def _ejection(pr: dict) -> str:
    """Why the merge queue last dropped this PR, with the jobs that failed there; "" if it never did.
    The queue tests the PR merged with main, so its failures are not on the PR's own checks."""
    event = next(iter(((pr.get("timelineItems") or {}).get("nodes")) or []), None)
    if not event:
        return ""
    return "\n".join([f"the merge queue dropped it at {event.get('createdAt')}: {event.get('reason') or 'no reason given'}",
                      *_failed_in_queue(event.get("beforeCommit"))])


def _failed_in_queue(commit: dict | None) -> list:
    """The failed jobs on a commit the merge queue tested, as lines."""
    contexts = ((commit or {}).get("statusCheckRollup") or {}).get("contexts") or {}
    return [f"  {c['conclusion']} in the queue: {c.get('name')}  {c.get('detailsUrl') or ''}".rstrip()
            for c in contexts.get("nodes") or [] if (c or {}).get("conclusion") in _FAILED]


def _pushed_since(queued: dict) -> str:
    """The PR's last commit, when it was made after the commit the queue is testing: that one cannot hold it."""
    tested = ((queued.get("mergeQueueEntry") or {}).get("headCommit") or {}).get("committedDate") or ""
    last = ((next(iter((queued.get("commits") or {}).get("nodes") or []), None) or {}).get("commit")) or {}
    return (last.get("oid") or "")[:9] if tested and (last.get("committedDate") or "") > tested else ""


def _rest(path: str, repo: str):
    """One REST read of the repo, or Unreadable: `gh api` prints a refusal as JSON on stdout."""
    doc = gh_json(["api", f"repos/{repo or '{owner}/{repo}'}/{path}".rstrip("/")])
    if isinstance(doc, dict) and "message" in doc and "status" in doc and "url" not in doc:
        raise Unreadable(str(doc["message"])[:300])
    return doc


def _rest_pages(path: str, key: str, repo: str) -> list:
    """Every item of a REST list that comes a hundred at a time, under ``key`` or as the list itself ("")."""
    found: list = []
    for page in range(1, 11):
        doc = _rest(f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}", repo)
        got = doc if isinstance(doc, list) else doc.get(key) or []
        found += got
        if len(got) < 100:
            break
    return found


def _rest_pr(number: int, repo: str) -> dict:
    """The PR read over REST, under the names GraphQL and `gh pr view` use."""
    pr = _rest(f"pulls/{number}", repo)
    merged = bool(pr.get("merged_at"))
    return {"state": "MERGED" if merged else pr["state"].upper(), "isDraft": pr.get("draft"),
            "mergeable": {True: "MERGEABLE", False: "CONFLICTING"}.get(pr.get("mergeable"), "UNKNOWN"),
            "mergeStateStatus": (pr.get("mergeable_state") or "").upper(), "baseRefName": pr["base"]["ref"],
            "headRefOid": pr["head"]["sha"], "headRefName": pr["head"].get("ref"),
            "headRepository": {"nameWithOwner": (pr["head"].get("repo") or {}).get("full_name")}, "createdAt": pr.get("created_at"), "updatedAt": pr.get("updated_at"),
            "mergedAt": pr.get("merged_at"), "mergeCommit": {"oid": pr.get("merge_commit_sha")} if merged else None,
            "autoMergeRequest": pr.get("auto_merge")}


def _view(number: int, repo: str, fields: str) -> dict:
    """`gh pr view --json`, which is GraphQL, or the same over REST once GraphQL's allowance is used up."""
    try:
        return gh_json(["pr", "view", str(number), "--json", fields, *(["--repo", repo] if repo else [])])
    except RateLimited as limited:
        if not limited.rest_has_room:
            raise
    return _rest_pr(number, repo)


def _queued_by_its_events(number: int, repo: str, pr: dict) -> Optional[bool]:
    """Is the last thing the merge queue did with this PR adding it? Its last removal goes in ``pr`` as GraphQL gives it.
    None when the events cannot be read and nothing else rules it out."""
    try:
        events = [e for e in _rest_pages(f"issues/{number}/events", "", repo)
                  if e.get("event") in ("added_to_merge_queue", "removed_from_merge_queue")]
    except RateLimited:
        raise
    except Unreadable:
        return False if pr["autoMergeRequest"] or pr["isDraft"] else None
    if events and events[-1]["event"] == "added_to_merge_queue":
        return True
    pr["timelineItems"] = {"nodes": [{"createdAt": e["created_at"], "reason": "why is not known, only GraphQL says"}
                                     for e in events[-1:]]}
    return False


def _required(base: str, rules: list, repo: str) -> set:
    """The checks the branch (its name quoted for a URL) requires: by classic protection and by ``rules``, its rulesets'."""
    protection = (_rest(f"branches/{base}", repo).get("protection") or {}).get("required_status_checks") or {}
    return {*(protection.get("contexts") or []), *(c["context"] for rule in rules for c in
                                                    (rule.get("parameters") or {}).get("required_status_checks") or [])}


def _required_failed(rows: list, base: str, repo: str) -> list:
    """The failed jobs and commit statuses the base branch requires, as lines, among the newest run of each workflow in ``rows``. A job is
    listed by the name its check has, so this needs no right to read checks."""
    newest: dict = {}
    for run in sorted((r["run"] for r in rows if r.get("run") and r["bucket"] in ("fail", "cancel", "pending")),
                      key=lambda run: run.get("id") or 0):
        newest[run.get("workflow_id"), run.get("event")] = run
    passed = {(r["run"].get("workflow_id"), r["run"].get("event")): r["run"].get("id") or 0
              for r in rows if r.get("run") and r["bucket"] in ("pass", "skipping")}
    runs = [run for key, run in newest.items() if run.get("id") and passed.get(key, 0) < run["id"]]
    statuses = [r for r in rows if not r.get("run") and r["bucket"] == "fail"]
    if not base or not (runs or statuses):
        return []
    try:
        base = quote(base, safe="")
        required = _required(base, _rest(f"rules/branches/{base}?per_page=100", repo), repo)
        lines = [_failed_line({**r, "isRequired": True, "detailsUrl": r.get("url")}) for r in statuses if r["name"] in required]
    except Unreadable:
        return []
    try:
        return lines + [_failed_line({**job, "state": job["conclusion"].upper(), "isRequired": True, "detailsUrl": job.get("html_url")})
                for run in runs for job in _rest_pages(f"actions/runs/{run['id']}/jobs", "jobs", repo)
                if job["name"] in required and (job.get("conclusion") or "").upper() in _FAILED]
    except Unreadable:
        return lines


def _over_rest(number: int, repo: str, *, checks: bool) -> dict:
    """The PR in the shape `_HEAD_CHECKS_QUERY` (``checks``) or `_MERGE_QUERY` gives it, from REST alone. REST does
    not name the merge queue's entries: a PR in it shows by the branch made to test it, or by its last queue event being that it
    was added. ``isInMergeQueue`` is None when those events could not be read."""
    pr = _rest_pr(number, repo)
    base = quote(pr["baseRefName"], safe="")
    rules = _rest(f"rules/branches/{base}?per_page=100", repo)
    queue = pr["isMergeQueueEnabled"] = any(rule.get("type") == "merge_queue" for rule in rules)
    if pr["state"] == "OPEN" and queue and not checks:
        testing = _rest(f"git/matching-refs/heads/gh-readonly-queue/{base}/pr-{number}-", repo)
        pr["isInMergeQueue"] = True if testing else _queued_by_its_events(number, repo, pr)
    else:
        pr["isInMergeQueue"] = False
    if not checks:
        return pr
    required = _required(base, rules, repo)
    sha = pr["headRefOid"]
    runs = {run["check_suite_id"]: {"event": run.get("event"), "workflow": {"name": run.get("name")}, "run": run}
            for run in _rest_pages(f"actions/runs?head_sha={sha}", "workflow_runs", repo)}
    nodes = [{"name": c["name"], "conclusion": (c.get("conclusion") or "").upper() or None, "startedAt": c.get("started_at"),
              "detailsUrl": c.get("html_url"), "isRequired": c["name"] in required,
              "checkSuite": {"workflowRun": runs.get((c.get("check_suite") or {}).get("id"))}}
             for c in _rest_pages(f"commits/{sha}/check-runs", "check_runs", repo)]
    nodes += [{"context": st["context"], "state": st["state"].upper(), "targetUrl": st.get("target_url"),
               "isRequired": st["context"] in required} for st in _rest_pages(f"commits/{sha}/status", "statuses", repo)]
    suites = [{"createdAt": run["run"].get("created_at"), "status": (run["run"].get("status") or "").upper(), "workflowRun": run}
              for run in runs.values()]
    pr["baseRef"] = {"refUpdateRule": {"requiredStatusCheckContexts": sorted(required)}}
    pr["commits"] = {"nodes": [{"commit": {"oid": sha, "checkSuites": {"nodes": suites},
                                           "statusCheckRollup": {"contexts": {"nodes": nodes}}}}]}
    return pr


def _pull_request(query: str, number: int, repo: str, *, checks: bool = False, rest: bool = False) -> dict:
    """The PR as ``query`` asks for it. ``checks``: a token refused the checks is an error, not a PR with none.
    ``rest``: read it over REST when GraphQL's allowance is used up, and say so in ``over_rest``."""
    try:
        return _graphql_pr(query, number, repo, checks)
    except RateLimited as limited:
        if not (rest and limited.rest_has_room):
            raise
        return {**_over_rest(number, repo, checks=checks), "over_rest": f"read over REST: {limited.which}"}


def _graphql_pr(query: str, number: int, repo: str, checks: bool) -> dict:
    owner, _, name = repo.partition("/")
    doc = gh_json(["api", "graphql", "-f", f"query={query}", "-F", f"number={number}",
                   "-F", f"owner={owner or '{owner}'}", "-F", f"name={name or '{repo}'}"])
    pr = ((doc.get("data") or {}).get("repository") or {}).get("pullRequest") or {}
    said = "; ".join(str(e.get("message") or "") for e in doc.get("errors") or [])
    if said and (not pr or (checks and _TOKEN_REFUSED in said)):
        raise Unreadable(said[:300])
    return pr


def _waiting_for(number: int, running: list, finished: int) -> str:
    """What auto-merge is waiting for. With nothing running the PR may be stuck, not slow, so say how to move it."""
    if running:
        return f"  still running: {', '.join(sorted(running))}"
    if finished:
        return (f"  no check is running ({finished} finished). If it stays like this and they passed, the queue never "
                f"took it: gh pr merge {number} --disable-auto, then gh pr merge {number} --auto")
    return "  no check has started on its last commit. If it stays like this, push an empty commit to start CI"


_REQUIRED_FAILED = "a required check failed: it will not merge until that passes"


def _head_checks(number: int, repo: str, base: str = "") -> tuple[list, str, str]:
    """The head commit's failed checks as lines, why it will not merge as it is (a required check failed
    or never started; "" when it may), and what the PR is waiting for. Extra to the merge state, so checks that cannot be
    read are no failure. A token refused the rollup gets the runs from Actions, and their jobs once one may have failed."""
    try:
        head = Head(_pull_request(_HEAD_CHECKS_QUERY, number, repo, checks=True, rest=True))
    except Unreadable as exc:
        if _TOKEN_REFUSED not in str(exc):
            return [], "", ""
        try:
            rows, _, _ = _rows_from_actions(number, repo)
        except Unreadable:
            return [], "", ""
        running = [r["name"] for r in rows if r["bucket"] == "pending"]
        if required := _required_failed(rows, base, repo):
            return required, _REQUIRED_FAILED, ""
        return ([f"  {r['state']}: {r['name']}" for r in rows if r["bucket"] in ("fail", "cancel")], "",
                _waiting_for(number, running, len(rows) - len(running)))
    stuck = (_REQUIRED_FAILED if any(c.get("isRequired") for c in head.failed)
             else "a required check never started: it will not merge until that runs" if head.never_started else "")
    waiting_for = _waiting_for(number, head.running, len(head.checks) - len(head.running))
    if missing := head.missing_line():
        waiting_for = f"{waiting_for}\n{missing}" if head.running else missing
    elif stuck:
        waiting_for = ""
    return [_failed_line(c) for c in head.failed], stuck, waiting_for


def _behind(number: int, pr: dict) -> str:
    """Why auto-merge will not merge a PR whose base branch requires it up to date, or "". A merge queue
    tests the PR on top of the base branch itself, so there a branch that is behind is no reason."""
    if pr.get("mergeStateStatus") != "BEHIND" or pr.get("isMergeQueueEnabled"):
        return ""
    return (f"it is behind {pr.get('baseRefName') or 'its base branch'}, which only merges a branch that is up to date: "
            f"gh pr update-branch {number}")


def read_merge(number: int, repo: str) -> Reading:
    pr = _pull_request(_MERGE_QUERY, number, repo, rest=True)
    if not pr:
        raise Unreadable(f"PR #{number} not found")
    pushed, said = _last_push(number, pr, repo)
    if pr["state"] != "OPEN":
        return (pushed if pr["state"] == "MERGED" else BAD), "\n".join(filter(None, [f"PR #{number}: {pr['state']}", said]))
    if pushed is None:
        return None, said
    verdict, text = _read_open_merge(number, pr, repo)
    return verdict, "\n".join(filter(None, [text, said]))      # it merges without them: told, and the wait goes on


def _read_open_merge(number: int, pr: dict, repo: str) -> Reading:
    if pr["isInMergeQueue"]:
        # A failed job is named, not settled: the queue may test the PR again before it drops it.
        # UNMERGEABLE is settled: the queue has given up on it, yet keeps it, and refuses a push of the fix.
        head = f"PR #{number}: OPEN, in the merge queue"
        try:
            queued = _pull_request(_QUEUE_CHECKS_QUERY, number, repo)
        except Unreadable:      # extra to the queue state, so not reading it is not news
            queued = {}
        if pr.get("over_rest"):
            head += (f"\n  not known, only GraphQL says: whether a check failed there or a newer commit was pushed since "
                     f"({pr['over_rest']})")
        entry = queued.get("mergeQueueEntry") or {}
        failed = _failed_in_queue(entry.get("headCommit"))
        dequeue = ("gh api graphql -f query='mutation{dequeuePullRequest("
                   f"input:{{id:\"{queued.get('id') or '<PR node id>'}\"}}){{clientMutationId}}}}'")
        if entry.get("state") == "UNMERGEABLE":
            return BAD, "\n".join([f"{head}, which will not merge it (UNMERGEABLE)", *failed,
                                   f"to push a fix, first take it out of the queue: {dequeue}"])
        newer = _pushed_since(queued)
        if newer:
            return BAD, "\n".join([
                f"{head}, which is testing an older commit: {newer} was pushed since and is not in that test", *failed,
                f"1. take it out of the queue: {dequeue}",
                f"2. see that checks start on {newer}: canopy wait pr {number} (none? push an empty commit)",
                f"3. queue it again: gh pr merge {number} --auto"])
        return None, "\n".join([head + ("; failed there so far:" if failed else ""), *failed])
    if conflict := _conflict(number, pr, repo):
        return BAD, "\n".join(filter(None, [conflict, _ejection(pr), f"  then queue it again if auto-merge is off: gh pr merge {number} --auto"]))
    if pr["autoMergeRequest"]:
        failed, stuck, waiting_for = _head_checks(number, repo, pr.get("baseRefName") or "")
        stuck = "; ".join(filter(None, [_behind(number, pr), stuck]))
        head = f"PR #{number}: OPEN, auto-merge on"
        if stuck:
            head += f", but {stuck}"
        elif failed:
            head += "; failed so far:"
        return (BAD if stuck else None), "\n".join(filter(None, [head, *failed, waiting_for]))
    if pr["isInMergeQueue"] is None:
        return None, (f"PR #{number}: OPEN, auto-merge off, and whether it is in the merge queue is not known: its queue events "
                      f"could not be read ({pr['over_rest']})")
    why = _ejection(pr)
    return BAD, (f"PR #{number}: OPEN, not in the merge queue and auto-merge off: nothing will merge it"
                 + ("" if pr.get("isMergeQueueEnabled") else f". Once it is ready: canopy queue merge {number}")
                 + (f"\n{why}" if why else "") + (f"\n({pr['over_rest']})" if pr.get("over_rest") else ""))


def _took_its_place(run_id: int, doc: dict, repo: str) -> str:
    """For a cancelled run: the next run of its workflow and branch that was not cancelled too, or "".
    A concurrency group keeps one waiting run, so queueing another cancels it."""
    try:
        runs = gh_json(["run", "list", "--workflow", str(doc["workflowDatabaseId"]), "--branch", doc["headBranch"],
                        "--limit", "50", "--json", "databaseId,status,conclusion,headSha",
                        *(["--repo", repo] if repo else [])])
    except Unreadable:
        return ""
    newer = [r for r in runs if r["databaseId"] > run_id and r["conclusion"] != "cancelled"]
    if not newer:
        return ""
    run = min(newer, key=lambda r: r["databaseId"])
    return (f"a newer run may have taken its place: run {run['databaseId']} "
            f"({run['conclusion'] or run['status']}, commit {run['headSha'][:9]}). If that commit contains yours: "
            f"canopy wait run {run['databaseId']}" + (f" --repo {repo}" if repo else ""))


def read_run(run_id: int, repo: str) -> Reading:
    doc = gh_json(["run", "view", str(run_id), "--json",
                   "status,conclusion,workflowName,workflowDatabaseId,headBranch,jobs",
                   *(["--repo", repo] if repo else [])])
    head = f"run {run_id} ({doc['workflowName']}): {doc['conclusion'] or doc['status']}"
    jobs = [f"{j['conclusion'] or j['status']}: {j['name']}"
            + (f"  {j['url']}" if j.get("url") and (j["conclusion"] or "").upper() in _FAILED else "")
            for j in doc.get("jobs") or []]
    if doc["status"] != "completed":
        return None, "\n".join([head, *jobs])
    if not doc["conclusion"]:
        return None, "\n".join([f"{head}, and GitHub does not say yet how it ended", *jobs])
    if doc["conclusion"] == "cancelled" and (instead := _took_its_place(run_id, doc, repo)):
        jobs.append(instead)
    return (0 if doc["conclusion"] in ("success", "skipped", "neutral") else BAD), "\n".join([head, *jobs])


#: What a deploy workflow that ships main as it is when the run STARTS prints once it has picked its commit
#: (canopy-web's guard job). The run's own headSha is main when it was requested, which can be older.
SHIPS_TIP = "Deploying main tip "
_SHIPS = re.compile(SHIPS_TIP + "([0-9a-f]{40})")


def _contains(sha: str, commit: str, where: str) -> bool:
    """Is ``commit`` in ``sha``'s history?"""
    if sha == commit:
        return True
    said = gh_json(["api", f"repos/{where}/compare/{commit}...{sha}?per_page=1"])
    if said.get("status") not in ("ahead", "behind", "identical", "diverged"):      # a refusal, not a no
        raise Unreadable(f"whether {sha[:9]} contains {commit[:9]}: {str(said.get('message') or 'no answer')[:200]}")
    return said["status"] in ("ahead", "identical")


def _shipped_sha(run_id: int, where: str, done: bool) -> Optional[str]:
    """The commit a started run says it ships, from its first job's log: "" when it does not say (yet), None when GitHub has
    no such log: not yet, or no more. Any other failure to read it is Unreadable, never "it does not say"."""
    jobs = gh_json(["api", f"repos/{where}/actions/runs/{run_id}/jobs"]).get("jobs") or []
    if not jobs or jobs[0].get("status") != "completed":
        if done:
            raise Unreadable("GitHub does not list its finished jobs")
        return ""       # GitHub has no log for a job before it ends
    try:
        r = subprocess.run(["gh", "api", "--allow-escape-sequences", f"repos/{where}/actions/jobs/{jobs[0]['id']}/logs"],
                           capture_output=True, text=True, errors="replace", timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Unreadable(str(exc)) from exc
    if r.returncode:
        said = (r.stderr or r.stdout or "").strip()
        if _BAD_TOKEN in said:
            raise SignInRefused()
        if _is_rate_limit(said):
            raise RateLimited(said)
        if re.search(r"HTTP (?:404|410)\b", said):
            return None
        raise Unreadable(f"its log: {said[:200] or f'gh exited {r.returncode}'}")
    if not (r.stdout or "").strip():
        raise Unreadable("its log came back empty")
    found = _SHIPS.search(r.stdout)
    return found.group(1) if found else ""


#: How long after a run's end a log GitHub does not have may still come, in seconds. Later it is gone for good.
LOG_COMES = 600
#: How long after a merge, in seconds, a run that is in neither of GitHub's lists may be missing rather than never started.
#: A run was missing from one 3 minutes after its end, and a deploy may be asked for long after the merge.
LISTED_LATE = 7200


class Deploys:
    """The runs of a deploy workflow, as they are for one merged PR. A newer waiting run cancels an older one, so no single
    run number says whether a change is out: look at every run that ended after the merge, oldest first, for one that has the
    commit."""

    def __init__(self, number: int, repo: str, workflow: str):
        in_repo = ["--repo", repo] if repo else []
        where = repo or "{owner}/{repo}"
        pr = _view(number, repo, "state,mergeCommit,mergedAt,baseRefName,title")
        self.state, self.base, self.title = pr["state"], pr["baseRefName"], pr.get("title") or ""
        #: The run that put it live, those that failed with it, and those still to end: (the run, does it carry it).
        self.live, self.failed, self.going, self.usual = None, [], [], None
        #: (a run, why) for each that may have carried it, but what it shipped could not be read.
        self.unread: list = []
        #: No run has it but those that failed, and the merge is so recent that one may be missing from GitHub's lists.
        self.unlisted = False
        self.number, self.repo, self.merged_at = number, repo, pr.get("mergedAt")
        #: Why it is not known that no run carries it: GitHub's second answer could not be read.
        self.unsure = ""
        if self.state != "MERGED":
            self.head = f"PR #{number}: {self.state}, not merged, so no deploy can carry it"
            return
        commit = pr["mergeCommit"]["oid"]
        self.head = f"PR #{number}: merged as {commit[:9]}"
        listing = ["run", "list", "--workflow", workflow, "--limit", "30",
                   "--json", "databaseId,status,conclusion,headSha,headBranch,createdAt,updatedAt", *in_repo]
        runs = gh_json([*listing, "--branch", self.base])
        self._judge(runs, commit, pr["mergedAt"], where)
        if self.live or self.going:
            return
        # GitHub's listing by branch left out a run that had ended well minutes before. So "no run carries it" is only
        # said when the listing of every branch's runs, which GitHub finds another way, has none either.
        try:
            again = [run for run in gh_json(listing) if run.get("headBranch", self.base) == self.base]
        except (SignInRefused, RateLimited):
            raise
        except Unreadable as exc:
            self.unsure = str(exc)
            return
        newest = {run["databaseId"]: run for run in runs}
        for run in again:
            if newest.get(run["databaseId"], run)["status"] != "completed" or run["status"] == "completed":
                newest[run["databaseId"]] = run
        if list(newest.values()) != runs:
            self._judge(list(newest.values()), commit, pr["mergedAt"], where)
        self.unlisted = (not (self.live or self.going or self.unread)
                         and _since(pr["mergedAt"], _now()) < LISTED_LATE)

    def _judge(self, runs: list, commit: str, merged_at: str, where: str) -> None:
        """Sort these runs into `live`, `failed`, `going` and `unread`. A run that cannot be read never hides a good one."""
        refused = None
        self.live, self.failed, self.going, self.unread = None, [], [], []
        took = sorted(_since(r["createdAt"], r["updatedAt"]) for r in runs if r["conclusion"] == "success" and r.get("createdAt"))
        #: Seconds a deploy usually takes from its request to its end.
        self.usual = took[len(took) // 2] if len(took) >= 3 else None
        self.listed = {run["databaseId"] for run in runs}
        for run in sorted(runs, key=lambda r: r["databaseId"]):
            if run["status"] == "completed" and not run["conclusion"]:
                run = {**run, "status": "in_progress"}      # over, and GitHub does not say yet how it ended
            done = run["status"] == "completed"
            if run["conclusion"] in ("cancelled", "skipped") or (done and run["updatedAt"] < merged_at):
                continue
            try:
                if refused and run["headSha"] != commit:
                    continue        # no other question will be answered, and this one needs none
                carries = _contains(run["headSha"], commit, where)
                if not carries and run["status"] in ("completed", "in_progress"):
                    ships = _shipped_sha(run["databaseId"], where, done)
                    carries = bool(ships) and _contains(ships, commit, where)
                    if ships is None and done and _since(run["updatedAt"], _now()) < LOG_COMES:
                        raise Unreadable("GitHub does not give its log yet")
                    if not carries and (done or ships):
                        continue        # it started before the merge: it ships without this change
            except (SignInRefused, RateLimited) as exc:
                refused = exc
                continue
            except Unreadable as exc:
                self.unread.append((run, str(exc)))     # it may be the one that has it: not a reason to say none does
                continue
            if not done:
                self.going.append((run, carries))
            elif run["conclusion"] == "success":
                self.live = run
                return
            else:
                self.failed.append(run)
        if refused:
            raise refused

    def reading(self, workflow: str) -> Reading:
        if self.state != "MERGED":
            return (None if self.state == "OPEN" else BAD), self.head
        if self.live:
            return 0, f"{self.head}\nrun {self.live['databaseId']} deployed it"
        failed = [f"run {run['databaseId']}: {run['conclusion']}, and it carried this change" for run in self.failed]
        again = f"canopy deploy {self.number}" + (f" --repo {self.repo}" if self.repo else "") + (
            "" if workflow == DEPLOY else f" --workflow {workflow}")
        if self.going or self.unread:
            lines = [self.head, *failed, *(
                f"run {run['databaseId']}: {run['conclusion'] or run['status']}, not known yet whether it carries it: {why}"
                for run, why in self.unread), *(
                f"run {run['databaseId']}: {run['status']}, " + ("carries it" if carries else "may carry it: not known until it starts")
                for run, carries in self.going)]
            if self.unread and not self.going:
                still = [run["databaseId"] for run, _ in self.unread if run["status"] != "completed"]
                run = still[-1] if still else self.unread[-1][0]["databaseId"]
                lines.append(f"Wait for that run first: canopy wait run {run}" + (f" --repo {self.repo}" if self.repo else "")
                             if still else f"If it stays like this, look at what is live, or at the commit in `gh run view {run} --log`. When the change "
                             f"is not in it: gh workflow run {workflow} --ref {self.base}")
            return None, "\n".join(lines)
        if self.unsure:
            return None, "\n".join([self.head, *failed, f"not known yet whether a {workflow} run carries it: GitHub's list of "
                                                        f"runs could not be read a second time ({self.unsure}). Run this again"])
        if self.unlisted:
            minutes = max(0, int(_since(self.merged_at, _now()) // 60))
            what = f"whether a {'newer ' if failed else ''}{workflow} run carries it: none"
            return None, "\n".join([self.head, *failed, (
                f"not known yet {what} is listed, but it merged {minutes} minutes ago and GitHub may list a run late. If you know of "
                f"none: {again} (it looks again, and starts one only when none is there)")])
        return BAD, "\n".join([self.head, *failed, f"no {workflow} run carries it now: start a deploy ({again})"])

    def left(self) -> int:
        """Seconds until the first run still going usually ends; 0 when that is not known or over."""
        ages = [_since(run["createdAt"], _now()) for run, _ in self.going if run.get("createdAt")]
        return max(0, int(self.usual - max(ages))) if self.usual and ages else 0


def _since(start: str, end) -> float:
    def at(stamp):
        return stamp if isinstance(stamp, datetime) else datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return (at(end) - at(start)).total_seconds()


def read_deploy(number: int, repo: str, workflow: str, merged: list) -> Reading:
    """Has a deploy carrying this merged PR finished? ``merged`` is given whether the PR is merged."""
    deploys = Deploys(number, repo, workflow)
    merged[:] = [deploys.state == "MERGED"]
    return deploys.reading(workflow)


#: The commit `auto-version-bump.yml` pushes to main after a merge: the first version with that merge in it.
_BUMP = re.compile(r"chore: bump version to (\d+(?:\.\d+)+) ")


def _first_version_with(number: int, repo: str) -> tuple[Optional[int], str, str]:
    """(verdict, version, text): the first canopy version holding merged PR ``number``. While there is none the
    version is "", and the verdict is None when one may still come."""
    pr = _view(number, repo, "state,mergeCommit,baseRefName")
    if pr["state"] != "MERGED":
        return (None if pr["state"] == "OPEN" else BAD), "", f"PR #{number}: {pr['state']}, not merged, so no plugin version holds it"
    commit = pr["mergeCommit"]["oid"]
    since = gh_json(["api", f"repos/{repo}/compare/{commit}...{pr['baseRefName']}?per_page=100"])    # oldest first
    if "commits" not in since:
        raise Unreadable(str(since.get("message") or "no answer")[:300])
    bump = next(filter(None, (_BUMP.match(c["commit"]["message"]) for c in since["commits"])), None)
    head = f"PR #{number}: merged as {commit[:9]}"
    if not bump:
        return None, "", f"{head}, and no version holds it yet: the bump follows the merge within minutes"
    return None, bump[1], f"{head}, first in canopy {bump[1]}"


def read_plugin(version: str, number: Optional[int], repo: str) -> Reading:
    """Is this version of the canopy plugin, or a later one, installed here? What a running session has loaded is
    not on disk, so a yes is only about the files a new session loads."""
    from orchestrator.doctor import _version_key
    from orchestrator.skill_catalog import _read_installed_plugin_versions

    have = _read_installed_plugin_versions(Path.home() / ".claude" / "plugins" / "installed_plugins.json").get("canopy")
    lines = [f"canopy plugin on this machine: {have or 'none installed'}"]
    if number is not None:
        verdict, version, said = _first_version_with(number, repo)
        lines.append(said)
        if not version:
            return verdict, "\n".join(lines)
    lines.append(f"wanted: {version} or later")
    if not have:
        return BAD, "\n".join(lines)
    if _version_key(have) < _version_key(version):
        return None, "\n".join(lines)
    return 0, "\n".join([*lines, "A session that starts now loads it. One already running, this one included, may still have the "
                         "hooks and skills it started with until it restarts: this command cannot see which it has"])


def wait_until(read: Callable[[], Reading], seconds: int, *, confirm: bool = False, every: int = INTERVAL, pause: int = 0,
               sleep: Callable = time.sleep, clock: Callable = time.monotonic) -> tuple[int, str]:
    """Poll ``read`` for up to ``seconds``. ``confirm``: believe a bad verdict only when the next
    read repeats it (a PR moving from auto-merge into the queue is briefly in neither). ``every``: seconds between
    reads at first, and half as often after `SLOW_AFTER`. ``pause``: seconds before the first read, out of ``seconds``.
    The first read failing ends the wait, and so does a refused sign-in or a used-up allowance; any other later failure is a
    blip, retried until the time is up."""
    start = clock()
    deadline = start + (min(seconds, DEFAULT_WAIT) if pause > 0 else seconds)
    text, last_bad = "", False
    if pause > 0:
        sleep(pause)
    while True:
        error = ""
        try:
            verdict, text = read()
        except Unreadable as exc:
            if not text or isinstance(exc, (SignInRefused, RateLimited)):
                return UNREADABLE, "\n".join(filter(None, [text, f"could not read GitHub: {exc}"]))
            verdict, error = None, f"\n(the last read failed: {exc})"
        if verdict == 0 or (verdict == BAD and (last_bad or not confirm)):
            return verdict, text
        last_bad = verdict == BAD
        left = deadline - clock()
        if left < INTERVAL:
            return (UNREADABLE if error else NOT_YET), text + error
        sleep(INTERVAL if last_bad else min(every if clock() - start < SLOW_AFTER else 2 * every, left))


#: A failed job as a wait prints it: its state, then its link.
_JOB_LINK = re.compile(r"^\s*(?:FAILURE|TIMED_OUT|failure|timed_out)\b.*https://github\.com/([^/\s]+/[^/\s]+)/actions/runs/\d+/job/(\d+)",
                       re.M)
_LOG_STAMP = re.compile(r"^\ufeff?\d{4}-\d\d-\d\dT[\d:.]+Z ?")
_COLOUR = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
#: The line a test runner or compiler prints per failure: pytest, vitest/jest, playwright, TypeScript.
_FAILURE = re.compile(r"^(?:FAILED|ERROR) \S+|^\s*(?:FAIL|✗|×)\s+\S|^\s+\d+\) \[|error TS\d+:")
_EXITED = "##[error]Process completed with exit code"
MAX_JOBS, MAX_LINES = 3, 12


def failure_lines(log: str) -> list:
    """The lines of a failed job's log that say what failed: each failing test, else GitHub's error lines,
    else the last lines before the step gave up."""
    lines = [_COLOUR.sub("", _LOG_STAMP.sub("", line)).rstrip() for line in log.splitlines()]
    found = ([ln for ln in lines if _FAILURE.search(ln)]
             or [ln for ln in lines if ln.startswith("##[error]") and not ln.startswith(_EXITED)])
    if not found:
        end = next((i for i, ln in enumerate(lines) if ln.startswith(_EXITED)), len(lines))
        found = [ln for ln in lines[:end] if ln][-6:]
    found = list(dict.fromkeys(ln.strip()[:300] for ln in found))
    return found[:MAX_LINES] + ([f"... and {len(found) - MAX_LINES} more"] if len(found) > MAX_LINES else [])


def _why(text: str) -> str:
    """What the failed jobs linked in ``text`` say went wrong. A job's own log is there once that job has
    ended, even while the rest of its run goes on, which `gh run view --log-failed` is not."""
    out = []
    for repo, job in list(dict.fromkeys(_JOB_LINK.findall(text)))[:MAX_JOBS]:
        path = f"repos/{repo}/actions/jobs/{job}/logs"
        try:
            r = subprocess.run(["gh", "api", "--allow-escape-sequences", path], capture_output=True, text=True,
                               errors="replace", timeout=60)
            lines = failure_lines(r.stdout or "") if r.returncode == 0 else []
        except (OSError, subprocess.TimeoutExpired):
            lines = []
        out += [f"job {job} says:", *(f"  {ln}" for ln in lines or [f"(no log to read: gh api --allow-escape-sequences {path})"])]
    return "\n".join(out)


#: Set by one agent's turn for its own conversation (canopy-web `apps/canopy_sessions/pr_watches.py`).
_WAKE_PATH = "/api/canopy-sessions/pull-request-watches"
_RUN_PATH = "/api/canopy-sessions/workflow-run-watches"
_TIME_PATH = "/api/canopy-sessions/wake-up"
#: How long a wake-up waits at most, when the agent names no time.
WAKE_HOURS = 6


#: What an agent forgets while it waits: it held a ready answer for a small follow-up deploy.
_ANSWER_NOW = "If what was asked for already works, answer the person now and name what is still coming."


def _in_agents_turn() -> bool:
    from orchestrator import agent_dispatch

    return agent_dispatch.in_agent_context()


def _answer_now() -> None:
    """Say it once in a command, at the first sign that there is something to wait for."""
    said = click.get_current_context().meta
    if _in_agents_turn() and not said.get("canopy.answer_now"):
        said["canopy.answer_now"] = True
        click.echo(_ANSWER_NOW)


def _first_say(read: Callable[[], Reading], held: Optional[Held] = None) -> Callable[[], Reading]:
    """``read``, saying `_ANSWER_NOW` as soon as it answers that the wait is not over. ``held``: it may be a second one."""
    def reading() -> Reading:
        verdict, text = read()
        if verdict is None:
            if held:
                held.unsettled(text)        # first: what it says must outlive `| head -2`
            _answer_now()
        return verdict, text
    return reading


#: The line about the pull request or the run, which agents keep when they filter the rest away (`| grep "^PR"`, `| head -2`).
_STATUS = re.compile(r"^(?:PR #\d+|run \d+[^:\n]*):.*", re.M)


def _with_wake_up(text: str, said: dict) -> str:
    """``text`` with canopy-web's answer ``said``, that it waits, in each of its status lines. `open_pr_guard` reads it there too."""
    return _STATUS.sub(lambda line: f"{line[0]}. End your turn, don't wait again: canopy starts this conversation again when it "
                                    f"is over. {said['link']}: canopy waits for it until {said['expires_at']}", text)


def _wake_hint(command: str, repo: str) -> str:
    """For an agent whose merge or deploy is not over: the same wait without holding its turn open."""
    if not _in_agents_turn():
        return ""
    return ("a merge queue, a deploy or a long run can take an hour, so don't ask again and again. Do other work that does not need "
            f"it, then `canopy wait {command} --wake{f' --repo {repo}' if repo else ''}` and end your turn: canopy starts "
            "this conversation again when it is over. Only where --wake says it cannot, or in a helper agent, wait with "
            f"`canopy wait {command}{f' --repo {repo}' if repo else ''} --seconds {DEFAULT_WAIT}`")


#: A first wait longer ago than this does not make the next one a second.
FORGOTTEN_AFTER = timedelta(hours=1)
#: A repeat this many seconds after an answer pauses first (`Held.pause`).
LOOPS_WITHIN = 5
#: The same once the wake-up was asked for twice in the turn: a loop with a `sleep` in it.
ASKS_WITHIN = 120
#: A call is written in the transcript as it starts, or a moment later: one that begins while the answer is still being
#: written is not there at its first read. So look again for this many seconds.
WRITTEN_WITHIN = 90
#: The longest pause, and the limit on each of canopy-web's answers after it: with slow reads too, a call ends within 270 s.
MAX_PAUSE = 150
ASK_TIMEOUT = 10
#: No Bash call runs longer, so one without an answer that began before is not running.
_LONGEST_CALL = timedelta(minutes=10)
_TRANSCRIPT_TAIL = 2 * 1024 * 1024
#: However the program is spelled (`"$CANOPY_BIN" wait pr 5`, `python -m orchestrator.cli wait run 7`, a line break between). Missing
#: one waits in full each time; reading too much only makes a helper's call and the main conversation's harder to tell apart.
_A_WAIT = re.compile(r"""\bcanopy["'\s\\]+wait\b|\bwait["',\s\\]+(?:pr|checks|deploy|run)\b""")


def _waiting_now(transcript: Path, *, helpers: bool, before: Optional[datetime] = None) -> list:
    """This transcript's Bash calls with a `canopy wait` in them that are running now: begun lately (and ``before``), not answered."""
    with open(transcript, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        fh.seek(max(0, fh.tell() - _TRANSCRIPT_TAIL))
        rows = fh.read().decode("utf-8", "replace").splitlines()
    open_calls: dict = {}
    for row in rows:
        if '"tool_use' not in row:
            continue
        try:
            rec = json.loads(row)
            for part in rec["message"]["content"]:
                if part.get("type") == "tool_result":
                    open_calls.pop(part.get("tool_use_id"), None)
                elif (part.get("type") == "tool_use" and _A_WAIT.search(str(part["input"].get("command") or ""))
                      and (helpers or not rec.get("isSidechain")) and _since(rec["timestamp"], _now()) < _LONGEST_CALL.total_seconds()
                      and (before is None or _since(rec["timestamp"], before) >= 0)):
                    open_calls[part["id"]] = True
        except (ValueError, KeyError, TypeError, AttributeError):
            continue        # the first row, cut by the seek, or no call
    return list(open_calls)


def _main_conversation(before: Optional[datetime] = None) -> tuple[str, str]:
    """(The session this command waits for in the foreground of a canopy turn, the Bash call it is in), or ("", "") when a
    person, a script or a helper agent may have run it. A wake-up starts the session's main conversation and never a helper agent, and nothing in the
    environment tells the two apart. The transcripts do: a call is written down, without an answer, before it runs."""
    from orchestrator import cred_resolve

    session = os.environ.get("CLAUDE_CODE_SESSION_ID", "").strip()
    if not re.fullmatch(r"[\w-]+", session) or not cred_resolve.current_turn_id():
        return "", ""
    projects = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
    try:
        for main in projects.glob(f"*/{session}.jsonl"):
            lately = (_now() - _LONGEST_CALL).timestamp()
            helpers = [f for f in main.with_suffix("").glob("subagents/**/*.jsonl") if f.stat().st_mtime > lately]
            calls = _waiting_now(main, helpers=False, before=before)
            if calls and not any(_waiting_now(f, helpers=True) for f in helpers):
                return session, calls[0]
    except OSError:
        pass
    return "", ""


class Held:
    """A merge, deploy or run that this turn's main conversation waits for in the foreground, once. Agents told that it was not
    settled, and to use --wake, ran the same wait again, four minutes at a time. So the second call reads once and, when
    that settles nothing, sets the wake-up itself. What is kept says only that this is a repeat, and how long it pauses:
    whether a wake-up is there is canopy-web's to say, each time. Whatever cannot be told or kept leaves the wait as it is."""

    def __init__(self, repo: str, seconds: int = MAX_WAIT, **asked):
        self.repo, self.asked, self.began = repo, asked, _now().timestamp()
        self.counts = seconds >= INTERVAL       # less is a single look: neither a first wait nor a second
        self.looked = False
        self.session = self.call = ""
        self.earlier: Optional[dict] = None

    def _file(self) -> Optional[Path]:
        if not self.session and _now().timestamp() - self.began <= WRITTEN_WITHIN:
            # Not one that began later: this may be a wait in the background, which no longer counts.
            self.session, self.call = _main_conversation(datetime.fromtimestamp(self.began, timezone.utc) + timedelta(seconds=LOOPS_WITHIN))
        return Path.home() / ".canopy" / "waits" / f"{self.session}.json" if self.session else None

    def _name(self, **other) -> str:
        """What is waited for. Raises Unreadable when the folder's repo cannot be told."""
        self.repo = self.repo or _rest("", "")["full_name"]
        asked = {**self.asked, **other}
        return " ".join(filter(None, [f"{self.repo.lower()}#{asked['number']}", asked["until"], asked.get("workflow")]))

    def _kept(self) -> dict:
        """What this session waited for lately, by name; empty when that cannot be read."""
        try:
            kept = json.loads(self._file().read_text(encoding="utf-8")) if self._file() else {}
            return {name: row for name, row in kept.items() if row["until"] > _now().timestamp()}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return {}

    def _mine(self, row: Optional[dict]) -> dict:
        from orchestrator import cred_resolve

        return row if row and row.get("turn") == cred_resolve.current_turn_id() else {}

    def before(self) -> dict:
        """What was kept of an earlier wait for the same in this turn when this one began, or {}."""
        if self.earlier is None:
            if not self._file():
                return {}       # not known yet whose wait this is
            try:
                row = self._mine(kept.get(self._name())) if self.counts and (kept := self._kept()) else {}
            except (Unreadable, KeyError):
                row = {}
            self.earlier = row if row and self.began - row["at"] < FORGOTTEN_AFTER.total_seconds() else {}
        return self.earlier

    def pause(self, seconds: int) -> int:
        """Seconds to wait before the first read, out of ``seconds``. A repeat in the same Bash call soon after an answer is a
        shell loop with little else to slow it down, so each one of those pauses twice as long as the last. An agent that
        asks again in a new call is answered at once: pausing held its turn open as much as waiting did."""
        before = self.before()
        within = ASKS_WITHIN if before.get("asks", 0) >= 2 else LOOPS_WITHIN
        if not before or before.get("call") != self.call or self.began - before["at"] >= within:
            return 0
        times = before.get("quick", 0)
        self.keep(NOT_YET, quick=times + 1)
        pause = min(INTERVAL * 2 ** min(times, 4), MAX_PAUSE, seconds - INTERVAL)      # leaves time to confirm a bad answer
        if pause > 0:
            click.echo(f"asked again so soon, so this call first pauses {pause} s")
        return pause

    def keep(self, code: int, **more) -> bool:
        """Remember a wait that is not settled, with ``more`` about its wake-up; forget a settled one. False when it could not."""
        from orchestrator import cred_resolve

        if code == UNREADABLE or (code == NOT_YET and not self.counts):
            return False
        try:
            if not (file := self._file()) or (code != NOT_YET and not file.exists()):
                return False
            kept, name, now = self._kept(), self._name(), _now().timestamp()
            row = kept.pop(name, {})
            if code == NOT_YET:
                row = {"wake": row.get("wake"), "wake_at": row.get("wake_at", 0), "until": row.get("until", 0), **self._mine(row), **more}
                kept[name] = {**row, "turn": cred_resolve.current_turn_id(), "call": self.call, "at": now,
                              "until": max(row["until"], now + FORGOTTEN_AFTER.total_seconds())}
            file.parent.mkdir(parents=True, exist_ok=True)
            new = file.with_suffix(f".{os.getpid()}")
            new.write_text(json.dumps(kept), encoding="utf-8")
            new.replace(file)
            return True
        except (OSError, Unreadable, KeyError):
            return False

    def over(self, code: int, *, merged: bool = False) -> None:
        """The wait ended with ``code``; ``merged``: a wait for the deploy read that the pull request is merged. What was seen
        here needs no wake-up: it would start this conversation again only to tell it the same. canopy-web is asked also when
        nothing is kept here, as on a machine the conversation moved to, and it leaves a wait for the deploy alone when only
        the merge was seen. After a bad end the wake-up stays, since open_pr_guard counts on it."""
        if self.asked["until"] == _RUN_ENDED:
            self.keep(code)
            _run_over(code, self.asked["number"], self.repo)
            return
        ask = self._wake_up() if code == 0 else {}
        self.keep(code)
        if not (code == 0 or merged) or not self._file():
            return
        from orchestrator import canopy_web

        try:
            self._name()        # the repo, when it is the folder's
        except (Unreadable, KeyError):
            return
        pull = {"repo": self.repo, "number": self.asked["number"]}
        what = {key: self.asked[key] for key in ("until", "workflow") if key in self.asked} if code == 0 else {"until": "merged"}
        mine = bool(ask) and all(ask.get(key) == self.asked.get(key) for key in ("until", "workflow"))
        try:
            try:
                back = _take_back(lambda: canopy_web.call("POST", f"{_WAKE_PATH}/seen", {**pull, **what}))
            except RuntimeError as exc:
                # A canopy-web without that route ends whichever wait there is: asked only for the one this set itself.
                if not mine or " -> 404" not in str(exc):
                    raise
                back = _take_back(lambda: canopy_web.call("POST", f"{_WAKE_PATH}/stop", pull))
        except _NO_ANSWER as exc:
            if mine:
                click.echo(f"canopy may still start this conversation again for this; nothing is left to do then: {exc}")
            return
        if back:
            click.echo(_TAKEN_BACK if code == 0 else
                       "The wake-up set for the merge is taken back, since it is merged. Nothing waits for the deploy now: "
                       "to be started again for that, run this with --wake.")

    def _wake_up(self) -> dict:
        """What canopy was last asked to wait for on this pull request (it keeps one), or {}."""
        if not (kept := self._kept()):
            return {}
        try:
            pull = self._name().split(" ", 1)[0] + " "
        except (Unreadable, KeyError):
            return {}
        rows = [row for name, row in kept.items() if name.startswith(pull) and row.get("wake")]
        return max(rows, key=lambda row: row["wake_at"])["wake"] if rows else {}

    def woken(self, asked: dict) -> None:
        """canopy said it waits for it: what it was asked, to ask the same again."""
        now = _now().timestamp()
        self.keep(NOT_YET, wake=asked, wake_at=now, until=now + asked["hours"] * 3600)

    def unsettled(self, text: str) -> None:
        """After each read that settled nothing. The second wait ends at its first, with the wake-up set; else the wait goes on."""
        if not self.counts or not self._file():
            return
        if self.looked:
            self.keep(NOT_YET)      # now, not at the end: a shorter Bash limit may kill this call before it
            return
        self.looked = True
        before = self.before()
        if not before or not self.keep(NOT_YET, asks=before.get("asks", 0) + 1):
            return
        # canopy keeps one wake-up per pull request, so one for its deploy, which comes after the merge, is asked for again.
        names = (self._name(), self._name(until="deployed")) if self.asked["until"] == "merged" else (self._name(),)
        rows = [row for name, row in self._kept().items() if name.startswith(names) and row.get("wake")]
        run = self.asked["until"] == _RUN_ENDED
        what = {"run_id": self.asked["number"]} if run else self.asked
        ask = max(rows, key=lambda row: row["wake_at"])["wake"] if rows else {**what, "hours": WAKE_HOURS}
        try:
            with _answers_within(ASK_TIMEOUT):
                said = _ask_to_wake(self.repo, _RUN_PATH if run else _WAKE_PATH, ask)
        except (RuntimeError, OSError, Unreadable) as exc:
            click.echo(f"canopy cannot start this conversation again for this, so this call waits: {exc}")
            return
        if not said["watching"]:        # the next read here says more
            click.echo(f"{said['link']}: canopy sets no wake-up for this ({said['outcome']}), so this call waits")
            return
        self.woken(ask)
        click.echo(f"{_with_wake_up(text, said)}\n{said['link']}: canopy waits for it until {said['expires_at']}")
        _answer_now()
        click.echo("canopy starts this conversation again when it is over, so don't wait for it again. You waited for this in this "
                   "turn already, so it did not wait a second time: it set the wake-up, as --wake does (one that was there stays "
                   "the only one). Do the other work that is left, say in your reply what is still coming, and end your turn.")
        raise SystemExit(NOT_YET)       # never 0: `canopy wait ... && <next>` must not go on


#: `until` of a wait for a workflow run, which has no other end.
_RUN_ENDED = "ended"
_TAKEN_BACK = "The wake-up set for this is taken back: canopy does not start this conversation again for it."
#: canopy-web refused, was not reached, or said nothing that can be read.
_NO_ANSWER = (RuntimeError, OSError, ValueError, KeyError, TypeError)


def _take_back(ask: Callable[[], dict]) -> bool:
    """Did canopy-web have a wait of this conversation to take back? Raises one of `_NO_ANSWER`."""
    with _answers_within(ASK_TIMEOUT):
        return bool(ask()["stopped"])


def _run_over(code: int, run_id: int, repo: str) -> None:
    """As `Held.over`, for a workflow run."""
    if code != 0 or not _main_conversation()[0]:
        return
    from orchestrator import canopy_web

    try:
        what = {"repo": repo or _rest("", "")["full_name"], "run_id": run_id}
        if _take_back(lambda: canopy_web.call("POST", f"{_RUN_PATH}/stop", what)):
            click.echo(_TAKEN_BACK)
    except (Unreadable, *_NO_ANSWER):
        pass        # most runs have none set
    _deploys_over(repo)


def _deploys_over(repo: str) -> None:
    """A run or a deploy just passed here. When that put live a pull request whose deploy this conversation is to be woken for, its
    wake-up goes too. Read anew for each: the run may be of something else, or a deploy without the change."""
    held = Held(repo)
    try:
        held._name(number=0, until="")       # the repo, when it is the folder's
    except (Unreadable, KeyError):
        return
    asks = [row["wake"] for name, row in held._kept().items()
            if name.startswith(f"{held.repo.lower()}#") and (row.get("wake") or {}).get("until") == "deployed"]
    for ask in {ask["number"]: ask for ask in asks}.values():
        try:
            code, text = read_deploy(ask["number"], held.repo, ask["workflow"], [])
        except Unreadable:
            continue        # not known: the wake-up stays
        if code == 0:
            click.echo(text)
            Held(held.repo, number=ask["number"], until="deployed", workflow=ask["workflow"]).over(0)


@contextmanager
def _answers_within(seconds: int):
    """Every request to canopy-web in here, the sign-in too, gives up after ``seconds`` without an answer."""
    before = os.environ.get("CANOPY_WEB_TIMEOUT")
    os.environ["CANOPY_WEB_TIMEOUT"] = str(seconds)
    try:
        yield
    finally:
        if before is None:
            del os.environ["CANOPY_WEB_TIMEOUT"]
        else:
            os.environ["CANOPY_WEB_TIMEOUT"] = before


def _ask_to_wake(repo: str, path: str, asked: dict) -> dict:
    """canopy-web's answer to a wait being set. A 200 that does not say what it did (a web page, nothing) is a refusal."""
    from orchestrator import canopy_web

    try:
        said = canopy_web.call("POST", path, {"repo": repo, **asked})
        if all(said[key] is not None for key in ("watching", "link", "note", "expires_at" if said["watching"] else "outcome")):
            return said
    except (ValueError, KeyError, TypeError):
        pass
    raise RuntimeError("canopy-web's answer cannot be read")


def _wake(read: Callable[[], Reading], *, repo: str, path: str = _WAKE_PATH, merged: Optional[list] = None, **asked) -> None:
    """Ask canopy to start this conversation again when the PR is settled. Read here first: what is settled
    already, or will never settle (nothing will merge it), is answered now, as without --wake. ``merged``: as in `read_deploy`."""
    code, text = wait_until(_first_say(read), INTERVAL, confirm=True)
    held = (Held(repo, number=asked["run_id"], until=_RUN_ENDED) if path == _RUN_PATH
            else Held(repo, **{k: v for k, v in asked.items() if k != "hours"}))
    if code != NOT_YET:
        held.over(code, merged=any(merged or ()))
        _finish(code, text)
    _answer_now()
    try:
        repo = repo or _rest("", repo)["full_name"]     # `gh repo view` is GraphQL
        said = _ask_to_wake(repo, path, asked)
    except (RuntimeError, OSError, Unreadable) as exc:      # refused, no login, canopy-web or GitHub not reached
        click.echo(f"{text}\ncanopy will NOT start this conversation again: {exc}\nDo not end the turn on this wait. "
                   f"Run the same command without --wake, with --seconds {DEFAULT_WAIT}, and again while it exits 3. "
                   "For a long one in a private repo: `canopy wait time <minutes>`, and look then")
        raise SystemExit(NOT_YET) from None
    click.echo(_with_wake_up(text, said) if said["watching"] else text)
    click.echo(f"{said['link']}: " + (f"canopy waits for it until {said['expires_at']}" if said["watching"]
                                      else said["outcome"]))
    click.echo(said["note"])
    if not said["watching"]:
        click.echo("run this again, without --wake, to read it")
    else:
        held.woken(asked)
    raise SystemExit(NOT_YET)       # never 0: `canopy wait ... && <next>` must not go on


def _too_long_to_hold(deploys: Deploys, repo: str, seconds: int) -> str:
    """What to say of a deploy that will not end within this call, or "" when it may, or when canopy could not wait for it
    (a private repo). Waiting the call out told an agent nothing but to use --wake."""
    if (left := deploys.left()) <= seconds or _rest("", repo).get("private") is not False:
        return ""
    return (f"\nnot waited for: a deploy here usually takes {round(deploys.usual / 60)} minutes, so this one has about "
            f"{round(left / 60)} to go")


def _finish(code: int, text: str, hint: str = "", not_yet: str = "") -> None:
    if code == NOT_YET and not not_yet:
        _answer_now()
    click.echo(text)
    if code == BAD and (why := _why(text)):
        click.echo(why)
    click.echo({0: "settled: good", BAD: "settled: not good", NOT_YET: not_yet or ("not settled yet" if hint else "not settled yet: run this again"),
                UNREADABLE: "GitHub could not be read"}[code])
    if code == NOT_YET and hint:
        click.echo(hint)
    raise SystemExit(code)


class _Seconds(click.IntRange):
    """A longer time than one call may wait is waited as far as it goes, not refused: a refusal waits for nothing."""

    def convert(self, value, param, ctx):
        seconds = super().convert(value, param, ctx)
        if seconds > MAX_WAIT:
            click.echo(f"canopy wait waits at most {MAX_WAIT} s a call, not {seconds}: waiting {MAX_WAIT}", err=True)
        return min(seconds, MAX_WAIT)


# `--timeout` and `-R` are the names agents reach for first (gh uses `-R`); they mean the same.
_seconds = click.option("--seconds", "--timeout", "seconds", type=_Seconds(0), default=DEFAULT_WAIT,
                        show_default=True, help="Longest this call waits. 0 reads once.")
_repo = click.option("--repo", "-R", default="", is_eager=True, metavar="OWNER/REPO", help="Default: the current directory's repo.")
_wake_flag = click.option("--wake", is_flag=True, help="Don't wait: end your turn, and canopy starts this conversation "
                          "again when it is over (an agent's turn, a public repo).")
_hours = click.option("--hours", type=click.IntRange(1, 24), default=WAKE_HOURS, show_default=True,
                      help="With --wake: start the conversation again after this long at the latest.")


#: A workflow run's number has ten digits or more; no repo has this many pull requests.
_RUN_IDS_FROM = 100_000_000


def _not_a_run(ctx: click.Context, _param: click.Parameter, number: int) -> int:
    if number >= _RUN_IDS_FROM:
        repo = ctx.params.get("repo") or "OWNER/REPO"
        raise click.BadParameter(f"{number} is a workflow run's number, and this takes a pull request's. For the run: "
                                 f"`canopy wait run {number} --repo {repo}`")
    return number


_pr_number = click.argument("number", type=int, callback=_not_a_run)


@click.group("wait")
def wait_group():
    """Wait for a PR's checks, its merge, its deploy, a workflow run, or a canopy plugin version: at most 270 s a call.

    Exit 0 settled and good, 1 settled and not good, 3 not yet (run it again), 4 unreadable.
    Give the Bash call a timeout of 270000 so it is not moved to the background.
    """


@wait_group.command("pr")
@_pr_number
@click.option("--merged", is_flag=True, help="Wait for the merge instead of the checks.")
@click.option("--checks", is_flag=True, hidden=True)        # what it does without --merged, said
@_wake_flag
@_hours
@_repo
@_seconds
def wait_pr(number: int, merged: bool, checks: bool, wake: bool, hours: int, repo: str, seconds: int):
    """Wait until PR NUMBER's checks have finished, or it is merged.

    In an agent's turn a second wait on the same merge sets the wake-up instead, as --wake does.
    """
    if merged and (checks or click.get_current_context().info_name == "checks"):
        raise click.UsageError("the checks or the merge? `canopy wait pr NUMBER` waits for the checks, and with --merged for the merge")
    if wake and not merged:
        raise click.UsageError("--wake waits for the merge, not for the checks alone: add --merged")
    if wake:
        _wake(lambda: read_merge(number, repo), number=number, repo=repo, until="merged", hours=hours)
    read = read_merge if merged else read_checks
    held = Held(repo, seconds, number=number, until="merged") if merged else None
    code, text = wait_until(_first_say(lambda: read(number, repo), held), seconds, confirm=merged and seconds >= INTERVAL,
                            every=MERGE_INTERVAL if merged else INTERVAL, pause=held.pause(seconds) if held else 0)
    if held:
        held.over(code)
    _finish(code, text, _wake_hint(f"pr {number} --merged", repo) if merged else "")


@wait_group.command("run")
@click.argument("run_id", type=int)
@_wake_flag
@_hours
@_repo
@_seconds
def wait_run(run_id: int, wake: bool, hours: int, repo: str, seconds: int):
    """Wait until workflow run RUN_ID has finished.

    In an agent's turn a second wait on the same run sets the wake-up instead, as --wake does.
    """
    if wake:
        _wake(lambda: read_run(run_id, repo), repo=repo, path=_RUN_PATH, run_id=run_id, hours=hours)
    held = Held(repo, seconds, number=run_id, until=_RUN_ENDED)
    code, text = wait_until(_first_say(lambda: read_run(run_id, repo), held), seconds, pause=held.pause(seconds))
    held.over(code)
    _finish(code, text, _wake_hint(f"run {run_id}", repo))


@wait_group.command("deploy")
@_pr_number
@click.option("--workflow", default=DEPLOY, show_default=True, help="The deploy workflow's file name.")
@_wake_flag
@_hours
@_repo
@_seconds
@click.pass_context
def wait_deploy(ctx: click.Context, number: int, workflow: str, wake: bool, hours: int, repo: str, seconds: int):
    """Wait until a deploy that carries merged PR NUMBER has finished.

    Follows the change, not a run: a waiting deploy that a newer one replaces does not end the wait. In an agent's
    turn it answers at once when the deploy usually takes longer than this call; --seconds waits all the same. A second
    wait on it there sets the wake-up instead, as --wake does.
    To start one: canopy deploy NUMBER.
    """
    merged: list = []
    if wake:
        _wake(lambda: read_deploy(number, repo, workflow, merged), merged=merged, number=number, repo=repo, until="deployed",
              workflow=workflow, hours=hours)
    hint = _wake_hint(f"deploy {number}" + ("" if workflow == DEPLOY else f" --workflow {workflow}"), repo)
    may_leave = bool(hint) and ctx.get_parameter_source("seconds") is click.core.ParameterSource.DEFAULT
    held = Held(repo, seconds, number=number, until="deployed", workflow=workflow)
    left: list = []
    missing: list = []

    def read():         # asked at every read: a deploy just started is not listed at the first
        deploys = Deploys(number, repo, workflow)
        merged[:] = [deploys.state == "MERGED"]
        verdict, text = deploys.reading(workflow)
        if verdict is None and held.before() and deploys.unlisted and deploys.failed:
            deploys.unlisted = False        # a whole wait ago no newer run was listed either: it failed
            verdict, text = deploys.reading(workflow)
        if verdict is None:
            held.unsettled(text)
        if verdict is None and may_leave and not held.before() and (why := _too_long_to_hold(deploys, repo, seconds)):
            left.append(why)
            return 0, text + why        # ends the wait
        if deploys.unlisted:
            missing.append(1)
            if len(missing) > 1:        # not in GitHub's lists twice in a row: holding the turn on it starts nothing
                left.append("")
                return 0, text
        else:
            missing.clear()
        return verdict, text

    # Confirmed, because a deploy just requested takes a moment to be listed.
    code, text = wait_until(_first_say(read), seconds, confirm=seconds >= INTERVAL, pause=held.pause(seconds))
    code = NOT_YET if left else code
    held.over(code, merged=any(merged))
    if code == 0:
        _deploys_over(repo)     # one deploy often carries several pull requests
    _finish(code, text, hint)


#: The one repo whose version is the canopy plugin's.
PLUGIN_REPO = "dimagi-internal/canopy"


@wait_group.command("time")
@click.argument("minutes", type=click.IntRange(0, 24 * 60))
def wait_time(minutes: int):
    """End your turn, and canopy starts this conversation again in MINUTES, once.

    For an agent whose wait is for something no other `canopy wait` covers: a learning run it started, a job
    that runs every fifteen minutes. From 5 minutes to a day; setting it again moves it, 0 takes it back.
    Always exits 3 when it is set, so nothing after it in the same command runs.
    """
    from orchestrator import canopy_web

    try:
        said = canopy_web.call("POST", _TIME_PATH, {"minutes": minutes})
        if not isinstance(said, dict) or not said.get("note"):
            raise ValueError("canopy-web's answer cannot be read")
    except (RuntimeError, OSError, ValueError) as exc:      # refused, no login, canopy-web not reached, a web page
        _answer_now()
        click.echo(f"canopy will NOT start this conversation again: {exc}\nDo not end the turn on this wait. Look again "
                   "yourself, in calls of at most 270 s that loop a check with short sleeps inside")
        raise SystemExit(NOT_YET) from None
    if said.get("at"):
        _answer_now()
        click.echo(f"canopy starts this conversation again at {said['at']}")
    click.echo(said["note"])
    raise SystemExit(NOT_YET if said.get("at") else 0)


@wait_group.command("plugin")
@click.argument("version", required=False, default="")
@click.option("--for-pr", type=int, metavar="NUMBER", help="Instead of VERSION: the first version holding this merged canopy PR.")
@click.option("--repo", "-R", type=click.Choice([PLUGIN_REPO]), default=PLUGIN_REPO, show_default=True,
              help="The repo of --for-pr. Only canopy's own.")
@click.option("--seconds", "--timeout", "seconds", type=_Seconds(0), default=0, show_default=True,
              help="Longest this call waits. 0 reads once: a plugin seldom arrives while you wait.")
def wait_plugin(version: str, for_pr: Optional[int], repo: str, seconds: int):
    """Is canopy plugin VERSION, or a later one, installed on this machine?

    The `canopy` command and the plugin (rules, hooks, skills) are updated separately, so
    `canopy --version` does not answer this. Exit 0 is about the files a new session loads,
    not about what a running session has loaded.
    """
    if bool(version) == (for_pr is not None):
        raise click.UsageError("give a VERSION or --for-pr NUMBER, one of the two")
    if version and not re.fullmatch(r"\d+(\.\d+)+", version):
        raise click.UsageError(f"{version!r} is not a version like 1.2.3")
    asked = version or f"--for-pr {for_pr}"
    _finish(*wait_until(lambda: read_plugin(version, for_pr, repo), seconds),
            not_yet="not there yet. Don't hold the turn open or poll for it: a machine updates its plugin around turns, "
                    "not for a waiting one, and canopy cannot start this conversation again for this (there is no --wake). "
                    f"Say in your reply what is left to check, end the turn, and run this in a later one: canopy wait plugin {asked}")
