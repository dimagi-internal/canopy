"""A test run that failed stops a later `git push` or `gh pr create` in the same command, and nothing else
(agent-core/gating_guard.py `with_tests_noted`). Every test here runs bash, with stand-ins for the programs."""
import importlib.util
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

GUARD = Path(__file__).parent.parent / "plugins" / "canopy" / "agent-core" / "gating_guard.py"
_spec = importlib.util.spec_from_file_location("gating_guard_push_after_tests", GUARD)
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)

#: Exits with the number after "exit" in its arguments (`pytest exit1.py`), else 0.
RUNNER = """#!/bin/bash
echo "$(basename "$0") $* [$MARK]"; echo "to stderr" >&2
all="$*"; case "$all" in *exit*) n="${all##*exit}"; exit "${n%%[!0-9]*}";; esac
"""
#: Notes what it was asked, one line a call. `config` and `branch` answer as a `--depth` clone on branch b does.
SENDS = """#!/bin/bash
case "$1" in config) echo +refs/heads/main:refs/remotes/origin/main; exit;; branch) echo b; exit;; for-each-ref) exit;; esac
echo "$(basename "$0") $*" >> "$SENT"; [ "$1" != fail ]
"""
TIMEOUT = '#!/bin/bash\nwhile [ "${1#-}" != "$1" ]; do shift; done; shift; exec "$@"\n'


class Shell:
    def __init__(self, tmp):
        self.tmp, self.bin = tmp, tmp / "bin"
        for name, text in [*((n, RUNNER) for n in ("pytest", "uv", "uvx", "python", "python3", "npm", "npx", "coverage", "nice")),
                           ("git", SENDS), ("gh", SENDS), ("timeout", TIMEOUT)]:
            self.program(f"bin/{name}", text)

    def program(self, name, text=RUNNER):
        path = self.tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        path.chmod(0o755)

    def judged(self, command, mode="bypassPermissions", cfg=None):
        """The command as the hook leaves it."""
        code, out, err = guard._evaluate(cfg or {}, None, {
            "tool_name": "Bash", "cwd": str(self.tmp), "permission_mode": mode,
            "tool_input": {"command": command, "timeout": 5000}}, "ada", "Ada")
        assert (code, err) == (0, ""), err
        said = json.loads(out)["hookSpecificOutput"] if out else {}
        assert said.get("updatedInput", {}).get("timeout", 5000) == 5000
        return said.get("updatedInput", {}).get("command", command)

    def bash(self, command, *options):
        sent = self.tmp / "sent"
        sent.write_text("")
        env = {k: v for k, v in os.environ.items() if k not in ("MARK", "CANOPY_PUSH_ANYWAY", "BASH_ENV")}
        r = subprocess.run(["bash", *options, "-c", command], cwd=self.tmp, capture_output=True, text=True, timeout=30,
                           env={**env, "PATH": f"{self.bin}:/usr/bin:/bin", "SENT": str(sent)})
        return r, sent.read_text().splitlines()

    def run(self, command, *options, **kw):
        return self.bash(self.judged(command, **kw), *options)


@pytest.fixture
def shell(tmp_path, monkeypatch):
    (tmp_path / "t mp").mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path / "t mp"))
    return Shell(tmp_path)


SEND = "git commit -qm x; git push -u origin b; gh pr create --fill --head b"


# ── what it is for ──

