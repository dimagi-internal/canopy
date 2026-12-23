"""How fast is a repo's CI and deploy path, measured from real runs, and where does the time go?

    canopy ci speed acme/api
    canopy ci speed acme/api acme/web --days 45 --sample 20 --json out.json
    canopy ci speed acme/api --deploy-workflow "Deploy to production"

Run with several repos and it ends in a side-by-side comparison table.
Exit 0 = report printed; 1 = usage/tool error. A reporting tool, not a gate.

WHAT IT MEASURES (the four numbers a fast-moving agent fleet feels)
  1. PR feedback  -- first PR-triggered run created -> last one finished, per head sha.
                     "How long until an agent knows its push is green."
  2. Merge queue  -- merge_group run wall time (only if the repo uses a queue).
  3. Merge->live  -- main push -> the deploy of that sha finished. Split into DISPATCH LAG
                     (main push -> deploy started) and DEPLOY TIME (the deploy itself).
  4. Test growth  -- pytest/vitest counts and seconds parsed from the CI logs of the oldest
                     and newest sampled run in the window, so "the suite keeps growing" is a
                     number, not a feeling.
  Plus: per-job and per-step p50 for the sampled runs (where the critical path actually
  is), runner queue time, rerun rate, duplicate deploys of an already-deployed sha, and
  a static read of every workflow file for the usual speed misses (no cache, no xdist,
  no cancel-in-progress, full suite re-run on main after the merge queue proved it, ...).

WHY THIS IS CODE AND NOT A CHECKLIST
Every one of these numbers has a version that is quietly WRONG rather than missing:
  * the run list includes GitHub-managed `dynamic` runs (CodeQL, Copilot review, Pages) --
    averaging them in makes CI look faster or slower than the gate an agent waits on;
  * a re-run rewrites `updated_at`, so a rerun's wall time counts the hours between
    attempts -- only attempt-1 runs measure the pipeline;
  * "deploy took 8 minutes" hides a 40-minute wait for somebody to press the button,
    which on a dispatch-only deploy is the larger number;
  * the same sha deployed three times reads as three healthy deploys.
Each is a wrong answer you would not notice from the totals -- so it is a function, once.

STATIC FINDINGS ARE HEURISTICS. They say "look here", not "this is wrong" -- e.g. a job
running pytest without `-n` may have a tiny suite. The measured job/step times are what
decide whether a finding is worth acting on.
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import subprocess
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import yaml

# ── GitHub access ──────────────────────────────────────────────────────────


def gh(path, raw=False):
    """`gh api` GET. Returns parsed JSON (or text when raw). None on failure, loudly."""
    args = ["gh", "api", path]
    if raw:
        args += ["-H", "Accept: application/vnd.github.raw"]
    out = subprocess.run(args, capture_output=True, text=True)
    if out.returncode != 0:
        print(f"  (gh api {path[:90]} failed: {out.stderr.strip()[:160]})", file=sys.stderr)
        return None
    return out.stdout if raw else json.loads(out.stdout or "null")


def gh_logs(job_url_path):
    """Job logs (plain text). The endpoint 302s to blob storage; gh follows it."""
    out = subprocess.run(["gh", "api", job_url_path], capture_output=True, text=True)
    return out.stdout if out.returncode == 0 else ""


def ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def list_runs(repo, since, until):
    """Every workflow run created in [since, until).

    The runs endpoint caps a filtered query at 1000 results and says nothing when it
    truncates -- a busy repo's month silently becomes its last ten days. So each window is probed for `total_count` first and halved until
    it fits; only then is it paged.
    """
    def window(a, b):
        return f"{a:%Y-%m-%dT%H:%M:%SZ}..{b:%Y-%m-%dT%H:%M:%SZ}"

    def fetch(a, b):
        first = gh(f"repos/{repo}/actions/runs?per_page=100&page=1&created={window(a, b)}")
        if not first:
            return []
        if first.get("total_count", 0) > 1000 and (b - a) > timedelta(hours=2):
            mid = a + (b - a) / 2
            return fetch(a, mid) + fetch(mid, b)
        out, page, batch = list(first.get("workflow_runs") or []), 1, first.get("workflow_runs") or []
        while len(batch) == 100 and page < 10:
            page += 1
            batch = (gh(f"repos/{repo}/actions/runs?per_page=100&page={page}"
                        f"&created={window(a, b)}") or {}).get("workflow_runs") or []
            out += batch
        return out

    runs = fetch(since, until)
    # Halves share boundary instants; dedupe by id.
    return list({r["id"]: r for r in runs}.values())


# ── small stats helpers ────────────────────────────────────────────────────


def pct(values, p):
    if not values:
        return None
    v = sorted(values)
    k = (len(v) - 1) * p / 100
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def fmt_s(sec):
    if sec is None:
        return "—"
    sec = int(round(sec))
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m{sec % 60:02d}s"
    return f"{sec // 3600}h{(sec % 3600) // 60:02d}m"


def dist(values):
    return {"n": len(values), "p50": pct(values, 50), "p90": pct(values, 90),
            "max": max(values) if values else None}


def dist_str(d):
    return f"p50 {fmt_s(d['p50']):>7}  p90 {fmt_s(d['p90']):>7}  (n={d['n']})"


# ── run-level analysis ─────────────────────────────────────────────────────


def wall(run):
    """Attempt-1 wall time in seconds, or None when the number would be a lie."""
    if run.get("status") != "completed" or run.get("run_attempt", 1) != 1:
        return None
    a, b = ts(run.get("run_started_at")), ts(run.get("updated_at"))
    return (b - a).total_seconds() if a and b else None


def queued(run):
    a, b = ts(run.get("created_at")), ts(run.get("run_started_at"))
    return (b - a).total_seconds() if a and b else None


def is_deploy(name, override):
    if override:
        return name in override
    n = name.lower()
    return "deploy" in n and not any(w in n for w in ("doc", "page", "preview"))


def analyse_runs(runs, deploy_override, main_branch):
    real = [r for r in runs if r.get("event") != "dynamic"]
    dynamic = len(runs) - len(real)

    by_wf = defaultdict(list)
    for r in real:
        by_wf[(r["name"], r["event"])].append(r)
    workflows = []
    for (name, event), rs in sorted(by_wf.items(), key=lambda kv: -len(kv[1])):
        done = [r for r in rs if r.get("status") == "completed"]
        ok = [r for r in done if r.get("conclusion") == "success"]
        cancelled = [r for r in done if r.get("conclusion") == "cancelled"]
        walls = [w for r in ok if (w := wall(r)) is not None]
        workflows.append({
            "workflow": name, "event": event, "runs": len(rs),
            "success_rate": round(len(ok) / len(done), 3) if done else None,
            "cancelled": len(cancelled),
            "reruns": sum(1 for r in rs if r.get("run_attempt", 1) > 1),
            "wall": dist(walls),
            "queue": dist([q for r in rs if (q := queued(r)) is not None]),
            "runner_minutes": round(sum(walls) / 60, 1),
        })

    # 1. PR feedback: per head sha, first PR run created -> last PR run finished.
    # Superseded (cancelled) heads are excluded: their "feedback time" is how long until
    # the next push, not how long CI takes.
    by_sha = defaultdict(list)
    for r in real:
        if r["event"] == "pull_request" and r.get("run_attempt", 1) == 1:
            by_sha[r["head_sha"]].append(r)
    feedback, feedback_7d = [], []
    recent = datetime.now(timezone.utc) - timedelta(days=7)
    for rs in by_sha.values():
        if all(r.get("status") == "completed" for r in rs) and \
                not any(r.get("conclusion") == "cancelled" for r in rs):
            start = min(ts(r["created_at"]) for r in rs)
            end = max(ts(r["updated_at"]) for r in rs)
            feedback.append((end - start).total_seconds())
            if start >= recent:
                feedback_7d.append((end - start).total_seconds())
    pr_shas_red = sum(
        1 for rs in by_sha.values()
        if any(r.get("conclusion") == "failure" for r in rs))

    # 2. Merge queue. Its wall time alone hides the real wait once a repo moves its
    # suites off the PR: PR feedback drops to seconds, the queue run stays ~5 min,
    # and the cost moves into EJECTIONS -- each failure rebuilds every entry queued
    # behind it.
    # Cancelled runs are excluded: those are rebuilds caused BY a failure ahead.
    mq = [w for r in real if r["event"] == "merge_group"
          and r.get("conclusion") == "success" and (w := wall(r)) is not None]
    mq_weeks, mq_all, mq_7d = defaultdict(lambda: [0, 0]), [0, 0], [0, 0]
    for r in real:
        if r["event"] != "merge_group" or r.get("conclusion") not in ("success", "failure"):
            continue
        failed = r["conclusion"] == "failure"
        t = ts(r["created_at"])
        for acc in (mq_weeks[(t - timedelta(days=t.weekday())).strftime("%Y-%m-%d")], mq_all) + \
                ((mq_7d,) if t >= recent else ()):
            acc[0] += failed
            acc[1] += 1
    rate = lambda acc: round(acc[0] / acc[1], 3) if acc[1] else None  # noqa: E731
    mq_failure = {"rate": rate(mq_all), "rate_7d": rate(mq_7d), "runs": mq_all[1],
                  "weekly": [{"week": k, "n": v[1], "rate": rate(v)}
                             for k, v in sorted(mq_weeks.items())]}

    # 3. Merge -> live.
    main_push = {}
    for r in real:
        if r["event"] == "push" and r.get("head_branch") == main_branch:
            t = ts(r["created_at"])
            if r["head_sha"] not in main_push or t < main_push[r["head_sha"]]:
                main_push[r["head_sha"]] = t
    deploys = sorted((r for r in real if is_deploy(r["name"], deploy_override)),
                     key=lambda r: r["created_at"])
    deploy_names = sorted({r["name"] for r in deploys})
    seen_ok, dup, lead, lag, dtime, deployers = set(), 0, [], [], [], defaultdict(int)
    for r in deploys:
        deployers[(r.get("triggering_actor") or r.get("actor") or {}).get("login", "?")] += 1
        if r.get("conclusion") != "success":
            continue
        w = wall(r)
        if w is not None:
            dtime.append(w)
        if r["head_sha"] in seen_ok:
            dup += 1
            continue
        seen_ok.add(r["head_sha"])
        pushed = main_push.get(r["head_sha"])
        if pushed:
            lag.append((ts(r["run_started_at"]) - pushed).total_seconds())
            lead.append((ts(r["updated_at"]) - pushed).total_seconds())
    deploy = {
        "workflows": deploy_names, "runs": len(deploys),
        "success_rate": (round(sum(r.get("conclusion") == "success" for r in deploys)
                               / max(1, sum(r.get("status") == "completed" for r in deploys)), 3)
                         if deploys else None),
        "distinct_shas_deployed": len(seen_ok), "duplicate_deploys_of_same_sha": dup,
        "main_pushes": len(main_push),
        "deploy_time": dist(dtime), "dispatch_lag": dist(lag), "merge_to_live": dist(lead),
        "triggered_by": dict(sorted(deployers.items(), key=lambda kv: -kv[1])),
        "auto_triggered": bool(deploys) and all(r["event"] != "workflow_dispatch" for r in deploys),
    }

    return {
        "dynamic_runs_excluded": dynamic, "workflows": workflows,
        "pr_feedback": dist(feedback), "pr_feedback_7d": dist(feedback_7d), "pr_shas": len(by_sha), "pr_shas_with_a_red_run": pr_shas_red,
        "merge_queue": dist(mq), "merge_queue_failure": mq_failure, "deploy": deploy,
    }


def weekly_trend(runs):
    """Weekly p50 of PR feedback (per head sha, same definition as the headline).

    Per-SHA, not per-workflow: a repo that splits its checks across four workflows waits on the slowest of them, and the most-run workflow is often the
    fastest one (a 30s type check), whose trend says nothing.
    """
    by_sha = defaultdict(list)
    for r in runs:
        if r.get("event") == "pull_request" and r.get("run_attempt", 1) == 1:
            by_sha[r["head_sha"]].append(r)
    weeks = defaultdict(list)
    for rs in by_sha.values():
        if all(r.get("status") == "completed" for r in rs) and \
                not any(r.get("conclusion") == "cancelled" for r in rs):
            start = min(ts(r["created_at"]) for r in rs)
            end = max(ts(r["updated_at"]) for r in rs)
            weeks[(start - timedelta(days=start.weekday())).strftime("%Y-%m-%d")].append(
                (end - start).total_seconds())
    return [{"week": k, "n": len(v), "p50": pct(v, 50)} for k, v in sorted(weeks.items())]


# ── job / step analysis on a sample ─────────────────────────────────────────


def fetch_jobs(repo, run_id):
    data = gh(f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100&filter=latest")
    return (data or {}).get("jobs") or []


def analyse_jobs(repo, sample_runs):
    with ThreadPoolExecutor(max_workers=8) as ex:
        all_jobs = list(ex.map(lambda r: fetch_jobs(repo, r["id"]), sample_runs))
    per_job, per_step, job_queue = defaultdict(list), defaultdict(list), defaultdict(list)
    for jobs in all_jobs:
        for j in jobs:
            if j.get("conclusion") not in ("success", "skipped") or not j.get("completed_at"):
                continue
            if j["conclusion"] == "skipped":
                continue
            st, ct = ts(j["started_at"]), ts(j["completed_at"])
            per_job[j["name"]].append((ct - st).total_seconds())
            if j.get("created_at"):
                job_queue[j["name"]].append((st - ts(j["created_at"])).total_seconds())
            for s in j.get("steps") or []:
                if s.get("started_at") and s.get("completed_at") and s.get("conclusion") == "success":
                    per_step[(j["name"], s["name"])].append(
                        (ts(s["completed_at"]) - ts(s["started_at"])).total_seconds())
    jobs = sorted(({"job": k, **dist(v), "queue_p50": pct(job_queue[k], 50)}
                   for k, v in per_job.items()), key=lambda d: -(d["p50"] or 0))
    steps = sorted(({"job": j, "step": s, **dist(v)} for (j, s), v in per_step.items()),
                   key=lambda d: -(d["p50"] or 0))
    return jobs, [s for s in steps if (s["p50"] or 0) >= 10][:15], all_jobs


# Pytest:  "==== 4101 passed, 12 skipped, 3 warnings in 312.45s (0:05:12) ===="
# and, under -q, the same line with no `====` around it.
PYTEST_RE = re.compile(
    r"(?P<body>\b\d+ (?:passed|failed)\b[^=\n]*?) in (?P<sec>\d+(?:\.\d+)?)s\b")
XDIST_RE = re.compile(r"(?:created|initialized): (\d+)/\d+ workers")
# Vitest:  "Tests  1234 passed (1234)"  /  "Duration  45.67s"
VITEST_TESTS_RE = re.compile(r"Tests\s+(?:\d+ failed \| )?(\d+) passed")
VITEST_DUR_RE = re.compile(r"Duration\s+([\d.]+)(m?s)\b")
ANSI = re.compile(r"\x1b\[[0-9;]*m")
DURATION_RE = re.compile(r"\s(\d+\.\d+)s (call|setup|teardown)\s+(\S+::\S+)")


def test_stats_from_logs(repo, jobs):
    """Parse every pytest / vitest summary out of one run's job logs."""
    out = []
    for j in jobs:
        if j.get("conclusion") != "success":
            continue
        names = " ".join([j["name"]] + [s["name"] for s in j.get("steps") or []]).lower()
        if not any(k in names for k in ("test", "pytest", "vitest", "check")):
            continue
        out += parse_test_log(gh_logs(f"repos/{repo}/actions/jobs/{j['id']}/logs"), j["name"])
    return out


