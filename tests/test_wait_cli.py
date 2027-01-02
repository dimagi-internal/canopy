"""`canopy wait`: one bounded call, a state table, and an exit code that says settled or not."""
import importlib.util
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from orchestrator import wait_cli
from orchestrator.cli import main


@pytest.fixture(autouse=True)
def no_live_canopy_web(monkeypatch):
    """A test that forgets to stand in for canopy-web fails, and never asks the real one."""
    from orchestrator import canopy_web

    def call(*args, **kw):
        raise AssertionError(f"canopy-web was asked: {args}")
    monkeypatch.setattr(canopy_web, "call", call)


@pytest.fixture
def gh(monkeypatch):
    """Answer `gh` from a list (the last answer repeats); time passes only in sleep."""
    state = {"answers": [], "calls": [], "now": 0.0}

    def run(cmd, **kw):
        state["calls"].append(cmd)
        out = state["answers"].pop(0) if len(state["answers"]) > 1 else state["answers"][0]
        if isinstance(out, str):
            return subprocess.CompletedProcess(cmd, 1, "", out)
        return subprocess.CompletedProcess(cmd, 8, json.dumps(out), "")

    def sleep(seconds):
        state["now"] += seconds

    monkeypatch.setattr(wait_cli.subprocess, "run", run)
    monkeypatch.setattr(wait_cli.wait_until, "__kwdefaults__",
                        {**wait_cli.wait_until.__kwdefaults__, "sleep": sleep, "clock": lambda: state["now"]})
    return state


def wait(*args):
    r = CliRunner().invoke(main, ["wait", *args])
    return r.exit_code, r.output


def check(name, state):
    """A check run as GitHub lists it: one still going has no conclusion."""
    return {"name": name, "conclusion": None if state == "IN_PROGRESS" else state}


def pull(**over):
    pr = {"state": "OPEN", "isDraft": False, "isInMergeQueue": False, "autoMergeRequest": None, **over}
    return {"data": {"repository": {"pullRequest": pr}}}


def test_waits_for_the_last_check_then_says_good(gh):
    gh["answers"] = [head_checks(check("a", "SUCCESS"), check("b", "IN_PROGRESS")),
                     head_checks(check("a", "SUCCESS"), check("b", "SUCCESS"))]
    code, out = wait("pr", "5", "--repo", "o/r")
    assert code == 0 and "SUCCESS: 2" in out
    assert {"owner=o", "name=r"} <= set(gh["calls"][0]) and gh["now"] == wait_cli.INTERVAL


def test_a_failure_while_others_run_is_not_settled_and_is_named_at_the_end(gh):
    gh["answers"] = [head_checks(check("a", "FAILURE"), check("b", "IN_PROGRESS")),
                     head_checks(check("a", "FAILURE"), check("b", "SUCCESS"))]
    code, out = wait("pr", "5")
    assert code == 1 and "FAILURE: 1  (a)" in out and gh["now"] > 0


def test_still_running_stops_inside_the_limit_with_exit_3(gh):
    gh["answers"] = [head_checks(check("b", "IN_PROGRESS"))]
    code, out = wait("pr", "5")
    assert code == 3 and "run this again" in out and gh["now"] <= wait_cli.DEFAULT_WAIT


def test_no_checks_is_never_good(gh):
    gh["answers"] = [head_checks()]
    code, out = wait("pr", "5", "--seconds", "0")
    assert code == 3 and "no checks reported" in out


def test_unreadable_is_its_own_answer_and_a_blip_is_retried(gh):
    gh["answers"] = ["HTTP 401: Bad credentials"]
    code, out = wait("pr", "5")
    assert code == 4 and "Bad credentials" in out and gh["now"] == 0
    gh["answers"] = [head_checks(check("b", "IN_PROGRESS")), "HTTP 503", head_checks(check("b", "SUCCESS"))]
    assert wait("pr", "5")[0] == 0


@pytest.mark.parametrize("refused", [
    {"message": "Bad credentials", "status": "401"},       # `gh api`: the body on stdout
    "HTTP 401: Bad credentials (https://api.github.com/graphql)",   # other gh commands: stderr
])
@pytest.mark.parametrize("args", [("pr", "5"), ("pr", "5", "--merged"), ("run", "7")])
def test_a_refused_sign_in_is_named_and_ends_the_wait(gh, refused, args):
    gh["answers"] = [refused]
    code, out = wait(*args)
    assert code == 4 and "refused this session's sign-in" in out and "not found" not in out
    # The token died during the wait: trying again until the time is up cannot help.
    gh["now"] = 0.0
    going = {"pr": pull(autoMergeRequest={"enabledAt": "x"}) if "--merged" in args else head_checks(check("b", "IN_PROGRESS")),
             "run": {"status": "in_progress", "conclusion": "", "workflowName": "CI", "jobs": []}}[args[0]]
    gh["answers"] = [going, *([pull()] if "--merged" in args else []), refused]
    code, out = wait(*args)
    assert code == 4 and "refused this session's sign-in" in out and gh["now"] in (wait_cli.INTERVAL, wait_cli.MERGE_INTERVAL)


def test_merged_waits_through_the_queue(gh):
    gh["answers"] = [pull(autoMergeRequest={"enabledAt": "x"}), pull(), pull(isInMergeQueue=True),
                     pull(state="MERGED")]
    code, out = wait("pr", "5", "--merged", "--repo", "o/r")
    assert code == 0 and "MERGED" in out
    assert "owner=o" in gh["calls"][0] and "name=r" in gh["calls"][0]


def head_checks(*nodes):
    return pull(commits={"nodes": [{"commit": {"statusCheckRollup": {"contexts": {"nodes": list(nodes)}}}}]})


AUTO = {"autoMergeRequest": {"enabledAt": "x"}}


def test_merged_names_a_failed_check_and_settles_once_a_required_one_failed(gh):
    """Auto-merge stays on after a required check fails, and never merges the PR."""
    lint = {"name": "lint", "conclusion": "FAILURE", "isRequired": False, "detailsUrl": "https://x/job/1"}
    tests = {"context": "ci/tests", "state": "FAILURE", "isRequired": True, "targetUrl": "https://x/job/2"}
    fine = {"name": "types", "conclusion": "SUCCESS", "isRequired": True}
    gh["answers"] = [pull(**AUTO), head_checks(lint, fine)]
    code, out = wait("pr", "5", "--merged", "--seconds", "0")
    assert code == 3 and "FAILURE: lint  https://x/job/1" in out and "types" not in out
    gh["answers"] = [pull(**AUTO), head_checks(lint, tests), pull(**AUTO), head_checks(lint, tests)]
    code, out = wait("pr", "5", "--merged")
    assert code == 1 and "FAILURE (required): ci/tests  https://x/job/2" in out
    assert "will not merge" in out and gh["now"] == wait_cli.INTERVAL


def test_merged_counts_only_the_newest_run_of_a_check(gh):
    """An edited PR runs a check again as a second run; the first one's failure stays listed."""
    def run(conclusion, at):
        return {"name": "check-version", "conclusion": conclusion, "isRequired": True, "startedAt": at}
    old, new = "2026-01-01T00:00:00Z", "2026-01-01T00:05:00Z"
    for later in ("SUCCESS", None):                     # None: the new run is still going
        gh["answers"] = [pull(**AUTO), head_checks(run(later, new), run("FAILURE", old))]
        code, out = wait("pr", "5", "--merged", "--seconds", "0")
        assert code == 3 and "FAILURE" not in out


def test_merged_says_what_auto_merge_is_waiting_for(gh):
    """The same "auto-merge on" line hid a slow check, a CI run that never started and a PR the queue never took."""
    done = {"name": "lint", "conclusion": "SUCCESS", "isRequired": True}
    running = {"name": "guards", "conclusion": None, "isRequired": True}
    pending = {"context": "ci/tests", "state": "PENDING", "isRequired": True}
    gh["answers"] = [pull(**AUTO), head_checks(done, running, pending)]
    code, out = wait("pr", "5", "--merged", "--seconds", "0")
    assert code == 3 and "still running: ci/tests, guards" in out and "no check is running" not in out
    gh["answers"] = [pull(**AUTO), head_checks(done)]
    code, out = wait("pr", "5", "--merged", "--seconds", "0")
    assert code == 3 and "no check is running (1 finished)" in out and "gh pr merge 5 --auto" in out
    gh["answers"] = [pull(**AUTO), head_checks()]
    code, out = wait("pr", "5", "--merged", "--seconds", "0")
    assert code == 3 and "no check has started" in out and "empty commit" in out


def test_merged_says_what_auto_merge_waits_for_through_actions_too(gh):
    runs = {"workflow_runs": [{"name": "Tests", "status": "in_progress", "conclusion": None}]}
    gh["answers"] = [pull(**AUTO), REFUSED, {"headRefOid": "s"}, runs, {"statuses": []}]
    code, out = wait("pr", "5", "--merged", "--seconds", "0")
    assert code == 3 and "still running: Tests" in out


def test_merged_with_a_token_that_may_not_read_checks_names_failed_runs_and_keeps_waiting(gh):
    failed = {"workflow_runs": [{"name": "Tests", "status": "completed", "conclusion": "failure"}]}
    gh["answers"] = [pull(**AUTO), REFUSED, {"headRefOid": "s"}, failed, {"statuses": []}]
    code, out = wait("pr", "5", "--merged", "--seconds", "0")
    assert code == 3 and "FAILURE: Tests" in out
    gh["answers"] = [pull(**AUTO), "HTTP 502"]      # the checks are extra: failing to read them is not news
    code, out = wait("pr", "5", "--merged", "--seconds", "0")
    assert code == 3 and "auto-merge on" in out


def test_merged_names_a_job_that_failed_in_the_queue_and_keeps_waiting(gh):
    """The queue may test the PR again, so a failure there is told, not settled."""
    def queued(*nodes):
        return pull(isInMergeQueue=True, mergeQueueEntry={"headCommit": {"statusCheckRollup": {
            "contexts": {"nodes": list(nodes)}}}})
    failed = {"name": "Frontend tests (1/2)", "conclusion": "FAILURE", "detailsUrl": "https://x/job/7"}
    fine = {"name": "lint", "conclusion": "SUCCESS", "detailsUrl": "u"}
    gh["answers"] = [queued(fine, failed, {"name": "e2e", "conclusion": None})]
    code, out = wait("pr", "5", "--merged", "--seconds", "0")
    assert code == 3 and "in the merge queue; failed there so far:" in out
    assert "FAILURE in the queue: Frontend tests (1/2)  https://x/job/7" in out
    assert "lint" not in out and "e2e" not in out
    # Nothing failed, or the checks could not be read: the plain state, as before.
    for answers in ([queued(fine)], [pull(isInMergeQueue=True), "HTTP 502"]):
        gh["answers"] = answers
        code, out = wait("pr", "5", "--merged", "--seconds", "0")
        assert code == 3 and "in the merge queue\n" in out


def test_merged_settles_once_the_queue_calls_the_pr_unmergeable(gh):
    """The queue keeps a PR it has given up on until someone takes it out; waiting on it never ends."""
    def queued(state):
        return pull(isInMergeQueue=True, mergeQueueEntry={"state": state, "headCommit": {"statusCheckRollup": {
            "contexts": {"nodes": [{"name": "pytest", "conclusion": "FAILURE", "detailsUrl": "https://x/job/7"}]}}}})
    gh["answers"] = [queued("UNMERGEABLE")]
    code, out = wait("pr", "5", "--merged")
    assert code == 1 and "FAILURE in the queue: pytest  https://x/job/7" in out
    assert "take it out of the queue" in out and gh["now"] == wait_cli.INTERVAL
    gh["answers"] = [queued("AWAITING_CHECKS")]
    assert wait("pr", "5", "--merged", "--seconds", "0")[0] == 3


def test_merged_settles_when_the_queue_tests_a_commit_from_before_the_last_push(gh):
    """The queue went on testing the commit from before a fix, failed again, and no check ran on the fix."""
    def queued(tested, last="2026-01-02T10:05:00Z"):
        return pull(isInMergeQueue=True, id="PR_x", commits={"nodes": [{"commit": {"oid": "abcdef0123456", "committedDate": last}}]},
                    mergeQueueEntry={"state": "AWAITING_CHECKS", "headCommit": tested and {"committedDate": tested}})
    gh["answers"] = [queued("2026-01-02T10:00:00Z")]
    code, out = wait("pr", "5", "--merged")
    assert code == 1 and "testing an older commit: abcdef012" in out and gh["now"] == wait_cli.INTERVAL
    steps = [out.index(s) for s in ('dequeuePullRequest(input:{id:"PR_x"}', "canopy wait pr 5", "gh pr merge 5 --auto")]
    assert steps == sorted(steps)
    # Built after the last push, or not built yet: the queue is doing its job.
    for tested in ("2026-01-02T10:09:00Z", None):
        gh["answers"] = [queued(tested)]
        code, out = wait("pr", "5", "--merged", "--seconds", "0")
        assert code == 3 and "older commit" not in out


def test_merged_stops_when_nothing_will_merge_it(gh):
    gh["answers"] = [pull()]
    code, out = wait("pr", "5", "--merged")
    assert code == 1 and "nothing will merge it" in out and gh["now"] == wait_cli.INTERVAL
    gh["answers"] = [pull(state="CLOSED")]
    assert wait("pr", "5", "--merged")[0] == 1


def test_a_pr_the_queue_dropped_names_the_job_that_failed_there(gh):
    event = {"createdAt": "2026-01-02T03:04:05Z", "reason": "failed_checks", "beforeCommit": {"statusCheckRollup": {
        "contexts": {"nodes": [{"name": "lint", "conclusion": "SUCCESS", "detailsUrl": "u1"}, {},
                               {"name": "pytest (2/3)", "conclusion": "FAILURE", "detailsUrl": "https://x/job/9"}]}}}}
    gh["answers"] = [pull(timelineItems={"nodes": [event]})]
    code, out = wait("pr", "5", "--merged")
    assert code == 1 and "dropped it at 2026-01-02T03:04:05Z: failed_checks" in out
    assert "FAILURE in the queue: pytest (2/3)  https://x/job/9" in out and "lint" not in out
    # A PR in the queue is not told of a drop. A drop with no checks to show still gives its reason.
    gh["answers"] = [pull(isInMergeQueue=True, timelineItems={"nodes": [event]})]
    assert "dropped" not in wait("pr", "5", "--merged", "--seconds", "0")[1]
    gh["answers"] = [pull(timelineItems={"nodes": [{"createdAt": "t", "reason": "manual", "beforeCommit": None}]})]
    assert "dropped it at t: manual" in wait("pr", "5", "--merged")[1]


def test_run(gh):
    def run(status, conclusion):
        return {"status": status, "conclusion": conclusion, "workflowName": "deploy",
                "jobs": [{"name": "ship", "status": status, "conclusion": conclusion}]}
    gh["answers"] = [run("in_progress", ""), run("completed", "success")]
    assert wait("run", "99")[0] == 0
    gh["answers"] = [run("completed", "failure")]
    code, out = wait("run", "99")
    assert code == 1 and "failure: ship" in out


