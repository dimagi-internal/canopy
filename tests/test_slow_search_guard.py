"""sleep_cap_guard + slow_search_guard: a search that ran a whole command limit for nothing is stopped once, with the
quick way named: `git log -S`/`-G` over a partial clone's whole history, `aws logs filter-log-events` over days."""
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest

from tests.test_sleep_cap_guard import _PATH

NOW = datetime.now(timezone.utc)
LOGS = "aws logs filter-log-events --log-group-name /ecs/web"


def _git(folder, *args):
    subprocess.run(["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                   check=True, capture_output=True)


@pytest.fixture(scope="module")
def clones(tmp_path_factory):
    """One repository, cloned whole (`full`) and without file contents (`partial`), and a worktree of the second."""
    top = tmp_path_factory.mktemp("clones")
    (top / "origin/src").mkdir(parents=True)
    (top / "origin/src/a.py").write_text("x = 1\n")
    _git(top / "origin", "init", "-q", "-b", "main")
    _git(top / "origin", "config", "uploadpack.allowFilter", "true")
    _git(top / "origin", "add", "-A")
    _git(top / "origin", "commit", "-qm", "one")
    url = (top / "origin").as_uri()
    _git(top, "clone", "-q", url, "full")
    _git(top, "clone", "-q", "--filter=blob:none", url, "partial")
    _git(top / "partial", "worktree", "add", "-q", "--detach", str(top / "tree"))
    return top


def _hook(tmp_path, cmd, cwd, earlier=(), ago=60, transcript=True, was_in=None, **tool_input):
    path = tmp_path / "session.jsonl"
    at = (NOW - timedelta(seconds=ago)).isoformat()
    rows = [{"timestamp": at, **({"cwd": str(was_in)} if was_in else {}), "message": {"content": [
        {"type": "tool_use", "name": "Bash", "id": f"old{i}", "input": {"command": c}}]}} for i, c in enumerate(earlier)]
    rows.append({"timestamp": NOW.isoformat(), "message": {"content": [
        {"type": "tool_use", "name": "Bash", "id": "now", "input": {"command": cmd}}]}})
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    data = {"tool_name": "Bash", "tool_input": {"command": cmd, **tool_input}, "cwd": str(cwd), "tool_use_id": "now"}
    if transcript:
        data["transcript_path"] = str(path)
    run = subprocess.run([sys.executable, str(_PATH)], input=json.dumps(data), capture_output=True, text=True)
    assert run.returncode in (0, 2), run.stderr
    return run.stderr if run.returncode == 2 else ""


GIT_STOPPED = [
    "git log -S'needle'",
    "git log --all --format='%h %s' -S needle | cat",
    "git log -G'a|b' --oneline origin/main",
    "echo start; X=$(git log --format=%h -S\"needle\"); echo $X",
    "for c in $(git log --format=%h -S'def x'); do git show $c; done",
    "cd src && git log -S'needle'",
    "git --no-pager log -S'needle' -- .",
    "git log -S'needle' -n 20",                  # it counts hits: with too few, all of the history is still read
    "git log -5 -S'needle'",
    "git log --max-count=3 -S'needle'",
    "git log --since=2026-12-01 -S'needle'",
    "git log --since \"$SINCE_NOT_SET\" -n \"$N_NOT_SET\" -S'needle'",
    "git log -S'needle' -- '*.py'",
    "git log -S'needle' -- src/a.py '*.md'",
    "git log -S'needle' -- ':!docs'",
    "git log -S'needle' -- . ':(exclude)docs' ':^x'",
    "env -u B A=1 git log -S'needle'",
    "nice -n 5 git log -S'needle'",
    "nohup /usr/bin/git log -S'needle'",
    "git --git-dir=.git log -S'needle'",
    "git --git-dir .git --work-tree=. log -S'needle'",
    "bash -c 'cd src; git log -S\"needle\" | cat'",
    "timeout 200 bash -lc \"git log -S'needle'\"",
    "q=needle; git log -S\"$q\"",
    "timeout 200 git log -S'needle'",
]
GIT_PASSES = [
    "git log -S'needle' -- src/a.py",
    "git log -S'needle' src/a.py",
    "git log -S'needle' -- src",
    "git log -S'needle' -- src ':!src/b'",
    "git log -S'needle' -- src/*.py",            # the shell makes plain files of it
    "git log -S'needle' -- gone/deleted.py",
    "timeout 30 bash -c \"git log -S'needle'\"",
    "bash -c \"echo git log -S'needle'\"",
    "bash find.sh -S git log",
    "env --help git log -S'needle'",
    "git log HEAD~5..HEAD -S'needle'",
    "git log --grep='needle'",
    "git log -L 1,2:src/a.py",
    "timeout 30 git log -S'needle'",
    "echo 'git log -S needle'",
    "cat > notes.md <<'X'\ngit log -S'needle'\nX",
    "grep -n \"git log -S'needle'\" src/a.py",
    "# git log -S'needle'\ntrue",
    "cd \"$(some-tool)\" && git log -S'needle'",
    "git log -S'needle' -- \"$FILES_NOT_SET\"",
    "git log -S'needle' $LIMITS_NOT_SET",
]


@pytest.mark.parametrize("cmd", GIT_STOPPED)
def test_a_text_search_of_a_partial_clones_whole_history_is_stopped(clones, tmp_path, cmd):
    said = _hook(tmp_path, cmd, clones / "partial")
    assert "git blame" in said and "--grep" in said and "gh search" in said and "-- <path>" in said
    assert "same command again" in said


@pytest.mark.parametrize("cmd", GIT_PASSES)
def test_a_narrowed_or_unreadable_git_search_passes(clones, tmp_path, cmd):
    assert _hook(tmp_path, cmd, clones / "partial") == ""


def test_only_a_clone_that_is_partial_counts(clones, tmp_path):
    search = "git log -S'needle'"
    assert _hook(tmp_path, search, clones / "full") == ""
    assert _hook(tmp_path, search, tmp_path) == ""
    assert _hook(tmp_path, f"cd {clones}/partial; {search}", clones / "full")
    assert _hook(tmp_path, f"D={clones}; cd $D/partial\n{search}", clones / "full")
    assert _hook(tmp_path, f"git -C {clones}/partial log -S'needle'", clones / "full")
    assert _hook(tmp_path, search, clones / "tree")
    assert _hook(tmp_path, f"cd {clones}/full && {search}", clones / "partial") == ""
    assert _hook(tmp_path, f"(cd {clones}/partial; git status); {search}", clones / "full") == ""
    assert _hook(tmp_path, f"(cd {clones}/full; git status); {search}", clones / "partial")


def _filled(cmd):
    """`@14d@`, `@27h@` as the milliseconds of that long ago, `@14ds@` as seconds. Filled in when the test runs, so
    that every pytest process collects the same names."""
    def at(m):
        ago = float(m[1]) * {"d": 86400, "h": 3600}[m[2]]
        return str(int(time.time() - ago) if m[3] else int((time.time() - ago) * 1000))
    return re.sub(r"@([\d.]+)([dh])(s?)@", at, cmd)


LOGS_STOPPED = [
    f"{LOGS} --start-time @14d@ --filter-pattern '\"x\"'",
    f"{LOGS} --start-time=@27h@",
    f"{LOGS} --filter-pattern x",                 # no start: from the first line the group holds
    f"{LOGS} --end-time @1h@ --filter-pattern \"$P_NOT_SET\"",
    f"P='--profile p'; {LOGS} $P --filter-pattern x",
    "aws logs tail /ecs/web --since 14d --filter-pattern x",
    "aws --profile p logs tail /ecs/web --since=27h",
    "aws logs tail /ecs/web --since 2w | grep x",
    "aws logs tail /ecs/web --since $(date -u -d '3 days ago' +%Y-%m-%dT%H:%M:%SZ)",
    f"env AWS_PROFILE=p nice {LOGS} --start-time @14d@",
    f"/usr/local/bin/{LOGS} --start-time @14d@",
    f"bash -c '{LOGS} --start-time @14d@ | head'",
    f"{LOGS} --start-time $(date -d '14 days ago' +%s000) --filter-pattern x | head -20",
    f"{LOGS} --start-time $(date -d '-14 days' +%s)000",
    f"{LOGS} --start-time $(( $(date -d '3 days ago' +%s)*1000 ))",
    f"{LOGS} --start-time $(( ($(date +%s)-1209600)*1000 ))",
    f"S=$(date -u -d '9 days ago' +%s)000; E=$(date -d '2 days ago' +%s000)\n{LOGS} --start-time $S --end-time $E",
    f"N=$(date +%s); L=$({LOGS} --start-time $(( (N - 5*86400) * 1000 )) --output text); echo $L",
    f"for g in a b; do aws --profile p logs filter-log-events --log-group-name $g --start-time \"@2d@\"; done",
]
LOGS_PASS = [
    f"{LOGS} --start-time @25h@",
    f"{LOGS} --start-time $(date -d '24 hours ago' +%s000)",
    f"{LOGS} --start-time $(date -d yesterday +%s000)",
    f"{LOGS} --start-time $(( ($(date +%s)-900)*1000 ))",
    f"{LOGS} --start-time @14d@ --end-time @13.5d@",
    f"{LOGS} --start-time $S_NOT_SET",
    f"q() {{ {LOGS} --start-time $1; }}; q @14d@",
    f"for d in 1 2; do {LOGS} --start-time $(date -d \"$d days ago\" +%s000) --end-time $(date +%s000); done",
    f"S=$(date -d '9 days ago' +%s000); while read S; do {LOGS} --start-time $S; done < times",
    f"{LOGS} --start-time $(python3 -c 'print(1)')",
    f"{LOGS} --start-time @14ds@",
    f"{LOGS} --filter-pattern x $MORE_NOT_SET",
    f"q() {{ {LOGS} \"$@\"; }}",
    f"P='--start-time 1'; {LOGS} $P",
    f"{LOGS} help",
    f"{LOGS} --filter-pattern x --max-items 5",
    f"{LOGS} --filter-pattern x --no-paginate",
    f"{LOGS} --log-stream-name-prefix web/1",
    "aws logs tail /ecs/web",
    "aws logs tail /ecs/web --follow --since 1h",
    "aws logs tail /ecs/web --since 1d",
    "aws logs tail /ecs/web --since 26h",
    "aws logs tail /ecs/web --since $SINCE_NOT_SET",
    "aws logs tail /ecs/web --since 14d --log-stream-names web/1",
    "tail -n 5 logs --since 14d",
    f"{LOGS} --start-time @14d@ --log-stream-names web/1",
    f"{LOGS} --start-time @14d@ --max-items 12",
    f"timeout 40 {LOGS} --start-time @14d@",
    f"echo '{LOGS} --start-time @14d@'",
    f"aws logs start-query --log-group-name g --start-time @14ds@ --query-string x",
]


@pytest.mark.parametrize("cmd", LOGS_STOPPED)
def test_a_line_by_line_log_search_over_more_than_a_day_is_stopped(tmp_path, cmd):
    said = _hook(tmp_path, _filled(cmd), tmp_path)
    assert "aws logs start-query" in said and "same command again" in said


@pytest.mark.parametrize("cmd", LOGS_PASS)
def test_a_short_or_unreadable_log_window_passes(tmp_path, cmd):
    assert _hook(tmp_path, _filled(cmd), tmp_path) == ""


def test_it_stops_once(clones, tmp_path):
    git, logs = "git log -S'needle'", LOGS_STOPPED[2]
    here = clones / "partial"
    assert _hook(tmp_path, git, here)
    assert _hook(tmp_path, git, here, earlier=[git]) == ""
    assert _hook(tmp_path, "git log -S'other'", here, earlier=[git]) == ""      # it was told; it chose
    assert _hook(tmp_path, logs, here, earlier=[logs]) == ""
    assert "start-query" in _hook(tmp_path, logs, here, earlier=[git])          # the other kind was not named yet
    assert _hook(tmp_path, git, here, earlier=["git log -S'needle' -- src/a.py"])
    assert _hook(tmp_path, git, here, earlier=[git], ago=2 * 3600)


def test_a_search_let_through_in_a_full_clone_was_no_warning(clones, tmp_path):
    search, partial = "git log -S'needle'", clones / "partial"
    assert _hook(tmp_path, search, partial, earlier=[search], was_in=clones / "full")
    assert _hook(tmp_path, search, partial, earlier=[f"cd {clones}/full && {search}"], was_in=partial)
    assert _hook(tmp_path, search, partial, earlier=[search], was_in=partial) == ""
    assert _hook(tmp_path, search, clones / "tree", earlier=[search], was_in=partial) == ""


def test_a_session_whose_calls_cannot_be_read_is_never_stopped(clones, tmp_path):
    assert _hook(tmp_path, "git log -S'needle'", clones / "partial", transcript=False) == ""


def test_a_search_in_the_background_holds_nobody_up(clones, tmp_path):
    assert _hook(tmp_path, "git log -S'needle'", clones / "partial", run_in_background=True) == ""


def test_reading_a_time_runs_nothing_but_a_clock_read(tmp_path):
    mark = tmp_path / "ran"
    for inside in (f"date -s 2020-01-01; touch {mark}", f"touch {mark}", f"date -r {mark} +%s000",
                   f"date -f {mark}", f"date --set=2020-01-01 +%s000"):
        assert _hook(tmp_path, f"{LOGS} --start-time $({inside})", tmp_path) == ""
    assert not mark.exists()
