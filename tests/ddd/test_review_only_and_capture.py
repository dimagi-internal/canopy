"""DDD on a product it cannot change, and captures that cannot pass a blank page.

Both come from a DDD run on a live canopy workspace app with no repo to build in: the gap
walk said `build` and stopped before any judge ran, and a refused iframe rendered blank
frames that every lens passed and every judge reported as a product defect.
"""
from __future__ import annotations

import json
import os
import time

from scripts.ddd import assemble, gap_walk, loop_config, objective, render_check

GAPS = {"covered": [{"scene": 1, "evidence": ["meetings.ts:1"]}], "gaps": [
    {"scene": 2, "claim": "Priya sees who to contact today", "missing_capability": "Coach only renders a form",
     "evidence": ["coach-page.ts:109"], "kind": "build", "build_hint": "rank on load"},
    {"scene": 3, "claim": "Nurturing shows quiet contacts", "missing_capability": "who owns the list is undecided",
     "evidence": ["nurturing.ts:1"], "kind": "decision"},
]}


def test_default_objective_is_product_and_demo_is_explicit():
    assert loop_config.parse({}).loop.objective == "product"
    assert loop_config.parse({"loop": {"objective": "demo"}}).loop.objective == "demo"
    assert loop_config.parse({"loop": {"objective": "nonsense"}}).loop.objective == "product"


def test_review_only_parses_strictly():
    assert loop_config.parse({"loop": {"review_only": True}}).loop.review_only is True
    assert loop_config.parse({"loop": {"review_only": "yes"}}).loop.review_only is False


def test_without_review_only_gaps_stop_the_loop():
    assert gap_walk.decide(GAPS)["action"] == "decide"


def test_review_only_renders_and_says_what_it_would_have_done():
    r = gap_walk.decide(GAPS, review_only=True)
    assert r["action"] == "render" and r["blocked_action"] == "decide"
    assert "gap_findings.json" in r["reason"]


def test_gaps_become_product_findings_assemble_loads(tmp_path):
    found = gap_walk.gap_findings(GAPS)
    assert [f["severity"] for f in found] == ["high", "high"]
    assert found[0]["dimension"] == "missing_capability" and found[0]["fix_recommendation"] == "rank on load"
    assert found[1]["fix_kind"] == "options"
    (tmp_path / "gap_findings.json").write_text(json.dumps({"findings": found}))
    got = [f for f in assemble._load_findings(tmp_path) if f["source"] == "gap_walk"]
    assert len(got) == 2 and all(objective.is_product_finding(f) for f in got)