def parse_test_log(raw, job):
    """Every pytest / vitest summary, xdist worker count and --durations row in one log."""
    out = []
    text = ANSI.sub("", raw)
    workers = XDIST_RE.findall(text)
    # `--durations=N` table, when the repo asks for one: "12.34s call  tests/x.py::test_y"
    slow = DURATION_RE.findall(text)
    if slow:
        out.append({"job": job, "kind": "slowest", "tests": 0, "seconds": None,
                    "xdist_workers": None,
                    "slowest": [(float(s), ph, t) for s, ph, t in slow][:15]})
    for m in PYTEST_RE.finditer(text):
        passed = re.search(r"(\d+) passed", m.group("body"))
        out.append({"job": job, "kind": "pytest",
                    "tests": int(passed.group(1)) if passed else 0,
                    "seconds": float(m.group("sec")),
                    "xdist_workers": int(workers[0]) if workers else None})
    durs = VITEST_DUR_RE.findall(text)
    for i, n in enumerate(VITEST_TESTS_RE.findall(text)):
        sec = None
        if i < len(durs):
            v, unit = durs[i]
            sec = float(v) / (1000 if unit == "ms" else 1)
        out.append({"job": job, "kind": "vitest", "tests": int(n), "seconds": sec,
                    "xdist_workers": None})
    return out


