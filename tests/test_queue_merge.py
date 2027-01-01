"""`canopy queue merge`: several PRs of a repo with no merge queue, one at a time, each merged only as the commit
whose checks were read. In a repo with a queue they are queued. In a session it counts as the `gh pr merge` it is."""
import json
import subprocess

import pytest
from click.testing import CliRunner

from orchestrator import wait_cli
from orchestrator.cli import main
from tests.test_gating_baseline_own_repo import EDITOR, READ_WRITE, _built_world, envelope, hook, world  # noqa: F401

CI_SECONDS = 60


class GitHub:
    """One repo. A merge moves main, so every other PR is behind; an update starts that PR's checks again."""

    def __init__(self):
        self.prs, self.did, self.now, self.queue_on, self.unreadable = {}, [], 0.0, False, False
        self.pushed = ["2020-01-01T00:00:00Z"]      # when each run on the PR's commit was made

    def add(self, number, **fields):
        self.prs[number] = {"state": "OPEN", "isDraft": False, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
                            "head": f"{number}a", "behind": 0, "ci_ends": 0.0, "conclusion": "SUCCESS", "queued": False,
                            "after_update": None, "refuses": "", "dropped": None, "required": ["tests"], **fields}

    def _checks(self, pr):
        return pr["conclusion"] if self.now >= pr["ci_ends"] else None

    def _doc(self, number):
        pr = self.prs[number]
        ended = self._checks(pr)
        return {"state": pr["state"], "isDraft": pr["isDraft"], "mergeable": pr["mergeable"], "baseRefName": "main",
                "mergeStateStatus": "BEHIND" if pr["behind"] else pr["mergeStateStatus"] if ended else "BLOCKED",
                "isMergeQueueEnabled": self.queue_on, "isInMergeQueue": pr["queued"], "autoMergeRequest": None,
                "headRefOid": pr["head"], "createdAt": "2020-01-01T00:00:00Z",
                "timelineItems": {"nodes": [pr["dropped"]] if pr["dropped"] else []},
                "baseRef": {"refUpdateRule": {"requiredStatusCheckContexts": pr["required"]}},
                "commits": {"nodes": [{"commit": {
                    "oid": pr["head"], "committedDate": "2020-01-01T00:00:00Z",
                    "checkSuites": {"nodes": [{"createdAt": "2020-01-01T00:00:00Z", "workflowRun": {"workflow": {"name": "ci"}},
                                               "status": "COMPLETED" if ended else "IN_PROGRESS"}]},
                    "statusCheckRollup": {"contexts": {"totalCount": 1, "nodes": [
                        {"name": "tests", "conclusion": ended, "isRequired": True}]}}}}]}}

    def run(self, cmd, **kw):
        assert "--admin" not in cmd
        said, code, out = "", 0, "{}"
        if self.unreadable:
            code, said = 1, "HTTP 503"
            out = ""
        elif "graphql" in cmd:
            number = int(next(a for a in cmd if a.startswith("number=")).split("=")[1])
            pr = self._doc(number) if number in self.prs else None
            out = json.dumps({"data": {"repository": {"pullRequest": pr}}})
        elif "/actions/runs?head_sha=" in cmd[-1]:
            out = json.dumps({"workflow_runs": [{"created_at": at} for at in self.pushed]})
        elif cmd[-1].endswith("/status"):
            out = json.dumps({"statuses": []})
        elif "/compare/" in cmd[-1]:
            base, head = cmd[-1].split("/compare/")[1].split("?")[0].split("...")
            assert base == "main"
            out = json.dumps({"behind_by": next(p["behind"] for p in self.prs.values() if p["head"] == head)})
        elif any(a.endswith("/update-branch") for a in cmd):
            number = int(next(a for a in cmd if "/pulls/" in a).split("/pulls/")[1].split("/")[0])
            pr = self.prs[number]
            assert f"expected_head_sha={pr['head']}" in cmd
            self.did.append(("update", number))
            pr.update(head=pr["head"] + "+", behind=0, ci_ends=self.now + CI_SECONDS, **(pr["after_update"] or {}))
        elif cmd[1:3] == ["pr", "merge"]:
            number = int(cmd[3])
            pr, head = self.prs[number], cmd[cmd.index("--match-head-commit") + 1]
            if head != pr["head"] or pr["refuses"]:
                code, said = 1, pr["refuses"] or "Head branch was modified"
            elif self.queue_on:
                assert "--squash" not in cmd
                pr["queued"] = True
                self.did.append(("queue", number))
            else:
                assert self._checks(pr) == "SUCCESS" and not pr["behind"], "merged what GitHub would refuse"
                pr["state"] = "MERGED"
                self.did.append(("merge", number))
                for other in self.prs.values():
                    other["behind"] += 1
        else:
            raise AssertionError(cmd)
        return subprocess.CompletedProcess(cmd, code, out, said)

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def github(monkeypatch):
    gh = GitHub()
    monkeypatch.setattr(subprocess, "run", gh.run)
    monkeypatch.setattr(wait_cli.wait_until, "__kwdefaults__",
                        {**wait_cli.wait_until.__kwdefaults__, "sleep": gh.sleep, "clock": lambda: gh.now})
    return gh


