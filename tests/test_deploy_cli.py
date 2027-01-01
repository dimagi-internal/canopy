"""`canopy deploy <pr>`: one deploy for a change, however many sessions ask, and none while deploys are on hold."""
import base64
import json
import subprocess
from datetime import datetime, timezone

import pytest
from click.testing import CliRunner

from orchestrator import wait_cli
from orchestrator.cli import main
from tests.test_gating_baseline_own_repo import EDITOR, READ_WRITE, _built_world, envelope, hook, world  # noqa: F401

MINE, OLDER = "a" * 40, "b" * 40
TIP = """
on:
  workflow_dispatch:
    inputs:
      reason: {required: true}
      session: {required: true}
jobs: {guard: {steps: [{run: 'echo "Deploying main tip $TIP"'}]}}
"""


@pytest.fixture(autouse=True)
def no_live_canopy_web(monkeypatch):
    """A test that forgets to stand in for canopy-web fails, and never asks the real one."""
    from orchestrator import canopy_web

    def call(*args, **kw):
        raise AssertionError(f"canopy-web was asked: {args}")
    monkeypatch.setattr(canopy_web, "call", call)


@pytest.fixture
def github(monkeypatch):
    """A repo whose only PR is merged as MINE. A run is (id, status, conclusion, headSha)."""
    state = {"pr": "MERGED", "runs": [], "holds": [], "workflow": TIP, "ships": {}, "started": [], "refuses": "", "now": 0.0,
             "unread": "", "after": None, "cancelled": []}

    def run(cmd, **kw):
        path = cmd[-1]
        if state["unread"] and state["unread"] in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "HTTP 502")
        if cmd[1] == "pr":
            merged = state["pr"] == "MERGED"
            out = {"state": state["pr"], "mergeCommit": {"oid": MINE} if merged else None, "baseRefName": "main",
                   "mergedAt": "2026-12-24T22:31:00Z" if merged else None, "title": "A fix"}
        elif cmd[1:3] == ["run", "list"]:
            if "--branch" not in cmd and state.get("second") == "unread":
                return subprocess.CompletedProcess(cmd, 1, "", "HTTP 502")
            if state.get("listings") and "--branch" in cmd:
                state["runs"] = state["listings"].pop(0) if len(state["listings"]) > 1 else state["listings"][0]
            out = [{"databaseId": i, "status": s, "conclusion": c, "headSha": sha, "createdAt": "2026-12-24T22:30:00Z",
                    "updatedAt": "2026-12-24T22:50:00Z"} for i, s, c, sha in state["runs"]]
        elif cmd[1:3] == ["workflow", "run"]:
            state["started"].append(cmd[3:])
            if state["after"]:
                state["listings"] = [list(runs) for runs in state["after"]]
            return subprocess.CompletedProcess(cmd, 1 if state["refuses"] else 0, "https://github.com/o/r/actions/runs/50\n"
                                               if state["after"] else "", state["refuses"])
        elif cmd[1:3] == ["run", "cancel"]:
            state["cancelled"].append(cmd[3])
            out = {}
        elif cmd[1] == "issue":
            out = state["holds"]
        elif "/contents/" in path:
            out = {"content": base64.b64encode(state["workflow"].encode()).decode()}
        elif "/compare/" in path:
            out = {"status": "behind"}
        elif path.endswith("/jobs"):
            out = {"jobs": [{"id": 1, "status": "completed" if state["now"] >= 15 and state["ships"] else "in_progress"}]}
        elif path.endswith("/logs"):
            if state.get("log"):
                return subprocess.CompletedProcess(cmd, 1, "", state["log"])
            if state.get("no_log"):
                return subprocess.CompletedProcess(cmd, 1, "", "gh: Not Found (HTTP 404)")
            return subprocess.CompletedProcess(cmd, 0, f"Deploying main tip {state['ships']['sha']}.", "")
        else:
            raise AssertionError(cmd)
        return subprocess.CompletedProcess(cmd, 0, json.dumps(out), "")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(wait_cli.wait_until, "__kwdefaults__", {
        **wait_cli.wait_until.__kwdefaults__, "clock": lambda: state["now"],
        "sleep": lambda s: state.update(now=state["now"] + s)})
    monkeypatch.setenv("CANOPY_AGENT", "helper")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "1234567890")
    return state


