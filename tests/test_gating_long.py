"""The rails judge what `canopy long` runs as if it stood alone: it is no way round one."""
import importlib.util
import json
from pathlib import Path

import pytest

from tests.test_gating_push_after_failed_tests import Shell, shell  # noqa: F401

GUARD = Path(__file__).parent.parent / "plugins/canopy/agent-core/gating_guard.py"
_spec = importlib.util.spec_from_file_location("gating_guard_long", GUARD)
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)
CFG = {"deny": [{"tool": "Bash", "pattern": r"(?:^|[\n;&|(])\s*send-mail\b", "message": "no raw mail"}],
       "approve": [{"tool": "Bash", "pattern": r"(?:^|[\n;&|(])\s*ask-first\b"}]}


def judge(command):
    return guard._evaluate(CFG, None, {"tool_name": "Bash", "cwd": "/tmp", "permission_mode": "bypassPermissions",
                                       "tool_input": {"command": command}}, "ada", "Ada")


@pytest.mark.parametrize("how", ["canopy long -- {}", "canopy long {}", "canopy long --limit 90 -- {}", "canopy long --seconds=9 --limit 3 -- {}",
                                 "cd x && /opt/bin/canopy long -- {} | tail -3", "(canopy long -- {})",
                                 "canopy long \\\n -- {}", "canopy long --limit '9' -- {}", '"canopy" long -- {}', 'bash -c "canopy long -- {}"',
                                 'eval "canopy long -- {}"', "c=canopy; $c long -- {}", "uv run canopy long -- {}", "timeout 9 canopy 'long' {}",
                                 "canopy long -- canopy long -- {}"])
@pytest.mark.parametrize("what", ["send-mail a", "rm -rf /etc"])
def test_what_is_refused_alone_is_refused_inside(how, what):
    assert judge(what)[0] == 2
    assert judge(how.format(what))[0] == 2


def test_inside_a_shell_too():
    assert judge("canopy long -- bash -c 'true; rm -rf /etc'")[0] == 2


def test_what_needs_a_yes_needs_it_inside():
    assert json.loads(judge("canopy long -- ask-first x")[1])["hookSpecificOutput"]["permissionDecision"] == "ask"


@pytest.mark.parametrize("command", ["canopy long -- uv run pytest -q", "cd /x && canopy long -- npm test && git status", "canopy long --ask 0123456789",
                                     "echo 'canopy long -- send-mail a'", "echo canopy long -- send-mail a", "git commit -m 'canopy long -- rm -rf /etc'", "canopy long --stop 0123456789"])
def test_a_suite_runs_as_written(command):
    assert judge(command) == (0, "", "")


@pytest.mark.parametrize("call", ["--limit 9 -- uv run pytest -q", "--ask 0123456789", "--ask=0123456789", "-- bash -c 'pytest -q'",
                                  "-- A=1 pytest -q", "-- ./check-it", "./check-it", "./check-it --stop", "./check-it --help", "--stop", "--stop 0123456789",
                                  "-- pytest --stop"])
@pytest.mark.parametrize("exit_code, pushed", [(0, True), (1, False), (2, False), (3, False), (4, False)])
def test_a_push_after_a_long_run_that_did_not_pass_stops(shell, call, exit_code, pushed):  # noqa: F811
    shell.program("bin/canopy", f"#!/bin/bash\nexit {exit_code}\n")
    _, sent = shell.run(f"canopy long {call}; git push -u origin b")
    assert bool(sent) is pushed


def test_another_canopy_command_stops_no_push(shell):  # noqa: F811
    shell.program("bin/canopy", "#!/bin/bash\nexit 4\n")
    for call in ("canopy long --help", "canopy wait pr 3", "canopy agent tasks long"):
        assert shell.run(f"{call}; git push -u origin b")[1]


def test_a_long_run_that_passes_does_not_clear_another_failure(shell):  # noqa: F811
    shell.program("bin/canopy", "#!/bin/bash\nexit 0\n")
    assert not shell.run("pytest exit1.py; canopy long -- ./check-it; git push -u origin b")[1]
