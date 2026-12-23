"""Which CI gates fire on THIS branch's changes, and what each one runs.

    canopy ci gates                          # this repo, against origin/main
    canopy ci gates --repo "$WT"             # another checkout
    canopy ci gates --show-commands          # and each firing gate's `run:` lines

"The gates pass" is only as good as the set of gates you looked at. A workflow's file name
does not say when it runs: one that reads like a scheduled job can be `on: pull_request`
and required. So this reads every workflow's `on:` block, matches its `paths:` and
`branches:` filters against the files this branch changes (committed or not), and says
which fire, which do not, and why.

It does not run them: their commands are written for the runner's environment, so read one
before you paste it. Exit 0 always: a report, not a gate.
"""
from __future__ import annotations

import argparse
import fnmatch
import subprocess
import sys
from pathlib import Path

import yaml


def sh(args, cwd):
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True).stdout.strip()


def changed_files(repo, base):
    """Every file this branch changes vs `base` — COMMITTED and not-yet-committed.

    Returns (files, uncommitted_count).

    The gate list is wanted BEFORE a push, which is usually before the commit, so the
    working tree (staged, unstaged, untracked) counts too: diffing `base...HEAD` alone
    would answer "nothing to judge" about edited files.
    """
    committed = [
        f for f in sh(["git", "diff", "--name-only", f"{base}...HEAD"], repo).splitlines() if f.strip()
    ]
    # Bare paths, not `git status --porcelain`: its status prefix loses a leading space to
    # `sh`'s strip and shifts every offset by one.
    working = [
        f for f in sh(["git", "diff", "--name-only", "HEAD"], repo).splitlines() if f.strip()
    ] + [
        f
        for f in sh(["git", "ls-files", "--others", "--exclude-standard"], repo).splitlines()
        if f.strip()
    ]

    merged = list(dict.fromkeys(committed + working))
    return merged, len([f for f in working if f not in committed])


def normalise_on(raw):
    """`on:` comes in three shapes — normalise to {event: {filters}}.

    `on: [push, pull_request]`, `on: push`, and the mapping form all mean the same
    thing to us; only the mapping can carry a `paths:` filter.

    NOTE: PyYAML parses the bare key `on` as the BOOLEAN True (YAML 1.1 treats
    on/off/yes/no as booleans), which is why this looks for `True` as well as "on".
    A workflow enumerator that misses this reports every gate as "no trigger".
    """
    if isinstance(raw, str):
        return {raw: {}}
    if isinstance(raw, list):
        return {e: {} for e in raw}
    if isinstance(raw, dict):
        return {k: (v or {}) for k, v in raw.items()}
    return {}


def paths_match(changed, patterns):
    """True if any changed file matches any glob, honouring `**` the way Actions does."""
    for pattern in patterns:
        for f in changed:
            if fnmatch.fnmatch(f, pattern):
                return True
            # `a/**` should match `a/b/c` — fnmatch needs the prefix form too.
            if pattern.endswith("/**") and f.startswith(pattern[:-3] + "/"):
                return True
    return False


def branch_allows(spec, branch):
    """False when a `branches:` / `branches-ignore:` filter excludes this branch.

    A workflow on `push: branches: [main]` cannot run on a feature branch, and reporting it
    as a gate would have you wait for something that never arrives.
    """
    includes = spec.get("branches")
    ignores = spec.get("branches-ignore")
    if includes and not any(fnmatch.fnmatch(branch, p) for p in includes):
        return False
    if ignores and any(fnmatch.fnmatch(branch, p) for p in ignores):
        return False
    return True