def test_a_cancelled_run_names_the_newer_run_that_took_its_place(gh):
    """GitHub keeps one waiting run per concurrency group: queueing another cancels it. The change
    may ship with that one, so say which to wait on."""
    run = {"status": "completed", "conclusion": "cancelled", "workflowName": "deploy", "workflowDatabaseId": 7,
           "headBranch": "main", "jobs": []}

    def other(id_, status, conclusion):
        return {"databaseId": id_, "status": status, "conclusion": conclusion, "headSha": "abcdef1234567"}
    newer = [other(103, "queued", ""), other(102, "in_progress", ""), other(101, "completed", "cancelled"),
             other(99, "completed", "cancelled"), other(98, "completed", "success")]
    gh["answers"] = [run, newer]
    code, out = wait("run", "99", "--repo", "o/r")
    assert code == 1 and "run 102 (in_progress, commit abcdef123)" in out and "canopy wait run 102" in out
    assert "103" not in out and "98" not in out
    gh["answers"] = [run, newer[2:]]
    assert "canopy wait run" not in wait("run", "99")[1]
    gh["answers"] = [run, "HTTP 500"]
    code, out = wait("run", "99")
    assert code == 1 and "cancelled" in out


def test_gh_style_repo_and_timeout_flags_mean_repo_and_seconds(gh):
    """`-R` (as gh spells it) and `--timeout` are what agents type first; both work."""
    gh["answers"] = [head_checks(check("a", "SUCCESS"))]
    code, out = wait("pr", "5", "-R", "o/r", "--timeout", "0")
    assert code == 0 and "SUCCESS: 1" in out
    assert {"owner=o", "name=r"} <= set(gh["calls"][0]) and gh["now"] == 0


REFUSED = "GraphQL: Resource not accessible by personal access token (statusCheckRollup)"


def test_a_token_that_may_not_read_checks_reads_actions_runs_and_statuses_instead(gh):
    """A fine-grained PAT cannot be given Checks, so the rollup is always refused for it."""
    head = {"headRefOid": "abc123"}
    running = {"workflow_runs": [{"name": "Tests", "status": "in_progress", "conclusion": None}]}
    done = {"workflow_runs": [{"name": "Tests", "status": "completed", "conclusion": "success"},
                              {"name": "Lint", "status": "completed", "conclusion": "skipped"}]}
    no_status = {"statuses": []}
    gh["answers"] = [REFUSED, head, running, no_status, REFUSED, head, done, no_status]
    code, out = wait("pr", "5", "--repo", "o/r")
    assert code == 0 and "from Actions runs" in out and "SUCCESS: 1" in out
    assert ["api", "repos/o/r/actions/runs?head_sha=abc123&per_page=100"] == gh["calls"][2][1:]


def test_statuses_the_token_may_not_read_are_said_to_be_unread(gh):
    """A failed status would be behind that refusal, so the answer may not claim to have read them."""
    gh["answers"] = [REFUSED, {"headRefOid": "s"},
                     {"workflow_runs": [{"name": "Tests", "status": "completed", "conclusion": "success"}]},
                     {"message": "Resource not accessible by personal access token", "status": "403"}]
    code, out = wait("pr", "5", "--seconds", "0")
    assert code == 0 and "may not read check runs or commit statuses" in out and "+ commit statuses" not in out


def test_through_actions_a_failed_run_or_status_is_bad(gh):
    gh["answers"] = [REFUSED, {"headRefOid": "s"},
                     {"workflow_runs": [{"name": "Tests", "status": "completed", "conclusion": "failure"}]},
                     {"statuses": [{"context": "ci/x", "state": "success"}]}]
    code, out = wait("pr", "5", "--seconds", "0")
    assert code == 1 and "FAILURE: 1  (Tests)" in out


def test_through_actions_no_runs_is_never_good(gh):
    gh["answers"] = [REFUSED, {"headRefOid": "s"}, {"workflow_runs": []}, {"statuses": []}]
    code, out = wait("pr", "5", "--seconds", "0")
    assert code == 3 and "no checks reported" in out


MINE, OLDER, NEWER = "a" * 40, "b" * 40, "c" * 40


@pytest.fixture
def deploys(gh, monkeypatch):
    """GitHub with pull request seven merged as MINE. `runs` is one listing per read (the last repeats); `every` is what the
    listing of all branches says, when it says something else; `ships` is the commit a run's log says it ships."""
    state = {"runs": [[]], "ships": {}, "pr": {"state": "MERGED", "mergeCommit": {"oid": MINE},
                                              "mergedAt": "2026-12-24T22:31:00Z", "baseRefName": "main"}}

    def run(cmd, **kw):
        path = cmd[-1]
        if cmd[1] == "pr":
            out = state["pr"]
        elif cmd[1] == "run" and "--branch" not in cmd:
            out = state.get("every", state["last"])
            if isinstance(out, str):
                return subprocess.CompletedProcess(cmd, 1, "", out)
        elif cmd[1] == "run":
            out = state["last"] = state["runs"].pop(0) if len(state["runs"]) > 1 else state["runs"][0]
        elif "/compare/" in path:
            out = state["compare"] if "compare" in state and (state.get("compare_of") or path) in path else {"status": "ahead" if f"{MINE}...{NEWER}" in path else "behind"}
        elif path.endswith("/logs"):
            if "log" in state:
                return subprocess.CompletedProcess(cmd, *state["log"])
            if state.get("no_log", 0) > 0:
                state["no_log"] -= 1
                return subprocess.CompletedProcess(cmd, 1, "", "gh: Not Found (HTTP 404)")
            sha = state["ships"].get(int(path.split("/")[-2]), "")
            return subprocess.CompletedProcess(cmd, 0, f"x\nDeploying main tip {sha}.\n", "")
        else:
            id_ = int(path.split("/")[-2])
            if isinstance(state.get("jobs"), str):
                return subprocess.CompletedProcess(cmd, 1, "", state["jobs"])
            out = state.get("jobs") or {"jobs": [{"id": id_, "status": "completed" if id_ in state["ships"] else "in_progress"}]}
        return subprocess.CompletedProcess(cmd, 0, json.dumps(out), "")

    monkeypatch.setattr(wait_cli.subprocess, "run", run)
    return state


def deploy_run(id_, status, conclusion="", sha=OLDER, updated="2026-12-24T22:50:00Z"):
    return {"databaseId": id_, "status": status, "conclusion": conclusion, "headSha": sha, "updatedAt": updated}


def test_a_deploy_wait_follows_the_change_through_a_replaced_run(deploys):
    """The rollout under way started before the merge, and the run that carried the change was replaced."""
    before = deploy_run(1, "in_progress")
    deploys["ships"] = {1: OLDER}
    deploys["runs"] = [[before, deploy_run(2, "pending", sha=NEWER)],
                       [before, deploy_run(2, "completed", "cancelled", sha=NEWER), deploy_run(3, "pending", sha=NEWER)],
                       [deploy_run(1, "completed", "success"), deploy_run(3, "completed", "success", sha=NEWER)]]
    code, out = wait("deploy", "7", "-R", "o/r")
    assert code == 0 and "run 3 deployed it" in out


def test_a_deploy_requested_before_the_merge_counts_when_its_log_says_it_ships_it(deploys):
    deploys["runs"], deploys["ships"] = [[deploy_run(1, "completed", "success")]], {1: NEWER}
    assert wait("deploy", "7", "-R", "o/r")[0] == 0


def test_a_deploy_that_started_without_the_change_never_counts(deploys):
    deploys["runs"], deploys["ships"] = [[deploy_run(1, "completed", "success")]], {1: OLDER}
    code, out = wait("deploy", "7", "-R", "o/r")
    assert code == 1 and "start a deploy" in out and "run 1" not in out


@pytest.mark.parametrize("ended, code, says", [("2026-12-24T22:49:00Z", 0, "run 1 deployed it"),
                                               ("2026-12-24T20:00:00Z", 1, "start a deploy")])
def test_a_deploy_whose_log_cannot_be_read_yet_is_not_said_to_lack_the_change(deploys, monkeypatch, ended, code, says):
    """A good deploy was reported as none carrying the change. A log missing long after the end stays missing."""
    monkeypatch.setattr(wait_cli, "_now", lambda: datetime(2026, 12, 24, 22, 50, tzinfo=timezone.utc))
    deploys["pr"]["mergedAt"] = "2026-12-24T19:00:00Z"
    deploys["runs"], deploys["ships"], deploys["no_log"] = [[deploy_run(1, "completed", "success", updated=ended)]], {1: NEWER}, 2
    got, out = wait("deploy", "7", "-R", "o/r")
    assert (got, says in out) == (code, True), out


GOOD = deploy_run(3, "completed", "success", sha=MINE)


@pytest.mark.parametrize("by_branch, every", [
    ([], [GOOD]),                                                                               # listed late
    ([deploy_run(2, "completed", "success", sha=OLDER, updated="2026-12-24T20:00:00Z")], [GOOD]),
    ([deploy_run(4, "completed", "cancelled", sha=MINE)], [GOOD, deploy_run(4, "completed", "cancelled", sha=MINE)]),
    ([], [{**GOOD, "headSha": NEWER}]),                                                         # a later commit that has it
    ([deploy_run(2, "completed", "failure", sha=MINE)], [deploy_run(2, "in_progress", sha=MINE), GOOD])])
def test_a_good_deploy_that_one_listing_left_out_is_found(deploys, by_branch, every):
    """A deploy of exactly the merged commit had ended well three minutes before, and one read said that no run carries it."""
    deploys["runs"], deploys["every"] = [by_branch], every
    code, out = wait("deploy", "7", "-R", "o/r", "--seconds", "0")
    assert code == 0 and "run 3 deployed it" in out and "settled: good" in out


def test_a_run_that_only_the_second_listing_has_and_is_still_going_is_not_settled(deploys):
    deploys["every"] = [deploy_run(3, "in_progress", sha=MINE)]
    code, out = wait("deploy", "7", "-R", "o/r", "--seconds", "0")
    assert code == 3 and "run 3: in_progress, carries it" in out and "not good" not in out


def test_a_run_of_another_branch_never_counts(deploys):
    deploys["every"] = [{**GOOD, "headBranch": "try-it"}]
    assert wait("deploy", "7", "-R", "o/r", "--seconds", "0")[0] == 1


def test_a_second_listing_that_cannot_be_read_is_not_known_yet(deploys):
    deploys["every"] = "HTTP 502"
    code, out = wait("deploy", "7", "-R", "o/r", "--seconds", "0")
    assert code == 3 and "not known yet" in out and "HTTP 502" in out and "start a deploy" not in out and "not good" not in out


def test_a_run_that_is_over_without_saying_how_is_not_settled(deploys):
    deploys["runs"] = [[{**GOOD, "conclusion": ""}]]
    code, out = wait("deploy", "7", "-R", "o/r", "--seconds", "0")
    assert code == 3 and "not good" not in out


def test_a_comparison_github_refused_is_not_a_deploy_without_the_change(deploys):
    deploys["runs"], deploys["compare"] = [[{**GOOD, "headSha": NEWER}]], {"message": "Server Error", "status": "500"}
    code, out = wait("deploy", "7", "-R", "o/r", "--seconds", "0")
    assert code == 3 and "Server Error" in out and "start a deploy" not in out and "gh workflow run" in out


@pytest.mark.parametrize("bad", [{"compare": {"message": "Server Error", "status": "500"}, "compare_of": OLDER},
                                 {"log": (1, "", "gh: HTTP 502")}, {"jobs": "HTTP 502"}])
@pytest.mark.parametrize("where", ["runs", "every"])
def test_a_good_run_wins_over_one_that_cannot_be_read(deploys, bad, where):
    deploys["ships"] = {1: NEWER}
    first = deploy_run(1, "completed", "success")
    deploys["runs"] = [[first, GOOD] if where == "runs" else [first]]
    deploys.update(bad, every=[first, GOOD])
    code, out = wait("deploy", "7", "-R", "o/r", "--seconds", "0")
    assert code == 0 and "run 3 deployed it" in out


def test_a_refused_sign_in_is_said_unless_a_good_run_answers_it(deploys):
    deploys.update(ships={1: NEWER}, log=(1, "", "gh: Bad credentials (HTTP 401)"))
    deploys["runs"] = [[deploy_run(1, "completed", "success"), GOOD]]
    assert wait("deploy", "7", "-R", "o/r", "--seconds", "0")[0] == 0
    deploys["runs"] = [[deploy_run(1, "completed", "success")]]
    code, out = wait("deploy", "7", "-R", "o/r", "--seconds", "0")
    assert code == 4 and "sign-in" in out


@pytest.mark.parametrize("bad", [{"log": (1, "", "gh: HTTP 502")}, {"log": (1, "", "gh: Forbidden (HTTP 403)")}, {"log": (0, "", "")},
                                 {"jobs": "HTTP 502"}, {"jobs": {"jobs": []}}, {"jobs": {"message": "Forbidden", "status": "403"}}])
@pytest.mark.parametrize("ended", ["success", "failure"])
def test_a_run_whose_log_cannot_be_read_is_never_said_to_lack_the_change(deploys, bad, ended):
    """However long ago it ended. Nor is it called good, and what to do when it stays unread is said."""
    deploys["ships"] = {1: NEWER}
    deploys["runs"] = [[deploy_run(1, "completed", ended)]]
    deploys.update(bad)
    code, out = wait("deploy", "7", "-R", "o/r", "--seconds", "0")
    assert code == 3 and "not known yet" in out and "gh workflow run" in out and "settled: " not in out


@pytest.fixture
def just_merged(deploys, monkeypatch):
    monkeypatch.setattr(wait_cli, "_now", lambda: datetime(2026, 12, 24, 22, 53, tzinfo=timezone.utc))
    return deploys


@pytest.mark.parametrize("runs", [[], [deploy_run(1, "completed", "cancelled", sha=MINE)],
                                  [deploy_run(1, "completed", "success", updated="2026-12-24T20:00:00Z")]])
def test_no_run_soon_after_the_merge_is_not_known_yet_and_says_what_to_do(gh, just_merged, runs):
    just_merged["runs"] = [runs]
    code, out = wait("deploy", "7", "-R", "o/r", "--seconds", "0")
    assert code == 3 and "not known yet" in out and "canopy deploy 7 --repo o/r" in out and "settled: " not in out
    assert wait("deploy", "7", "-R", "o/r")[0] == 3 and gh["now"] == wait_cli.INTERVAL      # not held to the end of the call


@pytest.mark.parametrize("now, code", [("2026-12-25T00:30:00+00:00", 3), ("2026-12-25T00:32:00+00:00", 1)])
@pytest.mark.parametrize("failed", [False, True])
def test_for_two_hours_after_the_merge_a_missing_run_may_only_be_listed_late(deploys, monkeypatch, now, code, failed):
    """Six of 26 good deploys were over half an hour past the merge when they ended. A failed one may have been tried again."""
    monkeypatch.setattr(wait_cli, "_now", lambda: datetime.fromisoformat(now))
    deploys["runs"] = [[deploy_run(1, "completed", "failure", sha=MINE)] if failed else []]
    got, out = wait("deploy", "7", "-R", "o/r", "--seconds", "0")
    assert got == code and "canopy deploy 7 --repo o/r" in out and "settled: good" not in out
    assert ("run 1: failure, and it carried this change" in out) == failed
    assert ("not known yet" in out) == (code == 3) and ("a newer" in out) == (failed and code == 3)


