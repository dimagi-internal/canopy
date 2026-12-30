"""`canopy deploy <pr>`: one deploy for a change, however many sessions ask, and none while deploys are on hold."""
import base64
import json
import subprocess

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


@pytest.fixture
def github(monkeypatch):
    """A repo whose PR 7 is merged as MINE. A run is (id, status, conclusion, headSha)."""
    state = {"pr": "MERGED", "runs": [], "holds": [], "workflow": TIP, "ships": {}, "started": [], "refuses": "", "now": 0.0,
             "unread": ""}

    def run(cmd, **kw):
        path = cmd[-1]
        if state["unread"] and state["unread"] in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "HTTP 502")
        if cmd[1] == "pr":
            merged = state["pr"] == "MERGED"
            out = {"state": state["pr"], "mergeCommit": {"oid": MINE} if merged else None, "baseRefName": "main",
                   "mergedAt": "2026-12-24T22:31:00Z" if merged else None, "title": "A fix"}
        elif cmd[1:3] == ["run", "list"]:
            out = [{"databaseId": i, "status": s, "conclusion": c, "headSha": sha, "createdAt": "2026-12-24T22:30:00Z",
                    "updatedAt": "2026-12-24T22:50:00Z"} for i, s, c, sha in state["runs"]]
        elif cmd[1:3] == ["workflow", "run"]:
            state["started"].append(cmd[3:])
            return subprocess.CompletedProcess(cmd, 1 if state["refuses"] else 0, "", state["refuses"])
        elif cmd[1] == "issue":
            out = state["holds"]
        elif "/contents/" in path:
            out = {"content": base64.b64encode(state["workflow"].encode()).decode()}
        elif "/compare/" in path:
            out = {"status": "behind"}
        elif path.endswith("/jobs"):
            out = {"jobs": [{"id": 1, "status": "completed" if state["now"] >= 15 and state["ships"] else "in_progress"}]}
        elif path.endswith("/logs"):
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