def merge(*args):
    r = CliRunner().invoke(main, ["queue", "merge", *args, "-R", "o/r"])
    assert r.exception is None or isinstance(r.exception, SystemExit), r.exception
    return r.exit_code, r.output


def test_each_is_updated_waited_for_and_merged_in_the_order_given(github):
    for n in (1, 2, 3):
        github.add(n)
    code, out = merge("2", "1", "3")
    assert code == 0 and "merged: #2, #1, #3" in out
    assert github.did == [("merge", 2), ("update", 1), ("merge", 1), ("update", 3), ("merge", 3)]
    assert github.now <= 240


def test_out_of_time_it_says_to_run_again_and_the_next_call_goes_on(github):
    for n in (1, 2, 3):
        github.add(n)
    code, out = merge("1", "2", "3", "--seconds", "30")
    assert code == 3 and "run this again" in out and "merged: #1" in out and "not looked at yet: #3" in out
    assert merge("1", "2", "3")[0] == 0
    assert [d for d in github.did if d[0] == "merge"] == [("merge", 1), ("merge", 2), ("merge", 3)]
    assert github.did.count(("update", 2)) == 1


@pytest.mark.parametrize("fields, why", [
    ({"conclusion": "FAILURE"}, "FAILURE (required): tests"),
    ({"isDraft": True}, "draft"),
    ({"mergeable": "CONFLICTING"}, "conflicts with main"),
    ({"required": ["tests", "types"]}, "required checks never started"),
    ({"state": "CLOSED"}, "closed"),
    ({"mergeStateStatus": "BLOCKED"}, "BLOCKED"),
    ({"mergeStateStatus": "UNSTABLE"}, "UNSTABLE"),
    ({"refuses": "Head branch was modified"}, "Head branch was modified"),
    ({"behind": 2, "after_update": {"conclusion": "FAILURE"}}, "FAILURE (required): tests"),
])
def test_one_that_cannot_merge_is_left_and_the_rest_go_on(github, fields, why):
    github.add(1, **fields)
    github.add(2)
    code, out = merge("1", "2")
    assert code == 1 and "merged: #2" in out and "#1 is not merged" in out and why in out
    assert ("merge", 1) not in github.did and github.did[-1] == ("merge", 2)


def test_a_repo_with_a_merge_queue_gets_them_queued(github):
    github.queue_on = True
    github.add(1, behind=3)
    github.add(2, ci_ends=1000.0)
    github.add(3, conclusion="FAILURE")
    code, out = merge("1", "2")
    assert code == 3 and github.did == [("queue", 1), ("queue", 2)] and "merge queue" in out and github.now == 0
    assert "canopy wait pr <n> --repo o/r --merged" in out
    assert merge("1", "2")[0] == 3 and len(github.did) == 2
    assert merge("3")[0] == 1 and len(github.did) == 2


def test_one_the_queue_dropped_is_not_queued_again(github):
    github.queue_on = True
    github.add(1, dropped={"createdAt": "2021-01-01T00:00:00Z", "reason": "failed checks", "beforeCommit": None})
    code, out = merge("1")
    assert code == 1 and "dropped it" in out and github.did == []


@pytest.mark.parametrize("pushed", [[], ["2021-01-01T00:09:00Z", "2021-01-01T00:08:00Z"]])       # []: seconds ago
def test_a_fix_committed_before_the_drop_and_pushed_after_it_is_queued(github, pushed):
    github.queue_on, github.pushed = True, pushed
    github.add(1, dropped={"createdAt": "2021-01-01T00:00:00Z", "reason": "failed checks", "beforeCommit": None})
    code, out = merge("1")
    assert code == 3 and github.did == [("queue", 1)], out


