"""`canopy ci speed`: each case pins a number that has a quietly wrong version."""
from datetime import datetime, timedelta, timezone

from orchestrator import ci_speed as s


T0 = datetime.now(timezone.utc) - timedelta(days=2)


def iso(minutes):
    return (T0 + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def run(name="CI", event="pull_request", sha="a", start=0, end=5, attempt=1,
        conclusion="success", branch="feat", status="completed", actor="someone"):
    return {"id": hash((name, event, sha, start, attempt)), "name": name, "event": event,
            "head_sha": sha, "head_branch": branch, "status": status,
            "conclusion": conclusion, "run_attempt": attempt, "created_at": iso(start),
            "run_started_at": iso(start), "updated_at": iso(end),
            "triggering_actor": {"login": actor}, "html_url": "u"}


# ---- wall(): only attempt-1, completed runs measure the pipeline ---------------------

def test_a_rerun_is_not_a_pipeline_duration():
    """A rerun's updated_at is the SECOND attempt's end — hours after run_started_at."""
    assert s.wall(run(start=0, end=300, attempt=2)) is None
    assert s.wall(run(start=0, end=5)) == 300


def test_an_in_progress_run_has_no_duration():
    assert s.wall(run(status="in_progress")) is None


# ---- analyse_runs ---------------------------------------------------------------------

def test_github_managed_dynamic_runs_are_excluded():
    a = s.analyse_runs([run(), run(name="CodeQL", event="dynamic")], None, "main")
    assert a["dynamic_runs_excluded"] == 1
    assert [w["workflow"] for w in a["workflows"]] == ["CI"]


def test_pr_feedback_is_per_sha_and_waits_for_the_slowest_workflow():
    """A repo splits its checks across four workflows; the agent waits on the last one."""
    a = s.analyse_runs([run(name="Type check", end=1), run(name="Contract", end=4)], None, "main")
    assert a["pr_feedback"]["p50"] == 240


def test_a_superseded_head_is_not_a_feedback_time():
    """A cancelled run measures how long until the next push, not how long CI takes."""
    a = s.analyse_runs([run(sha="x", end=1, conclusion="cancelled"), run(sha="y", end=3)],
                       None, "main")
    assert a["pr_feedback"]["n"] == 1 and a["pr_feedback"]["p50"] == 180


def test_deploy_splits_dispatch_lag_from_deploy_time_and_counts_duplicates():
    runs = [
        run(name="CI", event="push", sha="m1", branch="main", start=0, end=4),
        run(name="Deploy to Labs (AWS)", event="workflow_dispatch", sha="m1", start=10, end=18),
        # The same sha again.
        run(name="Deploy to Labs (AWS)", event="workflow_dispatch", sha="m1", start=20, end=22),
    ]
    d = s.analyse_runs(runs, None, "main")["deploy"]
    assert d["dispatch_lag"]["p50"] == 600
    assert d["merge_to_live"]["p50"] == 18 * 60
    assert d["duplicate_deploys_of_same_sha"] == 1
    assert d["distinct_shas_deployed"] == 1
    assert d["auto_triggered"] is False


def test_docs_deploys_are_not_the_app_deploy():
    assert s.is_deploy("Deploy to AWS Labs", None)
    assert not s.is_deploy("docs-deploy", None)
    assert not s.is_deploy("pages build and deployment", None)


# ---- parse_test_log -------------------------------------------------------------------

def test_parses_pytest_summary_with_and_without_the_equals_banner():
    banner = "2026-10-14T01:02:03Z ===== 13810 passed, 17 skipped, 2513 warnings in 972.86s (0:16:12) ====="
    quiet = "6202 passed, 1 skipped, 3206 warnings in 154.10s (0:02:34)"
    for line, n, sec in ((banner, 13810, 972.86), (quiet, 6202, 154.10)):
        [suite] = s.parse_test_log(line, "pytest")
        assert (suite["tests"], suite["seconds"]) == (n, sec)


def test_reads_the_xdist_worker_count():
    log = "created: 2/2 workers\n...\n===== 100 passed in 10.0s ====="
    assert s.parse_test_log(log, "pytest")[0]["xdist_workers"] == 2


def test_parses_vitest_and_durations_table():
    log = (" Tests  2077 passed (2077)\n Duration  1.46s\n"
           "57.40s setup    connect_labs/audit/tests/test_x.py::test_y\n")
    kinds = {x["kind"]: x for x in s.parse_test_log(log, "j")}
    assert kinds["vitest"]["tests"] == 2077 and kinds["vitest"]["seconds"] == 1.46
    assert kinds["slowest"]["slowest"][0][:2] == (57.40, "setup")


def test_the_same_suite_run_twice_counts_once():
    """A repo re-runs the whole suite with a shifted clock on push."""
    r = {"tests": {"newest": {"suites": [
        {"kind": "pytest", "tests": 13810}, {"kind": "pytest", "tests": 13810},
        {"kind": "vitest", "tests": 649}, {"kind": "slowest", "tests": 0}]}}}
    assert s.test_total(r, "newest") == 13810 + 649


# ---- findings ------------------------------------------------------------------------

def test_xdist_below_vcpu_on_a_public_repo_is_flagged():
    """`-n auto` dropped 4 -> 2 workers when ipython pulled in psutil."""
    tests = {"newest": {"suites": [{"kind": "pytest", "job": "pytest", "tests": 1,
                                    "xdist_workers": 2}]}}
    assert s.measured_findings({"private": False}, tests)
    assert not s.measured_findings({"private": True}, tests)  # 2-vCPU runners: 2 is right


def test_slow_migration_tests_are_flagged():
    tests = {"newest": {"suites": [{"kind": "slowest", "job": "pytest", "slowest": [
        (22.7, "setup", "supply_chain/tests/test_migration_supplier_is_a_company.py::test_a"),
        (5.0, "call", "tests/test_api.py::test_b")]}]}}
    [f] = s.measured_findings({"private": False}, tests)
    assert "1 migration test" in f[2]


def test_a_slow_migration_test_step_is_flagged_by_its_step_time():
    """`-q` with no `--durations` printed no per-test times, so the
    log parse saw nothing while the step held 452s of the queue's slowest job."""
    steps = [{"job": "Backend pytest (PostgreSQL)", "step": "Run the migration tests", "p50": 452},
             {"job": "Backend pytest (PostgreSQL)", "step": "Build the test DB (every migration)", "p50": 6},
             {"job": "Backend pytest (1/3)", "step": "Run pytest", "p50": 250},
             {"job": "x", "step": "Run the migration tests", "p50": 40}]
    [f] = s.measured_findings({"private": False}, {}, steps)
    assert "Run the migration tests" in f[2] and "PostgreSQL" in f[2]


def test_a_step_that_replays_migrations_to_build_a_db_is_told_to_cache_it():
    """Browser specs rebuilt their e2e DB from every migration: 6 min a run."""
    [f] = s.measured_findings({"private": False}, {}, [
        {"job": "Browser specs (app)", "step": "Migrate the e2e database", "p50": 364}])
    assert "cache the migrated DB" in f[2] and "delete" not in f[2]


def test_task_definition_without_retain_is_flagged(monkeypatch):
    """~6 min a deploy goes on DELETE_FAILED retries."""
    bad = ("Resources:\n  TaskDefinition:\n    Type: AWS::ECS::TaskDefinition\n"
           "    Properties:\n      Family: x\n")
    good = ("Resources:\n  TaskDefinition:\n    Type: AWS::ECS::TaskDefinition\n"
            "    UpdateReplacePolicy: Retain\n    DeletionPolicy: Retain\n")

    def fake_gh(path, raw=False):
        if "git/trees" in path:
            return {"tree": [{"type": "blob", "path": "deploy/aws/app.cfn.yaml"}]}
        return fake_gh.body

    monkeypatch.setattr(s, "gh", fake_gh)
    fake_gh.body = bad
    assert any("Retain" in m for _, _, m in s.deploy_infra_findings("o/r", "main"))
    fake_gh.body = good
    assert not any("Retain" in m for _, _, m in s.deploy_infra_findings("o/r", "main"))


def test_merge_group_trigger_without_a_live_queue_is_not_called_redundant(monkeypatch):
    """A repo declares `merge_group:` but has no queue enabled."""
    wf = "on:\n  pull_request:\n  push:\n    branches: [main]\n  merge_group:\njobs: {}\n"

    def fake_gh(path, raw=False):
        if path.endswith("contents/.github/workflows"):
            return [{"name": "ci.yml"}]
        if "git/trees" in path:
            return {"tree": []}
        return wf

    monkeypatch.setattr(s, "gh", fake_gh)
    msgs = lambda live: [m for _, _, m in s.static_findings("o/r", "main", live)[1]]
    assert not any("merge_group AND" in m for m in msgs(False))
    assert any("merge_group AND" in m for m in msgs(True))


def test_merge_queue_failure_rate_ignores_cancelled_rebuilds():
    """Fast PR feedback can hide a slow merge: the queue's failure rate is the wait.

    A repo moved its suites into the queue; PR feedback read 19s
    while queue failures went 3% -> 25-50% and p90 queue->merge 8 -> 75 min. A
    cancelled merge_group run is a rebuild CAUSED by a failure ahead of it, so it is
    neither a pass nor a failure.
    """
    runs = [run(event="merge_group", sha="a", conclusion="success"),
            run(event="merge_group", sha="b", conclusion="failure"),
            run(event="merge_group", sha="c", conclusion="cancelled"),
            run(event="merge_group", sha="d", conclusion="success")]
    f = s.analyse_runs(runs, None, "main")["merge_queue_failure"]
    assert f["runs"] == 3
    assert f["rate"] == round(1 / 3, 3)
    assert f["rate_7d"] == f["rate"]
    assert [w["n"] for w in f["weekly"]] == [3]