def verdict(events, changed, branch):
    """(fires?, reason) for one workflow against the changed set on `branch`."""
    pr = events.get("pull_request")
    push = events.get("push")
    if pr is None and push is None:
        listed = ", ".join(str(e) for e in events) or "none"
        return False, f"no push/pull_request trigger (has: {listed})"

    reasons = []
    for name, spec in (("pull_request", pr), ("push", push)):
        if spec is None:
            continue
        spec = spec if isinstance(spec, dict) else {}
        # A pull_request's `branches:` filters the BASE branch, not the head, so it is
        # not decidable from the head branch alone — only apply this to push.
        if name == "push":
            # A push spec filtered to TAGS with no `branches:` never fires on a branch
            # push at all (a package publisher).
            if spec.get("tags") and not spec.get("branches"):
                tags = ", ".join(spec["tags"])
                reasons.append(f"push: only on tags ({tags}) — not on a branch push")
                continue
            if not branch_allows(spec, branch):
                allowed = ", ".join(spec.get("branches") or []) or "…"
                reasons.append(f"push: only on branch(es) {allowed} — not {branch}")
                continue
        includes = spec.get("paths")
        ignores = spec.get("paths-ignore")
        if includes:
            if paths_match(changed, includes):
                return True, f"{name}: paths filter matched"
            reasons.append(f"{name}: paths filter excludes every changed file")
            continue
        if ignores and all(paths_match([f], ignores) for f in changed):
            reasons.append(f"{name}: paths-ignore excludes every changed file")
            continue
        return True, f"{name}: no paths filter — fires on every change"

    return False, "; ".join(reasons) or "no matching trigger"


def commands(doc):
    """Every `run:` in the workflow, so the gates are visible without opening it."""
    out = []
    for job in (doc.get("jobs") or {}).values():
        if not isinstance(job, dict):
            continue
        for step in job.get("steps") or []:
            if isinstance(step, dict) and step.get("run"):
                for line in str(step["run"]).strip().splitlines():
                    line = line.strip()
                    if line and not line.startswith("#"):
                        out.append(line)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(prog="canopy ci gates", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", default=".", help="Repo to inspect (default: cwd).")
    ap.add_argument("--base", default="origin/main", help="Base ref (default: origin/main).")
    ap.add_argument("--show-commands", action="store_true",
                    help="Print each firing gate's run: lines.")
    args = ap.parse_args(argv)

    repo = Path(args.repo).resolve()
    wf_dir = repo / ".github" / "workflows"
    if not wf_dir.is_dir():
        print(f"No .github/workflows/ in {repo} — this repo runs no CI. "
              f"Nothing to wait for; `gh pr checks` will say 'no checks reported'.")
        return 0

    branch = sh(["git", "rev-parse", "--abbrev-ref", "HEAD"], repo) or "HEAD"
    changed, uncommitted = changed_files(repo, args.base)
    if not changed:
        print(f"No files changed vs {args.base}, and a clean working tree — nothing to judge.")
        return 0

    print(f"repo:    {repo}")
    print(f"base:    {args.base}")
    print(f"branch:  {branch}")
    note = f" ({uncommitted} not yet committed)" if uncommitted else ""
    print(f"changed: {len(changed)} file(s){note}")
    for f in changed[:12]:
        print(f"           {f}")
    if len(changed) > 12:
        print(f"           … and {len(changed) - 12} more")
    print()

    firing, skipped = [], []
    for path in sorted(wf_dir.glob("*.yml")) + sorted(wf_dir.glob("*.yaml")):
        try:
            doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as e:
            skipped.append((path.name, f"unparseable ({e.__class__.__name__}) — READ IT BY HAND"))
            continue
        raw_on = doc.get("on", doc.get(True))
        fires, why = verdict(normalise_on(raw_on), changed, branch)
        name = doc.get("name") or path.stem
        (firing if fires else skipped).append((f"{name}  [{path.name}]", why))
        if fires and args.show_commands:
            firing[-1] = (firing[-1][0], why, commands(doc))

    print(f"FIRES on this branch ({len(firing)}) — every one of these must be green:")
    for item in firing:
        print(f"  ✓ {item[0]}\n      {item[1]}")
        if len(item) > 2:
            for cmd in item[2]:
                print(f"      $ {cmd}")
    print()
    print(f"Does NOT fire ({len(skipped)}) — and the REASON, not the filename:")
    for name, why in skipped:
        print(f"  – {name}\n      {why}")
    print()
    print("Run each firing gate and confirm it printed ITS OWN success output — a wrapper")
    print("that exited 0 is not evidence the gate ran.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
