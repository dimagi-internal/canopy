#!/usr/bin/env python3
"""Evidence capture for the first-use-review skill: what a first-time visitor meets on a live page.

Read-only: it loads, scrolls and screenshots; it never clicks a control of a live page. Run it through the
canopy runtime (plugins/canopy/skills/first-use-review/SKILL.md has the two-line resolver):

    (cd "$CANOPY_ROOT" && uv run --extra browser python -m scripts.first_use.walk --out DIR URL [URL ...])
    ... --as anon,self | --token-env VAR | --storage-state FILE | --widths 1440,390
    ... --controls                # list every control; press them on a page of this machine -> controls.md
    ... --check-findings DIR      # gate: exit 1 while findings.md has TODO cells

Per (url x identity x width) it writes <tag>-fold.png, <tag>-scroll-<n>.png, <tag>.json, then
summary.md across all of them and findings.md, the form the reviewer fills before opening code.

Things here are easy to get silently wrong by hand, which is why they are code:

1. **The real scrollers.** canopy-web's review page scrolls an inner container, so
   Playwright's ``full_page=True`` returns ONE viewport and looks complete. A page can
   also scroll as a whole AND hold scroll boxes of its own further down (labs' CEA page:
   a 3,900px document with a ranked chart box and a 30,000px table box below the fold).
   We capture the document a viewport at a time, then bring each inner box into view
   and capture it a viewport at a time. Scrolling a box that is off screen photographs
   the top of the page over and over: one viewport, photographed again and again.
2. **The dangerous-first-click list.** Which controls commit or destroy something is
   read off the DOM for every identity, so "the member sees Submit — approve & build
   where the guest sees Send suggestions" is a diff, not a recollection.
3. **Who the walk actually ran as.** A member walk whose token the site does not honour
   is a guest walk wearing a member's name. The
   summary says ``MEMBER WALK RAN AS GUEST`` instead of letting it pass as evidence.
4. **One bad URL must not cost the batch.** Pages that poll forever never reach
   networkidle; every URL is walked in isolation and failures are listed, not fatal.
5. **Pages inside frames.** A canopy workspace-app page renders its bundle in an iframe;
   reading only the top document reports zero text and zero controls on a full page.
   Text, headings and controls are read from every frame except canopy-web's chat widget.
6. **findings.md** — the artifact the review must fill before it opens code.
   ``--check-findings`` is the gate. Views that landed on the same screen (twenty URLs
   all bouncing to one sign-in wall) share one section, and a phone view asks only the
   phone question: the form scales with what differs, not with URLs x widths.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import re
import sys
from urllib.parse import urlparse

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


def caller_slug() -> tuple[str | None, str | None]:
    """(slug, source) of the agent running this walk, or (None, None).

    The walk's member identity is the CALLER: borrowing another agent's token is the
    "silently act as someone else" pattern. This is canopy's own resolver
    (`canopy_web.agent_context_slug`), not a copy of it: the walk runs from the canopy
    runtime, whose plugin.json names "canopy", which a hand-rolled walk-up took for the
    caller and so labelled an operator's token "canopy (the calling agent)"."""
    try:
        from orchestrator import canopy_web  # noqa: PLC0415 -- the runtime's own package; the hook imports this file stdlib-only
        slug = canopy_web.agent_context_slug()
    except Exception:  # noqa: BLE001 -- no resolver means no caller: walk anonymous and say so
        return None, None
    if not slug or not SLUG_RE.match(slug):
        return None, None
    env = next((v for v in ("CANOPY_AGENT", "CANOPY_AGENT_SLUG") if os.environ.get(v, "").strip() == slug), None)
    return slug, env or "canopy's agent resolution (dispatched turn or agent repo)"


class IdentityError(RuntimeError):
    """canopy has no canopy-web identity for this session to act with."""


def caller_token(slug: str) -> str:
    """The caller's OWN canopy-web identity: the answer `canopy agent token --slug <caller>`
    gives (`canopy_web.resolve_token`, agent-strict), never the operator's workbench token.
    The walk runs in the caller's session, so this is the agent the session works for."""
    from orchestrator import canopy_web  # noqa: PLC0415 -- the runtime's own package

    os.environ.setdefault("CANOPY_AGENT", slug)
    try:
        return canopy_web.resolve_token(None, agent_strict=True)
    except (canopy_web.AgentIdentityError, canopy_web.ScopedSessionError, RuntimeError) as e:
        raise IdentityError(str(e)) from None


# Which requests carry the bearer and which frames are content: one shared rule,
# scripts/walkthrough/_lib/auth_scope.py. Imported where used: the first-use gate hook
# execs this file by path, outside the runtime, for check_findings alone.


def wants_auth(target: str, request_url: str) -> bool:
    from scripts.walkthrough._lib import auth_scope  # noqa: PLC0415

    return auth_scope.wants_auth(target, request_url)