def deploy(*args):
    r = CliRunner().invoke(main, ["deploy", "7", "-R", "o/r", *args])
    assert r.exception is None or isinstance(r.exception, SystemExit), r.exception
    return r.exit_code, r.output


def test_it_starts_one_that_says_what_ships_and_who_asked(github):
    github["runs"] = [(1, "completed", "cancelled", MINE), (2, "completed", "failure", MINE)]
    code, out = deploy()
    assert code == 0 and "started a deploy" in out and "run 2: failure" in out
    assert github["started"] == [["deploy-labs.yml", "--ref", "main", "--repo", "o/r", "-f", "reason=#7: A fix",
                                  "-f", "session=helper 12345678"]]


@pytest.mark.parametrize("run", [
    (3, "queued", "", MINE), (3, "in_progress", "", MINE), (3, "completed", "success", MINE),
    (3, "pending", "", OLDER)])             # asked for before the merge, not begun: it ships main as it is when it begins
def test_a_run_that_has_it_or_will_is_not_doubled(github, run):
    github["runs"] = [run]
    code, out = deploy()
    assert code == 0 and "run 3" in out and "no deploy started" in out and not github["started"]


def test_a_waiting_run_of_a_workflow_that_ships_an_older_commit_does_not_count(github):
    github.update(runs=[(3, "queued", "", OLDER)], workflow="on: {workflow_dispatch: }\njobs: {}\n")
    assert deploy()[0] == 0
    assert github["started"] == [["deploy-labs.yml", "--ref", "main", "--repo", "o/r"]]          # it takes no inputs


def test_a_run_that_just_began_is_asked_what_it_ships(github):
    github["runs"] = [(3, "in_progress", "", OLDER)]
    code, out = deploy()
    assert code == 3 and "not known" in out and not github["started"]
    github.update(now=0.0, ships={"sha": MINE})
    assert deploy()[0] == 0 and not github["started"]
    github.update(now=0.0, ships={"sha": OLDER})
    assert deploy()[0] == 0 and len(github["started"]) == 1


def test_a_run_that_just_ended_and_whose_log_is_not_there_yet_is_not_doubled(github, monkeypatch):
    monkeypatch.setattr(wait_cli, "_now", lambda: datetime(2026, 12, 24, 22, 51, tzinfo=timezone.utc))
    github.update(runs=[(3, "completed", "success", OLDER)], ships={"sha": MINE}, no_log=True, now=20.0)
    code, out = deploy()
    assert code == 3 and "does not give its log yet" in out and not github["started"]


def test_nothing_is_started_when_a_second_look_at_the_runs_fails(github):
    github["second"] = "unread"
    code, out = deploy()
    assert code == 3 and "not known yet" in out and not github["started"]


ANSWER = "answer the person now"


@pytest.mark.parametrize("now", ["2026-12-24T22:33:00Z", "2026-12-25T22:33:00Z"])
def test_it_looks_again_after_a_pause_before_it_starts_one(github, monkeypatch, now):
    monkeypatch.setattr(wait_cli, "_now", lambda: datetime.fromisoformat(now.replace("Z", "+00:00")))
    github["listings"] = [[], [(4, "in_progress", "", MINE)]]
    code, out = deploy()
    assert code == 0 and "run 4: in_progress, carries it" in out and not github["started"] and github["now"] > 0


def test_it_starts_one_when_none_ran_however_fresh_the_merge(github, monkeypatch):
    monkeypatch.setattr(wait_cli, "_now", lambda: datetime(2026, 12, 24, 22, 33, tzinfo=timezone.utc))
    code, out = deploy()
    assert code == 0 and len(github["started"]) == 1 and out.count(ANSWER) == 1


def test_it_starts_one_after_a_failed_one_however_fresh_the_merge(github, monkeypatch):
    monkeypatch.setattr(wait_cli, "_now", lambda: datetime(2026, 12, 24, 22, 53, tzinfo=timezone.utc))
    github["runs"] = [(3, "completed", "failure", MINE)]
    code, out = deploy()
    assert code == 0 and "run 3: failure" in out and len(github["started"]) == 1


def test_a_log_that_cannot_be_read_starts_nothing_however_old(github):
    github.update(runs=[(3, "completed", "success", OLDER)], ships={"sha": MINE}, log="gh: HTTP 502", now=20.0)
    code, out = deploy()
    assert code == 3 and "not known yet" in out and "gh workflow run" in out and not github["started"]


