"""A target inside a content iframe is found; the chat widget is never searched; a page
with no frames resolves as it always did."""
from __future__ import annotations

from scripts.walkthrough._lib import targets


class _Loc:
    def __init__(self, ok):
        self.ok, self.first = ok, self

    def wait_for(self, state, timeout):
        if not self.ok:
            raise TimeoutError("not here")

    def bounding_box(self):
        return {"x": 10, "y": 20, "width": 100, "height": 30}


class _Scope:
    def __init__(self, url, has=()):
        self.url, self.has, self.asked = url, set(has), []

    def get_by_role(self, role, name=None, exact=False):
        self.asked.append(name)
        return _Loc(name in self.has)

    def locator(self, sel):
        return _Loc(sel in self.has)


class _Page(_Scope):
    def __init__(self, frames=(), has=()):
        super().__init__("https://c.test/w/dimagi/apps/sales/coach", has)
        self.main_frame = self
        self.frames = [self, *frames]


def test_target_inside_the_app_iframe_is_found():
    bundle = _Scope("https://c.test/app-bundles/x/coach.html", has={"Quick briefing"})
    widget = _Scope("https://c.test/embed/chat", has={"Quick briefing"})
    page = _Page(frames=[widget, bundle])
    rt = targets.resolve_target(page, "role:button:Quick briefing", timeout_ms=2000)
    assert rt is not None and bundle.asked and not widget.asked


def test_a_target_nowhere_returns_none_within_the_budget():
    page = _Page(frames=[_Scope("https://c.test/app-bundles/x/coach.html")])
    assert targets.resolve_target(page, "role:button:Nope", timeout_ms=900) is None


def test_a_page_without_frames_is_unchanged():
    page = _Page(has={"Sign in"})
    assert targets.resolve_target(page, "role:button:Sign in", timeout_ms=500) is not None
    assert targets.content_frames(page) == []