# --------------------------------------------------------------------- classifier
# Word-boundary matched against a control's visible label + title + aria-label.
DESTROY = re.compile(r"\b(delete|remove|discard|revoke|archive|reset|drop|rotate)\b", re.I)
COMMIT = re.compile(
    r"\b(approve|submit|publish|send|lock|merge|release|deploy|confirm|award|pay|"
    r"invite|share|make public|public)\b",
    re.I,
)
# A label that says outright it changes nothing is not a commit.
SAFE_HINT = re.compile(r"\b(does not|doesn't|not approving|preview|draft only)\b", re.I)
RISKY_CAP = 15


def classify_control(label: str) -> str | None:
    """'destroy' | 'commit' | None for one control's combined label text."""
    text = " ".join(label.split())
    # A question ("Why destroy this?") is prose, not an action.
    if not text or text.endswith("?"):
        return None
    if DESTROY.search(text):
        return "destroy"
    if COMMIT.search(text) and not SAFE_HINT.search(text):
        return "commit"
    return None


def is_action_control(c: dict) -> bool:
    """Only a real button can commit something. Links navigate; disclosure toggles
    (aria-expanded), tabs and <summary> only reveal. Row expanders labelled with a
    record's own title ("Commit plan v2") used to flood the risky list."""
    if c.get("expanded") or c.get("role") in ("tab", "menuitem", "link") or c.get("in_summary"):
        return False
    if c["tag"] == "button" or c.get("role") == "button":
        return True
    return c["tag"] == "input" and c.get("type") in ("submit", "button")


# ------------------------------------------------------------------- identities
def identity_tag(spec: str) -> str:
    if spec in ("anon", "self"):
        return spec
    kind, _, val = spec.partition(":")
    return f"{'tok' if kind == 'token' else 'state'}-{re.sub(r'[^A-Za-z0-9_]+', '_', pathlib.Path(val).stem)}"


def env_value(var: str) -> str:
    """The env var, else a VAR=... line in the CALLER's ~/.<slug>/.env or ./.env — never
    another agent's env file (a caller never reads another agent's ~/.<slug>/.env)."""
    if os.environ.get(var):
        return os.environ[var]
    slug, _ = caller_slug()
    files = ([pathlib.Path.home() / f".{slug}" / ".env"] if slug else []) + [pathlib.Path(".env")]
    for f in files:
        try:
            for line in f.read_text(encoding="utf-8").splitlines():
                if line.strip().startswith(f"{var}="):
                    v = line.partition("=")[2].strip().strip('"').strip("'")
                    if v:
                        return v
        except OSError:
            continue
    raise SystemExit(f"first-use-walk: --token-env {var}: not set in the environment, the calling agent's ~/.<agent>/.env or ./.env")


def context_kwargs(spec: str) -> dict:
    """Playwright new_context kwargs that make this identity. A token identity comes
    back as ``{"bearer": token}``, which `walk` applies only to the walked pages' own
    origins (`with_bearer`) — never ``extra_http_headers``, which sends it to every
    host a page loads (an agent's token reached Google Fonts and jsDelivr that way)."""
    if spec == "anon":
        return {}
    if spec == "self":
        slug, _ = caller_slug()
        if not slug:
            raise SystemExit("first-use-walk: no calling agent resolved — pass --token-env/--storage-state")
        try:
            return {"bearer": caller_token(slug)}
        except IdentityError as e:
            raise SystemExit(f"first-use-walk: {e} — pass --token-env/--storage-state") from None
    kind, _, val = spec.partition(":")
    if kind == "token":
        return {"bearer": env_value(val)}
    if kind == "state":
        p = pathlib.Path(val).expanduser()
        if not p.is_file():
            raise SystemExit(f"first-use-walk: --storage-state {p}: no such file (log in first, e.g. ace:labs-login)")
        return {"storage_state": str(p)}
    raise SystemExit(f"first-use-walk: unknown identity {spec!r} (anon | self | token:VAR | state:FILE)")


# -------------------------------------------------------------- guest detection
LOGIN_URL = re.compile(r"/(login|log-in|signin|sign-in|sign_in|accounts/login|oauth\w*|authorize)\b", re.I)
SIGNIN_LABEL = re.compile(r"^\s*(sign[ -]?in|log[ -]?in|continue with|authorize with|connect with)\b", re.I)


def is_login_wall(row: dict) -> bool:
    """The page this row landed on asks for a sign-in rather than showing the product."""
    if row.get("error"):
        return False
    if LOGIN_URL.search(urlparse(row["url"]).path):
        return True
    return any(SIGNIN_LABEL.match(c["label"]) for c in row["controls"] if c["visible"])


def _norm(text: str) -> str:
    return " ".join(text.split())


def guest_reason(member: dict, anon: dict | None) -> str | None:
    """Why this non-anon walk was really a guest walk, or None if it looks signed in."""
    if member.get("error") or member["identity"] == "anon":
        return None
    if is_login_wall(member):
        return "landed on a sign-in prompt"
    if anon is not None and not anon.get("error") and _norm(member["text"]) == _norm(anon["text"]) \
            and member["risky_all"] == anon["risky_all"]:
        return "page text and controls are identical to the anonymous walk"
    return None