@pytest.mark.parametrize("status", ["in_progress", "queued"])
@pytest.mark.parametrize("bad", [{"compare": {"message": "Server Error", "status": "500"}}, {"log": (1, "", "gh: HTTP 502")}])
def test_a_deploy_still_going_that_cannot_be_read_is_waited_for_first(deploys, status, bad):
    deploys["runs"], deploys["ships"] = [[deploy_run(1, status)]], {1: NEWER}
    deploys.update(bad)
    code, out = wait("deploy", "7", "-R", "o/r", "--seconds", "0")
    assert code == 3 and "gh workflow run" not in out
    if "compare" in bad or status == "in_progress":
        assert "Wait for that run first: canopy wait run 1 --repo o/r" in out


def test_a_run_over_without_a_conclusion_is_not_known_yet(gh):
    gh["answers"] = [{**RUN, "status": "completed", "conclusion": ""}]
    code, out = wait("run", "7", "--repo", "o/r", "--seconds", "0")
    assert code == 3 and "does not say yet how it ended" in out
    gh["answers"] = [REFUSED, {"headRefOid": "s"}, {"workflow_runs": [{"name": "Tests", "status": "completed", "conclusion": None}]},
                     {"statuses": []}]
    assert wait("pr", "5", "--seconds", "0")[0] == 3


def test_an_ended_run_whose_jobs_are_not_there_yet_may_carry_the_change(deploys, monkeypatch):
    monkeypatch.setattr(wait_cli, "_now", lambda: datetime(2026, 12, 24, 22, 51, tzinfo=timezone.utc))
    deploys["runs"] = [[deploy_run(1, "completed", "success")]]
    code, out = wait("deploy", "7", "-R", "o/r", "--seconds", "0")
    assert code == 3 and "not known yet whether it carries it" in out


def test_a_waiting_deploy_that_has_not_picked_its_commit_is_not_settled(deploys):
    deploys["runs"] = [[deploy_run(1, "queued")]]
    code, out = wait("deploy", "7", "-R", "o/r", "--seconds", "0")
    assert code == 3 and "may carry it" in out


def test_a_failed_deploy_of_the_change_is_named(deploys):
    deploys["runs"] = [[deploy_run(1, "completed", "failure", sha=NEWER)]]
    code, out = wait("deploy", "7", "-R", "o/r")
    assert code == 1 and "run 1: failure" in out


def test_an_unmerged_pr_has_no_deploy_to_wait_for(deploys):
    deploys["pr"] = {**deploys["pr"], "state": "OPEN", "mergeCommit": None, "mergedAt": None}
    assert wait("deploy", "7", "-R", "o/r", "--seconds", "0")[0] == 3


def commit(*nodes, required=(), suites=(), pushed="2026-01-02T10:00:00Z", **pr):
    """An open PR whose base branch requires ``required`` and whose last commit has workflow runs ``suites``: (name, status)."""
    rules = [{"parameters": {"requiredStatusChecks": [{"context": c} for c in required]}}, {"parameters": None}]
    made = [{"createdAt": pushed, "status": status, "workflowRun": {"workflow": {"name": name}}} for name, status in suites]
    # An app's own suite, with no workflow run, stays queued for ever on most commits.
    made.append({"createdAt": pushed, "status": "QUEUED", "workflowRun": None})
    return pull(**{"mergeable": "MERGEABLE", "baseRefName": "main", "createdAt": "2026-01-01T00:00:00Z",
                   "baseRef": {"refUpdateRule": None, "rules": {"nodes": rules}},
                   "commits": {"nodes": [{"commit": {"oid": "abcdef0123456", "checkSuites": {"nodes": made},
                                                     "statusCheckRollup": {"contexts": {"nodes": list(nodes)}}}}]}, **pr})


@pytest.fixture
def minutes_after_push(monkeypatch):
    def at(minutes):
        monkeypatch.setattr(wait_cli, "_now", lambda: wait_cli.datetime(2026, 1, 2, 10, minutes, tzinfo=wait_cli.timezone.utc))
    return at


@pytest.mark.parametrize("args", [(), ("--merged",)])
@pytest.mark.parametrize("auto", [None, {"enabledAt": "x"}])
def test_a_conflicting_pr_is_settled_and_says_so(gh, args, auto):
    """It can never merge, and GitHub starts no CI on it: waiting said "auto-merge on, run this again" for ever."""
    gh["answers"] = [commit(check("scan", "SUCCESS"), mergeable="CONFLICTING", autoMergeRequest=auto)]
    code, out = wait("pr", "5", *args)
    assert code == 1 and "conflicts with main" in out and gh["now"] <= wait_cli.INTERVAL


def test_not_known_to_be_free_of_conflicts_is_not_good_yet(gh):
    gh["answers"] = [commit(check("scan", "SUCCESS"), mergeable="UNKNOWN"), commit(check("scan", "SUCCESS"))]
    code, out = wait("pr", "5")
    assert code == 0 and gh["now"] == wait_cli.INTERVAL


def test_never_good_while_a_workflow_run_is_queued(gh):
    """The quick checks finished before the main workflow's run had made any of its own."""
    gh["answers"] = [commit(check("scan", "SUCCESS"), suites=[("CodeQL", "COMPLETED"), ("CI", "QUEUED")])]
    code, out = wait("pr", "5", "--seconds", "0")
    assert code == 3 and "still running: CI (workflow run not finished)" in out and "CodeQL" not in out
    gh["answers"] = [commit(check("scan", "SUCCESS"), suites=[("CodeQL", "COMPLETED"), ("CI", "COMPLETED")])]
    assert wait("pr", "5", "--seconds", "0")[0] == 0


@pytest.mark.parametrize("args, line", [((), "SUCCESS: 1"), (("--merged",), "a required check never started")])
def test_a_required_check_that_never_appeared_is_named_then_settles(gh, minutes_after_push, args, line):
    scanned = commit(check("scan", "SUCCESS"), required=["Backend tests", "scan"], suites=[("CodeQL", "COMPLETED")], **AUTO)
    gh["answers"] = [scanned]
    minutes_after_push(5)
    code, out = wait("pr", "5", *args, "--seconds", "0")
    assert code == 3 and "required checks not started yet: Backend tests\n" in out
    minutes_after_push(6)
    code, out = wait("pr", "5", *args)
    assert code == 1 and "never started on abcdef012: Backend tests." in out and "--allow-empty" in out and line in out


def test_a_required_check_a_running_workflow_has_yet_to_make_is_waited_for(gh, minutes_after_push):
    minutes_after_push(50)
    gh["answers"] = [commit(check("lint", "IN_PROGRESS"), required=["all green"], suites=[("CI", "IN_PROGRESS")])]
    code, out = wait("pr", "5", "--seconds", "0")
    assert code == 3 and "not started yet: all green" in out


def test_a_merged_pr_is_not_asked_for_checks_its_base_requires_now(gh, minutes_after_push):
    minutes_after_push(50)
    gh["answers"] = [commit(check("lint", "SUCCESS"), required=["new"], state="MERGED", mergeable="UNKNOWN")]
    assert wait("pr", "5", "--seconds", "0")[0] == 0


@pytest.mark.parametrize("state, conclusion, required, want", [
    ("MERGED", "CANCELLED", False, 0),      # a review app's check: merging ends it
    ("MERGED", "CANCELLED", True, 1),
    ("MERGED", "FAILURE", False, 1),
    ("OPEN", "CANCELLED", False, 1),
])
def test_an_optional_check_cancelled_by_the_merge_does_not_make_it_bad(gh, state, conclusion, required, want):
    """A merged PR was "settled: not good" because a review app's check was cancelled when it merged."""
    review = {**check("Review app", conclusion), "isRequired": required}
    gh["answers"] = [commit(check("tests", "SUCCESS"), review, state=state)]
    code, out = wait("pr", "5", "--seconds", "0")
    assert code == want and f"{conclusion}: 1  (Review app)" in out
    assert ("merged without it" in out) == (want == 0)
    if want == 0:       # another workflow's check of the same name still counts
        other = {**check("Review app", "FAILURE"), "checkSuite": {"workflowRun": {"event": "push", "workflow": {"name": "CI"}}}}
        gh["answers"] = [commit(review, other, state=state)]
        assert wait("pr", "5", "--seconds", "0")[0] == 1


def test_same_named_checks_of_two_workflows_both_count(gh):
    def lint(conclusion, workflow, at):
        return {"name": "lint", "conclusion": conclusion, "startedAt": at,
                "checkSuite": {"workflowRun": {"event": "pull_request", "workflow": {"name": workflow}}}}
    gh["answers"] = [head_checks(lint("FAILURE", "A", "2026-01-01T00:00:00Z"), lint("SUCCESS", "B", "2026-01-01T00:01:00Z"))]
    assert wait("pr", "5", "--seconds", "0")[0] == 1


def test_checks_beyond_the_first_page_still_count(gh):
    pr = head_checks(check("a", "SUCCESS"))
    rollup = pr["data"]["repository"]["pullRequest"]["commits"]["nodes"][0]["commit"]["statusCheckRollup"]
    rollup["contexts"]["totalCount"], rollup["state"] = 101, "PENDING"
    gh["answers"] = [pr]
    assert wait("pr", "5", "--seconds", "0")[0] == 3
    rollup["state"] = "FAILURE"
    assert wait("pr", "5", "--seconds", "0")[0] == 1


def test_a_graphql_refusal_of_the_checks_reads_actions_too(gh):
    """`gh api graphql` prints the refusal beside a null rollup, which is not a PR with no checks."""
    refused = {**commit(), "errors": [{"message": "Resource not accessible by personal access token"}]}
    gh["answers"] = [refused, {"headRefOid": "s"},
                     {"workflow_runs": [{"name": "Tests", "status": "completed", "conclusion": "success"}]}, {"statuses": []}]
    code, out = wait("pr", "5", "--seconds", "0")
    assert code == 0 and "from Actions runs" in out


def test_a_github_app_refused_the_checks_reads_actions_too(gh):
    """GitHub words an App's refusal differently, and leaves null in the lists for what it may not read."""
    refused = {**commit(), "errors": [{"message": "Resource not accessible by integration"}]}
    refused["data"]["repository"]["pullRequest"]["commits"]["nodes"][0]["commit"]["checkSuites"] = {"nodes": [None]}
    gh["answers"] = [refused, {"headRefOid": "s"},
                     {"workflow_runs": [{"name": "Tests", "status": "completed", "conclusion": "success"}]}, {"statuses": []}]
    code, out = wait("pr", "5", "--seconds", "0")
    assert code == 0 and "from Actions runs" in out


@pytest.mark.parametrize("who", ["personal access token", "integration"])
def test_a_token_that_may_not_read_actions_either_says_so_and_not_that_there_is_no_ci(gh, who):
    """`gh api` prints a refusal as JSON on stdout: read as an answer it was a PR with no checks."""
    said = f"Resource not accessible by {who}"
    gh["answers"] = [f"GraphQL: {said}", {"headRefOid": "s"}, {"message": said, "status": "403"}]
    code, out = wait("pr", "5", "--seconds", "0")
    assert code != 0 and said in out and "no checks reported" not in out


@pytest.mark.parametrize("refused", [
    {"errors": [{"type": "RATE_LIMITED", "message": "API rate limit already exceeded for user ID 1."}]},   # GraphQL
    {"message": "API rate limit exceeded for user ID 1.", "status": "403"},                                # REST
    "gh: API rate limit exceeded for user ID 1. (HTTP 403)",
])
@pytest.mark.parametrize("args", [("pr", "5"), ("pr", "5", "--merged"), ("run", "7")])
def test_a_used_up_limit_is_named_with_its_reset_time_and_ends_the_wait(gh, refused, args):
    gh["answers"] = [refused, {"resources": {"core": {"limit": 5000, "remaining": 0, "reset": 1},
                                             "graphql": {"limit": 5000, "remaining": 0, "reset": 1767348840}}}]
    code, out = wait(*args)
    assert code == 4 and "`graphql` limit is used up" in out and "resets at 10:14 UTC" in out and gh["now"] == 0
    gh["answers"] = [refused, "HTTP 502"]
    assert "short-term limit" in wait(*args)[1]


def test_a_long_wait_reads_less_often(gh):
    gh["answers"] = [head_checks(check("b", "IN_PROGRESS"))]
    assert wait("pr", "5")[0] == 3 and gh["now"] == wait_cli.DEFAULT_WAIT and len(gh["calls"]) == 11
    gh["answers"], gh["calls"], gh["now"] = [pull(isInMergeQueue=True)], [], 0.0
    assert wait("pr", "5", "--merged")[0] == 3 and gh["now"] == wait_cli.DEFAULT_WAIT
    assert len(gh["calls"]) == 12           # six looks, each at the PR and at the queue


LIMITS = {"resources": {"core": {"limit": 5000, "remaining": 4000, "reset": 1},
                        "graphql": {"limit": 5000, "remaining": 0, "reset": 1767348840}}}


@pytest.fixture
def rest_only(gh, monkeypatch):
    """GitHub with the GraphQL allowance used up: `gh pr` and `gh api graphql` are refused, REST answers from a table."""
    run = {"id": 9, "name": "CI", "event": "pull_request", "status": "completed", "check_suite_id": 1,
           "created_at": "2026-01-02T10:00:00Z"}
    rest = {
        "rate_limit": LIMITS,
        "repos/o/r/pulls/5": {"state": "open", "draft": False, "merged_at": None, "mergeable": True, "mergeable_state": "clean",
                              "auto_merge": None, "base": {"ref": "main"}, "head": {"sha": "abcdef0123456"}, "merge_commit_sha": "x",
                              "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-02T10:00:00Z"},
        "repos/o/r/rules/branches/main": [{"type": "required_status_checks", "parameters": {
            "required_status_checks": [{"context": "tests"}]}}, {"type": "merge_queue"}],
        "repos/o/r/branches/main": {"protection": {"required_status_checks": {"contexts": []}}},
        "repos/o/r/git/matching-refs/heads/gh-readonly-queue/main/pr-5-": [],
        "repos/o/r/actions/runs": {"workflow_runs": [run]},
        "repos/o/r/commits/abcdef0123456/status": {"statuses": []},
        "repos/o/r/commits/abcdef0123456/check-runs": {"check_runs": [
            {"name": "tests", "status": "completed", "conclusion": "success", "started_at": "2026-01-02T10:00:00Z",
             "html_url": JOB + "2", "check_suite": {"id": 1}}]},
    }

    def answer(cmd, **kw):
        path = cmd[-1].split("?")[0]
        if cmd[1] == "pr" or "graphql" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "GraphQL: API rate limit already exceeded for user ID 1.")
        out = rest.get(path, {"message": "Not Found", "status": "404"})
        return subprocess.CompletedProcess(cmd, 0, json.dumps(out), "")

    monkeypatch.setattr(wait_cli.subprocess, "run", answer)
    monkeypatch.setattr(wait_cli, "_now", lambda: wait_cli.datetime(2026, 1, 2, 10, 1, tzinfo=wait_cli.timezone.utc))
    return rest


def once(*args):
    return wait(*args, "--repo", "o/r", "--seconds", "0")


