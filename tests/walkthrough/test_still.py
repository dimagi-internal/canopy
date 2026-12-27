"""``python -m scripts.walkthrough.still``: the shared still-capture primitive.

Pure parts (shot validation, the top-document blank check, expect/forbid, clip math)
run against fakes. The end-to-end test drives a real headless Chromium against a local
http.server and is skipped when no browser is installed (CI installs only the playwright
package)."""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from scripts.walkthrough import still
from scripts.walkthrough._lib import orchestrator as orch
from scripts.walkthrough._lib import page_guards


# --------------------------------------------------------------------------- validation

def _shot(tmp_path, **kw):
    return {"id": "a", "url": "http://x.test/", "out": str(tmp_path / "a.png"), **kw}


@pytest.mark.parametrize("missing", ["id", "url", "out"])
def test_a_shot_missing_a_required_key_is_a_usage_error(tmp_path, missing):
    shot = _shot(tmp_path)
    del shot[missing]
    with pytest.raises(still.UsageError, match=missing):
        still.validate_shots([shot])


@pytest.mark.parametrize("raw", [{}, [], "x", [1]])
def test_the_shots_file_must_be_a_non_empty_array_of_objects(raw):
    with pytest.raises(still.UsageError):
        still.validate_shots(raw)


def test_phone_needs_phone_out_and_relative_out_is_refused(tmp_path):
    with pytest.raises(still.UsageError, match="phone_out"):
        still.validate_shots([_shot(tmp_path, phone=True)])
    with pytest.raises(still.UsageError, match="absolute"):
        still.validate_shots([_shot(tmp_path, out="rel.png")])
    with pytest.raises(still.UsageError, match="unknown keys"):
        still.validate_shots([_shot(tmp_path, wait_for_selector="x")])


def test_defaults_and_cli_storage_state_fill_in(tmp_path):
    state = tmp_path / "state.json"
    state.write_text("{}")
    (got,) = still.validate_shots([_shot(tmp_path, expect_text="Hello")],
                                  default_storage_state=str(state))
    assert got["viewport"] == {"width": 1280, "height": 800}
    assert got["full_page"] is True and got["wait_ms"] == 1500 and got["wait_for_timeout_s"] == 60
    assert got["storage_state"] == str(state) and got["expect_text"] == ["Hello"]
    assert got["phone_out"] is None


def test_main_returns_2_on_a_usage_error_without_writing_a_report(tmp_path):
    shots = tmp_path / "shots.json"
    shots.write_text(json.dumps([{"id": "a"}]))
    report = tmp_path / "report.json"
    assert still.main(["--shots", str(shots), "--report", str(report)]) == 2
    assert not report.exists()
    assert still.main(["--report", str(report)]) == 2  # --shots missing


# --------------------------------------------------------------------------- top-document blank

class _Page:
    """Each evaluate() returns the next reading; the last one repeats. No child frames."""

    def __init__(self, *readings):
        self.readings, self.reads, self.waited = list(readings), 0, []
        self.main_frame = object()
        self.frames = [self.main_frame]

    def evaluate(self, _js, *_a):
        r = self.readings[min(self.reads, len(self.readings) - 1)]
        self.reads += 1
        return r

    def wait_for_timeout(self, ms):
        self.waited.append(ms)


def test_an_empty_top_document_is_blank_after_one_re_read():
    page = _Page({"text": "  ", "media": 0})
    got = page_guards.main_document_blank(page)
    assert got["blank"] and page.reads == 2 and page.waited == [orch.BLANK_FRAME_RECHECK_MS]


def test_a_top_document_still_mounting_is_not_blank():
    page = _Page({"text": "", "media": 0}, {"text": "Weekly visits by worker", "media": 0})
    assert not page_guards.main_document_blank(page)["blank"]


def test_a_chart_with_no_text_is_not_blank_and_is_read_once():
    page = _Page({"text": "", "media": 1})
    assert not page_guards.main_document_blank(page)["blank"] and page.reads == 1
    assert page.waited == []


def test_an_unreadable_document_is_not_called_blank():
    class Broken(_Page):
        def evaluate(self, *_a):
            raise RuntimeError("navigating")
    assert page_guards.main_document_blank(Broken())["unreadable"] is True


# --------------------------------------------------------------------------- expect / forbid