# ── static workflow read ────────────────────────────────────────────────────


def normalise_on(raw):
    """PyYAML reads the bare key `on` as boolean True -- see `ci_gates.normalise_on`."""
    if isinstance(raw, str):
        return {raw: {}}
    if isinstance(raw, list):
        return {e: {} for e in raw}
    if isinstance(raw, dict):
        return {k: (v or {}) for k, v in raw.items()}
    return {}


def deploy_infra_findings(repo, main_branch):
    """CloudFormation ECS settings that set the floor on every rollout.

      * TaskDefinition without `UpdateReplacePolicy: Retain`: where the deploy role lacks
        ecs:DeregisterTaskDefinition, CloudFormation retries the delete of the old
        revision three times, ~6 min, on EVERY deploy, then reports success anyway.
      * ALB health interval 30s / deregistration delay at the 300s default: together they
        can be most of a rolling deploy; 5s for both suits a short-request app.
    """
    tree = (gh(f"repos/{repo}/git/trees/{main_branch}?recursive=1") or {}).get("tree") or []
    paths = [t["path"] for t in tree if t["type"] == "blob"
             and re.search(r"(\.cfn\.ya?ml|cloudformation.*\.ya?ml|template\.ya?ml)$", t["path"])]
    out = []
    for p in paths:
        txt = gh(f"repos/{repo}/contents/{p}", raw=True) or ""
        # CFN short-form tags (!Ref, !Sub) are not plain YAML -- read the text, not a parse.
        for m in re.finditer(r"^  (\w+):\n    Type: AWS::ECS::TaskDefinition\n((?:    .*\n|\n)*)",
                             txt, re.M):
            if "UpdateReplacePolicy: Retain" not in m.group(2):
                out.append((p, "speed", f"{m.group(1)} (ECS TaskDefinition) has no "
                            "`UpdateReplacePolicy: Retain` -- if the deploy role lacks "
                            "ecs:DeregisterTaskDefinition, CFN spends ~6 min retrying the delete "
                            "of the old revision every deploy. Check the stack "
                            "events for DELETE_FAILED."))
        if "AWS::ElasticLoadBalancingV2::TargetGroup" in txt:
            iv = re.search(r"HealthCheckIntervalSeconds:\s*(\d+)", txt)
            if iv and int(iv.group(1)) >= 15:
                out.append((p, "speed", f"ALB HealthCheckIntervalSeconds {iv.group(1)} -- a healthy "
                            "new task waits interval x HealthyThreshold to be admitted; 5 is usually fine"))
            dd = re.search(r"deregistration_delay\.timeout_seconds\s*\n\s*Value:\s*\"?(\d+)", txt)
            if not dd:
                out.append((p, "speed", "target group sets no deregistration_delay -- the 300s "
                            "default drains the old task for 5 min on every rollout"))
            elif int(dd.group(1)) > 15:
                out.append((p, "look", f"deregistration_delay {dd.group(1)}s -- 5s suits short requests; "
                            "only long-poll/upload traffic needs more"))
        g = re.search(r"HealthCheckGracePeriodSeconds:\s*(\d+)", txt)
        if g and int(g.group(1)) > 60:
            out.append((p, "look", f"HealthCheckGracePeriodSeconds {g.group(1)} -- check it is not "
                        "longer than the app actually takes to boot"))
    return out


