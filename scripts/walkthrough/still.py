"""still — capture guarded still screenshots of web pages, one batch per call.

The one still-capture primitive shared by the DDD walkthrough tooling and ACE's
time-based simulations. Every shot runs the same guards the walkthrough recorder
uses, so a caller can never save (and upload) a sign-in page, an error page, an
empty-state page or a blank frame and report success:

- auth bounce: the landed URL's PATH names a sign-in page (``_looks_like_auth_url``,
  matched per path segment) when the shot did not itself ask for one;
- HTTP status >= 400 on the navigation response;
- blank page: the top document (``page_guards.main_document_blank``) or any content
  frame (``orchestrator.frame_texts``) shows < 20 chars and no media >= 48 px, after
  one re-read 1.5 s later;
- ``expect_text`` / ``forbid_text`` against the top document + content frames;
- pictures: every ``<img>`` the capture would show is loaded first, those a page loads
  only on scroll included; one that fails, or is still loading after 20 s, fails the shot
  (``allow_missing_pictures`` makes it a warning).

A shot that fails writes NO png (a stale one at ``out`` is removed first), so the
file existing means the guards passed.

Invocation, from any repo (paths must be absolute: the command runs in the runtime
dir). ``--extra browser`` is required: the runtime's base dependencies do not
include playwright, and ``uv run``'s sync is inexact, so the extra is added and
nothing else is removed. Chromium itself is a one-time download per machine
(``uv run --extra browser python -m playwright install chromium`` in the same dir).

    _CANOPY_PLUGIN="$(python3 -c "import json,os; d=json.load(open(os.path.expanduser('~/.claude/plugins/installed_plugins.json'))); print(d['plugins']['canopy@canopy'][0]['installPath'])")"
    CANOPY_RT="$(bash "$_CANOPY_PLUGIN/scripts/canopy-runtime.sh")"
    (cd "$CANOPY_RT" && uv run --extra browser python -m scripts.walkthrough.still \\
        --shots /abs/shots.json --report /abs/report.json [--storage-state /abs/state.json] [--fail-fast])

``--shots`` is a JSON array of shot objects (``id``, ``url``, ``out`` required; the
rest optional — see ``SHOT_KEYS`` and ``validate_shots`` for each key and its default).
``--report`` receives ``{"ok": bool, "shots": [...]}``, one entry per shot in order:
``id, ok, url, landed_url, status, title, out, phone_out`` (null unless a phone shot
was captured), ``page_text`` (top document + content frames, first 50k chars),
``page_text_path`` (``<out>.txt``, the full text, written whenever text was read, pass
or fail), ``captured_at`` (ISO UTC), ``warnings``, ``page_errors`` (what the page's scripts threw),
``read`` (``{name: [text, …]}`` for the shot's ``read`` selectors) and ``error`` (null or
``{kind, message, ...}``; kinds: auth_bounce, http_error, navigation_failed,
wait_for_timeout, click_missing, blank_page, expected_missing, forbidden_text, picture_missing,
selector_missing, clip_missing, clip_invalid, capture_failed, browser_launch_failed,
skipped). Exit 0 when every shot
passed, 1 when any failed, 2 on a usage error (bad arguments or shots file; no
browser is launched and no report is written).
"""
from __future__ import annotations

import argparse
import contextlib
import datetime
import json
import os
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

from scripts.walkthrough._lib import browser_launch
from scripts.walkthrough._lib.orchestrator import _looks_like_auth_url
from scripts.walkthrough._lib.page_guards import page_reading, text_expectation_error

DEFAULT_VIEWPORT = {"width": 1280, "height": 800}
PHONE_CONTEXT = {"viewport": {"width": 390, "height": 844}, "device_scale_factor": 2,
                 "is_mobile": True, "has_touch": True}
NAV_TIMEOUT_MS = 90_000
DEFAULT_WAIT_MS = 1500
DEFAULT_WAIT_FOR_TIMEOUT_S = 60
WAIT_FOR_POLL_MS = 500
PICTURE_TIMEOUT_S = 20
REPORT_TEXT_LIMIT = 50_000
SHOT_KEYS = frozenset({
    "id", "url", "out", "storage_state", "viewport", "phone", "phone_only", "phone_out",
    "full_page", "wait_for", "wait_for_timeout_s", "wait_ms", "click", "selector", "clip",
    "expect_text", "forbid_text", "allow_auth_url", "allow_blank",
    "allow_missing_pictures", "until", "bearer_env", "read", "quiet_s",
})
#: What a navigation waits for: a quiet network (the default), or, for a page that keeps polling, its load event.
UNTIL = ("networkidle", "load")
MAX_PAGE_ERRORS = 20
MAX_HOPS = 10
QUIET_MS = 1000


