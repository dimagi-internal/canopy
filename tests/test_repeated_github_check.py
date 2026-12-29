"""sleep_cap_guard `repeated_check`: many short looks at one pull request are a wait, and use up the hourly
GitHub limit every session on the account shares. Run through the hook's own main(), with a transcript."""
import io
import json
import time
from datetime import datetime, timedelta, timezone

import pytest

from tests.test_sleep_cap_guard import g
from tests._speed import limit

LOOK = "gh pr view 3696 -R o/r --json state,mergedAt -q .state"


def rows(cmds, every):
    """Transcript rows for `cmds`, `every` seconds apart, the last one now."""
    now = datetime.now(timezone.utc)
    return "".join(json.dumps({
        "timestamp": (now - timedelta(seconds=every * (len(cmds) - 1 - k))).isoformat().replace("+00:00", "Z"),
        "message": {"content": [{"type": "tool_use", "name": "Bash", "id": f"t{k}", "input": {"command": c}}]},
    }) + "\n" for k, c in enumerate(cmds))


@pytest.fixture
def ask(tmp_path, monkeypatch, capsys):
    def run(cmd, earlier, every=15, helper=None, **more):
        """The hook's exit code and words for `cmd`, after `earlier` commands `every` seconds apart. With `helper`,
        a helper agent asks: `earlier` is in its own file, as Claude Code lays them out, and `helper` in the session's."""
        path = tmp_path / "t.jsonl"
        own = path if helper is None else tmp_path / "t" / "subagents" / "agent-a1b2.jsonl"
        own.parent.mkdir(parents=True, exist_ok=True)
        own.write_text(rows([*earlier, cmd], every))
        if helper is not None:
            path.write_text(rows([*helper, "ls"], every))
            more["agent_id"] = "a1b2"
        tool_input = {"command": cmd, **more.pop("tool_input", {})}
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({
            "tool_name": "Bash", "tool_use_id": f"t{len(earlier)}", "transcript_path": str(path),
            "tool_input": tool_input, **more})))
        return g.main(), capsys.readouterr().err
    return run


def test_the_same_check_every_15_seconds_is_sent_to_canopy_wait(ask):
    code, said = ask(LOOK, [LOOK] * 6)
    assert code == 2 and "canopy wait pr 3696" in said and "-R o/r" in said


def test_a_first_and_an_occasional_check_pass(ask):
    assert ask(LOOK, [])[0] == 0
    assert ask(LOOK, [LOOK] * 5)[0] == 0
    assert ask(LOOK, [LOOK] * 40, every=240)[0] == 0


def test_changing_the_interface_does_not_reset_the_count(ask):
    graphql = "gh api graphql -f query='{repository(owner:\"o\",name:\"r\"){pullRequest(number:3696){state isInMergeQueue}}}'"
    code, said = ask(graphql, [LOOK, "gh pr checks 3696 | tail -5", "gh api repos/o/r/pulls/3696 --jq .merged"] * 2)
    assert code == 2 and "canopy wait pr 3696" in said


def test_a_wait_in_between_starts_the_count_again(ask):
    assert ask(LOOK, [LOOK] * 6 + ["canopy wait pr 3696 --merged -R o/r"])[0] == 0


def test_a_run_is_counted_and_reading_its_log_is_not(ask):
    code, said = ask("gh run view 123456 --json status", ["gh run view 123456 --json status"] * 6)
    assert code == 2 and "canopy wait run 123456" in said
    assert ask("gh run view 123456 --log-failed", ["gh run view 123456 --log-failed"] * 9)[0] == 0


@pytest.mark.parametrize("cmd", [
    "gh pr view 3696 --json title,body",                      # reads the text, not the state
    LOOK.replace("3696", "3700"),                             # another pull request
    "git push && " + LOOK,                                    # does something else as well
    "gh pr merge 3696 --auto",
    "canopy wait pr 3696 -R o/r --seconds 0",
])
def test_what_is_not_the_same_check_is_never_refused(ask, cmd):
    assert ask(cmd, [LOOK] * 9)[0] == 0


def test_different_pull_requests_are_counted_apart(ask):
    assert ask(LOOK, [LOOK.replace("3696", str(n)) for n in range(1, 20)])[0] == 0