def static_findings(repo, main_branch, merge_queue_live):
    listing = gh(f"repos/{repo}/contents/.github/workflows") or []
    files, findings = {}, []
    for f in listing:
        if not f["name"].endswith((".yml", ".yaml")):
            continue
        txt = gh(f"repos/{repo}/contents/.github/workflows/{f['name']}", raw=True) or ""
        try:
            files[f["name"]] = yaml.safe_load(txt) or {}
        except yaml.YAMLError:
            findings.append((f["name"], "info", "unparseable YAML -- read it by hand"))

    def add(fname, sev, msg):
        findings.append((fname, sev, msg))

    # A `merge_group:` trigger proves nothing (a repo can carry one with no queue
    # enabled). Only measured merge_group runs say the queue is real.
    has_mq = merge_queue_live
    for fname, doc in sorted(files.items()):
        on = normalise_on(doc.get("on", doc.get(True)))
        jobs = doc.get("jobs") or {}
        conc = doc.get("concurrency")
        pr = "pull_request" in on
        push_main = "push" in on and (
            not (on["push"] or {}).get("branches")
            or main_branch in (on["push"] or {}).get("branches", []))
        has_tests = False

        if pr and not (isinstance(conc, dict) and conc.get("cancel-in-progress")):
            add(fname, "speed", "PR-triggered but no `concurrency: cancel-in-progress` -- every "
                "superseded push keeps burning a runner (agents push in bursts)")
        if pr and not (on.get("pull_request") or {}).get("paths") \
                and not (on.get("pull_request") or {}).get("paths-ignore") and len(files) > 3:
            add(fname, "look", "PR trigger has no `paths:` filter -- runs on every change; "
                "check whether it only matters for one part of the tree")
        if has_mq and push_main and "merge_group" in on:
            add(fname, "speed", "runs on merge_group AND on push to main -- the queue already "
                "tested this exact merge result; the push run re-tests the same tree")

        for jid, job in jobs.items():
            if not isinstance(job, dict):
                continue
            name = job.get("name") or jid
            steps = job.get("steps") or []
            uses = [str(s.get("uses", "")) for s in steps if isinstance(s, dict)]
            withs = [s.get("with") or {} for s in steps if isinstance(s, dict)]
            runs = "\n".join(str(s.get("run", "")) for s in steps if isinstance(s, dict))
            for u, w in zip(uses, withs):
                if u.startswith("actions/setup-python") and not w.get("cache"):
                    if re.search(r"\bpip install\b", runs):
                        add(fname, "speed", f"[{name}] setup-python without `cache:` but pip-installs")
                if u.startswith("actions/setup-node") and not w.get("cache") and re.search(r"\bnpm (ci|install)\b", runs):
                    add(fname, "speed", f"[{name}] setup-node without `cache: npm` but runs npm ci/install")
                if u.startswith("astral-sh/setup-uv") and not w.get("enable-cache"):
                    add(fname, "speed", f"[{name}] setup-uv without `enable-cache: true`")
                if u.startswith("docker/build-push-action") and not (w.get("cache-from") or w.get("cache-to")):
                    add(fname, "speed", f"[{name}] docker build-push with no cache-from/cache-to -- "
                        "every build starts cold")
            if re.search(r"\bdocker (build|compose build)\b", runs) and "--cache-from" not in runs:
                add(fname, "look", f"[{name}] raw `docker build` without --cache-from")
            if re.search(r"\bpytest\b", runs):
                has_tests = True
                if not re.search(r"pytest[^\n]*\s-n\s*(auto|\d+)", runs) and \
                        not re.search(r"--splits|--group|shard", runs):
                    add(fname, "look", f"[{name}] runs pytest with no `-n` (xdist) and no sharding -- "
                        "check the measured test seconds")
            if re.search(r"\b(vitest|playwright test|jest)\b", runs) and "shard" not in runs:
                has_tests = True
            if "services" in job:
                add(fname, "info", f"[{name}] starts service containers: {', '.join(job['services'])}")
            if "timeout-minutes" not in job:
                add(fname, "info", f"[{name}] no timeout-minutes -- a hung job holds a runner for 6h")
            if any(str(job.get("runs-on", "")).startswith(p) for p in ("self-hosted", "ubuntu-latest-")):
                add(fname, "info", f"[{name}] runs-on {job['runs-on']}")
        if "workflow_dispatch" in on and len(on) == 1 and re.search(r"deploy", fname):
            add(fname, "speed", "deploy is workflow_dispatch ONLY -- merge->live includes however "
                "long it takes someone to press the button (see dispatch lag)")
        if pr and has_tests and push_main and not has_mq:
            add(fname, "look", "tests run on PR and again on push to main -- fine as the main "
                "safety net, but it doubles runner time; check whether deploy waits on it")
    return files, findings + deploy_infra_findings(repo, main_branch)


