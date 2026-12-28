"""`canopy pr-view`, `pr-list` and `pr-checks`: `gh`'s own answer, with the checks filled in from the workflow jobs when this token may not read them."""
import json
import subprocess

import pytest
from click.testing import CliRunner

from orchestrator import pr_view_cli
from orchestrator.cli import main

REFUSED = "GraphQL: Resource not accessible by personal access token (node.statusCheckRollup.nodes.0.commit.statusCheckRollup)"
RUNS = {"workflow_runs": [
    {"id": 1, "name": "CI", "status": "completed", "conclusion": "failure", "html_url": "https://x/1"},
    {"id": 2, "name": "CodeQL", "status": "queued", "conclusion": None, "html_url": "https://x/2"}]}
JOBS = {"1": {"jobs": [
    {"name": "Backend tests", "status": "completed", "conclusion": "failure", "html_url": "https://x/1/a"},
    {"name": "Lint", "status": "in_progress", "conclusion": None, "html_url": "https://x/1/b"}]}, "2": {"jobs": []}}

PR = {"number": 5, "state": "OPEN", "headRefOid": "abc", "url": "https://github.com/o/r/pull/5"}


@pytest.fixture
def gh(monkeypatch):
    """GitHub as a token with no Checks access sees it. `asked` holds each gh call; jq is the real one."""
    asked, real = [], subprocess.run
    state = {"asked": asked, "refuse": REFUSED, 
             "status_answer": {"statuses": [{"context": "deploy", "state": "pending", "target_url": "https://x/s"}]}}

    def run(cmd, **kw):
        if cmd[0] != "gh":
            return real(cmd, **kw)
        asked.append(cmd[1:])
        path = cmd[2] if cmd[1] == "api" else ""
        if cmd[1:3] == ["pr", "checks"]:
            return (subprocess.CompletedProcess(cmd, 1, "", state["refuse"] + "\n") if state["refuse"]
                    else subprocess.CompletedProcess(cmd, 8, "as GitHub said\n", ""))
        if cmd[1:3] in (["pr", "view"], ["pr", "list"]):
            if any("statusCheckRollup" in a for a in cmd):
                if state["refuse"]:
                    return subprocess.CompletedProcess(cmd, 1, "", state["refuse"] + "\n")
                return subprocess.CompletedProcess(cmd, 0, "as GitHub said\n", "")
            return subprocess.CompletedProcess(cmd, 0, json.dumps(PR if cmd[2] == "view" else [PR, PR]), "")
        doc = (RUNS if "/actions/runs?" in path else state["status_answer"] if path.endswith("/status")
               else JOBS[path.split("/runs/")[1].split("/")[0]])
        return subprocess.CompletedProcess(cmd, 0, json.dumps(doc), "")

    monkeypatch.setattr(pr_view_cli.subprocess, "run", run)
    return state


def run(*args):
    r = CliRunner().invoke(main, list(args))
    return r.exit_code, r.stdout, r.stderr


def view(*args):
    return run("pr-view", *args)


def test_an_allowed_read_is_githubs_own_answer(gh):
    gh["refuse"] = ""
    assert view("5", "-R", "o/r", "--json", "statusCheckRollup", "-q", ".x") == (0, "as GitHub said\n", "")
    assert gh["asked"] == [["pr", "view", "5", "-R", "o/r", "--json", "statusCheckRollup", "-q", ".x"]]


@pytest.mark.parametrize("args", [
    ("5", "-R", "o/r", "--json", "state,statusCheckRollup"),
    ("5", "--repo=o/r", "--json=state,statusCheckRollup"),
    ("https://github.com/o/r/pull/5", "--json", "state,statusCheckRollup"),     # the repo is the address's, not this folder's
])
def test_a_refused_read_has_each_job_and_status_in_githubs_shape(gh, args):
    code, out, err = view(*args)
    doc = json.loads(out)
    assert code == 0 and set(doc) == {"state", "statusCheckRollup"}
    assert [(c.get("name") or c.get("context"), c.get("workflowName"), c.get("status") or c.get("state"), c.get("conclusion"))
            for c in doc["statusCheckRollup"]] == [
        ("Backend tests", "CI", "COMPLETED", "FAILURE"), ("Lint", "CI", "IN_PROGRESS", ""),
        ("CodeQL", "CodeQL", "QUEUED", ""), ("deploy", None, "PENDING", None)]
    assert "workflow jobs" in err       # says what it is not: checks another app posts
    assert all("repos/o/r/" in a[1] for a in gh["asked"] if a[0] == "api")


