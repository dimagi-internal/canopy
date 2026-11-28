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