def test_checks_are_read_over_rest_once_graphql_is_used_up(rest_only):
    code, out = once("pr", "5")
    assert code == 0 and "SUCCESS: 1" in out and "read over REST" in out and "10:14 UTC" in out
    [check_run] = rest_only["repos/o/r/commits/abcdef0123456/check-runs"]["check_runs"]
    check_run["conclusion"] = "failure"
    code, out = once("pr", "5")
    assert code == 1 and f"FAILURE (required): tests  {JOB}2" in out
    check_run.update(status="in_progress", conclusion=None)
    assert once("pr", "5")[0] == 3


def test_over_rest_a_check_that_is_missing_or_unread_is_never_good(rest_only):
    rest_only["repos/o/r/commits/abcdef0123456/check-runs"] = {"check_runs": []}
    code, out = once("pr", "5")
    assert code == 3 and "required checks not started yet: tests" in out
    rest_only["repos/o/r/commits/abcdef0123456/check-runs"] = {"message": "Server Error", "status": "502"}
    assert once("pr", "5")[0] == 4
    rest_only["repos/o/r/commits/abcdef0123456/check-runs"] = {"message": "Resource not accessible by personal access token",
                                                             "status": "403"}
    rest_only["repos/o/r/actions/runs"]["workflow_runs"][0]["conclusion"] = "success"
    code, out = once("pr", "5")
    assert code == 0 and "from Actions runs" in out


def test_over_rest_a_queued_workflow_and_a_second_page_count(rest_only):
    rest_only["repos/o/r/actions/runs"]["workflow_runs"].append(
        {"id": 10, "name": "Slow", "event": "pull_request", "status": "queued", "check_suite_id": 2, "created_at": "2026-01-02T10:00:00Z"})
    code, out = once("pr", "5")
    assert code == 3 and "Slow (workflow run not finished)" in out


def test_a_merge_is_read_over_rest_too(rest_only):
    pr = rest_only["repos/o/r/pulls/5"]
    events = rest_only["repos/o/r/issues/5/events"] = [{"event": "added_to_merge_queue", "created_at": "2026-01-02T10:00:00Z"}]
    code, out = once("pr", "5", "--merged")         # waiting in line: no branch is made for it yet
    assert code == 3 and "in the merge queue" in out and "not known" in out
    events.append({"event": "removed_from_merge_queue", "created_at": "2026-01-02T10:01:00Z"})
    code, out = once("pr", "5", "--merged")
    assert code == 1 and "nothing will merge it" in out and "dropped it at 2026-01-02T10:01:00Z" in out and "not known" in out
    del rest_only["repos/o/r/issues/5/events"]      # REST cannot tell: neither is claimed
    code, out = once("pr", "5", "--merged")
    assert code == 3 and "could not be read" in out and "whether it is in the merge queue is not known" in out
    rest_only["repos/o/r/pulls/5"]["draft"] = True
    code, out = once("pr", "5", "--merged")
    assert code == 1 and "nothing will merge it" in out
    rest_only["repos/o/r/pulls/5"]["draft"] = False
    rest_only["repos/o/r/git/matching-refs/heads/gh-readonly-queue/main/pr-5-"] = [{"ref": "x"}]
    code, out = once("pr", "5", "--merged")
    assert code == 3 and "in the merge queue" in out and "may be" not in out
    rest_only["repos/o/r/git/matching-refs/heads/gh-readonly-queue/main/pr-5-"] = []
    pr["auto_merge"] = {"merge_method": "squash"}
    assert "auto-merge on" in once("pr", "5", "--merged")[1]
    pr.update(mergeable=False, mergeable_state="dirty")
    assert once("pr", "5", "--merged")[0] == 1
    pr.update(state="closed", merged_at="2026-01-02T10:00:00Z")
    code, out = once("pr", "5", "--merged")
    assert code == 0 and "MERGED" in out


def test_without_a_queue_nothing_merges_an_open_pr_over_rest_either(rest_only):
    rest_only["repos/o/r/rules/branches/main"].pop()
    code, out = once("pr", "5", "--merged")
    assert code == 1 and "nothing will merge it" in out


def test_an_open_pr_never_queued_is_not_waiting_over_rest(rest_only):
    rest_only["repos/o/r/issues/5/events"] = [{"event": "labeled", "created_at": "2026-01-02T10:00:00Z"}]
    code, out = once("pr", "5", "--merged")
    assert code == 1 and "nothing will merge it" in out and "may be" not in out and "read over REST" in out


def test_wake_without_a_repo_needs_no_graphql(rest_only, web):
    for path in list(rest_only):
        rest_only[path.replace("repos/o/r", "repos/{owner}/{repo}")] = rest_only[path]
    rest_only["repos/{owner}/{repo}"] = {"full_name": "o/r", "url": "x"}
    rest_only["repos/{owner}/{repo}/git/matching-refs/heads/gh-readonly-queue/main/pr-5-"] = [{"ref": "x"}]
    code, out = wait("pr", "5", "--merged", "--wake")
    assert code == 3 and "End your turn." in out and web["asked"][0][2]["repo"] == "o/r"


def test_a_pr_that_is_not_there_is_unreadable_over_rest(rest_only):
    code, out = once("pr", "6")
    assert code == 4 and "Not Found" in out


def test_what_only_graphql_can_do_names_the_rest_way(rest_only):
    with pytest.raises(wait_cli.RateLimited, match=r"resets at 10:14 UTC.*gh api repos/OWNER/REPO/pulls "):
        wait_cli._pull_request("query{}", 5, "o/r")


JOB = "https://github.com/o/r/actions/runs/1/job/"


@pytest.fixture
def logs(gh, monkeypatch):
    """Job logs by id, as `gh api` prints them; any other id has none yet."""
    by_job, answer = {}, wait_cli.subprocess.run

    def run(cmd, **kw):
        if not cmd[-1].endswith("/logs"):
            return answer(cmd, **kw)
        assert "--allow-escape-sequences" in cmd
        log = by_job.get(cmd[-1].split("/")[-2])
        return subprocess.CompletedProcess(cmd, 0 if log else 1, log or "", "HTTP 404")
    monkeypatch.setattr(wait_cli.subprocess, "run", run)
    return by_job


def log(*lines):
    return "".join(f"2026-01-02T10:00:00.1234567Z {line}\n" for line in lines)


def test_a_bad_verdict_prints_the_failing_tests_of_its_failed_jobs(gh, logs):
    logs["11"] = log("collected 2 items", "\x1b[31mFAILED\x1b[0m tests/test_a.py::test_x - assert 1 == 2",
                     "##[error]Process completed with exit code 1.")
    failed = {**check("pytest", "FAILURE"), "detailsUrl": JOB + "11"}
    fine = {**check("lint", "SUCCESS"), "detailsUrl": JOB + "12"}
    gh["answers"] = [head_checks(failed, fine)]
    code, out = wait("pr", "5")
    assert code == 1 and "job 11 says:\n  FAILED tests/test_a.py::test_x - assert 1 == 2\n" in out and "job 12" not in out
    gh["answers"] = [{"status": "completed", "conclusion": "failure", "workflowName": "CI", "jobs": [
        {"name": "pytest", "status": "completed", "conclusion": "failure", "url": JOB + "11"}]}]
    assert "FAILED tests/test_a.py::test_x" in wait("run", "9")[1]
    # A log GitHub will not hand over never changes the verdict.
    logs.clear()
    code, out = wait("run", "9")
    assert code == 1 and "no log to read" in out


def test_failure_lines_without_a_test_name():
    exited = "##[error]Process completed with exit code 1."
    assert wait_cli.failure_lines(log("setup", "##[error]a.py is too long", exited)) == ["##[error]a.py is too long"]
    assert wait_cli.failure_lines(log("setup", "", "boom", exited, "Post job cleanup")) == ["setup", "boom"]
    many = wait_cli.failure_lines(log(*(f"FAILED t.py::t{i}" for i in range(20))))
    assert len(many) == wait_cli.MAX_LINES + 1 and many[-1] == "... and 8 more"


@pytest.mark.parametrize("suites", [None, [], [("CodeQL", "COMPLETED")]])      # None: not even an app's own suite
def test_no_checks_long_after_the_push_settles_instead_of_run_it_again(gh, minutes_after_push, suites):
    """Nothing was going to change, yet every call said "run this again"."""
    bare = commit(suites=suites or [], updatedAt="2026-01-02T10:00:00Z")
    if suites is None:
        bare["data"]["repository"]["pullRequest"]["commits"]["nodes"][0]["commit"]["checkSuites"]["nodes"].clear()
    gh["answers"] = [bare]
    minutes_after_push(5)
    assert wait("pr", "5", "--seconds", "0")[0] == 3
    minutes_after_push(6)
    code, out = wait("pr", "5")
    assert code == 1 and "no checks reported" in out and "waiting will not start any" in out
    assert "shipping.md Step 0" in out and gh["now"] == 0


def test_merged_names_a_branch_behind_its_base_unless_a_queue_updates_it(gh):
    behind = {**AUTO, "mergeStateStatus": "BEHIND", "baseRefName": "main"}
    gh["answers"] = [pull(**behind), head_checks(check("a", "SUCCESS"))] * 2
    code, out = wait("pr", "5", "--merged")
    assert code == 1 and "behind main" in out and "gh pr update-branch 5" in out
    gh["answers"] = [pull(**behind, isMergeQueueEnabled=True), head_checks(check("a", "SUCCESS"))]
    code, out = wait("pr", "5", "--merged", "--seconds", "0")
    assert code == 3 and "behind" not in out


# --- `--wake`: end the turn, and canopy starts this conversation again when the PR is settled -------------------

@pytest.fixture
def web(monkeypatch):
    """canopy-web's answer to a wait being set, and what it was asked."""
    from orchestrator import canopy_web
    said = {"asked": [], "answer": {"watching": True, "outcome": "", "expires_at": "2026-01-02T03:04:05Z",
                                    "link": "https://github.com/o/r/pull/5", "note": "End your turn."}}

    def call(method, path, body=None, **kw):
        said["asked"].append((method, path, body))
        if isinstance(said["answer"], Exception):
            raise said["answer"]
        return said["answer"]

    monkeypatch.setattr(canopy_web, "call", call)
    monkeypatch.setenv("CANOPY_AGENT", "helper")
    return said


def test_wake_sets_the_wait_and_says_to_end_the_turn(gh, web):
    gh["answers"] = [pull(isInMergeQueue=True)]
    code, out = wait("pr", "5", "--merged", "--wake", "--repo", "o/r", "--hours", "3")
    assert web["asked"] == [("POST", "/api/canopy-sessions/pull-request-watches",
                             {"repo": "o/r", "number": 5, "until": "merged", "hours": 3})]
    assert code == 3 and "End your turn." in out and "https://github.com/o/r/pull/5" in out
    assert "run this again" not in out and gh["now"] <= wait_cli.INTERVAL


def test_wake_on_a_deploy_names_its_workflow_and_finds_the_repo(gh, web, monkeypatch):
    monkeypatch.setattr(wait_cli, "read_deploy", lambda *a: (None, "run 7: queued"))
    gh["answers"] = [{"full_name": "o/r"}]
    code, _ = wait("deploy", "5", "--wake", "--workflow", "ship.yml")
    assert code == 3 and web["asked"][0][2] == {"repo": "o/r", "number": 5, "until": "deployed",
                                                "workflow": "ship.yml", "hours": 6}


@pytest.mark.parametrize("state,want", [({"state": "MERGED"}, 0), ({}, 1)])   # {}: open, and nothing will merge it
def test_wake_sets_nothing_when_there_is_nothing_to_wait_for(gh, web, state, want):
    gh["answers"] = [pull(**state)]
    assert wait("pr", "5", "--merged", "--wake", "--repo", "o/r")[0] == want and not web["asked"]


def test_wake_refused_says_why_and_to_wait_here(gh, web):
    from orchestrator.canopy_web import CanopyError
    gh["answers"] = [pull(isInMergeQueue=True)]
    web["answer"] = CanopyError('POST /x -> 422: {"detail": "not a public repository"}')
    code, out = wait("pr", "5", "--merged", "--wake", "--repo", "o/r")
    assert code == 3 and "not a public repository" in out and "Do not end the turn" in out and "without --wake" in out and "canopy wait time" in out


def test_wake_settled_meanwhile_is_not_called_waiting(gh, web):
    gh["answers"] = [pull(isInMergeQueue=True)]
    web["answer"] = {"watching": False, "outcome": "merged", "link": "https://github.com/o/r/pull/5", "note": "Go on."}
    code, out = wait("pr", "5", "--merged", "--wake", "--repo", "o/r")
    assert code == 3 and "merged" in out and "Go on." in out and "run this again" in out


def test_wake_is_for_a_merge_or_a_deploy_not_for_checks(gh, web):
    code, out = wait("pr", "5", "--wake", "--repo", "o/r")
    assert code == 2 and "add --merged" in out and not web["asked"]


def test_a_merge_not_settled_yet_names_wake_to_an_agent_only(gh, web, monkeypatch):
    gh["answers"] = [pull(isInMergeQueue=True)]
    assert "canopy wait pr 5 --merged --wake --repo o/r" in wait("pr", "5", "--merged", "--repo", "o/r")[1]
    gh["answers"] = [head_checks(check("b", "IN_PROGRESS"))]
    assert "--wake" not in wait("pr", "5", "--repo", "o/r")[1]           # checks take minutes: wait here
    monkeypatch.setattr("orchestrator.agent_dispatch.in_agent_context", lambda *a: False)
    gh["answers"] = [pull(isInMergeQueue=True)]
    assert "--wake" not in wait("pr", "5", "--merged", "--repo", "o/r")[1]


def test_an_agent_is_told_one_thing_while_a_merge_is_not_settled(gh, web, monkeypatch):
    """It said "run this again" first, so agents did, a dozen times in one turn."""
    gh["answers"] = [pull(isInMergeQueue=True)]
    out = wait("pr", "5", "--merged", "--repo", "o/r")[1]
    assert "--wake" in out and "run this again" not in out and "other work" in out
    monkeypatch.setattr("orchestrator.agent_dispatch.in_agent_context", lambda *a: False)
    assert "run this again" in wait("pr", "5", "--merged", "--repo", "o/r")[1]


@pytest.mark.parametrize("args", [("deploy",), ("deploy", "--wake"), ("pr",), ("pr", "--merged")])
def test_a_workflow_runs_number_is_not_looked_up_as_a_pull_request(gh, args):
    gh["answers"] = ["Could not resolve to a PullRequest"]
    code, out = wait(args[0], "52373950319", *args[1:], "--repo", "o/r")
    assert code == 2 and "canopy wait run 52373950319 --repo o/r" in out and not gh["calls"]


# --- `time`: end the turn, and canopy starts this conversation again then ---------------------------------------

def test_a_time_is_set_and_nothing_after_it_runs(gh, web):
    web["answer"] = {"at": "2026-01-02T03:04:05Z", "note": "End your turn."}
    code, out = wait("time", "15")
    assert web["asked"] == [("POST", "/api/canopy-sessions/wake-up", {"minutes": 15})] and not gh["calls"]
    assert code == 3 and "2026-01-02T03:04:05Z" in out and "End your turn." in out


def test_a_time_taken_back_is_done(gh, web):
    web["answer"] = {"at": None, "note": "No time is set now."}
    code, out = wait("time", "0")
    assert code == 0 and "No time is set" in out


