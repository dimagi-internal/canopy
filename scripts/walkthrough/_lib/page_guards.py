"""Page guards shared by every still capture: is the TOP document blank, and what
does the whole page (top document + content frames) say.

``orchestrator.frame_texts`` reads only child content frames, so a top-level page
that rendered nothing (a failed bundle, a bare spinner, an empty body) passes it.
:func:`main_document_blank` closes that gap with the same thresholds
(``BLANK_FRAME_CHARS``, ``BLANK_FRAME_MEDIA_MIN_PX``, ``BLANK_FRAME_RECHECK_MS``) and
the same reader script. ``scripts.walkthrough.still`` uses it today; the
``Recorder`` does not yet (adopting it there changes what a DDD render flags).

Duck-typed against Playwright's sync ``Page``: tests pass fakes.
"""
from __future__ import annotations

from typing import Any

from scripts.walkthrough._lib.orchestrator import (
    _FRAME_READ_JS,
    BLANK_FRAME_CHARS,
    BLANK_FRAME_RECHECK_MS,
    frame_texts,
)


def read_main_document(page: Any) -> dict | None:
    """Body text and count of visible media (>= BLANK_FRAME_MEDIA_MIN_PX on both sides,
    iframes included) of the top document. ``None`` when it cannot be read."""
    try:
        got = page.evaluate(_FRAME_READ_JS)
    except Exception:  # noqa: BLE001 — a page mid-navigation cannot be read
        return None
    if isinstance(got, dict):
        text, media = str(got.get("text") or ""), int(got.get("media") or 0)
    else:
        text, media = str(got or ""), 0
    chars = len(text.strip())
    return {"text": text, "chars": chars, "media": media,
            "blank": chars < BLANK_FRAME_CHARS and media == 0}


def main_document_blank(page: Any, *, recheck_ms: int = BLANK_FRAME_RECHECK_MS) -> dict:
    """Read the top document; if it reads blank, wait ``recheck_ms`` and read once more
    (a bundle still mounting is not a failed load). Returns the final reading; an
    unreadable document reads ``blank: False`` with ``unreadable: True`` (best-effort,
    as for frames)."""
    first = read_main_document(page)
    if first is None:
        return {"text": "", "chars": 0, "media": 0, "blank": False, "unreadable": True}
    if not first["blank"]:
        return first
    wait = getattr(page, "wait_for_timeout", None)
    if callable(wait) and recheck_ms > 0:
        try:
            wait(recheck_ms)
        except Exception:  # noqa: BLE001
            pass
    again = read_main_document(page)
    return again if again is not None else first


def page_reading(page: Any, *, recheck_ms: int = BLANK_FRAME_RECHECK_MS) -> dict:
    """The whole page as a person sees it: the top document's reading, every content
    frame's reading (``frame_texts``), and their text joined (top document first)."""
    main = main_document_blank(page, recheck_ms=recheck_ms)
    frames = frame_texts(page, recheck_ms=recheck_ms)
    parts = [main["text"]] + [f["text"] for f in frames]
    return {"main": main, "frames": frames,
            "text": "\n\n".join(p for p in parts if p and p.strip())}


def text_expectation_error(text: str, expect: list[str] | None,
                           forbid: list[str] | None) -> dict | None:
    """``None`` when every ``expect`` string is in ``text`` and no ``forbid`` string is;
    otherwise ``{kind, message, missing|found}`` for the first rule broken
    (expected strings are checked first)."""
    missing = [s for s in expect or () if s not in text]
    if missing:
        return {"kind": "expected_missing", "missing": missing,
                "message": "expected text not on the page: " + "; ".join(repr(s) for s in missing)}
    found = [s for s in forbid or () if s in text]
    if found:
        return {"kind": "forbidden_text", "found": found,
                "message": "forbidden text on the page: " + "; ".join(repr(s) for s in found)}
    return None