def display_title(title: str, h1: str | None, url: str) -> str:
    """<title>, unless it is empty/generic/the site's own name — then the first H1."""
    t = (title or "").strip()
    host_labels = {x.lower() for x in (urlparse(url).hostname or "").split(".")}
    generic = not t or t.lower() in host_labels or t.lower() in {"untitled", "home", "app", "loading", "loading..."}
    if generic and h1:
        return f"{h1}  (from first H1; <title> was {t!r})"
    return t


# --------------------------------------------------------------------- page JS
_PAGE_JS = r"""() => {
  // What a newcomer READS on the control — not its hover tooltip, which on a nav
  // link can be a whole paragraph of prose that trips the classifier. (textContent is the
  // fallback for renderers that report innerText as '' — seen on a font-less headless shell.)
  const lab = e => ((e.innerText || e.textContent || e.value || '').trim() || (e.getAttribute('aria-label') || '').trim());
  const sel = 'button,[role=button],[role=tab],input[type=submit],input[type=button],a[href],summary';
  const controls = [...document.querySelectorAll(sel)].map(e => ({
    tag: e.tagName.toLowerCase(), label: lab(e).slice(0, 200), tooltip: (e.title || '').slice(0, 200),
    role: e.getAttribute('role'), type: e.getAttribute('type'),
    expanded: e.hasAttribute('aria-expanded'), in_summary: !!e.closest('summary') || e.tagName === 'SUMMARY',
    disabled: !!e.disabled, href: e.getAttribute('href'),
    visible: !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length),
  }));
  const h1 = document.querySelector('h1');
  return {
    title: document.title, url: location.href, text: document.body.innerText || document.body.textContent,
    h1: h1 ? (h1.innerText || h1.textContent).trim() : null,
    headings: [...document.querySelectorAll('h1,h2,h3')].map(e => e.tagName + ': ' + (e.innerText || e.textContent).trim()),
    controls,
  };
}"""

# The document's own scroll, plus every visible inner box that scrolls, each marked by index.
_SCROLLERS_JS = r"""() => {
  const doc = document.scrollingElement;
  const boxes = [];
  for (const e of document.querySelectorAll('*')) {
    if (e === doc || e === document.body || e === document.documentElement) continue;
    const oy = getComputedStyle(e).overflowY;
    if (oy !== 'auto' && oy !== 'scroll') continue;
    if (e.scrollHeight - e.clientHeight <= 50) continue;
    const r = e.getBoundingClientRect();
    if (r.width < 40 || r.height < 40) continue;  // hidden or decorative
    // Skip a box nested inside one already listed: scrolling the outer reaches it.
    if (boxes.some(b => b.el.contains(e))) continue;
    boxes.push({ el: e, scrollHeight: e.scrollHeight, clientHeight: e.clientHeight,
                 label: (e.id ? '#' + e.id : e.tagName.toLowerCase() + (e.className && typeof e.className === 'string' ? '.' + e.className.trim().split(/\s+/)[0] : '')) });
  }
  boxes.forEach((b, i) => b.el.setAttribute('data-first-use-scroller', String(i)));
  return { inner: boxes.length > 0, scrollHeight: doc.scrollHeight, clientHeight: doc.clientHeight,
           boxes: boxes.map(b => ({ label: b.label, scrollHeight: b.scrollHeight, clientHeight: b.clientHeight })) };
}"""

async def read_frames(page) -> dict:
    """The top document's reading, with every child frame's text, headings and controls
    folded in (a workspace-app page is a shell around its bundle's iframe). Title, URL and
    H1 stay the top document's unless it has no H1 and a frame does. The chat widget's
    frame and frames that fail to evaluate (cross-origin, detached) are skipped."""
    from scripts.walkthrough._lib.auth_scope import content_frames  # noqa: PLC0415

    info = await page.evaluate(_PAGE_JS)
    info["frames"] = 0
    for fr in content_frames(page):
        try:
            sub = await fr.evaluate(_PAGE_JS)
        except Exception:
            continue
        info["frames"] += 1
        info["text"] = f"{info['text']}\n{sub['text']}"
        info["headings"] += sub["headings"]
        info["controls"] += sub["controls"]
        info["h1"] = info["h1"] or sub["h1"]
    return info


async def scroll_capture(scope, sc: dict, shoot, count: dict, max_shots: int, *, top_shot: bool = False) -> None:
    """Photograph one document's real scrollers: the document a viewport at a time, then
    each inner box brought into view and scrolled through. ``scope`` is the page or one of
    its frames (both evaluate in their own document); ``shoot(n)`` writes shot n;
    ``count["shots"]`` is shared across scopes so every shot of a view has its own number.
    ``top_shot`` photographs the document at the top first: a frame's top is not
    necessarily in the page's fold shot."""
    pos = 0
    if top_shot and count["shots"] < max_shots:
        count["shots"] += 1
        await shoot(count["shots"])
    while pos + sc["clientHeight"] < sc["scrollHeight"] and count["shots"] < max_shots:
        pos += int(sc["clientHeight"] * 0.9)
        await scope.evaluate("y => window.scrollTo(0, y)", pos)
        await scope.wait_for_timeout(300)
        count["shots"] += 1
        await shoot(count["shots"])
    sc["complete"] = pos + sc["clientHeight"] >= sc["scrollHeight"]
    for i, box in enumerate(sc["boxes"]):
        sel = f'[data-first-use-scroller="{i}"]'
        await scope.evaluate("s => document.querySelector(s).scrollIntoView({block: 'start'})", sel)
        box["first_shot"], box["complete"], bpos = count["shots"] + 1, False, 0
        while count["shots"] < max_shots:
            await scope.evaluate("([s, y]) => { document.querySelector(s).scrollTop = y; }", [sel, bpos])
            await scope.wait_for_timeout(300)
            count["shots"] += 1
            await shoot(count["shots"])
            if bpos + box["clientHeight"] >= box["scrollHeight"]:
                box["complete"] = True
                break
            bpos += int(box["clientHeight"] * 0.9)
        box["last_shot"] = count["shots"]