def test_a_time_refused_says_not_to_end_the_turn(gh, web):
    from orchestrator.canopy_web import CanopyError
    web["answer"] = CanopyError('POST /x -> 409: {"detail": "twelve times in a day"}')
    code, out = wait("time", "15")
    assert code == 3 and "twelve times" in out and "Do not end the turn" in out


# --- `plugin`: what is installed on this machine ----------------------------------------------------------------

@pytest.fixture
def installed(tmp_path, monkeypatch):
    """Record a canopy plugin version as this machine's (None: only another plugin is installed)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    registry = tmp_path / ".claude" / "plugins" / "installed_plugins.json"
    registry.parent.mkdir(parents=True)

    def put(version):
        plugins = {"canopy-web@canopy": [{"version": "9.9.9"}]}
        if version:
            plugins["canopy@canopy"] = [{"version": version}]
        registry.write_text(json.dumps({"plugins": plugins}))
    return put


@pytest.mark.parametrize("have,want,code", [("1.2.9", "1.2.9", 0), ("1.2.10", "1.2.9", 0), ("1.2.9", "1.2.10", 3),
                                            (None, "1.2.9", 1)])
def test_plugin_compares_this_machines_version_and_reads_once(gh, installed, have, want, code):
    installed(have)
    got, out = wait("plugin", want)
    assert got == code and f"this machine: {have or 'none installed'}" in out and f"wanted: {want}" in out
    assert not gh["calls"] and gh["now"] == 0


def test_plugin_there_does_not_claim_the_running_session_has_it(installed):
    installed("1.2.9")
    assert "this one included, may still have the hooks" in wait("plugin", "1.2.9")[1]


def test_plugin_not_there_says_to_end_the_turn_not_to_run_it_again_now(installed):
    installed("1.2.9")
    out = wait("plugin", "1.3.0")[1]
    assert "end the turn" in out and "canopy wait plugin 1.3.0" in out and "run this again" not in out


def test_plugin_with_seconds_sees_it_arrive(gh, installed, monkeypatch):
    installed("1.2.9")
    monkeypatch.setitem(wait_cli.wait_until.__kwdefaults__, "sleep", lambda s: installed("1.3.0"))
    assert wait("plugin", "1.3.0", "--seconds", "60")[0] == 0


def bump(version):
    return {"commit": {"message": f"chore: bump version to {version} [skip bump]"}}


MERGED_PR = {"state": "MERGED", "mergeCommit": {"oid": "a" * 40}, "baseRefName": "main"}


@pytest.mark.parametrize("have,code", [("1.2.9", 3), ("1.2.10", 0)])
def test_plugin_for_a_pr_wants_the_first_version_after_its_merge(gh, installed, have, code):
    installed(have)
    gh["answers"] = [MERGED_PR, {"commits": [{"commit": {"message": "Another change (#8)"}}, bump("1.2.10"), bump("1.2.11")]}]
    got, out = wait("plugin", "--for-pr", "7", "--repo", "dimagi-internal/canopy")
    assert got == code and "first in canopy 1.2.10" in out and "wanted: 1.2.10" in out


@pytest.mark.parametrize("answers,code,says", [
    ([MERGED_PR, {"commits": []}], 3, "no version holds it yet"),
    ([{"state": "OPEN"}], 3, "not merged"),
    ([{"state": "CLOSED"}], 1, "not merged"),
    ([MERGED_PR, {"message": "Not Found"}], 4, "Not Found"),
])
def test_plugin_for_a_pr_no_version_holds(gh, installed, answers, code, says):
    installed("1.2.9")
    gh["answers"] = answers
    got, out = wait("plugin", "--for-pr", "7")
    assert got == code and says in out


@pytest.mark.parametrize("args", [(), ("1.2.3", "--for-pr", "7"), ("latest",), ("--for-pr", "7", "--repo", "o/r"),
                                  ("1.2.3", "--wake")])
def test_plugin_refuses_what_it_cannot_answer(installed, args):
    assert wait("plugin", *args)[0] == 2


@pytest.mark.parametrize("option", ["--seconds", "--timeout"])
def test_a_time_over_the_limit_waits_the_limit_and_says_so(gh, option):
    gh["answers"] = [head_checks(check("a", "IN_PROGRESS"))]
    code, out = wait("pr", "5", option, "280")
    assert code == 3 and gh["now"] == wait_cli.MAX_WAIT
    assert "waits at most 270 s a call, not 280" in out


def test_a_time_within_the_limit_or_below_zero_is_taken_as_given(gh):
    gh["answers"] = [head_checks(check("a", "IN_PROGRESS"))]
    code, out = wait("pr", "5", "--seconds", "270")
    assert code == 3 and gh["now"] == 270 and "at most" not in out
    assert wait("pr", "5", "--seconds", "-1")[0] == 2


# --- the commit last pushed: what is read of a PR is about that one, or it is said ------------------------------

@pytest.fixture
def branch(tmp_path, monkeypatch):
    """A real clone on the PR's branch `fix`, one commit pushed; GitHub shows what `github` says. `git` is real."""
    def git(*args):
        r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=tmp_path / "clone",
                           capture_output=True, text=True, check=True)
        return r.stdout.strip()

    origin = tmp_path / "o" / "r.git"
    origin.mkdir(parents=True)
    (tmp_path / "clone").mkdir()
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    git("init", "-q", "-b", "fix")
    git("remote", "add", "origin", str(origin))
    git("commit", "-q", "--allow-empty", "-m", "one")
    git("push", "-q", "origin", "fix")
    monkeypatch.chdir(tmp_path / "clone")
    real, state = subprocess.run, {"git": git, "shows": git("rev-parse", "HEAD"), "checks": "SUCCESS", "now": 0.0,
                                   "compare": None, "seen": set(), "late_until": None, "over": {}, "refused": False}

    def run(cmd, **kw):
        if cmd[0] == "git":
            return real(cmd, **kw)
        if state["late_until"] is not None and state["now"] >= state["late_until"]:
            state["shows"] = git("rev-parse", "HEAD")
        if "/compare/" in cmd[-1]:          # 404: a commit GitHub never had
            sha = cmd[-1].split("...")[1].split("?")[0]
            out = state["compare"] or {"status": "diverged" if sha in state["seen"] else "404"}
        elif cmd[1] == "pr":
            out = {"headRefOid": state["shows"], "headRefName": "fix", "headRepository": {"name": "r"},
                   "headRepositoryOwner": {"login": "o"}, "state": "OPEN", **state["over"]}
        elif "/actions/runs" in cmd[-1]:
            out = {"workflow_runs": [{"name": "Tests", "status": "completed", "conclusion": state["checks"].lower()}]}
        elif cmd[-1].endswith("/status"):
            out = {"statuses": []}
        elif state["refused"]:
            return subprocess.CompletedProcess(cmd, 1, "", REFUSED)
        else:
            out = head_checks(check("tests", state["checks"]))
            out["data"]["repository"]["pullRequest"].update(
                {"headRefOid": state["shows"], "headRefName": "fix", "headRepository": {"nameWithOwner": "O/r"}, **state["over"]})
        return subprocess.CompletedProcess(cmd, 0, json.dumps(out), "")

    monkeypatch.setattr(wait_cli.subprocess, "run", run)
    monkeypatch.setattr(wait_cli.wait_until, "__kwdefaults__", {
        **wait_cli.wait_until.__kwdefaults__, "clock": lambda: state["now"],
        "sleep": lambda s: state.update(now=state["now"] + s)})
    return state


@pytest.mark.parametrize("refused", [False, True])          # True: a token that may not read check runs
def test_green_checks_of_an_older_commit_are_not_good_when_the_push_was_refused(branch, refused):
    branch["refused"] = refused
    assert wait("pr", "5", "--repo", "o/r")[0] == 0
    branch["git"]("commit", "-q", "--allow-empty", "-m", "the fix")
    code, out = wait("pr", "5", "--repo", "o/r")
    assert code == 1 and "SUCCESS: 1" in out and "is not pushed" in out and branch["git"]("rev-parse", "HEAD")[:9] in out
    assert "Push them" in out


@pytest.mark.parametrize("args", [(), ("--merged",)])
@pytest.mark.parametrize("over", [{}, {"state": "MERGED", "mergedAt": "2099-01-01T00:00:00Z", "baseRefName": "main"}])
def test_a_folder_from_before_a_force_push_has_nothing_unpushed(branch, over, args):
    """The branch was rebased elsewhere. "Push them" would have put the old work over the new."""
    git, old = branch["git"], branch["git"]("rev-parse", "HEAD")
    git("commit", "-q", "--amend", "--allow-empty", "-m", "rewritten")
    git("push", "-q", "--force", "origin", "fix")
    git("reset", "-q", "--hard", old)
    branch["seen"] = {old}           # GitHub had this commit once
    branch["compare"], branch["shows"] = {"status": "diverged"}, "f" * 40
    branch["over"] = {**over, "isInMergeQueue": True}
    code, out = wait("pr", "5", "--repo", "o/r", "--seconds", "0", *args)
    assert code == (3 if args and not over else 0), out
    assert "not pushed" not in out and "WITHOUT" not in out


@pytest.mark.parametrize("merged", [False, True])
def test_a_new_commit_on_top_of_an_old_one_never_says_to_push_over_the_newer(branch, merged):
    branch["seen"], branch["shows"] = {branch["git"]("rev-parse", "HEAD")}, "f" * 40
    branch["git"]("commit", "-q", "--allow-empty", "-m", "the fix")
    branch["over"] = {"state": "MERGED", "mergedAt": "2099-01-01T00:00:00Z", "baseRefName": "main"} if merged else {}
    code, out = wait("pr", "5", "--repo", "o/r")
    assert code == 1 and ("WITHOUT 1 of" in out if merged else "Push them" not in out and "don't force" in out), out


@pytest.mark.parametrize("refused", [False, True])
@pytest.mark.parametrize("old, new, want", [("SUCCESS", "SUCCESS", 0), ("FAILURE", "SUCCESS", 0)])
def test_right_after_a_push_the_old_commits_checks_settle_nothing(branch, refused, old, new, want):
    branch["git"]("commit", "-q", "--allow-empty", "-m", "the fix")
    branch["git"]("push", "-q", "origin", "fix")
    branch.update(refused=refused, checks=old)
    code, out = wait("pr", "5", "--repo", "o/r", "--seconds", "0")
    assert code == 3 and "has not taken in the last push" in out and "settled: " not in out
    branch.update(late_until=15, checks=new)
    assert wait("pr", "5", "--repo", "o/r")[0] == want and branch["now"] == 15


def test_a_folder_that_is_behind_elsewhere_or_on_another_branch_changes_nothing(branch):
    branch["shows"] = "f" * 40
    branch["compare"] = {"status": "behind"}            # GitHub merged main in
    assert wait("pr", "5", "--repo", "o/r")[0] == 0
    branch["compare"] = {"status": "diverged"}
    branch["over"] = {"headRepository": {"nameWithOwner": "other/r"}}
    assert wait("pr", "5", "--repo", "o/r")[0] == 0
    branch["over"] = {}
    branch["git"]("switch", "-q", "-c", "next")
    assert wait("pr", "5", "--repo", "o/r")[0] == 0


def test_waiting_for_a_merge_says_what_it_leaves_out_and_goes_on(branch):
    branch["git"]("commit", "-q", "--allow-empty", "-m", "more")
    branch["over"] = {"isInMergeQueue": True}
    code, out = wait("pr", "5", "--repo", "o/r", "--merged", "--seconds", "0")
    assert code == 3 and "in the merge queue" in out and "is not pushed" in out


@pytest.mark.parametrize("args", [(), ("--merged",)])
@pytest.mark.parametrize("refused", [False, True])
def test_merged_without_this_folders_commits_is_not_good(branch, args, refused):
    """A push was refused, the PR merged as it was, and the wait said "settled: good"."""
    branch["refused"] = refused and not args
    branch["over"] = {"state": "MERGED", "mergedAt": "2099-01-01T00:00:00Z", "baseRefName": "main"}
    assert wait("pr", "5", "--repo", "o/r", *args)[0] == 0
    branch["git"]("commit", "-q", "--allow-empty", "-m", "the fix")
    sha = branch["git"]("rev-parse", "--short", "HEAD")
    code, out = wait("pr", "5", "--repo", "o/r", *args)
    assert code == 1 and "merged WITHOUT 1 of this folder's commits" in out and sha in out
    branch["over"]["mergedAt"] = "2020-01-01T00:00:00Z"            # made after the merge: the next change
    assert wait("pr", "5", "--repo", "o/r", *args)[0] == 0


def test_the_base_branch_merged_back_after_the_merge_is_nothing_missing(branch):
    git, first = branch["git"], branch["shows"]
    git("switch", "-q", "-c", "main")
    git("commit", "-q", "--allow-empty", "-m", "somebody else's")
    git("push", "-q", "origin", "main")
    git("switch", "-q", "fix")
    git("merge", "-q", "--no-ff", "-m", "main back", "main")
    git("fetch", "-q", "origin", "+refs/heads/*:refs/remotes/origin/*")
    branch.update(shows=first, over={"state": "MERGED", "mergedAt": "2099-01-01T00:00:00Z", "baseRefName": "main"})
    assert wait("pr", "5", "--repo", "o/r", "--merged")[0] == 0


def test_a_folder_on_no_branch_counts_when_it_is_ahead_of_the_pr(branch):
    git = branch["git"]
    git("switch", "-q", "--detach")
    assert wait("pr", "5", "--repo", "o/r")[0] == 0
    git("commit", "-q", "--allow-empty", "-m", "the fix")
    code, out = wait("pr", "5", "--repo", "o/r")
    assert code == 1 and "is not pushed" in out
    git("push", "-q", "origin", "HEAD:fix")
    code, out = wait("pr", "5", "--repo", "o/r", "--seconds", "0")
    assert code == 3 and "has not taken in the last push" in out
    git("commit", "-q", "--allow-empty", "-m", "the next change")
    git("push", "-q", "origin", "HEAD:refs/heads/next")                        # another PR's, built on this one
    assert wait("pr", "5", "--repo", "o/r")[0] == 0


def test_a_branch_of_another_name_counts_when_it_tracks_the_prs(branch):
    git = branch["git"]
    git("switch", "-q", "-c", "work")
    git("commit", "-q", "--allow-empty", "-m", "the fix")
    assert wait("pr", "5", "--repo", "o/r")[0] == 0                 # the next change, built on this PR
    git("config", "branch.work.merge", "refs/heads/fix")
    assert wait("pr", "5", "--repo", "o/r")[0] == 1


@pytest.mark.parametrize("args", [(), ("--merged",)])
def test_a_conflict_from_the_pr_it_was_built_on_names_the_commands_that_move_it(gh, args):
    """The queue squashed the first PR, and "merge the base branch in" cost the second its checks and half an hour."""
    def commit_of(oid, *prs):
        return {"commit": {"oid": oid, "associatedPullRequests": {"nodes": [{"number": n, "state": s} for n, s in prs]}}}
    conflict = pull(mergeable="CONFLICTING", baseRefName="main")
    gh["answers"] = [conflict, pull(commits={"nodes": [commit_of("a1", (4, "MERGED")), commit_of("a2", (4, "MERGED"), (5, "OPEN")),
                                                       commit_of("b1", (5, "OPEN"), (6, "OPEN"))]})]
    code, out = wait("pr", "5", "--seconds", "0", *args)
    assert code == 1 and "built on #4" in out and "git rebase --onto origin/main a2 " in out and "Merge the base" not in out
    assert "canopy queue restack 5\n" in out
    for commits in ([commit_of("b1", (5, "OPEN"))], [commit_of("a2", (4, "MERGED"))], "HTTP 502"):
        gh["answers"] = [conflict, commits if isinstance(commits, str) else pull(commits={"nodes": commits})]
        code, out = wait("pr", "5", "--seconds", "0", *args)
        assert code == 1 and "Merge the base branch in" in out