@pytest.mark.parametrize("tests", [
    "pytest exit1.py",
    "pytest exit1.py | tail -5",                     # the pipe hides the exit code
    "pytest exit1.py 2>&1 | tail -5; echo done",
    "pytest exit5.py",                               # nothing collected
    "uv run --extra browser pytest -q exit1.py",
    "uv run -m pytest exit1.py",
    "uvx --with pyyaml pytest exit1.py",
    "python -m pytest exit1.py",
    "python3 -X dev -m pytest exit1.py",
    ".venv/bin/pytest exit1.py",
    "./.venv/bin/python -m pytest exit1.py",
    "npm test -- exit1",
    "npm --prefix web run test:unit -- exit1",
    "npx --yes vitest run exit1",
    "timeout 60 pytest exit1.py",
    "timeout -k 5 60 uv run pytest exit124.py | tail -3",
    "env -u MARK MARK=2 npm test -- exit1",
    "MARK=1 pytest exit1.py",
    "time pytest exit1.py",
    "(cd . && pytest exit1.py)",
    "{ pytest exit1.py; } 2>&1 | tail -3",
    "OUT=$(pytest exit1.py 2>&1); echo \"$OUT\" | tail -1",
    "for f in a exit1; do pytest $f; done",
    "pytest exit1.py || true",
    "set -u; pytest exit1.py",
    "set -o noclobber; pytest exit1.py; pytest exit1.py",
    "IFS=,; pytest exit1.py",
    "nice pytest exit1.py",
    "nice -n 5 uv run pytest exit1.py",
    "uvx pytest@latest exit1.py",
    "uvx --from pkg pytest exit1.py",
    "npx vitest@3 run exit1",
    "uv --quiet run pytest exit1.py",
    "uv --directory api run pytest exit1.py",
    "coverage run -m pytest exit1.py",
    "coverage run --source src -m pytest exit1.py | tail -3",
    "uv run coverage run -m pytest exit1.py",
    "python3 -m coverage run -m unittest exit1",
    "python3 -m unittest exit1",
])
def test_nothing_is_sent_after_a_failed_run_and_the_rest_runs(shell, tests):
    shell.program(".venv/bin/pytest")
    shell.program(".venv/bin/python")
    r, sent = shell.run(f"{tests}\n{SEND}")
    assert sent == ["git commit -qm x"]
    assert r.returncode == 1


def test_a_missing_test_program_is_no_passing_run(shell):
    (shell.bin / "pytest").unlink()
    r, sent = shell.run("PATH=$PWD/bin; pytest -q; git push")
    assert sent == [] and "command not found" in r.stderr and "exit 127" in r.stderr


@pytest.mark.parametrize("program", ["./.venv/bin/pytest", ".venv/bin/pytest", "~/v/bin/pytest", "$HOME/v/bin/pytest", "${HOME}/v/bin/python"])
def test_a_missing_path_is_no_passing_run(shell, monkeypatch, program):
    monkeypatch.setenv("HOME", str(shell.tmp))
    tests = f"{program} -m pytest" if program.endswith("python") else program
    r, sent = shell.run(f"{tests} -q 2>&1 | tail -3; git push")
    assert sent == [] and "exit 127" in r.stderr


# ── tests that never ran ──

@pytest.mark.parametrize("tests", [
    "cd /nonexistent && pytest x | tail -5",
    "cd /nonexistent && pytest x 2>&1 | tail -5",
    "source nov/bin/activate && pytest x",
    ". nov/bin/activate 2>/dev/null && python -m pytest 'a b'",
    "echo hi; cd \"$PWD/none\" && export A=1 && npm test",
    "export A=$(echo 1) && cd none && \\\n  MARK=1 timeout 60 pytest x",
    "(cd none && pytest)",
    "D=${D:-none}; X=$(echo a)\n{ cd $D && pytest; } | tail -1",
    "git commit -m 'if (this) {works}'; cd none && pytest || true",
    "cd none && npm test; pytest",                                  # another kind passes
])
def test_nothing_is_sent_when_a_plain_chain_never_reached_the_tests(shell, tests):
    r, sent = shell.run(f"{tests}\n{SEND}")
    assert sent[-1] == "git commit -qm x" and r.returncode == 1 and "did not run" in r.stderr


@pytest.mark.parametrize("tests", [
    "cd . && pytest a.py | tail -5",
    "(cd . && npm test)",
    "cd none && pytest; pytest a.py",                               # tried again another way
    "cd . && pytest --version",                                     # no test run at all
    "cd none && pytest --collect-only -q",
    "if [ -d none ]; then cd none && pytest; fi",
    "if [ -d none ]; then\n  cd none && pytest\nfi",
    "case x in y) cd none && pytest;; esac",
    "for d in $NONE; do cd $d && pytest; done",
    "[ -d none ] && cd none && pytest",
    "[ -d none ] &&\n  cd none && pytest",
    "[ -d none ] \\\n  && cd none && pytest",
    "[ -d none ] && { echo x; cd none && pytest; }",
    "[ -d none ] && (cd none && pytest)",
    "t() {\n  cd none && pytest\n}",
    "[ -f x ] && pytest",
    "true || pytest",
    "cat > note <<'EOF'\ncd none && pytest\nEOF\ntrue || pytest",
])
def test_tests_left_out_on_purpose_stop_nothing(shell, tests):
    assert shell.run(f"{tests}\n{SEND}")[1][-3:] == ["git commit -qm x", "git push -u origin b", "gh pr create --fill --head b"]


