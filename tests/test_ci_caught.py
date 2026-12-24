"""`canopy ci caught`: a check is credited only when its pull request changed afterwards."""
import json

from orchestrator import ci_caught as cc

A, B = "a" * 40, "b" * 40


def commit(at, parents=1):
    return {"commit": {"committer": {"date": at}}, "parents": [{}] * parents}


def test_a_push_after_the_failure_is_a_change_and_a_merge_of_main_is_not():
    assert cc.verdict("2026-01-02", [commit("2026-01-01"), commit("2026-01-03")], "2026-01-04") == "changed"
    assert cc.verdict("2026-01-02", [commit("2026-01-01"), commit("2026-01-03", 2)], "2026-01-04") == "unchanged"
    assert cc.verdict("2026-01-02", [commit("2026-01-01")], None) == "open"


def test_the_gate_job_is_named_only_when_nothing_else_failed():
    gate = {"name": "Gate", "conclusion": "failure", "steps": [{"name": "Every job passed", "conclusion": "failure"}]}
    suite = {"name": "Suite (2/3)", "conclusion": "failure", "steps": [{"name": "Run", "conclusion": "failure"}]}
    assert cc.failed_steps([gate, suite]) == ["Suite › Run"]
    assert cc.failed_steps([gate]) == ["Gate › Every job passed"]


def test_an_entry_built_on_a_failed_one_is_dragged_and_scores_nothing(monkeypatch, capsys):
    def run(i, pr, base, sha, conclusion="failure"):
        return {"id": i, "head_branch": f"gh-readonly-queue/main/pr-{pr}-{base}", "head_sha": sha, "html_url": "u",
                "conclusion": conclusion, "created_at": "2026-01-02", "updated_at": "2026-01-02"}

    def gh_json(path, paginate=True):
        if "event=merge_group" in path:
            return {"workflow_runs": [run(1, 7, "c" * 40, A), run(2, 8, A, B), run(3, 9, "d" * 40, "e" * 40, "success")]}
        if "/jobs" in path:
            return {"jobs": [{"name": "Suite", "conclusion": "failure", "steps": []}]}
        if path.startswith("search/"):
            return {"items": [{"number": 5, "title": "Revert the thing"}, {"number": 6, "title": "Do not revert"}]}
        return [commit("2026-01-01")] if path.endswith("commits?per_page=100") else {"merged_at": "2026-01-05"}

    monkeypatch.setattr(cc, "gh_json", gh_json)
    assert cc.main(["o/r", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["runs"] == 3
    assert [r["outcome"] for r in out["failures"]] == ["unchanged", "dragged"]
    assert out["steps"] == {"Suite › did not start": {"unchanged": 1}}
    assert [r["pr"] for r in out["reverts"]] == [5]


def test_an_unreadable_github_is_an_error_not_a_clean_queue(monkeypatch):
    monkeypatch.setattr(cc, "gh_json", lambda *a, **k: None)
    assert cc.main(["o/r"]) == 1
