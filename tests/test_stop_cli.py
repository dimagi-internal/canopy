"""`canopy stop`: a session's leftovers are stopped by name, and nothing else on the machine is."""
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from click.testing import CliRunner

from orchestrator import stop_cli
from orchestrator.cli import main

pytestmark = pytest.mark.skipif(not Path("/proc/self/environ").exists(), reason="Linux only")
BASELINE = Path(__file__).parents[1] / "plugins/canopy/agent-core/gating-baseline.json"


@pytest.fixture
def start():
    """Start a sleeper in session `sid`, with `word` on its command line."""
    running = []

    def go(sid, word, code="import time; time.sleep(60)"):
        p = subprocess.Popen([sys.executable, "-c", f"print(1, flush=True); {code}", word], stdout=subprocess.PIPE,
                             env={**os.environ, "CLAUDE_CODE_SESSION_ID": sid, "API_KEY": "sk-secret"})
        p.stdout.readline()
        running.append(p)
        return p

    yield go
    for p in running:
        p.kill()
        p.wait()


def _run(sid, *args):
    return CliRunner().invoke(main, ["stop", *args], env={"CLAUDE_CODE_SESSION_ID": sid})


def test_it_stops_this_sessions_and_leaves_every_other(start):
    mine, other = str(uuid.uuid4()), str(uuid.uuid4())
    word = f"leftover-{uuid.uuid4().hex[:8]}"
    a, b, theirs, unnamed = start(mine, word), start(mine, word), start(other, word), start(mine, "something-else")
    r = _run(mine, word)
    assert r.exit_code == 0, r.output
    assert a.wait(5) and b.wait(5)
    assert theirs.poll() is None and unnamed.poll() is None
    assert str(a.pid) in r.output and str(theirs.pid) not in r.output
    assert "sk-secret" not in r.output and word not in r.output


def test_list_stops_nothing_and_no_match_is_no_error(start):
    sid, word = str(uuid.uuid4()), f"leftover-{uuid.uuid4().hex[:8]}"
    p = start(sid, word)
    assert str(p.pid) in _run(sid, word, "--list").output
    assert p.poll() is None
    r = _run(sid, "no-such-thing")
    assert r.exit_code == 0 and "nothing this session started" in r.output


def test_one_that_ignores_the_polite_signal_is_killed(start, monkeypatch):
    monkeypatch.setattr(stop_cli, "GRACE_S", 0.3)
    sid, word = str(uuid.uuid4()), f"leftover-{uuid.uuid4().hex[:8]}"
    p = start(sid, word, "import signal, time; signal.signal(15, signal.SIG_IGN); print(2, flush=True); time.sleep(60)")
    p.stdout.readline()
    assert stop_cli.stop(stop_cli.started_here(sid, word), grace=0.3) == []
    assert p.wait(5) == -9


def test_the_caller_and_what_is_above_it_are_never_matched(monkeypatch):
    """The word is on the calling shell's own command line, which is what makes `pkill -f` kill it."""
    sid, word = str(uuid.uuid4()), f"leftover-{uuid.uuid4().hex[:8]}"
    code = f"from orchestrator.stop_cli import started_here; print(started_here({sid!r}, {word!r}))"
    r = subprocess.run(["bash", "-c", f"{sys.executable} -c \"$CODE\"; echo alive # {word}"], text=True,
                       capture_output=True, timeout=60, env={**os.environ, "CLAUDE_CODE_SESSION_ID": sid, "CODE": code})
    assert r.stdout.split() == ["[]", "alive"], r.stderr


def test_outside_a_session_it_refuses():
    r = CliRunner().invoke(main, ["stop", "chrome"], env={"CLAUDE_CODE_SESSION_ID": ""})
    assert r.exit_code == 1 and "not in a Claude Code session" in r.output


def test_the_rails_that_refuse_the_hand_made_ways_name_it():
    messages = [r.get("message", "") for r in json.loads(BASELINE.read_text())["always"]]
    for start_of in ("BLOCKED: `pkill -f <pattern>`", "BLOCKED: this lists other processes'"):
        hit = [m for m in messages if m.startswith(start_of)]
        assert hit and all("canopy stop <name>" in m for m in hit)