#: A step that runs migration tests and takes this long is holding walk-back tests whose
#: migrations have likely deployed (each costs ~1 min, more as the graph grows).
MIGRATION_STEP_S = 120


def measured_findings(repo_meta, tests, steps=()):
    """Findings that need the logs, not the YAML -- where a config reads fine and runs wrong.

    `steps` (analyse_jobs' slowest steps) catches what the test logs cannot: a step run
    with `-q` and no `--durations` prints no per-test times, so its migration tests are
    invisible to the log parse."""
    out = []
    for st in steps:
        name = st.get("step", "")
        if not re.search(r"migrat", name, re.I) or (st.get("p50") or 0) < MIGRATION_STEP_S:
            continue
        where = f"[{st['job']} › {name}] p50 {fmt_s(st['p50'])}"
        if re.search(r"\btests?\b", name, re.I):
            out.append(("(steps)", "speed",
                        f"{where}: count its migration tests and delete each whose migration is "
                        "already live in production"))
        else:
            # Building a DB by replaying every migration, minutes each run: the fix is the
            # cached migrated DB (pg_dump keyed on a hash of the migrations), not fewer tests.
            out.append(("(steps)", "speed",
                        f"{where}: replays the migrations to build a DB -- cache the migrated DB "
                        "keyed on a hash of the migrations"))
    vcpu = 2 if repo_meta.get("private") else 4  # GitHub-hosted ubuntu-latest
    for s in (tests.get("newest") or {}).get("suites", []):
        mig = [(sec, t) for sec, _, t in s.get("slowest") or [] if "migrat" in t.lower()]
        if mig:
            out.append(("(logs)", "speed",
                        f"[{s['job']}] {len(mig)} migration test(s) among the slowest "
                        f"({sum(sec for sec, _ in mig):.0f}s) -- delete each whose migration is "
                        "already live in production"))
        w = s.get("xdist_workers")
        if s["kind"] == "pytest" and w and w < vcpu:
            out.append(("(logs)", "speed",
                        f"[{s['job']}] xdist started {w} workers on a {vcpu}-vCPU runner. "
                        "`-n auto` counts PHYSICAL cores once psutil is installed (any dep can "
                        f"pull it in). Use `-n logical` or `-n {vcpu}`."))
    return out