def test_no_transcript_lets_it_through(monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({
        "tool_name": "Bash", "tool_input": {"command": LOOK}, "transcript_path": "/nowhere.jsonl"})))
    assert g.main() == 0


LOOP = ('for i in $(seq 8); do for n in 3989 3990; do echo "$(date +%H:%M) $n:$(gh pr view $n -R o/r --json state -q .state)"; '
        'done; sleep 30; done')


def test_a_hand_made_loop_gets_one_round(ask):
    """It printed OPEN for a pull request nobody had queued, four rounds long."""
    assert ask(LOOP, [])[0] == 0
    code, said = ask(LOOP, [LOOP, "git status"], every=250)
    assert code == 2 and "canopy wait pr" in said and "nobody queued" in said
    one = LOOP.replace("$n ", "3989 ")
    assert "canopy wait pr 3989" in ask(one, [one], every=250)[1]


def test_a_loop_after_a_wait_or_that_does_not_wait_passes(ask):
    assert ask(LOOP, [LOOP, "canopy wait pr 3989 --merged -R o/r"], every=200)[0] == 0
    look = "for n in 1 2 3; do gh pr view $n --json state; done"
    assert ask(look, [look] * 3)[0] == 0
    assert ask("cat > poll.sh <<'E'\n" + LOOP + "\nE", [LOOP])[0] == 0


def test_a_helper_agent_is_judged_on_its_own_calls(ask):
    """The hook is given the session's transcript, which holds none of a helper's calls."""
    code, said = ask(LOOP, [LOOP], every=250, helper=[])
    assert code == 2 and "canopy wait pr" in said
    assert ask(LOOK, [LOOK] * 6, helper=[])[0] == 2
    assert ask(LOOP, [], helper=[LOOP])[0] == 0  # the session's round is not the helper's


def test_a_helper_whose_own_calls_cannot_be_found_passes(ask):
    assert ask(LOOP, [LOOP], agent_id="gone")[0] == 0
    assert ask(LOOP, [LOOP], agent_id="../../t")[0] == 0


VIEW = "gh pr view 7 -R o/r --json state -q .state"
SAME_WAIT = [
    f"for i in $(seq 8); do sleep 30; {VIEW}; done",
    f"for i in 1 2 3 4; do {VIEW}; sleep 60; done",
    "for i in $(seq 8); do gh pr -R o/r view 7 --json state; sleep 30; done",
    "for i in $(seq 8); do gh -R o/r pr view 7 --json state; sleep 30; done",
    "for i in $(seq 8); do gh --repo=o/r pr checks 7; sleep 30; done",
    "for i in $(seq 8); do gh pr view -R o/r 7; sleep 30; done",
    "for i in $(seq 8); do gh pr view https://github.com/o/r/pull/7 --json state; sleep 30; done",
    "for i in $(seq 8); do gh api repos/o/r/pulls/7 --jq .merged; sleep 30; done",
    f'until [ "$({VIEW})" = MERGED ]; do sleep 20; done',
    f'while [ "$({VIEW})" != "MERGED" ]; do sleep 20; done',
    f"while [[ $({VIEW}) == OPEN ]]; do sleep 20; done",
    "until gh pr view 7 -R o/r --json state | grep -q MERGED; do sleep 20; done",
    f"# wait for #7\nwhile true; do\n  s=$({VIEW})  # its state\n  [ \"$s\" = MERGED ] && break\n  sleep 20\ndone",
    f"timeout 240 bash -c 'until {VIEW} | grep -q MERGED; do sleep 20; done'",
    f"sleep 200; {VIEW}",
    f"sleep 200 && {VIEW}",
    f'sleep 200; s=$({VIEW}); echo "$s"',
    "sleep 200\ngh -R o/r pr view 7",
    "PR=7; sleep 200; gh pr view $PR -R o/r --json state",
]


@pytest.mark.parametrize("cmd", SAME_WAIT)
def test_the_same_wait_written_differently_gets_one_round(ask, cmd):
    assert ask(cmd, [])[0] == 0
    code, said = ask(cmd, [cmd, "git status"], every=100)
    assert code == 2 and "canopy wait pr" in said
    if "7" in cmd:
        assert "canopy wait pr 7" in said and "-R o/r`" in said