def test_a_push_before_the_tests_goes(shell):
    assert shell.run("git push; cd none && pytest; git push x")[1] == ["git push", "git push x"]


def test_a_person_s_own_function_or_alias_is_not_waited_for(shell):
    command = shell.judged("cd . && pytest; git push")
    for own in ("pytest() { :; }", "shopt -s expand_aliases\nalias pytest=true"):
        assert shell.bash(f"{own}\n{command}")[1] == ["git push"]


def test_the_refusal_says_what_failed_and_how_to_go_on(shell):
    r, _ = shell.run("pytest -q exit3.py >/dev/null 2>&1; git push 2>&1 | tail -1")
    assert "BLOCKED" in r.stdout and "`pytest -q exit3.py`" in r.stdout and "exit 3" in r.stdout
    assert "CANOPY_PUSH_ANYWAY=1" in r.stdout


@pytest.mark.parametrize("push", ["git -C . -c a=b push", "timeout 60 git push", "env A=1 git push", "gh -R o/r pr create --fill",
                                  "gh pr new --fill --head b", "if git push; then echo y; fi", "(git push)", "/usr/bin/env git push"])
def test_each_spelling_of_a_push_is_stopped(shell, push):
    assert shell.run(f"pytest exit1; {push}")[1] == []


# ── what goes on ──

@pytest.mark.parametrize("command", [
    f"pytest a.py; {SEND}",
    f"pytest a.py | tail -5; {SEND}",
    f"pytest exit1.py; git checkout f; pytest exit1.py; git stash pop; pytest a.py; {SEND}",   # meant to fail, then passes
    f"npm test -- exit1; npx vitest run; {SEND}",
    f"pytest exit1.py; export CANOPY_PUSH_ANYWAY=1; {SEND}",
])
def test_all_is_sent(shell, command):
    assert shell.run(command)[1][-3:] == ["git commit -qm x", "git push -u origin b", "gh pr create --fill --head b"]


@pytest.mark.parametrize("push", ["CANOPY_PUSH_ANYWAY=1 git push", "CANOPY_PUSH_ANYWAY=1 timeout 60 git push",
                                  "env CANOPY_PUSH_ANYWAY=1 git push"])
def test_the_way_to_go_on_deliberately_is_for_that_push_alone(shell, push):
    assert shell.run(f"pytest exit1; {push}; git push")[1] == ["git push"]


@pytest.mark.parametrize("between", ["npm test", "pytest --version", "pytest --collect-only -q", "uv run --with pytest python x.py",
                                     "uv pip install pytest"])
def test_what_is_not_a_passing_run_of_those_tests_clears_nothing(shell, between):
    assert shell.run(f"pytest exit1; uv run pytest exit1; {between}; git push")[1] == []


@pytest.mark.parametrize("other", ["uv pip install pytest exit1", "uv run ruff check exit1", "uv run --with pytest python exit1.py",
                                   "python exit1.py", "npm run build exit1", "npm install exit1", "pytest --help exit1"])
def test_another_command_of_the_same_program_that_fails_stops_nothing(shell, other):
    whole = f"{'uv run pytest; python -m pytest; npm test; pytest'}; {other}; git push"
    assert shell.judged(whole) != whole
    assert shell.run(whole)[1] == ["git push"]


@pytest.mark.parametrize("call", ["git status", "git stash push -m x", "git -c a=push log push", "git push --dry-run", "git push origin --delete old",
                                  "gh pr list", "gh pr view create", "gh pr create --help", "gh issue create --title push"])
def test_other_git_and_gh_calls_run_after_a_failed_run(shell, call):
    assert shell.run(f"pytest exit1; {call}; git push")[1] == [call]


