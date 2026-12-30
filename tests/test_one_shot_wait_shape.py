"""ONE wait shape for a one-shot runner turn, agreed by every layer.

WHY THIS FILE EXISTS. In a one-shot (cloud runner) turn every long wait used to cost 2-3 refused
calls: Claude Code refuses a leading `sleep N; check` and points at Monitor / run_in_background;
one_shot_turn_guard refuses those; sleep_cap_guard refuses a foreground wait over 270 s; and a
foreground call that outlives its own Bash `timeout` is moved to the background anyway -- the state
the one-shot guard exists to prevent. The sanctioned shape is a single foreground call of at most
270 s looping a check with short sleeps inside, with `timeout` covering it. This pins that the shape
passes BOTH canopy guards, that the near-misses are refused, and that every place an agent reads
names the same shape.
"""
import importlib.util
import io
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOOKS = ROOT / "plugins/canopy/hooks"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, HOOKS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sleep_cap = _load("sleep_cap_guard")
one_shot = _load("one_shot_turn_guard")
bg_wait = _load("background_wait_guard")

ONE_SHOT_ENV = {"CANOPY_REQUESTED_BY": ""}
SHAPE = "for i in $(seq 1 8); do gh pr checks 42 && break; sleep 30; done"


def _one_shot_main(monkeypatch, capsys, tool, tool_input):
    monkeypatch.setenv("CANOPY_ONE_SHOT_TURN", "1")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"tool_name": tool, "tool_input": tool_input})))
    return one_shot.main(), capsys.readouterr().err


def test_the_sanctioned_shape_passes_both_guards(monkeypatch, capsys):
    call = {"command": SHAPE, "timeout": 270_000}
    assert sleep_cap.wait_seconds(SHAPE) == 240
    assert sleep_cap.decide("Bash", call, env=ONE_SHOT_ENV) is None
    assert _one_shot_main(monkeypatch, capsys, "Bash", call) == (0, "")


def test_the_same_loop_under_the_default_timeout_is_refused():
    # 240 s of loop under Claude Code's default 120 s timeout: it would be moved to the background.
    reason = sleep_cap.decide("Bash", {"command": SHAPE}, env=ONE_SHOT_ENV)
    assert reason and "moves it to the background" in reason and "timeout: 270000" in reason
    # ...but not in an interactive session, where the timeout simply bounds the wait
    assert sleep_cap.decide("Bash", {"command": SHAPE}, env={}) is None


@pytest.mark.parametrize("cmd,timeout", [
    ("sleep 280; gh pr view 1 --json state", 600_000),
    ("for i in $(seq 1 20); do gh pr checks 1 && break; sleep 30; done", 600_000),
    ("until gh pr view 9 --json state | grep -q MERGED; do sleep 30; done", 120_000),
])
def test_one_shot_refusals_name_the_shape(cmd, timeout):
    reason = sleep_cap.decide("Bash", {"command": cmd, "timeout": timeout}, env=ONE_SHOT_ENV)
    assert reason and sleep_cap.ONE_SHOT_POLL in reason
    assert "run_in_background: true" not in reason     # never sends a one-shot turn to background


@pytest.mark.parametrize("tool,tool_input", [
    ("Monitor", {"command": "until gh pr view 1; do sleep 2; done"}),
    ("Bash", {"command": "gh pr checks 1 --watch", "run_in_background": True}),
    ("ScheduleWakeup", {"delaySeconds": 300}),
])
def test_one_shot_guard_refusals_name_the_shape(monkeypatch, capsys, tool, tool_input):
    code, err = _one_shot_main(monkeypatch, capsys, tool, tool_input)
    assert code == 2 and one_shot.ONE_SHOT_POLL in err


