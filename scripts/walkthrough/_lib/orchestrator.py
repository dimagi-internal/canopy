"""High-level recording orchestrator with overridable hooks.

Before this module the per-scene recording loop lived inside
``record_video.main()`` — one 116-line function that opened the browser, loaded
cookies, iterated scenes, and shelled out to ffmpeg. To change the per-scene
nav strategy (e.g. "skip nav when the URL hasn't changed, to preserve JS state
between scenes") you had to fork the entire orchestrator. The
``microplans-10-wards`` recording needed exactly that change and ended up
hand-written into a one-off script.

Now :class:`Recorder` owns the per-scene + per-action loop with five hooks:

- :meth:`Recorder.goto_for_scene` — decide where to navigate (or whether to stay)
- :meth:`Recorder.before_scene` / :meth:`Recorder.after_scene` — bracket a scene
- :meth:`Recorder.before_action` / :meth:`Recorder.after_action` — bracket an action

Override any subset to customise. ``record_video.py`` instantiates a base
:class:`Recorder`; specialised scripts subclass for behaviour like skip-nav
(see :class:`SkipSameUrlRecorder`) without re-implementing the loop.

The orchestrator does NOT own the browser lifecycle — that's the CLI's job. A
:class:`Recorder` takes a Playwright :class:`Page` in :meth:`run` and writes to
its :class:`RunReport`. Easy to drive from a test that hands in a mocked Page.

**Per-scene snapshots.** Pass ``snapshot_dir=Path(...)`` to capture a steady-state
PNG + ``document.body.innerText`` JSON per scene. The capture moment is after
the action loop AND the scene's ``final_hold_ms`` — all scripted actions have
run, the post-action settle and final hold have fired, and the next scene is
about to navigate; full-page captures scroll to top (and restore) so sticky
headers paint at the document top, with the bounce masked by the crossfade.
That's the same frame the deck's screenshot strip lifts; downstream judges
(``canopy:walkthrough`` eval, ``ddd-concept-eval``) read these files directly
instead of re-driving the page. Action-empty scenes (the narrative-only back-
half of a long spec) are skipped by default — they have nothing the cursor
could change between init and final, so the snapshot would just duplicate the
previous scene's. Pass ``snapshot_empty_scenes=True`` to override.
"""

from __future__ import annotations

import base64
import dataclasses
import fnmatch
import json
import time
from pathlib import Path
from typing import Any

from playwright.sync_api import Page

# A freeze-frame crossfade that hides the white flash a browser paints during
# navigation. We screenshot the outgoing scene, then on the incoming page lay
# that frame over the viewport at max z-index and fade it out once the new page
# is visually ready (its ``load`` event, or a safety cap). Without this, the
# continuous recording shows a jarring white blink between every scene.
_CROSSFADE_JS = r"""
(img) => {
  try {
    var o = document.createElement('div');
    o.setAttribute('data-wt-xfade', '1');
    o.style.cssText = 'position:fixed;inset:0;z-index:2147483647;pointer-events:none;'
      + 'opacity:1;transition:opacity 420ms ease;background:#ffffff center center / cover no-repeat';
    o.style.backgroundImage = 'url(' + img + ')';
    (document.body || document.documentElement).appendChild(o);
    var done = false;
    var fade = function () {
      if (done) return; done = true;
      requestAnimationFrame(function () {
        requestAnimationFrame(function () {
          o.style.opacity = '0';
          setTimeout(function () { if (o && o.parentNode) o.parentNode.removeChild(o); }, 520);
        });
      });
    };
    // Fade once the incoming page is visually ready (a beat after load), or a
    // hard safety cap so the overlay can never get stuck covering the scene.
    if (document.readyState === 'complete') { setTimeout(fade, 200); }
    else { window.addEventListener('load', function () { setTimeout(fade, 140); }, { once: true }); }
    setTimeout(fade, 1700);
  } catch (e) {}
}
"""