async def capture_frames(page, shot_path, count: dict, max_shots: int) -> list[dict]:
    """Scroll and photograph inside every content frame that scrolls (a workspace-app page
    is a shell whose bundle scrolls in an iframe: the top document's scroll never moves it,
    so its text was read but never seen). Each frame is shot as its own element, after the
    top document's shots. The chat widget, blank frames and frames that cannot be evaluated
    or shot (cross-origin, detached) are skipped and say so; none of them fails the walk."""
    from scripts.walkthrough._lib.auth_scope import content_frames  # noqa: PLC0415

    frames: list[dict] = []
    for fr in content_frames(page):
        rec: dict = {"url": fr.url, "first_shot": count["shots"] + 1}
        try:
            fsc = await fr.evaluate(_SCROLLERS_JS)
            if fsc["scrollHeight"] - fsc["clientHeight"] <= 50 and not fsc["boxes"]:
                continue  # nothing to scroll: the page's own shots already show all of it
            el = await fr.frame_element()
            await el.scroll_into_view_if_needed(timeout=5000)
            rec.update(fsc)
            await scroll_capture(fr, rec, lambda n: el.screenshot(path=shot_path(n)), count, max_shots, top_shot=True)
        except Exception as e:  # noqa: BLE001 -- one frame must not cost the view
            rec["error"] = f"{type(e).__name__}: {str(e)[:200]}"
        rec["last_shot"] = count["shots"]
        frames.append(rec)
    return frames


IDLE_WAIT_MS = 10000  # a page that polls forever never idles; this is a wait, not a gate
SETTLE_MS = 2000


async def walk_one(ctx, url: str, tag: str, who: str, w: int, out: pathlib.Path, max_shots: int) -> dict:
    page = await ctx.new_page()
    try:
        resp = await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        idle = True
        try:
            await page.wait_for_load_state("networkidle", timeout=IDLE_WAIT_MS)
        except Exception:
            idle = False  # polling/streaming page: settle on a delay instead
        await page.wait_for_timeout(SETTLE_MS)
        await page.screenshot(path=str(out / f"{tag}-fold.png"))
        sc = await page.evaluate(_SCROLLERS_JS)
        count = {"shots": 0}

        def shot_path(n: int) -> str:
            return str(out / f"{tag}-scroll-{n:02d}.png")

        await scroll_capture(page, sc, lambda n: page.screenshot(path=shot_path(n)), count, max_shots)
        sc["frames"] = await capture_frames(page, shot_path, count, max_shots)
        shots = count["shots"]
        info = await read_frames(page)
        for c in info["controls"]:
            c["risk"] = classify_control(c["label"]) if is_action_control(c) else None
        info.update(
            tag=tag, requested=url, identity=who, width=w, status=resp.status if resp else None,
            scroller=sc, scroll_shots=shots, network_idle=idle, error=None,
            risky_all=[(c["risk"], _norm(c["label"])) for c in info["controls"] if c["risk"] and c["visible"]],
        )
        info["risky"] = [c for c in info["controls"] if c["risk"] and c["visible"]]
        info["page_title"] = display_title(info["title"], info["h1"], info["url"])
    except Exception as e:  # one URL must not abort the batch
        info = dict(tag=tag, requested=url, identity=who, width=w, error=f"{type(e).__name__}: {str(e)[:300]}",
                    url=url, status=None, controls=[], risky=[], risky_all=[], text="", headings=[], h1=None)
    finally:
        await page.close()
    (out / f"{tag}.json").write_text(json.dumps(info, indent=1), encoding="utf-8")
    return info


async def with_bearer(ctx, urls: list[str], token: str) -> None:
    """Send the token only where a signed-in browser would send its cookie: the walked
    pages' own origins, minus static files and sandbox documents (`wants_auth`)."""
    wants = wants_auth

    async def add(route):
        req = route.request
        if any(wants(u, req.url) for u in urls):
            await route.continue_(headers={**req.headers, "authorization": f"Bearer {token}"})
        else:
            await route.continue_()

    await ctx.route("**/*", add)


MISSING_BROWSER = "Executable doesn't exist"  # same string as _lib/browser_launch.py


def install_chromium() -> bool:
    """Download the Chromium build this Playwright expects. The runtime's browser cache
    is per machine and is cleared or outdated whenever canopy updates Playwright, so a
    walk on a fresh or updated runner otherwise dies before its first page. The sync
    walkthrough scripts share the same installer (`_lib/browser_launch.py`)."""
    from scripts.walkthrough._lib.browser_launch import install_browser  # noqa: PLC0415

    return install_browser("chromium", tag="first-use-walk")