def test_short_waits_inside_the_timeout_still_pass():
    assert sleep_cap.decide("Bash", {"command": "sleep 20; gh pr view 1"}, env=ONE_SHOT_ENV) is None
    assert sleep_cap.decide("Bash", {"command": "uv run pytest -q", "timeout": 600_000},
                            env=ONE_SHOT_ENV) is None   # long work is not a wait


def test_every_layer_names_the_same_shape():
    assert sleep_cap.ONE_SHOT_POLL == one_shot.ONE_SHOT_POLL
    loop = re.compile(r"for i in \$\(seq 1 8\); do .+? && break; sleep 30; done")
    turn = (ROOT / "plugins/canopy/agent-core/turn.md").read_text()
    for text in (sleep_cap.ONE_SHOT_POLL, bg_wait.WAIT, turn):
        assert loop.search(text), text[:200]
        assert "270000" in text
    assert "sleep 240;" not in bg_wait.WAIT             # a leading sleep: Claude Code refuses it
    assert "stop: true" in turn                          # cancel a wakeup whose job is done


def test_canopy_wait_is_the_first_recipe_everywhere_and_passes_the_guards(monkeypatch, capsys):
    call = {"command": "canopy wait pr 42 --repo o/r", "timeout": 270_000}
    assert sleep_cap.decide("Bash", call, env=ONE_SHOT_ENV) is None
    assert sleep_cap.decide("Bash", call, env={}) is None
    assert _one_shot_main(monkeypatch, capsys, "Bash", call) == (0, "")
    # Under the default 120 s timeout a one-shot turn would lose it to the background.
    reason = sleep_cap.decide("Bash", {"command": call["command"]}, env=ONE_SHOT_ENV)
    assert reason and "timeout: 270000" in reason
    assert sleep_cap.decide("Bash", {"command": "canopy wait pr 42 --seconds 60"}, env=ONE_SHOT_ENV) is None

    laptop = sleep_cap.decide("Bash", {"command": "sleep 500", "timeout": 600_000}, env={})
    shipping = (ROOT / "plugins/canopy/agent-core/shipping.md").read_text()
    step1 = shipping[shipping.index("## Step 1 "):]
    for text in (sleep_cap.ONE_SHOT_POLL, laptop, step1):
        first = text.index("canopy wait pr")
        assert all(first < text.find(other) for other in ("run_in_background", "for i in $(seq")
                   if other in text)


def test_the_guard_counts_the_wait_the_cli_makes():
    from orchestrator import wait_cli
    assert sleep_cap.wait_seconds("canopy wait pr 1") == wait_cli.DEFAULT_WAIT
    assert wait_cli.MAX_WAIT == sleep_cap.DEFAULT_CAP_S == sleep_cap._CANOPY_WAIT_MAX_S


def test_shipping_carries_the_public_repo_hygiene_rule():
    """Every agent reads shipping.md, so the public-repo rule reaches the fleet, not just canopy."""
    shipping = (ROOT / "plugins/canopy/agent-core/shipping.md").read_text()
    assert "## Public repos — what never goes in commits, PR titles or PR bodies" in shipping
    for needle in ("customer, partner, funder or person names", "No PII, and no secrets", "edit history"):
        assert needle in shipping


def test_every_layer_names_the_wait_that_ends_the_turn():
    """A merge queue or a deploy can take an hour. Nobody has to hold a turn open for it."""
    open_pr = _load("open_pr_guard")
    turn = (ROOT / "plugins/canopy/agent-core/turn.md").read_text()
    shipping = (ROOT / "plugins/canopy/agent-core/shipping.md").read_text()
    step1 = shipping[shipping.index("## Step 1 "):shipping.index("## Step 2")]
    for text in (one_shot.ONE_SHOT_POLL, turn):
        assert "canopy wait time <minutes>" in text
    for text in (one_shot.ONE_SHOT_POLL, open_pr.REASON, turn, step1):
        assert "--merged --wake" in text, text[:200]
    assert "canopy wait deploy <n> --repo <owner>/<repo> --wake" in step1
