"""`canopy agent request-work`: an agent asks its person to hand work to their agent in another organisation."""
import json

import pytest
from click.testing import CliRunner

from orchestrator.cli import main

OUT = {"id": 41, "status": "pending", "agent": "ada", "title": "T", "covers": "build it", "turn_id": "",
       "approve_url": "https://x.test/approvals/41", "outcome": "Waiting for a decision."}
ARGS = ("--slug", "ada", "--title", "T", "--covers", "build it", "--prompt", "Do the thing.")


@pytest.fixture
def http(monkeypatch):
    calls, answers = [], {"POST": (201, OUT), "GET": (200, OUT)}

    def transport(method, url, headers, body):
        path = url.split("/api/")[1]
        if not path.startswith("me/work-requests"):
            return 200, "{}"
        calls.append((method, path, json.loads(body) if body else None))
        status, doc = answers[method]
        return status, json.dumps(doc)

    monkeypatch.setenv("CANOPY_WEB_PAT", "t")
    monkeypatch.setenv("CANOPY_WEB_API_URL", "https://x.test")
    monkeypatch.setattr("orchestrator.canopy_web.urllib_transport", transport)
    return calls, answers


def _run(*args):
    return CliRunner().invoke(main, ["agent", "request-work", *args])


def test_it_asks_the_person_and_shows_their_link(http):
    r = _run(*ARGS)
    assert r.exit_code == 0, r.output
    assert http[0] == [("POST", "me/work-requests/",
                        {"agent": "ada", "title": "T", "covers": "build it", "brief": "Do the thing."})]
    assert "Nothing has started" in r.output and "https://x.test/approvals/41" in r.output


def test_the_brief_can_come_from_a_file(http, tmp_path):
    f = tmp_path / "brief.md"
    f.write_text("From a file.\n", encoding="utf-8")
    assert _run(*ARGS[:6], "--prompt-file", str(f)).exit_code == 0
    assert http[0][0][2]["brief"] == "From a file."


def test_reading_one_back_names_the_turn_doing_it(http):
    http[1]["GET"] = (200, {**OUT, "status": "done", "turn_id": "u9", "outcome": "Approved by Jo and done."})
    r = _run("--id", "41")
    assert r.exit_code == 0 and http[0] == [("GET", "me/work-requests/41", None)]
    assert "u9" in r.output and "Approve at" not in r.output


def test_one_started_at_once_says_so_and_where_to_stop_it(http):
    http[1]["POST"] = (201, {**OUT, "status": "done", "turn_id": "u9", "outcome": "Started from Jo's conversation."})
    r = _run(*ARGS)
    assert r.exit_code == 0 and "u9" in r.output and "stop it, at https://x.test/approvals/41" in r.output
    assert "Nothing has started" not in r.output


def test_one_that_waits_says_why(http):
    http[1]["POST"] = (201, {**OUT, "waits_because": "it mentions deleting"})
    assert "It waits because it mentions deleting." in _run(*ARGS).output


@pytest.mark.parametrize("args,says", [
    (ARGS[:4] + ARGS[6:], "--covers is required"),
    (ARGS[:6], "--prompt or --prompt-file is required"),
    (ARGS[:7] + ("x" * 12001,), "at most 12000"),
    (ARGS + ("--id", "3"), "leave the rest out"),
])
def test_an_incomplete_ask_sends_nothing(http, args, says):
    r = _run(*args)
    assert r.exit_code == 2 and says in r.output and http[0] == []


def test_a_refusal_is_said_as_canopy_web_said_it(http):
    http[1]["POST"] = (422, {"detail": "'ada' is not an agent jo@x can approve work for"})
    r = _run(*ARGS)
    assert r.exit_code == 1 and "can approve work for" in r.output


def test_an_older_canopy_web_is_named_as_the_reason(http):
    http[1]["POST"] = (404, {"detail": "Not Found"})
    r = _run(*ARGS)
    assert r.exit_code == 1 and "no work requests yet" in r.output
