"""DDD without a repo: runs filed by the product's repo name, unowned findings routed as
one digest, pause gates posted with one command, targets found inside iframes.

All four come from a DDD review of a deployed canopy workspace app the run had no
checkout of: its run stayed local-only, 31 findings ended "not routed", its
concept_change gate had to be hand-built in Python, and the recorder could not click
anything inside the app's iframe.
"""
from __future__ import annotations

import json

import pytest

from scripts.ddd import gate, loop_config, owner_routing, run_store


# ---------------------------------------------------------------- run storage
def test_a_dir_outside_a_repo_takes_its_name_from_product_repo(tmp_path):
    (tmp_path / "config.yaml").write_text("loop:\n  product_repo: dimagi-internal/chrome-sales\n")
    assert run_store.repo_slug(tmp_path) == "chrome-sales"


def test_a_configured_product_repo_wins_over_the_checkout(tmp_path):
    """The run's project tag and the findings' repo pick the same repo: an explicit
    loop.product_repo is a statement, the enclosing checkout only an inference."""
    checkout = tmp_path / "ace"
    (checkout / ".git").mkdir(parents=True)
    ddd = checkout / ".canopy" / "ddd"
    ddd.mkdir(parents=True)
    assert run_store.repo_slug(ddd) == "ace"
    (ddd / "config.yaml").write_text("loop:\n  product_repo: dimagi/connect-labs\n")
    assert run_store.repo_slug(ddd) == "connect-labs"
    cfg = loop_config.load(ddd)
    assert owner_routing.product_repo(cfg, checkout, _git=lambda _r: "git@github.com:dimagi/ace.git") \
        == "dimagi/connect-labs"


def test_without_product_repo_it_stays_local_and_says_how_to_fix_it(tmp_path, monkeypatch):
    monkeypatch.setenv("CANOPY_DDD_STORE", "web")
    m, why = run_store.mode(tmp_path)
    assert m == "local" and "loop.product_repo" in why


# ------------------------------------------------------------ unowned findings
def _summary(rows, store=None):
    return {"run_id": "sales-today-001", "narrative_slug": "sales-today",
            "ending": {"action": "stop_out_of_scope", "terminal_status": "stopped_not_converged"},
            "out_of_scope": rows, "product_clarity": [], "store": store}


ROWS = [{"finding_id": f"s{i}.missing_view.1", "scene": i, "dimension": "missing_view",
         "fix": f"fix {i}", "reason": "review-only"} for i in range(1, 32)]


class _Gh:
    def __init__(self):
        self.created, self.comments = [], []

    def available(self):
        return True, "ok"

    def find_open_issue(self, repo, mark):
        return None

    def comment(self, url, body):
        self.comments.append((url, body))
        return url

    def create(self, repo, title, body, labels):
        self.created.append({"repo": repo, "title": title, "body": body})
        return f"https://github.com/{repo}/issues/1"


def test_unowned_findings_go_to_the_product_repo_as_one_digest():
    gh = _Gh()
    cfg = loop_config.parse({"loop": {"product_repo": "dimagi-internal/chrome-sales"}})
    out = owner_routing.route(_summary(ROWS), cfg=cfg, client=gh)
    assert out["unrouted"] == [] and len(gh.created) == 1
    (issue,) = gh.created
    assert issue["repo"] == "dimagi-internal/chrome-sales" and "31 finding(s)" in issue["title"]
    assert "fix 31" in issue["body"] and "ddd-finding:sales-today/unowned" in issue["body"]


def test_with_no_repo_at_all_they_become_a_task_on_the_runs_agent_project():
    sent = []

    def task(agent, project, title, notes, key):
        sent.append((agent, project, title, key))
        return f"{agent}/T9"

    out = owner_routing.route(_summary(ROWS, store={"agent": "hal", "project": "P4"}), cfg=loop_config.parse({}),
                              client=_Gh(), task_client=task)
    assert sent == [("hal", "P4", "DDD sales-today: 31 finding(s) this run could not fix",
                     "sales-today/unowned@sales-today-001")]
    assert out["results"][0]["status"] == "opened" and out["results"][0]["url"] == "hal/T9"


def test_each_run_files_its_own_digest_task(monkeypatch):
    """The idempotency key carries the run: a later run's findings are not replayed
    onto the first run's task (canopy-web returns the existing task for a seen key)."""
    calls = []

    def fake_call(method, path, payload):
        calls.append(payload[0]["idempotency_key"])
        return 201, [{"ext_id": f"T{len(calls)}"}]

    monkeypatch.setattr(run_store, "_call", fake_call)
    for rid in ("sales-today-001", "sales-today-002"):
        summary = {**_summary(ROWS, store={"agent": "hal", "project": "P4"}), "run_id": rid}
        out = owner_routing.route(summary, cfg=loop_config.parse({}), client=_Gh(),
                                  task_client=owner_routing.post_task)
        assert out["results"][0]["status"] == "opened"
    assert calls == ["hal:sales-today/unowned@sales-today-001", "hal:sales-today/unowned@sales-today-002"]