class UsageError(ValueError):
    """The shots file or arguments are malformed: exit 2, nothing captured."""


class ShotError(Exception):
    def __init__(self, kind: str, message: str, **extra: Any):
        super().__init__(message)
        self.kind, self.message, self.extra = kind, message, extra

    def as_dict(self) -> dict:
        return {"kind": self.kind, "message": self.message, **self.extra}


# --------------------------------------------------------------------------- validation

def _need_str(shot: dict, key: str, where: str) -> str:
    val = shot.get(key)
    if not isinstance(val, str) or not val.strip():
        raise UsageError(f"{where}: '{key}' is required and must be a non-empty string")
    return val


def _str_list(shot: dict, key: str, where: str) -> list[str]:
    val = shot.get(key)
    if val is None:
        return []
    if isinstance(val, str):
        return [val]
    if not isinstance(val, list) or not all(isinstance(s, str) for s in val):
        raise UsageError(f"{where}: '{key}' must be a string or a list of strings")
    return val


def validate_shots(raw: Any, *, default_storage_state: str | None = None) -> list[dict]:
    """Normalize the parsed shots file into complete shot dicts, or raise UsageError."""
    if not isinstance(raw, list) or not raw:
        raise UsageError("shots file must be a non-empty JSON array of shot objects")
    shots = []
    for i, shot in enumerate(raw):
        where = f"shot[{i}]"
        if not isinstance(shot, dict):
            raise UsageError(f"{where}: must be an object")
        unknown = set(shot) - SHOT_KEYS
        if unknown:
            raise UsageError(f"{where}: unknown keys {sorted(unknown)}")
        sid = _need_str(shot, "id", where)
        where = f"shot {sid!r}"
        out = _need_str(shot, "out", where)
        url = _need_str(shot, "url", where)
        if not os.path.isabs(out):
            raise UsageError(f"{where}: 'out' must be an absolute path")
        phone, phone_only = bool(shot.get("phone")), bool(shot.get("phone_only"))
        phone_out = shot.get("phone_out")
        if phone and not phone_only:
            phone_out = _need_str(shot, "phone_out", where)
            if not os.path.isabs(phone_out):
                raise UsageError(f"{where}: 'phone_out' must be an absolute path")
        else:
            phone_out = None
        vp = shot.get("viewport") or DEFAULT_VIEWPORT
        if not (isinstance(vp, dict) and all(isinstance(vp.get(k), int) and vp[k] > 0
                                             for k in ("width", "height"))):
            raise UsageError(f"{where}: 'viewport' must be {{width: int, height: int}}")
        state = shot.get("storage_state") or default_storage_state
        if state and not os.path.isfile(state):
            raise UsageError(f"{where}: storage_state {state!r} does not exist")
        clip = shot.get("clip")
        if clip is not None:
            if not isinstance(clip, dict):
                raise UsageError(f"{where}: 'clip' must be an object")
            _need_str(clip, "from_text", f"{where} clip")
            _need_str(clip, "to_text", f"{where} clip")
            if shot.get("selector"):
                raise UsageError(f"{where}: 'clip' and 'selector' are mutually exclusive")
        until = shot.get("until", UNTIL[0])
        if until not in UNTIL:
            raise UsageError(f"{where}: 'until' must be one of {', '.join(UNTIL)}")
        bearer = shot.get("bearer_env")
        if bearer is not None and not os.environ.get(_need_str(shot, "bearer_env", where)):
            raise UsageError(f"{where}: the environment has no {bearer}")
        read = shot.get("read") or {}
        if not isinstance(read, dict) or not all(isinstance(x, str) and x for kv in read.items() for x in kv):
            raise UsageError(f"{where}: 'read' must be {{name: css selector}}")
        for key in ("wait_ms", "wait_for_timeout_s", "quiet_s"):
            if key in shot and not (isinstance(shot[key], (int, float)) and shot[key] >= 0):
                raise UsageError(f"{where}: '{key}' must be a non-negative number")
        shots.append({
            "id": sid, "url": url, "out": out, "storage_state": state,
            "viewport": {"width": vp["width"], "height": vp["height"]},
            "phone": phone, "phone_only": phone_only, "phone_out": phone_out,
            "full_page": shot.get("full_page", True) is not False,
            "wait_for": shot.get("wait_for"),
            "wait_for_timeout_s": shot.get("wait_for_timeout_s", DEFAULT_WAIT_FOR_TIMEOUT_S),
            "wait_ms": shot.get("wait_ms", DEFAULT_WAIT_MS),
            "click": shot.get("click"), "selector": shot.get("selector"),
            "clip": None if clip is None else {
                "from_text": clip["from_text"], "to_text": clip["to_text"],
                "pad": int(clip.get("pad", 16)), "last": clip.get("last", True) is not False},
            "expect_text": _str_list(shot, "expect_text", where),
            "forbid_text": _str_list(shot, "forbid_text", where),
            "allow_auth_url": bool(shot.get("allow_auth_url")),
            "allow_blank": bool(shot.get("allow_blank")),
            "allow_missing_pictures": bool(shot.get("allow_missing_pictures")),
            "until": until, "bearer_env": bearer, "read": dict(read), "quiet_s": shot.get("quiet_s", 0),
        })
    return shots


