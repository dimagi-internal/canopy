"""The fleet rail on running a browser binary by hand for a picture (gating-baseline `always`).

`canopy screenshot` has done this since #1451, and agents that had not read the line naming it still
looked for a browser on the machine. The rail names it at that moment. It must pass everything that
only searches for the flag, and every Playwright run: those are tests.
"""
import importlib.machinery
import importlib.util
import json
from pathlib import Path

import pytest

PLUGIN = Path(__file__).parent.parent / "plugins" / "canopy"


@pytest.fixture
def call(monkeypatch, tmp_path):
    monkeypatch.setenv("CANOPY_PLUGIN_DIR", str(PLUGIN))
    loader = importlib.machinery.SourceFileLoader(
        "gating_guard_browser", str(PLUGIN / "agent-core" / "gating_guard.py"))
    guard = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(guard)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "gating.json").write_text(
        json.dumps({"slug": "eva", "channels": [], "deny": [], "approve": []}))
    return lambda cmd: guard.run(str(tmp_path), {"tool_name": "Bash", "tool_input": {"command": cmd}})


@pytest.mark.parametrize("cmd", [
    # The three starts of the session the rail was written from.
    "timeout 40 $B --no-sandbox --allow-file-access-from-files --window-size=1080,1500 --screenshot=$SP/a.png file://$SP/i.html",
    "B=$(find ~/.cache/ms-playwright -name '*shell*' | head -1); echo $B\ntimeout 50 $B --no-sandbox --screenshot=a.png x.html",
    "timeout 50 ~/.cache/ms-playwright/chromium-1208/chrome-linux64/chrome --headless --no-sandbox --screenshot=a.png file:///i.html",
    "google-chrome --headless=new --screenshot https://example.com",
    "cd /tmp && chromium --screenshot=a.png --headless https://example.com",
])
def test_a_browser_run_by_hand_is_sent_to_the_command(call, cmd):
    code, out, err = call(cmd)
    assert code == 2 and "canopy screenshot" in out + err, cmd


@pytest.mark.parametrize("cmd", [
    "canopy screenshot https://example.com a.png --phone",
    "grep -rn -- '--screenshot' docs --include=*.md",
    "rg -n -- '--headless.*--screenshot' .",
    "git log -S'--screenshot --headless' --oneline",
    "echo 'chrome --headless --screenshot=a.png'",
    "npx playwright test --headed --screenshot on",
    "python shoot.py --screenshot a.png",
    "chromium --headless --dump-dom https://example.com",
    "cat > notes.md <<'E'\nchrome --headless --screenshot=a.png\nE",
])
def test_searches_scripts_and_the_command_itself_pass(call, cmd):
    assert call(cmd) == (0, "", ""), cmd