async def launch_chromium(p, args: list[str] | None = None):
    """Launch Chromium, installing it once if this Playwright's build is missing."""
    try:
        return await p.chromium.launch(**({"args": args} if args else {}))
    except Exception as exc:  # noqa: BLE001 — anything but a missing build is re-raised below
        if MISSING_BROWSER not in str(exc) or not install_chromium():
            raise
    return await p.chromium.launch(**({"args": args} if args else {}))


async def walk(urls: list[str], identities: list[str], widths: list[int], out: pathlib.Path, max_shots: int) -> list[dict]:
    from playwright.async_api import async_playwright

    out.mkdir(parents=True, exist_ok=True)
    kwargs = {who: context_kwargs(who) for who in identities}  # fail on bad auth config BEFORE launching
    rows: list[dict] = []
    async with async_playwright() as p:
        browser = await launch_chromium(p)
        for who in identities:
            for w in widths:
                h = 844 if w < 600 else 900
                opts = dict(kwargs[who])
                bearer = opts.pop("bearer", None)
                ctx = await browser.new_context(viewport={"width": w, "height": h}, **opts)
                if bearer:
                    await with_bearer(ctx, urls, bearer)
                for i, url in enumerate(urls, 1):
                    rows.append(await walk_one(ctx, url, f"u{i}-{identity_tag(who)}-{w}", who, w, out, max_shots))
                await ctx.close()
        await browser.close()
    return rows


# --------------------------------------------------------------------- reporting
NO_IDENTITY = "NO MEMBER IDENTITY — pass --token-env/--storage-state"


def identity_label(spec: str) -> str:
    """Who a walk identity really is, as printed in summary.md."""
    slug, src = caller_slug()
    if spec == "anon":
        return "anon — no credentials"
    if spec == "self":
        return f"{slug} (the calling agent, from {src}; canopy's identity for this session)"
    kind, _, val = spec.partition(":")
    return f"{'bearer token from $' if kind == 'token' else 'storage_state '}{val} (explicit)"


def default_identities() -> tuple[list[str], list[str]]:
    """(identities, warnings) when no --as/--token-env/--storage-state was given."""
    slug, _ = caller_slug()
    why = "no calling agent resolved (CANOPY_AGENT unset, no plugin.json above cwd)"
    if slug:
        try:
            caller_token(slug)
            return ["anon", "self"], []
        except IdentityError as e:
            why = str(e)
    return ["anon"], [f"{NO_IDENTITY} ({why}); walked anonymous only, no other agent's identity was borrowed"]