_VISUAL_CAPTURE_JS = r"""
() => {
  // Geometry + colour capture for the DDD visual lens.
  //
  // Two things a text capture cannot express: whether the element carrying a
  // claim is actually on screen with a non-zero box, and whether its text is
  // legible against what is actually behind it. Both are read from the page
  // the recorder already has open, at the same steady state as the PNG.
  const MAX_ELEMENTS = 4000;

  // --- colours resolved to sRGB triples -----------------------------------
  // Chromium returns whatever colour space the author wrote (oklch, color(),
  // rgb()). Painting one pixel is the only conversion that is guaranteed to
  // agree with what the screen shows, and it keeps the Python lens pure
  // arithmetic over integers.
  const cvs = document.createElement('canvas');
  cvs.width = cvs.height = 1;
  const ctx = cvs.getContext('2d', { willReadFrequently: true });
  const colourCache = new Map();
  function toRGBA(css) {
    if (!css) return null;
    if (colourCache.has(css)) return colourCache.get(css);
    let out = null;
    try {
      ctx.clearRect(0, 0, 1, 1);
      ctx.fillStyle = '#000000';
      ctx.fillStyle = css;              // ignored silently if unparseable
      ctx.fillRect(0, 0, 1, 1);
      const d = ctx.getImageData(0, 0, 1, 1).data;
      out = [d[0], d[1], d[2], d[3] / 255];
    } catch (e) { out = null; }
    colourCache.set(css, out);
    return out;
  }

  // --- which utilities actually EXIST -------------------------------------
  // Method: ask the stylesheet, not the computed style.
  // `text-*` / `border-*` fall back to currentColor, so a computed-style probe
  // returns a plausible colour for a utility that was never emitted.
  const defined = new Set();
  let readable = 0, unreadable = 0;
  const walkRules = (list) => {
    for (const rule of Array.from(list || [])) {
      if (rule.selectorText) {
        // Tailwind escapes `:` `/` `.` in selectors (`.md\:flex`, `.w-1\/2`).
        const re = /\.((?:\\.|[-\w -￿])+)/g;
        let m;
        while ((m = re.exec(rule.selectorText)) !== null) {
          defined.add(m[1].replace(/\\(.)/g, '$1'));
        }
      }
      if (rule.cssRules) walkRules(rule.cssRules);   // @media, @supports, @layer
    }
  };
  for (const sheet of Array.from(document.styleSheets || [])) {
    let rules = null;
    try { rules = sheet.cssRules; } catch (e) { rules = null; }
    if (!rules) { unreadable++; continue; }
    readable++;
    walkRules(rules);
  }

  // --- per-element measurement --------------------------------------------
  const SKIP_TAGS = new Set(['SCRIPT', 'STYLE', 'TEMPLATE', 'NOSCRIPT', 'META', 'LINK', 'TITLE', 'HEAD', 'BR']);

  function cssPath(el) {
    const parts = [];
    let node = el;
    while (node && node.nodeType === 1 && parts.length < 5) {
      let part = node.tagName.toLowerCase();
      if (node.id) { parts.unshift(part + '#' + node.id); break; }
      const cls = (node.getAttribute('class') || '').trim().split(/\s+/).filter(Boolean).slice(0, 2);
      if (cls.length) part += '.' + cls.join('.');
      parts.unshift(part);
      node = node.parentElement;
    }
    return parts.join('>');
  }

  // Own text only — the direct text children. Scoring every wrapper by its
  // subtree text would report the same string once per ancestor.
  function ownText(el) {
    let out = '';
    for (const node of Array.from(el.childNodes)) {
      if (node.nodeType === 3) out += node.nodeValue;
    }
    return out.replace(/\s+/g, ' ').trim();
  }

  // The background a reader actually sees behind this text: the nearest
  // ancestor with a non-transparent background-color. `bg_from: "default"`
  // means nothing in the chain painted one.
  function effectiveBackground(el) {
    let node = el;
    let hasImage = false;
    while (node && node.nodeType === 1) {
      const cs = getComputedStyle(node);
      if (cs.backgroundImage && cs.backgroundImage !== 'none') hasImage = true;
      const rgba = toRGBA(cs.backgroundColor);
      if (rgba && rgba[3] > 0.05) {
        return { rgb: rgba.slice(0, 3), from: node === el ? 'self' : 'ancestor', hasImage };
      }
      node = node.parentElement;
    }
    return { rgb: [255, 255, 255], from: 'default', hasImage };
  }

  const elements = [];
  let truncated = false;
  const all = document.body ? document.body.querySelectorAll('*') : [];

  // --- floating layers (DDD-2 pre-judge lint) ------------------------------
  // A fixed / sticky element paints over whatever scrolls beneath it: the labs
  // "Ask an agent" pill covering footer text and a chart was a visual_polish=2
  // floor on ACE noora for five iterations. Know which elements float, and which
  // elements live INSIDE one (a floater's own label is not covered by itself).
  const floating = new Set();
  for (const el of Array.from(all)) {
    const pos = getComputedStyle(el).position;
    if (pos === 'fixed' || pos === 'sticky') floating.add(el);
  }
  function inFloating(el) {
    let node = el.parentElement;
    while (node && node !== document.body) {
      if (floating.has(node)) return true;
      node = node.parentElement;
    }
    return false;
  }

  for (const el of Array.from(all)) {
    if (elements.length >= MAX_ELEMENTS) { truncated = true; break; }
    if (SKIP_TAGS.has(el.tagName)) continue;
    if (el.namespaceURI && el.namespaceURI.indexOf('svg') !== -1) continue;

    const classes = (el.getAttribute('class') || '').trim().split(/\s+/).filter(Boolean);
    const text = ownText(el);
    if (!classes.length && !text) continue;   // nothing to say about it

    const cs = getComputedStyle(el);
    const rect = el.getBoundingClientRect();
    const fg = toRGBA(cs.color);

    // Method note 1 again, applied to the SYMPTOM: is this element's colour
    // exactly what it would have inherited? That is what a purged `text-*`
    // looks like, and it is not visible from the class list alone.
    let colourIsInherited = false;
    if (el.parentElement) {
      colourIsInherited = getComputedStyle(el.parentElement).color === cs.color;
    }

    const entry = {
      path: cssPath(el),
      tag: el.tagName.toLowerCase(),
      classes: classes,
      w: Math.round(rect.width * 10) / 10,
      h: Math.round(rect.height * 10) / 10,
      display: cs.display,
      visibility: cs.visibility,
      opacity: cs.opacity,
      aria_hidden: el.getAttribute('aria-hidden') === 'true',
      color_is_inherited: colourIsInherited,
      // Viewport coordinates of the box, the same frame as the PNG (DDD-2 lint:
      // occlusion, text off the right edge).
      x: Math.round(rect.left * 10) / 10,
      y: Math.round(rect.top * 10) / 10,
    };
    if (floating.has(el)) {
      entry.position = cs.position;
      entry.z_index = cs.zIndex;
      entry.label = ((el.innerText || el.getAttribute('aria-label') || '') + '').replace(/\s+/g, ' ').trim().slice(0, 80);
    } else if (inFloating(el)) {
      entry.in_floating = true;
    }
    // Content wider than its box: clipped (overflow hidden/clip), scrolled away
    // (auto/scroll), or cut with an ellipsis. innerText still holds the whole
    // string, so no text lens can see it — "AT PAYMENT FLO…" on noora.
    if (el.scrollWidth > el.clientWidth + 1 && el.clientWidth > 0) {
      entry.scroll_w = el.scrollWidth;
      entry.client_w = el.clientWidth;
      entry.overflow_x = cs.overflowX;
      if (cs.textOverflow === 'ellipsis') entry.text_overflow = 'ellipsis';
    }
    const clamp = cs.webkitLineClamp || cs.getPropertyValue('-webkit-line-clamp');
    if (clamp && clamp !== 'none' && el.scrollHeight > el.clientHeight + 1) entry.line_clamped = true;
    if (text) {
      const bg = effectiveBackground(el);
      entry.text = text.slice(0, 160);
      entry.color_raw = cs.color;
      entry.color_rgb = fg ? fg.slice(0, 3) : null;
      entry.bg_rgb = bg.rgb;
      entry.bg_from = bg.from;
      entry.bg_has_image = bg.hasImage;
      entry.font_px = parseFloat(cs.fontSize) || 0;
      entry.font_weight = parseFloat(cs.fontWeight) || 400;
      // First family in the stack: what the product LINT checks against the
      // repo's design fonts (scripts.ddd.product_lint).
      entry.font_family = (cs.fontFamily || '').split(',')[0].trim().replace(/^["']|["']$/g, '');
    }
    elements.push(entry);
  }

  return {
    defined_class_selectors: Array.from(defined),
    stylesheets_readable: readable > 0,
    readable_stylesheets: readable,
    unreadable_stylesheets: unreadable,
    elements_truncated: truncated,
    elements: elements,
    viewport: [window.innerWidth, window.innerHeight],
    doc_scroll_w: document.documentElement.scrollWidth,
    doc_client_w: document.documentElement.clientWidth,
  };
}
"""


from urllib.parse import urlparse

from .auth_scope import content_frames
from .config import RecorderConfig, apply_scene_pace
from .recorder import execute_action
from .results import ActionResult, RunReport, SessionExpiredError
from .urls import normalize_url as _normalize_url

# Late-binding ``${var}`` resolution lives in the neutral narrative substrate
# (single source of the placeholder syntax). Imported defensively — the
# recorder is built to run in minimal portable installs that may not have
# scripts.narrative on PYTHONPATH; a missing import degrades to "no late
# binding" (resolve_string is identity), matching the pre-capture behavior.
try:
    from scripts.narrative.substitution import has_unresolved, resolve_string
except Exception:  # pragma: no cover — portable-install fallback
    import sys as _sys

    print(
        "WARNING: scripts.narrative.substitution not importable — late-binding "
        "${var} resolution is DISABLED (resolve_string=identity, "
        "has_unresolved=False); capture-bound scene URLs will film as literal "
        "${...}. Entry points must put the canopy repo root on sys.path "
        "BEFORE importing _lib.orchestrator.",
        file=_sys.stderr,
    )

    def resolve_string(text, variables):  # type: ignore[no-redef]
        return text

    def has_unresolved(text):  # type: ignore[no-redef]
        return False

# Action kinds that EFFECT a state change (vs. only moving the camera). A scene
# with ≥1 of these is one where a before/after frame pair tells the judge what
# CHANGED. Kept in sync with the recorder vocabulary; defined locally so the
# orchestrator has no scripts.ddd dependency. (scripts.ddd.spec_qa and
# scripts.walkthrough._lib.results carry the same set for their own gates.)
_EFFECTING_ACTION_KINDS: frozenset[str] = frozenset(
    {"click", "click_menu", "fill", "select", "type", "press", "draw", "map_click", "upload"}
)


def _scene_has_effecting_action(scene: dict) -> bool:
    """True if the scene scripts ≥1 effecting action (worth a before/after pair)."""
    for action in scene.get("actions") or []:
        kind = action.get("kind") if isinstance(action, dict) else getattr(action, "kind", None)
        if kind in _EFFECTING_ACTION_KINDS:
            return True
    return False


# Path segments that mean "you are being asked to sign in". Matched per-segment
# (not substring) so a legitimate page like /docs/login-guide or /blog/signing
# is never mistaken for an auth bounce.
_AUTH_PATH_SEGMENTS = frozenset(
    {"login", "log-in", "signin", "sign-in", "sso", "authorize", "authenticate"}
)


def _looks_like_auth_url(url: str) -> bool:
    """True when ``url``'s PATH names a sign-in / consent page."""
    if not url:
        return False
    try:
        segments = [seg for seg in urlparse(url).path.lower().split("/") if seg]
    except Exception:
        return False
    return any(seg in _AUTH_PATH_SEGMENTS for seg in segments)




#: A visible frame at least this big with less text than BLANK_FRAME_CHARS and no
#: visual content rendered nothing a person could see: a failed load, a refused
#: bridge, a spinner.
BLANK_FRAME_MIN_PX = 200
BLANK_FRAME_CHARS = 20
#: A canvas, image, video, svg or embed at least this big on both sides is content: a
#: map, a chart, a video player and an image gallery carry little or no text.
BLANK_FRAME_MEDIA_MIN_PX = 48
#: A frame that reads blank is read once more after this pause before it counts: a
#: bundle still mounting is not a failed load.
BLANK_FRAME_RECHECK_MS = 1500

