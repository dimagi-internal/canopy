"""cut_tests: a Bash call with a test run in it was cut at its time limit; the agent is told the command that is not."""
import importlib.util
import io
import json
import sys
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1] / "plugins/canopy/hooks"
#: As Claude Code 2.1.358 reports it: an error result, so PostToolUseFailure.
CUT = "Exit code 143\nCommand timed out after 4m 28s\n"


@pytest.fixture
def guard(monkeypatch):
    monkeypatch.syspath_prepend(str(HOOKS))
    spec = importlib.util.spec_from_file_location("credential_guard_for_cuts", HOOKS / "credential_guard.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def told(guard, monkeypatch, capsys):
    def tell(command, error=CUT, tool="Bash", **data):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({
            "hook_event_name": "PostToolUseFailure", "tool_name": tool, "tool_input": {"command": command}, "cwd": "/r", "error": error, **data})))
        assert guard.main([]) == 0
        out = capsys.readouterr().out
        return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""
    return tell


@pytest.mark.parametrize("command, then", [
    ("uv run --extra dev pytest -q 2>&1 | tail -20", "cd /r && canopy long -- uv run --extra dev pytest -q"),
    ("cd /x/web && timeout 250 uv run pytest -q -n 4", "cd /x/web && canopy long -- uv run pytest -q -n 4"),
    ("S=/s; cd $S/cw; python -m pytest -m 'not slow' > $S/log; tail $S/log", "cd /s/cw && canopy long -- python -m pytest -m 'not slow'"),
    ("(cd front; npx vitest run --silent); git status", "cd /r/front && canopy long -- npx vitest run --silent"),
    ("(cd front; ls); npm test", "cd /r && canopy long -- npm test"),
    ("CI=1 npm run test:unit -- --run", "cd /r && canopy long -- CI=1 npm run test:unit -- --run"),
    ("python3 - <<'E'\nprint('it')\nE\nuv run python scripts/guards.py --part 1/2", "cd /r && canopy long -- uv run python scripts/guards.py --part 1/2"),
    ("# don't\ntime make test", "cd /r && canopy long -- make test"),
    ("./scripts/test-docs.sh", "cd /r && canopy long -- ./scripts/test-docs.sh"),
    ("python manage.py test shop 2>&1 | tail", "cd /r && canopy long -- python manage.py test shop"),
    ("poetry run pytest -q", "cd /r && canopy long -- poetry run pytest -q"),
    ("bash -c 'cd web && npm test'", "cd /r && canopy long -- bash -c 'cd web && npm test'"),
    ("make -C web -j 4 test", "cd /r && canopy long -- make -C web -j 4 test"),
    ("npm run -w web test", "cd /r && canopy long -- npm run -w web test"),
    ("python -m unittest", "cd /r && canopy long -- python -m unittest"),
    ("uv run --extra dev --with a --with b --group c pytest -q", "cd /r && canopy long -- uv run --extra dev --with a --with b --group c pytest -q"),
    ("env -u HOME CI=1 pytest", "cd /r && canopy long -- env -u HOME CI=1 pytest"),
    ("pytest tests/test_a*.py", "cd /r && canopy long -- pytest tests/test_a*.py"),
])
def test_the_exact_command_is_named(told, command, then):
    assert f"`{then}`" in told(command)


@pytest.mark.parametrize("command", ["for p in 1 2; do pytest $p; done", "T(){ pytest \"$@\"; }; T a", "cd $(mktemp -d); pytest",
                                     "export DB=1; python -m pytest -q", "pytest {a,b}/tests", "DB=$(mktemp) pytest", "cat f | pytest -", "cat f |& (pytest -)",
                                     "pytest - <<E\na\nE", "pytest -k \"$(cat f)\"", "source .venv/bin/activate && pytest", "pushd web; npm test"])
def test_where_the_command_cannot_be_read_it_says_how(told, command):
    assert "`canopy long -- <the test command>`" in told(command)


def test_what_a_statement_before_it_read_is_no_matter(told):
    for before in ("echo $(date); ", "cat f | tail\n", "X=$(cat f | tail) && ", "a || "):
        assert "`cd /r && canopy long -- pytest -q`" in told(before + "pytest -q")


def test_a_plain_run_next_to_a_long_one_is_named(told):
    for command in ("canopy long -- pytest; npm test", "npm test; bash -c 'canopy long -- pytest'"):
        said = told(command)
        assert "`cd /r && canopy long -- npm test`" in said and "What `canopy long` started goes on" in said and "only the wait" not in said


def test_a_cut_wait_on_a_long_run_is_no_loss(told):
    for command in ("cd x && canopy long -- pytest -q", "canopy long --ask 0123456789"):
        assert "only the wait was cut" in told(command)


@pytest.mark.parametrize("command", [
    "git push", "sleep 300", "grep -rn pytest .", "git commit -m 'pytest; npm test'", "cat > t.sh <<'E'\npytest\nE",
    "uv run ruff check tests/test_a.py", "npm ls vitest", "npm ci", "make -C test build", "uv run --with pytest python x.py",
    "python manage.py migrate", "bash -c 'git commit -m pytest'", "poetry install", "pytest --collect-only -q", "canopy wait pr 3",
])
def test_a_cut_call_without_a_test_run_hears_nothing(told, command):
    assert told(command) == ""


def test_only_a_cut_call(told):
    assert told("pytest", "Exit code 1\n1 failed") == ""
    assert told("pytest", "Exit code 1\nE  Command timed out after 4m") == ""
    assert told("pytest", tool="PowerShell") == ""
    assert told("cat log", None, hook_event_name="PostToolUse", tool_response={"stdout": "Command timed out after 4m"}) == ""


def test_what_a_long_run_prints_is_not_the_agents_login(guard):
    failed = {"hook_event_name": "PostToolUseFailure", "tool_name": "Bash", "error": "Exit code 1\nError: 401 Unauthorized: token expired"}
    line = "cd x && canopy long --seconds 200 -- {}"
    assert guard.credential_failure({**failed, "tool_input": {"command": "canopy agent tasks"}})
    assert guard.credential_failure({**failed, "tool_input": {"command": line.format("canopy agent tasks")}})
    assert not guard.credential_failure({**failed, "tool_input": {"command": line.format("uv run pytest -q")}})


def test_it_is_loaded_only_when_needed(told):
    sys.modules.pop("cut_tests", None)
    told("pytest", "Exit code 1\n1 failed")
    assert "cut_tests" not in sys.modules
