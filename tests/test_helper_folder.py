"""helper_folder: helpers that run side by side each get a scratch folder of their own.

Two helpers of one session wrote the same file name in the one scratch folder they were both given, and each lost work.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1] / "plugins/canopy/hooks"
HOOK = HOOKS / "helper_folder.py"
SID = "00000000-0000-4000-8000-00000000feed"


@pytest.fixture
def scratch(tmp_path):
    name = f"claude-{os.getuid()}" if hasattr(os, "getuid") else "claude"
    folder = tmp_path / name / "-home-x-work" / SID / "scratchpad"
    folder.mkdir(parents=True)
    return folder


def start(tmp_path, stdin):
    env = {**os.environ, "CLAUDE_CODE_TMPDIR": str(tmp_path)}
    res = subprocess.run([sys.executable, str(HOOK)], input=stdin, capture_output=True, text=True, env=env, timeout=30)
    assert res.returncode == 0 and not res.stderr
    return json.loads(res.stdout)["hookSpecificOutput"] if res.stdout else None


def payload(agent_id, **more):
    return json.dumps({"hook_event_name": "SubagentStart", "session_id": SID, "agent_id": agent_id,
                       "agent_type": "general-purpose", "cwd": "/somewhere/else", **more})


def test_two_helpers_get_two_folders_and_are_told_which(tmp_path, scratch):
    told = [start(tmp_path, payload(a)) for a in ("a1", "b2")]
    for agent_id, out in zip(("a1", "b2"), told):
        folder = scratch / f"helper-{agent_id}"
        assert folder.is_dir()
        assert out["hookEventName"] == "SubagentStart" and str(folder.resolve()) in out["additionalContext"]


def test_a_helper_started_again_keeps_its_files(tmp_path, scratch):
    start(tmp_path, payload("a1"))
    (scratch / "helper-a1" / "body.md").write_text("mine")
    assert start(tmp_path, payload("a1"))
    assert (scratch / "helper-a1" / "body.md").read_text() == "mine"


@pytest.mark.parametrize("stdin", [
    "not json", "[]", "{}", payload(""), payload("../../out"), payload("a1", session_id="*"),
    payload("a1", session_id="another-session"),
])
def test_anything_unclear_leaves_the_helper_as_it_was(tmp_path, scratch, stdin):
    assert start(tmp_path, stdin) is None
    assert not list(scratch.iterdir())


def test_a_scratch_folder_that_cannot_be_written_stops_nothing(tmp_path, scratch):
    (scratch / "helper-a1").write_text("a file in the way")
    assert start(tmp_path, payload("a1")) is None


def test_it_is_registered_for_every_helper():
    hooks = json.loads((HOOKS / "hooks.json").read_text())["hooks"]
    assert any("helper_folder.py" in h["command"] for g in hooks.get("SubagentStart", []) for h in g["hooks"])