def test_a_new_spelling_does_not_buy_another_round(ask):
    for cmd in SAME_WAIT:
        assert ask(cmd, [f"for i in $(seq 8); do {VIEW}; sleep 30; done"], every=250)[0] == 2


@pytest.mark.parametrize("cmd", [
    # a loop that waits on something else
    "until curl -sf localhost:8000/health; do sleep 2; done",
    "while pgrep -f pytest; do sleep 5; done; " + VIEW,
    VIEW + "; until test -f out.txt; do sleep 5; done",
    "for i in $(seq 8); do test -f out.txt && break; echo 'then gh pr view 7'; sleep 20; done",
    "until gh pr view 7 -R o/r --json reviews -q '.reviews[].state' | grep -q APPROVED; do sleep 20; done",
    "until gh api repos/o/r/pulls/7/comments --jq length | grep -qv 0; do sleep 20; done",
    "for i in 1 2 3; do gh pr merge 7 --squash && break; sleep 20; done",
    "for i in 1 2 3; do gh api -X PUT repos/o/r/pulls/7/merge && break; sleep 20; done",
    # one look
    VIEW,
    "sleep 5; " + VIEW,                                       # a pause for GitHub to catch up, not a wait
    "gh pr list -R o/r",
    # many pull requests, one look each
    "for n in 1 2 3; do gh pr view $n -R o/r --json state; sleep 1; done",
    'for n in $(gh pr list --json number -q ".[].number"); do echo "$n $(gh pr view "$n" --json state)"; sleep 1; done',
    "gh pr list --json number -q '.[].number' | while read -r n; do gh pr checks $n; sleep 1; done",
    "for u in a/7 b/8; do n=${u##*/}; gh api repos/o/r/pulls/$n --jq .state; sleep 1; done",
    "for r in a b c; do gh pr list -R o/$r; sleep 1; done",
    "for d in a b c; do (cd $d && gh pr list); sleep 1; done",
])
def test_what_is_not_a_hand_made_wait_for_a_pull_request_passes(ask, cmd):
    assert ask(cmd, [cmd, cmd], every=100)[0] == 0
    assert ask(cmd, [f"for i in $(seq 8); do {VIEW}; sleep 30; done"], every=250)[0] == 0


def test_a_long_sleep_before_a_look_at_another_pull_request_passes(ask):
    assert ask("sleep 200; " + VIEW, ["sleep 200; " + VIEW.replace("7", "8")], every=250)[0] == 0


def test_a_loop_that_would_be_stopped_at_the_limit_gets_one_round_too(ask):
    """Cutting the wait short is no reason to let it go round again."""
    cmd = f"for i in $(seq 20); do {VIEW}; sleep 30; done"
    more = {"permission_mode": "bypassPermissions", "tool_input": {"timeout": 600000}}
    assert ask(cmd, [], **more)[0] == 0
    code, said = ask(cmd, [cmd], every=280, **more)
    assert code == 2 and "canopy wait pr 7" in said


def test_a_large_transcript_is_quick(ask):
    noise = ["cat > x.md <<'E'\n" + "gh pr view 7 sleep do \"text\" " * 200 + "\nE"] * 250
    began = time.monotonic()
    assert ask(LOOP, [LOOP, *noise], every=0.5)[0] == 2
    assert time.monotonic() - began < limit(3)


PY_POLL = ("import subprocess, time\nwhile True:\n    out = subprocess.run(['gh', 'pr', 'view', '3696', '--json', 'state'], capture_output=True)\n"
           "    if b'MERGED' in out.stdout:\n        break\n    time.sleep(20)\n")
SH_POLL = "#!/bin/bash\nfor i in $(seq 1 10); do\n  gh pr view 3696 --json state\n  sleep 20\ndone\n"


