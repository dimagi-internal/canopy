"""`canopy wait pr|run|deploy` — one bounded wait on GitHub: the state table and a verdict.

An agent waits for CI in steps the prompt cache survives (`plugins/canopy/hooks/sleep_cap_guard.py`):
one foreground call of at most 270 s, then another if it is not done. This is that call, so nobody
writes the polling loop by hand. It reads, never merges.

    canopy wait pr 42             until every check has finished
    canopy wait pr 42 --merged    until the PR is merged, or nothing will merge it
    canopy wait run 1234567       until a workflow run has finished
    canopy wait deploy 42         until a deploy that carries that merged PR has finished, whichever run that is

Exit: 0 settled and good · 1 settled and not good (a check failed, the PR closed or fell out of the
merge queue or is unmergeable in it, a required check failed under auto-merge, the run failed) · 3 not settled yet, run it again · 4 GitHub could not be read.
A PR with no checks at all is 3, never 0: no checks is also what a dropped event looks like
(agent-core/shipping.md Step 0).
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from typing import Callable, Optional

import click

DEFAULT_WAIT = 240
MAX_WAIT = 270
INTERVAL = 15
BAD, NOT_YET, UNREADABLE = 1, 3, 4
#: What `gh pr checks` says when the PR has none; it exits 1 with no JSON.
_NO_CHECKS = "no checks reported"
_FAILED = {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "STARTUP_FAILURE", "ACTION_REQUIRED"}
#: A commit status that has not reported yet. A check run still going has no conclusion at all.
_RUNNING = {"PENDING", "EXPECTED"}
_MERGE_QUERY = ("query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name)"
                "{pullRequest(number:$number){state isDraft isInMergeQueue autoMergeRequest{enabledAt} "
                "timelineItems(itemTypes:[REMOVED_FROM_MERGE_QUEUE_EVENT],last:1){nodes{"
                "...on RemovedFromMergeQueueEvent{createdAt reason beforeCommit{statusCheckRollup{contexts(first:100){"
                "nodes{...on CheckRun{name conclusion detailsUrl}}}}}}}}}}}")
_HEAD_CHECKS_QUERY = ("query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name)"
                      "{pullRequest(number:$number){commits(last:1){nodes{commit{statusCheckRollup{contexts(first:100){nodes{"
                      "...on CheckRun{name conclusion startedAt detailsUrl isRequired(pullRequestNumber:$number)}"
                      "...on StatusContext{context state targetUrl isRequired(pullRequestNumber:$number)}}}}}}}}}}")

#: The checks on the commit the merge queue is testing now: the PR merged with main.
_QUEUE_CHECKS_QUERY = ("query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name)"
                       "{pullRequest(number:$number){id commits(last:1){nodes{commit{oid committedDate}}} "
                       "mergeQueueEntry{state headCommit{committedDate statusCheckRollup{contexts(first:100){"
                       "nodes{...on CheckRun{name conclusion detailsUrl}}}}}}}}}")

#: (verdict or None while it is unsettled, the text to print)
Reading = tuple[Optional[int], str]


class Unreadable(Exception):
    """GitHub did not answer the question."""


class SignInRefused(Unreadable):
    """GitHub refused the token itself, so asking again with it cannot help."""

    def __init__(self):
        super().__init__("GitHub refused this session's sign-in (401 Bad credentials): its token has expired or "
                         "was revoked. `gh auth status` says which token that is")


#: GitHub's words for a token it does not accept at all (401).
_BAD_TOKEN = "Bad credentials"


def gh_json(args: list, timeout: float = 30):
    try:
        r = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Unreadable(str(exc)) from exc
    # `gh pr checks` exits 1 (failed) and 8 (pending) with the JSON still on stdout.
    try:
        doc = json.loads(r.stdout)
    except ValueError:
        said = (r.stderr or r.stdout).strip()
        if _BAD_TOKEN in said:
            raise SignInRefused() from None
        raise Unreadable(said[:300] or f"gh exited {r.returncode}") from None
    # `gh api` prints GitHub's refusal on stdout as JSON, which would read as an answer with nothing in it.
    if isinstance(doc, dict) and doc.get("message") == _BAD_TOKEN:
        raise SignInRefused()
    return doc


#: What GitHub says when a token may not read check runs. A fine-grained PAT cannot be granted
#: Checks at all, so for an agent lent one, `gh pr checks` (statusCheckRollup) is always refused.
_TOKEN_REFUSED = "Resource not accessible by personal access token"


def _rows_from_actions(number: int, repo: str) -> list:
    """The PR head's workflow runs and commit statuses, as `gh pr checks` rows. Both are readable
    with a fine-grained token. Check runs posted by other GitHub Apps are not in either."""
    sha = gh_json(["pr", "view", str(number), "--json", "headRefOid",
                   *(["--repo", repo] if repo else [])])["headRefOid"]
    where = repo or "{owner}/{repo}"   # gh fills the placeholders from the checkout
    runs = gh_json(["api", f"repos/{where}/actions/runs?head_sha={sha}&per_page=100"]).get("workflow_runs") or []
    statuses = gh_json(["api", f"repos/{where}/commits/{sha}/status"]).get("statuses") or []
    rows = []
    for run in runs:
        if run.get("status") != "completed":
            rows.append({"name": run.get("name"), "state": (run.get("status") or "PENDING").upper(), "bucket": "pending"})
        else:
            c = (run.get("conclusion") or "").lower()
            bucket = "pass" if c == "success" else "skipping" if c in ("skipped", "neutral") else "cancel" if c == "cancelled" else "fail"
            rows.append({"name": run.get("name"), "state": c.upper() or "UNKNOWN", "bucket": bucket})
    for s in statuses:
        state = s.get("state") or "pending"
        bucket = {"success": "pass", "pending": "pending"}.get(state, "fail")
        rows.append({"name": s.get("context"), "state": state.upper(), "bucket": bucket})
    return rows


def read_checks(number: int, repo: str) -> Reading:
    args = ["pr", "checks", str(number), "--json", "name,state,bucket"]
    via = ""
    try:
        rows = gh_json(args + (["--repo", repo] if repo else []))
    except Unreadable as exc:
        if _TOKEN_REFUSED in str(exc):
            rows = _rows_from_actions(number, repo)
            via = " (from Actions runs + commit statuses: this token may not read check runs)"
        elif _NO_CHECKS in str(exc):
            rows = []
        else:
            raise
    if not rows:
        return None, f"PR #{number}: no checks reported (none here, or a dropped event: shipping.md Step 0)"
    by_state: dict = {}
    for row in rows:
        by_state.setdefault(row["state"], []).append(row["name"])
    table = [f"{state}: {len(names)}" + ("" if state in ("SUCCESS", "SKIPPED") else f"  ({', '.join(sorted(names))})")
             for state, names in sorted(by_state.items())]
    buckets = {row["bucket"] for row in rows}
    verdict = None if "pending" in buckets else BAD if buckets & {"fail", "cancel"} else 0
    return verdict, "\n".join([f"PR #{number} checks{via}", *table])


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


def _pull_request(query: str, number: int, repo: str) -> dict:
    owner, _, name = repo.partition("/")
    doc = gh_json(["api", "graphql", "-f", f"query={query}", "-F", f"number={number}",
                   "-F", f"owner={owner or '{owner}'}", "-F", f"name={name or '{repo}'}"])
    return ((doc.get("data") or {}).get("repository") or {}).get("pullRequest") or {}


def _waiting_for(number: int, running: list, finished: int) -> str:
    """What auto-merge is waiting for. With nothing running the PR may be stuck, not slow, so say how to move it."""
    if running:
        return f"  still running: {', '.join(sorted(running))}"
    if finished:
        return (f"  no check is running ({finished} finished). If it stays like this and they passed, the queue never "
                f"took it: gh pr merge {number} --disable-auto, then gh pr merge {number} --auto")
    return "  no check has started on its last commit. If it stays like this, push an empty commit to start CI"


def _head_checks(number: int, repo: str) -> tuple[list, bool, str]:
    """The head commit's failed checks as lines, whether a required one is among them, and what the
    PR is waiting for. Extra to the merge state, so checks that cannot be read are no failure. A token
    refused the rollup gets the names from Actions, which does not say which are required."""
    try:
        commits = (_pull_request(_HEAD_CHECKS_QUERY, number, repo).get("commits") or {}).get("nodes") or []
    except Unreadable as exc:
        if _TOKEN_REFUSED not in str(exc):
            return [], False, ""
        try:
            rows = _rows_from_actions(number, repo)
        except Unreadable:
            return [], False, ""
        running = [r["name"] for r in rows if r["bucket"] == "pending"]
        return ([f"  {r['state']}: {r['name']}" for r in rows if r["bucket"] in ("fail", "cancel")], False,
                _waiting_for(number, running, len(rows) - len(running)))
    # A check run again as a new run leaves the old one listed: only the newest of each name counts.
    newest: dict = {}
    for commit in commits:
        rollup = ((commit or {}).get("commit") or {}).get("statusCheckRollup") or {}
        for c in filter(None, (rollup.get("contexts") or {}).get("nodes") or []):
            name = c.get("name") or c.get("context")
            if name not in newest or (c.get("startedAt") or "") >= (newest[name].get("startedAt") or ""):
                newest[name] = c
    failed = {n: c for n, c in newest.items() if (c.get("conclusion") or c.get("state")) in _FAILED}
    lines = [f"  {c.get('conclusion') or c.get('state')}{' (required)' if c.get('isRequired') else ''}: "
             f"{name}  {c.get('detailsUrl') or c.get('targetUrl') or ''}".rstrip() for name, c in failed.items()]
    running = [n for n, c in newest.items() if (c.get("conclusion") or c.get("state") or "PENDING") in _RUNNING]
    return (lines, any(c.get("isRequired") for c in failed.values()),
            _waiting_for(number, running, len(newest) - len(running)))


def read_merge(number: int, repo: str) -> Reading:
    pr = _pull_request(_MERGE_QUERY, number, repo)
    if not pr:
        raise Unreadable(f"PR #{number} not found")
    if pr["state"] != "OPEN":
        return (0 if pr["state"] == "MERGED" else BAD), f"PR #{number}: {pr['state']}"
    if pr["isInMergeQueue"]:
        # A failed job is named, not settled: the queue may test the PR again before it drops it.
        # UNMERGEABLE is settled: the queue has given up on it, yet keeps it, and refuses a push of the fix.
        head = f"PR #{number}: OPEN, in the merge queue"
        try:
            queued = _pull_request(_QUEUE_CHECKS_QUERY, number, repo)
        except Unreadable:      # extra to the queue state, so not reading it is not news
            queued = {}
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
    if pr["autoMergeRequest"]:
        failed, required, waiting_for = _head_checks(number, repo)
        head = f"PR #{number}: OPEN, auto-merge on"
        if required:
            head += ", but a required check failed: it will not merge until that passes"
        elif failed:
            head += "; failed so far:"
        return (BAD if required else None), "\n".join([head, *failed, *([waiting_for] if waiting_for and not required else [])])
    why = _ejection(pr)
    return BAD, (f"PR #{number}: OPEN, not in the merge queue and auto-merge off: nothing will merge it"
                 + (f"\n{why}" if why else ""))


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
    jobs = [f"{j['conclusion'] or j['status']}: {j['name']}" for j in doc.get("jobs") or []]
    if doc["status"] != "completed":
        return None, "\n".join([head, *jobs])
    if doc["conclusion"] == "cancelled" and (instead := _took_its_place(run_id, doc, repo)):
        jobs.append(instead)
    return (0 if doc["conclusion"] in ("success", "skipped", "neutral") else BAD), "\n".join([head, *jobs])


#: What a deploy workflow that ships main as it is when the run STARTS prints once it has picked its commit
#: (canopy-web's guard job). The run's own headSha is main when it was requested, which can be older.
_SHIPS = re.compile(r"Deploying main tip ([0-9a-f]{40})")


def _contains(sha: str, commit: str, where: str) -> bool:
    """Is ``commit`` in ``sha``'s history?"""
    if sha == commit:
        return True
    return gh_json(["api", f"repos/{where}/compare/{commit}...{sha}?per_page=1"]).get("status") == "ahead"


