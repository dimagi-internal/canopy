"""The iframe target search keeps to its budget: a miss in one scope costs at most
FRAME_ROUND_MS, the deadline is checked before every scope, and the scope a target was
last found in is searched first. Timing comes from a fake clock that the stand-in
locators advance by exactly what each wait would block for."""
from __future__ import annotations

import pytest

from scripts.walkthrough._lib import targets


class _Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def spend(self, ms):
        self.now += ms / 1000.0


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()

    class _Time:
        monotonic = staticmethod(c.monotonic)

    monkeypatch.setattr(targets, "time", _Time)
    return c


class _Loc:
    """A locator that is either there (returns at once) or not (blocks its whole timeout)."""

    def __init__(self, clock, ok):
        self.clock, self.ok, self.first = clock, ok, self

    def wait_for(self, state, timeout):
        if not self.ok:
            self.clock.spend(timeout)
            raise TimeoutError("not here")

    def count(self):
        return 1 if self.ok else 0

    def is_visible(self):
        return self.ok

    def bounding_box(self):
        return {"x": 10, "y": 20, "width": 100, "height": 30}


class _Scope:
    def __init__(self, clock, url, has=()):
        self.clock, self.url, self.has, self.asked = clock, url, set(has), []

    def get_by_role(self, role, name=None, exact=False):
        self.asked.append(("role", role, name))
        return _Loc(self.clock, name in self.has)

    def get_by_text(self, value, exact=False):
        self.asked.append(("text", value))
        return _Loc(self.clock, value in self.has)

    def locator(self, sel):
        self.asked.append(("css", sel))
        return _Loc(self.clock, sel in self.has)


class _Page(_Scope):
    def __init__(self, clock, frames=(), has=()):
        super().__init__(clock, "https://c.test/w/dimagi/apps/sales/coach", has)
        self.main_frame = self
        self.frames = [self, *frames]


def _bundle(clock, n=0, has=()):
    return _Scope(clock, f"https://c.test/app-bundles/x/page{n}.html", has)


def test_a_text_miss_in_one_scope_costs_no_more_than_its_budget(clock):
    # Before: a 500 ms text floor plus twelve 150 ms role floors, about 2.3 s per scope.
    scope = _bundle(clock)
    assert targets._resolve_in(scope, "Quick briefing", timeout_ms=targets.FRAME_ROUND_MS) is None
    assert clock.now * 1000 <= targets.FRAME_ROUND_MS


def test_the_role_fallback_still_finds_an_aria_labelled_control_on_a_short_budget(clock):
    scope = _bundle(clock)
    scope.get_by_text = lambda value, exact=False: _Loc(clock, False)  # no visible text
    scope.has = {"Close"}  # but a button named "Close"
    found = targets._resolve_in(scope, "Close", timeout_ms=targets.FRAME_ROUND_MS)
    assert found is not None and clock.now * 1000 <= targets.FRAME_ROUND_MS


def test_a_miss_everywhere_stops_at_the_deadline_not_a_round_past_it(clock):
    page = _Page(clock, frames=[_bundle(clock, i) for i in range(4)])
    assert targets.resolve_target(page, "Nope", timeout_ms=1000) is None
    assert clock.now * 1000 <= 1000


def test_each_scope_gets_at_most_what_is_left(clock):
    page = _Page(clock, frames=[_bundle(clock, 0)])
    assert targets.resolve_target(page, "role:button:Nope", timeout_ms=500) is None
    # 400 on the top document, then only the 100 left for the frame.
    assert clock.now * 1000 == pytest.approx(500)


def test_the_scope_that_matched_last_is_searched_first(clock):
    bundle = _bundle(clock, 0, has={"Quick briefing", "Send"})
    page = _Page(clock, frames=[bundle])
    assert targets.resolve_target(page, "role:button:Quick briefing", timeout_ms=2000) is not None
    first_cost = clock.now
    page.asked.clear()
    start = clock.now
    assert targets.resolve_target(page, "role:button:Send", timeout_ms=2000) is not None
    assert page.asked == [] and clock.now == start  # the shell was not paid for again
    assert first_cost * 1000 == pytest.approx(targets.FRAME_ROUND_MS)  # the first time it was


def test_a_target_back_in_the_top_document_is_still_found(clock):
    bundle = _bundle(clock, 0, has={"Quick briefing"})
    page = _Page(clock, frames=[bundle], has={"Home"})
    assert targets.resolve_target(page, "role:button:Quick briefing", timeout_ms=2000) is not None
    assert targets.resolve_target(page, "role:link:Home", timeout_ms=2000) is not None
    assert clock.now * 1000 <= 2 * targets.FRAME_ROUND_MS
