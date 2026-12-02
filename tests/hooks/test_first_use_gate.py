"""plugins/canopy/hooks/first_use_gate.py: a first-use review reads the screens before the code.

Advisory and fleet-wide (it fires in every session), so the property that matters most is
that it is inert everywhere except right after a walk whose findings.md is unfinished.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from scripts.first_use import walk as fw

HOOK = Path(__file__).resolve().parents[2] / "plugins" / "canopy" / "hooks" / "first_use_gate.py"
spec = importlib.util.spec_from_file_location("first_use_gate", HOOK)
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


@pytest.fixture(autouse=True)
def _state_in_tmp(tmp_path, monkeypatch):
    """The hook keeps scan offsets and denial counts under STATE_DIR; never the real home."""
    monkeypatch.setattr(gate, "STATE_DIR", tmp_path / "gate-state")


@pytest.mark.parametrize("cmd,runs", [
    ('(cd "$CANOPY_ROOT" && uv run --extra browser python -m scripts.first_use.walk --out /tmp/w https://x.test)', True),
    ("uv run --project /r --extra browser python -m scripts.first_use.walk --out /tmp/w u", True),
    ("CANOPY_AGENT=ace timeout 500 uv run -q --extra browser python -m scripts.first_use.walk --out /tmp/w u", True),
    ("bin/hal-first-use-walk --out /tmp/w u", True),
    ("grep -n scripts.first_use.walk SKILL.md", False),
    ("echo python -m scripts.first_use.walk --out /tmp/w", False),
])
def test_runs_walker(cmd, runs):
    assert gate.runs_walker(cmd) is runs


def _transcript(tmp_path, cmd):
    t = tmp_path / "t.jsonl"
    t.write_text(json.dumps({"message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": cmd}}]}}) + "\n")
    return str(t)


def _walk_dir(tmp_path, filled=False):
    w = tmp_path / "walk"
    w.mkdir()
    md = fw.findings_template([dict(tag="u1-anon-1440", requested="https://x.test", url="https://x.test",
                                    identity="anon", width=1440, text="x", error=None)])
    (w / "findings.md").write_text(md.replace("TODO", "x") if filled else md)
    return w


def _payload(tmp_path, transcript, target):
    return {"tool_name": "Read", "transcript_path": transcript, "cwd": str(tmp_path),
            "tool_input": {"file_path": str(target)}}


def test_inert_without_a_walk(tmp_path):
    t = _transcript(tmp_path, "ls")
    assert gate.decide(_payload(tmp_path, t, tmp_path / "x.py")) is None


def test_denies_code_until_findings_are_filled(tmp_path):
    w = _walk_dir(tmp_path)
    t = _transcript(tmp_path, f"uv run --extra browser python -m scripts.first_use.walk --out {w} https://x.test")
    reason = gate.decide(_payload(tmp_path, t, tmp_path / "app.py"))
    assert reason and "--check-findings" in reason
    assert gate.decide(_payload(tmp_path, t, w / "u1-anon-1440-fold.png")) is None


def test_allows_once_the_cold_read_is_done(tmp_path):
    w = _walk_dir(tmp_path, filled=True)
    t = _transcript(tmp_path, f"uv run python -m scripts.first_use.walk --out {w} https://x.test")
    assert gate.decide(_payload(tmp_path, t, tmp_path / "app.py")) is None


def test_never_gates_bash(tmp_path):
    w = _walk_dir(tmp_path)
    t = _transcript(tmp_path, f"uv run python -m scripts.first_use.walk --out {w} https://x.test")
    assert gate.decide({"tool_name": "Bash", "transcript_path": t, "tool_input": {"command": "cat app.py"}}) is None


def test_denials_are_capped_per_session(tmp_path, monkeypatch):
    monkeypatch.setattr(gate, "STATE_DIR", tmp_path / "state")
    assert [gate.over_cap("s1") for _ in range(gate.MAX_DENIALS + 1)][-1] is True
    assert gate.over_cap("") is True


# ---- the scan is incremental: a long session's transcript is not re-read on every call ----
def _bash_line(cmd):
    return json.dumps({"message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": cmd}}]}}) + "\n"


def test_scan_picks_up_lines_appended_since_the_last_call(tmp_path, monkeypatch):
    monkeypatch.setattr(gate, "STATE_DIR", tmp_path / "state")
    t = tmp_path / "t.jsonl"
    t.write_text(_bash_line("ls"))
    assert gate.latest_walk_dir(str(t), str(tmp_path)) is None
    with t.open("a") as fh:
        fh.write(_bash_line(f"uv run python -m scripts.first_use.walk --out {tmp_path}/w1 u"))
    assert gate.latest_walk_dir(str(t), str(tmp_path)) == tmp_path / "w1"
    with t.open("a") as fh:
        fh.write(_bash_line("echo unrelated"))
    assert gate.latest_walk_dir(str(t), str(tmp_path)) == tmp_path / "w1"  # remembered, not re-read


def test_a_rewritten_shorter_transcript_is_read_from_the_start(tmp_path, monkeypatch):
    monkeypatch.setattr(gate, "STATE_DIR", tmp_path / "state")
    t = tmp_path / "t.jsonl"
    t.write_text(_bash_line(f"uv run python -m scripts.first_use.walk --out {tmp_path}/w1 u") + _bash_line("x" * 500))
    assert gate.latest_walk_dir(str(t), str(tmp_path)) == tmp_path / "w1"
    t.write_text(_bash_line("ls"))
    assert gate.latest_walk_dir(str(t), str(tmp_path)) is None


def test_a_half_written_last_line_waits_for_the_next_call(tmp_path, monkeypatch):
    monkeypatch.setattr(gate, "STATE_DIR", tmp_path / "state")
    t = tmp_path / "t.jsonl"
    line = _bash_line(f"uv run python -m scripts.first_use.walk --out {tmp_path}/w1 u")
    t.write_text(line[: len(line) // 2])
    assert gate.latest_walk_dir(str(t), str(tmp_path)) is None
    t.write_text(line)
    assert gate.latest_walk_dir(str(t), str(tmp_path)) == tmp_path / "w1"


# ---- the skill's own command: --out "$WALK" is unexpanded in the transcript ----
SKILL_CMD = '(cd "$CANOPY_ROOT" && uv run --extra browser python -m scripts.first_use.walk --out "$WALK" https://x.test)'


def _use(cmd, tid="toolu_walk"):
    return json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": cmd}}]}}) + "\n"


def _result(text, tid="toolu_walk", as_list=False):
    content = [{"type": "text", "text": text}] if as_list else text
    return json.dumps({"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": tid, "content": content}]}}) + "\n"


def test_the_skills_own_walk_command_is_gated(tmp_path):
    w = _walk_dir(tmp_path)
    t = tmp_path / "t.jsonl"
    t.write_text(_use(SKILL_CMD) + _result(f"{fw.written_line(w)}\n# First-use walk\n…\n\n{fw.written_line(w)}"))
    reason = gate.decide(_payload(tmp_path, str(t), tmp_path / "app.py"))
    assert reason and str(w) in reason
    assert gate.decide(_payload(tmp_path, str(t), w / "u1-anon-1440-fold.png")) is None


def test_a_cut_preview_still_carries_the_walk_dir(tmp_path):
    """A long summary reaches the transcript as a 2 KB preview: the FIRST line is what survives."""
    w = _walk_dir(tmp_path)
    t = tmp_path / "t.jsonl"
    t.write_text(_use(SKILL_CMD) + _result(f"Output too large.\n\nPreview (first 2KB):\n{fw.written_line(w)}\n# First…",
                                           as_list=True))
    assert gate.latest_walk_dir(str(t), str(tmp_path)) == w


def test_the_output_line_arriving_on_a_later_call_is_picked_up(tmp_path):
    w = _walk_dir(tmp_path)
    t = tmp_path / "t.jsonl"
    t.write_text(_use(SKILL_CMD))
    assert gate.latest_walk_dir(str(t), str(tmp_path)) is None  # still running: "$WALK" cannot be judged
    with t.open("a") as fh:
        fh.write(_result(fw.written_line(w)))
    assert gate.latest_walk_dir(str(t), str(tmp_path)) == w


def test_an_output_line_from_some_other_command_is_ignored(tmp_path):
    w = _walk_dir(tmp_path)
    t = tmp_path / "t.jsonl"
    t.write_text(_use("cat /tmp/old/summary.log", tid="toolu_cat") + _result(fw.written_line(w), tid="toolu_cat"))
    assert gate.latest_walk_dir(str(t), str(tmp_path)) is None


def test_the_hook_reads_exactly_the_line_the_walker_prints(tmp_path):
    m = gate.WRITTEN_RE.search(f"x\n{fw.written_line(tmp_path / 'my walk')}\ny")
    assert m and m.group(1) == str(tmp_path / "my walk")


def test_the_denial_carries_the_skills_resolver_not_a_bare_canopy_root(tmp_path):
    skill = (HOOK.parents[1] / "skills" / "first-use-review" / "SKILL.md").read_text(encoding="utf-8")
    for line in gate.RESOLVER.splitlines():
        assert line in skill  # verbatim: a fresh Bash call has no $CANOPY_ROOT
    w = _walk_dir(tmp_path)
    t = _transcript(tmp_path, f"uv run python -m scripts.first_use.walk --out {w} https://x.test")
    assert gate.RESOLVER in gate.decide(_payload(tmp_path, t, tmp_path / "app.py"))


# ---- state files are pruned ----
def test_old_state_files_are_pruned_and_fresh_ones_kept(tmp_path):
    import os
    import time

    sd = gate.STATE_DIR
    sd.mkdir(parents=True)
    old, fresh, other = sd / "scan-old.json", sd / "sess.n", sd / "keep.txt"
    for f in (old, fresh, other):
        f.write_text("x")
    stale = time.time() - (gate.STATE_TTL_DAYS + 1) * 86400
    os.utime(old, (stale, stale))
    os.utime(other, (stale, stale))
    gate.prune_state()
    assert not old.exists() and fresh.exists() and other.exists()
    os.utime(fresh, (stale, stale))
    gate.prune_state()  # pruned at most once a day
    assert fresh.exists()
    gate.prune_state(now=time.time() + 2 * 86400)
    assert not fresh.exists()


def test_pruning_never_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(gate, "STATE_DIR", tmp_path / "missing")
    gate.prune_state()
