"""What each merge-queue check caught: real problems, or noise?

    canopy ci caught <owner>/<repo>              # the last 14 days
    canopy ci caught <owner>/<repo> --days 30

Reads every merge-queue run that failed and asks what its pull request did next:

  changed    someone pushed a change before it merged: the check most likely caught something
  unchanged  the same code merged later: a flake, a conflict or the runner, not a bug
  open       not merged yet, so not known
  dragged    the run was built on top of another failed one, and says nothing about its own PR

A step whose failures are mostly `unchanged` costs more than it finds. `changed` counts
fixes to a test or a wording too, so read a few before calling a step valuable. What the queue
missed is listed as reverts: merged pull requests that take back an earlier one.

Repos without a merge queue have nothing to read. Exit 0 read, 1 usage or GitHub error.
"""
from __future__ import annotations

import argparse
import collections
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import re
import sys

from orchestrator.ci_health import gh_json

FAILED = {"failure", "timed_out", "startup_failure"}
#: gh-readonly-queue/<base>/pr-<number>-<sha the entry was built on>
QUEUE_BRANCH = re.compile(r"/pr-(\d+)-([0-9a-f]{40})$")
WORKERS = 8


def verdict(failed_at, commits, merged_at):
    """What a pull request did after a failure: `changed`, `unchanged` or `open`. A merge of
    the base branch into it (more than one parent) is not a change of its own."""
    if any(failed_at < c["commit"]["committer"]["date"] and len(c.get("parents") or []) < 2
           and (not merged_at or c["commit"]["committer"]["date"] < merged_at) for c in commits):
        return "changed"
    return "unchanged" if merged_at else "open"


def failed_steps(jobs):
    """`job › step` for each failed step. A gate job that only reports the others is left out
    when something else failed."""
    found = {(re.sub(r" \(\d+/\d+\)$", "", j["name"]),
              next((s["name"] for s in j.get("steps") or [] if s.get("conclusion") in FAILED), "did not start"))
             for j in jobs if j.get("conclusion") in FAILED}
    real = {f for f in found if f[1] != "Every job passed"}
    return sorted(" › ".join(f) for f in (real or found))


def read(repo, since):
    """(every queue run finished since then, one row per failure), or None when unreadable."""
    listed = gh_json(f"repos/{repo}/actions/runs?event=merge_group&created=>={since}&per_page=100")
    if not isinstance(listed, dict) or "workflow_runs" not in listed:
        return None
    runs = [r for r in listed["workflow_runs"] if r.get("conclusion") in FAILED | {"success"}]
    failed = [(r, m) for r in runs if r["conclusion"] in FAILED
              for m in [QUEUE_BRANCH.search(r["head_branch"] or "")] if m]
    broken = {r["head_sha"] for r, _ in failed}
    with ThreadPoolExecutor(WORKERS) as pool:
        numbers = sorted({m[1] for _, m in failed})
        pulls = dict(zip(numbers, pool.map(
            lambda n: (gh_json(f"repos/{repo}/pulls/{n}", paginate=False),
                       gh_json(f"repos/{repo}/pulls/{n}/commits?per_page=100")), numbers)))

        def row(pair):
            run, match = pair
            pull, commits = pulls[match[1]]
            jobs = gh_json(f"repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100")
            if None in (pull, commits, jobs):
                outcome = "unread"
            elif match[2] in broken:
                outcome = "dragged"
            else:
                outcome = verdict(run["updated_at"], commits, pull.get("merged_at"))
            return {"pr": int(match[1]), "at": run["created_at"], "url": run["html_url"],
                    "outcome": outcome, "steps": failed_steps((jobs or {}).get("jobs", []))}

        return runs, list(pool.map(row, failed))


def reverts(repo, since):
    found = gh_json(f"search/issues?q=repo:{repo}+is:pr+is:merged+merged:>={since[:10]}+revert+in:title&per_page=50",
                    paginate=False)
    return None if found is None else [{"pr": i["number"], "title": i["title"]} for i in found.get("items", [])
                                       if re.match(r"(?i)revert\b", i["title"])]


def by_step(rows):
    """{step: counts of outcomes}. One pull request failing the same step the same way twice counts once."""
    table = collections.defaultdict(collections.Counter)
    seen = set()
    for row in rows:
        for step in row["steps"]:
            if row["outcome"] == "dragged" or (row["pr"], step, row["outcome"]) in seen:
                continue
            seen.add((row["pr"], step, row["outcome"]))
            table[step][row["outcome"]] += 1
    return dict(sorted(table.items(), key=lambda kv: -sum(kv[1].values())))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="canopy ci caught", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("repo", help="<owner>/<repo>")
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--json", action="store_true", help="Machine-readable output, with every failure")
    args = ap.parse_args(argv)
    since = f"{datetime.now(timezone.utc) - timedelta(days=args.days):%Y-%m-%dT%H:%M:%SZ}"
    found = read(args.repo, since)
    if found is None:
        print("could not read the merge-queue runs", file=sys.stderr)
        return 1
    runs, rows = found
    taken_back = reverts(args.repo, since)
    steps = by_step(rows)
    if args.json:
        print(json.dumps({"runs": len(runs), "failures": rows, "steps": steps, "reverts": taken_back}, indent=2))
        return 0
    dragged = sum(r["outcome"] == "dragged" for r in rows)
    print(f"{args.repo}, {args.days} days: {len(rows)} of {len(runs)} merge-queue runs failed, "
          f"{dragged} of them dragged down by the entry ahead")
    # GitHub's run listing stops at 1000 results, silently.
    if len(runs) >= 900:
        print("  (GitHub lists at most 1000 runs: older ones may be missing, use fewer --days)")
    if steps:
        print(f"\n  {'changed':>8} {'unchanged':>10} {'open':>5}  what failed (pull requests)")
    for step, n in steps.items():
        print(f"  {n['changed']:>8} {n['unchanged']:>10} {n['open']:>5}  {step}"
              + (f"  ({n['unread']} unread)" if n["unread"] else ""))
    print("\n  Reverts: " + ("unread" if taken_back is None else
                             "; ".join(f"#{r['pr']} {r['title']}" for r in taken_back) or "none"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
