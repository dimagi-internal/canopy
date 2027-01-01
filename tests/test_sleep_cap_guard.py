"""sleep_cap_guard: no foreground shell wait may sleep past the 5-minute prompt-cache window.

Why: an agent that waits on children with `sleep 300..595` or
`perl -e 'select(undef,undef,undef,590)'` wakes repeatedly into a cold cache — each
wake re-writing the whole (hundreds of thousands of tokens) context.
"""
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests._speed import limit

_PATH = Path(__file__).resolve().parents[1] / "plugins/canopy/hooks/sleep_cap_guard.py"
_SPEC = importlib.util.spec_from_file_location("sleep_cap_guard", _PATH)
g = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(g)

LONG = 600_000  # the Bash tool's max timeout — what a long waiter asks for


def _bash(cmd, timeout=LONG, **kw):
    return {"command": cmd, "timeout": timeout, **kw}


DENIED = [
    "sleep 300",
    "sleep 595 && gh pr view 12 --json state",
    "sleep 5m",
    "sleep 4m 40s",
    "sleep $((60*5))",
    "perl -e 'select(undef,undef,undef,590)'",
    "perl -e 'sleep 400'",
    "python3 -c 'import time; time.sleep(420)'",
    "for i in $(seq 1 115); do sleep 5; done",
    "for i in `seq 1 60`; do gh pr checks 3 && break; sleep 10; done",
    "for i in {1..30}; do sleep 20; done",
    "for ((i=0; i<40; i++)); do sleep 10; done",
    "for i in 1 2 3 4 5 6; do sleep 60; done",
    "until gh pr view 9 --json state | grep -q MERGED; do sleep 30; done",
    "while true; do curl -s x; sleep 15; done",
    "timeout 600 sleep 600",
    "timeout 590 bash -c 'until test -f done.flag; do sleep 5; done'",
    "bash -c 'sleep 400'",
    "cd /x && sleep 280 2>&1 | tail -1",
    "for i in $(seq 1 115)\ndo\n  sleep 5\ndone",
]


@pytest.mark.parametrize("cmd", DENIED)
def test_long_foreground_waits_are_denied(cmd):
    reason = g.decide("Bash", _bash(cmd), env={})
    assert reason and "prompt cache" in reason
    assert "run_in_background" in reason and "canopy wait pr" in reason and "270" in reason


ALLOWED = [
    "sleep 30",
    "sleep 270",
    "sleep 120 && gh pr checks 4",
    "for i in $(seq 1 20); do sleep 10; done",          # 200 s
    "timeout 200 bash -c 'until test -f x; do sleep 5; done'",
    "npm test",                                          # long, but not a wait
    "uv run pytest -q",
    "timeout 590 npm test",
    "sleep 600 &",                                       # backgrounded inside the shell
    "echo 'sleep 900'",                                  # quoted text, not a command
    "grep -rn 'sleep 600' docs/",
    "sleep $DELAY",                                      # unknowable: let it through
    "gh pr checks 5 --watch",                            # not a sleep
    "cat > notes.md <<'EOF'\nnever run sleep 600 here\nsleep 900\nEOF\ngit add notes.md",
]


@pytest.mark.parametrize("cmd", ALLOWED)
def test_short_waits_and_non_waits_are_allowed(cmd):
    assert g.decide("Bash", _bash(cmd), env={}) is None


def test_the_bash_timeout_bounds_the_wait():
    # An unbounded poll under the default 120 s timeout is killed long before 5 minutes.
    poll = "until gh pr view 9 --json state | grep -q MERGED; do sleep 30; done"
    assert g.decide("Bash", {"command": poll}, env={}) is None
    assert g.decide("Bash", _bash(poll, timeout=250_000), env={}) is None
    assert g.decide("Bash", _bash(poll, timeout=300_000), env={})
    # ...and so does BASH_DEFAULT_TIMEOUT_MS when the call names none
    assert g.decide("Bash", {"command": poll}, env={"BASH_DEFAULT_TIMEOUT_MS": "600000"})


