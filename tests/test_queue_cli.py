"""`canopy queue jump|tidy`: a jump never throws away a build running for another PR, and only runs whose
queue build is gone are cancelled. The raw jump is refused in an agent's session."""
import json
import subprocess

import pytest
from click.testing import CliRunner

from orchestrator import queue_cli, wait_cli
from orchestrator.cli import main
from tests.test_gating_baseline_own_repo import EDITOR, _built_world, envelope, hook, world  # noqa: F401


class GitHub:
    """A queue that changes only when it is told to; it refuses what GitHub refuses."""

    def __init__(self):
        self.queue, self.runs, self.branches, self.done, self.now = [], [], {"main"}, [], 0.0
        self.jump_refused, self.after = False, {}

    def run(self, cmd, **kw):
        args = " ".join(cmd)
        status, doc = 0, {}
        if "mergeQueueEntry{position} mergeQueue{" in args:
            number = int(next(a for a in cmd if a.startswith("number=")).split("=")[1])
            entry = next(({"position": k + 1} for k, (n, _) in enumerate(self.queue) if n == number), None)
            nodes = [{"position": k + 1, "state": s, "pullRequest": {"number": n, "title": "t"}}
                     for k, (n, s) in enumerate(self.queue)]
            doc = {"data": {"repository": {"pullRequest": {
                "id": f"PR_{number}", "state": "OPEN", "headRefOid": "abc", "mergeQueueEntry": entry,
                "mergeQueue": {"entries": {"totalCount": len(nodes), "nodes": nodes}}}}}}
        elif "dequeuePullRequest" in args:
            self.done.append("dequeue")
            doc = {"data": {"dequeuePullRequest": {}}}
        elif "enqueuePullRequest" in args:
            jump = "jump=true" in cmd
            self.done.append("jump" if jump else "enqueue")
            doc = ({"data": None, "errors": [{"message": "no permission to jump"}]} if jump and self.jump_refused
                   else {"data": {"enqueuePullRequest": {}}})
        elif cmd[1:3] == ["pr", "comment"]:
            self.done.append(("comment", cmd[-1]))
        elif "actions/runs?" in args:
            want = args.split("status=")[1].split("&")[0]
            doc = {"workflow_runs": [r for r in self.runs if r["status"] == want]}
        elif "/git/ref/heads/" in args:
            branch = args.split("/git/ref/heads/")[1]
            found = branch in self.branches
            status, doc = (0, {"object": {"sha": "1"}}) if found else (1, {"message": "Not Found", "status": "404"})
        elif args.endswith("/cancel"):
            self.done.append(("cancel", int(args.split("/runs/")[1].split("/")[0])))
        else:
            doc = {"default_branch": "main"}
        return subprocess.CompletedProcess(cmd, status, json.dumps(doc), "")

    def sleep(self, seconds):
        self.now += seconds
        for at in [t for t in self.after if t <= self.now]:
            self.queue = self.after.pop(at)


@pytest.fixture
def github(monkeypatch):
    gh = GitHub()
    monkeypatch.setattr(subprocess, "run", gh.run)
    monkeypatch.setattr(wait_cli.wait_until, "__kwdefaults__",
                        {**wait_cli.wait_until.__kwdefaults__, "sleep": gh.sleep, "clock": lambda: gh.now})
    return gh


def queue(*args):
    r = CliRunner().invoke(main, ["queue", *args, "-R", "o/r"])
    return r.exit_code, r.output


WHY = ("--reason", "main is red until this lands")


def test_a_running_build_is_never_thrown_away(github):
    github.queue = [(1, "AWAITING_CHECKS"), (2, "QUEUED"), (3, "QUEUED")]
    code, out = queue("jump", "3", *WHY)
    assert code == 3 and github.done == [] and github.now > 0
    assert "past #1, #2" in out and "throw it away: #1" in out


@pytest.mark.parametrize("state", ["AWAITING_CHECKS", "MERGEABLE", "LOCKED"])
def test_a_build_behind_it_counts_too(github, state):
    github.queue = [(1, "QUEUED"), (3, "QUEUED"), (4, state)]
    assert queue("jump", "3", *WHY, "--seconds", "0")[0] == 3 and github.done == []


