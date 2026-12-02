"""Which requests a bearer token rides on, and which frames are a page's content.

One copy, read by every browser driver that signs in to canopy-web with a token
(``scripts/walkthrough/record_video.py``, ``scripts/first_use/walk.py``) and every one
that reads or searches a page's frames (``_lib/orchestrator.py``, ``_lib/targets.py``).
Hand-kept copies of these lists drift apart; add a path here, not in a caller.

The rule: a bearer goes only where a signed-in browser sends its cookie: the page's
own origin, minus static files and the sandboxed documents canopy-web serves without
auth. Never ``extra_http_headers``, which hands the token to every host a page loads
(fonts, CDNs).

Stdlib only: ``plugins/canopy/hooks/first_use_gate.py`` execs ``walk.py`` outside the
browser runtime.

Hal keeps a copy of ``NO_AUTH_PATHS`` in ``bin/_verify_link.py`` (a different repo);
this module is the source of truth for it.
"""
from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

#: Paths a signed-in browser loads without its credential: static files and the
#: sandboxed documents canopy-web serves without auth.
NO_AUTH_PATHS = ("/assets/", "/dynamic-views/", "/mcp-apps/", "/app-bundles/")
NO_AUTH_SUFFIXES = (".js", ".mjs", ".css", ".woff", ".woff2", ".png", ".svg", ".jpg", ".webp", ".ico", ".map")
#: canopy-web's chat widget mounts on every page as an iframe: chrome, never content.
WIDGET_FRAME_MARKERS = ("/embed/chat",)


def wants_auth(base_url: str, request_url: str) -> bool:
    """True when ``request_url`` should carry the bearer: same origin (scheme + host +
    port) as ``base_url``, and not a static file or sandboxed document."""
    base, req = urlsplit(base_url), urlsplit(request_url)
    if (req.scheme, req.netloc) != (base.scheme, base.netloc):
        return False
    path = req.path.lower()
    return not (path.startswith(NO_AUTH_PATHS) or path.endswith(NO_AUTH_SUFFIXES))


def is_content_frame(frame: Any, main: Any) -> bool:
    """A child frame a person reads: not the top document, not blank, not the chat widget."""
    url = getattr(frame, "url", "") or ""
    return not (frame is main or not url or url == "about:blank" or any(m in url for m in WIDGET_FRAME_MARKERS))


def content_frames(page: Any) -> list[Any]:
    """The page's content frames, in the page's order (works for the sync and async
    Playwright APIs: both expose ``frames`` and ``main_frame`` as properties). A
    workspace-app page is a shell around one of these."""
    main = getattr(page, "main_frame", None)
    return [fr for fr in list(getattr(page, "frames", None) or []) if is_content_frame(fr, main)]
