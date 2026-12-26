"""`canopy wait`: one bounded call, a state table, and an exit code that says settled or not."""
import json
import subprocess

import pytest
from click.testing import CliRunner

from orchestrator import wait_cli
from orchestrator.cli import main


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
                        {"confirm": False, "sleep": sleep, "clock": lambda: state["now"]})
    return state


def wait(*args):
    r = CliRunner().invoke(main, ["wait", *args])
    return r.exit_code, r.output


def check(name, state, bucket):
    return {"name": name, "state": state, "bucket": bucket}


def pull(**over):
    pr = {"state": "OPEN", "isDraft": False, "isInMergeQueue": False, "autoMergeRequest": None, **over}
    return {"data": {"repository": {"pullRequest": pr}}}


def test_waits_for_the_last_check_then_says_good(gh):
    gh["answers"] = [[check("a", "SUCCESS", "pass"), check("b", "IN_PROGRESS", "pending")],
                     [check("a", "SUCCESS", "pass"), check("b", "SUCCESS", "pass")]]
    code, out = wait("pr", "5", "--repo", "o/r")
    assert code == 0 and "SUCCESS: 2" in out
    assert gh["calls"][0][-2:] == ["--repo", "o/r"] and gh["now"] == wait_cli.INTERVAL


def test_a_failure_while_others_run_is_not_settled_and_is_named_at_the_end(gh):
    gh["answers"] = [[check("a", "FAILURE", "fail"), check("b", "IN_PROGRESS", "pending")],
                     [check("a", "FAILURE", "fail"), check("b", "SUCCESS", "pass")]]
    code, out = wait("pr", "5")
    assert code == 1 and "FAILURE: 1  (a)" in out and gh["now"] > 0


def test_still_running_stops_inside_the_limit_with_exit_3(gh):
    gh["answers"] = [[check("b", "IN_PROGRESS", "pending")]]
    code, out = wait("pr", "5")
    assert code == 3 and "run this again" in out and gh["now"] <= wait_cli.DEFAULT_WAIT
    assert wait("pr", "5", "--seconds", "271")[0] == 2


def test_no_checks_is_never_good(gh):
    gh["answers"] = ["no checks reported on the 'x' branch"]
    code, out = wait("pr", "5", "--seconds", "0")
    assert code == 3 and "no checks reported" in out


def test_unreadable_is_its_own_answer_and_a_blip_is_retried(gh):
    gh["answers"] = ["HTTP 401: Bad credentials"]
    code, out = wait("pr", "5")
    assert code == 4 and "Bad credentials" in out and gh["now"] == 0
    gh["answers"] = [[check("b", "IN_PROGRESS", "pending")], "HTTP 503", [check("b", "SUCCESS", "pass")]]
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
    going = {"pr": pull(autoMergeRequest={"enabledAt": "x"}) if "--merged" in args else [check("b", "IN_PROGRESS", "pending")],
             "run": {"status": "in_progress", "conclusion": "", "workflowName": "CI", "jobs": []}}[args[0]]
    gh["answers"] = [going, *([pull()] if "--merged" in args else []), refused]
    code, out = wait(*args)
    assert code == 4 and "refused this session's sign-in" in out and gh["now"] == wait_cli.INTERVAL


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
    gh["answers"] = [[check("a", "SUCCESS", "pass")]]
    code, out = wait("pr", "5", "-R", "o/r", "--timeout", "0")
    assert code == 0 and "SUCCESS: 1" in out
    assert gh["calls"][0][-2:] == ["--repo", "o/r"] and gh["now"] == 0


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
    """GitHub with PR 7 merged as MINE. `runs` is one listing per read (the last repeats); `ships` is the commit
    a run's log says it ships."""
    state = {"runs": [[]], "ships": {}, "pr": {"state": "MERGED", "mergeCommit": {"oid": MINE},
                                              "mergedAt": "2026-12-24T22:31:00Z", "baseRefName": "main"}}

    def run(cmd, **kw):
        path = cmd[-1]
        if cmd[1] == "pr":
            out = state["pr"]
        elif cmd[1] == "run":
            out = state["runs"].pop(0) if len(state["runs"]) > 1 else state["runs"][0]
        elif "/compare/" in path:
            out = {"status": "ahead" if f"{MINE}...{NEWER}" in path else "behind"}
        elif path.endswith("/logs"):
            sha = state["ships"].get(int(path.split("/")[-2]), "")
            return subprocess.CompletedProcess(cmd, 0, f"x\nDeploying main tip {sha}.\n", "")
        else:
            id_ = int(path.split("/")[-2])
            out = {"jobs": [{"id": id_, "status": "completed" if id_ in state["ships"] else "in_progress"}]}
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