# --- what an agent is told at once, and a workflow run to be woken for --------------------------------------------

def _took(id_, minutes):
    return {**deploy_run(id_, "completed", "success", updated=f"2026-12-24T10:{minutes}:00Z"), "createdAt": "2026-12-24T10:00:00Z"}


ANSWER = "If what was asked for already works, answer the person now and name what is still coming."


@pytest.mark.parametrize("args", [("deploy", "7", "--wake"), ("deploy", "7"), ("deploy", "7", "--seconds", "0"), ("pr", "7", "--merged"),
                                  ("pr", "7", "--merged", "--wake"), ("run", "7"), ("run", "7", "--wake"), ("pr", "7")])
@pytest.mark.parametrize("refused", [False, True])
def test_an_unsettled_wait_says_once_to_give_an_answer_that_is_ready(gh, web, monkeypatch, args, refused):
    """Agents held a ready answer until a small follow-up deploy was over."""
    if refused:
        web["answer"] = RuntimeError("not a public repository")
    monkeypatch.setattr(wait_cli, "Deploys", lambda *a: type("D", (), {
        "state": "MERGED", "unlisted": False, "reading": lambda self, w: (None, "run 3: in_progress, carries it"), "left": lambda self: 0})())
    gh["answers"] = [RUN if args[0] == "run" else head_checks(check("b", "IN_PROGRESS")) if args == ("pr", "7") else pull(isInMergeQueue=True)]
    code, out = wait(*args, "--repo", "o/r")
    assert code == 3 and out.count(ANSWER) == 1 and out.startswith(ANSWER), out


def test_the_answer_line_comes_before_the_waiting(gh, web, monkeypatch):
    gh["answers"] = [RUN, {**RUN, "status": "completed", "conclusion": "success"}]
    said = []
    echo = wait_cli.click.echo
    monkeypatch.setattr(wait_cli.click, "echo", lambda text="", **kw: said.append((gh["now"], text)) or echo(text, **kw))
    assert wait("run", "7", "--repo", "o/r")[0] == 0 and said[0] == (0.0, ANSWER) and gh["now"] > 0


@pytest.mark.parametrize("answer, times", [({"at": "2026-01-02T03:04:05Z", "note": "End your turn."}, 1), (RuntimeError("no"), 1),
                                           ({"at": None, "note": "No time is set now."}, 0)])
def test_wait_time_says_it_once_too(gh, web, answer, times):
    web["answer"] = answer
    assert wait("time", "15")[1].count(ANSWER) == times


def test_a_settled_wait_or_a_persons_own_does_not_talk_of_answering(gh, web, monkeypatch):
    gh["answers"] = [{**RUN, "status": "completed", "conclusion": "success"}]
    assert ANSWER not in wait("run", "7", "--repo", "o/r")[1]
    monkeypatch.setattr("orchestrator.agent_dispatch.in_agent_context", lambda *a: False)
    gh["answers"] = [RUN]
    assert ANSWER not in wait("run", "7", "--repo", "o/r", "--seconds", "0")[1]


@pytest.fixture
def slow_deploy(deploys, monkeypatch):
    """Deploys take 17 minutes here, and the one that carries the change was asked for a minute ago."""
    monkeypatch.setattr(wait_cli, "_now", lambda: wait_cli.datetime.fromisoformat("2026-12-24T22:41:00+00:00"))
    monkeypatch.setattr(wait_cli, "_rest", lambda path, repo: {"private": deploys.get("private", False)})
    deploys["mine"] = {**deploy_run(9, "in_progress", sha=NEWER), "createdAt": "2026-12-24T22:40:00Z"}
    deploys["runs"] = [[_took(1, 16), _took(2, 17), _took(3, 25), deploys["mine"]]]
    return deploys


def test_an_agent_is_told_at_once_that_a_deploy_outlasts_the_call(gh, web, slow_deploy, monkeypatch):
    """It waited four minutes to hear "not settled yet", and only then set the wake-up."""
    code, out = wait("deploy", "7", "-R", "o/r")
    assert code == 3 and gh["now"] == 0 and "usually takes 17 minutes" in out and "about 16 to go" in out
    assert "canopy wait deploy 7 --wake --repo o/r" in out and "`canopy wait deploy 7 --repo o/r --seconds 240`" in out
    assert "`canopy wait deploy 7 --workflow x.yml --repo o/r --seconds 240`" in wait("deploy", "7", "-R", "o/r", "--workflow", "x.yml")[1]
    gh["now"] = 0.0
    assert wait("deploy", "7", "-R", "o/r", "--seconds", "240")[0] == 3 and gh["now"] > 200      # asked for: waited
    for change in ({"private": True}, {"runs": [slow_deploy["runs"][0][2:]]},           # no wake-up there; no usual time known
                   {"runs": [[*slow_deploy["runs"][0][:3], {**slow_deploy["mine"], "createdAt": "2026-12-24T22:25:00Z"}]]}):
        gh["now"], before = 0.0, dict(slow_deploy)
        slow_deploy.update(change)
        assert wait("deploy", "7", "-R", "o/r")[0] == 3 and gh["now"] > 200, change
        slow_deploy.update({"private": False, **before})
    gh["now"] = 0.0
    monkeypatch.setattr("orchestrator.agent_dispatch.in_agent_context", lambda *a: False)
    assert wait("deploy", "7", "-R", "o/r")[0] == 3 and gh["now"] > 200


def test_a_deploy_listed_seconds_later_is_told_at_once_too(gh, web, slow_deploy):
    """`canopy deploy 7; canopy wait deploy 7`: the first read had no run yet, so the call was held to its end."""
    listed = slow_deploy["runs"][0]
    slow_deploy["runs"] = [listed[:3], listed]
    code, out = wait("deploy", "7", "-R", "o/r")
    assert code == 3 and gh["now"] == wait_cli.INTERVAL and "about 16 to go" in out


RUN = {"status": "in_progress", "conclusion": "", "workflowName": "Nightly", "workflowDatabaseId": 1, "headBranch": "main", "jobs": []}


def test_a_workflow_run_wakes_too(gh, web):
    """A run of 106 minutes: `--wake` was "No such option", and its result was reported to nobody."""
    gh["answers"] = [RUN]
    code, out = wait("run", "52373950319", "--repo", "o/r", "--wake", "--hours", "3")
    assert code == 3 and "End your turn." in out
    assert web["asked"] == [("POST", "/api/canopy-sessions/workflow-run-watches",
                             {"repo": "o/r", "run_id": 52373950319, "hours": 3})]
    assert "canopy wait run 52373950319 --wake --repo o/r" in wait("run", "52373950319", "--repo", "o/r", "--seconds", "0")[1]
    gh["answers"] = [{**RUN, "status": "completed", "conclusion": "success"}]
    assert wait("run", "52373950319", "--repo", "o/r", "--wake")[0] == 0 and len(web["asked"]) == 1


@pytest.fixture
def unread_checks(gh, monkeypatch):
    """Auto-merge on, a token that may not read check runs, and two attempts of one workflow."""
    state = {"runs": [], "jobs": {}, "required": ["fast checks"], "statuses": []}

    def run(cmd, **kw):
        path = cmd[-1].split("?")[0]
        if "graphql" in cmd:
            if "isMergeQueueEnabled" not in str(cmd):
                return subprocess.CompletedProcess(cmd, 1, "", REFUSED)
            out = pull(**AUTO, baseRefName="main")
        elif cmd[1] == "pr":
            out = {"headRefOid": "s"}
        elif path.endswith("/jobs"):
            out = {"jobs": state["jobs"].get(int(path.split("/")[-2]), [])}
        elif path.endswith("/actions/runs"):
            out = {"workflow_runs": state["runs"]}
        elif "/rules/" in path:
            out = [{"type": "required_status_checks", "parameters": {"required_status_checks": [
                {"context": c} for c in state["required"]]}}]
        else:
            out = {"statuses": state["statuses"]} if path.endswith("/status") else {}
        return subprocess.CompletedProcess(cmd, 0, json.dumps(out), "")

    monkeypatch.setattr(wait_cli.subprocess, "run", run)
    return state


def test_a_required_status_that_failed_settles_too(unread_checks):
    """It said "no check is running" and to switch auto-merge off and on."""
    unread_checks.update(required=["ci/x"], statuses=[{"context": "ci/x", "state": "failure", "target_url": "https://x/9"}])
    code, out = wait("pr", "5", "--repo", "o/r", "--merged")
    assert code == 1 and "FAILURE (required): ci/x  https://x/9" in out and "disable-auto" not in out
    unread_checks["required"] = ["other"]
    assert wait("pr", "5", "--repo", "o/r", "--merged", "--seconds", "0")[0] == 3


def test_a_required_job_that_failed_settles_for_a_token_that_may_not_read_checks(unread_checks):
    """"auto-merge on, run this again", two and three times, on a PR whose required check had failed."""
    job = {"name": "fast checks", "conclusion": "failure", "html_url": "https://x/job/2"}
    going = {"id": 2, "workflow_id": 1, "event": "pull_request", "name": "CI", "status": "in_progress", "conclusion": None}
    failed = {**going, "status": "completed", "conclusion": "failure"}
    for run in (going, failed):
        unread_checks.update(runs=[run], jobs={2: [job, {"name": "e2e", "conclusion": None}]})
        code, out = wait("pr", "5", "--repo", "o/r", "--merged")
        assert code == 1 and "a required check failed" in out and "FAILURE (required): fast checks  https://x/job/2" in out
    unread_checks["required"] = ["other"]                                       # it holds nothing
    assert wait("pr", "5", "--repo", "o/r", "--merged", "--seconds", "0")[0] == 3
    unread_checks["required"] = ["fast checks"]
    unread_checks["runs"] = [failed, {**failed, "id": 3, "conclusion": "success"}]      # run again since, and passed
    assert wait("pr", "5", "--repo", "o/r", "--merged", "--seconds", "0")[0] == 3


# --- the second foreground wait on one merge or deploy, in an agent's turn, sets the wake-up itself -------------------

SESSION = "11111111-2222-3333-4444-555555555555"
HELD = "it did not wait a second time"