# --------------------------------------------------------------------------- clip math

def clip_rect(from_box: dict, to_box: dict, *, pad: int, page_width: float,
              page_height: float) -> dict:
    """The full-page region from the top of ``from_box`` to the bottom of ``to_box``,
    padded by ``pad`` and clamped to the page, full page width. Boxes and result are
    document coordinates in CSS px; Playwright's ``screenshot(clip=…)`` scales them by
    the context's device_scale_factor, so a phone shot (dsf 2) needs no conversion
    here. Raises ShotError('clip_invalid') when the end is above the start."""
    top = from_box["y"]
    bottom = to_box["y"] + to_box["height"]
    if bottom <= top:
        raise ShotError("clip_invalid",
                        f"clip end (bottom {bottom:.0f}px) is not below its start (top {top:.0f}px)")
    y0 = max(0.0, top - pad)
    y1 = min(float(page_height), bottom + pad)
    return {"x": 0, "y": y0, "width": float(page_width), "height": max(1.0, y1 - y0)}


# Deepest elements whose text contains the needle, in document order, with
# document-relative boxes (scroll offset added back).
_FIND_TEXT_BOXES_JS = """(needle) => {
  const out = [];
  for (const el of document.body ? document.body.querySelectorAll('*') : []) {
    if (['SCRIPT', 'STYLE', 'NOSCRIPT'].includes(el.tagName)) continue;
    const t = el.innerText || '';
    if (!t.includes(needle)) continue;
    let deeper = false;
    for (const c of el.children) { if ((c.innerText || '').includes(needle)) { deeper = true; break; } }
    if (deeper) continue;
    const r = el.getBoundingClientRect();
    if (r.width === 0 && r.height === 0) continue;
    out.push({x: r.left + window.scrollX, y: r.top + window.scrollY, width: r.width, height: r.height});
  }
  return out;
}"""

_PAGE_SIZE_JS = """() => ({
  width: Math.max(document.documentElement.scrollWidth, document.body ? document.body.scrollWidth : 0),
  height: Math.max(document.documentElement.scrollHeight, document.body ? document.body.scrollHeight : 0),
})"""


def _find_box(page: Any, needle: str, last: bool) -> dict | None:
    boxes = page.evaluate(_FIND_TEXT_BOXES_JS, needle) or []
    if not boxes:
        return None
    return boxes[-1] if last else boxes[0]


# --------------------------------------------------------------------------- frame search

def _first_in_frames(page: Any, selector: str):
    """A locator for the first element matching css ``selector`` in any frame, or None."""
    for fr in page.frames:
        try:
            loc = fr.locator(selector)
            if loc.count() > 0:
                return loc.first
        except Exception:  # noqa: BLE001 — invalid selector / detached frame
            continue
    return None


