"""Is CI broken across repos, or were they only quiet?

    canopy ci health --org <org> --since <YYYY-MM-DD>
    canopy ci health --org <org> --since <YYYY-MM-DD> --repos api,web

"No workflow runs" has two causes that look the same from outside: nothing was pushed, or
pushes stopped producing runs. Only the second is an outage. This pairs each repo's runs
with its COMMITS in the same window and sets aside every idle repo, since a sample of idle
repos will happily agree with itself. It also reads GitHub's own status feed.

It reports the CURRENT state of past runs: re-running a run that died rewrites what this
sees, so for the original picture read that run's first attempt.

Exit 0 no outage evidence, 2 outage suspected (see the verdict), 1 usage or tool error.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timezone
import urllib.request

STATUS_API = "https://www.githubstatus.com/api/v2/incidents.json"
TRIGGERED_EVENTS = {"push", "pull_request"}


def _one_document(text):
    """`gh api --paginate` prints one JSON document per page, back to back. Join them: arrays
    end to end, and an object's lists (`workflow_runs`, `jobs`) likewise."""
    decoder, at, pages = json.JSONDecoder(), 0, []
    text = text.strip()
    while at < len(text) or not pages:
        page, at = decoder.raw_decode(text, at)
        pages.append(page)
        while at < len(text) and text[at].isspace():
            at += 1
    whole = pages[0]
    for page in pages[1:]:
        if isinstance(whole, list):
            whole += page
        else:
            for key, value in page.items():
                if isinstance(value, list):
                    whole[key] = whole.get(key, []) + value
    return whole


def gh_json(path, paginate=True):
    """Call the GitHub API via gh (inherits its auth). Returns None on failure."""
    try:
        out = subprocess.run(
            ["gh", "api", *(["--paginate"] if paginate else []), path],
            capture_output=True, text=True, timeout=90,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"  ! gh call failed: {e}", file=sys.stderr)
        return None
    if out.returncode != 0:
        # Some failures arrive on stdout with an empty stderr; never print an empty reason.
        detail = (out.stderr.strip() or out.stdout.strip() or
                  f"exit {out.returncode}, no output on either stream")
        print(f"  ! gh api {path}: {detail.splitlines()[0][:200]}", file=sys.stderr)
        return None
    try:
        return _one_document(out.stdout)
    except json.JSONDecodeError as e:
        # Silence here reads as "the API said nothing", which is a different and much
        # more benign fact than "we could not parse what it said".
        print(f"  ! gh api {path}: unparseable JSON ({e}); first 120 chars: "
              f"{out.stdout[:120]!r}", file=sys.stderr)
        return None


def normalize(ts, end=False):
    """Accept a bare date as well as a full ISO timestamp."""
    ts = ts.strip()
    if len(ts) == 10:
        ts += "T23:59:59Z" if end else "T00:00:00Z"
    if not ts.endswith("Z"):
        ts += "Z"
    return ts


def discover_repos(org, limit=40):
    """Repos in the org, most-recently-pushed first."""
    data = gh_json(f"orgs/{org}/repos?sort=pushed&direction=desc&per_page={limit}")
    return [r["name"] for r in (data or [])]


def _run_actually_executed(org, repo, run_id):
    """True only if some job in this run got a runner and ran at least one step.

    A job cancelled while queued reports `steps: []` — that is the fingerprint of
    "no runner was ever assigned", which is an infrastructure symptom, not a
    verdict on the code.
    """
    if not run_id:
        return False
    data = gh_json(f"repos/{org}/{repo}/actions/runs/{run_id}/jobs")
    if not data:
        return False
    return any(job.get("steps") for job in data.get("jobs", []))


def survey(org, repo, since, until):
    """Commits and triggered runs for one repo in the window."""
    commits = gh_json(f"repos/{org}/{repo}/commits?since={since}&until={until}&per_page=100")
    runs = gh_json(f"repos/{org}/{repo}/actions/runs?created={since}..{until}&per_page=100")

    if commits is None or runs is None:
        return None

    all_runs = runs.get("workflow_runs", []) if isinstance(runs, dict) else []
    triggered = [r for r in all_runs if r.get("event") in TRIGGERED_EVENTS]
    scheduled = [r for r in all_runs if r.get("event") == "schedule"]

    # A run that was CREATED is not one that RAN: in an Actions incident runs queue, are killed
    # and read as "failure" with no step executed, the same at run level as failing tests.
    # A false control would hide a real outage, so confirm at job level.
    executed = []
    for r in triggered:
        if r.get("conclusion") not in ("success", "failure"):
            continue
        if _run_actually_executed(org, repo, r.get("id")):
            executed.append(r)
            break                                        # one proven control is enough

    return {
        "repo": repo,
        "commits": len(commits),
        "triggered_runs": len(triggered),
        "executed_runs": len(executed),
        "scheduled_runs": len(scheduled),
    }


def classify(row):
    """A repo is only evidence about CI health if something was actually pushed
    AND at least one resulting run actually executed."""
    if row["commits"] == 0:
        return "idle"                                    # proves nothing — excluded
    if row["executed_runs"] > 0:
        return "control"                                 # pushes produce runs that RUN
    if row["triggered_runs"] > 0:
        return "stalled"                                 # runs created but never executed
    return "suspect"                                     # pushes produced nothing at all