# ── report ──────────────────────────────────────────────────────────────────


def audit(repo, days, sample, deploy_override, skip_logs):
    meta = gh(f"repos/{repo}") or {}
    main_branch = meta.get("default_branch", "main")
    until = datetime.now(timezone.utc)
    since = until - timedelta(days=days)
    print(f"\n{'=' * 78}\n{repo}   (last {days} days, default branch {main_branch})\n{'=' * 78}")

    runs = list_runs(repo, since, until)
    a = analyse_runs(runs, deploy_override, main_branch)

    # The PR workflow agents wait on most: the most-run pull_request workflow.
    pr_wfs = [w for w in a["workflows"] if w["event"] == "pull_request"]
    pr_wfs.sort(key=lambda w: -(w["wall"]["p50"] or 0))
    key_wf = max(pr_wfs, key=lambda w: w["runs"])["workflow"] if pr_wfs else None

    # Sample: latest successful attempt-1 runs of every PR workflow (critical path is the
    # slowest of them) + merge_group + deploy.
    real = [r for r in runs if r.get("event") != "dynamic"]
    real.sort(key=lambda r: r["created_at"], reverse=True)

    def latest(pred, k):
        return [r for r in real if pred(r) and r.get("conclusion") == "success"
                and r.get("run_attempt", 1) == 1][:k]

    pr_sample = latest(lambda r: r["event"] == "pull_request", sample * max(1, len(pr_wfs)))
    pr_jobs, pr_steps, _ = analyse_jobs(repo, pr_sample)
    # A repo that runs its suites only in the merge queue has PR jobs of a
    # minute: the jobs that hold a merge up are these, and without them the audit
    # reports a fast repo whose queue's slowest job is ten minutes.
    mq_sample = latest(lambda r: r["event"] == "merge_group", sample)
    mq_jobs, mq_steps, _ = analyse_jobs(repo, mq_sample) if mq_sample else ([], [], [])
    dep_sample = latest(lambda r: is_deploy(r["name"], deploy_override), sample)
    dep_jobs, dep_steps, _ = analyse_jobs(repo, dep_sample)

    # Tests: newest and oldest successful run of EVERY PR workflow -- a repo that splits
    # pytest, contract tests and vitest across workflows has no single "test workflow".
    tests = {}
    if pr_wfs and not skip_logs:
        for label, pick in (("newest", 0), ("oldest", -1)):
            suites, urls, at = [], [], None
            for w in pr_wfs:
                wr = [r for r in real if r["name"] == w["workflow"] and r["event"] == "pull_request"
                      and r.get("conclusion") == "success" and r.get("run_attempt", 1) == 1]
                if not wr or (label == "oldest" and len(wr) < 2):
                    continue
                r = wr[pick]
                found = test_stats_from_logs(repo, fetch_jobs(repo, r["id"]))
                if found:
                    suites += found
                    urls.append(r["html_url"])
                    at = r["created_at"] if at is None else (min if label == "oldest" else max)(at, r["created_at"])
            if suites:
                tests[label] = {"run": " ".join(urls), "at": at, "suites": suites}

    _, findings = static_findings(repo, main_branch, merge_queue_live=a["merge_queue"]["n"] > 0)
    findings += measured_findings(meta, tests, pr_steps + mq_steps)
    trend = weekly_trend(runs)

    # ── print ──
    print(f"\nRuns analysed: {len(runs)} ({a['dynamic_runs_excluded']} GitHub-managed `dynamic` runs excluded)")
    print("\nHEADLINE")
    print(f"  PR feedback (push -> all PR checks done)  {dist_str(a['pr_feedback'])}")
    print(f"     ... last 7 days only                   {dist_str(a['pr_feedback_7d'])}")
    print(f"     {a['pr_shas_with_a_red_run']}/{a['pr_shas']} PR heads had at least one red workflow")
    if a["merge_queue"]["n"]:
        print(f"  Merge queue run                           {dist_str(a['merge_queue'])}")
        f = a["merge_queue_failure"]
        if f["runs"]:
            print(f"     failed (ejects + rebuilds the queue)   {f['rate'] * 100:.0f}%"
                  + (f"   last 7 days {f['rate_7d'] * 100:.0f}%" if f["rate_7d"] is not None else "")
                  + f"  (n={f['runs']}; weekly trend below)")
    d = a["deploy"]
    if d["runs"]:
        # A deploy workflow that names each run (`run-name`) lists
        # every title it ever had: a hundred lines of headline. Say how many instead.
        names = d["workflows"]
        print(f"  Deploy ({', '.join(names) if len(names) <= 3 else f'{len(names)} distinct run names'})")
        print(f"     deploy run itself                      {dist_str(d['deploy_time'])}")
        print(f"     main push -> deploy started (lag)      {dist_str(d['dispatch_lag'])}")
        print(f"     main push -> live                      {dist_str(d['merge_to_live'])}")
        print(f"     {d['distinct_shas_deployed']} distinct shas deployed of {d['main_pushes']} main pushes; "
              f"{d['duplicate_deploys_of_same_sha']} redundant re-deploys of an already-live sha; "
              f"success {d['success_rate']}")
        print(f"     triggered by: {d['triggered_by']}  auto={d['auto_triggered']}")
    else:
        print("  Deploy: no deploy workflow runs found (pass --deploy-workflow NAME)")

    print("\nWORKFLOWS (attempt-1 successful wall time; runner-min = sum of those)")
    print(f"  {'workflow':<40} {'event':<18} {'runs':>4} {'ok%':>5} {'canc':>4} {'rerun':>5} "
          f"{'p50':>7} {'p90':>7} {'queue50':>7} {'run-min':>7}")
    for w in a["workflows"]:
        if w["runs"] < 2:
            continue
        ok = f"{w['success_rate'] * 100:.0f}" if w["success_rate"] is not None else "—"
        print(f"  {w['workflow'][:40]:<40} {w['event'][:18]:<18} {w['runs']:>4} {ok:>5} "
              f"{w['cancelled']:>4} {w['reruns']:>5} {fmt_s(w['wall']['p50']):>7} "
              f"{fmt_s(w['wall']['p90']):>7} {fmt_s(w['queue']['p50']):>7} {w['runner_minutes']:>7}")

    for label, jobs, steps in (("PR JOBS", pr_jobs, pr_steps), ("MERGE-QUEUE JOBS", mq_jobs, mq_steps),
                               ("DEPLOY JOBS", dep_jobs, dep_steps)):
        if not jobs:
            continue
        print(f"\n{label} (sampled; the slowest is the critical path)")
        for j in jobs[:12]:
            print(f"  {j['job'][:52]:<52} {dist_str(j)}  queue50 {fmt_s(j['queue_p50'])}")
        print("  slowest steps:")
        for s in steps[:10]:
            print(f"    {fmt_s(s['p50']):>7} p50 / {fmt_s(s['p90']):>7} p90  {s['job'][:30]} › {s['step'][:50]}")

    if tests:
        print("\nTEST SUITES (parsed from CI logs of the oldest and newest sampled run)")
        for k in ("oldest", "newest"):
            if k in tests:
                print(f"  {k} {tests[k]['at'][:10]}  {tests[k]['run']}")
                for s in tests[k]["suites"]:
                    if s["kind"] == "slowest":
                        print(f"     slowest tests [{s['job'][:40]}]:")
                        for sec, phase, t in s["slowest"][:8]:
                            print(f"        {sec:6.2f}s {phase:<8} {t[:90]}")
                        continue
                    w = f"  xdist={s['xdist_workers']}" if s["xdist_workers"] else ""
                    print(f"     {s['kind']:<6} {s['tests']:>6} tests  {fmt_s(s['seconds']):>7}  [{s['job'][:40]}]{w}")
                if not tests[k]["suites"]:
                    print("     (no pytest/vitest summary found in the logs)")

    if trend:
        print("\nWEEKLY TREND -- PR feedback p50 (push -> all PR checks done)")
        for t in trend:
            print(f"  week of {t['week']}  {fmt_s(t['p50']):>7}  (n={t['n']})")
    if a["merge_queue_failure"]["weekly"]:
        print("\nWEEKLY TREND -- merge-queue failure rate (a PR feedback that drops to seconds "
              "while this climbs means the wait moved into queue ejections)")
        for t in a["merge_queue_failure"]["weekly"]:
            print(f"  week of {t['week']}  {t['rate'] * 100:5.0f}%  (n={t['n']})")

    print("\nSTATIC FINDINGS (heuristics -- weigh against the measured times above)")
    order = {"speed": 0, "look": 1, "info": 2}
    for fname, sev, msg in sorted(findings, key=lambda f: (order[f[1]], f[0])):
        if sev == "info" and "timeout" in msg:
            continue
        print(f"  [{sev:5}] {fname}: {msg}")
    no_timeout = sum(1 for f in findings if "timeout-minutes" in f[2])
    if no_timeout:
        print(f"  [info ] {no_timeout} job(s) have no timeout-minutes")

    return {"repo": repo, "days": days, **a, "pr_jobs": pr_jobs, "pr_steps": pr_steps,
            "merge_queue_jobs": mq_jobs, "merge_queue_steps": mq_steps,
            "deploy_jobs": dep_jobs, "deploy_steps": dep_steps, "tests": tests, "trend": trend,
            "key_pr_workflow": key_wf,
            "static_findings": [{"file": f, "severity": s, "finding": m} for f, s, m in findings]}