def _wait_for_any_frame(page: Any, target: str, timeout_s: float) -> bool:
    """Poll every frame until ``target`` matches as a css selector or appears in the
    frame's visible text."""
    deadline = time.monotonic() + timeout_s
    while True:
        for fr in page.frames:
            try:
                if fr.locator(target).count() > 0:
                    return True
            except Exception:  # noqa: BLE001 — not a valid selector: text only
                pass
            try:
                if target in (fr.evaluate("() => document.body ? document.body.innerText : ''") or ""):
                    return True
            except Exception:  # noqa: BLE001
                pass
        if time.monotonic() >= deadline:
            return False
        page.wait_for_timeout(WAIT_FOR_POLL_MS)


# --------------------------------------------------------------------------- pictures

# The pictures a capture would show, and whether each has loaded. Asks for the ones a page
# leaves until they are scrolled to. Skipped: not displayed, smaller than 8 px, no address,
# cut off by a scrolling or clipping box, or outside ``region`` (page coordinates), the
# window (``windowOnly``) or the ``selector`` element. ``decode()`` tells a broken picture
# from an SVG that states no size.
_PICTURES_JS = """async ({selector, region, windowOnly}) => {
  let root = document;
  if (selector) {
    try { root = document.querySelector(selector); } catch (e) { root = document; }
    if (!root) return {loading: [], missing: []};
  }
  const imgs = [...root.querySelectorAll('img')];
  if (root.tagName === 'IMG') imgs.push(root);
  const cut = (a, b) => ({l: Math.max(a.l, b.l), t: Math.max(a.t, b.t), r: Math.min(a.r, b.r), b: Math.min(a.b, b.b)});
  const box = (r) => ({l: r.left, t: r.top, r: r.right, b: r.bottom});
  const shown = (img) => {
    if (!(img.currentSrc || img.src) || getComputedStyle(img).visibility === 'hidden') return false;
    let v = box(img.getBoundingClientRect());
    for (let e = img.parentElement; e && e !== document.body && e !== document.documentElement; e = e.parentElement) {
      const s = getComputedStyle(e);
      if (s.overflowX !== 'visible' || s.overflowY !== 'visible') v = cut(v, box(e.getBoundingClientRect()));
    }
    if (windowOnly) v = cut(v, {l: 0, t: 0, r: innerWidth, b: innerHeight});
    if (region) v = cut(v, {l: region.x - scrollX, t: region.y - scrollY,
                            r: region.x - scrollX + region.width, b: region.y - scrollY + region.height});
    return v.r - v.l >= 8 && v.b - v.t >= 8;
  };
  const loading = [], missing = [];
  await Promise.all(imgs.filter(shown).map(async (img) => {
    const src = (img.currentSrc || img.src).slice(0, 300);
    img.loading = 'eager';
    if (!img.complete) { loading.push(src); return; }
    try { await img.decode(); } catch (e) { missing.push(src); }
  }));
  return {loading, missing};
}"""


def _load_pictures(page: Any, shot: dict, region: dict | None, warnings: list[str]) -> None:
    """Wait for every picture the capture would show; ShotError('picture_missing') if one never comes."""
    deadline = time.monotonic() + PICTURE_TIMEOUT_S
    while True:
        loading: list[str] = []
        missing: list[str] = []
        for fr in page.frames:
            inner = fr != page.main_frame  # a frame shows only its own window, whatever the page does
            if inner and region:
                continue  # a clip is found by text in the top document
            try:
                got = fr.evaluate(_PICTURES_JS, {
                    "selector": shot["selector"], "region": region,
                    "windowOnly": inner or not (shot["full_page"] or shot["selector"] or region)})
            except Exception:  # noqa: BLE001 — a frame that went away has no pictures
                continue
            loading += got["loading"]
            missing += got["missing"]
        if not loading or time.monotonic() >= deadline:
            break
        page.wait_for_timeout(WAIT_FOR_POLL_MS)
    bad = sorted({*loading, *missing})
    if not bad:
        return
    message = f"{len(bad)} picture(s) did not load: {', '.join(bad[:5])}"
    if not shot["allow_missing_pictures"]:
        raise ShotError("picture_missing", message, pictures=bad)
    warnings.append(message)


# --------------------------------------------------------------------------- one capture

def origin(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}".lower()


