"""Hide which result is which, then count the judgments (the `blind-compare` skill).

One directory holds a comparison:

    compare.json                    {"change", "telltales": [...], "tasks": {id: {"request", "criteria": [...]}}}
    runs/<task>/<base|change>/      what each run produced, plus check.json {"passed": true|false|null, "evidence"}
    blind/<task>/<X|Y>/             written by `pack`: all a judge may see
    key.json                        written by `pack`: which of X and Y is which. A judge never sees it
    judgments/<task>-<judge>.json   {"better": "X"|"Y"|"tie", "why", "met": {"X": {criterion: bool}, "Y": {...}}}

`pack` drops every line that names the change (`telltales`), so a report that says "I loaded the
skill" does not give its side away, and refuses a file it cannot read as text. `tally` refuses a
missing run, check or judgment: a comparison with a hole in it is not a smaller one.
"""
from __future__ import annotations

import argparse
import json
import random
import shutil
import sys
from pathlib import Path

ARMS = ("base", "change")
LABELS = ("X", "Y")
CHECK = "check.json"
MIN_JUDGES = 2


class CompareError(Exception):
    pass


def _json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise CompareError(f"missing {path}") from None
    except ValueError as e:
        raise CompareError(f"{path} is not JSON: {e}") from None


def load(root: Path) -> dict:
    spec = _json(root / "compare.json")
    if not spec.get("tasks"):
        raise CompareError("compare.json names no tasks")
    if not [t for t in spec.get("telltales") or [] if t.strip()]:
        raise CompareError("compare.json needs `telltales`: the words that would give the change away")
    for task, body in spec["tasks"].items():
        if not body.get("request") or not body.get("criteria"):
            raise CompareError(f"task {task} needs a request and criteria, written before the runs")
    return spec


def _check(root: Path, task: str, arm: str):
    path = root / "runs" / task / arm / CHECK
    check = _json(path)
    if check.get("passed", "") not in (True, False, None):
        raise CompareError(f"{path}: `passed` is true, false or null")
    return check["passed"]


def pack(root: Path, rng: random.Random | None = None) -> dict:
    """Write blind/ and key.json. Returns {task: {arm: lines dropped}}."""
    rng = rng or random.SystemRandom()
    spec = load(root)
    if (root / "key.json").exists():
        raise CompareError("already packed: judging twice under two keys mixes them up")
    words = [t.lower() for t in spec["telltales"] if t.strip()]
    packed, dropped, key = {}, {}, {}
    for task in spec["tasks"]:
        labels = list(LABELS)
        rng.shuffle(labels)
        key[task] = dict(zip(labels, ARMS))
        dropped[task] = {}
        for label, arm in key[task].items():
            _check(root, task, arm)
            src = root / "runs" / task / arm
            files = [p for p in sorted(src.rglob("*")) if p.is_file() and p != src / CHECK]
            if not files:
                raise CompareError(f"{src} holds no result")
            n = 0
            for p in files:
                rel = p.relative_to(src)
                if any(w in str(rel).lower() for w in words):
                    raise CompareError(f"{p}: the file's name gives the change away; rename it")
                try:
                    lines = p.read_text(encoding="utf-8").splitlines(keepends=True)
                except UnicodeDecodeError:
                    raise CompareError(f"{p} is not text: it cannot be checked for telltales") from None
                kept = [ln for ln in lines if not any(w in ln.lower() for w in words)]
                n += len(lines) - len(kept)
                packed[root / "blind" / task / label / rel] = "".join(kept)
            dropped[task][arm] = n
        body = spec["tasks"][task]
        packed[root / "blind" / task / "task.json"] = json.dumps(
            {"request": body["request"], "criteria": body["criteria"]}, indent=2)
    shutil.rmtree(root / "blind", ignore_errors=True)
    for path, text in packed.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    (root / "key.json").write_text(json.dumps(key, indent=2), encoding="utf-8")
    return dropped


def tally(root: Path) -> list[dict]:
    """One row per task. The check outranks the judges; judges who disagree make a tie."""
    spec, key, rows = load(root), _json(root / "key.json"), []
    for task, body in spec["tasks"].items():
        names = {arm: label for label, arm in key[task].items()}
        checks = {arm: _check(root, task, arm) for arm in ARMS}
        found = sorted((root / "judgments").glob(f"{task}-*.json"))
        # Another task's id may start with this one's.
        found = [p for p in found if not any(
            t != task and t.startswith(f"{task}-") and p.name.startswith(f"{t}-") for t in spec["tasks"])]
        if len(found) < MIN_JUDGES:
            raise CompareError(f"task {task} has {len(found)} judgments, needs {MIN_JUDGES}")
        votes, met = [], {arm: {c: 0 for c in body["criteria"]} for arm in ARMS}
        for path in found:
            j = _json(path)
            if j.get("better") not in (*LABELS, "tie"):
                raise CompareError(f"{path}: `better` is X, Y or tie")
            votes.append(key[task].get(j["better"], "tie"))
            for arm in ARMS:
                got = (j.get("met") or {}).get(names[arm]) or {}
                if set(got) != set(body["criteria"]) or not all(isinstance(v, bool) for v in got.values()):
                    raise CompareError(f"{path}: `met` needs true or false for every criterion of {names[arm]}")
                for c, ok in got.items():
                    met[arm][c] += ok
        if {checks["base"], checks["change"]} == {True, False}:
            better, by = next(a for a in ARMS if checks[a]), "check"
        elif checks["base"] is False and checks["change"] is False:
            better, by = "neither", "check"
        elif len(set(votes)) == 1:
            better, by = votes[0], "judges"
        else:
            better, by = "tie", "judges disagree"
        rows.append({"task": task, "better": better, "by": by, "checks": checks,
                     "votes": votes, "judges": len(found), "met": met})
    return rows


def report(rows: list[dict]) -> str:
    say = {True: "passed", False: "failed", None: "no check"}
    out = ["| Task | Better | Decided by | Check: base | Check: change | Judges |", "|---|---|---|---|---|---|"]
    for r in rows:
        out.append(f"| {r['task']} | {r['better']} | {r['by']} | {say[r['checks']['base']]} | "
                   f"{say[r['checks']['change']]} | {', '.join(r['votes'])} |")
    count = {w: sum(r["better"] == w for r in rows) for w in ("change", "base", "tie", "neither")}
    out += ["", f"Of {len(rows)} tasks: change better in {count['change']}, base in {count['base']}, "
                f"tie in {count['tie']}, neither worked in {count['neither']}.", ""]
    for r in rows:
        for c in r["met"]["base"]:
            b, k = r["met"]["base"][c], r["met"]["change"][c]
            if b != k:
                out.append(f"- {r['task']}, \"{c}\": base {b} of {r['judges']} judges, change {k} of {r['judges']}")
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Blind a comparison, or count its judgments.")
    ap.add_argument("step", choices=("pack", "tally"))
    ap.add_argument("dir", type=Path, help="the comparison's directory (absolute)")
    a = ap.parse_args(argv)
    try:
        if a.step == "pack":
            for task, n in pack(a.dir).items():
                print(f"{task}: packed; lines naming the change dropped: base {n['base']}, change {n['change']}")
        else:
            print(report(tally(a.dir)))
    except CompareError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