def test_expect_and_forbid():
    text = "Weekly review\nPlease select an opportunity from the labs context"
    assert page_guards.text_expectation_error(text, ["Weekly review"], ["Traceback"]) is None
    miss = page_guards.text_expectation_error(text, ["Weekly review", "Visits"], [])
    assert miss["kind"] == "expected_missing" and miss["missing"] == ["Visits"]
    bad = page_guards.text_expectation_error(text, [], ["Please select an opportunity"])
    assert bad["kind"] == "forbidden_text" and bad["found"] == ["Please select an opportunity"]


# --------------------------------------------------------------------------- clip math

def test_clip_spans_start_top_to_end_bottom_padded_and_clamped():
    rect = still.clip_rect({"y": 500, "height": 40}, {"y": 900, "height": 60},
                           pad=16, page_width=1280, page_height=2000)
    assert rect == {"x": 0, "y": 484, "width": 1280.0, "height": 960 + 16 - 484}
    top = still.clip_rect({"y": 5, "height": 10}, {"y": 1990, "height": 30},
                          pad=16, page_width=390, page_height=2000)
    assert top["y"] == 0 and top["y"] + top["height"] == 2000


def test_clip_end_above_start_is_an_error():
    with pytest.raises(still.ShotError) as exc:
        still.clip_rect({"y": 900, "height": 10}, {"y": 100, "height": 10},
                        pad=0, page_width=100, page_height=2000)
    assert exc.value.kind == "clip_invalid"


# --------------------------------------------------------------------------- end to end

CHAT = "".join(
    f'<div class="turn"><p class="who">Worker</p><p>Question {i}</p>'
    f'<p class="who">Coach</p><p>Answer {i}</p></div>' for i in range(40)
) + '<div class="turn"><p>START OF LAST</p><p>the last answer</p><p>END OF LAST</p></div>'

PAGES = {
    "/ok": (200, "<html><head><title>Report</title></head><body><h1>Weekly visits by worker</h1>"
                 "<p>Twelve workers submitted 340 visits this week.</p></body></html>"),
    "/accounts/login/": (200, "<html><body><form>Sign in with your account to continue</form></body></html>"),
    "/blank": (200, "<html><body><div id=root></div></body></html>"),
    "/empty-state": (200, "<html><body><p>Please select an opportunity from the labs context to run "
                          "this workflow.</p></body></html>"),
    "/missing": (404, "<html><body>Not found — nothing lives at this address at all.</body></html>"),
    "/chat": (200, f"<html><body style='margin:0'>{CHAT}</body></html>"),
}


PICTURE = "<h1>Photos sent with this visit</h1>{}"
PAGES.update({
    "/lazy": (200, "<html><body style='margin:0'>" + PICTURE.format(
        "<div style='height:9000px'></div><img loading=lazy width=200 height=200 src=/slow.svg>") + "</body></html>"),
    "/broken": (200, "<html><body>" + PICTURE.format("<img width=200 height=200 src=/gone.png>") + "</body></html>"),
    "/broken-unseen": (200, "<html><body>" + PICTURE.format(
        "<img hidden src=/gone.png><img width=1 height=1 src=/gone.png>"
        "<div style='width:200px;height:200px;overflow:hidden;position:relative'>"
        "<img style='position:absolute;left:400px' width=200 height=200 src=/gone.png></div>"
        "<div style='height:3000px'></div><img width=200 height=200 src=/gone.png>") + "</body></html>"),
})
RED_SVG = ("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 10 10'>"
           "<rect width='10' height='10' fill='red'/></svg>")


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        if self.path == "/slow.svg":
            time.sleep(2)
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml")
            self.send_header("Content-Length", str(len(RED_SVG)))
            self.end_headers()
            self.wfile.write(RED_SVG.encode())
            return
        if self.path == "/report":
            self.send_response(302)
            self.send_header("Location", "/accounts/login/?next=/report")
            self.end_headers()
            return
        status, body = PAGES.get(self.path.split("?")[0], (404, "no"))
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_a):
        pass


@pytest.fixture
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


@pytest.fixture
def chromium():
    sync_api = pytest.importorskip("playwright.sync_api")
    try:
        with sync_api.sync_playwright() as p:
            p.chromium.launch().close()
    except Exception as exc:  # pragma: no cover - no browser installed
        pytest.skip(f"no chromium: {exc}")