def _shipped_sha(run_id: int, where: str) -> str:
    """The commit a started run says it ships, from its first job's log; "" when it does not say (yet)."""
    jobs = gh_json(["api", f"repos/{where}/actions/runs/{run_id}/jobs"]).get("jobs") or []
    if not jobs or jobs[0].get("status") != "completed":
        return ""       # GitHub has no log for a job before it ends
    try:
        r = subprocess.run(["gh", "api", "--allow-escape-sequences", f"repos/{where}/actions/jobs/{jobs[0]['id']}/logs"],
                           capture_output=True, text=True, errors="replace", timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Unreadable(str(exc)) from exc
    found = _SHIPS.search(r.stdout or "")
    return found.group(1) if found else ""


def read_deploy(number: int, repo: str, workflow: str) -> Reading:
    """Has a deploy carrying this merged PR finished? A newer waiting run cancels an older one, so no single run
    number answers that: look at every run that ended after the merge, oldest first, for one that has the commit."""
    in_repo = ["--repo", repo] if repo else []
    where = repo or "{owner}/{repo}"
    pr = gh_json(["pr", "view", str(number), "--json", "state,mergeCommit,mergedAt,baseRefName", *in_repo])
    if pr["state"] != "MERGED":
        return (None if pr["state"] == "OPEN" else BAD), f"PR #{number}: {pr['state']}, not merged, so no deploy can carry it"
    commit = pr["mergeCommit"]["oid"]
    head = f"PR #{number}: merged as {commit[:9]}"
    runs = gh_json(["run", "list", "--workflow", workflow, "--branch", pr["baseRefName"], "--limit", "30",
                    "--json", "databaseId,status,conclusion,headSha,updatedAt", *in_repo])
    waiting, failed = [], []
    for run in sorted(runs, key=lambda r: r["databaseId"]):
        done = run["status"] == "completed"
        if run["conclusion"] in ("cancelled", "skipped") or (done and run["updatedAt"] < pr["mergedAt"]):
            continue
        name = f"run {run['databaseId']}"
        carries = _contains(run["headSha"], commit, where)
        if not carries and run["status"] in ("completed", "in_progress"):
            ships = _shipped_sha(run["databaseId"], where)
            carries = bool(ships) and _contains(ships, commit, where)
            if not carries and (done or ships):
                continue        # it started before the merge: it ships without this change
        if not done:
            waiting.append(f"{name}: {run['status']}, " + ("carries it" if carries else "may carry it: not known until it starts"))
        elif run["conclusion"] == "success":
            return 0, f"{head}\n{name} deployed it"
        else:
            failed.append(f"{name}: {run['conclusion']}, and it carried this change")
    if waiting:
        return None, "\n".join([head, *failed, *waiting])
    return BAD, "\n".join([head, *failed, f"no {workflow} run carries it now: start a deploy"])


def wait_until(read: Callable[[], Reading], seconds: int, *, confirm: bool = False,
               sleep: Callable = time.sleep, clock: Callable = time.monotonic) -> tuple[int, str]:
    """Poll ``read`` for up to ``seconds``. ``confirm``: believe a bad verdict only when the next
    read repeats it (a PR moving from auto-merge into the queue is briefly in neither).
    The first read failing ends the wait, and so does a refused sign-in; any other later failure is a
    blip, retried until the time is up."""
    deadline = clock() + seconds
    text, last_bad = "", False
    while True:
        error = ""
        try:
            verdict, text = read()
        except Unreadable as exc:
            if not text or isinstance(exc, SignInRefused):
                return UNREADABLE, "\n".join(filter(None, [text, f"could not read GitHub: {exc}"]))
            verdict, error = None, f"\n(the last read failed: {exc})"
        if verdict == 0 or (verdict == BAD and (last_bad or not confirm)):
            return verdict, text
        last_bad = verdict == BAD
        if clock() + INTERVAL > deadline:
            return (UNREADABLE if error else NOT_YET), text + error
        sleep(INTERVAL)


def _finish(code: int, text: str) -> None:
    click.echo(text)
    click.echo({0: "settled: good", BAD: "settled: not good", NOT_YET: "not settled yet: run this again",
                UNREADABLE: "GitHub could not be read"}[code])
    raise SystemExit(code)


# `--timeout` and `-R` are the names agents reach for first (gh uses `-R`); they mean the same.
_seconds = click.option("--seconds", "--timeout", "seconds", type=click.IntRange(0, MAX_WAIT), default=DEFAULT_WAIT,
                        show_default=True, help="Longest this call waits. 0 reads once.")
_repo = click.option("--repo", "-R", default="", metavar="OWNER/REPO", help="Default: the current directory's repo.")


@click.group("wait")
def wait_group():
    """Wait for a PR's checks, its merge, its deploy, or a workflow run: at most 270 s a call.

    Exit 0 settled and good, 1 settled and not good, 3 not yet (run it again), 4 unreadable.
    Give the Bash call a timeout of 270000 so it is not moved to the background.
    """


@wait_group.command("pr")
@click.argument("number", type=int)
@click.option("--merged", is_flag=True, help="Wait for the merge instead of the checks.")
@_repo
@_seconds
def wait_pr(number: int, merged: bool, repo: str, seconds: int):
    """Wait until PR NUMBER's checks have finished, or it is merged."""
    read = read_merge if merged else read_checks
    _finish(*wait_until(lambda: read(number, repo), seconds, confirm=merged and seconds >= INTERVAL))


@wait_group.command("run")
@click.argument("run_id", type=int)
@_repo
@_seconds
def wait_run(run_id: int, repo: str, seconds: int):
    """Wait until workflow run RUN_ID has finished."""
    _finish(*wait_until(lambda: read_run(run_id, repo), seconds))


@wait_group.command("deploy")
@click.argument("number", type=int)
@click.option("--workflow", default="deploy-labs.yml", show_default=True, help="The deploy workflow's file name.")
@_repo
@_seconds
def wait_deploy(number: int, workflow: str, repo: str, seconds: int):
    """Wait until a deploy that carries merged PR NUMBER has finished.

    Follows the change, not a run: a waiting deploy that a newer one replaces does not end the wait.
    """
    # Confirmed, because a deploy just requested takes a moment to be listed.
    _finish(*wait_until(lambda: read_deploy(number, repo, workflow), seconds, confirm=seconds >= INTERVAL))