def incidents_in_window(since, until):
    """GitHub's own status feed — authoritative, and one call."""
    try:
        with urllib.request.urlopen(STATUS_API, timeout=30) as fh:
            data = json.load(fh)
    except Exception as e:                               # noqa: BLE001 - advisory only
        print(f"  ! could not read {STATUS_API}: {e}", file=sys.stderr)
        return None

    hits = []
    for inc in data.get("incidents", []):
        created = inc.get("created_at", "")
        resolved = inc.get("resolved_at") or "9999"
        # Overlap test against the window.
        if created <= until and resolved >= since:
            names = {c.get("name", "") for c in inc.get("components", [])}
            if any("Action" in n for n in names) or "Actions" in inc.get("name", ""):
                hits.append({
                    "name": inc.get("name"),
                    "impact": inc.get("impact"),
                    "created_at": created,
                    "resolved_at": inc.get("resolved_at"),
                    "url": inc.get("shortlink"),
                })
    return hits


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="canopy ci health",
        description="Distinguish a real CI outage from repos that were simply quiet.")
    ap.add_argument("--since", required=True, help="ISO timestamp or YYYY-MM-DD")
    ap.add_argument("--until", default="", help="ISO timestamp or YYYY-MM-DD (default: now)")
    ap.add_argument("--org", required=True, help="GitHub organisation or owner")
    ap.add_argument("--repos", default="", help="Comma-separated. Default: auto-discover by push recency.")
    args = ap.parse_args(argv)

    since = normalize(args.since)
    # A real time, never a far-future one: GitHub answers a `created` range that ends in the
    # year 9999 with no runs at all, which reads as an outage.
    until = normalize(args.until, end=True) if args.until else f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}"

    repos = [r.strip() for r in args.repos.split(",") if r.strip()]
    if not repos:
        print(f"Discovering repos in {args.org} …")
        repos = discover_repos(args.org)
    if not repos:
        print("No repos to survey.", file=sys.stderr)
        return 1

    print(f"\nWindow: {since} → {until}   org: {args.org}   repos: {len(repos)}\n")

    rows, unreachable = [], []
    for name in repos:
        row = survey(args.org, name, since, until)
        if row is None:
            unreachable.append(name)
            continue
        row["verdict"] = classify(row)
        rows.append(row)

    order = {"suspect": 0, "stalled": 1, "control": 2, "idle": 3}
    rows.sort(key=lambda r: (order[r["verdict"]], r["repo"]))

    # `executed_runs` is deliberately NOT a count — the survey stops at the first run
    # it can prove executed, because one is all a control needs and each proof costs an
    # API call. Printing it as a number invites reading "59 runs / 1 ran" as "58 failed
    # to run", so render it as the yes/no it actually is.
    print(f"{'repo':<26} {'commits':>8} {'runs':>6} {'ran?':>5} {'sched':>6}  classification")
    print("-" * 82)
    for r in rows:
        label = {"idle": "idle — proves nothing",
                 "control": "CONTROL — CI is working here",
                 "stalled": "STALLED — runs created, none executed",
                 "suspect": "SUSPECT — pushed, no runs at all"}[r["verdict"]]
        ran = "yes" if r["executed_runs"] else ("no" if r["triggered_runs"] else "-")
        print(f"{r['repo']:<26} {r['commits']:>8} {r['triggered_runs']:>6} "
              f"{ran:>5} {r['scheduled_runs']:>6}  {label}")

    controls = [r for r in rows if r["verdict"] == "control"]
    suspects = [r for r in rows if r["verdict"] == "suspect"]
    stalled = [r for r in rows if r["verdict"] == "stalled"]
    idle = [r for r in rows if r["verdict"] == "idle"]

    print("\n" + "=" * 82)
    summary = (f"{len(controls)} control · {len(stalled)} stalled · "
               f"{len(suspects)} suspect · {len(idle)} idle")
    if unreachable:
        summary += f" · {len(unreachable)} unreachable"
    print(summary)
    if unreachable:
        print(f"unreachable (excluded): {', '.join(unreachable)}")

    incidents = incidents_in_window(since, until)
    if incidents:
        print("\nGitHub status feed — Actions incidents overlapping this window:")
        for i in incidents:
            print(f"  [{i['impact']}] {i['name']}")
            print(f"      {i['created_at']} → {i['resolved_at'] or 'UNRESOLVED'}  {i['url']}")
    elif incidents is not None:
        print("\nGitHub status feed: no Actions incidents overlapping this window.")

    print("\nVERDICT")
    if not rows:
        print("  INCONCLUSIVE — no repo could be surveyed.")
        return 1
    if not (suspects or controls or stalled):
        print("  NO EVIDENCE — every repo surveyed was idle. Zero runs is the CORRECT")
        print("  output when nothing was pushed. This is not an outage; widen --repos")
        print("  or the window until at least one repo has commits.")
        return 0
    if controls:
        # Strongest control first — the most-active repo is the least arguable.
        c = max(controls, key=lambda r: r["commits"])
        print(f"  NOT AN OUTAGE (at least not org-wide) — {c['repo']} pushed "
              f"{c['commits']} commit(s) in this")
        print(f"  window and produced {c['triggered_runs']} run(s), confirmed executing. "
              "A working control falsifies 'org-wide'.")
        if stalled or suspects:
            named = ", ".join(r["repo"] for r in stalled + suspects)
            print(f"  Still worth a repo-scoped look: {named}")
        return 0

    broken = stalled + suspects
    print(f"  OUTAGE SUSPECTED — {len(broken)} repo(s) pushed commits and got no run that")
    print("  actually executed, and no control repo contradicts it:")
    for r in broken:
        print(f"    {r['repo']}: {r['commits']} commits, {r['triggered_runs']} run(s) created, "
              f"{r['executed_runs']} executed, {r['scheduled_runs']} scheduled")
    if incidents:
        print("  A GitHub incident above already explains this — CITE IT. Do NOT escalate")
        print("  as an organisation config or billing problem.")
    else:
        print("  No matching GitHub incident. NOW an escalation is warranted — and say")
        print("  explicitly which repos are controls vs idle so the claim is checkable.")
    return 2


if __name__ == "__main__":
    sys.exit(main())