def test_merged_without_this_folders_commits_is_said(github, monkeypatch):
    github.add(1, state="MERGED")
    monkeypatch.setattr(wait_cli, "_last_push", lambda *a: (wait_cli.BAD, "merged WITHOUT 1"))
    code, out = merge("1")
    assert code == 1 and "merged WITHOUT 1" in out and "merged: #1" in out


def test_github_not_answering_merges_nothing(github):
    github.add(1)
    github.unreadable = True
    code, out = merge("1")
    assert code == 4 and "could not read GitHub" in out and github.did == []
    assert merge("1", "--seconds", "0")[0] == 4


def test_right_after_a_push_the_pushed_commit_is_queued_not_the_one_before_it(github):
    """GitHub moved the branch and not yet the PR: the queue was given the old commit, and failed on what was just fixed."""
    github.queue_on = True
    github.add(1)
    plain = github._doc

    def doc(number):
        if github.now >= 30:
            github.prs[number]["head"] = "1b"
        return {**plain(number), "headRef": {"target": {"oid": "1b"}}}

    github._doc = doc
    code, out = merge("1", "--seconds", "0")
    assert code == 3 and "has not taken in the last push" in out and github.did == []
    code, out = merge("1")
    assert code == 3 and github.did == [("queue", 1)] and github.prs[1]["head"] == "1b" and github.now == 30


def test_commits_never_pushed_stop_it(github, monkeypatch):
    github.add(1)
    monkeypatch.setattr(wait_cli, "_last_push", lambda *a: (wait_cli.BAD, "which is not pushed"))
    code, out = merge("1")
    assert code == 1 and "not pushed" in out and github.did == []


class RestOnly(GitHub):
    """The same repo with the GraphQL allowance used up: every `gh pr` and GraphQL call is refused, REST answers."""

    def run(self, cmd, **kw):
        def ok(doc):
            return subprocess.CompletedProcess(cmd, 0, json.dumps(doc), "")
        path = next((a for a in cmd if a.startswith("repos/") or a == "rate_limit"), "").split("?")[0]
        if "graphql" in cmd or cmd[1] == "pr":
            return subprocess.CompletedProcess(cmd, 1, "", "GraphQL: API rate limit already exceeded")
        if path == "rate_limit":
            return ok({"resources": {"core": {"limit": 5000, "remaining": 9, "reset": 1},
                                     "graphql": {"limit": 5000, "remaining": 0, "reset": 1767348840}}})
        if "/compare/" in path or path.endswith("/update-branch"):
            return super().run(cmd, **kw)
        rest = path.removeprefix("repos/o/r/")
        if rest.startswith("rules/"):
            return ok([{"type": "merge_queue"}] if self.queue_on else [])
        if rest == "branches/main":
            return ok({"protection": {"required_status_checks": {"contexts": ["tests"]}}})
        if rest.startswith("git/matching-refs/"):
            return ok([])
        if rest.endswith("/events"):
            queued = self.prs[int(rest.split("/")[1])]["queued"]
            return ok([{"event": "added_to_merge_queue", "created_at": "x"}] if queued else [])
        if rest == "actions/runs":
            return ok({"workflow_runs": []})
        if rest.startswith("pulls/"):
            number = int(rest.split("/")[1])
            pr = self.prs[number]
            if rest.endswith("/merge"):
                assert cmd[cmd.index("-X") + 1] == "PUT" and "merge_method=squash" in cmd and f"sha={pr['head']}" in cmd
                assert self._checks(pr) == "SUCCESS" and not pr["behind"], "merged what GitHub would refuse"
                if pr["refuses"]:
                    return subprocess.CompletedProcess(cmd, 1, json.dumps({"message": pr["refuses"]}), pr["refuses"])
                pr["state"] = "MERGED"
                self.did.append(("merge", number))
                for other in self.prs.values():
                    other["behind"] += 1
                return ok({"merged": True})
            doc = self._doc(number)
            return ok({"state": "open" if doc["state"] == "OPEN" else "closed", "draft": doc["isDraft"],
                       "merged_at": "x" if doc["state"] == "MERGED" else None, "mergeable": True, "auto_merge": None,
                       "mergeable_state": doc["mergeStateStatus"].lower(), "base": {"ref": "main"}, "merge_commit_sha": "x",
                       "head": {"sha": pr["head"]}, "created_at": "2020-01-01T00:00:00Z", "updated_at": "2020-01-01T00:00:00Z"})
        pr = next(p for p in self.prs.values() if p["head"] == rest.split("/")[1])
        if rest.endswith("/status"):
            return ok({"statuses": []})
        ended = self._checks(pr)
        return ok({"check_runs": [{"name": "tests", "conclusion": ended and ended.lower(), "check_suite": {"id": 1}}]})


