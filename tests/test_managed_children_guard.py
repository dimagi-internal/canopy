"""managed_children_guard: a turn may not end with an idle managed child it never closed.

Rationale: a managed child is the parent turn's to finish (close it, or hand it to a person);
agents that dispatch and move on left sessions open for days with nobody's name on them.
The guard blocks ONCE (stop_hook_active lets the next stop through) and fails open on
anything it cannot read.
"""
import importlib.util
import io
import json
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1] / "plugins/canopy/hooks"
_SPEC = importlib.util.spec_from_file_location("managed_children_guard",
                                               _ROOT / "managed_children_guard.py")
g = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(g)

SID = "632136fd-ed49-4fb6-bcac-1df69e0c597f"
TURN = "b8489f84-bd40-4c33-bb0d-8868938d0c33"
KID = "5f0c1a2e-0000-4000-8000-000000000001"


@pytest.fixture()
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(g, "CALLER_ROOT", str(tmp_path))
    monkeypatch.delenv("CANOPY_TURN_ID", raising=False)
    return tmp_path


def _in_turn(root, turn=TURN):
    (root / "presence").mkdir(exist_ok=True)
    (root / "presence" / f"{SID}.json").write_text(json.dumps({"turn_id": turn}))


def _kid(state="idle", ownership="managed", running=False, sid=KID):
    return {"id": sid, "state": state, "ownership": ownership, "running": running,
            "agent_slug": "hal", "title": "fix the thing"}


def _stop(monkeypatch, capsys, **extra):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": SID, **extra})))
    assert g.main() == 0
    out = capsys.readouterr().out
    return json.loads(out) if out else None


@pytest.mark.parametrize("state", ["idle", "waiting"])
def test_an_open_idle_managed_child_blocks_with_the_three_moves(root, monkeypatch, capsys, state):
    _in_turn(root)
    seen = []
    monkeypatch.setattr(g, "children", lambda t: seen.append(t) or {"children": [_kid(state)]})
    out = _stop(monkeypatch, capsys)
    assert seen == [TURN]
    assert out["decision"] == "block"
    r = out["reason"]
    assert KID in r and "canopy sessions close" in r and "canopy sessions handoff" in r
    assert "RUNNING" in r and "reaper" in r


@pytest.mark.parametrize("kid", [
    _kid(state="running", running=True),            # may be left: the reaper owns it
    _kid(state="closed"),
    _kid(state="closing"),                           # closed from here, still listed
    _kid(ownership="handoff"),                       # a person's now
    _kid(ownership=""),
])
def test_nothing_to_finish_lets_it_stop(root, monkeypatch, capsys, kid):
    _in_turn(root)
    monkeypatch.setattr(g, "children", lambda t: {"children": [kid]})
    assert _stop(monkeypatch, capsys) is None


def test_blocks_only_once_per_stop(root, monkeypatch, capsys):
    _in_turn(root)
    monkeypatch.setattr(g, "children", lambda t: {"children": [_kid()]})
    assert _stop(monkeypatch, capsys, stop_hook_active=True) is None


def test_not_in_a_canopy_turn_never_asks(root, monkeypatch, capsys):
    def boom(_t):
        raise AssertionError("must not call canopy-web outside a turn")
    monkeypatch.setattr(g, "children", boom)
    assert _stop(monkeypatch, capsys) is None
    _in_turn(root, turn="")                          # a keyboard presence names no turn
    assert _stop(monkeypatch, capsys) is None


def test_the_runner_env_names_the_turn_when_no_presence_record(root, monkeypatch, capsys):
    monkeypatch.setenv("CANOPY_TURN_ID", TURN)
    seen = []
    monkeypatch.setattr(g, "children", lambda t: seen.append(t) or {"children": []})
    assert _stop(monkeypatch, capsys) is None and seen == [TURN]


@pytest.mark.parametrize("doc", [None, {}, {"children": "nope"}])
def test_unreadable_children_fail_open(root, monkeypatch, capsys, doc):
    _in_turn(root)
    monkeypatch.setattr(g, "children", lambda t: doc)
    assert _stop(monkeypatch, capsys) is None


def test_a_crash_fails_open(root, monkeypatch, capsys):
    _in_turn(root)

    def crash(_t):
        raise RuntimeError("boom")
    monkeypatch.setattr(g, "children", crash)
    assert _stop(monkeypatch, capsys) is None


def test_garbage_stdin_fails_open(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    assert g.main() == 0 and capsys.readouterr().out == ""


def test_children_reads_the_cli_and_fails_open_on_an_old_one(monkeypatch):
    monkeypatch.setattr(g.shutil, "which", lambda _n: None)
    assert g.children(TURN) is None
    monkeypatch.setattr(g.shutil, "which", lambda _n: "/usr/bin/canopy")
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 2, stdout="", stderr="No such command")
    monkeypatch.setattr(g.subprocess, "run", run)
    assert g.children(TURN) is None
    assert calls[0][1:] == ["sessions", "children", "--turn", TURN, "--ownership", "managed",
                            "--json-output"]

    def ok(argv, **kw):
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"children": []}))
    monkeypatch.setattr(g.subprocess, "run", ok)
    assert g.children(TURN) == {"children": []}

    def slow(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw.get("timeout"))
    monkeypatch.setattr(g.subprocess, "run", slow)
    assert g.children(TURN) is None


def test_the_hook_is_registered_on_stop():
    hooks = json.loads((_ROOT / "hooks.json").read_text())["hooks"]["Stop"]
    cmds = [h["command"] for grp in hooks for h in grp["hooks"]]
    assert any("managed_children_guard.py" in c for c in cmds)
