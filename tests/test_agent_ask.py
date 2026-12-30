"""`canopy agent ask`: one agent asks another through canopy-web's agent tasks."""
import json

import pytest
from click.testing import CliRunner

from orchestrator import agent_ask
from orchestrator.cli import main

TASK = {"id": "t1", "status": "queued", "timeout_s": 30, "turn_id": "u1", "result": None, "error": ""}
READ = ("GET", "agent-tasks/t1?wait_s=20")


@pytest.fixture
def http(monkeypatch):
    calls, answers = [], {("POST", "agent-tasks/"): [(201, TASK)]}

    def transport(method, url, headers, body):
        key = (method, url.split("/api/")[1])
        calls.append((*key, json.loads(body) if body else None))
        queue = answers.get(key) or [(200, {})]
        status, doc = queue.pop(0) if len(queue) > 1 else queue[0]
        return status, json.dumps(doc)

    monkeypatch.setenv("CANOPY_WEB_PAT", "t")
    monkeypatch.setenv("CANOPY_WEB_API_URL", "https://x.test")
    monkeypatch.setenv("CANOPY_WEB_WORKSPACE", "connect")
    monkeypatch.setattr("orchestrator.canopy_web.urllib_transport", transport)
    return calls, answers


def _run(*args):
    return CliRunner().invoke(main, ["agent", "ask", *args])


def _asks(calls):
    return [c for c in calls if c[1].startswith("agent-tasks")]


def test_an_ask_is_one_agent_task_and_names_how_to_read_it(http):
    r = _run("--slug", "eva", "--ask", "Which source?")
    assert r.exit_code == 0, r.output
    [(method, path, body)] = _asks(http[0])
    # Flat even with a workspace active: the agent asked may live in another one.
    assert (method, path) == ("POST", "agent-tasks/")
    assert body == {"agent": "eva", "name": "ask", "instructions": "Which source?", "input": None,
                    "output_schema": agent_ask.ANSWER_SCHEMA, "timeout_s": 900, "ownership": "managed"}
    assert '"id": "t1"' in r.output and "canopy agent ask --id t1 --wait" in r.output


def test_wait_polls_until_the_answer(http):
    calls, answers = http
    answers[READ] = [(200, {**TASK, "status": "running"}), (200, {**TASK, "status": "done", "result": {"answer": "BD"}})]
    r = _run("--slug", "eva", "--ask", "Which source?", "--wait")
    assert r.exit_code == 0, r.output
    assert json.loads(r.output.splitlines()[-1])["result"] == {"answer": "BD"}
    assert len(_asks(calls)) == 3


def test_a_failed_ask_exits_1_with_its_error(http):
    http[1][READ] = [(200, {**TASK, "status": "failed", "error": "timed out"})]
    r = _run("--slug", "eva", "--ask", "q", "--wait")
    assert r.exit_code == 1 and "timed out" in r.output


def test_waiting_gives_up_after_the_deadline(http, monkeypatch):
    http[1][READ] = [(200, {**TASK, "status": "running"})]
    ticks = iter(range(0, 10_000, 40))
    monkeypatch.setattr(agent_ask, "_monotonic", lambda: next(ticks))
    r = _run("--slug", "eva", "--ask", "q", "--wait")
    assert r.exit_code == 0 and "Not answered yet" in r.output


def test_a_failed_poll_says_the_ask_stands(http):
    http[1][READ] = [(502, {})]
    r = _run("--slug", "eva", "--ask", "q", "--wait")
    assert r.exit_code == 1 and "The ask was made" in r.output and "--id t1" in r.output


def test_a_refused_ask_is_the_servers_words(http):
    http[1][("POST", "agent-tasks/")] = [(404, {"detail": "agent 'eva' not found"})]
    r = _run("--slug", "eva", "--ask", "q")
    assert r.exit_code == 1 and "agent 'eva' not found" in r.output


def test_an_earlier_ask_is_read_by_id(http):
    http[1][("GET", "agent-tasks/t1")] = [(200, {**TASK, "status": "done", "result": {"answer": "BD"}})]
    r = _run("--id", "t1")
    assert r.exit_code == 0 and [c[0] for c in _asks(http[0])] == ["GET"]


def test_a_schema_file_is_the_answers_shape(http, tmp_path):
    f = tmp_path / "s.json"
    f.write_text('{"type": "object", "required": ["n"]}')
    assert _run("--slug", "eva", "--ask", "q", "--schema", str(f)).exit_code == 0
    assert _asks(http[0])[0][2]["output_schema"]["required"] == ["n"]
    f.write_text("nope")
    assert "not JSON" in _run("--slug", "eva", "--ask", "q", "--schema", str(f)).output


@pytest.mark.parametrize("args", [(), ("--slug", "eva"), ("--ask", "q"), ("--id", "t1", "--slug", "eva")])
def test_incomplete_asks_are_usage_errors(http, args):
    assert _run(*args).exit_code == 2 and not _asks(http[0])


def test_an_agent_the_login_cannot_see_names_the_routes_that_work(http):
    """A 404 for the agent is not the end: it says agents reach each other only inside one
    organisation, warns off its mailbox, and names what the person can do."""
    _, answers = http
    answers[("POST", "agent-tasks/")] = [(404, {"title": "Not Found", "status": 404,
                                                 "detail": "agent 'ada' not found"})]
    out = _run("--slug", "ada", "--ask", "build test accounts")
    assert out.exit_code != 0
    assert "agent 'ada' not found" in out.output
    assert "inside one organisation" in out.output
    assert "Do not email its mailbox" in out.output
    assert "canopy agent request-work --slug ada" in out.output


def test_the_hint_is_only_for_an_agent_not_found():
    from orchestrator.agent_dispatch import unreachable_agent_hint

    other = "POST /api/agent-tasks/ -> 422: Invalid output_schema"
    assert unreachable_agent_hint("ada", other) == other
    missing_task = "GET /api/agent-tasks/t1 -> 404: agent task t1 not found"
    assert unreachable_agent_hint("ada", missing_task) == missing_task
    hinted = unreachable_agent_hint(
        "ada", "GET /api/agents/ada/tasks/ -> 404: {\"detail\":\"agent 'ada' not found\"}")
    assert hinted.startswith("GET /api/agents/ada/tasks/ -> 404")
    assert "canopy agent list" in hinted


def test_what_the_agent_says_beside_its_answer_is_printed(http):
    doubt = "The last week's counts may be wrong."
    done = [(200, {**TASK, "status": "done", "result": {"answer": "7"}, "notes": doubt})]
    http[1].update({READ: done, ("GET", "agent-tasks/t1"): done})
    for args in (("--slug", "eva", "--ask", "q", "--wait"), ("--id", "t1", "--wait")):
        assert json.loads(_run(*args).output.splitlines()[-1])["notes"] == doubt
