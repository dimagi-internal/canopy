"""One rule for which requests carry the bearer and which frames are content, and every
browser driver reads it; the pre-warm context signs in the way the recorded one does."""
from __future__ import annotations

import subprocess

from scripts.first_use import walk as fw
from scripts.walkthrough._lib import auth_scope, browser_launch, orchestrator, targets

BASE = "https://canopy.dimagi.com"


def test_the_token_goes_only_to_the_origins_own_pages():
    assert auth_scope.wants_auth(BASE, BASE + "/api/workspace-apps/dimagi/sales")
    assert auth_scope.wants_auth(BASE + "/w/dimagi", BASE + "/w/dimagi/apps/x")
    for url in (BASE + "/assets/index.js", BASE + "/app-bundles/abc/coach.html",
                BASE + "/dynamic-views/v/1", BASE + "/mcp-apps/a", BASE + "/logo.PNG",
                "https://fonts.googleapis.com/css2", "http://canopy.dimagi.com/api/x",
                "https://canopy.dimagi.com:8443/api/x"):
        assert not auth_scope.wants_auth(BASE, url), url


def test_every_driver_uses_the_shared_rule():
    assert fw.wants_auth(BASE, BASE + "/app-bundles/abc/coach.html") is False
    assert targets.content_frames is auth_scope.content_frames
    assert targets.WIDGET_FRAME_MARKERS is auth_scope.WIDGET_FRAME_MARKERS
    assert orchestrator.content_frames is auth_scope.content_frames
    for mod in (fw, targets, orchestrator):
        assert not hasattr(mod, "NO_AUTH_PATHS"), mod.__name__


class _Frame:
    def __init__(self, url):
        self.url = url


class _Page:
    def __init__(self, *urls):
        self.main_frame = _Frame("https://c.test/w/x")
        self.frames = [self.main_frame, *(_Frame(u) for u in urls)]


def test_content_frames_skip_the_top_document_blank_frames_and_the_chat_widget():
    page = _Page("about:blank", "", "https://c.test/embed/chat?x=1", "https://c.test/app-bundles/a/i.html")
    assert [f.url for f in auth_scope.content_frames(page)] == ["https://c.test/app-bundles/a/i.html"]


class _Ctx:
    def __init__(self, **kw):
        self.kw, self.cookies, self.routes, self.closed = kw, None, [], False

    def add_cookies(self, cookies):
        self.cookies = cookies

    def route(self, pattern, fn):
        self.routes.append((pattern, fn))

    def close(self):
        self.closed = True


class _Browser:
    def new_context(self, **kw):
        self.ctx = _Ctx(**kw)
        return self.ctx


def test_the_prewarm_context_carries_the_same_origin_scoped_bearer():
    from scripts.walkthrough import record_video as rv

    ctx = rv.open_prewarm_context(_Browser(), viewport={"width": 1280, "height": 720},
                                  storage_state=None, cookies=None, base_url=BASE, bearer="TOKEN")
    assert len(ctx.routes) == 1
    sent = {}

    class _Req:
        def __init__(self, url):
            self.url, self.headers = url, {}

    class _Route:
        def __init__(self, url):
            self.request = _Req(url)

        def continue_(self, headers=None):
            sent[self.request.url] = (headers or {}).get("authorization")

    for u in (BASE + "/api/x", BASE + "/app-bundles/a/i.html", "https://cdn.test/x.js"):
        ctx.routes[0][1](_Route(u))
    assert sent == {BASE + "/api/x": "Bearer TOKEN", BASE + "/app-bundles/a/i.html": None,
                    "https://cdn.test/x.js": None}


def test_the_prewarm_context_without_a_bearer_routes_nothing():
    from scripts.walkthrough import record_video as rv

    ctx = rv.open_prewarm_context(_Browser(), viewport={"width": 1, "height": 1},
                                  storage_state="s.json", cookies=[{"name": "a"}], base_url=BASE, bearer=None)
    assert ctx.routes == [] and ctx.cookies == [{"name": "a"}] and ctx.kw["storage_state"] == "s.json"


def test_a_chromium_install_that_times_out_is_a_failed_install(monkeypatch):
    def hang(*a, **kw):
        raise subprocess.TimeoutExpired(cmd="playwright install", timeout=600)

    monkeypatch.setattr(browser_launch.subprocess, "run", hang)
    assert fw.install_chromium() is False