@pytest.mark.parametrize("command", [
    "pytest a.py; git push; echo \"$?\"",
    "pytest exit3.py; echo \"$?\"; pytest; false; git push x",
    "pytest exit3.py && git push; echo \"$?\"",
    "pytest exit3.py || echo no; pytest && git push",
    "pytest exit3.py | cat; echo \"${PIPESTATUS[0]}\"; pytest; git push",
    "set -o pipefail; pytest exit3.py | cat; echo $?; pytest; git push",
    "set -e; pytest exit3.py; echo never; git push",
    "set -euo pipefail; pytest exit3.py | tail -1; echo never; git push",
    "set -e; pytest exit3.py || echo went on; pytest; git push; git fail; echo never",
    "trap 'echo err $?' ERR; pytest exit3.py; pytest; git push",
    "trap 'echo bye' EXIT; pytest; git push",
    "MARK='a b' pytest 'x  y' \"q'q\" ''; echo \"[$MARK]\"; git push",
    "printf 'a\\nb\\n' | while read -r f; do pytest $f; done; git push",
    "timeout 60 pytest exit124; pytest; git push",
    "timeout; env >/dev/null; pytest; timeout 5 pytest; env A=1 pytest; git; git push",
    "if ! pytest exit1; then echo red; exit 4; fi; git push",
    "cat <<'EOF'\npytest exit1; git push\nEOF\npytest; git push",
    "readonly k=1 p=2 a=3 f=4 rc=5 line=6 failed=7 anyway=8; pytest exit3.py; pytest; git push; echo $k$p$a$f$rc",
])
def test_exit_codes_output_and_flow_are_as_written(shell, command):
    changed = shell.judged(command)
    assert changed != command
    (was, sent_was), (now, sent) = shell.bash(command), shell.bash(changed)
    assert (now.returncode, now.stdout, sent) == (was.returncode, was.stdout, sent_was)
    assert now.stderr == was.stderr


def test_a_person_s_own_functions_and_aliases_stay(shell):
    command = shell.judged("pytest exit1; git status; git push")
    own = "shopt -s expand_aliases\nalias pytest='pytest -q'\nalias git='git --no-pager'\n"
    r, sent = shell.bash(f"{own}{command}")
    assert "pytest -q exit1" in r.stdout and sent == ["git --no-pager status"]
    command = shell.judged("pytest exit1; git status; git push")
    r, sent = shell.bash(f"pytest() {{ echo mine; false; }}\n{command}")
    assert "mine" in r.stdout and sent == ["git status", "git push"]


# ── it stands aside ──

@pytest.mark.parametrize("command", [
    "pytest a.py",
    "git push",
    "git push; pytest a.py",
    "git commit -m 'pytest passed; git push'; git push",
    "pytest; echo 'git push'",
    "pytest; cat <<'EOF'\ngit push\nEOF",
    "grep pytest x; git push",
    "uv run --with pytest python x.py; git push",
    "npm run build; git push",
    "bash -c 'pytest'; git push",                           # a function is out of its reach
    "$PY -m pytest; git push",
    "npm test & PID=$!; sleep 1; kill $PID; git push",       # `$!` would be the function's shell
    "command -v pytest || pip install pytest; pytest; git push",
    "pytest; git push; sleep 300",                           # sleep_cap_guard.py changes that one
    "pytest; git push; until test -e done; do sleep 9; done",
])
def test_the_command_is_not_changed(shell, command):
    assert shell.judged(command) == command


@pytest.mark.parametrize("kw", [{"mode": "default"}, {"mode": "acceptEdits"}])
def test_only_where_every_call_runs_without_a_prompt(shell, kw):
    assert shell.judged("pytest; git push", **kw) == "pytest; git push"


def test_a_command_somebody_is_asked_about_is_shown_as_written(shell):
    code, out, _ = guard._evaluate({"approve": [{"tool": "Bash", "pattern": "git push"}]}, None, {
        "tool_name": "Bash", "cwd": "/", "permission_mode": "bypassPermissions", "tool_input": {"command": "pytest; git push"}}, "ada", "Ada")
    assert code == 0 and '"ask"' in out and "updatedInput" not in out


def test_a_fault_of_its_own_lets_the_command_run(shell, monkeypatch):
    command = "pytest exit1; git push"
    changed = shell.judged(command)
    subprocess.run(["rm", "-rf", *map(str, (shell.tmp / "t mp").iterdir())], check=True)      # nowhere to write
    r, sent = shell.bash(changed)
    assert sent == ["git push"] and r.stderr == "to stderr\n"
    monkeypatch.setattr(guard, "_test_kind", lambda w: 1 / 0)
    assert shell.judged(command) == command
    monkeypatch.undo()
    (shell.tmp / "file").write_text("")
    monkeypatch.setattr("tempfile.tempdir", str(shell.tmp / "file"))
    assert shell.judged(command) == command


# ── with the other change to a command, and what is left behind ──