def test_background_commands_are_allowed():
    assert g.decide("Bash", _bash("sleep 900", run_in_background=True), env={}) is None


def test_powershell_start_sleep():
    assert g.decide("PowerShell", _bash("Start-Sleep -Seconds 400"), env={})
    assert g.decide("PowerShell", _bash("Start-Sleep -Milliseconds 400000"), env={})
    assert g.decide("PowerShell", _bash("Start-Sleep 60"), env={}) is None


def test_other_tools_are_untouched():
    assert g.decide("Monitor", {"command": "sleep 900"}, env={}) is None
    assert g.decide("Read", {"file_path": "/x"}, env={}) is None


def test_the_cap_is_configurable_and_can_be_switched_off():
    assert g.decide("Bash", _bash("sleep 200"), env={"CANOPY_SLEEP_CAP_SECONDS": "120"})
    assert g.decide("Bash", _bash("sleep 900"), env={"CANOPY_SLEEP_CAP_SECONDS": "off"}) is None
    assert g.decide("Bash", _bash("sleep 900"), env={"CANOPY_SLEEP_CAP_SECONDS": "0"}) is None


def test_a_one_shot_turn_is_not_told_to_background():
    """one_shot_turn_guard denies background work there — don't send the agent into it."""
    reason = g.decide("Bash", _bash("sleep 500"), env={"CANOPY_REQUESTED_BY": ""})
    assert reason and "run_in_background" not in reason and "270" in reason


@pytest.mark.parametrize("cmd,seconds", [
    ("for i in $(seq 1 115); do sleep 5; done", 575),
    ("for i in $(seq 0 5 100); do sleep 1; done", 21),
    ("sleep 1m 30s; sleep 10", 100),
    ("timeout 60 sleep 600", 60),
    ("perl -e 'select(undef,undef,undef,0.5)'", 0.5),
])
def test_wait_seconds_counts_the_way_the_wait_runs(cmd, seconds):
    assert g.wait_seconds(cmd) == pytest.approx(seconds)


