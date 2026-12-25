"""`canopy test-audit profile`: where a suite's time goes, and which set-up it repeats.

Per-test durations hide this: set-up spread evenly over thousands of tests puts no single test
on the slow list. So this adds it up per fixture and says what building it once per file
would save.
"""
from __future__ import annotations

import collections
import json
import os
import re
import subprocess
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent
PLUGIN = "canopy_suite_profile"

#: vitest's own summary: `Duration  9.1s (transform 1s, setup 2s, collect 8s, tests 3s, environment 9s, ...)`
_VITEST = re.compile(r"Duration\s+[\d.]+m?s\s*\((?P<parts>[^)]+)\)")
_PART = re.compile(r"(\w+)\s+([\d.]+)(ms|s|m)\b")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def load(folder: Path) -> tuple[list, list, int]:
    """Every process's rows under `folder`: phases, fixtures, how many processes ran tests."""
    phases, fixtures, workers = [], [], 0
    for path in sorted(folder.rglob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or "phases" not in data:
            continue
        workers += bool(data["phases"])
        phases += data["phases"]
        fixtures += data["fixtures"]
    return phases, fixtures, workers


def analyse(phases: list, fixtures: list) -> dict:
    total = collections.defaultdict(lambda: [0.0, 0, 0, 0.0])
    per_test, per_file, teardown = collections.Counter(), collections.Counter(), collections.Counter()
    for nodeid, phase, seconds, sql, req, req_s in phases:
        row = total[phase]
        row[0] += seconds
        row[1] += sql
        row[2] += req
        row[3] += req_s
        file = nodeid.split("::")[0]
        per_file[file] += seconds
        if phase == "teardown":
            teardown[file] += seconds
        if phase == "call":
            per_test[nodeid] += seconds
    everything = sum(row[0] for row in total.values()) or 1.0
    built = collections.defaultdict(lambda: [0, 0.0, 0, set()])
    for file, name, scope, defined, seconds, sql in fixtures:
        if scope != "function":
            continue
        row = built[(name, defined)]
        row[0] += 1
        row[1] += seconds
        row[2] += sql
        row[3].add(file)
    repeated = []
    for (name, defined), (builds, seconds, sql, files) in built.items():
        repeated.append({
            "fixture": name, "defined_in": defined or "(plugin)", "builds": builds,
            "files": len(files), "seconds": round(seconds, 1), "sql": sql,
            # What is left if each file built it once. An upper bound: a test that commits,
            # or that needs a value of its own, still builds its own.
            "avoidable_seconds": round(seconds * (1 - len(files) / builds), 1),
        })
    repeated.sort(key=lambda r: -r["avoidable_seconds"])
    # The database fixtures open and roll back a transaction per test; nothing to share there.
    # A fixture that runs no query is a fake or a setting: cheap to make, wrong to share.
    shareable = [r for r in repeated if r["sql"] / r["builds"] >= 1 and r["defined_in"] != "(plugin)"]
    # Cheap once, dear for every test: an autouse fixture that makes a folder, or a pure calculation.
    costly = [r for r in repeated if r not in shareable and r["seconds"] >= max(1.0, everything / 200)
              and not r["fixture"].startswith(("_django_db", "db", "transactional_db"))]
    calls = [seconds for _, seconds in per_test.most_common()]
    return {
        "tests": len(per_test),
        "functions": len({n.split("[")[0] for n in per_test}),
        "phases": {k: {"seconds": round(v[0], 1), "share": round(v[0] / everything, 3), "sql": v[1],
                       "requests": v[2], "request_seconds": round(v[3], 1)} for k, v in total.items()},
        "repeated_setup": shareable,
        "avoidable_seconds": round(sum(r["avoidable_seconds"] for r in shareable), 1),
        "avoidable_share": round(sum(r["avoidable_seconds"] for r in shareable) / everything, 3),
        "other_fixtures": sorted(costly, key=lambda r: -r["seconds"])[:10],
        "slowest_100_share_of_body": round(sum(calls[:100]) / (sum(calls) or 1), 3),
        "slowest_500_share_of_body": round(sum(calls[:500]) / (sum(calls) or 1), 3),
        "slowest": [[n, round(s, 2)] for n, s in per_test.most_common(20)],
        "files": [[f, round(s, 1), round(s / everything, 3)] for f, s in per_file.most_common(10)],
        "slow_teardown": [[f, round(s, 1)] for f, s in teardown.most_common(5) if s >= max(1.0, everything / 200)],
    }


def vitest_phases(log: str) -> dict[str, float] | None:
    """Seconds per phase from vitest's summary line; None when the log has none."""
    found = _VITEST.search(_ANSI.sub("", log))
    if not found:
        return None
    unit = {"ms": 0.001, "s": 1.0, "m": 60.0}
    return {name: float(n) * unit[u] for name, n, u in _PART.findall(found["parts"])}


def render(result: dict, top: int = 15) -> str:
    p = result["phases"]
    lines = [f"{result['tests']} tests from {result['functions']} test functions", ""]
    for name in ("setup", "call", "teardown"):
        if name in p:
            row = p[name]
            lines.append(f"  {name:<9}{row['seconds']:>9.1f} s {row['share']:>6.0%}  {row['sql']:>9,} queries"
                         f"  {row['requests']:>7,} web requests ({row['request_seconds']:.0f} s)")
    lines += ["", f"Set-up that is rebuilt for each test: up to {result['avoidable_seconds']:.0f} s"
                  f" ({result['avoidable_share']:.0%} of all test time) would go if each file built it once."]
    for r in result["repeated_setup"][:top]:
        lines.append(f"  {r['avoidable_seconds']:>7.1f} s  {r['fixture']} ({r['defined_in']}):"
                     f" built {r['builds']:,} times in {r['files']} files, {r['sql'] / r['builds']:.0f} queries each")
    if result["other_fixtures"]:
        lines += ["", "Set-up that makes no rows but adds up (who asks for it: every test, through an autouse fixture?"
                      " A calculation no test changes can be scope=\"module\"):"]
        lines += [f"  {r['seconds']:>7.1f} s  {r['fixture']} ({r['defined_in']}): built {r['builds']:,} times in"
                  f" {r['files']} files" for r in result["other_fixtures"]]
    lines += ["", "The files that take the most, all phases (one file with a big share is the first thing to fix):"]
    lines += [f"  {s:>7.1f} s {share:>5.0%}  {f}" for f, s, share in result["files"]]
    if result["slow_teardown"]:
        lines += ["", "Slow clean-up (a fake server's shutdown() waits half a second for serve_forever's poll;"
                      " a deleted folder; a truncated database):"]
        lines += [f"  {s:>7.1f} s  {f}" for f, s in result["slow_teardown"]]
    lines += ["", f"The slowest 100 tests are {result['slowest_100_share_of_body']:.0%} of test bodies,"
                  f" the slowest 500 {result['slowest_500_share_of_body']:.0%}."]
    lines += [f"  {s:>7.2f} s  {n}" for n, s in result["slowest"][:top]]
    return "\n".join(lines)


def render_vitest(phases: dict[str, float]) -> str:
    whole = sum(phases.values()) or 1.0
    lines = ["Seconds of work, summed over workers:"]
    lines += [f"  {n:<12}{s:>8.1f} s {s / whole:>5.0%}" for n, s in sorted(phases.items(), key=lambda x: -x[1])]
    if phases.get("tests", 0) / whole < 0.5:
        lines += ["", "More goes on getting ready than on testing. `import` (`collect` before vitest 4) and",
                  "`environment` (jsdom) are paid again for every file under the default pool. `pool: 'vmForks'` still",
                  "gives each file a fresh page and fresh modules, and keeps the worker (Node 22 or later)."]
    return "\n".join(lines)


def run(repo: Path, out: Path, command: list[str]) -> int:
    """Run the repo's own pytest command with the plugin loaded. Its exit code."""
    env = dict(os.environ, CANOPY_PROFILE_OUT=str(out.resolve()))
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(PLUGIN_DIR), env.get("PYTHONPATH", "")]))
    return subprocess.run([*command, "-p", PLUGIN], cwd=repo, env=env).returncode
