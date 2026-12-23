"""Which workflows keep failing on the default branch?

    canopy ci failing --org <org> --repos api,web
    canopy ci failing --org <org> --repos api,web --json

Nobody is told when a scheduled or post-merge job fails: there is no PR to turn red. This
lists every active workflow whose newest finished runs on the default branch failed twice or
more in a row, with the length of the streak, its last success and its newest run. One failure
followed by a success is not listed.

Cancelled and skipped runs say nothing about the code, so they neither extend nor end a streak.
Runs from pull requests are left out: a fork's branch can share the default branch's name.
A workflow with no finished run inside --days is counted as quiet, not judged.

A repo, or a single workflow, that could not be read is reported as unread, never as fine.

Exit 0 everything read and nothing listed, 2 something listed, 1 nothing listed but something
unread (or a usage error).
"""
from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from orchestrator.ci_health import gh_json

FAILED = {"failure", "timed_out", "startup_failure"}
PULL_REQUEST_EVENTS = {"pull_request", "pull_request_target"}
PAGE = 50
WORKERS = 8


def streak(runs):
    """(failures in a row, the run that ended the streak or None, newest judged run or None).

    `runs` is newest first, as GitHub returns them."""
    judged = [r for r in runs
              if r.get("event") not in PULL_REQUEST_EVENTS
              and (r.get("conclusion") in FAILED or r.get("conclusion") == "success")]
    count = 0
    for run in judged:
        if run["conclusion"] == "success":
            return count, run, judged[0]
        count += 1
    return count, None, judged[0] if judged else None


def _runs(repo, workflow_id, branch, **query):
    """One page of runs, newest first. None when GitHub could not be read."""
    extra = "".join(f"&{k}={v}" for k, v in query.items())
    data = gh_json(f"repos/{repo}/actions/workflows/{workflow_id}/runs"
                   f"?branch={quote(branch, safe='')}{extra}", paginate=False)
    return data.get("workflow_runs") if isinstance(data, dict) else None


def judge(repo, workflow, branch, since, minimum):
    """One workflow: {"state": failing | ok | quiet | unread, ...}."""
    found = {"repo": repo, "workflow": workflow["name"], "path": workflow.get("path", "")}
    runs = _runs(repo, workflow["id"], branch, status="completed", per_page=PAGE)
    if runs is None:
        return {**found, "state": "unread"}
    count, success, newest = streak(runs)
    if newest is None or newest["created_at"] < since:
        return {**found, "state": "quiet"}
    if count < minimum:
        return {**found, "state": "ok"}
    # The streak fills the page: more failures may lie behind it, and so does the last success.
    at_least = success is None and len(runs) >= PAGE
    last_success = success["created_at"] if success else None
    if at_least:
        older = _runs(repo, workflow["id"], branch, status="success", per_page=1)
        if older is None:
            last_success = "unread"
        elif older:
            last_success = older[0]["created_at"]
    return {**found, "state": "failing", "failures": count, "at_least": at_least,
            "last_success": last_success, "newest_run": newest["html_url"],
            "newest_at": newest["created_at"], "event": newest.get("event", "")}


def survey(repo, since, minimum, pool):
    """Every active workflow of one repo, or None when the repo could not be read."""
    info = gh_json(f"repos/{repo}", paginate=False)
    if not isinstance(info, dict) or not info.get("default_branch"):
        return None
    listed = gh_json(f"repos/{repo}/actions/workflows?per_page=100")
    if not isinstance(listed, dict) or "workflows" not in listed:
        return None
    active = [w for w in listed["workflows"] if w.get("state") == "active"]
    return list(pool.map(
        lambda w: judge(repo, w, info["default_branch"], since, minimum), active))


def _line(row):
    count = f"{row['failures']}{'+' if row['at_least'] else ''}"
    last = row["last_success"]
    last = {"unread": "last success unread", None: "no success on record"}.get(
        last, f"last success {last[:10]}" if last else "")
    return (f"  {row['repo']}: {row['workflow']} — {count} failures in a row, {last}, "
            f"newest {row['newest_at'][:10]} ({row['event']})\n      {row['newest_run']}")


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="canopy ci failing", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--org", required=True, help="GitHub organisation or owner")
    ap.add_argument("--repos", required=True, help="Comma-separated repo names")
    ap.add_argument("--min", type=int, default=2, dest="minimum",
                    help="Failures in a row before a workflow is listed (default 2)")
    ap.add_argument("--days", type=int, default=30,
                    help="Leave out a workflow whose newest finished run is older (default 30)")
    ap.add_argument("--json", action="store_true", help="Machine-readable output")
    args = ap.parse_args(argv)
    if args.minimum < 1:
        ap.error("--min must be 1 or more")

    names = [r.strip() for r in args.repos.split(",") if r.strip()]
    if not names:
        ap.error("--repos names no repo")
    since = f"{datetime.now(timezone.utc) - timedelta(days=args.days):%Y-%m-%dT%H:%M:%SZ}"

    rows, unread = [], []
    # Two pools: a repo waits on its workflows, so sharing one could leave no worker to run them.
    with ThreadPoolExecutor(WORKERS) as pool, ThreadPoolExecutor(len(names)) as repos:
        surveys = repos.map(lambda n: survey(f"{args.org}/{n}", since, args.minimum, pool), names)
        for name, found in zip(names, surveys):
            if found is None:
                unread.append(f"{args.org}/{name}")
            else:
                rows += found

    failing = sorted((r for r in rows if r["state"] == "failing"),
                     key=lambda r: (-r["failures"], r["repo"], r["workflow"]))
    unread += [f"{r['repo']}: {r['workflow']}" for r in rows if r["state"] == "unread"]
    quiet = sum(r["state"] == "quiet" for r in rows)
    judged = sum(r["state"] in ("ok", "failing") for r in rows)

    if args.json:
        print(json.dumps({"failing": failing, "unread": unread, "judged": judged,
                          "quiet": quiet}, indent=2))
    else:
        print(f"{len(failing)} workflow(s) failing on the default branch, of {judged} judged "
              f"({quiet} with no finished run in {args.days} days)")
        for row in failing:
            print(_line(row))
        if unread:
            print("UNREAD, so not known to be fine:")
            for what in unread:
                print(f"  {what}")
    return 2 if failing else 1 if unread else 0


if __name__ == "__main__":
    sys.exit(main())