def test_a_long_task_key_keeps_the_run_distinct():
    long = "n" * 200 + "/unowned"
    a = owner_routing._idempotency_key("hal", owner_routing.task_key(long, "run-001"))
    b = owner_routing._idempotency_key("hal", owner_routing.task_key(long, "run-002"))
    assert len(a) <= 128 and len(b) <= 128 and a != b


def test_a_dry_run_records_the_task_it_would_file(monkeypatch):
    monkeypatch.setenv("CANOPY_DDD_ROUTE", "dry")
    out = owner_routing.route(_summary(ROWS, store={"agent": "hal", "project": "P4"}), cfg=loop_config.parse({}))
    (r,) = out["results"]
    assert r["status"] == "intended" and r["action"] == "task" and r["agent"] == "hal"


def test_owned_findings_still_go_to_their_owner():
    gh = _Gh()
    surface = {"match": "labs template", "name": "labs", "owner": "ACE", "repo": "dimagi/ace"}
    rows = [{"finding_id": "s1.x.1", "surface": "labs", "owner": "ACE", "fix": "f"}, *ROWS[:2]]
    cfg = loop_config.parse({"loop": {"fixed_surfaces": [surface], "product_repo": "dimagi-internal/chrome-sales"}})
    owner_routing.route(_summary(rows), cfg=cfg, client=gh)
    assert sorted(c["repo"] for c in gh.created) == ["dimagi-internal/chrome-sales", "dimagi/ace"]


# ----------------------------------------------------------------------- gates
GAPS = {"gaps": [
    {"scene": 3, "kind": "decision", "claim": "Nurturing lists quiet contacts", "missing_capability": "who owns it is undecided"},
    {"scene": 2, "kind": "build", "claim": "Coach ranks on load", "missing_capability": "no ranking"},
]}


def test_decision_gaps_become_decisions_and_build_gaps_do_not():
    (d,) = gate.decisions_from_gaps(GAPS)
    assert d["id"].startswith("gap-s3-") and d["options"] == gate.DEFAULT_OPTIONS["gap"]
    assert "Nurturing lists quiet contacts" in d["prompt"]


def test_only_strategy_findings_become_decisions():
    found = gate.decisions_from_findings({"findings": [
        {"finding_id": "s1.a", "fix_kind": "redesign", "detail": "Today page", "fix_recommendation": "add it"},
        {"finding_id": "s2.b", "fix_kind": "mechanical", "detail": "spacing"},
    ]})
    assert [d["id"] for d in found] == ["s1.a"] and "Recommended: add it" in found[0]["prompt"]


def test_a_decisions_file_needs_two_options():
    with pytest.raises(ValueError):
        gate.decisions_from_file([{"prompt": "Ship it?", "options": ["yes"]}])


def test_request_caps_decisions_and_carries_the_gate_class():
    many = [{"id": f"d{i}", "prompt": "p", "options": ["a", "b"], "recommended": "a"} for i in range(5)]
    req = gate.build_request("r1", "concept_change", many, narrative="sales-today")
    dumped = req.model_dump(by_alias=True)
    assert len(dumped["decisions"]) == gate.MAX_DECISIONS
    assert dumped["decisions"][0]["class"] == "concept_change" and dumped["narrative_slug"] == "sales-today"


def test_unknown_gate_and_empty_decisions_are_refused():
    with pytest.raises(ValueError):
        gate.build_request("r1", "approve_everything", [{"id": "a", "prompt": "p", "options": ["a", "b"], "recommended": "a"}])
    with pytest.raises(ValueError):
        gate.build_request("r1", "concept_change", [])


def test_cli_dry_run_prints_the_request(tmp_path, capsys):
    p = tmp_path / "gaps.json"
    p.write_text(json.dumps(GAPS))
    assert gate._main(["post", "--run-id", "r1", "--gate", "concept_change", "--from-gaps", str(p), "--dry-run"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["request_json"]["gate"] == "concept_change" and len(out["request_json"]["decisions"]) == 1


def test_cli_posts_then_resolves_unattended(tmp_path, monkeypatch, capsys):
    from scripts.ddd import review

    p = tmp_path / "gaps.json"
    p.write_text(json.dumps(GAPS))
    monkeypatch.setattr(review, "post_review_request",
                        lambda req: {"id": "rev-1", "url": "https://c.test/review/rev-1", "workspace": "dimagi"})
    monkeypatch.setattr(gate.gates, "is_unattended", lambda stdin=None: True)
    assert gate._main(["post", "--run-id", "r1", "--gate", "concept_change", "--from-gaps", str(p)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["review_id"] == "rev-1" and out["decision"] == "defer" and out["resolved_by"] == "unattended_default"