def test_total(result, which):
    """Distinct tests in a run. The same suite run twice reports the same (kind, count) -- count it once."""
    suites = result["tests"].get(which, {}).get("suites", [])
    return sum(n for _, n in {(s["kind"], s["tests"]) for s in suites if s["kind"] != "slowest"})


def comparison(results):
    print(f"\n{'=' * 78}\nCOMPARISON\n{'=' * 78}")
    cols = [r["repo"].split("/")[-1] for r in results]
    rows = [
        ("PR feedback p50", lambda r: fmt_s(r["pr_feedback"]["p50"])),
        ("PR feedback p90", lambda r: fmt_s(r["pr_feedback"]["p90"])),
        ("PR feedback p50 (7d)", lambda r: fmt_s(r["pr_feedback_7d"]["p50"])),
        ("PR heads red", lambda r: f"{r['pr_shas_with_a_red_run']}/{r['pr_shas']}"),
        ("merge queue p50", lambda r: fmt_s(r["merge_queue"]["p50"]) if r["merge_queue"]["n"] else "no queue"),
        ("merge queue fail 7d", lambda r: f"{r['merge_queue_failure']['rate_7d'] * 100:.0f}%"
         if r["merge_queue_failure"]["rate_7d"] is not None else "—"),
        ("deploy run p50", lambda r: fmt_s(r["deploy"]["deploy_time"]["p50"])),
        ("deploy run p90", lambda r: fmt_s(r["deploy"]["deploy_time"]["p90"])),
        ("dispatch lag p50", lambda r: fmt_s(r["deploy"]["dispatch_lag"]["p50"])),
        ("merge->live p50", lambda r: fmt_s(r["deploy"]["merge_to_live"]["p50"])),
        ("merge->live p90", lambda r: fmt_s(r["deploy"]["merge_to_live"]["p90"])),
        ("deploys / main pushes", lambda r: f"{r['deploy']['distinct_shas_deployed']}/{r['deploy']['main_pushes']}"),
        ("dup deploys", lambda r: str(r["deploy"]["duplicate_deploys_of_same_sha"])),
        ("critical PR job", lambda r: (r["pr_jobs"][0]["job"][:22] if r["pr_jobs"] else "—")),
        ("  its p50", lambda r: fmt_s(r["pr_jobs"][0]["p50"]) if r["pr_jobs"] else "—"),
        ("tests (newest run)", lambda r: str(test_total(r, "newest"))),
        ("tests (oldest run)", lambda r: str(test_total(r, "oldest"))),
        ("runner-min (window)", lambda r: f"{sum(w['runner_minutes'] for w in r['workflows']):.0f}"),
    ]
    print(f"  {'':<22}" + "".join(f"{c[:22]:>24}" for c in cols))
    for label, fn in rows:
        print(f"  {label:<22}" + "".join(f"{fn(r):>24}" for r in results))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="canopy ci speed", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("repos", nargs="+", help="owner/name")
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--sample", type=int, default=12, help="runs per workflow to pull job/step timings for")
    ap.add_argument("--deploy-workflow", action="append",
                    help="exact deploy workflow name (repeatable); default: names containing 'deploy'")
    ap.add_argument("--no-logs", action="store_true", help="skip downloading test logs")
    ap.add_argument("--json", help="also write the full result to this path")
    args = ap.parse_args(argv)

    results = []
    for r in args.repos:
        if "/" not in r:
            ap.error(f"{r!r}: name the owner too, as owner/name")
        results.append(audit(r, args.days, args.sample, args.deploy_workflow, args.no_logs))
    if len(results) > 1:
        comparison(results)
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(results, f, indent=2, default=str)
        print(f"\nwrote {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