def test_the_callers_filter_runs_on_it(gh):
    code, out, _ = view("5", "--json", "state,statusCheckRollup", "-q",
                        '.state+" "+([.statusCheckRollup[]|select(.conclusion=="FAILURE")|.name]|join(","))')
    assert (code, out) == (0, "OPEN Backend tests\n")


def test_a_filter_that_fails_is_an_error(gh):
    code, out, err = view("5", "--json", "statusCheckRollup", "--jq", ".[[")
    assert code != 0 and not out and "jq" in err


def test_another_error_is_passed_on_as_it_is(gh):
    gh["refuse"] = "no pull requests found"
    assert view("5", "--json", "statusCheckRollup") == (1, "", "no pull requests found\n")


def test_jobs_it_cannot_read_are_an_error_never_no_checks(gh, monkeypatch):
    monkeypatch.setitem(JOBS, "1", {"message": "Resource not accessible by personal access token"})
    code, out, err = view("5", "--json", "statusCheckRollup")
    assert code == 4 and not out and "not accessible" in err


def test_commit_statuses_it_may_not_read_are_named_and_the_jobs_still_come(gh):
    gh["status_answer"] = {"message": "Resource not accessible by personal access token"}
    code, out, err = view("5", "--json", "statusCheckRollup", "-q", ".statusCheckRollup|length")
    assert (code, out) == (0, "3\n") and "may not read commit statuses" in err


def test_a_list_has_each_ones_checks(gh):
    code, out, _ = run("pr-list", "-R", "o/r", "--json", "number,statusCheckRollup", "-q", ".[]|[.number,(.statusCheckRollup|length)]")
    assert (code, out) == (0, "[5,4]\n[5,4]\n")


def test_checks_it_may_read_are_githubs_own_answer(gh):
    gh["refuse"] = ""
    assert run("pr-checks", "5", "--watch", "--json", "name") == (8, "as GitHub said\n", "")
    assert gh["asked"] == [["pr", "checks", "5", "--watch", "--json", "name"]]


@pytest.mark.parametrize("args, waits", [
    ((), 0), (("https://github.com/o/r/pull/5",), 0), (("a-branch", "-R", "o/r", "--required"), 0),
    (("5", "--watch", "-i", "5", "--fail-fast"), pr_view_cli.DEFAULT_WAIT)])
def test_refused_checks_are_read_as_canopy_wait_reads_them(gh, monkeypatch, args, waits):
    read = []
    monkeypatch.setattr(pr_view_cli, "read_checks", lambda n, repo: read.append((n, repo)) or (3, "2 running"))
    monkeypatch.setattr(pr_view_cli, "wait_until", lambda r, seconds: read.append(seconds) or r())
    code, out, err = run("pr-checks", *args)
    assert code == 3 and "2 running" in out and read == [waits, (5, "o/r")]
    assert ("which checks are required" in err) == ("--required" in args)
    assert not {"--watch", "--fail-fast", "-i", "--required"} & set(gh["asked"][1])


def test_refused_checks_as_json_have_the_fields_asked_for(gh):
    code, out, err = run("pr-checks", "5", "--json", "name,state,bucket")
    assert code == 0 and "workflow jobs" in err
    assert json.loads(out) == [
        {"name": "Backend tests", "state": "FAILURE", "bucket": "fail"}, {"name": "Lint", "state": "IN_PROGRESS", "bucket": "pending"},
        {"name": "CodeQL", "state": "QUEUED", "bucket": "pending"}, {"name": "deploy", "state": "PENDING", "bucket": "pending"}]


def test_checks_whose_jobs_cannot_be_read_are_an_error(gh, monkeypatch):
    monkeypatch.setitem(JOBS, "1", {"message": "Resource not accessible by personal access token"})
    assert run("pr-checks", "5", "--json", "name")[0] == 4
