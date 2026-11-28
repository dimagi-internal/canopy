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