def test_cli_end_to_end(server, chromium, tmp_path):
    def out(name):
        return str(tmp_path / f"{name}.png")

    shots = [
        {"id": "ok", "url": f"{server}/ok", "out": out("ok"), "wait_ms": 0,
         "expect_text": ["Weekly visits"], "phone": True, "phone_out": out("ok.phone")},
        {"id": "bounce", "url": f"{server}/report", "out": out("bounce"), "wait_ms": 0},
        {"id": "login-on-purpose", "url": f"{server}/report", "out": out("login"), "wait_ms": 0,
         "allow_auth_url": True},
        {"id": "blank", "url": f"{server}/blank", "out": out("blank"), "wait_ms": 0},
        {"id": "empty-state", "url": f"{server}/empty-state", "out": out("empty"), "wait_ms": 0,
         "forbid_text": ["Please select an opportunity"]},
        {"id": "404", "url": f"{server}/missing", "out": out("missing"), "wait_ms": 0},
        {"id": "chat", "url": f"{server}/chat", "out": out("chat"), "wait_ms": 0,
         "clip": {"from_text": "START OF LAST", "to_text": "END OF LAST", "pad": 8}},
        {"id": "no-such-button", "url": f"{server}/ok", "out": out("click"), "wait_ms": 0,
         "click": "#nope"},
    ]
    # A stale frame from an earlier run must not survive a failed shot.
    (tmp_path / "blank.png").write_bytes(b"stale")
    shots_path, report_path = tmp_path / "shots.json", tmp_path / "report.json"
    shots_path.write_text(json.dumps(shots))

    code = still.main(["--shots", str(shots_path), "--report", str(report_path)])
    report = json.loads(report_path.read_text())
    by_id = {r["id"]: r for r in report["shots"]}

    assert code == 1 and report["ok"] is False
    ok = by_id["ok"]
    assert ok["ok"] and ok["status"] == 200 and ok["title"] == "Report" and ok["error"] is None
    assert ok["phone_out"] == out("ok.phone") and (tmp_path / "ok.phone.png").stat().st_size > 0
    assert "Twelve workers" in ok["page_text"]
    assert (tmp_path / "ok.png.txt").read_text().startswith("Weekly visits")
    assert ok["captured_at"].endswith("+00:00")

    assert by_id["bounce"]["error"]["kind"] == "auth_bounce"
    assert "/accounts/login/" in by_id["bounce"]["landed_url"]
    assert by_id["login-on-purpose"]["ok"]
    assert by_id["blank"]["error"]["kind"] == "blank_page"
    assert by_id["empty-state"]["error"]["kind"] == "forbidden_text"
    assert by_id["404"]["error"]["kind"] == "http_error" and by_id["404"]["status"] == 404
    assert by_id["no-such-button"]["error"]["kind"] == "click_missing"
    for failed in ("bounce", "blank", "empty", "missing", "click"):
        assert not (tmp_path / f"{failed}.png").exists(), failed

    assert by_id["chat"]["ok"]
    from PIL import Image  # canopy depends on Pillow
    with Image.open(tmp_path / "chat.png") as img:
        w, h = img.size
    assert w == 1280 and 40 < h < 200  # one turn, not the whole 40-turn page


def test_pictures_are_waited_for_and_a_missing_one_fails_the_shot(server, chromium, tmp_path):
    def shot(name, path, **kw):
        return {"id": name, "url": f"{server}{path}", "out": str(tmp_path / f"{name}.png"), "wait_ms": 0, **kw}

    shots = still.validate_shots([
        shot("lazy", "/lazy"),
        shot("broken", "/broken"),
        shot("broken-allowed", "/broken", allow_missing_pictures=True),
        # Hidden, a tracking pixel, clipped by its box, and below a one-screen capture.
        shot("unseen", "/broken-unseen", full_page=False),
        shot("other-part", "/broken", selector="h1"),
    ])
    by_id = {r["id"]: r for r in still.run_batch(shots)["shots"]}

    # A picture far down the page, loaded only when it is near the window, is in the capture.
    assert by_id["lazy"]["ok"], by_id["lazy"]["error"]
    from PIL import Image
    with Image.open(tmp_path / "lazy.png") as img:
        assert img.convert("RGB").getpixel((100, img.height - 100)) == (255, 0, 0)

    assert by_id["broken"]["error"]["kind"] == "picture_missing"
    assert by_id["broken"]["error"]["pictures"] == [f"{server}/gone.png"]
    assert not (tmp_path / "broken.png").exists()
    assert by_id["broken-allowed"]["ok"]
    assert "gone.png" in by_id["broken-allowed"]["warnings"][0]
    assert by_id["unseen"]["ok"], by_id["unseen"]["error"]
    assert by_id["other-part"]["ok"], by_id["other-part"]["error"]