@pytest.fixture
def turn(gh, web, tmp_path, monkeypatch):
    """The main conversation of a canopy turn, with a `canopy wait` call that has no answer yet in its transcript."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("CANOPY_TURN_ID", "turn-1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SESSION)
    # Without the variable it is asked here, and would find the turn these tests are run in.
    monkeypatch.setattr("orchestrator.provenance.resolve_parent", lambda *a, **kw: {})
    main_file = tmp_path / ".claude" / "projects" / "-work" / f"{SESSION}.jsonl"
    at = {"now": datetime.now(timezone.utc)}
    monkeypatch.setattr(wait_cli, "_now", lambda: at["now"])

    def now_is(when):       # for GitHub answers with fixed dates
        at["now"] = datetime.fromisoformat(when)
        monkeypatch.setattr(wait_cli, "_now", lambda: at["now"])
        calls(main_file)

    def calls(path, command="canopy wait pr 5 --merged", answered=False, id="t1", **over):
        use = {"type": "tool_use", "id": id, "name": "Bash", "input": {"command": command}}
        rows = [{"timestamp": at["now"].isoformat(), "message": {"content": [use]}, **over}]
        if answered:
            rows.append({"message": {"content": [{"type": "tool_result", "tool_use_id": id}]}})
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))

    calls(main_file)
    gh["answers"] = [pull(isInMergeQueue=True)]
    return {"at": at, "calls": calls, "main": main_file, "helper": main_file.with_suffix("") / "subagents" / "agent-a1.jsonl",
            "web": web, "gh": gh, "now_is": now_is}


def again(turn, *args, after=30):
    """(exit code, what it printed, seconds waited, the waits canopy-web was asked for) of one more call, ``after`` seconds later."""
    turn["gh"]["now"], turn["web"]["asked"][:] = 0.0, []
    turn["at"]["now"] += timedelta(seconds=after)
    code, out = wait(*(args or ("pr", "5", "--merged", "--repo", "o/r")))
    return code, out, turn["gh"]["now"], [body for _, path, body in turn["web"]["asked"] if not path.endswith("/seen")]


YES = {"watching": True, "outcome": "", "expires_at": "2026-01-02T03:04:05Z", "link": "https://github.com/o/r/pull/5",
       "note": "End your turn."}
MERGED_5 = {"repo": "o/r", "number": 5, "until": "merged", "hours": 6}


def test_a_second_wait_on_one_merge_sets_the_wake_up_and_returns_at_once(turn):
    code, _, waited, asked = again(turn)
    assert code == 3 and waited > 200 and not asked
    for _ in range(2):          # canopy-web keeps one per pull request and conversation: asking again is no second one
        code, out, waited, asked = again(turn)
        assert code == 3 and waited == 0 and asked == [MERGED_5]        # 3: `&& <next>` does not go on
        assert HELD in out and "end your turn" in out and "run this again" not in out
        assert "https://github.com/o/r/pull/5: canopy waits for it until 2026-01-02T03:04:05Z\n" in out     # read by open_pr_guard
    assert again(turn, "pr", "5", "--merged", "--repo", "o/r", "--seconds", "240", after=120)[2] == 0      # no way round it by --seconds


#: The command's own line on stderr, which `2>&1` puts first.
WRITING_AS = "[canopy] writing as helper@example.org for agent 'helper'\n"


def left_by(kept, out):
    """What the shell filter ``kept`` leaves of ``out``. (`subprocess.run` is the stand-in for `gh` here.)"""
    sh = subprocess.Popen(["sh", "-c", kept], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    return sh.communicate(WRITING_AS + out)[0]


@pytest.mark.parametrize("kept", ['grep "^PR"', 'grep "#5"', "head -2", "head -3", "tail -3", "tail -2", "tail -1 | cut -c1-80",
                                  'grep -iE "PR #|fail"', 'grep -E "PR #|settled"', "grep -v '^.canopy.' | head -1"])
def test_whatever_line_an_agent_keeps_says_that_canopy_wakes_it(turn, kept):
    """The wake-up was set, and agents asked up to 13 times more: `| grep "^PR"` left "PR #5: OPEN, in the merge queue"."""
    again(turn)
    assert "canopy starts this conversation again" in left_by(kept, again(turn)[1])


@pytest.mark.parametrize("kept", ['grep "^run"', "grep run", 'grep "^PR"', "head -2", "head -4", "tail -4",
                                  'grep -E "^run|success|fail|live" | head -3', 'grep -E "run |settled"'])
def test_so_does_a_deploys(turn, slow_deploy, kept):
    turn["now_is"]("2026-12-24T22:41:00+00:00")
    args = ("deploy", "7", "-R", "o/r", "--seconds", "240")
    again(turn, *args)
    assert "canopy starts this conversation again" in left_by(kept, again(turn, *args)[1])


@pytest.mark.parametrize("args", [("pr", "5", "--merged", "--wake"), ("pr", "5", "--merged"), ("deploy", "7", "--wake")])
def test_open_pr_guard_reads_the_wait_in_that_line(turn, request, args):
    """It held the end of the turn for a pull request canopy waits for, and told the agent to wait for it."""
    path = Path(__file__).parent.parent / "plugins/canopy/hooks/open_pr_guard.py"
    spec = importlib.util.spec_from_file_location("open_pr_guard", path)
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    if args[0] == "deploy":
        request.getfixturevalue("slow_deploy")
        turn["now_is"]("2026-12-24T22:41:00+00:00")
    elif "--wake" not in args:
        again(turn)
    lines = left_by('grep -E "^(PR|run) "', again(turn, *args, "--repo", "o/r")[1]).splitlines()
    assert lines and all(guard._SAID.findall(line) == [("o", "r", "5", YES["expires_at"])] for line in lines), lines


def test_an_unsettled_wait_that_sets_nothing_does_not_say_so(turn):
    assert "starts this conversation again when it is over. https" not in again(turn)[1]
    turn["web"]["answer"] = RuntimeError("not a public repository")
    for args in (), ("pr", "5", "--merged", "--wake", "--repo", "o/r"):
        out = again(turn, *args)[1]
        assert "\nPR #5: OPEN, in the merge queue\n" in out and "canopy waits for it until" not in out


def test_asking_again_in_a_new_call_is_answered_at_once(turn):
    """It paused as in a loop, longer each time: 13 calls held one turn open for 25 minutes."""
    again(turn)
    for n in range(2, 9):
        turn["calls"](turn["main"], id=f"t{n}")
        code, out, waited, asked = again(turn, after=3)
        assert (code, waited, asked) == (3, 0, [MERGED_5]) and HELD in out
    assert [again(turn, after=1)[2] for _ in range(2)] == [15, 30]        # the same call again: a loop


SPELLINGS = ['"$HOME/.local/bin/canopy" wait pr 5 --merged', '"$CANOPY_BIN" wait pr 5 --merged', "canopy \\\n  wait pr 5 --merged",
             "C=canopy; $C wait pr 5 --merged", "python -m orchestrator.cli wait pr 5 --merged", "canopy wait \\\n  pr 5 --merged",
             """python3 -c 'import subprocess; subprocess.run(["canopy", "wait", "pr", "5", "--merged"])'"""]


@pytest.mark.parametrize("command", SPELLINGS)
def test_a_wait_is_known_however_the_program_is_spelled(turn, command):
    turn["calls"](turn["main"], command=command)
    assert again(turn)[2] > 200
    assert again(turn)[2:] == (0, [MERGED_5])
    # A helper agent's own wait spelled so is still told apart.
    turn["calls"](turn["main"], command="uv run pytest -q")
    turn["calls"](turn["helper"], command=command)
    _, out, waited, asked = again(turn)
    assert waited > 200 and not asked and HELD not in out
    turn["calls"](turn["main"])         # both wait: either may be this one
    assert again(turn)[2] > 200


@pytest.mark.parametrize("command", ["make deploy & wait", "uv run pytest -q", "echo 'wait for the run'", "git commit -m 'wait, then deploy'"])
def test_another_command_is_no_wait(turn, command):
    turn["calls"](turn["main"], command=command)
    again(turn)
    assert again(turn)[2] > 200


@pytest.mark.parametrize("repeat", [False, True])
def test_a_call_that_is_written_down_a_moment_late_is_known_then(turn, monkeypatch, repeat):
    """The first of several calls in one answer runs while the rest is being written, and did not count."""
    if repeat:
        again(turn)
    written = turn["main"].read_text()
    turn["main"].write_text("")
    sleep = wait_cli.wait_until.__kwdefaults__["sleep"]

    def late(seconds):
        sleep(seconds)
        turn["main"].write_text(written)
    monkeypatch.setattr(wait_cli.wait_until, "__kwdefaults__", {**wait_cli.wait_until.__kwdefaults__, "sleep": late})
    code, out, waited, asked = again(turn)
    assert code == 3 and (waited == wait_cli.MERGE_INTERVAL and HELD in out if repeat else waited > 200 and not asked)
    assert again(turn)[2:] == (0, [MERGED_5])


def test_a_wait_in_the_background_is_not_taken_for_a_later_one(turn, monkeypatch):
    again(turn)
    turn["calls"](turn["main"], answered=True)
    sleep = wait_cli.wait_until.__kwdefaults__["sleep"]

    def meanwhile(seconds):
        sleep(seconds)
        turn["at"]["now"] += timedelta(seconds=seconds)
        turn["calls"](turn["main"], command="canopy wait pr 6 --merged", id="t2")
    monkeypatch.setattr(wait_cli.wait_until, "__kwdefaults__", {**wait_cli.wait_until.__kwdefaults__, "sleep": meanwhile})
    code, out, waited, asked = again(turn)
    assert code == 3 and waited > 200 and not asked and HELD not in out


def test_a_second_wait_on_a_workflow_run_sets_its_wake_up_too(turn):
    turn["gh"]["answers"] = [RUN]
    turn["web"]["answer"] = {**YES, "link": "https://github.com/o/r/actions/runs/7"}
    args = ("run", "7", "--repo", "o/r")
    code, _, waited, asked = again(turn, *args)
    assert code == 3 and waited > 200 and not asked
    code, out, waited, asked = again(turn, *args)
    assert (code, waited, asked) == (3, 0, [{"repo": "o/r", "run_id": 7, "hours": 6}]) and HELD in out
    assert turn["web"]["asked"][0][1] == "/api/canopy-sessions/workflow-run-watches"
    line = next(line for line in out.splitlines() if line.startswith("run 7 (Nightly): in_progress. "))
    assert "canopy starts this conversation again" in line
    assert again(turn, "run", "8", "--repo", "o/r")[2] > 200            # another run
    assert again(turn, *args, "--seconds", "0")[3] == []                # a look
    turn["web"]["answer"] = RuntimeError("not a public repository")
    code, out, waited, _ = again(turn, *args)
    assert code == 3 and waited > 200 and "so this call waits" in out
    turn["gh"]["answers"] = [{**RUN, "status": "completed", "conclusion": "failure"}]
    assert again(turn, *args)[0] == 1
    turn["gh"]["answers"] = [RUN]                                       # run again
    assert again(turn, *args)[2] > 200


def a_loop_is_paced(turn, *args):
    again(turn, *args)
    for pause in (15, 30, 60, 120, 150, 150):
        code, out, waited, asked = again(turn, *args, after=1)
        assert (code, waited, len(asked)) == (3, pause, 1) and HELD in out
    assert again(turn, *args, after=120)[2] == 0           # an agent that comes back to it
    assert again(turn, *args, after=1)[2] == 150
    turn["web"]["answer"] = RuntimeError("not a public repository")
    for _ in range(2):
        code, out, waited, asked = again(turn, *args, after=1)
        assert code == 3 and 150 <= waited <= 240 and len(asked) == 1 and HELD not in out


def test_a_loop_round_a_wait_is_paced(turn):
    """`until canopy wait pr 5 --merged; do :; done` asked for 24 wake-ups in eight seconds."""
    a_loop_is_paced(turn, "pr", "5", "--merged", "--repo", "o/r")


def test_a_loop_with_a_sleep_in_it_is_paced_from_the_third_ask_on(turn):
    """With `sleep 10` in the loop each pass asked canopy-web: nine requests in 110 seconds."""
    again(turn)
    for pause in (0, 0, 15, 30, 60, 120, 150):
        assert again(turn, after=10)[2:] == (pause, [MERGED_5])
    assert again(turn, after=119)[2] == 150 and again(turn, after=120)[2] == 0


@pytest.mark.parametrize("seconds", ["240", "270"])
def test_a_paced_call_ends_in_time_when_nobody_answers(turn, monkeypatch, seconds):
    """canopy-web takes the connection and never answers: a login, a read tried twice and the request each run out."""
    from orchestrator import canopy_web
    args = ("pr", "5", "--merged", "--repo", "o/r", "--seconds", seconds)
    for _ in range(7):
        again(turn, *args, after=1)
    read = wait_cli.subprocess.run

    def slow_read(*a, **kw):
        turn["gh"]["now"] += 25
        return read(*a, **kw)

    def silent(*a, **kw):
        turn["gh"]["now"] += 4 * canopy_web.request_timeout(None) + 1
        raise canopy_web.CanopyNetworkError("no answer")
    monkeypatch.setattr(wait_cli.subprocess, "run", slow_read)
    monkeypatch.setattr(canopy_web, "call", silent)
    code, out, waited, _ = again(turn, *args, after=1)
    assert code == 3 and "no answer" in out and 150 < waited < 270
    assert canopy_web.request_timeout(None) == canopy_web.DEFAULT_TIMEOUT       # for this request only


def test_a_loop_round_a_deploy_that_outlasts_the_call_is_paced_too(turn, slow_deploy):
    turn["now_is"]("2026-12-24T22:41:00+00:00")
    a_loop_is_paced(turn, "deploy", "7", "-R", "o/r")


def test_a_deploy_that_failed_is_answered_and_not_waited_for_again(turn, deploys):
    """Right after the merge a run may be listed late, so the first wait does not call it over."""
    turn["now_is"]("2026-12-24T22:52:00+00:00")
    deploys["runs"] = [[deploy_run(9, "completed", "failure", sha=NEWER)]]
    code, out, _, asked = again(turn, "deploy", "7", "-R", "o/r")
    assert code == 3 and "run 9: failure" in out
    code, out, waited, asked = again(turn, "deploy", "7", "-R", "o/r")
    assert code == 1 and waited <= wait_cli.INTERVAL and not asked
    assert "run 9: failure" in out and "start a deploy" in out and "not known yet" not in out


@pytest.mark.parametrize("answer", [ValueError("Expecting value: line 1 column 1"), {}, [], {"watching": True}, {"watching": False}])
def test_an_answer_from_canopy_web_that_says_nothing_is_a_refusal(turn, answer):
    """A 200 with a web page ended in a traceback and exit 1, "settled: not good"."""
    turn["web"]["answer"] = answer
    code, out, _, _ = again(turn, "pr", "5", "--merged", "--wake", "--repo", "o/r")
    assert code == 3 and "will NOT start" in out and "cannot be read" in out
    again(turn)
    code, out, waited, asked = again(turn)
    assert code == 3 and waited > 200 and asked and "cannot be read" in out and HELD not in out
    turn["web"]["answer"] = YES
    assert again(turn)[2:] == (0, [MERGED_5])       # asked afresh each time


def test_a_wake_up_that_is_used_up_is_never_said_to_be_set(turn):
    """`--wake` set one, then said that a check had failed and to run this again without it, which said "it is set, end your turn"."""
    args = ("pr", "5", "--merged", "--wake", "--repo", "o/r")
    assert again(turn, *args)[3] == [MERGED_5]
    turn["web"]["answer"] = {"watching": False, "outcome": "check_failed", "expires_at": None, "link": "x", "note": "Go on."}
    assert "without --wake" in again(turn, *args)[1]
    code, out, waited, asked = again(turn)
    assert code == 3 and waited > 200 and asked and "check_failed" in out and HELD not in out
    assert "\nx: canopy sets no wake-up for this (check_failed), so this call waits\n" in f"\n{out}"     # `open_pr_guard` reads which PR


def test_a_failed_pull_request_is_confirmed_within_the_time_after_a_pause(turn):
    for _ in range(7):
        again(turn, after=1)
    turn["gh"]["answers"] = [pull()]        # out of the queue
    code, _, waited, _ = again(turn, after=1)
    assert code == 1 and waited == 165


@pytest.mark.parametrize("answer", [ValueError("Expecting value: line 1 column 1"), {}])
def test_a_time_answered_with_nothing_is_a_refusal(gh, web, answer):
    web["answer"] = answer
    code, out = wait("time", "15")
    assert code == 3 and "Do not end the turn" in out


def test_a_first_wait_is_still_told_at_once_when_the_deploy_is_listed_late(turn, slow_deploy):
    turn["now_is"]("2026-12-24T22:41:00+00:00")
    listed = slow_deploy["runs"][0]
    slow_deploy["runs"] = [[*listed[:3], deploy_run(8, "queued", sha=NEWER)]] * 2 + [listed]
    code, out, waited, _ = again(turn, "deploy", "7", "-R", "o/r")
    assert code == 3 and waited == 2 * wait_cli.INTERVAL and "about 16 to go" in out


@pytest.mark.parametrize("reads,second", [(1, False), (3, True)])
def test_a_first_wait_that_was_killed_counts_once_it_has_waited(turn, monkeypatch, reads, second):
    class Killed(BaseException):
        pass

    def sleep(seconds, left=[reads]):
        left[0] -= 1
        if not left[0]:
            raise Killed
    whole = wait_cli.wait_until.__kwdefaults__
    monkeypatch.setattr(wait_cli.wait_until, "__kwdefaults__", {**whole, "sleep": sleep})
    with pytest.raises(Killed):
        CliRunner().invoke(main, ["wait", "pr", "5", "--merged", "--repo", "o/r"])
    monkeypatch.setattr(wait_cli.wait_until, "__kwdefaults__", whole)
    assert (again(turn)[2] == 0) is second


def test_a_second_wait_on_a_deploy_does_too_also_after_not_waited_for(turn, slow_deploy):
    turn["now_is"]("2026-12-24T22:41:00+00:00")
    assert again(turn, "deploy", "7", "-R", "o/r")[2:] == (0, [])       # "not waited for: a deploy here usually takes ..."
    code, out, waited, asked = again(turn, "deploy", "7", "-R", "o/r", "--seconds", "240")
    assert (code, waited) == (3, 0) and HELD in out
    assert asked == [{"repo": "o/r", "number": 7, "until": "deployed", "workflow": "deploy-labs.yml", "hours": 6}]


@pytest.mark.parametrize("state,want", [({"state": "MERGED"}, 0), ({}, 1)])
def test_a_second_wait_that_is_settled_answers_and_sets_nothing(turn, state, want):
    again(turn)
    turn["gh"]["answers"] = [pull(**state)]
    code, out, waited, asked = again(turn)
    assert code == want and waited <= wait_cli.INTERVAL and not asked and HELD not in out
    turn["gh"]["answers"] = [pull(isInMergeQueue=True)]         # fixed and queued again: a new wait
    assert again(turn)[2] > 200


@pytest.mark.parametrize("change", ["person", "no session", "helper", "both", "answered", "old helper format", "long ago", "another turn"])
def test_a_wait_that_is_not_a_second_one_of_the_main_conversation_is_waited(turn, monkeypatch, change):
    again(turn)
    if change == "person":
        monkeypatch.delenv("CANOPY_TURN_ID")
    elif change == "no session":
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    elif change == "helper":        # the main conversation's open call is the one that started the helper
        turn["calls"](turn["main"], command="ls", answered=True)
        turn["calls"](turn["helper"])
    elif change == "both":          # either may be this one
        turn["calls"](turn["helper"])
    elif change == "answered":      # in the background, or typed by a person in a terminal the session left open
        turn["calls"](turn["main"], answered=True)
    elif change == "old helper format":
        turn["calls"](turn["main"], isSidechain=True)
    elif change == "long ago":
        turn["at"]["now"] += wait_cli.FORGOTTEN_AFTER
        turn["calls"](turn["main"])
    else:
        monkeypatch.setenv("CANOPY_TURN_ID", "turn-2")
    code, out, waited, asked = again(turn)
    assert code == 3 and waited > 200 and not asked and HELD not in out


def test_a_helpers_wait_does_not_count_for_the_main_conversation(turn):
    turn["calls"](turn["main"], command="ls", answered=True)
    turn["calls"](turn["helper"])
    again(turn)
    turn["calls"](turn["helper"], answered=True)
    turn["calls"](turn["main"])
    _, _, waited, asked = again(turn)
    assert waited > 200 and not asked


@pytest.mark.parametrize("args", [("pr", "6", "--merged", "--repo", "o/r"), ("pr", "5", "--merged", "--repo", "o/other")])
def test_another_number_or_repo_is_a_first_wait(turn, args):
    again(turn)
    _, _, waited, asked = again(turn, *args)
    assert waited > 200 and not asked


def test_the_same_pull_request_with_and_without_its_repo_is_one(turn, monkeypatch):
    monkeypatch.setattr(wait_cli, "_rest", lambda path, repo: {"full_name": "O/R"})
    again(turn, "pr", "5", "--merged")
    assert again(turn)[2:] == (0, [MERGED_5])


@pytest.mark.parametrize("args", [("pr", "5", "--repo", "o/r"), ("pr", "5", "--merged", "--repo", "o/r", "--seconds", "0")])
def test_checks_and_a_single_look_are_never_turned_into_a_wake_up(turn, args):
    if args[2] == "--repo":
        turn["gh"]["answers"] = [head_checks(check("b", "IN_PROGRESS"))]
    again(turn, *args)
    code, out, _, asked = again(turn, *args)
    assert code == 3 and not asked and HELD not in out
    turn["gh"]["answers"] = [pull(isInMergeQueue=True)]
    assert again(turn)[2] > 200         # and a look before is no first wait


def test_a_wake_up_that_is_refused_leaves_the_wait_as_it_was(turn):
    again(turn)
    turn["web"]["answer"] = RuntimeError("not a public repository")
    code, out, waited, asked = again(turn)
    assert code == 3 and waited > 200 and len(asked) == 1 and "not a public repository" in out and HELD not in out


def test_a_pull_request_canopy_says_is_over_is_read_on_here(turn):
    again(turn)
    turn["web"]["answer"] = {"watching": False, "outcome": "merged", "link": "x", "note": "Go on."}
    turn["gh"]["answers"] = [pull(isInMergeQueue=True), pull(state="MERGED")]
    code, out, waited, _ = again(turn)
    assert code == 0 and waited <= wait_cli.MERGE_INTERVAL and HELD not in out


def test_a_wake_up_set_by_the_agent_stays_the_one_it_set(turn, monkeypatch):
    assert again(turn, "pr", "5", "--merged", "--wake", "--repo", "o/r", "--hours", "3")[3] == [{**MERGED_5, "hours": 3}]
    code, out, waited, asked = again(turn)
    assert (code, waited, asked) == (3, 0, [{**MERGED_5, "hours": 3}])
    # canopy-web has one wait per pull request: one for the merge would take the place of the one for the deploy.
    monkeypatch.setattr(wait_cli, "read_deploy", lambda *a: (None, "PR #5: OPEN"))
    deployed = {**MERGED_5, "until": "deployed", "workflow": "ship.yml"}
    assert again(turn, "deploy", "5", "--wake", "--workflow", "ship.yml", "--repo", "o/r")[3] == [deployed]
    assert again(turn)[2:] == (0, [deployed])
    monkeypatch.setenv("CANOPY_TURN_ID", "turn-2")
    assert again(turn)[2] > 200 and again(turn)[2:] == (0, [deployed])


def test_a_look_that_finds_it_settled_ends_the_first_wait_too(turn):
    again(turn)
    turn["gh"]["answers"] = [pull()]        # out of the queue
    assert again(turn, "pr", "5", "--merged", "--repo", "o/r", "--seconds", "0")[0] == 1
    turn["gh"]["answers"] = [pull(isInMergeQueue=True)]
    assert again(turn)[2] > 200


WATCHES = "/api/canopy-sessions/pull-request-watches"
SEEN = ("POST", f"{WATCHES}/seen", {"repo": "o/r", "number": 5, "until": "merged"})
STOP = ("POST", f"{WATCHES}/stop", {"repo": "o/r", "number": 5})
TAKEN = "does not start this conversation again for it"


def told(turn, *args):
    """(exit code, what it printed, the requests to take a wake-up back) of one more call."""
    turn["web"]["asked"][:] = []
    code, out = wait(*args, "--repo", "o/r")
    return code, out, [asked for asked in turn["web"]["asked"] if asked[1].endswith(("/stop", "/seen"))]


@pytest.mark.parametrize("args", [("--seconds", "0"), (), ("--wake",)])
@pytest.mark.parametrize("moved", [False, True])
def test_a_merge_seen_here_takes_the_wake_up_for_it_back(turn, args, moved):
    """`moved`: to a machine that keeps nothing of the wake-up, so it came although the merge had been read there."""
    if not moved:
        again(turn)
        assert again(turn)[3] == [MERGED_5]         # the second wait set it
    turn["gh"]["answers"] = [pull(state="MERGED")]
    turn["web"]["answer"] = {"stopped": True}
    code, out, asked = told(turn, "pr", "5", "--merged", *args)
    assert code == 0 and asked == [SEEN] and TAKEN in out
    turn["web"]["answer"] = {"stopped": False}
    code, out, asked = told(turn, "pr", "5", "--merged", *args)
    assert code == 0 and TAKEN not in out


@pytest.mark.parametrize("runs,code,until,says", [
    ([("completed", "success")], 0, {"until": "deployed", "workflow": "deploy-labs.yml"}, TAKEN),
    ([("in_progress", "")], 3, {"until": "merged"}, "Nothing waits for the deploy now"),
    ([("completed", "failure")], 1, {"until": "merged"}, "Nothing waits for the deploy now"),
])
@pytest.mark.parametrize("args", [("--seconds", "0"), ("--wake",)])
def test_a_wait_for_the_deploy_says_what_it_saw(turn, deploys, args, runs, code, until, says):
    """"merged as ..." was read there, and the wait for the merge still started the conversation again."""
    turn["now_is"]("2026-12-25T09:00:00+00:00")       # past when a newer run may still be listed late
    deploys["runs"] = [[deploy_run(9, *runs[0], sha=NEWER)]]
    turn["web"]["answer"] = {"stopped": True}
    if code == 3 and args == ("--wake",):
        turn["web"]["answer"] = YES
        assert told(turn, "deploy", "7", *args)[::2] == (3, [])     # the wait it sets takes the place of the one for the merge
        return
    got, out, asked = told(turn, "deploy", "7", *args)
    assert got == code and says in out
    assert asked == [("POST", f"{WATCHES}/seen", {"repo": "o/r", "number": 7, **until})]


def test_an_open_pull_request_or_an_unread_one_takes_nothing_back(turn, monkeypatch):
    monkeypatch.setattr(wait_cli, "_view", lambda *a: {"state": "OPEN", "mergeCommit": None, "baseRefName": "main"})
    assert told(turn, "deploy", "5", "--seconds", "0")[::2] == (3, [])
    assert told(turn, "pr", "5", "--merged", "--seconds", "0")[::2] == (3, [])


@pytest.mark.parametrize("args", [(), ("--wake",)])
@pytest.mark.parametrize("conclusion,code,asks", [("success", 0, 1), ("failure", 1, 0)])
def test_a_run_seen_here_takes_its_wake_up_back(turn, args, conclusion, code, asks):
    turn["gh"]["answers"] = [{**RUN, "status": "completed", "conclusion": conclusion}]
    turn["web"]["answer"] = {"stopped": True}
    got, out, asked = told(turn, "run", "7", *args)
    assert got == code and (TAKEN in out) is bool(asks)
    assert asked == [("POST", "/api/canopy-sessions/workflow-run-watches/stop", {"repo": "o/r", "run_id": 7})] * asks


@pytest.mark.parametrize("who", ["person", "helper", "in the background"])
@pytest.mark.parametrize("args", [("pr", "5", "--merged"), ("run", "7")])
def test_what_the_main_conversation_did_not_read_itself_keeps_its_wake_up(turn, monkeypatch, who, args):
    if who == "person":
        monkeypatch.delenv("CANOPY_TURN_ID")
    else:
        turn["calls"](turn["main"], command="ls" if who == "helper" else "canopy wait pr 5", answered=True)
    if who == "helper":
        turn["calls"](turn["helper"])
    turn["gh"]["answers"] = [pull(state="MERGED") if args[0] == "pr" else {**RUN, "status": "completed", "conclusion": "success"}]
    assert told(turn, *args)[::2] == (0, [])


@pytest.mark.parametrize("set_here", [True, False])
def test_an_older_canopy_web_is_asked_to_stop_only_what_was_set_here(turn, monkeypatch, set_here):
    """Its `stop` ends whichever wait there is, one for the deploy too."""
    from orchestrator import canopy_web
    if set_here:
        again(turn), again(turn)
    asked = []

    def call(method, path, body=None, **kw):
        asked.append((method, path, body))
        if path.endswith("/seen"):
            raise canopy_web.CanopyError(f"POST {path} -> 404: Not Found")
        return {"stopped": True}
    monkeypatch.setattr(canopy_web, "call", call)
    turn["gh"]["answers"] = [pull(state="MERGED")]
    code, out = wait("pr", "5", "--merged", "--repo", "o/r")
    assert code == 0 and asked == [SEEN, STOP][:1 + set_here] and (TAKEN in out) is set_here
    assert "may still" not in out


def test_a_failed_wait_keeps_its_wake_up(turn):
    """The pull request is still open, and open_pr_guard counts it as waited for."""
    again(turn), again(turn)
    turn["gh"]["answers"] = [pull()]        # out of the queue
    assert told(turn, "pr", "5", "--merged", "--seconds", "0")[::2] == (1, [])


def test_a_merge_keeps_the_wake_up_for_the_deploy(turn, monkeypatch):
    again(turn), again(turn)
    monkeypatch.setattr(wait_cli, "read_deploy", lambda *a: (None, "PR #5: OPEN"))
    again(turn, "deploy", "5", "--wake", "--workflow", "ship.yml", "--repo", "o/r")
    turn["gh"]["answers"] = [pull(state="MERGED")]
    assert told(turn, "pr", "5", "--merged", "--seconds", "0")[::2] == (0, [SEEN])      # which leaves that one alone


def test_a_wake_up_that_cannot_be_taken_back_changes_no_answer(turn):
    again(turn), again(turn)
    turn["gh"]["answers"] = [pull(state="MERGED")]
    turn["web"]["answer"] = RuntimeError("not reached")
    code, out, stopped = told(turn, "pr", "5", "--merged")
    assert code == 0 and stopped == [SEEN] and "settled: good" in out and "may still start this conversation again" in out


def test_what_cannot_be_kept_or_read_waits_as_before(turn, tmp_path):
    (tmp_path / ".canopy").write_text("a file, not a folder")
    assert again(turn)[2] > 200 and again(turn)[2] > 200
    (tmp_path / ".canopy").unlink()
    again(turn)
    next((tmp_path / ".canopy" / "waits").iterdir()).write_text("not json")
    assert again(turn)[2] > 200


def _a_deploy_wait_then_its_run(turn, deploys, monkeypatch, run, listed):
    """Two waits on one PR's deploy, the second of which sets the wake-up; then a wait on a workflow run. Returns what `told` does."""
    turn["now_is"]("2026-12-24T22:52:00+00:00")
    deploys["runs"] = [[deploy_run(9, "in_progress", sha=NEWER)]]
    turn["web"]["answer"] = YES
    again(turn, "deploy", "7", "--repo", "o/r")
    assert again(turn, "deploy", "7", "--repo", "o/r")[3] == [{"repo": "o/r", "number": 7, "until": "deployed", "workflow": "deploy-labs.yml", "hours": 6}]
    deploys["runs"] = [listed]
    monkeypatch.setattr(wait_cli, "read_run", lambda *a: run)
    turn["web"]["answer"] = {"stopped": True}
    return told(turn, "run", "9", "--seconds", "0")