def test_it_waits_for_the_build_then_moves_and_records_why(github):
    github.queue = [(1, "AWAITING_CHECKS"), (2, "QUEUED"), (3, "QUEUED")]
    github.after = {30: [(2, "QUEUED"), (3, "QUEUED")]}
    code, out = queue("jump", "3", *WHY)
    assert code == 0 and "moved past #2" in out
    assert github.done[:2] == ["dequeue", "jump"]
    assert github.done[2][0] == "comment" and "main is red until this lands" in github.done[2][1]


def test_a_refused_jump_puts_the_pr_back(github):
    github.queue, github.jump_refused = [(2, "QUEUED"), (3, "QUEUED")], True
    code, out = queue("jump", "3", *WHY)
    assert code == 1 and github.done == ["dequeue", "jump", "enqueue"] and "queued again" in out


def test_a_pr_not_in_the_queue_is_not_put_there(github):
    github.queue = [(1, "QUEUED")]
    code, out = queue("jump", "9", *WHY)
    assert code == 1 and "gh pr merge 9" in out and github.done == []


def test_the_first_one_has_nothing_to_do_and_a_reason_is_required(github):
    github.queue = [(3, "AWAITING_CHECKS"), (4, "AWAITING_CHECKS")]
    assert queue("jump", "3", *WHY)[0] == 0 and github.done == []
    assert queue("jump", "3")[0] == 2 and queue("jump", "3", "--reason", "urgent")[0] == 2


def test_tidy_cancels_only_runs_whose_queue_build_is_gone(github):
    live, gone = "gh-readonly-queue/main/pr-1-aa", "gh-readonly-queue/main/pr-2-bb"
    github.branches |= {live}
    github.runs = [{"id": 10, "name": "CI", "status": "in_progress", "head_branch": live},
                   {"id": 11, "name": "CI", "status": "in_progress", "head_branch": gone},
                   {"id": 12, "name": "CI", "status": "queued", "head_branch": "someones-branch"}]
    code, out = queue("tidy")
    assert code == 0 and "run 11" in out and github.done == []
    queue("tidy", "--apply")
    assert github.done == [("cancel", 11)]


def test_tidy_cancels_nothing_when_it_cannot_read_branches(github):
    github.branches = set()
    github.runs = [{"id": 11, "name": "CI", "status": "queued", "head_branch": "gh-readonly-queue/main/pr-2-bb"}]
    assert queue("tidy", "--apply")[0] == 4 and github.done == []


RAW = "gh api graphql -f query='mutation{enqueuePullRequest(input:{pullRequestId:\"PR_x\",jump:true}){clientMutationId}}'"


@pytest.mark.parametrize("cmd", [
    RAW,
    "gh api graphql -F jump=true -f id=PR_x -f query='mutation($id:ID!,$jump:Boolean){enqueuePullRequest(input:"
    "{pullRequestId:$id,jump:$jump}){clientMutationId}}'",
    "curl -s https://api.github.com/graphql -d '{\"query\":\"mutation{enqueuePullRequest(input:{pullRequestId:\\\"x\\\",jump: true}){clientMutationId}}\"}'",
    "for p in PR_a PR_b; do " + RAW.replace("PR_x", "'$p'") + "; done",
])
def test_the_raw_jump_is_refused_and_names_the_command(world, cmd):  # noqa: F811
    envelope(world, EDITOR, relationship="owner")
    code, said = hook(world, cmd)
    assert code == 2 and "canopy queue jump" in said


@pytest.mark.parametrize("cmd", [
    "gh pr merge 12 --auto -R other/repo",
    "canopy queue jump 12 --reason 'main is red until it lands' -R o/r",
    "grep -rn 'enqueuePullRequest.*jump: true' docs",
    "gh api graphql -f query='{repository(owner:\"o\",name:\"r\"){mergeQueue{entries(first:9){nodes{jump}}}}}'",
])
def test_everything_else_passes(world, cmd):  # noqa: F811
    envelope(world, EDITOR, relationship="owner")
    assert "canopy queue jump" not in hook(world, cmd)[1]


def test_a_jump_counts_as_a_wait_and_is_cut_short_like_one():
    from tests.test_sleep_cap_guard import g

    assert g.wait_seconds("canopy queue jump 3 --reason 'main is red'") == wait_cli.DEFAULT_WAIT
    twice = {"command": "canopy queue jump 3 --reason x; canopy queue jump 4 --reason x", "timeout": 600000}
    assert "queue jump" in g.bounded("Bash", twice, "bypassPermissions", env={})["command"].split("\n")[0]