def _hop(url: str, response: Any) -> str | None:
    """Where a redirect goes, or None for any other answer."""
    to = response.headers.get("location") if 300 <= response.status < 400 else None
    return urllib.parse.urljoin(url, to) if to else None


def _signed_get(request: Any, url: str, home: str, headers: dict, first: Any = None) -> tuple[Any, str]:
    """(the answer, the address it came from), following redirects inside ``home`` with the login. One that leaves
    ``home`` is returned as it is: a request passed on with a header keeps it through every redirect, to any site."""
    for _ in range(MAX_HOPS):
        response = first or request.get(url, headers=headers, max_redirects=0, fail_on_status_code=False)
        first, to = None, _hop(url, response)
        if to is None or origin(to) != home:
            return response, url
        url = to
    raise ShotError("navigation_failed", f"{url} keeps redirecting")


def _sign_in(context: Any, shot: dict) -> str:
    """Send the login to the shot's own origin alone: a page may load from others, and none of them may see it.
    Returns the address to open, its own redirects followed (the browser follows one without asking here again)."""
    home, login = origin(shot["url"]), {"authorization": f"Bearer {os.environ[shot['bearer_env']]}"}

    def send(route: Any) -> None:
        headers = {**route.request.headers, **login}
        if "text/event-stream" in headers.get("accept", ""):
            route.abort()  # never ends, so it could not be answered whole; a picture needs no live updates
            return
        try:
            first = route.fetch(headers=headers, max_redirects=0)
            answer, _ = _signed_get(context.request, route.request.url, home, login, first)
            route.fulfill(response=answer)
        except Exception:  # noqa: BLE001 — no answer, or the page was closed meanwhile
            with contextlib.suppress(Exception):
                route.abort()

    context.route(lambda url: origin(url) == home, send)
    answer, url = _signed_get(context.request, shot["url"], home, login)
    away = _hop(url, answer)
    if away:
        kind = "auth_bounce" if _looks_like_auth_url(away) else "navigation_failed"
        raise ShotError(kind, f"{shot['url']} redirects to another site, {origin(away)}")
    return url


def _in_flight(page: Any) -> set:
    """The page's requests that have no answer yet, kept up to date."""
    waiting: set = set()
    page.on("request", waiting.add)
    page.on("requestfinished", waiting.discard)
    page.on("requestfailed", waiting.discard)
    return waiting


def _wait_quiet(page: Any, waiting: set, cap_s: float) -> bool:
    """Wait until the page has asked for nothing for QUIET_MS, for at most ``cap_s``: a page that has drawn may still
    be fetching what it shows. False when it never went quiet."""
    end, quiet_since = time.monotonic() + cap_s, time.monotonic()
    while time.monotonic() < end:
        if waiting:
            quiet_since = time.monotonic()
        elif time.monotonic() - quiet_since >= QUIET_MS / 1000:
            return True
        page.wait_for_timeout(WAIT_FOR_POLL_MS)
    return False


def _navigate(page: Any, url: str, warnings: list[str], until: str = "networkidle"):
    """goto, waiting for networkidle; a page that never goes idle (long-poll, analytics)
    is captured once ``load`` has fired, with a warning."""
    try:
        return page.goto(url, wait_until=until, timeout=NAV_TIMEOUT_MS)
    except Exception as exc:  # noqa: BLE001
        if until == "load" or ("Timeout" not in type(exc).__name__ and "Timeout" not in str(exc)):
            raise ShotError("navigation_failed", f"could not load {url}: {exc}") from exc
    warnings.append("networkidle not reached in 90s; captured after the load event")
    try:
        return page.goto(url, wait_until="load", timeout=NAV_TIMEOUT_MS)
    except Exception as exc:  # noqa: BLE001
        raise ShotError("navigation_failed", f"could not load {url}: {exc}") from exc


def _check_auth(shot: dict, landed: str) -> None:
    if shot["allow_auth_url"] or _looks_like_auth_url(shot["url"]):
        return
    if _looks_like_auth_url(landed):
        raise ShotError("auth_bounce",
                        f"asked for {shot['url']} but landed on a sign-in page {landed}; "
                        "the session (storage_state) is missing or expired")


