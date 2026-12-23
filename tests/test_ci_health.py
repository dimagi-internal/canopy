"""`canopy ci health`: a quiet repo is never evidence of an outage, and one working control disproves one."""
from datetime import datetime, timedelta, timezone

import pytest

from orchestrator import ci_health as ci


def row(commits, runs, executed, scheduled=0):
    return {"repo": "r", "commits": commits, "triggered_runs": runs,
            "executed_runs": executed, "scheduled_runs": scheduled}


# --- a quiet repo -------------------------------------------------------

def test_quiet_repo_is_never_evidence():
    """THE bug. A repo with no commits produces no runs — correctly. Reading that
    as an outage sends someone to audit billing for a non-problem."""
    assert ci.classify(row(commits=0, runs=0, executed=0)) == "idle"


def test_quiet_repo_stays_idle_even_with_scheduled_runs_passing():
    """Nightly green + zero push runs looked like 'push is broken, schedule isn't'.
    With no commits it means nothing either way."""
    assert ci.classify(row(commits=0, runs=0, executed=0, scheduled=5)) == "idle"


def test_active_repo_with_executed_runs_is_a_control():
    assert ci.classify(row(commits=3, runs=3, executed=3)) == "control"


def test_active_repo_with_no_runs_is_suspect():
    assert ci.classify(row(commits=3, runs=0, executed=0)) == "suspect"


# --- the created-but-never-ran case the incident actually produced ----------

def test_runs_created_but_none_executed_is_stalled_not_control():
    """During the incident, webhooks were ~15% live so runs APPEARED, then were
    killed at ~15min with zero steps. Counting those as a working control would
    suppress a real escalation — the dangerous direction."""
    assert ci.classify(row(commits=2, runs=2, executed=0)) == "stalled"


def test_one_executed_run_among_dead_ones_still_proves_ci_works():
    assert ci.classify(row(commits=4, runs=4, executed=1)) == "control"


# --- window normalisation ---------------------------------------------------

@pytest.mark.parametrize("raw,end,expected", [
    ("2026-08-03", False, "2026-08-03T00:00:00Z"),
    ("2026-08-03", True, "2026-08-03T23:59:59Z"),
    ("2026-08-03T16:57:00Z", False, "2026-08-03T16:57:00Z"),
    ("2026-08-03T16:57:00", False, "2026-08-03T16:57:00Z"),
])
def test_normalize_accepts_dates_and_timestamps(raw, end, expected):
    assert ci.normalize(raw, end=end) == expected


# --- job-level execution proof ---------------------------------------------

def test_run_with_no_steps_is_not_executed(monkeypatch):
    """A job cancelled while queued reports steps: [] — the fingerprint of
    'no runner was ever assigned'."""
    monkeypatch.setattr(ci, "gh_json", lambda p: {"jobs": [{"steps": []}]})
    assert ci._run_actually_executed("o", "r", 1) is False


def test_run_with_steps_is_executed(monkeypatch):
    monkeypatch.setattr(ci, "gh_json", lambda p: {"jobs": [{"steps": [{"name": "checkout"}]}]})
    assert ci._run_actually_executed("o", "r", 1) is True


def test_unreachable_jobs_endpoint_does_not_fabricate_a_control(monkeypatch):
    """gh failure must not read as 'it executed' — fail toward NOT having a control."""
    monkeypatch.setattr(ci, "gh_json", lambda p: None)
    assert ci._run_actually_executed("o", "r", 1) is False


# --- gh_json must never report a blank reason -------------------------------------
# Reading only stderr yields an EMPTY
# message when the tool wrote its error to stdout (gh does this; so does `claude -p` for
# budget errors), and `.splitlines()[:1]` on an empty string printed a literal "[]".
import subprocess
from unittest.mock import patch


def _run(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


def test_failure_reason_falls_back_to_stdout(capsys):
    with patch.object(ci.subprocess, "run", return_value=_run(1, "boom on stdout", "")):
        assert ci.gh_json("/x") is None
    assert "boom on stdout" in capsys.readouterr().err


def test_failure_with_both_streams_empty_still_says_something(capsys):
    with patch.object(ci.subprocess, "run", return_value=_run(1, "", "")):
        assert ci.gh_json("/x") is None
    err = capsys.readouterr().err
    assert "no output on either stream" in err
    assert "[]" not in err, "an empty stderr used to print a bare list repr"


def test_stderr_is_preferred_when_present(capsys):
    with patch.object(ci.subprocess, "run", return_value=_run(1, "out", "the real error")):
        assert ci.gh_json("/x") is None
    assert "the real error" in capsys.readouterr().err


def test_unparseable_json_is_reported_not_silent(capsys):
    """Returning None silently reads as 'the API said nothing' — a different and far more
    benign fact than 'we could not parse what it said'."""
    with patch.object(ci.subprocess, "run", return_value=_run(0, "<html>nope</html>", "")):
        assert ci.gh_json("/x") is None
    assert "unparseable JSON" in capsys.readouterr().err


def test_success_still_parses(capsys):
    with patch.object(ci.subprocess, "run", return_value=_run(0, '[{"a":1}]', "")):
        assert ci.gh_json("/x") == [{"a": 1}]
    assert capsys.readouterr().err == ""


def test_paginate_concatenation_is_normalised():
    with patch.object(ci.subprocess, "run", return_value=_run(0, '[{"a":1}][{"a":2}]', "")):
        assert ci.gh_json("/x") == [{"a": 1}, {"a": 2}]


def test_pages_of_runs_are_joined():
    pages = '{"total_count":2,"workflow_runs":[{"id":1}]}\n{"total_count":2,"workflow_runs":[{"id":2}]}'
    with patch.object(ci.subprocess, "run", return_value=_run(0, pages, "")):
        assert ci.gh_json("/x")["workflow_runs"] == [{"id": 1}, {"id": 2}]


def test_an_open_window_ends_now(monkeypatch):
    asked = []
    monkeypatch.setattr(ci, "survey", lambda org, repo, since, until: asked.append(until))
    monkeypatch.setattr(ci, "incidents_in_window", lambda since, until: [])
    monkeypatch.setattr(ci.sys, "argv", ["health", "--org", "o", "--repos", "r", "--since", "2026-01-01"])
    ci.main()
    assert abs(datetime.now(timezone.utc) - datetime.fromisoformat(asked[0])) < timedelta(minutes=1)