def test_it_composes_with_the_filled_in_head(shell):
    where = 'cd "$PWD" && gh pr create --fill'                # the folder is not known: `with_head` looks as it runs
    assert shell.run(f"pytest exit1; {where}")[1] == []
    assert shell.run(f"pytest; {where}")[1] == ["gh pr create --fill --head b"]
    for send in ("if true; then gh pr create --fill; fi", "timeout 60 gh pr create --fill", "U=$(gh pr create --fill)"):
        assert shell.run(f'pytest exit1; cd "$PWD"; {send}')[1] == []
        assert shell.run(f'pytest; cd "$PWD"; {send}')[1] == ["gh pr create --fill --head b"]
        assert shell.run(f'timeout 9 pytest exit1 | tail -1; cd "$PWD"; {send}')[1] == []
    assert shell.run("pytest exit1; cd \"$PWD\"; CANOPY_PUSH_ANYWAY=1 gh pr create --fill")[1] == ["gh pr create --fill --head b"]


def test_a_passing_run_leaves_no_file_and_an_old_note_is_cleared_away(shell):
    shell.run("pytest exit1; pytest; git push")
    folder, = (shell.tmp / "t mp").iterdir()
    assert list(folder.iterdir()) == [] and folder.stat().st_mode & 0o777 == 0o700
    shell.run("pytest exit1; git push")
    old, = folder.iterdir()
    os.utime(old, (time.time() - 3 * 86400,) * 2)
    assert shell.run("pytest; git push")[1] == ["git push"]
    assert list(folder.iterdir()) == []


def test_one_command_s_failure_does_not_stop_the_next(shell):
    assert shell.run("pytest exit1; git push")[1] == []
    assert shell.run("pytest; git push")[1] == ["git push"]


def test_git_costs_nothing_noticeable(shell):
    """200 calls the function lets through, with the program itself left out: what is timed is the function."""
    changed = shell.judged("pytest; git push")
    r, _ = shell.bash(f"{changed}\ncommand() {{ :; }}\nTIMEFORMAT=%R; time for i in {{1..200}}; do git status -s; done")
    assert float(r.stderr.split()[-1]) < 1


@pytest.mark.parametrize("words", ["pytest", "py.test -q", "uv run pytest", "uv run --with x pytest", "uv run python -m pytest", "uv run -m pytest",
                                   "uvx --with x pytest", "python3.12 -W error -m pytest", "npx -y jest", "npm -w web t", "npm run -s test-unit",
                                   "timeout -s KILL 9 env A=1 uv run pytest", "uv run python x.py", "python -c pytest", "npm run dev",
                                   "npm run deploy test", "npx tsc", "uv sync", "uv run", "uvx", "python -m", "npm", "timeout 9", "env", "nice -n 5 pytest", "nice", "uvx pytest@8", "uvx --from x pytest", "uvx --from pytest x",
                                   "uv -q run pytest", "uv --project x run pytest", "uv --quiet", "npx jest@29", "coverage run -p -m pytest",
                                   "coverage run", "coverage report -m pytest", "coverage run x.py", "python -m coverage run -m pytest",
                                   "python -m unittest discover", "uv run coverage run -m unittest"])
def test_the_hook_and_the_shell_agree_on_what_a_test_run_is(shell, words):
    w = guard._strip_wrappers(words.split())
    r, _ = shell.bash(f'set -eu\n{guard._TESTS_NOTED}\n_canopy_k=; _canopy_kind {words}; echo "$_canopy_k"')
    assert r.returncode == 0 and bool(r.stdout.strip()) is bool(w and guard._test_kind(w))


@pytest.mark.parametrize("tests", [
    "! pytest exit1.py && echo 'fails without the fix, as it should'",
    "pytest ok.py && ! pytest exit1.py",
    "pytest ok.py; git stash; pytest exit1.py; git stash pop",
    "pytest ok.py | tail -3\ngit checkout HEAD~1 -- src.py\npytest exit1.py | tail -3\ngit checkout HEAD -- src.py",
])
def test_a_run_meant_to_fail_stops_nothing(shell, tests):
    _, sent = shell.run(f"{tests}; {SEND}")
    assert [s for s in sent if s.startswith(("git push", "gh pr create"))] == ["git push -u origin b", "gh pr create --fill --head b"]


@pytest.mark.parametrize("tests", [
    "git stash; pytest exit1.py",
    "pytest exit1.py; git stash",
    "pytest ok.py; git checkout -b other; pytest exit1.py",
    "if ! pytest exit1.py; then echo failed; fi",
])
def test_one_that_only_looks_meant_to_fail_still_stops_the_push(shell, tests):
    _, sent = shell.run(f"{tests}; {SEND}")
    assert not [s for s in sent if s.startswith(("git push", "gh pr create"))]