def _clip_region(page: Any, clip: dict) -> dict:
    start = _find_box(page, clip["from_text"], clip["last"])
    end = _find_box(page, clip["to_text"], clip["last"])
    if start is None or end is None:
        missing = clip["from_text"] if start is None else clip["to_text"]
        raise ShotError("clip_missing", f"clip text {missing!r} is not on the page")
    size = page.evaluate(_PAGE_SIZE_JS)
    return clip_rect(start, end, pad=clip["pad"], page_width=size["width"], page_height=size["height"])


def _capture(browser: Any, shot: dict, *, phone: bool, path: str, result: dict) -> None:
    """One context, one navigation, every guard, one png at ``path``. Fills ``result``
    (landed_url, status, title, page_text, warnings) as it goes; raises ShotError."""
    ctx_kwargs: dict = dict(PHONE_CONTEXT) if phone else {"viewport": shot["viewport"]}
    if shot["storage_state"]:
        ctx_kwargs["storage_state"] = shot["storage_state"]
    if shot["bearer_env"]:
        ctx_kwargs["service_workers"] = "block"  # its requests would go round the route that signs them in
    context = browser.new_context(**ctx_kwargs)
    try:
        url = _sign_in(context, shot) if shot["bearer_env"] else shot["url"]
        page = context.new_page()
        page.on("pageerror", lambda e: result["page_errors"].append(str(e)[:500])
                if len(result["page_errors"]) < MAX_PAGE_ERRORS else None)
        warnings, waiting = result["warnings"], _in_flight(page)
        resp = _navigate(page, url, warnings, shot["until"])
        status = resp.status if resp is not None else None
        if not phone or shot["phone_only"]:
            result.update(landed_url=page.url, status=status)
        _check_auth(shot, page.url)
        if status is not None and status >= 400:
            raise ShotError("http_error", f"{shot['url']} answered HTTP {status}", status=status)
        if shot["wait_for"] and not _wait_for_any_frame(page, shot["wait_for"],
                                                        float(shot["wait_for_timeout_s"])):
            raise ShotError("wait_for_timeout",
                            f"{shot['wait_for']!r} did not appear in any frame within "
                            f"{shot['wait_for_timeout_s']}s")
        if shot["click"]:
            target = _first_in_frames(page, shot["click"])
            if target is None:
                raise ShotError("click_missing", f"no element matches {shot['click']!r} in any frame")
            target.click()
            try:
                page.wait_for_load_state("networkidle", timeout=10_000)
            except Exception:  # noqa: BLE001 — a click that keeps a socket open is fine
                pass
        if shot["quiet_s"] and not _wait_quiet(page, waiting, float(shot["quiet_s"])):
            warnings.append(f"still loading after {shot['quiet_s']}s")
        if shot["wait_ms"]:
            page.wait_for_timeout(int(shot["wait_ms"]))
        _check_auth(shot, page.url)  # a client-side redirect after load
        result["read"] = {name: page.locator(sel).all_inner_texts() for name, sel in shot["read"].items()}
        reading = page_reading(page)
        if not phone or shot["phone_only"]:
            try:
                result["title"] = page.title()
            except Exception:  # noqa: BLE001
                result["title"] = None
            result["full_text"] = reading["text"]
        if not shot["allow_blank"]:
            if reading["main"]["blank"]:
                raise ShotError("blank_page",
                                f"the page rendered nothing ({reading['main']['chars']} chars, no media)")
            dead = [f["url"] for f in reading["frames"] if f["blank"]]
            if dead:
                raise ShotError("blank_page", f"content frame(s) rendered nothing: {dead}", frames=dead)
        err = text_expectation_error(reading["text"], shot["expect_text"], shot["forbid_text"])
        if err:
            kind, message = err.pop("kind"), err.pop("message")
            raise ShotError(kind, message, **err)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        if shot["selector"]:
            el = _first_in_frames(page, shot["selector"])
            if el is None:
                raise ShotError("selector_missing", f"no element matches {shot['selector']!r} in any frame")
            _load_pictures(page, shot, None, warnings)
            el.screenshot(path=path)
        elif shot["clip"]:
            _load_pictures(page, shot, _clip_region(page, shot["clip"]), warnings)
            rect = _clip_region(page, shot["clip"])  # a picture that arrived may have moved the text
            page.screenshot(path=path, full_page=True, clip=rect)
        else:
            _load_pictures(page, shot, None, warnings)
            page.screenshot(path=path, full_page=shot["full_page"])
    finally:
        context.close()