# --------------------------------------------------------------------------- a page behind a login


def test_the_login_must_be_in_the_environment(tmp_path, monkeypatch):
    monkeypatch.delenv("NOPE", raising=False)
    with pytest.raises(still.UsageError, match="the environment has no NOPE"):
        still.validate_shots([_shot(tmp_path, bearer_env="NOPE")])
    with pytest.raises(still.UsageError, match="until"):
        still.validate_shots([_shot(tmp_path, until="soon")])


class _Recorder(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.server.seen.append((self.path, self.headers.get("Authorization")))
        time.sleep(self.server.slow.get(self.path, 0))
        to = self.server.redirects.get(self.path)
        body = self.server.pages.get(self.path, "").encode()
        self.send_response(302 if to else 200)
        if to:
            self.send_header("Location", to)
        self.send_header("Content-Type", "text/html")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def _serve():
    s = ThreadingHTTPServer(("127.0.0.1", 0), _Recorder)
    s.seen, s.pages, s.redirects, s.slow = [], {}, {}, {}
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s, f"http://127.0.0.1:{s.server_port}"


def test_the_login_reaches_the_shots_own_origin_and_no_other(chromium, tmp_path, monkeypatch):
    monkeypatch.setenv("CAPTURE_TEST_LOGIN", "s3cret")
    launch = still.browser_launch.launch  # Chromium keeps an answered-for page off this machine's other ports
    monkeypatch.setattr(still.browser_launch, "launch", lambda chromium, **kw: launch(
        chromium, **kw, args=["--disable-features=LocalNetworkAccessChecks"]))
    (home, here), (other, there) = _serve(), _serve()
    home.redirects["/away"] = f"{there}/redirected"
    home.redirects["/moved"] = "/moved-data"
    home.redirects["/start"] = "/page?x=1"
    home.pages["/page?x=1"] = (f'<p data-err>first</p><p data-err>second</p>drawn enough text for a page<script>fetch("/data");'
                       f'fetch("{there}/direct").catch(()=>0);fetch("/away").catch(()=>0);fetch("/moved");'
                       "setTimeout(() => { throw new Error('boom') })</script>")
    (shot,) = still.validate_shots([{"id": "a", "url": f"{here}/start", "out": str(tmp_path / "a.png"), "until": "load",
                                     "bearer_env": "CAPTURE_TEST_LOGIN", "read": {"err": "[data-err]", "none": "[data-x]"}}])
    (got,) = still.run_batch([shot])["shots"]
    assert got["ok"], got["error"]
    assert got["landed_url"] == f"{here}/page?x=1" and got["status"] == 200
    assert {auth for _, auth in home.seen} == {"Bearer s3cret"} and "/data" in dict(home.seen)
    assert "/moved-data" in dict(home.seen)
    assert {p for p, _ in other.seen} == {"/direct", "/redirected"}
    assert [auth for _, auth in other.seen] == [None, None]
    assert got["read"] == {"err": ["first", "second"], "none": []} and got["page_errors"] == ["boom"]
    assert "s3cret" not in json.dumps(got)


def test_a_page_that_leaves_for_another_site_is_not_photographed(chromium, tmp_path, monkeypatch):
    monkeypatch.setenv("CAPTURE_TEST_LOGIN", "s3cret")
    (home, here), (other, there) = _serve(), _serve()
    home.redirects["/"] = f"{there}/accounts/login/"
    (shot,) = still.validate_shots([{"id": "a", "url": f"{here}/", "out": str(tmp_path / "a.png"),
                                     "bearer_env": "CAPTURE_TEST_LOGIN"}])
    (got,) = still.run_batch([shot])["shots"]
    assert got["error"]["kind"] == "auth_bounce" and other.seen == []


def test_quiet_waits_for_what_a_drawn_page_is_still_fetching(chromium, tmp_path):
    home, here = _serve()
    home.slow["/slow"] = 2
    home.pages["/"] = ("<p id=a>Loading the first things</p><script>fetch('/one').then(() => fetch('/slow'))"
                       ".then(() => { a.textContent = 'All of it is here' })</script>")
    (got,) = still.run_batch(still.validate_shots([
        {"id": "a", "url": f"{here}/", "until": "load", "wait_for": "#a", "read": {"a": "#a"}, "quiet_s": 20,
         "out": str(tmp_path / "a.png")}]))["shots"]
    assert got["read"] == {"a": ["All of it is here"]} and got["warnings"] == []
