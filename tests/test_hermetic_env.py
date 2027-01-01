"""No test sees the machine it runs on: tests/conftest.py gives every run an empty home folder and an environment
with none of the machine's own variables. Otherwise a test fails on an agent's machine alone, and every agent that
meets it runs main again to learn that the failure is old."""
from __future__ import annotations

import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import test_as_on_a_runner as runner
from tests import conftest

SECRETISH = re.compile(r"TOKEN|SECRET|PASSWORD|API_?KEY|CREDENTIAL|_PAT\b|^CANOPY_|^GH_|^GITHUB_|^AWS_|^ANTHROPIC", re.I)

# tests/conftest.py points these at nothing for every test; CANOPY_WEB_PATH and CANOPY_PLUGIN_DIR are passed through
# on purpose (a path to a checkout, not a secret).
SET_BY_CONFTEST = {"CANOPY_WEB_PATH", "CANOPY_PLUGIN_DIR", "CANOPY_SESSION_WEB", "CANOPY_DEVICE_KEY_BIN", "CANOPY_DEVICE_KEY_DIR",
                   "CANOPY_AWS_IMDS_URL", "CANOPY_TRIAL", "CANOPY_TRIAL_GH", "CANOPY_TRIAL_GOG"}


def test_home_is_a_throwaway():
    home = Path(os.environ["HOME"])
    assert home.name.startswith("canopy-test-home."), home
    assert Path.home() == home
    assert not list(home.iterdir())


def test_environment_holds_no_credentials():
    leaked = sorted(k for k in os.environ if SECRETISH.search(k) and k not in SET_BY_CONFTEST)
    assert not leaked, f"host variables reached the test environment: {leaked}"


def test_nothing_of_a_runners_turn_is_left(tmp_path):
    environ = runner.make(tmp_path / "home", {"PATH": "/usr/bin", "LANG": "C.UTF-8", "CANOPY_WEB_PATH": "/src/canopy-web"})
    assert environ["CANOPY_TURN_ID"] and environ["GIT_CONFIG_COUNT"] and environ["NODE_OPTIONS"]
    conftest.clean_environment(environ, "/empty")
    assert not environ.items() & runner.variables(tmp_path / "home").items()
    assert environ["HOME"] == "/empty" and environ["CANOPY_WEB_PATH"] == "/src/canopy-web"


def test_what_was_downloaded_is_still_found_in_the_real_home(tmp_path):
    (tmp_path / ".cache/ms-playwright").mkdir(parents=True)
    environ = {"HOME": str(tmp_path)}
    conftest.clean_environment(environ, "/empty")
    assert environ["UV_CACHE_DIR"] == f"{tmp_path}/.cache/uv"
    assert environ["PLAYWRIGHT_BROWSERS_PATH"] == f"{tmp_path}/.cache/ms-playwright"
    conftest.clean_environment(environ, "/empty again")     # a test worker starts from what its parent cleaned
    assert environ["UV_CACHE_DIR"] == f"{tmp_path}/.cache/uv" and environ["TESTS_REAL_HOME"] == str(tmp_path)


@pytest.mark.parametrize("owner_is_another", [True, False])
def test_a_checkout_of_another_account_can_be_read_by_git(monkeypatch, owner_is_another):
    if not hasattr(os, "getuid"):
        pytest.skip("no accounts of this kind here")
    me = os.getuid()
    monkeypatch.setattr(conftest.os, "getuid", lambda: me + 1 if owner_is_another else conftest.ROOT.stat().st_uid)
    environ = {"HOME": "/x"}
    conftest.clean_environment(environ, "/empty")
    assert environ.get("GIT_CONFIG_VALUE_0") == (str(conftest.ROOT) if owner_is_another else None)


@pytest.mark.parametrize("turn", ["first", "second"])
def test_what_a_test_leaves_at_home_is_gone_for_the_next(turn, tmp_path):
    assert not list(Path.home().iterdir())
    (tmp_path / "kept").write_text("not at home")
    (Path.home() / ".canopy/x").mkdir(parents=True)
    (Path.home() / "link").symlink_to(tmp_path)
    if turn == "second":
        conftest.empty(str(Path.home()))
        assert not list(Path.home().iterdir()) and (tmp_path / "kept").exists()


def test_a_failed_advisory_check_is_said_to_block_nothing():
    class Report:
        stats, said = {"failed": [SimpleNamespace(keywords={"advisory": 1}), SimpleNamespace(keywords={})]}, []

        def write_line(self, line, **_):
            self.said.append(line)

    conftest.pytest_terminal_summary(Report())
    assert len(Report.said) == 1 and "1 of these are advisory and block no merge (1 others do)" in Report.said[0]
    Report.stats["failed"].pop(0)
    conftest.pytest_terminal_summary(Report())
    assert len(Report.said) == 1