def _empty_result(shot: dict, error: dict | None = None) -> dict:
    """One report entry before anything is known (see the report schema in the module doc)."""
    return {"id": shot["id"], "ok": False, "url": shot["url"], "landed_url": None,
            "status": None, "title": None, "out": shot["out"], "phone_out": None,
            "page_text": "", "page_text_path": None, "captured_at": None,
            "warnings": [], "page_errors": [], "read": {}, "error": error}


def _remove(*paths: str | None) -> None:
    for p in paths:
        if p:
            try:
                os.remove(p)
            except FileNotFoundError:
                pass


def run_shot(browser: Any, shot: dict) -> dict:
    """Capture one shot (and its phone variant); never raises for a page problem."""
    result = _empty_result(shot)
    _remove(shot["out"], shot["phone_out"])  # a stale frame must never pass for this run's
    try:
        _capture(browser, shot, phone=shot["phone_only"], path=shot["out"], result=result)
        if shot["phone"] and not shot["phone_only"]:
            _capture(browser, shot, phone=True, path=shot["phone_out"], result=result)
            result["phone_out"] = shot["phone_out"]
        result["ok"] = True
    except ShotError as exc:
        result["error"] = exc.as_dict()
    except Exception as exc:  # noqa: BLE001 — a crash is a failed shot, not a failed batch
        result["error"] = {"kind": "capture_failed", "message": f"{type(exc).__name__}: {exc}"}
    if not result["ok"]:
        _remove(shot["out"], shot["phone_out"])
    full = result.pop("full_text", "")
    result["page_text"] = full[:REPORT_TEXT_LIMIT]
    if full:
        txt = shot["out"] + ".txt"
        Path(txt).parent.mkdir(parents=True, exist_ok=True)
        Path(txt).write_text(full, encoding="utf-8")
        result["page_text_path"] = txt
    result["captured_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    return result


def run_batch(shots: list[dict], *, fail_fast: bool = False) -> dict:
    from playwright.sync_api import sync_playwright

    results: list[dict] = []
    with sync_playwright() as pw:
        try:
            browser = browser_launch.launch(pw.chromium, tag="walkthrough-still")
        except Exception as exc:  # noqa: BLE001
            msg = (f"could not launch chromium ({exc}); run `uv run --extra browser python -m "
                   "playwright install chromium` in the canopy runtime")
            for shot in shots:
                results.append(_empty_result(shot, {"kind": "browser_launch_failed", "message": msg}))
            return {"ok": False, "shots": results}
        try:
            for shot in shots:
                if fail_fast and results and not results[-1]["ok"]:
                    results.append(_empty_result(shot, {"kind": "skipped",
                                                        "message": "an earlier shot failed (--fail-fast)"}))
                    continue
                results.append(run_shot(browser, shot))
        finally:
            browser.close()
    return {"ok": all(r["ok"] for r in results), "shots": results}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m scripts.walkthrough.still",
                                 description="Capture guarded still screenshots of web pages.")
    ap.add_argument("--shots", required=True, help="JSON array of shot objects")
    ap.add_argument("--report", required=True, help="where to write the JSON report")
    ap.add_argument("--storage-state", help="Playwright storage_state JSON for shots that name none")
    ap.add_argument("--fail-fast", action="store_true", help="skip the remaining shots after a failure")
    try:
        args = ap.parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    try:
        if args.storage_state and not os.path.isfile(args.storage_state):
            raise UsageError(f"--storage-state {args.storage_state!r} does not exist")
        try:
            raw = json.loads(Path(args.shots).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise UsageError(f"cannot read --shots {args.shots}: {exc}") from exc
        shots = validate_shots(raw, default_storage_state=args.storage_state)
    except UsageError as exc:
        print(f"still: usage error: {exc}", file=sys.stderr)
        return 2
    report = run_batch(shots, fail_fast=args.fail_fast)
    Path(args.report).parent.mkdir(parents=True, exist_ok=True)
    Path(args.report).write_text(json.dumps(report, indent=2), encoding="utf-8")
    for r in report["shots"]:
        line = f"{'ok  ' if r['ok'] else 'FAIL'} {r['id']}"
        if r["error"]:
            line += f"  [{r['error']['kind']}] {r['error']['message']}"
        print(line, file=sys.stderr)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