def test_garbage_fails_open(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    assert g.main() == 0
    assert g.decide("Bash", _bash("sleep 'unterminated"), env={}) is None


def test_the_hook_runs_as_a_script_under_system_python():
    payload = json.dumps({"tool_name": "Bash",
                          "tool_input": {"command": "sleep 400", "timeout": LONG}})
    r = subprocess.run([sys.executable, str(_PATH)], input=payload, capture_output=True,
                       text=True, env={"PATH": "/usr/bin:/bin"})
    assert r.returncode == 2 and "prompt cache" in r.stderr
    ok = json.dumps({"tool_name": "Bash", "tool_input": {"command": "sleep 10"}})
    r = subprocess.run([sys.executable, str(_PATH)], input=ok, capture_output=True,
                       text=True, env={"PATH": "/usr/bin:/bin"})
    assert r.returncode == 0


def test_the_hook_is_registered_for_the_shell_tools():
    hooks = json.loads((_PATH.parent / "hooks.json").read_text())["hooks"]
    [entry] = [e for e in hooks["PreToolUse"]
               if any("sleep_cap_guard.py" in h["command"] for h in e["hooks"])]
    assert set(entry["matcher"].split("|")) == g.SHELL_TOOLS
    assert all(re.fullmatch(r"[A-Za-z]+", t) for t in entry["matcher"].split("|"))
    [hook] = entry["hooks"]
    assert "python.sh" in hook["command"] and "--guard" not in hook["command"]


def test_an_exponent_bomb_in_arithmetic_returns_at_once():
    """`$((9**9**9**9))` must not hang the hook computing it (the guard runs on every call)."""
    import time
    start = time.monotonic()
    g.decide("Bash", _bash("sleep $((9**9**9**9))"), env={})
    g.decide("Bash", _bash("sleep $((" + "9*" * 200 + "9))"), env={})
    assert time.monotonic() - start < limit(2)


# A refusal stops the WHOLE call: when one statement of a build or a commit + push + PR chain
# is a long wait, none of it runs. The refusal names what it also stopped, before and after the
# wait, and says to split the call.

def test_a_refused_chain_names_the_statements_that_did_not_run():
    cmd = ("cat > build.sh <<'EOF'\nmake all; sleep 1\nEOF\n"
           "sleep 300 && git commit -am 'fix: a; b' && git push && gh pr create --fill")
    reason = g.decide("Bash", _bash(cmd), env={})
    assert reason and "NOTHING in this call ran" in reason
    assert "before the wait: `cat > build.sh <<'EOF' make all; sleep 1 EOF`" in reason
    assert "after it: `git commit -am 'fix: a; b'`, `git push`, `gh pr create --fill`" in reason
    assert "Split the call" in reason and "canopy wait pr" in reason


def test_a_one_shot_refusal_names_them_too():
    reason = g.decide("Bash", _bash("git push && sleep 400 && gh pr merge 3"),
                      env={"CANOPY_REQUESTED_BY": ""})
    assert "before the wait: `git push`" in reason and "after it: `gh pr merge 3`" in reason


def test_a_lone_wait_or_a_poll_loop_says_nothing_extra():
    assert "NOTHING" not in g.decide("Bash", _bash("sleep 600"), env={})
    loop = "for i in $(seq 1 20); do gh pr checks 3 && break; sleep 30; done"
    assert "NOTHING" not in g.decide("Bash", _bash(loop), env={})


@pytest.mark.parametrize("cmd, stmts", [
    ("a && sleep 300 || b; c | d", ["a", "sleep 300", "b", "c", "d"]),
    ("echo 'x; y' \"p && q\" $(e; f)", ["echo 'x; y' \"p && q\" $(e; f)"]),
    ("for i in 1 2; do a; sleep 9; done; b", ["for i in 1 2; do a; sleep 9; done", "b"]),
    ("if x; then sleep 300; fi\nmake 2>&1", ["if x; then sleep 300; fi", "make 2>&1"]),
    ("cat <<EOF\nsleep 600; x\nEOF\ny", ["cat <<EOF\nsleep 600; x\nEOF", "y"]),
])
def test_top_statements_keep_quotes_loops_and_heredocs_whole(cmd, stmts):
    assert g.top_statements(cmd) == stmts


W1, W2 = "canopy wait pr 1 --merged 2>&1 | tail -3", "canopy wait pr 2 --merged 2>&1 | tail -3"


@pytest.mark.parametrize("cmd, seconds", [
    # Side by side: the longest one.
    (f"{W1} & {W2} & wait", 240),
    (f"({W1}) & ({W2}) & wait", 240),
    (f"({W1})& ({W2})& wait", 240),
    (f"cd /x && {W1} & {W2}", 240),
    (f"{W1} & {W2}; wait", 240),
    ("for p in 1 2 3; do canopy wait pr $p | tail -1 & done; wait", 240),
    ("sleep 200 & sleep 50; wait", 200),
    ("sleep 200 | sleep 100", 200),
    # One after the other: the sum.
    (f"{W1}; {W2}", 480),
    (f"({W1}); ({W2})", 480),
    (f"{W1} & wait; {W2}", 480),
    ("for i in 1 2 3; do sleep 100 & wait; done", 300),
    # Collected by `wait`, a background job holds the call; never collected, it does not.
    ("sleep 600 & wait", 600),
    ("sleep 600 & wait $!", 600),
    ("(sleep 600; echo done) & echo started", 0),
    ("while true; do sleep 5; done & wait", g.INF),
    # One read, unless it is told to wait; a loop of reads is a wait with no end.
    ("canopy wait plugin 1.2.3", 1),
    ("canopy wait plugin 1.2.3 --seconds 200", 200),
    ("while ! canopy wait plugin 1.2.3; do :; done", g.INF),
    # `--timeout` is `--seconds` by another name, and the last one given counts, as the command reads them.
    ("canopy wait pr 3834 --repo o/r --timeout 60", 60),
    ("canopy wait pr 3 --timeout=60 2>&1 | tail -3", 60),
    ("canopy wait pr 3 --seconds 200 --timeout 30", 30),
    ("canopy wait pr 3 --timeout", 240),
    ("canopy wait pr 3 --timeout 900", 270),
    ("while ! canopy wait pr 3 --timeout 0; do :; done", g.INF),
    # Asking what it takes is not waiting, and --wake reads twice and leaves.
    ("canopy wait run -h 2>&1 | head -20", 0),
    ("canopy wait run -h 2>&1 | head -20; canopy wait pr --help", 0),
    ("canopy wait --help; canopy queue merge -h", 0),
    ("canopy wait pr 3 --merged --wake", 15),
    ("canopy wait time 60", 15),
])
def test_parallel_waits_count_the_longest_and_sequential_ones_add_up(cmd, seconds):
    assert g.wait_seconds(cmd) == seconds


# A wait that is too long runs and is stopped at the limit, so nobody has to rewrite the call.

POLL = "for i in $(seq 1 30); do gh pr checks 3 && break; sleep 20; done"


def _bounded(cmd, timeout=LONG, mode="bypassPermissions", env=None):
    return g.bounded("Bash", _bash(cmd, timeout), mode, env or {})


@pytest.mark.parametrize("cmd", [
    POLL, f"git push && {POLL} && gh pr merge 3", "while true; do curl -s x | grep ok && break; sleep 15; done",
    "canopy wait pr 1 --merged; canopy wait pr 2 --merged", "sleep 200; date; sleep 200; date",
    f"{W1}; {W2}", f"({W1}); ({W2})", "for i in 1 2 3; do canopy wait run 5 | grep -q settled && break; done",
    "sleep 600", "git push; sleep 300", "sleep 280; tail -5 x.log 2>&1 | grep -c ok; gh pr view 3 --json state",
])
def test_a_long_wait_is_stopped_at_the_limit_instead_of_refused(cmd):
    assert g.decide("Bash", _bash(cmd), env={})
    out = _bounded(cmd)
    assert out["command"].endswith("\n" + cmd) and out["timeout"] == LONG
    assert _bounded(cmd, timeout=60_000)["timeout"] == 290_000  # covers the limit: never moved to the background


@pytest.mark.parametrize("cmd", [
    "sleep 600; gh pr merge 3", "sleep 300; echo x > f", "sleep 300; echo $(rm f)",  # would act too early
    f"({POLL})", f"{POLL} | tail -3", f"{POLL} & wait",  # ending the wait would not end the call
    "bash -c 'while true; do sleep 5; done'", "timeout 590 sleep 200; sleep 200",
    "while ! canopy wait pr 1 | grep -q good; do :; done",  # would spin once the time is up
    "sleep 600; date; sleep 600",
])
def test_a_wait_the_limit_cannot_stop_is_still_refused(cmd):
    assert g.decide("Bash", _bash(cmd), env={}) and _bounded(cmd) is None


def test_the_command_is_changed_only_where_no_permission_prompt_can_follow():
    assert all(_bounded(POLL, mode=m) is None for m in ("default", "acceptEdits", "auto", "plan", ""))


@pytest.mark.parametrize("shell", [s for s in ("bash", "zsh") if shutil.which(s)])
def test_the_limit_stops_the_waiting_and_only_the_waiting(shell, monkeypatch):
    monkeypatch.setattr(g, "_ONE_WAIT_S", 1)

    def run(cmd):
        call = _bounded(cmd, env={"CANOPY_SLEEP_CAP_SECONDS": "2"})
        return subprocess.run([shell, "-c", 'eval "$0"', call["command"]], capture_output=True, text=True)

    cut = run("echo before; for i in $(seq 1 90); do echo check; sleep 1; done; echo after")
    assert cut.returncode == 3 and "run the wait again" in cut.stderr
    assert "before" in cut.stdout and "check" in cut.stdout and "after" not in cut.stdout
    look = run("echo before; sleep 90; echo look")
    assert (look.returncode, look.stdout) == (0, "before\nlook\n") and "not 90" in look.stderr
    settled = run("for i in 1 2 3; do echo ok && break; sleep 1; done; echo after")
    assert (settled.returncode, settled.stdout, settled.stderr) == (0, "ok\nafter\n", "")


@pytest.mark.parametrize("cmd, ready", [
    ("until gh pr view 9 -R o/r --json state | grep -q MERGED; do sleep 1; done; echo after", "canopy wait pr 9 --merged -R o/r"),
    ("while true; do gh run view 123456 --json status; sleep 1; done", "canopy wait run 123456"),
    ("R=o/r; while true; do gh pr checks 12 -R $R; sleep 1; done", "canopy wait pr 12 -R o/r"),
    ("while true; do gh pr checks 12 -R $R; sleep 1; done", "canopy wait pr 12 -R <owner/repo>"),
    ("while true; do curl -s x; sleep 1; done", ""),
    ("while true; do gh pr view 3; gh pr view 4; sleep 1; done", ""),
])
def test_a_stopped_github_wait_names_the_canopy_wait_to_run_next(cmd, ready, monkeypatch, tmp_path):
    monkeypatch.setattr(g, "_ONE_WAIT_S", 1)
    for tool in ("gh", "curl"):
        (tmp_path / tool).write_text("#!/bin/sh\nexit 0\n")
        (tmp_path / tool).chmod(0o755)
    call = _bounded(cmd, env={"CANOPY_SLEEP_CAP_SECONDS": "2"})
    r = subprocess.run(["bash", "-c", 'eval "$0"', call["command"]], capture_output=True, text=True,
                       env={"PATH": f"{tmp_path}:{os.environ['PATH']}"})
    assert r.returncode == 3 and "after" not in r.stdout
    if ready:
        assert f"canopy: next, run this instead of the loop, with timeout: 270000: {ready} (exit 3: not yet, run it again)." in r.stderr
        assert "run the wait again" not in r.stderr
    else:
        assert "run the wait again" in r.stderr and "canopy wait" not in r.stderr


def test_the_hook_prints_the_changed_call_and_no_permission_decision():
    r = subprocess.run([sys.executable, str(_PATH)], capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"},
                       input=json.dumps({"tool_name": "Bash", "permission_mode": "bypassPermissions",
                                         "tool_input": _bash(POLL, description="d")}))
    out = json.loads(r.stdout)["hookSpecificOutput"]
    assert r.returncode == 0 and set(out) == {"hookEventName", "updatedInput"}
    assert out["updatedInput"]["description"] == "d"


@pytest.mark.parametrize("shell", [s for s in ("bash", "zsh") if shutil.which(s)])
def test_a_canopy_wait_is_told_the_seconds_left_and_other_verbs_are_untouched(shell, tmp_path):
    (tmp_path / "canopy").write_text('#!/bin/sh\necho "$@"\nexit 3\n')
    (tmp_path / "canopy").chmod(0o755)
    call = _bounded("canopy wait pr 1; SECONDS=250; canopy wait pr 2 | cat; SECONDS=900; canopy wait pr 3; canopy email read x")
    r = subprocess.run([shell, "-c", 'eval "$0"', call["command"]], capture_output=True, text=True,
                       env={"PATH": f"{tmp_path}:{os.environ['PATH']}"})
    first, second, third, other = r.stdout.splitlines()
    assert first == "wait pr 1" and third == "wait pr 3 --seconds 0" and other == "email read x"
    assert second in ("wait pr 2 --seconds 20", "wait pr 2 --seconds 19")


ONE_SHOT = {"CANOPY_ONE_SHOT_TURN": "1"}
MERGE = "canopy queue merge 3842 --repo o/r 2>&1 | tail -2"


@pytest.mark.parametrize("cmd", [
    # Refused on 28 December, when `canopy wait` was counted for the time it was asked; it never waits over 270 s.
    "timeout 590 canopy wait run 52327047892 --repo o/r --seconds 570 2>&1 | tail -12",
    "gh workflow run x.yml && canopy wait deploy 4077 --repo o/r --seconds 560",
])
@pytest.mark.parametrize("env", [{}, ONE_SHOT])
def test_one_canopy_wait_is_never_too_long_whatever_it_is_asked(cmd, env):
    assert g.decide("Bash", _bash(cmd, 600_000), env=env) is None


@pytest.mark.parametrize("cmd", [
    f"{MERGE}\ntimeout 230 canopy wait pr 3842 --repo o/r --merged 2>&1 | head -3; date -u",       # refused on 31 December
    "gh pr merge 3; timeout 200 canopy wait pr 3 --merged --seconds 180 | tail -2\nfor i in 1 2 3 4; do sleep 25; date; done",
    "timeout 590 canopy wait run 5 --seconds 570; canopy wait run 6 --seconds 560",
    "sleep 30; canopy wait deploy 3 --seconds 560", "canopy wait pr 1 --seconds 265 | head -2; gh pr merge 2",
    "(timeout 4m canopy wait pr 1 | tail -1) & wait; GH_TOKEN=x canopy wait pr 2",
    "for n in 1 2; do timeout 200 canopy wait pr $n; done",
])
def test_a_canopy_wait_under_timeout_or_beside_another_is_shortened_not_refused(cmd):
    assert g.decide("Bash", _bash(cmd, 60_000), env=ONE_SHOT)
    assert _bounded(cmd, 60_000, env=ONE_SHOT)["timeout"] == 290_000


@pytest.mark.parametrize("cmd", [
    "timeout 590 sleep 200; canopy wait pr 1", "timeout -k 5 200 canopy wait pr 1; canopy wait pr 2",
    "timeout $T canopy wait pr 1; canopy wait pr 2", "while ! timeout 200 canopy wait pr 1; do :; done",
    "timeout 200 env canopy wait pr 1; canopy wait pr 2", "sleep 260; canopy wait pr 1; gh pr merge 1",
])
def test_a_wait_out_of_reach_of_the_limit_is_refused_as_before(cmd):
    assert g.decide("Bash", _bash(cmd, 600_000), env=ONE_SHOT) and _bounded(cmd, 600_000, env=ONE_SHOT) is None


@pytest.mark.parametrize("shell", [s for s in ("bash", "zsh") if shutil.which(s)])
@pytest.mark.skipif(not shutil.which("timeout"), reason="no `timeout` here")
def test_under_timeout_too_it_is_told_the_seconds_left(shell, tmp_path):
    (tmp_path / "canopy").write_text('#!/bin/sh\necho "$@"\n[ "$5" != hang ] || exec sleep 9\nexit 3\n')
    (tmp_path / "canopy").chmod(0o755)
    call = _bounded("timeout 590 canopy wait run 1 --seconds 570; SECONDS=250; timeout 200 canopy wait pr 2 | cat; SECONDS=900; "
                    "X=1 timeout 60 canopy wait pr 3; echo $?; timeout 9 canopy email read x; timeout 9 echo 'a  b'; "
                    "timeout 1 canopy wait pr 4 --repo hang --seconds 0; echo $?", env=ONE_SHOT)
    r = subprocess.run([shell, "-c", 'eval "$0"', call["command"]], capture_output=True, text=True,
                       env={"PATH": f"{tmp_path}:{os.environ['PATH']}"})
    first, second, *rest = r.stdout.splitlines()
    assert first in ("wait run 1 --seconds 570 --seconds 270", "wait run 1 --seconds 570 --seconds 269"), r.stderr
    assert second in ("wait pr 2 --seconds 20", "wait pr 2 --seconds 19")
    assert rest == ["wait pr 3 --seconds 0", "3", "email read x", "a  b", "wait pr 4 --repo hang --seconds 0", "124"]


def test_a_short_canopy_wait_fits_a_short_bash_timeout():
    one_shot = {"CANOPY_REQUESTED_BY": ""}
    assert g.decide("Bash", _bash("canopy wait pr 3834 --repo o/r --timeout 60", timeout=75_000), env=one_shot) is None
    assert g.decide("Bash", _bash("canopy wait pr 3834 --repo o/r --timeout 90", timeout=75_000), env=one_shot)
    assert g.decide("Bash", _bash("canopy wait pr 3834 --repo o/r", timeout=75_000), env=one_shot)


@pytest.mark.parametrize("shell", [s for s in ("bash", "zsh") if shutil.which(s)])
def test_the_seconds_left_never_lengthen_a_canopy_wait(shell, tmp_path):
    (tmp_path / "canopy").write_text('#!/bin/sh\necho "$@"\n')
    (tmp_path / "canopy").chmod(0o755)
    asked = ["wait pr 1 --timeout 60", "wait pr 1 --timeout=60", "wait pr 1 --seconds 0", "wait plugin 1.2.3",
             "wait pr -h", "wait pr 1 --merged --wake", "wait time 60"]
    call = _bounded("sleep 200; canopy wait pr 1; SECONDS=150; " + "; ".join(f"canopy {a}" for a in asked)
                    + "; canopy wait pr 1 --timeout 200")
    call["command"] = call["command"].replace("sleep 200;", "")
    r = subprocess.run([shell, "-c", 'eval "$0"', call["command"]], capture_output=True, text=True,
                       env={"PATH": f"{tmp_path}:{os.environ['PATH']}"})
    first, *kept, last = r.stdout.splitlines()
    assert kept == asked, r.stderr
    assert last in ("wait pr 1 --timeout 200 --seconds 120", "wait pr 1 --timeout 200 --seconds 119")


@pytest.mark.parametrize("env", [{}, {"CANOPY_ONE_SHOT_TURN": "1"}])
@pytest.mark.parametrize("cmd, ready", [
    ("for i in $(seq 1 60); do gh pr checks 3 && break; sleep 25; done", "canopy wait pr 3"),
    ("until gh pr view 9 --json state | grep -q MERGED; do sleep 30; done", "canopy wait pr 9 --merged"),
    ("while true; do gh pr view 12 -R o/r --json state; sleep 30; done", "canopy wait pr 12 -R o/r"),
    ("while true; do gh pr checks https://github.com/o/r/pull/77; sleep 30; done", "canopy wait pr 77 -R o/r"),
    ("sleep 400; gh run view 123456 --repo o/r", "canopy wait run 123456 -R o/r"),
    ("R=o/r; while true; do gh pr checks 12 -R $R; sleep 30; done", "canopy wait pr 12 -R o/r"),
    ("export R='o/r'\nwhile true; do gh pr checks 12 --repo=\"${R}\"; sleep 30; done", "canopy wait pr 12 -R o/r"),
    # A repository that cannot be told is shown missing, never dropped: the command would look in the wrong one.
    ("while true; do gh pr checks 12 -R $R; sleep 30; done", "canopy wait pr 12 -R <owner/repo>"),
    ("R=$(cat repo); while true; do gh pr checks 12 -R $R; sleep 30; done", "canopy wait pr 12 -R <owner/repo>"),
    ("R=o/r; R=o/s; while true; do gh pr checks 12 -R $R; sleep 30; done", "canopy wait pr 12 -R <owner/repo>"),
])
def test_the_refusal_opens_with_the_command_to_run(cmd, ready, env):
    reason = g.decide("Bash", _bash(cmd), env=env)
    assert reason.splitlines()[0] == (
        f"canopy: run this instead, with `timeout: 270000`: `{ready}` (exit 3: not yet, run it again).")


@pytest.mark.parametrize("cmd", [
    "while true; do curl -s x; sleep 15; done",
    "while true; do gh pr checks $PR; sleep 15; done",
    "while true; do gh pr checks 3; gh pr checks 4; sleep 15; done",
])
def test_no_command_is_guessed(cmd):
    assert "run this instead" not in g.decide("Bash", _bash(cmd), env={})