@pytest.mark.parametrize("cmd", [
    "bash poll.sh", "./poll.sh", "cd /tmp; bash {d}/poll.sh | tail -3", "python3 poll.py", "uv run python poll.py", f'python3 -c "{PY_POLL}"',
    f"python3 - <<'EOF'\n{PY_POLL}EOF",
])
def test_a_loop_kept_in_a_script_gets_one_round_too(ask, tmp_path, cmd):
    (tmp_path / "poll.sh").write_text(SH_POLL)
    (tmp_path / "poll.py").write_text(PY_POLL)
    cmd = cmd.replace("{d}", str(tmp_path))
    assert ask(cmd, [], cwd=str(tmp_path))[0] == 0
    code, said = ask(cmd, [cmd], cwd=str(tmp_path))
    assert code == 2 and "canopy wait pr" in said


@pytest.mark.parametrize("name, text", [
    ("poll.sh", "for n in 1 2 3; do gh pr view $n --json state; sleep 5; done\n"), ("poll.sh", "while ! curl -s localhost; do sleep 5; done\ngh pr view 3 --json state\n"),
    ("poll.py", "import subprocess, time\nfor n in ('1', '2'):\n    subprocess.run(['gh', 'pr', 'view', n, '--json', 'state'])\n    time.sleep(5)\n"),
    ("poll.py", "import subprocess, time\nwhile not ready():\n    time.sleep(5)\nsubprocess.run(['gh', 'pr', 'view', '3', '--json', 'state'])\n"),
    ("poll.py", "while broken(\n    gh pr view 3; sleep\n"),
])
def test_a_script_that_waits_for_something_else_or_looks_once_at_each_passes(ask, tmp_path, name, text):
    (tmp_path / name).write_text(text)
    cmd = f"{'bash' if name.endswith('sh') else 'python3'} {name}"
    assert ask(cmd, [cmd] * 3, cwd=str(tmp_path))[0] == 0


LAND = "#!/bin/bash\nPR=$1\nuntil gh pr view \"$PR\" --json state -q .state | grep -q MERGED; do sleep 20; done\n"
LAND_PY = "import subprocess, sys, time\nn = sys.argv[1]\nwhile True:\n    subprocess.run(['gh', 'pr', 'view', n, '--json', 'state'])\n    time.sleep(20)\n"
ROUND = "for i in $(seq 8); do gh pr view 5 --json state; sleep 30; done"


@pytest.mark.parametrize("first, second", [
    ("bash land.sh 5", "bash land.sh 6"), ("./land.sh 5", "./land.sh 6 | tail -3"), ("python3 land.py 5", "python3 land.py 6"),
    (ROUND, ROUND.replace("5", "6")), (ROUND.replace("5", "5 -R o/a"), ROUND.replace("5", "5 -R o/b")), (ROUND, ROUND.replace("pr", "run")),
    ("for i in 1 2 3; do gh pr list -R o/r --json number && break; sleep 5; done",) * 2,
    ("for i in 1 2 3; do out=$(gh pr list --json number) && break || sleep 5; done",) * 2,
    ("python3 repos.py",) * 2,
])
def test_a_second_round_for_other_work_passes(ask, tmp_path, first, second):
    (tmp_path / "land.sh").write_text(LAND)
    (tmp_path / "land.py").write_text(LAND_PY)
    (tmp_path / "repos.py").write_text("import subprocess, time\nfor r in ['a', 'b']:\n    subprocess.run(['gh', 'pr', 'list', '--json', 'number'], cwd=r)\n    time.sleep(2)\n")
    assert ask(second, [first], cwd=str(tmp_path))[0] == 0


@pytest.mark.parametrize("first, second", [
    ("bash land.sh 5", "bash land.sh 5"), ("bash land.sh 5", "./land.sh 5 | tail -3"), ("python3 land.py 5", "python3 land.py 5 | tail"), ("bash land.sh 5", ROUND),
    ("until gh pr view $PR --json state | grep -q MERGED; do sleep 20; done",) * 2,
])
def test_a_second_round_for_the_same_one_is_refused(ask, tmp_path, first, second):
    (tmp_path / "land.sh").write_text(LAND)
    (tmp_path / "land.py").write_text(LAND_PY)
    code, said = ask(second, [first], cwd=str(tmp_path))
    assert code == 2 and "canopy wait pr" in said


def test_the_same_number_in_another_repository_is_another_one(ask):
    assert ask(LOOK, [LOOK.replace("o/r", "o/other")] * 9)[0] == 0
