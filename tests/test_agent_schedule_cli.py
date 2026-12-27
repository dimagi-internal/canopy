"""`canopy agent schedule`: the agent's schedules on canopy-web, without calling its routes by hand."""
import json

import pytest
from click.testing import CliRunner

from orchestrator import agent_cli
from orchestrator.agent_client import AgentClient

ROUTE = "/api/agents/hal/schedules/"
ROW = {"id": 7, "name": "morning", "prompt": "Do a turn\nmore", "job": "", "cron": "0 9 * * *", "timezone": "UTC",
       "enabled": True, "next_runs": ["2026-01-02T09:00:00Z"], "run_once_at": None, "paused_until": None}


@pytest.fixture
def web(monkeypatch):
    """What reaches canopy-web, from the command down to the route."""
    sent = []

    def call(self, method, path, body=None):
        sent.append((method, path, body))
        return {"items": [ROW, {**ROW, "id": 8, "name": "later", "enabled": False, "next_runs": [], "cron": "",
                                "run_once_at": "2026-01-03T09:00:00Z"}]} if method == "GET" else {"id": 7}
    monkeypatch.setattr(AgentClient, "_call", call)
    return sent


def run(*args):
    r = CliRunner().invoke(agent_cli.agent, ["schedule", *args, "--slug", "hal"])
    return r.exit_code, r.output


def test_list_says_when_each_runs_and_what(web):
    code, out = run("list")
    assert code == 0 and "7  morning  0 9 * * * (UTC)  next 2026-01-02T09:00:00Z\n    Do a turn\n" in out
    assert "8  later  once 2026-01-03T09:00:00Z  off" in out
    assert [r["id"] for r in json.loads(run("list", "--json-output")[1])] == [7, 8]


def test_add_a_recurring_one_and_a_single_later_turn(web):
    assert run("add", "--name", "n", "--prompt", "p", "--cron", "0 9 * * 1")[0] == 0
    assert run("add", "--name", "n", "--prompt", "p", "--once", "2026-01-31T09:00", "--timezone", "Africa/Lagos")[0] == 0
    assert web == [("POST", ROUTE, {"name": "n", "prompt": "p", "timezone": "UTC", "cron": "0 9 * * 1"}),
                   ("POST", ROUTE, {"name": "n", "prompt": "p", "timezone": "Africa/Lagos", "run_once_at": "2026-01-31T09:00"})]


@pytest.mark.parametrize("args", [("--prompt", "p"), ("--prompt", "p", "--cron", "0 9 * * 1", "--once", "2026-01-31T09:00"),
                                  ("--cron", "0 9 * * 1")])
def test_add_needs_one_time_and_something_to_do(web, args):
    assert run("add", "--name", "n", *args)[0] == 2 and web == []


def test_pause_resume_and_remove(web):
    for args in (("pause", "7"), ("pause", "7", "--until", "2026-02-01"), ("resume", "7"), ("remove", "7")):
        assert run(*args)[0] == 0
    assert web == [("PATCH", ROUTE + "7", {"enabled": False}), ("PATCH", ROUTE + "7", {"paused_until": "2026-02-01"}),
                   ("PATCH", ROUTE + "7", {"enabled": True, "paused_until": None}), ("DELETE", ROUTE + "7", None)]
