"""`canopy ci failing`: a job that keeps failing on the default branch is named, and an unread one is never called fine."""
from datetime import datetime, timedelta, timezone
import json

import pytest

from orchestrator import ci_failing as cf


def run(conclusion, age_days=0, event="schedule"):
    at = datetime.now(timezone.utc) - timedelta(days=age_days)
    return {"conclusion": conclusion, "event": event, "html_url": f"https://run/{age_days}",
            "created_at": f"{at:%Y-%m-%dT%H:%M:%SZ}"}


@pytest.fixture
def github(monkeypatch):
    """A fake GitHub: {workflow name: its runs, newest first, or None for unreadable}."""
    def install(workflows, states=None, repo_ok=True):
        def gh_json(path, paginate=True):
            if "/actions/workflows?" in path:
                return {"workflows": [
                    {"id": i, "name": n, "path": f"{n}.yml", "state": (states or {}).get(n, "active")}
                    for i, n in enumerate(workflows)]}
            if "/actions/workflows/" in path:
                assert "branch=trunk" in path and not paginate
                runs = list(workflows.values())[int(path.split("/workflows/")[1].split("/")[0])]
                if runs is None:
                    return None
                if "status=success" in path:
                    return {"workflow_runs": [r for r in runs if r["conclusion"] == "success"][:1]}
                return {"workflow_runs": runs[:cf.PAGE]}
            return {"default_branch": "trunk"} if repo_ok else None
        monkeypatch.setattr(cf, "gh_json", gh_json)
    return install


def result(capsys, *extra):
    code = cf.main(["--org", "o", "--repos", "r", "--json", *extra])
    return code, json.loads(capsys.readouterr().out)


def test_thirty_three_failures_in_a_row_are_listed(github, capsys):
    github({"docs": [run("failure", d) for d in range(33)] + [run("success", 33)]})
    code, out = result(capsys)
    assert code == 2
    [row] = out["failing"]
    assert (row["workflow"], row["failures"], row["at_least"]) == ("docs", 33, False)
    assert row["last_success"] == run("success", 33)["created_at"]
    assert row["newest_run"] == "https://run/0"


def test_one_failure_then_a_success_is_not_listed(github, capsys):
    github({"docs": [run("success", 0), run("failure", 1), run("failure", 2)],
            "other": [run("failure", 0), run("success", 1), run("failure", 2)]})
    assert result(capsys) == (0, {"failing": [], "unread": [], "judged": 2, "quiet": 0})


def test_a_streak_longer_than_the_page_says_so_and_still_finds_the_last_success(github, capsys):
    passed = run("success", 20)                  # made once: its time is read from the clock
    github({"docs": [run("failure", d / 10) for d in range(cf.PAGE + 5)] + [passed]})
    [row] = result(capsys)[1]["failing"]
    assert (row["failures"], row["at_least"]) == (cf.PAGE, True)
    assert row["last_success"] == passed["created_at"]


def test_cancelled_runs_neither_extend_nor_end_a_streak(github, capsys):
    github({"deploy": [run("cancelled", 0), run("timed_out", 1), run("skipped", 2), run("failure", 3)],
            "single": [run("cancelled", 0), run("failure", 1), run("cancelled", 2), run("success", 3)]})
    assert [(r["workflow"], r["failures"]) for r in result(capsys)[1]["failing"]] == [("deploy", 2)]


def test_a_pull_request_from_a_same_named_branch_is_not_the_default_branch(github, capsys):
    github({"ci": [run("failure", 0, "pull_request"), run("failure", 1, "pull_request"), run("success", 2, "push")]})
    assert result(capsys)[0] == 0


def test_disabled_and_quiet_workflows_are_not_judged(github, capsys):
    bad = [run("failure", 40), run("failure", 41)]
    github({"off": [run("failure", 0), run("failure", 1)], "old": bad, "never": []},
           states={"off": "disabled_manually"})
    assert result(capsys) == (0, {"failing": [], "unread": [], "judged": 0, "quiet": 2})
    assert result(capsys, "--days", "60")[0] == 2


def test_an_unreadable_workflow_or_repo_is_unread_not_fine(github, capsys):
    github({"docs": None, "ci": [run("success")]})
    assert result(capsys) == (1, {"failing": [], "unread": ["o/r: docs"], "judged": 1, "quiet": 0})
    github({}, repo_ok=False)
    assert result(capsys)[0:2] == (1, {"failing": [], "unread": ["o/r"], "judged": 0, "quiet": 0})


def test_the_printed_report_names_the_streak_and_the_unread(github, capsys):
    github({"docs": [run("failure", 0), run("failure", 1)], "ci": None})
    assert cf.main(["--org", "o", "--repos", "r"]) == 2
    out = capsys.readouterr().out
    assert "o/r: docs — 2 failures in a row, no success on record" in out
    assert "UNREAD" in out and "o/r: ci" in out
