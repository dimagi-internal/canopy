#!/usr/bin/env python3
"""PreToolUse rail: a first-use review may not open CODE before its cold read is written.

The first-use-review skill fills findings.md (the newcomer answers per view) from the
screenshots BEFORE it reads the code that renders them; reading code first anchors the
review on what the code meant instead of what a newcomer sees. Prose alone did not hold
that order (an audit of four uses found it skipped in all four), so this is the rail.

Mechanics: scan the session transcript for a Bash call that RAN the walker
(`python -m scripts.first_use.walk`, or hal's older `hal-first-use-walk`) with --out DIR.
While DIR's findings.md still has TODO cells, Read/Grep/Glob/Edit/Write on any path
OUTSIDE DIR is denied with the command that unlocks it. Bash is never blocked.

Advisory, not a guard: registered without --guard, stdlib-only, and fail-open on every
unexpected condition. No walk in the transcript -> inert. At most MAX_DENIALS per
session, so it can never wedge a session.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
from pathlib import Path

MAX_DENIALS = 6
STATE_DIR = Path(os.path.expanduser("~/.canopy/first-use-gate"))
GATED_TOOLS = {"Read", "Grep", "Glob", "Edit", "Write", "NotebookEdit"}
WALKER_MARKERS = ("scripts.first_use.walk", "hal-first-use-walk")
_OUT_RE = re.compile(r"--out[= ]\s*(\"[^\"]+\"|'[^']+'|\S+)")
_SEGMENT_SPLIT = re.compile(r"[;\n|&]+")
_LAUNCHERS = frozenset({"timeout", "env", "exec", "nohup", "time", "command", "bash", "sh", "uv", "run",
                        "python", "python3", "-m", "-q", "--extra", "browser"})


def runs_walker(command: str) -> bool:
    """True if a shell segment RUNS the walker; an echo/grep/cat of its name is a mention."""
    for seg in _SEGMENT_SPLIT.split(command):
        seg = re.sub(r"^\s*\(?\s*cd\s+\S+\s*", "", seg)
        toks = [t.strip("\"'()") for t in seg.split()]
        i = 0
        while i < len(toks) and (re.match(r"[A-Za-z_]\w*=", toks[i]) or toks[i] in _LAUNCHERS
                                 or toks[i].isdigit() or toks[i].startswith("--project")):
            if toks[i] in ("--project", "--extra"):
                i += 1  # skip the flag's value
            i += 1
        if i < len(toks) and toks[i].rsplit("/", 1)[-1] in WALKER_MARKERS:
            return True
    return False


def _walk_module_paths() -> list[Path]:
    """Where walk.py lives: the installed plugin's bundled runtime, else a canopy checkout."""
    here = Path(__file__).resolve().parent  # .../plugins/canopy/hooks or <installPath>/hooks
    return [here.parent / "runtime" / "scripts" / "first_use" / "walk.py",
            here.parent.parent.parent / "scripts" / "first_use" / "walk.py"]


def _check_findings():
    """walk.check_findings (stdlib-only at import time), or None when it cannot be found."""
    for p in _walk_module_paths():
        if p.is_file():
            spec = importlib.util.spec_from_file_location("_first_use_walk", p)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)  # type: ignore[union-attr]
            return mod.check_findings
    return None


def _scan(fh, cwd: str, found: str | None) -> str | None:
    """The last walk --out in the lines `fh` has left, else `found`."""
    for line in fh:
        if not any(m in line for m in WALKER_MARKERS):
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        content = (rec.get("message") or {}).get("content") if isinstance(rec, dict) else None
        for b in content if isinstance(content, list) else []:
            if not (isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == "Bash"):
                continue
            cmd = (b.get("input") or {}).get("command", "")
            m = _OUT_RE.search(cmd)
            if m and runs_walker(cmd) and "--check-findings" not in cmd:
                out = Path(os.path.expanduser(m.group(1).strip("\"'")))
                found = str(out if out.is_absolute() else Path(cwd) / out)
    return found


def latest_walk_dir(transcript: str, cwd: str) -> Path | None:
    """--out of the most recent Bash call that ran the walker (not --check-findings).

    This hook fires on every Read/Grep/Glob/Edit/Write in every session, and a long
    session's transcript runs to tens of megabytes, so each call reads only the lines
    appended since the last one: the offset and the answer so far are kept per
    transcript under STATE_DIR. A transcript that shrank (rewritten, compacted) is
    read again from the start."""
    key = re.sub(r"[^A-Za-z0-9_-]", "_", transcript)[-180:]
    cache = STATE_DIR / f"scan-{key}.json"
    offset, found = 0, None
    try:
        state = json.loads(cache.read_text(encoding="utf-8"))
        offset, found = int(state.get("offset", 0)), state.get("found")
    except Exception:
        pass
    try:
        size = os.path.getsize(transcript)
        if offset > size:
            offset, found = 0, None
        with open(transcript, "rb") as raw:
            raw.seek(offset)
            data = raw.read()
        # Only whole lines: a line still being written is read on the next call.
        end = data.rfind(b"\n") + 1
        found = _scan(data[:end].decode("utf-8", errors="replace").splitlines(), cwd, found)
        try:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps({"offset": offset + end, "found": found}), encoding="utf-8")
        except Exception:
            pass
    except Exception:
        return None
    # an unresolved "$SP"-style variable leaves a literal '$': cannot judge, stay inert
    return Path(found) if found and "$" not in found else None


def decide(payload: dict) -> str | None:
    """A denial reason, or None to allow."""
    if payload.get("tool_name") not in GATED_TOOLS or not payload.get("transcript_path"):
        return None
    out = latest_walk_dir(payload["transcript_path"], payload.get("cwd") or os.getcwd())
    if out is None or not (out / "findings.md").is_file():
        return None
    tin = payload.get("tool_input") or {}
    target = tin.get("file_path") or tin.get("path") or tin.get("notebook_path")
    if isinstance(target, str) and target:
        t = Path(target).expanduser().resolve()
        if t == out.resolve() or out.resolve() in t.parents:
            return None  # the walk's own shots and findings.md ARE the cold read
    check = _check_findings()
    if check is None:
        return None
    problems = check(out)
    if not problems:
        return None
    return (
        f"first-use-review: findings.md in {out} still has {len(problems)} unfilled cell(s). "
        "Read the shots there and fill them BEFORE opening code (first-use-review step 3), then run:\n\n"
        f"    (cd \"$CANOPY_ROOT\" && uv run python -m scripts.first_use.walk --check-findings {out})\n\n"
        "If a view genuinely cannot be walked, replace its Walk FAILED line with `UNWALKED: <reason>`."
    )


def over_cap(session_id: str) -> bool:
    """Count this denial; True once the session has used up MAX_DENIALS (fail open)."""
    if not session_id:
        return True
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        f = STATE_DIR / f"{re.sub(r'[^A-Za-z0-9_-]', '_', session_id)}.n"
        n = int(f.read_text(encoding="utf-8")) if f.exists() else 0
        if n >= MAX_DENIALS:
            return True
        f.write_text(str(n + 1), encoding="utf-8")
        return False
    except Exception:
        return True


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read()) or {}
    except Exception:
        return 0
    reason = decide(payload)
    if reason and not over_cap(payload.get("session_id", "")):
        json.dump({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                          "permissionDecisionReason": reason}}, sys.stdout)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        sys.exit(0)
