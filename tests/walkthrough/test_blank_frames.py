"""The blank-frame check flags a failed load, not a page that shows something other than
text: canvas / image / video frames pass, a frame still mounting gets one re-read, and the
spec's ``capture.allow_blank_frames`` excuses a frame meant to be empty. render_check
honours the same marks."""
from __future__ import annotations

import json
import time

import pytest

from scripts.ddd import render_check
from scripts.walkthrough._lib import orchestrator as orch


class _Box:
    def __init__(self, w, h):
        self.w, self.h = w, h

    def bounding_box(self):
        return {"x": 0, "y": 0, "width": self.w, "height": self.h}


class _Frame:
    """Each evaluate() returns the next reading; the last one repeats."""

    def __init__(self, url, *readings, w=900, h=600):
        self.url, self.readings, self.reads, self.w, self.h = url, list(readings), 0, w, h

    def evaluate(self, _js, *_args):
        r = self.readings[min(self.reads, len(self.readings) - 1)]
        self.reads += 1
        return r

    def frame_element(self):
        return _Box(self.w, self.h)


class _Page:
    def __init__(self, *frames):
        self.main_frame = _Frame("https://c.test/w/dimagi/apps/x", {"text": "Shell", "media": 0})
        self.frames = [self.main_frame, *frames]
        self.waited = []

    def wait_for_timeout(self, ms):
        self.waited.append(ms)


def _by_name(frames):
    return {f["url"].rsplit("/", 1)[-1]: f for f in frames}


def test_a_canvas_map_a_video_and_an_image_gallery_are_not_blank():
    page = _Page(
        _Frame("https://c.test/app-bundles/a/map.html", {"text": "", "media": 1}),
        _Frame("https://c.test/app-bundles/a/video.html", {"text": "0:00", "media": 1}),
        _Frame("https://c.test/app-bundles/a/gallery.html", {"text": "", "media": 12}),
    )
    got = _by_name(orch.frame_texts(page))
    assert not any(f["blank"] for f in got.values())
    assert got["gallery.html"]["media"] == 12
    assert page.waited == []  # nothing looked blank, so no re-read pause


def test_a_frame_still_mounting_is_re_read_once_before_it_counts():
    slow = _Frame("https://c.test/app-bundles/a/coach.html",
                  {"text": "", "media": 0}, {"text": "Generate Your Daily Briefing", "media": 0})
    page = _Page(slow)
    got = _by_name(orch.frame_texts(page))
    assert not got["coach.html"]["blank"] and slow.reads == 2
    assert page.waited == [orch.BLANK_FRAME_RECHECK_MS]


def test_a_frame_that_stays_empty_is_blank():
    dead = _Frame("https://c.test/app-bundles/a/kanban.html", {"text": "", "media": 0})
    got = _by_name(orch.frame_texts(_Page(dead)))
    assert got["kanban.html"]["blank"] and dead.reads == 2


def test_the_spec_can_allow_a_frame_to_be_empty():
    page = _Page(
        _Frame("https://c.test/app-bundles/a/empty-state.html", {"text": "", "media": 0}),
        _Frame("https://c.test/app-bundles/b/drop.html", {"text": "", "media": 0}),
        _Frame("https://c.test/app-bundles/c/dead.html", {"text": "", "media": 0}),
    )
    got = _by_name(orch.frame_texts(page, allow_blank=["*/app-bundles/a/*", "b/drop"]))
    assert got["empty-state.html"] == {**got["empty-state.html"], "blank": False, "blank_allowed": True}
    assert got["drop.html"]["blank_allowed"] and not got["drop.html"]["blank"]
    assert got["dead.html"]["blank"] and "blank_allowed" not in got["dead.html"]


def test_a_bare_text_reader_still_works():
    page = _Page(_Frame("https://c.test/app-bundles/a/x.html", "Hello there, this is the coach"))
    assert not _by_name(orch.frame_texts(page))["x.html"]["blank"]


def test_allow_blank_frames_is_read_from_the_spec():
    from scripts.walkthrough import record_video as rv

    assert rv.allow_blank_frames({}) == []
    assert rv.allow_blank_frames({"capture": {"allow_blank_frames": ["*/map.html", " x "]}}) == ["*/map.html", "x"]
    with pytest.raises(SystemExit):
        rv.allow_blank_frames({"capture": {"allow_blank_frames": [3]}})
    with pytest.raises(SystemExit):
        rv.allow_blank_frames({"capture": "yes"})


def test_the_spec_model_accepts_the_capture_block():
    from scripts.narrative.models import CaptureSettings

    assert CaptureSettings(allow_blank_frames=["*/a.html"]).allow_blank_frames == ["*/a.html"]
    with pytest.raises(Exception):
        CaptureSettings(allow_blank=["typo"])


def _run(tmp_path, frames):
    since = time.time() - 5
    (tmp_path / "walkthrough-run-data.json").write_text(json.dumps({"scenes_run": [1]}))
    (tmp_path / "run-report.json").write_text("{}")
    (tmp_path / "scene_1.png").write_bytes(b"png")
    (tmp_path / "scene_1_page_text.json").write_text(json.dumps({"frames": frames}))
    return render_check.check(tmp_path, since=since)


def test_render_check_honours_the_recorders_marks(tmp_path):
    ok = _run(tmp_path, [
        {"url": "https://c.test/m.html", "blank": False, "media": 1},
        {"url": "https://c.test/e.html", "blank": False, "blank_allowed": True},
    ])
    assert ok["ok"], ok
    bad = _run(tmp_path, [{"url": "https://c.test/k.html", "blank": True, "media": 0,
                           "width": 900, "height": 600, "chars": 0}])
    assert not bad["ok"] and "k.html" in bad["reason"]