@pytest.fixture
def rest_only(github, monkeypatch):
    gh = RestOnly()
    monkeypatch.setattr(subprocess, "run", gh.run)
    monkeypatch.setattr(wait_cli.wait_until, "__kwdefaults__",
                        {**wait_cli.wait_until.__kwdefaults__, "sleep": gh.sleep, "clock": lambda: gh.now})
    return gh


def test_with_graphql_used_up_they_are_merged_over_rest(rest_only):
    rest_only.add(1)
    rest_only.add(2)
    rest_only.add(3, conclusion="FAILURE")
    rest_only.add(4, refuses="Repository rule violations found")
    code, out = merge("1", "2", "3", "4")
    assert rest_only.did[:3] == [("merge", 1), ("update", 2), ("merge", 2)] and "merged: #1, #2" in out
    assert code == 1 and "FAILURE (required): tests" in out and "Repository rule violations found" in out


def test_the_allowance_running_out_between_the_read_and_the_merge_merges_over_rest(github, monkeypatch):
    github.add(1)
    rest = RestOnly()
    rest.prs, rest.did = github.prs, github.did

    def run(cmd, **kw):
        used_up = cmd[1:3] == ["pr", "merge"] or "graphql" not in cmd or github.prs[1]["state"] == "MERGED"
        return (rest if used_up else github).run(cmd, **kw)

    monkeypatch.setattr(subprocess, "run", run)
    assert merge("1")[0] == 0 and github.did == [("merge", 1)]


def test_with_graphql_used_up_a_merge_queue_cannot_be_joined_and_it_says_so(rest_only):
    rest_only.queue_on = True
    rest_only.add(1)
    code, out = merge("1")
    assert code == 4 and "only GraphQL can put a PR in a merge queue" in out and "10:14 UTC" in out and rest_only.did == []
    rest_only.prs[1]["queued"] = True
    code, out = merge("1")
    assert code == 3 and "Queued, not merged yet: #1" in out


# --- the rails that judge a `gh pr merge` judge this too ------------------------------------------------------

OWN = "dimagi-internal/trellis"


@pytest.mark.parametrize("command", [
    f"canopy queue merge 3 4 -R {OWN}", f"cd /tmp && canopy queue merge 3 --repo={OWN}", "canopy queue merge 3",
    f"uv run canopy queue merge 3 -R {OWN}", f"bash -c 'canopy queue merge 3 -R {OWN}'", f"canopy queue restack 3 -R {OWN}",
    "canopy queue restack 3"])
def test_someone_who_may_not_change_the_agent_cannot_merge_into_its_repo(world, command):  # noqa: F811
    envelope(world, READ_WRITE)
    code, said = hook(world, command)
    assert code == 2 and f"`canopy queue {'restack' if 'restack' in command else 'merge'}`" in said
    envelope(world, EDITOR)
    assert hook(world, command) == (0, "")


@pytest.mark.parametrize("command", [
    "canopy queue merge 3 -R other/repo", "canopy queue restack 3 -R other/repo", "grep -rn 'canopy queue merge 3' docs", "canopy queue tidy", "canopy wait pr 3"])
def test_other_commands_stay_free(world, command):  # noqa: F811
    envelope(world, READ_WRITE)
    assert hook(world, command) == (0, "")


def test_an_agents_own_rail_on_gh_pr_merge_holds_for_it(world):  # noqa: F811
    rule = {"tool": "Bash", "pattern": r"\bgh\s+pr\s+merge\b.*other/repo", "message": "BLOCKED: not this repo"}
    (world["agent"] / "config" / "gating.json").write_text(json.dumps({"slug": "trellis", "channels": [], "deny": [rule]}))
    envelope(world, EDITOR)
    code, said = hook(world, "canopy queue merge 3 4 -R other/repo")
    assert code == 2 and "not this repo" in said
    assert hook(world, "canopy queue merge 3 -R third/repo") == (0, "")


def test_it_counts_as_a_wait_and_is_cut_short_like_one():
    from tests.test_sleep_cap_guard import g

    assert g.wait_seconds("canopy queue merge 3 4") == wait_cli.DEFAULT_WAIT
    twice = {"command": "canopy queue merge 3 4; canopy queue merge 5", "timeout": 600000}
    assert "queue merge" in g.bounded("Bash", twice, "bypassPermissions", env={})["command"].split("\n")[0]