def test_check_cli_review_only_writes_gap_findings(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    p = tmp_path / "gaps.json"
    p.write_text(json.dumps(GAPS))
    assert gap_walk._main(["check", str(p), "--review-only"]) == 0
    assert len(json.loads((tmp_path / "gap_findings.json").read_text())["findings"]) == 2


def _render(tmp_path, frames):
    snaps = tmp_path / "snapshots"
    snaps.mkdir()
    (tmp_path / "walkthrough-run-data.json").write_text(json.dumps({"scenes_run": [1]}))
    (tmp_path / "run-report.json").write_text("{}")
    (snaps / "scene_1.png").write_bytes(b"png")
    (snaps / "scene_1_page_text.json").write_text(json.dumps({"page_text": "Apps Sales", "frames": frames}))
    return render_check.check(tmp_path, since=time.time() - 60, exit_code=0)


def test_a_blank_content_frame_fails_the_render(tmp_path):
    r = _render(tmp_path, [{"url": "https://c.test/app-bundles/x/coach.html", "chars": 0,
                            "width": 1200, "height": 700, "blank": True}])
    assert not r["ok"] and "rendered blank" in r["reason"]


def test_a_rendered_frame_passes(tmp_path):
    r = _render(tmp_path, [{"url": "https://c.test/app-bundles/x/coach.html", "chars": 900,
                            "width": 1200, "height": 700, "blank": False}])
    assert r["ok"], r["reason"]


class _Box:
    def __init__(self, w, h):
        self.w, self.h = w, h

    def bounding_box(self):
        return {"width": self.w, "height": self.h}


class _Frame:
    def __init__(self, url, text, w=1200, h=700, boom=False):
        self.url, self.text, self.w, self.h, self.boom = url, text, w, h, boom

    def evaluate(self, _js):
        if self.boom:
            raise RuntimeError("cross-origin")
        return self.text

    def frame_element(self):
        return _Box(self.w, self.h)


class _Page:
    def __init__(self, frames):
        self.main_frame = _Frame("https://c.test/w/dimagi/apps/sales/coach", "Apps Sales")
        self.frames = [self.main_frame, *frames]


def test_frame_texts_reads_content_frames_and_flags_blank_ones():
    from scripts.walkthrough._lib.orchestrator import frame_texts

    page = _Page([
        _Frame("https://c.test/app-bundles/x/coach.html", "Generate Your Daily Briefing"),
        _Frame("https://c.test/app-bundles/x/kanban.html", ""),
        _Frame("https://c.test/app-bundles/x/tiny.html", "", w=40, h=40),
        _Frame("https://c.test/embed/chat", "Ask Canopy AI"),
        _Frame("https://other.test/x", "x", boom=True),
    ])
    got = {f["url"].rsplit("/", 1)[-1]: f for f in frame_texts(page)}
    assert set(got) == {"coach.html", "kanban.html", "tiny.html"}
    assert not got["coach.html"]["blank"] and got["kanban.html"]["blank"] and not got["tiny.html"]["blank"]


def test_bearer_goes_only_to_the_specs_origin():
    from scripts.walkthrough import record_video as rv

    sent = {}

    class _Req:
        def __init__(self, url):
            self.url, self.headers = url, {}

    class _Route:
        def __init__(self, url):
            self.request = _Req(url)

        def continue_(self, headers=None):
            sent[self.request.url] = (headers or {}).get("authorization")

    class _Ctx:
        def route(self, _pattern, fn):
            for u in ("https://canopy.dimagi.com/api/workspace-apps/dimagi/sales",
                      "https://canopy.dimagi.com/assets/index.js",
                      "https://canopy.dimagi.com/app-bundles/abc/coach.html",
                      "https://fonts.googleapis.com/css2"):
                fn(_Route(u))

    rv.install_bearer(_Ctx(), "https://canopy.dimagi.com", "TOKEN")
    assert sent == {
        "https://canopy.dimagi.com/api/workspace-apps/dimagi/sales": "Bearer TOKEN",
        "https://canopy.dimagi.com/assets/index.js": None,
        "https://canopy.dimagi.com/app-bundles/abc/coach.html": None,
        "https://fonts.googleapis.com/css2": None,
    }


def test_bearer_token_from_env(monkeypatch):
    from scripts.walkthrough import record_video as rv

    monkeypatch.setenv("SITE_TOKEN", "abc")
    assert rv.bearer_token({"type": "bearer", "token_env": "SITE_TOKEN"}) == "abc"
    os.environ.pop("SITE_TOKEN")


# ------------------------------------------------- review-only, end to end through the loop
def _review_only_replay(tmp_path, monkeypatch, *, review_only=True, product=None):
    """The noora replay (tests/ddd/fixtures/ddd1_replay) driven through assemble ->
    compute_auto_iterate, with ``loop.review_only`` set the way a caller sets it."""
    import shutil
    from pathlib import Path

    import yaml

    from scripts.ddd.runstate import new_run, run_dir_for

    monkeypatch.setenv("CANOPY_DDD_RUNS_DIR", str(tmp_path / "runs"))
    ddd = tmp_path / "ddd"
    ddd.mkdir()
    cfg = {"loop": {"mode": "backlog", "review_only": review_only}}
    if product:
        cfg["product"] = product
    (ddd / "config.yaml").write_text(yaml.safe_dump(cfg))
    rid = new_run("replay", ddd_dir=ddd)
    run = run_dir_for(rid, ddd_dir=ddd)
    for p in (Path(__file__).parent / "fixtures" / "ddd1_replay" / "noora").iterdir():
        shutil.copy(p, run / p.name)
    (run / "gap_findings.json").write_text(json.dumps({"findings": gap_walk.gap_findings(GAPS)}))
    return rid, run, ddd


def test_review_only_run_ends_out_of_scope_with_its_findings_as_the_report(tmp_path, monkeypatch):
    from scripts.ddd.runstate import load

    rid, run, ddd = _review_only_replay(tmp_path, monkeypatch)
    out = assemble.assemble(rid, ddd_dir=ddd)
    assert out["auto_iterate_next_action"] == "stop_out_of_scope", out["auto_iterate_reason"]
    assert out["terminal_status"] == "blocked_out_of_scope"
    reason = out["auto_iterate_reason"]
    assert reason.startswith("Review-only run") and "gap_walk 2" in reason
    assert "Priya sees who to contact today" in reason or "rank on load" in reason
    st = load(rid, ddd_dir=ddd)
    # Nothing is batched: every finding is out of the edit scope, via review_only.
    live = [f for f in st.findings if f.get("route") != "DEFER"]
    assert live and all(f["edit_scope"] == "out" for f in live)
    assert {f.get("edit_scope_via") for f in live} == {"review_only"}
    assert st.predictions_required is False and st.batch_plan is None
    assert out["blocked_report"] and (run / "blocked_report.json").exists()


def test_without_review_only_the_same_replay_keeps_fixing(tmp_path, monkeypatch):
    rid, _run, ddd = _review_only_replay(tmp_path, monkeypatch, review_only=False)
    out = assemble.assemble(rid, ddd_dir=ddd)
    assert out["auto_iterate_next_action"] != "stop_out_of_scope"


def test_review_only_that_passes_every_judge_is_done():
    from scripts.ddd.run_pipeline import compute_auto_iterate
    from scripts.ddd.schemas.models import RunState, Verdict

    def v(kind):
        return Verdict(schema_version=1, kind=kind, gate="gating", rubric_name="r", ran_at="t",
                       dimensions={}, overall_score=4.5, overall_rule="lowest", verdict="pass")

    st = RunState(run_id="r-001", narrative_slug="r")
    action, reason = compute_auto_iterate(
        st, v("concept"), v("user_artifact"), [], converged=True, unattended=True,
        loop_config=loop_config.LoopConfig(objective="demo", review_only=True),
    )
    assert action == "stop_done" and "Review-only" in reason


def test_review_only_puts_every_finding_out_of_scope():
    from scripts.ddd import floor

    f = {"scene": 1, "dimension": "clarity", "route": "PRODUCT", "fix_kind": "mechanical", "detail": "x"}
    assert floor.scope_detail(f)["edit_scope"] == floor.IN
    d = floor.scope_detail(f, review_only=True)
    assert d["edit_scope"] == floor.OUT and d["via"] == "review_only"


# ------------------------------------------------ the first-use lens on product.entry_urls
ENTRY = {"entry_urls": ["https://c.test/w/dimagi/apps/sales"]}


def test_entry_urls_without_a_first_use_walk_warn_at_assemble(tmp_path, monkeypatch):
    rid, _run, ddd = _review_only_replay(tmp_path, monkeypatch, review_only=False, product=ENTRY)
    out = assemble.assemble(rid, ddd_dir=ddd)
    assert out["first_use_lens"]["status"] == "missing"
    assert out["auto_iterate_reason"].startswith("FIRST-USE LENS MISSING")


def test_a_first_use_walk_from_this_pass_is_quiet(tmp_path, monkeypatch):
    rid, run, ddd = _review_only_replay(tmp_path, monkeypatch, review_only=False, product=ENTRY)
    (run / "first_use_findings.json").write_text(json.dumps({"findings": []}))
    out = assemble.assemble(rid, ddd_dir=ddd)
    assert out["first_use_lens"]["status"] == "ok"
    assert "FIRST-USE" not in out["auto_iterate_reason"]


def test_a_first_use_walk_older_than_the_pass_is_stale(tmp_path, monkeypatch):
    from scripts.ddd.runstate import load, save

    rid, run, ddd = _review_only_replay(tmp_path, monkeypatch, review_only=False, product=ENTRY)
    p = run / "first_use_findings.json"
    p.write_text(json.dumps({"findings": []}))
    old = time.time() - 3600
    os.utime(p, (old, old))
    st = load(rid, ddd_dir=ddd)
    st.pass_timings = [{"iteration": 0, "assembled_at": "2000-01-01T00:00:00+00:00"},
                       {"iteration": 0, "assembled_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00",
                                                                      time.gmtime(old + 60))}]
    save(st, ddd_dir=ddd)
    out = assemble.assemble(rid, ddd_dir=ddd)
    assert out["first_use_lens"]["status"] == "stale", out["first_use_lens"]


def test_no_entry_urls_no_first_use_check(tmp_path, monkeypatch):
    rid, _run, ddd = _review_only_replay(tmp_path, monkeypatch, review_only=False)
    out = assemble.assemble(rid, ddd_dir=ddd)
    assert out["first_use_lens"] is None