DEPLOYED_7 = ("POST", f"{WATCHES}/seen", {"repo": "o/r", "number": 7, "until": "deployed", "workflow": "deploy-labs.yml"})


def test_a_deploy_seen_through_its_run_takes_the_wake_up_back(turn, deploys, monkeypatch):
    """The sleep guard names `canopy wait run <id>` for a deploy. It passed, the work was reported, and the wake-up that the
    second `canopy wait deploy` had set by itself still started the conversation again."""
    code, out, asked = _a_deploy_wait_then_its_run(turn, deploys, monkeypatch, (0, "run 9 (Deploy): success"),
                                                   [deploy_run(9, "completed", "success", sha=NEWER)])
    assert code == 0 and DEPLOYED_7 in asked and TAKEN in out and "run 9 (Deploy): success" in out


@pytest.mark.parametrize("ended, taken", [(("completed", "success"), True), (("completed", "failure"), False), (("in_progress", ""), False)])
def test_one_deploy_of_two_pull_requests_takes_both_wake_ups_back(turn, deploys, monkeypatch, ended, taken):
    """The agent merged two, is to be woken for one's deploy, and watches the other's: the same run put both live."""
    _a_deploy_wait_then_its_run(turn, deploys, monkeypatch, (None, "run 9 (Deploy): in_progress"), [deploy_run(9, "in_progress", sha=NEWER)])
    deploys["runs"] = [[deploy_run(9, *ended, sha=NEWER)]]
    assert (DEPLOYED_7 in told(turn, "deploy", "8", "--repo", "o/r", "--seconds", "0")[2]) is taken


@pytest.mark.parametrize("run, listed", [
    ((0, "run 4 (Nightly): success"), ("in_progress", "")),             # another run passed: the deploy still goes on
    ((0, "run 4 (Nightly): success"), ("completed", "failure")),
    ((1, "run 9 (Deploy): failure"), ("completed", "failure")),
    ((None, "run 9 (Deploy): in_progress"), ("in_progress", ""))])
def test_any_other_run_leaves_the_wake_up_for_the_deploy(turn, deploys, monkeypatch, run, listed):
    asked = _a_deploy_wait_then_its_run(turn, deploys, monkeypatch, run, [deploy_run(9, *listed, sha=NEWER)])[2]
    assert DEPLOYED_7 not in asked


def test_a_deploy_github_cannot_tell_of_then_costs_the_runs_answer_nothing(turn, deploys, monkeypatch):
    def unreadable(*a):
        raise wait_cli.Unreadable("HTTP 502")
    monkeypatch.setattr(wait_cli, "read_deploy", unreadable)
    code, out, asked = _a_deploy_wait_then_its_run(turn, deploys, monkeypatch, (0, "run 9 (Deploy): success"), [])
    assert code == 0 and DEPLOYED_7 not in asked and "run 9 (Deploy): success" in out