def test_a_live_change_says_nothing_of_answering(github):
    github["runs"] = [(3, "completed", "success", MINE)]
    code, out = deploy()
    assert code == 0 and ANSWER not in out


OURS, FIRST = (50, "pending", "", MINE), (49, "in_progress", "", MINE)


@pytest.mark.parametrize("after", [
    [[], [FIRST, OURS]],                                                    # listed late
    [[(49, "queued", "", OLDER), OURS]],                                    # not begun, and it ships main as it is
])
def test_when_another_session_was_first_by_seconds_its_own_run_is_cancelled(github, after):
    github["after"] = after
    code, out = deploy()
    assert code == 0 and github["cancelled"] == ["50"] and "run 49 was started first" in out


@pytest.mark.parametrize("after", [
    [[OURS]], [[OURS, (51, "pending", "", MINE)]],                          # alone, or first
    [[(49, "pending", "", MINE), OURS], [(49, "completed", "cancelled", MINE), OURS]],      # GitHub replaced the other by ours
    [[FIRST, (50, "in_progress", "", MINE)]], [[]], [[(50, "completed", "cancelled", MINE), (51, "pending", "", MINE)]],
])
def test_it_never_cancels_the_only_one_nor_anybody_elses(github, after):
    github["after"] = after
    code, out = deploy()
    assert code == 0 and "started a deploy: run 50" in out and not github["cancelled"]


def test_one_that_began_without_the_change_is_no_double(github):
    github.update(after=[[(49, "in_progress", "", OLDER), OURS]], ships={"sha": OLDER})
    assert deploy()[0] == 0 and not github["cancelled"]


@pytest.mark.parametrize("state, code, says", [
    ({"holds": [{"title": "Rolled back", "url": "https://x/1"}]}, 1, "on hold: Rolled back https://x/1"),
    ({"unread": "issue"}, 4, "on hold could not be read"),
    ({"unread": "list"}, 4, "could not read GitHub"),
    ({"pr": "OPEN"}, 1, "Merge it first"),
])
def test_nothing_is_started_when_it_may_not_be_or_that_is_not_known(github, state, code, says):
    github.update(state)
    got, out = deploy()
    assert got == code and says in out and not github["started"]


def test_a_refusal_by_github_is_said(github):
    github["refuses"] = "HTTP 403: Resource not accessible"
    code, out = deploy()
    assert code == 1 and "not started: HTTP 403" in out


def test_with_wake_the_conversation_is_started_again(github, monkeypatch):
    from orchestrator import canopy_web
    asked = []
    monkeypatch.setattr(canopy_web, "call", lambda method, path, body=None, **kw: asked.append(body) or {
        "watching": True, "link": "l", "expires_at": "e", "note": "End your turn."})
    github["runs"] = [(3, "queued", "", MINE)]
    code, out = deploy("--wake", "--hours", "2")
    assert code == 3 and "End your turn." in out
    assert asked == [{"repo": "o/r", "number": 7, "until": "deployed", "workflow": "deploy-labs.yml", "hours": 2}]


# --- the rails that judge a `gh workflow run` judge this too ----------------------------------------------------

@pytest.mark.parametrize("command", ["canopy deploy 3 -R dimagi-internal/trellis", "canopy deploy 3 --workflow x.yml",
                                     "bash -c 'canopy deploy 3 --repo=dimagi-internal/trellis'"])
def test_someone_who_may_not_change_the_agent_cannot_deploy_its_repo(world, command):  # noqa: F811
    envelope(world, READ_WRITE)
    code, said = hook(world, command)
    assert code == 2 and "canopy deploy" in said
    assert hook(world, "canopy deploy 3 -R other/repo") == (0, "")
    envelope(world, EDITOR)
    assert hook(world, command) == (0, "")


def test_an_agents_own_rail_on_gh_workflow_run_holds_for_it(world):  # noqa: F811
    rule = {"tool": "Bash", "pattern": r"\bgh\s+workflow\s+run\b.*ship\.yml", "message": "BLOCKED: not this one"}
    (world["agent"] / "config" / "gating.json").write_text(json.dumps({"slug": "trellis", "channels": [], "deny": [rule]}))
    envelope(world, EDITOR)
    for command in ("canopy deploy 3 -R o/r --workflow ship.yml", "canopy deploy 3 -R o/r --workflow=ship.yml"):
        assert hook(world, command)[0] == 2
    assert hook(world, "canopy deploy 3 -R o/r") == (0, "")