def summary(rows: list[dict], warnings: list[str] | None = None) -> str:
    anon_by = {(r["requested"], r["width"]): r for r in rows if r["identity"] == "anon"}
    warnings = list(warnings or [])
    body: list[str] = []
    for r in rows:
        body.append(f"## {r['tag']} — {r['identity']} @ {r['width']}px")
        body.append(f"- requested: {r['requested']}")
        if r.get("error"):
            warnings.append(f"WALK FAILED {r['tag']}: {r['error']}")
            body += [f"- **FAILED**: {r['error']}", ""]
            continue
        bounced = r["requested"].split("?")[0] not in r["url"]
        landed = r["url"] if not bounced else r["url"].split("?")[0]
        note = "  ← REDIRECTED" if bounced else ""
        if is_login_wall(r):
            note += "  ← SIGN-IN WALL: this is this identity's first view"
        body.append(f"- landed: {landed} (HTTP {r['status']}){note}")
        body.append(f"- title: {r['page_title']!r}; first heading: {(r['headings'] or ['(none)'])[0]!r}")
        sc = r["scroller"]
        body.append(
            f"- scroller: document {sc['scrollHeight']}px tall"
            f"{', plus ' + str(len(sc.get('boxes') or [])) + ' inner scroll box(es)' if sc.get('boxes') else ''}"
            f" → {r['scroll_shots']} scroll shots"
            f"{'' if r['network_idle'] else '; never reached networkidle (polling page) — settled on a delay'}"
        )
        for b in sc.get("boxes") or []:
            if b.get("first_shot") and b["last_shot"] >= b["first_shot"]:
                span = f"shots {b['first_shot']:02d}-{b['last_shot']:02d}" + ("" if b.get("complete") else " — PARTIAL: shot cap reached, raise --max-shots")
            else:
                span = "NOT CAPTURED: shot cap reached, raise --max-shots"
            body.append(f"  - inner box {b['label']}: {b['scrollHeight']}px in a {b['clientHeight']}px window → {span}")
        for f in sc.get("frames") or []:
            if f.get("error"):
                body.append(f"  - frame {f['url'][:100]}: NOT CAPTURED ({f['error']}) — its text is read, its shots are missing")
                continue
            if f["last_shot"] >= f["first_shot"]:
                done = f.get("complete") and all(b.get("complete") for b in f.get("boxes") or [])
                span = f"shots {f['first_shot']:02d}-{f['last_shot']:02d}" + ("" if done else " — PARTIAL: shot cap reached, raise --max-shots")
            else:
                span = "NOT CAPTURED: shot cap reached, raise --max-shots"
            extra = f" + {len(f['boxes'])} inner box(es)" if f.get("boxes") else ""
            body.append(f"  - frame {f['url'][:100]}: document {f['scrollHeight']}px{extra} → {span}")
        why = guest_reason(r, anon_by.get((r["requested"], r["width"])))
        if why:
            warnings.append(f"MEMBER WALK RAN AS GUEST {r['tag']} ({r['identity']}): {why}")
            body.append(f"- **MEMBER WALK RAN AS GUEST** — {why}. Not evidence for a signed-in view.")
        seen: dict[tuple, int] = {}
        for c in r["risky"]:
            k = (c["risk"], _norm(c["label"])[:80], c["disabled"])
            seen[k] = seen.get(k, 0) + 1
        body.append(f"- committing/destructive buttons ({len(r['risky'])}):")
        for (risk, label, dis), n in list(seen.items())[:RISKY_CAP]:
            body.append(f"  - [{risk}] {label!r}{' ×' + str(n) if n > 1 else ''}{' (disabled)' if dis else ''}")
        if len(seen) > RISKY_CAP:
            body.append(f"  - … and {len(seen) - RISKY_CAP} more distinct controls beyond the cap (see {r['tag']}.json)")
        longs = long_passages(r.get("text", ""))
        body.append(f"- passages of {LONG_WORDS}+ words ({len(longs)}) — question 8:")
        body += [f"  - ({n} words) {t[:160]!r}{'…' if len(t) > 160 else ''}" for n, t in longs]
        figs = figures(r.get("text", ""))
        body.append(f"- figures on screen ({len(figs)}) — for the numbers-agree ledger:")
        body += [f"  - {f!r}" for f in figs]
        body.append("")
    head = ["# First-use walk", ""]
    specs = list(dict.fromkeys(r["identity"] for r in rows))
    head += ["## Walked as", *[f"- {identity_label(s)}" for s in specs], ""]
    framed = [r["tag"] for r in rows if not r.get("error") and r.get("frames")]
    if framed:
        head += [f"Text and controls include {len(framed)} view(s) whose content renders in an iframe.", ""]
    if warnings:
        head += ["## ⚠ Read first", *[f"- **{x}**" for x in warnings], ""]
    return "\n".join(head + body)


QUESTIONS = [
    "What is this page for?",
    "What do they want me to do, and where?",
    "What is the dangerous first click?",
    "Whose words are these?",
    "Is the scaffolding meant for this audience?",
    "What happens after I act?",
    "Does it look finished? (broken layout, clashing styles, overflow, empty or cramped areas)",
    "Is any explanation too long? (quote the worst; what field, chip, count or table replaces it?)",
]
PLACEHOLDER = "TODO"
FIX_KIND_HEADER = "Fix (mechanical/options/redesign)"
LONG_WORDS = 40  # one on-screen passage at or past this many words is an explanation doing structure's job
LONG_CAP = 5
FIGURE_CAP = 40
_NUMBER = re.compile(r"\d[\d,.]*")


def long_passages(text: str, limit: int = LONG_WORDS) -> list[tuple[int, str]]:
    """On-screen passages of `limit`+ words, longest first: the candidates for question 8."""
    seen: dict[str, int] = {}
    for line in (text or "").splitlines():
        line = " ".join(line.split())
        n = len(line.split())
        if n >= limit:
            seen[line] = n
    return sorted(((n, t) for t, n in seen.items()), reverse=True)[:LONG_CAP]


def figures(text: str) -> list[str]:
    """Short on-screen lines that carry a number: the raw material for the numbers-agree ledger."""
    out: list[str] = []
    for line in (text or "").splitlines():
        line = " ".join(line.split())
        if line and len(line.split()) <= 12 and _NUMBER.search(line) and line not in out:
            out.append(line)
    return out[:FIGURE_CAP]


PHONE_MAX_WIDTH = 600
# The one question a narrow view adds over the same page at desktop width.
PHONE_QUESTION = 7


def view_key(r: dict) -> tuple:
    """Views with the same key showed a newcomer the same screen: same identity and width,
    same landed page (query dropped) and same text. Twenty URLs that all bounce to one
    sign-in wall are one view to read, not twenty."""
    landed = urlparse(r.get("url") or "")
    return (r["identity"], r["width"], landed.netloc, landed.path, _norm(r.get("text", "")))


def group_views(rows: list[dict]) -> list[list[dict]]:
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        key = ("failed", r["tag"]) if r.get("error") else view_key(r)
        groups.setdefault(key, []).append(r)
    return list(groups.values())