_FRAME_READ_JS = """() => {
  const minPx = %d;
  const text = (document.body && document.body.innerText) || '';
  let media = 0;
  for (const el of document.querySelectorAll('canvas, img, video, svg, picture, object, embed, iframe')) {
    const r = el.getBoundingClientRect();
    if (r.width >= minPx && r.height >= minPx) media += 1;
  }
  return { text, media };
}""" % BLANK_FRAME_MEDIA_MIN_PX


def blank_frame_allowed(url: str, allow: list[str] | tuple[str, ...] | None) -> bool:
    """True when ``url`` matches an entry of the spec's ``capture.allow_blank_frames``:
    a glob (``fnmatch``, when the entry holds ``*`` / ``?`` / ``[``) or a substring."""
    for entry in allow or ():
        if any(c in entry for c in "*?[") and fnmatch.fnmatchcase(url, entry):
            return True
        if entry and entry in url:
            return True
    return False


def _read_frame(fr: Any) -> dict | None:
    try:
        got = fr.evaluate(_FRAME_READ_JS)
        box = fr.frame_element().bounding_box() or {}
    except Exception:  # noqa: BLE001 — capture is best-effort
        return None
    if isinstance(got, dict):
        text, media = str(got.get("text") or ""), int(got.get("media") or 0)
    else:  # a reader that returns bare text
        text, media = str(got or ""), 0
    w, h = int(box.get("width") or 0), int(box.get("height") or 0)
    chars = len(text.strip())
    return {"url": fr.url, "text": text, "chars": chars, "width": w, "height": h, "media": media,
            "blank": w >= BLANK_FRAME_MIN_PX and h >= BLANK_FRAME_MIN_PX
            and chars < BLANK_FRAME_CHARS and media == 0}


def frame_texts(page: Any, *, allow_blank: list[str] | tuple[str, ...] | None = None,
                recheck_ms: int = BLANK_FRAME_RECHECK_MS) -> list[dict]:
    """Text of every content frame on the page (not the top document, not the chat
    widget), with its size, its count of visible media, and whether it rendered blank.

    A frame is blank only when it is big, nearly textless AND shows no canvas / image /
    video / svg / embed, after one re-read ``recheck_ms`` later. A frame whose URL the
    spec allows (``capture.allow_blank_frames``) is never blank; it records
    ``blank_allowed: true``. Best-effort: a frame that cannot be read (cross-origin,
    detached) is skipped."""
    frames = content_frames(page)
    reads = [(fr, _read_frame(fr)) for fr in frames]
    reads = [(fr, r) for fr, r in reads if r is not None]
    for _, r in reads:
        if r["blank"] and blank_frame_allowed(r["url"], allow_blank):
            r["blank"], r["blank_allowed"] = False, True
    if any(r["blank"] for _, r in reads):
        wait = getattr(page, "wait_for_timeout", None)
        if callable(wait) and recheck_ms > 0:
            try:
                wait(recheck_ms)
            except Exception:  # noqa: BLE001
                pass
        for i, (fr, r) in enumerate(reads):
            if r["blank"]:
                again = _read_frame(fr)
                if again is not None:
                    reads[i] = (fr, again)
    return [r for _, r in reads]

