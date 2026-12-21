"""A stale browser cache must not kill a walkthrough render: when the runtime's Playwright
wants a build the machine never downloaded, the launch installs it once and retries."""
from __future__ import annotations

import pytest

from scripts.walkthrough._lib import browser_launch as bl


class _BrowserType:
    name = "chromium"

    def __init__(self, errors):
        self.errors, self.calls = list(errors), []

    def launch(self, **kwargs):
        self.calls.append(kwargs)
        if self.errors:
            raise RuntimeError(self.errors.pop(0))
        return "browser"


def test_a_missing_build_is_installed_once_then_launched_with_the_same_args(monkeypatch):
    installs = []
    monkeypatch.setattr(bl, "install_browser", lambda name, tag: installs.append(name) or True)
    bt = _BrowserType([f"BrowserType.launch: {bl.MISSING_BROWSER} at /x/chrome-headless-shell"])
    assert bl.launch(bt, headless=True, args=["--use-angle=swiftshader"]) == "browser"
    assert installs == ["chromium"]
    assert bt.calls == [{"headless": True, "args": ["--use-angle=swiftshader"]}] * 2


def test_other_launch_errors_are_raised_without_an_install(monkeypatch):
    monkeypatch.setattr(bl, "install_browser", lambda name, tag: pytest.fail("must not install"))
    with pytest.raises(RuntimeError, match="missing dependencies"):
        bl.launch(_BrowserType(["Host system is missing dependencies"]))


def test_a_failed_install_surfaces_the_original_error(monkeypatch):
    monkeypatch.setattr(bl, "install_browser", lambda name, tag: False)
    bt = _BrowserType([f"{bl.MISSING_BROWSER} at /x"])
    with pytest.raises(RuntimeError, match="Executable doesn't exist"):
        bl.launch(bt)
    assert len(bt.calls) == 1
