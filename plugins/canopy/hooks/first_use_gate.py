#!/usr/bin/env python3
"""PreToolUse rail: a first-use review may not open CODE before its cold read is written.

The first-use-review skill fills findings.md (the newcomer answers per view) from the
screenshots BEFORE it reads the code that renders them; reading code first anchors the
review on what the code meant instead of what a newcomer sees. Prose alone did not hold
that order (an audit of four uses found it skipped in all four), so this is the rail.

Mechanics: scan the session transcript for a Bash call that RAN the walker
(`python -m scripts.first_use.walk`, or hal's older `hal-first-use-walk`); its walk dir DIR
is the absolute path in the walker's own "findings.md written to DIR/" output line (the
command itself says `--out "$WALK"`), else the command's literal --out.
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
import shlex
import sys
import time
from pathlib import Path

MAX_DENIALS = 6
STATE_DIR = Path(os.path.expanduser("~/.canopy/first-use-gate"))
STATE_TTL_DAYS = 14
PRUNE_STAMP = ".last-prune"
MAX_WALKER_IDS = 20
GATED_TOOLS = {"Read", "Grep", "Glob", "Edit", "Write", "NotebookEdit"}
WALKER_MARKERS = ("scripts.first_use.walk", "hal-first-use-walk")
# walk.written_line(), printed first and last by every walk: the absolute walk dir.
WRITTEN_RE = re.compile(r"^findings\.md written to (/.*?)/ \S+ fill it before opening code\.\s*$", re.M)
SCAN_MARKERS = (*WALKER_MARKERS, "findings.md written to")
# The first-use-review SKILL.md's resolver, verbatim: a fresh Bash call has no $CANOPY_ROOT.
RESOLVER = (
    '_CANOPY_PLUGIN="$(python3 -c "import json,os; d=json.load(open(os.path.expanduser(\'~/.claude/plugins/'
    'installed_plugins.json\'))); print(d[\'plugins\'][\'canopy@canopy\'][0][\'installPath\'])")"\n'
    'CANOPY_ROOT="$(bash "$_CANOPY_PLUGIN/scripts/canopy-runtime.sh")" || { echo "ERROR: canopy runtime not '
    'found — run /canopy:update"; exit 1; }'
)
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


def _result_text(block: dict) -> str:
    """A tool_result block's text (a string, or a list of text parts)."""
    c = block.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "\n".join(p.get("text", "") for p in c if isinstance(p, dict) and isinstance(p.get("text"), str))
    return ""


def _scan(fh, cwd: str, found: str | None, walker_ids: list) -> str | None:
    """The last walk dir in the lines `fh` has left, else `found`.

    Two sources, latest wins. The walker's own output line (`WRITTEN_RE`, absolute) in
    the tool_result of a Bash call that ran it: the skill's command is `--out "$WALK"`,
    which the transcript holds unexpanded. Else the command's literal --out. A result is
    trusted only for a tool_use id seen running the walker (`walker_ids`, carried across
    calls with the offset), so a `cat` of a saved summary cannot point the gate anywhere."""
    for line in fh:
        if not any(m in line for m in SCAN_MARKERS):
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        content = (rec.get("message") or {}).get("content") if isinstance(rec, dict) else None
        for b in content if isinstance(content, list) else []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_result" and b.get("tool_use_id") in walker_ids:
                m = WRITTEN_RE.search(_result_text(b))
                if m:
                    found = m.group(1)
                continue
            if not (b.get("type") == "tool_use" and b.get("name") == "Bash"):
                continue
            cmd = (b.get("input") or {}).get("command", "")
            if not runs_walker(cmd) or "--check-findings" in cmd or "--ddd-findings" in cmd:
                continue
            if b.get("id"):
                walker_ids.append(b["id"])
                del walker_ids[:-MAX_WALKER_IDS]
            m = _OUT_RE.search(cmd)
            if m:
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
    offset, found, ids = 0, None, []
    try:
        state = json.loads(cache.read_text(encoding="utf-8"))
        offset, found = int(state.get("offset", 0)), state.get("found")
        ids = [i for i in state.get("walker_ids") or [] if isinstance(i, str)]
    except Exception:
        pass
    try:
        size = os.path.getsize(transcript)
        if offset > size:
            offset, found, ids = 0, None, []
        with open(transcript, "rb") as raw:
            raw.seek(offset)
            data = raw.read()
        # Only whole lines: a line still being written is read on the next call.
        end = data.rfind(b"\n") + 1
        found = _scan(data[:end].decode("utf-8", errors="replace").splitlines(), cwd, found, ids)
        try:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            prune_state()
            cache.write_text(json.dumps({"offset": offset + end, "found": found, "walker_ids": ids}),
                             encoding="utf-8")
        except Exception:
            pass
    except Exception:
        return None
    # a command's unexpanded "$WALK" with no output line yet (still running, or killed)
    # leaves a literal '$': cannot judge, stay inert
    return Path(found) if found and "$" not in found else None


def prune_state(now: float | None = None) -> None:
    """Drop this hook's state files (scan-*.json offsets, <session>.n denial counts) not
    touched for STATE_TTL_DAYS: one is written per transcript and per session, forever.
    Runs at most once a day (PRUNE_STAMP's mtime). Never raises."""
    try:
        now = time.time() if now is None else now
        stamp = STATE_DIR / PRUNE_STAMP
        if stamp.exists() and now - stamp.stat().st_mtime < 86400:
            return
        cutoff = now - STATE_TTL_DAYS * 86400
        for f in STATE_DIR.iterdir():
            if not (f.name.startswith("scan-") and f.name.endswith(".json")) and not f.name.endswith(".n"):
                continue
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink()
            except OSError:
                continue
        stamp.touch()
    except Exception:
        pass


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
        f"{RESOLVER}\n"
        f"(cd \"$CANOPY_ROOT\" && uv run python -m scripts.first_use.walk --check-findings {shlex.quote(str(out))})\n\n"
        "If a view genuinely cannot be walked, replace its Walk FAILED line with `UNWALKED: <reason>`."
    )


def over_cap(session_id: str) -> bool:
    """Count this denial; True once the session has used up MAX_DENIALS (fail open)."""
    if not session_id:
        return True
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        prune_state()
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