class Recorder:
    """Run a sequence of scenes against a Playwright Page.

    Subclass to customise navigation, scene/action bracketing, or how scenes
    are loaded. The default behaviour matches the pre-refactor ``record_video``
    loop: each scene navigates to its ``url`` (overwriting any prior page state),
    then runs its ``actions`` list, then holds for ``final_hold_ms``.
    """

    def __init__(
        self,
        *,
        config: RecorderConfig | None = None,
        base_url: str = "",
        report: RunReport | None = None,
        snapshot_dir: Path | None = None,
        snapshot_empty_scenes: bool = False,
        capture_action_frames: bool = False,
        default_viewport: dict[str, int] | None = None,
        variables: dict[str, Any] | None = None,
        identities: dict[str, list[dict]] | None = None,
        identity: str | None = None,
        hook_cwd: Path | str | None = None,
        allow_blank_frames: list[str] | tuple[str, ...] | None = None,
    ) -> None:
        self.config = config or RecorderConfig()
        # The spec's ``capture.allow_blank_frames``: content-frame URLs (glob or
        # substring) a snapshot never records as blank.
        self.allow_blank_frames: list[str] = list(allow_blank_frames or [])
        # Where a scene's ``before:`` hook runs — the same cwd as the spec's
        # ``setup.command`` (the git toplevel holding the spec). None = the
        # recorder's own cwd (ad-hoc/test callers).
        self.hook_cwd: Path | None = Path(hook_cwd) if hook_cwd else None
        # persona -> that persona's session cookies, minted OFF CAMERA before
        # recording began (see scripts.walkthrough.identities). A scene declaring
        # ``persona:`` is switched into that identity before its nav, so a
        # multi-persona narrative never films a login form.
        #
        # This exists because the recorder records ONE Playwright context and a
        # context's video cannot be paused: any auth performed on the page is on
        # the film by construction. The apps that needed it had a dev-only
        # persona switch endpoint that is (correctly) a hard 403 in production,
        # so the only prod-capable alternative was four logins on camera per
        # narrative. Cookies transfer instead — the identity changes between two
        # frames of ordinary navigation.
        self.identities: dict[str, list[dict]] = dict(identities) if identities else {}
        self._identity: str | None = identity
        self.base_url = (base_url or "").rstrip("/")
        self.report = report or RunReport()
        # LIVE late-binding ``${var}`` map, seeded from setup outputs. A
        # ``capture`` action extends it DURING the render; scene urls and action
        # target/value are resolved against it lazily, right before they run, so
        # an id minted on camera in an earlier scene flows into a later one. The
        # CLI seeds this with setup.outputs (the vars known before filming);
        # ad-hoc/test callers get an empty map (no late binding needed).
        self.variables: dict[str, Any] = dict(variables) if variables else {}
        # When set, ``take_snapshot`` fires at each scene's steady state and
        # writes ``scene_<N>.png`` + ``scene_<N>_page_text.json``. The directory
        # is created lazily on the first snapshot.
        self.snapshot_dir: Path | None = Path(snapshot_dir) if snapshot_dir else None
        self.snapshot_empty_scenes = snapshot_empty_scenes
        # Which render each snapshot came from.
        #
        # Iterations of a narrative reuse one run dir, so a re-render OVERWRITES
        # the snapshots a judge may still be reading. That yields a verdict
        # scored against a mixture of two iterations, whose findings describe
        # scenes that have been replaced — a whole judge cycle spent, and only
        # a prose/frame mismatch would reveal it.
        # Stamping every page-text dump makes the mixture detectable instead of
        # silent; see scripts/ddd/snapshot_consistency.py.
        self.render_id = f"{int(time.time() * 1000):x}"
        # Records the indices snapshotted, in order. Useful in tests +
        # downstream tooling that wants to enumerate captured scenes without
        # rescanning the directory. Tracks the CANONICAL end-frame
        # (``scene_<N>.png``) only — the optional before-frames live in
        # ``before_frames_taken`` so back-compat consumers of ``snapshots_taken``
        # are unchanged.
        self.snapshots_taken: list[int] = []
        # When True, a scene with ≥1 EFFECTING action also captures a BEFORE
        # frame (``scene_<N>_before.png``) right before its action loop, so a
        # judge can see the state CHANGE the actions produced (the canonical
        # ``scene_<N>.png`` is the after/end frame). Default off → single-frame
        # capture exactly as before.
        self.capture_action_frames = bool(capture_action_frames)
        # Indices for which a before-frame PNG was written, in order. Separate
        # from ``snapshots_taken`` (which stays the canonical end-frame list).
        self.before_frames_taken: list[int] = []
        # Scenes whose canonical ``scene_<N>.png`` was written MID-scene by an
        # explicit ``snapshot`` action (so the judged frame is a chosen moment —
        # e.g. an AI-result panel — not the scene's end frame). ``take_snapshot``
        # skips the end-frame for these so the explicit capture stays canonical.
        self._explicit_snapshot_scenes: set[int] = set()
        # Full-page screenshots attempted so far. ``_film_capture`` diffs it
        # around a capture call to learn whether a full-page paint (which the
        # video films as a shrunken page on grey) actually happened.
        self._full_page_captures = 0
        # Spec-level viewport — restored after any per-scene viewport override.
        # None → no restore (tests / callers that don't track viewport at all).
        self.default_viewport: dict[str, int] | None = (
            dict(default_viewport) if default_viewport else None
        )
        # Tracks the currently-applied viewport so we only call
        # ``page.set_viewport_size`` when it actually changes — avoids
        # gratuitous resize events on every scene.
        self._current_viewport: dict[str, int] | None = (
            dict(default_viewport) if default_viewport else None
        )
        # The recording timeline's zero point (time.monotonic()). The CLI sets
        # this right after ``context.new_page()`` — the moment Playwright's
        # video capture starts — so per-scene ``start_seconds`` offsets line up
        # with the produced mp4 (the webm is re-encoded 1:1). When unset (ad-hoc
        # callers / tests), it defaults lazily to the first scene's start, so
        # offsets are still internally consistent.
        self.recording_epoch: float | None = None

    # ---- hooks (override these) -----------------------------------------

    def goto_for_scene(self, scene: dict, current_url: str | None) -> str | None:
        """Return the absolute URL to navigate to, or ``None`` to stay put.

        Default: always navigate to the scene's ``url`` if it has one.
        Subclasses override to add "skip nav when URL hasn't changed" or
        "never nav, the previous scene's actions already moved us".

        Late binding: the url is resolved against the LIVE ``${var}`` map
        (``self.variables``) right here, at scene start — so a var an EARLIER
        scene captured on camera resolves now. If a placeholder is STILL
        unresolved (no setup output, no earlier capture bound it), we refuse to
        navigate (return ``None``) rather than film a literal ``/x/${id}/`` URL
        — the recorder stays on the previous page and the run report shows the
        missing capture.
        """
        url = scene.get("url")
        if not url:
            return None
        url = resolve_string(url, self.variables)
        if has_unresolved(url):
            print(f"  ! scene url still has an unresolved ${{var}}: {url!r} — not navigating")
            return None
        return url if url.startswith("http") else self.base_url + url

    def run_before_hook(self, scene: dict, idx: int | None) -> dict | None:
        """Run the scene's ``before:`` hook (see ``_lib.scene_hooks``), if any.

        Raises ``SceneHookError`` on failure — the render must stop rather than
        film a scene whose world never changed."""
        if not scene.get("before"):
            return None
        from scripts.walkthrough._lib.scene_hooks import run_scene_hook

        started = time.monotonic()
        provenance = run_scene_hook(
            scene.get("before"),
            scene_index=idx,
            variables=self.variables,
            cwd=self.hook_cwd,
            resolve=resolve_string,
        )
        if provenance is not None:
            self.report.scene_hooks.append(provenance)
            if self.recording_epoch is not None:
                self.report.record_load_wait(
                    scene_index=idx,
                    start_seconds=started - self.recording_epoch,
                    duration_seconds=time.monotonic() - started,
                    target="before-hook",
                )
        return provenance

    def apply_scene_identity(self, page: Page, scene: dict) -> str | None:
        """Switch to this scene's ``persona`` off camera. Returns the persona applied.

        A no-op unless the CLI supplied an ``identities`` map (spec ``auth.type:
        form``) AND the scene names a persona that differs from the one already
        loaded. Called before the scene's nav so the page renders already signed
        in — the viewer sees a navigation, not an authentication.

        Cookie swap rather than a scripted login, because a login is *visible*:
        the recorded context's video starts with the page and cannot be paused,
        so anything performed on that page is in the deliverable. The cookies
        come from a throwaway context that was never recorded.

        Unknown personas are ignored rather than fatal: ``persona`` is a
        narrative field that predates this feature and most specs set it purely
        as a label, so treating an unmapped value as an error would break every
        one of them.
        """
        persona = (scene.get("persona") or "").strip()
        if not persona or not self.identities or persona == self._identity:
            return None
        cookies = self.identities.get(persona)
        if not cookies:
            return None
        context = page.context
        context.clear_cookies()
        context.add_cookies(cookies)
        self._identity = persona
        print(f"  · identity → {persona}  (off camera; cookie swap, no login filmed)")
        return persona

    def before_scene(self, scene: dict) -> None:
        """Hook fired before a scene starts (after any nav settle)."""

    def after_scene(self, scene: dict, scene_results: list[ActionResult]) -> None:
        """Hook fired after a scene's actions finish."""

    def before_action(self, scene: dict, action: dict) -> None:
        """Hook fired before each action runs."""

    def after_action(self, scene: dict, action: dict, result: ActionResult) -> None:
        """Hook fired after each action runs (success or failure)."""

    def _film_capture(self, scene_index: int, kind: str, capture) -> None:
        """Run a per-scene ``capture()`` and record its footage span if it filmed
        a full-page screenshot.

        A full-page ``page.screenshot`` resizes the live viewport for the
        beyond-viewport paint (after a scroll-to-top), and the video recorder
        films it: the page shrinks onto a grey canvas for ~1.5 s at the scene
        boundary (ddd-video-judge flags it critical, in cut after
        cut). The capture cannot be taken off the filmed page (the frame must be
        THIS page's state), so instead its span lands in
        ``RunReport.capture_spans`` and the emitter cuts it out of the footage.
        Viewport captures don't resize anything and record no span.
        """
        before = self._full_page_captures
        start = time.monotonic()
        try:
            capture()
        finally:
            if self._full_page_captures != before and self.recording_epoch is not None:
                self.report.record_capture_span(
                    scene_index=scene_index,
                    start_seconds=start - self.recording_epoch,
                    duration_seconds=time.monotonic() - start,
                    kind=kind,
                )

    def take_before_frame(self, page: Page, scene: dict, scene_index: int) -> None:
        """Capture a BEFORE frame for an action scene, pre-action-loop.

        Writes ``scene_<scene_index>_before.png`` so a judge can compare the
        page's state BEFORE the scene's effecting actions ran against the
        canonical ``scene_<scene_index>.png`` (the after/end frame). No-op
        unless ``capture_action_frames`` is on AND the scene has ≥1 effecting
        action. Records the index in ``before_frames_taken`` (NOT
        ``snapshots_taken``, which stays the canonical end-frame list). Writes
        no page_text — the end-frame's text dump is the per-scene anchor; the
        before-frame is purely visual evidence of the change.
        """
        if self.snapshot_dir is None or not self.capture_action_frames:
            return
        if not _scene_has_effecting_action(scene):
            return
        self.snapshot_dir.mkdir(parents=True, exist_ok=True)
        png_path = self.snapshot_dir / f"scene_{scene_index}_before.png"
        if self._capture_scene_png(page, scene, png_path, scene_index):
            self.before_frames_taken.append(scene_index)
            print(f"  · before-frame scene_{scene_index}_before.png")

    def _capture_scene_png(
        self, page: Page, scene: dict, png_path: Path, scene_index: int
    ) -> bool:
        """Screenshot the current page to ``png_path`` with the scroll-to-top +
        settle-retry correction shared by every per-scene capture. Returns True
        on success. Factored out of ``take_snapshot`` so before/after frames
        share one capture path."""
        full_page = scene.get("full_page")
        full_page = True if full_page is None else bool(full_page)
        scroll_y = 0
        if full_page:
            try:
                scroll_y = int(page.evaluate("() => window.scrollY") or 0)
                if scroll_y:
                    page.evaluate("() => window.scrollTo(0, 0)")
                    page.wait_for_timeout(200)
            except Exception:  # noqa: BLE001 — capture correction is best-effort
                scroll_y = 0
        png_ok = self._screenshot_with_settle_retry(
            page, png_path, scene_index, full_page=full_page
        )
        if full_page and scroll_y:
            try:
                page.evaluate(f"() => window.scrollTo(0, {scroll_y})")
                page.wait_for_timeout(120)
            except Exception:  # noqa: BLE001
                pass
        return png_ok

    def take_snapshot(self, page: Page, scene: dict, scene_index: int) -> None:
        """Capture a per-scene PNG + page-text JSON at this scene's steady state.

        Called after the action loop and ``final_hold_ms`` — the last
        action's ``post_*_settle`` and the final hold have fired, and the next
        scene is about to navigate away. Action-empty scenes (the narrative-only back half of a long
        spec) are skipped unless ``snapshot_empty_scenes=True`` — there's
        nothing to capture between init and final that a previous-scene
        snapshot didn't already record.

        Files are named ``scene_<scene_index>.png`` and
        ``scene_<scene_index>_page_text.json`` so a ``--scene 3`` partial run
        produces ``scene_3.*``, not ``scene_1.*`` — matches the deck +
        actionability eval indexing. This is the canonical (after/end) frame;
        when ``capture_action_frames`` is on, the matching BEFORE frame
        (``scene_<N>_before.png``) was written by ``take_before_frame`` before
        the action loop.

        Overridable: subclasses can switch to viewport-only screenshots,
        write to S3, or grab additional artifacts (network HAR, ARIA tree)
        without re-implementing the steady-state gating.
        """
        if self.snapshot_dir is None:
            return
        if scene_index in self._explicit_snapshot_scenes:
            # An explicit ``snapshot`` action already wrote the canonical
            # ``scene_<N>.png`` mid-scene (a chosen moment). Don't overwrite it
            # with the scene's end frame.
            return
        has_actions = bool(scene.get("actions") or [])
        if not has_actions and not self.snapshot_empty_scenes:
            return
        self.snapshot_dir.mkdir(parents=True, exist_ok=True)
        png_path = self.snapshot_dir / f"scene_{scene_index}.png"
        text_path = self.snapshot_dir / f"scene_{scene_index}_page_text.json"
        # Per-scene capture mode. Default is a full-page screenshot. Scenes whose
        # page is a tall TABLE + a map/chart (e.g. a plan-review page) set
        # ``full_page: false`` so the snapshot is just the viewport — the map/chart
        # is the hero instead of a sliver atop a 16,000px strip. A full-viewport
        # map page (e.g. the group overlay map) captures fine either way; this only
        # matters for table-dominant pages. WebGL/Mapbox itself renders + composites
        # correctly under the SwiftShader launch flags (see record_video.py) given a
        # long enough settle for tiles to paint — no special capture path needed.
        full_page = scene.get("full_page")
        full_page = True if full_page is None else bool(full_page)
        # Sticky-header artifact guard: Chromium's beyond-viewport capture
        # paints position:sticky/fixed elements at the LIVE scroll offset, so
        # a scene that ends scrolled down gets its navbar stamped mid-image
        # and a bar-less, clipped document top. Scroll to top for the capture
        # and restore after — capture runs post-final-hold, so the bounce sits
        # at the scene boundary under the crossfade. Viewport captures
        # (full_page: false) show the live viewport and need no correction.
        scroll_y = 0
        if full_page:
            try:
                scroll_y = int(page.evaluate("() => window.scrollY") or 0)
                if scroll_y:
                    page.evaluate("() => window.scrollTo(0, 0)")
                    page.wait_for_timeout(200)
            except Exception:  # noqa: BLE001 — capture correction is best-effort
                scroll_y = 0
        png_ok = self._screenshot_with_settle_retry(page, png_path, scene_index, full_page=full_page)
        if full_page and scroll_y:
            try:
                page.evaluate(f"() => window.scrollTo(0, {scroll_y})")
                page.wait_for_timeout(120)
            except Exception:  # noqa: BLE001
                pass
        try:
            inner_text = page.evaluate("() => document.body && document.body.innerText || ''")
        except Exception as e:  # noqa: BLE001
            print(f"  ! snapshot page-text failed for scene {scene_index}: {e}")
            inner_text = ""
        frames = frame_texts(page, allow_blank=self.allow_blank_frames)
        payload = {
            "scene_index": scene_index,
            "url": getattr(page, "url", "") or "",
            "title": scene.get("title", f"Scene {scene_index}"),
            # The page's own text plus every content frame's: a workspace-app page is a
            # shell around its bundle's iframe, and lenses reading only the shell saw nothing.
            "page_text": "\n".join([inner_text, *(f["text"] for f in frames if f["text"])]),
            "frames": [{k: f[k] for k in ("url", "chars", "width", "height", "media", "blank", "blank_allowed")
                        if k in f} for f in frames],
            "render_id": self.render_id,
        }
        # Always write the text dump so downstream judges have at least one
        # input per scene — even when the screenshot path failed (WebGL/Mapbox
        # pages hang ``Page.captureScreenshot`` in headless and the retry
        # exhausted). The text dump is what feeds visual-judge's anchor text;
        # losing the PNG degrades the eval but losing the text removes the
        # scene from the input entirely.
        text_path.write_text(json.dumps(payload, indent=2))
        # Geometry + colour for the visual lens. Same frame, same
        # steady state, same scene index as the PNG and the text dump.
        self.take_visual_capture(page, scene_index)
        # What the scene is ABOUT — its action targets and narrated elements,
        # with their DOM text and frame boxes — so DDD's judge scope can tell a
        # change to the scene's subject from a change elsewhere on a shared
        # template.
        self.take_region_capture(page, scene, scene_index, full_page=full_page)
        if png_ok:
            self.snapshots_taken.append(scene_index)
            print(f"  · snapshot scene_{scene_index}.png + scene_{scene_index}_page_text.json")
        else:
            print(f"  · snapshot scene_{scene_index}_page_text.json (PNG failed after retry)")

    def take_region_capture(
        self, page: Page, scene: dict, scene_index: int, *, full_page: bool
    ) -> bool:
        """Write ``scene_<N>_regions.json`` (see :mod:`scripts.walkthrough._lib.regions`).

        Best-effort: on any failure no file is written and the DDD judge scope
        falls back to comparing the whole frame — never a render failure.
        """
        if self.snapshot_dir is None:
            return False
        from scripts.walkthrough._lib import regions

        try:
            capture = regions.capture(
                page,
                scene,
                full_page=full_page,
                resolve=lambda s: resolve_string(s, self.variables),
            )
        except Exception as e:  # noqa: BLE001 — never fail a recording over a lens input
            print(f"  ! region capture failed for scene {scene_index}: {e}")
            return False
        if not capture:
            return False
        capture = {"scene_index": scene_index, "render_id": self.render_id, **capture}
        (self.snapshot_dir / f"scene_{scene_index}_regions.json").write_text(
            json.dumps(capture, indent=1)
        )
        return True

    def take_visual_capture(self, page: Page, scene_index: int) -> bool:
        """Write ``scene_<N>_visual.json`` — geometry + colour for the DDD visual lens.

        Every other per-iteration lens reads TEXT, so none of them can see that
        the element carrying a claim rendered at 0px or that its label is white
        on white. Three such defects scored 9/9 on every text lens across four
        iterations of one run and were only caught by a hand-written probe after
        the loop had given up.

        Read from the page already open, at the same steady state as the PNG, in
        one ``page.evaluate``. Best-effort: a failure here degrades the lens to
        ``skip``, never the recording — the mp4 is the expensive artifact.
        """
        if self.snapshot_dir is None:
            return False
        try:
            capture = page.evaluate(_VISUAL_CAPTURE_JS)
        except Exception as e:  # noqa: BLE001 — never fail a recording over a lens input
            print(f"  ! visual capture failed for scene {scene_index}: {e}")
            return False
        if not isinstance(capture, dict):
            # A page that returned nothing useful (or a test double whose
            # ``evaluate`` is a stub). The lens degrades to ``skip``; the
            # recording is never at risk over a lens input.
            return False
        capture["scene_index"] = scene_index
        capture["url"] = getattr(page, "url", "") or ""
        capture["render_id"] = self.render_id
        path = self.snapshot_dir / f"scene_{scene_index}_visual.json"
        path.write_text(json.dumps(capture, indent=2))
        return True

    def take_explicit_snapshot(self, page: Page, scene: dict, scene_index: int) -> None:
        """Write the canonical ``scene_<N>.png`` + page-text NOW, mid-scene.

        Invoked by a ``snapshot`` action so the JUDGED frame is a chosen moment
        (e.g. an AI-result panel that the scene then dismisses by submitting),
        not the scene's end frame. The author frames it with the preceding
        actions — ``wait_for``/``scroll_to`` the element, then ``snapshot`` — and
        usually sets the scene ``full_page: false`` so the capture is the current
        viewport, not a scroll-to-top full page. After writing, the scene is
        flagged so the end-of-scene :meth:`take_snapshot` does not overwrite it.

        Why a recorder primitive and not just an end-frame: ``scene_<N>.png`` is
        always the end frame, and a ``goto`` is hoisted to scene-init, so a moment
        that must be followed by a navigating/submitting action can't otherwise be
        the captured still without splitting the scene (which breaks the flow).
        """
        # Write the frame BEFORE flagging — take_snapshot skips flagged scenes.
        self.take_snapshot(page, scene, scene_index)
        self._explicit_snapshot_scenes.add(scene_index)

    def _screenshot_with_settle_retry(
        self, page: Page, png_path: Path, scene_index: int, full_page: bool = True
    ) -> bool:
        """Take a full-page screenshot, settling and retrying once on timeout.

        WebGL / Mapbox / Canvas-heavy pages can hang ``Page.captureScreenshot``
        in headless Chromium — the recurring SwiftShader-headless bug. The DDD
        agent's manual workaround was to re-capture the failing scene in a
        separate ``playwright.sync_api`` session with an explicit 8-10s sleep
        before retrying ``page.screenshot()``. That's now built in.

        Strategy:
          1. Try ``page.screenshot(full_page=True, timeout=10s)``.
          2. On exception, settle 8s (give the WebGL canvas time to finish
             whatever frame it was mid-render on) and retry once with a 20s
             timeout.
          3. If the retry also fails, log a one-line warning and return False
             so the caller can still write the text dump (visual-judge anchor)
             and not silently lose the scene's input.

        One settle + one retry is enough — never retry forever.
        """
        if full_page:
            self._full_page_captures += 1
        try:
            page.screenshot(path=str(png_path), full_page=full_page, timeout=10000)
            return True
        except Exception as e:  # noqa: BLE001 — Playwright's TimeoutError isn't always exposed
            print(f"  ! scene {scene_index}: screenshot failed ({e}); settling 8s and retrying...")
        try:
            page.wait_for_timeout(8000)
        except Exception:  # noqa: BLE001 — even the settle is best-effort
            pass
        try:
            page.screenshot(path=str(png_path), full_page=full_page, timeout=20000)
            return True
        except Exception as e2:  # noqa: BLE001
            print(f"  ! scene {scene_index}: screenshot failed after retry: {e2}")
            return False

    # ---- implementation -------------------------------------------------

    def goto_and_settle(self, page: Page, url: str, *, skip_settle: bool = False) -> None:
        """Navigate without depending on ``networkidle``.

        ``networkidle`` hangs on apps with long-poll or streaming endpoints
        (labs uses both). ``domcontentloaded`` + a brief settle is enough for
        recording — the page is *visible*, not necessarily *idle*.

        ``skip_settle=True`` (caller knows the next action is ``wait_for``)
        uses the fastest possible navigation gate — ``wait_until="commit"``
        — and skips BOTH the ``load`` event wait AND the ``goto_settle_ms``
        blind hold. Rationale: after leaving a WebGL/Mapbox-heavy page, the
        torn-down GL context's residual telemetry and tile-fetch network
        activity can stall Playwright's lifecycle tracking; the ``load``
        event signal can hang for the full ``load_settle_timeout_ms``
        (8s default) while the viewport sits blank because Chromium hasn't
        painted the new page's first frame yet. The ``wait_for`` action
        that's about to fire will do its own polling for the target text /
        selector — much more accurate than guessing at ``load`` event
        timing.

        Backward-compatible default (``skip_settle=False``) keeps the
        original ``domcontentloaded`` + ``load`` + ``goto_settle_ms`` flow
        for any external caller and every non-``wait_for`` first action.
        """
        prev_frame = self._capture_frame(page)
        if skip_settle:
            # Fastest possible gate: return as soon as the navigation request
            # is committed. The wait_for action will poll until the target
            # appears — that's the real settle.
            print("  · using wait_until=commit (first action is wait_for; navigation gate deferred to it)")
            page.goto(url, wait_until="commit", timeout=self.config.goto_timeout_ms)
            self._assert_not_bounced_to_auth(page, url)
            self._crossfade(page, prev_frame)
            return
        page.goto(url, wait_until="domcontentloaded", timeout=self.config.goto_timeout_ms)
        self._assert_not_bounced_to_auth(page, url)
        self._crossfade(page, prev_frame)
        try:
            page.wait_for_load_state("load", timeout=self.config.load_settle_timeout_ms)
        except Exception:
            pass
        page.wait_for_timeout(self.config.goto_settle_ms)

    def _assert_not_bounced_to_auth(self, page: Page, requested_url: str) -> None:
        """Fail immediately when a navigation lands on a sign-in page.

        An expired session does not announce itself: the app 302s to its
        login page, the recorder films that instead, and the run dies several
        scenes later on a selector that "isn't there" — after the whole
        capture has been spent. The redirect is the honest signal, and it is
        available here, at the one place every scene navigates through.

        Only fires when the spec did NOT ask for an auth page, so a
        walkthrough that deliberately records a login flow is unaffected.
        """
        try:
            landed = page.url
        except Exception:  # torn-down page — never block the nav on this
            return
        if _looks_like_auth_url(requested_url) or not _looks_like_auth_url(landed):
            return
        raise SessionExpiredError(
            f"navigation was redirected to a sign-in page — the recorder's session "
            f"has expired.\n  requested: {requested_url}\n  landed on: {landed}\n"
            f"Re-establish the session and re-run (for labs: /ace:labs-login)."
        )

    def _capture_frame(self, page: Page) -> str | None:
        """Grab the current viewport as a base64 PNG data URI for the crossfade.

        Returns ``None`` on the very first navigation (blank page — nothing to
        fade from) or if the screenshot fails (never block the nav on it).
        """
        if not getattr(self.config, "crossfade", True):
            return None
        try:
            if not page.url or page.url == "about:blank":
                return None
            png = page.screenshot(full_page=False, timeout=2500)
            return "data:image/png;base64," + base64.b64encode(png).decode("ascii")
        except Exception:
            return None

    def _crossfade(self, page: Page, prev_frame: str | None) -> None:
        """Lay the outgoing frame over the freshly-navigated page and fade it.

        Hides the browser's white navigation flash. Best-effort: the new
        document's execution context may briefly be unavailable right after
        ``commit`` — swallow and move on rather than fail the scene.
        """
        if not prev_frame:
            return
        try:
            page.evaluate(_CROSSFADE_JS, prev_frame)
        except Exception:
            pass

    def _apply_viewport(self, page: Page, viewport: dict[str, int] | None) -> None:
        """Resize the page viewport to ``viewport`` if different from current.

        Per-scene viewport override hook. The mp4's frame size is fixed at
        Playwright context creation (``record_video_size``); we cannot change
        that mid-stream. What we CAN change is the page's logical viewport —
        ``page.set_viewport_size`` adjusts the CSS pixel dimensions the page
        renders into, and the recording canvas re-fits / letterboxes the
        result into the fixed mp4 frame. A wider per-scene viewport gives the
        layout more horizontal room (a Mapbox + inspector panel scene that
        was crowded at 1280px gets the breathing room of 1440px) without
        bumping the whole spec's recording size.

        Skips the call when the requested viewport matches what's already
        applied (no-op fast path so unchanged scenes don't fire a gratuitous
        resize event mid-scene).
        """
        if viewport is None:
            # Restore-to-default path. If we don't know the default, do nothing.
            target = self.default_viewport
        else:
            target = {"width": int(viewport["width"]), "height": int(viewport["height"])}
        if target is None:
            return
        if self._current_viewport == target:
            return
        try:
            page.set_viewport_size(target)
        except Exception as e:  # noqa: BLE001 — never let a viewport tweak kill the run
            print(f"  ! viewport resize to {target} failed: {e}")
            return
        self._current_viewport = dict(target)
        if viewport is not None:
            print(f"  · viewport override → {target['width']}x{target['height']}")
        else:
            print(f"  · viewport restored → {target['width']}x{target['height']}")

    def _resolve_action(self, action: dict) -> dict:
        """Return a copy of *action* with ``${var}`` in target/value resolved.

        Resolves against the LIVE ``self.variables`` (late binding), leaving any
        still-unknown placeholder verbatim — ``resolve_string`` is partial by
        design. Shallow-copies so the spec dict on disk is never mutated. A
        ``capture`` action's ``pattern``/``var`` are NOT substituted (they're
        capture configuration, not navigation targets); only ``target`` and
        ``value`` are scanned, matching the up-front substitution scope.
        """
        if not isinstance(action, dict):
            return action
        out = dict(action)
        for key in ("target", "value"):
            if isinstance(out.get(key), str):
                out[key] = resolve_string(out[key], self.variables)
        return out

    def run_scene(
        self,
        page: Page,
        scene: dict,
        *,
        scene_index: int | None = None,
        nav_sink: list[str] | None = None,
    ) -> float:
        """Record one scene. Returns elapsed seconds (floored by ``min_hold_ms``).

        Order: hook ``before_scene`` → resolve nav target → maybe navigate →
        ``initial_hold_ms`` → each action with ``before_action`` / ``after_action``
        → ``final_hold_ms`` → hook ``after_scene``.

        ``nav_sink`` is an optional shared list that the CLI wires to a Playwright
        ``framenavigated`` listener (main-frame URLs). Action-boundary ``page.url``
        snapshots miss client-side redirects that fire BETWEEN actions (e.g. an
        audit→workflow redirect that lands while the recorder is holding). We
        CLEAR the sink at scene start so it only carries this scene's
        navigations, then FOLD its contents into the scene's ``urls_visited`` at
        scene end. ``None`` (the default) is the no-sink path for ad-hoc callers.

        ``scene_index`` is the 1-based ORIGINAL spec index of this scene (the
        ``--scene 3`` partial-run case still gets ``scene_index=3``, not
        ``scene_index=1``). It's stamped onto each ``ActionResult`` so a
        downstream grader can group results by scene without re-parsing the
        spec. Prefers an explicit kwarg; otherwise falls back to
        ``scene["scene_index"]`` (set by ``build_scenes_from_spec``).
        """
        idx = scene_index if scene_index is not None else scene.get("scene_index")
        # Per-scene pace (teach | flow). ``flow`` compresses THIS scene only:
        # clamped holds/settles + a faster cursor (see apply_scene_pace). We swap
        # ``self.config`` for the scene's effective config so every config reader
        # below — goto_and_settle, the initial/final holds, and execute_action's
        # per-primitive settles + cursor steps + hold-action ceiling — sees the
        # compressed values, then restore the base config in the finally so the
        # next (possibly teach) scene is unaffected. ``teach`` / absent → the
        # base config is returned unchanged, so this is a no-op for every existing
        # spec.
        base_config = self.config
        self.config = apply_scene_pace(base_config, scene.get("pace"))
        try:
            return self._run_scene_body(
                page, scene, idx=idx, nav_sink=nav_sink
            )
        finally:
            self.config = base_config

    def _run_scene_body(
        self,
        page: Page,
        scene: dict,
        *,
        idx: int | None,
        nav_sink: list[str] | None,
    ) -> float:
        """The per-scene record loop, run under the scene's effective (pace-adjusted)
        ``self.config``. Split out of :meth:`run_scene` so the pace swap/restore
        is a clean try/finally wrapper rather than indenting the whole body."""
        # Per-scene wall-clock timing for the run report. Captured BEFORE the
        # nav so ``start_seconds`` marks the moment this scene begins on the
        # recording timeline (nav + settle + actions + final hold all count
        # toward its duration). The epoch defaults to this scene's start when
        # the CLI didn't stamp one (ad-hoc callers).
        scene_start = time.monotonic()
        if self.recording_epoch is None:
            self.recording_epoch = scene_start
        # Between-scenes state change (``before:``): after the previous scene's
        # capture, before this scene's persona swap and nav. Inside the scene's
        # timing so its load-wait span sits in this scene's segment and the
        # explainer excises the pause like any other loading wait.
        self.run_before_hook(scene, idx)
        # Clear the shared nav sink at the TRUE scene start (before the goto) so
        # it accumulates only THIS scene's main-frame navigations — including
        # the scene's own goto and any client-side redirect that fires while the
        # recorder holds. Folded into ``visited`` at scene end. The listener
        # that fills it is registered once on the page by the CLI.
        if nav_sink is not None:
            nav_sink.clear()
        # Per-scene viewport override: apply BEFORE the goto so the freshly-
        # loaded page lays out at the requested size from the first paint.
        # Restored AFTER final_hold_ms below (so the next scene starts at the
        # spec-level default).
        scene_viewport = scene.get("viewport")
        self._apply_viewport(page, scene_viewport)
        # Become this scene's persona BEFORE the nav, so the page loads already
        # signed in as them. Off camera: the cookies were minted in a throwaway
        # context before recording began, so the film cuts from one persona's
        # screen straight to the next one's — no login form, ever.
        switched_identity = self.apply_scene_identity(page, scene)
        # A cookie swap does not change what is on screen. Every skip-the-nav
        # path (SkipSameUrlRecorder, and preflight's equivalent) compares the
        # requested url to the current one and stays put when they match — which
        # is right for a continuation scene and WRONG the moment the identity
        # changed underneath it: the session is the new persona's and the DOM is
        # still the old one's, so the scene acts on the previous seat's app and
        # every selector that differs between roles fails. Passing no current url
        # forces the reload, so the swap actually lands.
        url = self.goto_for_scene(scene, None if switched_identity else page.url)
        # Inspect the first action ONCE: a leading ``wait_for`` is itself a
        # settle (it polls until a known page state appears), so the
        # ``goto_settle_ms`` blind hold AND the ``initial_hold_ms`` blind
        # hold both become pure dead air on top of it. Skip both in that
        # case. For every other first-action kind (click, scroll_to, fill,
        # etc.) the original behavior holds — the holds give the page a
        # moment to render before the cursor moves.
        actions_list = scene.get("actions") or []
        first_action_kind = (
            (actions_list[0].get("kind") or "") if actions_list and isinstance(actions_list[0], dict) else ""
        )
        leading_waitfor = first_action_kind == "wait_for"

        if url is not None:
            print(f"  · goto {url}")
            if leading_waitfor:
                print("  · deferring goto_settle_ms (first action is wait_for)")
            self.goto_and_settle(page, url, skip_settle=leading_waitfor)
        else:
            print(f"  · staying on {page.url}  — no nav for this scene")

        self.before_scene(scene)
        # initial_hold_ms is a post-nav settle: it gives the freshly-loaded
        # page a moment to paint before the cursor moves. Skip it when:
        #   (a) the first action is wait_for — the wait_for IS the settle, or
        #   (b) no navigation happened (url is None) — a stay-on-page scene
        #       has no page-load transition to settle for, and the PREVIOUS
        #       scene's final_hold_ms already provided any transition pause.
        # Otherwise keep the original behavior (back-compat for static-scene
        # paths and click-first scenes that need the page a moment to render).
        if leading_waitfor:
            print("  · deferring initial_hold_ms (first action is wait_for)")
        elif url is None:
            print("  · deferring initial_hold_ms (no nav for this scene)")
        else:
            page.wait_for_timeout(self.config.initial_hold_ms)

        # BEFORE frame: capture the page state at the action loop's starting
        # line (post-nav + initial hold, no action has run yet) so a judge can
        # see the CHANGE the scene's effecting actions produce. No-op unless
        # capture_action_frames is on and the scene has an effecting action.
        if idx is not None:
            self._film_capture(
                int(idx), "before", lambda: self.take_before_frame(page, scene, int(idx))
            )

        start = time.monotonic()
        scene_results: list[ActionResult] = []
        # Collect the URLs this scene actually lands on, one ``page.url``
        # snapshot per action boundary. Seed with the post-nav URL (so a
        # nav-only scene still records where it went), then append after each
        # action (a click can trigger a redirect/SPA route change). Deduped +
        # order-preserved downstream in ``record_scene_urls``. Guarded because
        # ``page.url`` can raise on a torn-down page.
        visited: list[str] = []
        try:
            visited.append(page.url)
        except Exception:  # noqa: BLE001 — URL collection is best-effort telemetry
            pass
        for action in (scene.get("actions") or []):
            self.before_action(scene, action)
            # Late binding: resolve this action's ``${var}`` in target/value
            # against the LIVE vars map, right before it runs — so a var an
            # EARLIER action in this same scene captured (e.g. capture in
            # action 1, used in action 3) resolves now. ``capture`` itself
            # reads/writes ``self.variables`` inside execute_action. Resolution
            # is a shallow copy so the spec dict on disk is never mutated.
            resolved = self._resolve_action(action)
            action_start_mono = time.monotonic()
            # ``snapshot`` is recorder-state, not a page interaction: write the
            # canonical scene frame NOW (a chosen mid-scene moment) instead of the
            # end frame. Handled here, not in ``execute_action`` (which is
            # page-only and has no snapshot context). idx None (ad-hoc test call)
            # ⇒ no scene to snapshot, fall through to the no-op execute_action.
            if resolved.get("kind") == "snapshot" and idx is not None:
                self._film_capture(
                    int(idx), "snapshot",
                    lambda: self.take_explicit_snapshot(page, scene, int(idx)),
                )
                snap_result = ActionResult(
                    kind="snapshot",
                    ok=True,
                    note=resolved.get("note"),
                    elapsed_ms=int((time.monotonic() - action_start_mono) * 1000),
                    start_seconds=round(action_start_mono - self.recording_epoch, 3),
                    scene_index=int(idx),
                )
                self.report.record(snap_result)
                scene_results.append(snap_result)
                self.after_action(scene, action, snap_result)
                continue
            result = execute_action(
                page, resolved, base_url=self.base_url, config=self.config,
                variables=self.variables,
            )
            # Stamp the action's footage mark (recording-timeline seconds, same
            # ``recording_epoch`` origin as scene timing + load_waits). This is
            # where the action begins in the RAW master clip; the explainer maps
            # it through de-dwell into on-screen time and binds it to the VO word
            # for action↔word sync. Stamped for EVERY action, scene-bound or not.
            result = dataclasses.replace(
                result, start_seconds=round(action_start_mono - self.recording_epoch, 3)
            )
            # Stamp the 1-based original spec scene index onto the result. We
            # ``dataclasses.replace`` because ActionResult is frozen — keeps
            # ``execute_action`` scene-agnostic (it doesn't know or care which
            # scene it's serving) while preserving "all results carry their
            # scene" for the run report.
            if idx is not None:
                result = dataclasses.replace(result, scene_index=int(idx))
            # Ground-truth loading-wait span: a successful ``wait_for`` blocked
            # from dispatch until its target appeared. Record its footage span
            # (recording-timeline seconds, ``recording_epoch`` origin) so the
            # explainer can excise a long mid-scene load (a "Generating…"/
            # "Reviewing…" spinner) precisely — driven by what the recorder KNEW
            # it waited for, not a pixel freeze guess (an animated spinner
            # defeats that). Short settles are recorded too; the explainer only
            # collapses spans over its threshold.
            if result.kind == "wait_for" and result.ok:
                self.report.record_load_wait(
                    scene_index=int(idx) if idx is not None else None,
                    start_seconds=action_start_mono - self.recording_epoch,
                    duration_seconds=result.elapsed_ms / 1000.0,
                    target=result.target or result.value,
                )
            self.report.record(result)
            scene_results.append(result)
            try:
                visited.append(page.url)
            except Exception:  # noqa: BLE001 — best-effort telemetry
                pass
            self.after_action(scene, action, result)

        # End-of-scene hold. ``scene.video_hold_seconds`` (legacy per-scene
        # knob) overrides the global ``final_hold_ms`` for THIS scene only —
        # it dated from the scroll-pan-era recorder and had been a silent
        # no-op since the orchestrator refactor (passed through by
        # build_scenes_from_spec, consumed by nothing). Wiring it here gives
        # it one defined meaning in the timing model: the end-of-scene dwell.
        # For mid-scene cinematic dwells prefer explicit ``hold`` actions —
        # see the walkthrough SKILL's "Recording time & dead space" section.
        hold_override = scene.get("video_hold_seconds")
        final_hold_ms = (
            int(float(hold_override) * 1000) if hold_override else self.config.final_hold_ms
        )
        page.wait_for_timeout(final_hold_ms)

        # Steady-state moment: actions are done, their post-action settle and
        # final hold have fired, and we're about to transition. This is the
        # same frame the deck's screenshot strip lifts; capture it here —
        # AFTER the hold — so the full-page capture's scroll-to-top bounce
        # (see take_snapshot) lands at the scene cut, where the crossfade to
        # the next scene masks it, instead of mid-scene on film.
        if idx is not None:
            self._film_capture(
                int(idx), "snapshot", lambda: self.take_snapshot(page, scene, int(idx))
            )

        self.after_scene(scene, scene_results)

        # Restore the spec-level viewport so the next scene starts at the
        # default. No-op when scene had no override or when
        # default_viewport is None (tests/callers that don't care).
        if scene_viewport is not None:
            self._apply_viewport(page, None)

        # Record this scene's slot on the recording timeline. Raw wall-clock
        # (nav included), unlike the floored return value below — the report
        # entry must match where the scene actually sits in the mp4.
        if idx is not None:
            self.report.record_scene_timing(
                scene_index=int(idx),
                title=scene.get("title", f"Scene {idx}"),
                start_seconds=scene_start - self.recording_epoch,
                duration_seconds=time.monotonic() - scene_start,
            )
            # Fold the framenavigated sink (client-side redirects) in AFTER the
            # action-boundary snapshots, then record. ``record_scene_urls``
            # dedupes order-preserving, so a URL already captured at an action
            # boundary won't double up.
            if nav_sink is not None:
                visited = visited + list(nav_sink)
            self.report.record_scene_urls(scene_index=int(idx), urls=visited)

        elapsed_s = time.monotonic() - start + (self.config.initial_hold_ms + final_hold_ms) / 1000
        return max(elapsed_s, self.config.min_hold_ms / 1000)

    def run(self, page: Page, scenes: list[dict], *, nav_sink: list[str] | None = None) -> float:
        """Record every scene in ``scenes``. Returns total elapsed seconds.

        Each scene's ``scene_index`` (set by ``build_scenes_from_spec`` to the
        1-based ORIGINAL spec index) is threaded into ``run_scene`` so action
        results get stamped with the right index even on partial (``--scene 3``)
        runs. Scenes without ``scene_index`` fall back to the loop's 1-based
        position — fine for ad-hoc test callers that hand in raw scene dicts.

        ``nav_sink`` (when supplied) is the shared ``framenavigated`` list,
        passed through to each :meth:`run_scene` so client-side redirects fold
        into the right scene's ``urls_visited``.
        """
        total = 0.0
        n = len(scenes)
        for i, scene in enumerate(scenes, 1):
            title = scene.get("title", f"(scene {i})")
            print(f"\n=== Scene {i}/{n}: {title}")
            total += self.run_scene(
                page, scene, scene_index=scene.get("scene_index", i), nav_sink=nav_sink
            )
        return total

    def print_summary(self) -> None:
        """Print the run's :class:`RunReport` summary + every failure with its tag."""
        print(f"\nRun report: {self.report.summary()}")
        captures = [r for r in self.report.results if r.kind == "capture"]
        if captures:
            print("Captures:")
            for r in captures:
                mark = "✓" if r.ok else "✗"
                print(f"  {mark} ${{{r.capture_var}}} = {r.capture_value!r}")
        failures = self.report.failures()
        if failures:
            print("Failures:")
            for r in failures:
                target_repr = f" target={r.target!r}" if r.target else ""
                value_repr = f" value={r.value!r}" if r.value else ""
                print(f"  - {r.kind}({r.error_kind}){target_repr}{value_repr}: {r.error_message or ''}")


class SkipSameUrlRecorder(Recorder):
    """Recorder that preserves JS state between scenes that share a URL.

    Default ``Recorder.goto_for_scene`` re-navigates on every scene, which
    wipes any JS state the previous scene's actions built up (the resolved
    bulk-create table, the picked sidebar checkboxes, an open modal). For
    flows where one scene's outcome IS the next scene's starting state, use
    this subclass — it skips the nav when the requested URL matches what the
    page is already showing.
    """

    def goto_for_scene(self, scene: dict, current_url: str | None) -> str | None:
        url = super().goto_for_scene(scene, current_url)
        if url is None or current_url is None:
            return url
        if _normalize_url(current_url) == _normalize_url(url):
            return None
        return url


# Re-export the action-driver entry point so callers can ``from
# walkthrough._lib.orchestrator import execute_action`` without reaching into
# recorder.py. Keeps the orchestrator the obvious top-level surface.
__all__ = [
    "Recorder",
    "SkipSameUrlRecorder",
    "execute_action",
    "RecorderConfig",
    "RunReport",
    "ActionResult",
]
