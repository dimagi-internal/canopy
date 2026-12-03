"""``capture.geolocation``: a fixed device location for field apps on film.

A form player that stamps the visit's GPS at submit asks ``navigator.geolocation``;
a Playwright context grants no permissions by default, so the app filmed its
"No location for this visit" warning. A spec that sets ``capture.geolocation`` gets
the location AND the permission on every context that drives its scenes — the
recorded one, the pre-warm one, and recipe preflight — and a spec that does not
set it gets nothing new.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from scripts.walkthrough._lib.geolocation import geolocation_context_kwargs

KANO = {"latitude": 12.0022, "longitude": 8.592, "accuracy": 15}


# -- the spec model ---------------------------------------------------------


def test_the_spec_model_accepts_a_location_and_defaults_accuracy():
    from scripts.narrative.models import CaptureSettings

    geo = CaptureSettings(geolocation={"latitude": 12.0022, "longitude": 8.592}).geolocation
    assert (geo.latitude, geo.longitude, geo.accuracy) == (12.0022, 8.592, 20)
    assert CaptureSettings().geolocation is None


@pytest.mark.parametrize(
    "bad",
    [
        {"latitude": 91, "longitude": 0},
        {"latitude": -90.5, "longitude": 0},
        {"latitude": 0, "longitude": 180.1},
        {"latitude": 0, "longitude": -181},
        {"latitude": 0, "longitude": 0, "accuracy": 0},
        {"latitude": 0, "longitude": 0, "accuracy": -5},
        {"latitude": 0},
        {"latitude": 0, "longitude": 0, "altitude": 3},
    ],
)
def test_the_spec_model_rejects_an_impossible_location(bad):
    from scripts.narrative.models import CaptureSettings

    with pytest.raises(Exception):
        CaptureSettings(geolocation=bad)


_SCENE = {
    "id": "submit", "persona": "p", "provenance": "S0", "title": "Submit the visit",
    "concept_claim": "The visit is stamped with the device location.", "show": "the form",
    "narrative": "The worker submits the visit.", "url": "/", "actions": [],
}


def test_a_full_spec_carries_the_location():
    from scripts.narrative.models import UnifiedSpec

    spec = UnifiedSpec.model_validate(
        {"name": "n", "narrative": "n", "base_url": "https://x.test", "personas": {},
         "scenes": [_SCENE], "capture": {"geolocation": KANO}}
    )
    assert spec.capture.geolocation.accuracy == 15


# -- the context kwargs -----------------------------------------------------


def test_set_it_grants_the_permission_and_the_location():
    assert geolocation_context_kwargs({"geolocation": KANO}) == {
        "geolocation": {"latitude": 12.0022, "longitude": 8.592, "accuracy": 15.0},
        "permissions": ["geolocation"],
    }


def test_the_parsed_model_gives_the_same_kwargs_as_the_raw_dict():
    from scripts.narrative.models import CaptureSettings

    assert geolocation_context_kwargs(CaptureSettings(geolocation=KANO)) == \
        geolocation_context_kwargs({"geolocation": KANO})


@pytest.mark.parametrize("capture", [None, {}, {"allow_blank_frames": ["*/a.html"]}])
def test_unset_it_adds_nothing(capture):
    assert geolocation_context_kwargs(capture) == {}


def test_a_malformed_location_exits_rather_than_recording_without_one():
    with pytest.raises(SystemExit):
        geolocation_context_kwargs({"geolocation": {"latitude": 100, "longitude": 0}})
    with pytest.raises(SystemExit):
        geolocation_context_kwargs("yes")


# -- every context that drives the scenes -----------------------------------


class _Ctx:
    def __init__(self, **kw):
        self.kw = kw

    def add_cookies(self, c):
        pass

    def route(self, *a):
        pass

    def close(self):
        pass


class _Browser:
    def new_context(self, **kw):
        self.ctx = _Ctx(**kw)
        return self.ctx


def test_the_prewarm_context_gets_the_location():
    from scripts.walkthrough import record_video as rv

    geo = geolocation_context_kwargs({"geolocation": KANO})
    ctx = rv.open_prewarm_context(_Browser(), viewport={"width": 1, "height": 1}, storage_state=None,
                                  cookies=None, base_url="https://x.test", bearer=None, geolocation=geo)
    assert ctx.kw["permissions"] == ["geolocation"]
    assert ctx.kw["geolocation"]["latitude"] == 12.0022


def test_the_prewarm_context_without_a_location_is_unchanged():
    from scripts.walkthrough import record_video as rv

    ctx = rv.open_prewarm_context(_Browser(), viewport={"width": 1, "height": 1}, storage_state=None,
                                  cookies=None, base_url="https://x.test", bearer=None)
    assert ctx.kw == {"viewport": {"width": 1, "height": 1}}


def _preflight_context_kwargs(tmp_path, monkeypatch, capture_yaml: str) -> dict:
    import playwright.sync_api as pw

    import scripts.ddd.recipe_preflight as rp
    from scripts.walkthrough import identities as ident
    from scripts.walkthrough import record_video

    spec = tmp_path / "spec.yaml"
    spec.write_text(
        "name: geo\n"
        "narrative: geo\n"
        "base_url: https://example.test\n"
        "personas: {}\n"
        f"{capture_yaml}"
        "scenes:\n"
        "- id: submit\n"
        "  persona: p\n"
        "  provenance: S0\n"
        "  title: Submit the visit\n"
        "  concept_claim: The visit is stamped with the device location.\n"
        "  show: the form\n"
        "  narrative: The worker submits the visit.\n"
        "  url: /\n"
        "  actions: []\n"
    )
    manager = MagicMock()
    monkeypatch.setattr(pw, "sync_playwright", lambda: manager)
    monkeypatch.setattr(ident, "mint_identities", lambda *a, **k: {})
    monkeypatch.setattr(record_video, "resolve_setup_cwd", lambda _p: tmp_path)
    rp.preflight(spec)
    browser = manager.__enter__.return_value.chromium.launch.return_value
    return browser.new_context.call_args.kwargs


def test_preflight_walks_with_the_recorders_location(tmp_path, monkeypatch):
    kw = _preflight_context_kwargs(
        tmp_path, monkeypatch,
        "capture:\n  geolocation: {latitude: 12.0022, longitude: 8.592, accuracy: 15}\n",
    )
    assert kw["permissions"] == ["geolocation"]
    assert kw["geolocation"] == {"latitude": 12.0022, "longitude": 8.592, "accuracy": 15.0}


def test_preflight_without_a_location_grants_nothing(tmp_path, monkeypatch):
    kw = _preflight_context_kwargs(tmp_path, monkeypatch, "")
    assert "geolocation" not in kw and "permissions" not in kw
