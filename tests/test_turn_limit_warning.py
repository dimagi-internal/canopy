"""turn_limit_warning: a scheduled one-shot turn hears that its limit is near, in time to record its results.

canopy-web releases it at the schedule's limit and its login ends, so results it had not recorded were redone by the
next run. canopy-web is a stand-in here; the hook runs as Claude Code runs it.
"""
import datetime
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1] / "plugins" / "canopy"
HOOK = PLUGIN / "hooks" / "turn_limit_warning.py"
TURN = "11111111-2222-4333-8444-555555555555"


class Box:
    def __init__(self, tmp_path):
        self.tmp, self.log = tmp_path, tmp_path / "asked"
        (tmp_path / "bin").mkdir()
        (tmp_path / "t").mkdir()
        exe = tmp_path / "bin" / "canopy"
        exe.write_text(f'#!/bin/sh\necho "$@" >> {self.log}\ncase "$2" in */turns/*) cat {tmp_path}/turn.json ;; '
                       f'*/schedules/) cat {tmp_path}/schedules.json ;; esac\n')
        exe.chmod(0o755)
        self.env = {**os.environ, "PATH": f"{tmp_path}/bin{os.pathsep}{os.environ['PATH']}", "TMPDIR": str(tmp_path / "t"),
                    "CANOPY_TURN_ID": TURN, "CANOPY_ONE_SHOT_TURN": "1", "CANOPY_CALLER": str(tmp_path / "caller.json")}
        self.env.pop("CANOPY_REQUESTED_BY", None)
        self.origin("canopy_scheduler")

    def origin(self, origin):
        (self.tmp / "caller.json").write_text(json.dumps({"trigger": {"origin": origin}}))

    def left(self, minutes, limit=360):
        began = time.time() - (limit - minutes) * 60
        (self.tmp / "turn.json").write_text(json.dumps({
            "id": TURN, "agent_slug": "eva", "origin_ref": {"schedule_id": 7},
            "claimed_at": datetime.datetime.fromtimestamp(began, datetime.timezone.utc).isoformat().replace("+00:00", "Z")}))
        (self.tmp / "schedules.json").write_text(json.dumps([{"id": 6, "grace_minutes": 1}, {"id": 7, "grace_minutes": limit}]))
        for known in (self.tmp / "t").glob("canopy-turn-limit-*"):       # as if the time had passed
            doc = json.loads(known.read_text())
            known.write_text(json.dumps({**doc, "end": time.time() + minutes * 60 if doc["end"] else 0}))

    def call(self, **data):
        r = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"tool_name": "Bash", **data}), env=self.env,
                           capture_output=True, text=True, timeout=30)
        assert r.returncode == 0 and not r.stderr, r.stderr
        return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"] if r.stdout.strip() else ""

    def asked(self):
        return len(self.log.read_text().splitlines()) if self.log.exists() else 0


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


def test_a_long_run_is_told_with_an_hour_left_and_again_at_the_end(box):
    box.left(300)
    assert box.call() == "" and box.call() == ""
    assert box.asked() == 2, "canopy-web is asked once, not after each call"
    box.left(59)
    said = box.call()
    assert "59 minutes" in said and "Record every result" in said and "Start no new piece of work" in said
    assert box.call() == "", "once is enough"
    box.left(14)
    assert "14 minutes" in box.call()
    assert box.call() == ""


def test_a_short_limit_is_told_in_proportion(box):
    box.left(45, limit=120)
    assert box.call() == ""
    box.left(29, limit=120)
    assert "29 minutes" in box.call()


def test_a_helper_is_told_too_and_told_to_report(box):
    box.left(50)
    assert "Record every result" in box.call()
    assert "report what you have" in box.call(agent_id="a1") and box.call(agent_id="a1") == ""


def test_a_limit_a_person_raised_meanwhile_is_believed(box):
    box.left(300)
    box.call()
    box.left(59)
    began = time.time() - 301 * 60
    turn = json.loads((box.tmp / "turn.json").read_text())
    turn["claimed_at"] = datetime.datetime.fromtimestamp(began, datetime.timezone.utc).isoformat()
    (box.tmp / "turn.json").write_text(json.dumps(turn))
    (box.tmp / "schedules.json").write_text(json.dumps([{"id": 7, "grace_minutes": 720}]))
    assert box.call() == ""


@pytest.mark.parametrize("change", [
    {"CANOPY_ONE_SHOT_TURN": "0"}, {"CANOPY_TURN_ID": ""}, {"CANOPY_TURN_ID": "../x"}, {"CANOPY_ONE_SHOT_TURN": ""}])
def test_other_sessions_are_not_told_and_ask_nothing(box, change):
    box.left(20)
    box.env.update(change)
    assert box.call() == "" and box.asked() == 0


@pytest.mark.parametrize("origin", ["api", "canopy_web_chat", None])
def test_a_learning_run_has_the_same_limit_whatever_its_origin_is_called(box, origin):
    """Canopy Brain starts its runs in a conversation: the turn names its schedule, and its origin is `api`."""
    box.origin(origin) if origin else (box.tmp / "caller.json").unlink()
    box.left(50)
    turn = json.loads((box.tmp / "turn.json").read_text())
    (box.tmp / "turn.json").write_text(json.dumps({**turn, "origin": origin, "origin_ref": {**turn["origin_ref"], "manual": True}}))
    assert "50 minutes" in box.call()


@pytest.mark.parametrize("ref", [{}, None, {"thread_key": "x"}, {"schedule_id": 99}])
def test_a_turn_without_a_schedule_is_not_told_and_asks_once(box, ref):
    box.left(20)
    turn = json.loads((box.tmp / "turn.json").read_text())
    (box.tmp / "turn.json").write_text(json.dumps({**turn, "origin_ref": ref}))
    assert box.call() == ""
    asked = box.asked()
    assert box.call() == "" and box.call(agent_id="a1") == "" and box.asked() == asked <= 2


def test_a_turn_not_claimed_yet_is_asked_about_again(box):
    box.left(20)
    turn = json.loads((box.tmp / "turn.json").read_text())
    (box.tmp / "turn.json").write_text(json.dumps({**turn, "claimed_at": None}))
    assert box.call() == ""
    known = next((box.tmp / "t").glob("canopy-turn-limit-*"))
    assert 0 < json.loads(known.read_text())["again"] < time.time() + 3600


def test_no_answer_says_nothing_and_is_not_asked_after_every_call(box):
    (box.tmp / "turn.json").write_text("not json")
    assert box.call() == "" and box.call() == "" and box.asked() == 1
    assert box.call(agent_id="a1") == "" and box.asked() == 1


def test_it_runs_after_shell_helper_and_connected_tool_calls():
    entries = [e for e in json.loads((PLUGIN / "hooks" / "hooks.json").read_text())["hooks"]["PostToolUse"]
               if any("turn_limit_warning.py" in h["command"] for h in e["hooks"])]
    assert len(entries) == 1 and set(entries[0]["matcher"].split("|")) == {"Bash", "Agent", "Task", "mcp__.*"}
    assert entries[0]["hooks"][0]["timeout"] >= 20