def findings_template(rows: list[dict]) -> str:
    lines = [
        "# First-use findings",
        "",
        f"Fill every `{PLACEHOLDER}` from the shots BEFORE opening code (SKILL step 3).",
        "`python -m scripts.first_use.walk --check-findings <this dir>` must pass before step 4.",
        "Severity: S1 harmful · S2 misleading · S3 blocks comprehension · S4 friction.",
        "Fix: `mechanical` (one clear change, safe to batch) · `options` (several reasonable fixes, someone",
        "picks) · `redesign` (changes structure or meaning, the owner decides). Blank = mechanical.",
        f"Views that landed on the same screen share a section. A view under {PHONE_MAX_WIDTH}px asks only",
        f"question {PHONE_QUESTION}; its other answers are the desktop view's, so add a finding only for what differs.",
        "",
    ]
    for group in group_views(rows):
        r = group[0]
        tags = ", ".join(x["tag"] for x in group)
        lines += [f"## {tags} — {r['identity']} @ {r['width']}px", *[x["requested"] for x in group], ""]
        if r.get("error"):
            lines += [f"Walk FAILED ({r['error']}). Re-run it, or replace this line with `UNWALKED: <reason>`.", ""]
            continue
        asked = [PHONE_QUESTION] if r["width"] < PHONE_MAX_WIDTH else range(1, len(QUESTIONS) + 1)
        lines += ["| # | Newcomer question | Answer (cold, from the shots) |", "|---|---|---|"]
        lines += [f"| {i} | {QUESTIONS[i - 1]} | {PLACEHOLDER} |" for i in asked]
        lines += ["", f"| S | Finding | Kind (UI/data/misread) | file:line | Proposed fix (structure, not copy) | {FIX_KIND_HEADER} |",
                  "|---|---|---|---|---|---|",
                  f"| {PLACEHOLDER} | {PLACEHOLDER} | {PLACEHOLDER} | {PLACEHOLDER} | {PLACEHOLDER} | {PLACEHOLDER} |", ""]
    lines += [
        "## Numbers that should agree — across every view above",
        "",
        "One row per figure that two views (or a view and the source of truth) both show for the same",
        "scope and date. Use summary.md's 'figures on screen'. Source of truth = a read-only API/MCP call,",
        "not another screen. If no figure repeats anywhere, replace the row with `N/A: <why>`.",
        "",
        "| Figure | View A says | View B says | Source of truth says | Agree? (yes / no → S-level) |",
        "|---|---|---|---|---|",
        f"| {PLACEHOLDER} | {PLACEHOLDER} | {PLACEHOLDER} | {PLACEHOLDER} | {PLACEHOLDER} |",
        "",
    ]
    return "\n".join(lines)


def check_findings(path: pathlib.Path) -> list[str]:
    """Problems that stop step 4 (opening code). Empty list = the cold read is done."""
    f = path / "findings.md" if path.is_dir() else path
    if not f.is_file():
        return [f"{f} does not exist — run the walk first (it writes findings.md)"]
    problems: list[str] = []
    tag = ""
    for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
        if line.startswith("## "):
            tag = line[3:].split(" — ")[0]
        elif line.startswith("|") and re.search(rf"\|\s*{PLACEHOLDER}\s*(?=\|)", line):
            problems.append(f"line {n} ({tag}): unfilled {PLACEHOLDER} cell: {line.strip()[:80]}")
        elif "FAILED" in line and line.startswith("Walk FAILED"):
            problems.append(f"line {n} ({tag}): walk failed and was neither re-run nor marked UNWALKED")
    return problems


#: first-use severity -> the DDD findings contract's severity. S1/S2 leave the newcomer
#: harmed or misled, S3 stuck: those block a product-objective run; S4 rides the polish pass.
DDD_SEVERITY = {"S1": "high", "S2": "high", "S3": "medium", "S4": "low"}
_FINDING_ROW = re.compile(r"^\|\s*(S[1-4])\s*\|([^|]*)\|([^|]*)\|([^|]*)\|(?:([^|]*)\|)?(?:([^|]*)\|)?\s*$")


def fix_kind(cell: str) -> str:
    """The Fix column -> the DDD contract's ``fix_kind``. A structural change reaches the
    decision gate (``scripts.ddd.gate --from-findings``) instead of the auto-fix batch:
    ``redesign`` (also written structural / structure) and ``options`` pass through.
    A blank cell, a missing column (a findings.md from before it existed) or anything
    else is ``mechanical``: the template's TODO already forces a choice on a fresh walk."""
    c = (cell or "").strip().lower()
    if c.startswith(("redesign", "structur")):
        return "redesign"
    if c.startswith("option"):
        return "options"
    return "mechanical"


_FIX_KIND_RANK = {"mechanical": 0, "options": 1, "redesign": 2}


def ddd_findings(path: pathlib.Path) -> list[dict]:
    """The filled findings.md's ranked findings, in the DDD findings contract
    (``first_use_findings.json``; scripts.ddd.assemble stamps ``source: first_use``).
    A finding written under several views is one finding naming all of them; a row whose
    Kind is ``misread`` is the reviewer withdrawing it and is dropped."""
    f = path / "findings.md" if path.is_dir() else path
    out: dict[str, dict] = {}
    tags = ""
    for line in f.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            tags = line[3:].split(" — ")[0]
            continue
        m = _FINDING_ROW.match(line)
        if not m:
            continue
        sev, detail, kind, where, fix, how = ((x or "").strip() for x in m.groups())
        if not detail or kind.lower().startswith("misread"):
            continue
        g = out.setdefault(detail, {
            "scene": "entry",
            "dimension": "first_use",
            "severity": DDD_SEVERITY[sev],
            "first_use_severity": sev,
            "route": "PRODUCT",
            "fix_kind": fix_kind(how),
            "detail": detail,
            "kind": kind,
            "location": where,
            "views": [],
            "fix_recommendation": fix,
        })
        g["views"] += [t.strip() for t in tags.split(",") if t.strip() and t.strip() not in g["views"]]
        if _FIX_KIND_RANK[fix_kind(how)] > _FIX_KIND_RANK[g["fix_kind"]]:
            g["fix_kind"] = fix_kind(how)  # one view calling it structural is enough to stop the auto-fix
    return sorted(out.values(), key=lambda g: g["first_use_severity"])


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("urls", nargs="*")
    ap.add_argument("--out")
    ap.add_argument("--as", dest="identities", default=None,
                    help="comma list of anon | self | token:VAR | state:FILE, walked together with any "
                         "--token-env/--storage-state (default: anon + those identities, else anon + the CALLING agent ('self'))")
    ap.add_argument("--token-env", action="append", default=[], metavar="VAR",
                    help="member identity: bearer token read from env var VAR (e.g. ACE_WEB_PAT_TOKEN)")
    ap.add_argument("--storage-state", action="append", default=[], metavar="FILE",
                    help="member identity: Playwright storage_state with session cookies (e.g. ~/.ace/labs-session.json)")
    ap.add_argument("--widths", default="1440,390")
    ap.add_argument("--max-shots", type=int, default=25)
    ap.add_argument("--check-findings", metavar="DIR", help="gate: exit 1 unless findings.md has no TODO cells")
    ap.add_argument("--ddd-findings", nargs=2, metavar=("DIR", "OUT_JSON"),
                    help="write DIR/findings.md's ranked findings as a DDD findings file (first_use_findings.json)")
    ap.add_argument("--controls", action="store_true",
                    help="list every control and where it leads; a page on this machine is pressed, with real saves on its "
                         "own server, a live page never. Exit 0 all looked at, 3 some not; it is no verdict")
    ap.add_argument("--seconds", type=float, default=220, help="with --controls: stop pressing after this long")
    ap.add_argument("--skip", type=int, default=0, help="with --controls: go on after this many controls")
    a = ap.parse_args()

    if a.ddd_findings:
        walk_dir, dest = (pathlib.Path(x) for x in a.ddd_findings)
        problems = check_findings(walk_dir)
        if problems:
            print("first-use-review: findings.md is incomplete — finish the cold read first.", file=sys.stderr)
            return 1
        found = ddd_findings(walk_dir)
        dest.write_text(json.dumps({"findings": found}, indent=1), encoding="utf-8")
        print(f"{len(found)} first-use finding(s) -> {dest}")
        return 0

    if a.check_findings:
        problems = check_findings(pathlib.Path(a.check_findings))
        for p in problems:
            print(p, file=sys.stderr)
        if problems:
            print("first-use-review: findings.md is incomplete — do the cold read (step 3) before opening code.", file=sys.stderr)
        return 1 if problems else 0

    if not a.urls or not a.out:
        ap.error("urls and --out are required")
    extra = [f"token:{v}" for v in a.token_env] + [f"state:{v}" for v in a.storage_state]
    warns: list[str] = []
    out = pathlib.Path(a.out).expanduser().resolve()
    if a.controls:
        from scripts.first_use import controls  # noqa: PLC0415 -- it imports this module

        named = a.identities or extra
        whos = resolve_identities(a.identities, extra)[0] if named else ["anon"]
        return controls.main(a.urls, whos, out, a.seconds, a.skip)
    identities, warns = resolve_identities(a.identities, extra)
    rows = asyncio.run(walk(a.urls, identities, [int(x) for x in a.widths.split(",")], out, a.max_shots))
    md = summary(rows, warns)
    (out / "summary.md").write_text(md, encoding="utf-8")
    (out / "findings.md").write_text(findings_template(rows), encoding="utf-8")
    # This line is what first_use_gate.py reads from the transcript (the command line only
    # holds "$WALK", unexpanded). It goes first AND last: a long summary gets cut to a
    # preview in the tool result, and the first line always survives that.
    print(written_line(out))
    print(md)
    print(f"\n{written_line(out)}")
    return 1 if any(r.get("error") for r in rows) else 0


def written_line(out: pathlib.Path) -> str:
    """The stable, absolute 'where is findings.md' line (pinned by tests/hooks/test_first_use_gate.py)."""
    return f"findings.md written to {out}/ — fill it before opening code."


def resolve_identities(as_arg: str | None, extra: list[str]) -> tuple[list[str], list[str]]:
    """(identities, warnings) from --as and the --token-env/--storage-state identities.
    --as with either of those walks both: dropping a credential the caller named would
    walk a member view nobody asked to skip."""
    if as_arg:
        return list(dict.fromkeys([*as_arg.split(","), *extra])), []
    if extra:
        return ["anon", *extra], []
    return default_identities()


if __name__ == "__main__":
    sys.exit(main())
