"""List every control of a page and, on a copy on this machine, press each one. Entry: ``walk.py --controls``.

A demo was once reported working while some of its screens were made up: buttons that only changed
the picture, saves that never reached a server. The check behind that report only saw pages load.

**On a live page nothing is pressed.** The controls are listed with where each one leads, as far as
the page itself says. A stop on "saves" while pressing a live page does not hold: a page can save
while you type, with a GET, from a worker, or on its next load.

**A page on this machine is pressed** (localhost, 127.0.0.1, or a file). Its own server gets real
saves and deletes, so use a copy with test data. The browser cannot reach any other machine, and no
agent's token is sent. What this cannot see: a local server that itself passes requests on to a
live one, such as a dev server with a proxy. Do not use it on such a copy.

The report says what was seen and never that something works. Its lists, worst first: did nothing;
changed only the screen; only read from the server or opened a page; sent something to the server.
A save belongs in the last one. A request is credited to a press by time. So the page is first left
alone, then its fields are filled in, then an empty spot is clicked: what it sends then (a poll, a
draft, a click counter) counts for no control, and is named.
"""
from __future__ import annotations

import asyncio
import ipaddress
import pathlib
import re
import time
from collections import Counter
from urllib.parse import urlparse

from scripts.first_use import walk as fw

ONWARD = re.compile(r"\b(next|continue|proceed)\b", re.I)
SIGN_OUT = re.compile(r"\b(sign|log)[ _-]?(out|off)\b", re.I)
#: The browser's own network, not a filter in the page: workers, sockets and popups go through it too.
ONLY_THIS_MACHINE = ["--proxy-server=http://127.0.0.1:9",
                     "--proxy-bypass-list=<-loopback>;localhost;*.localhost;127.0.0.1;[::1]",
                     "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"]
REDRAWN = 5     # how many controls with a name the page already had are pressed again when a press draws them anew
DEPTH = 3       # a control, one it shows, one that shows
IDLE_S = 5.0    # how long the page is watched once for what it asks by itself
WATCH_S = 0.9   # and again before each press
AFTER_TYPING_S = 1.8
LOOKS_S = (0.8, 2.5)  # a save that waits a moment: look a second time before saying "nothing"
BUTTONS = ("button", "input submit", "input image")
TYPED = {"email": "first-use@example.org", "number": "7", "url": "https://example.org/", "tel": "5550100",
         "date": "2030-01-15"}

# Runs in every frame before the page's own code, so that it sees which elements get a click handler.
_INIT_JS = r"""(() => {
  if (window.__firstUse) return;
  const heard = new WeakSet(), did = [];
  const add = EventTarget.prototype.addEventListener;
  EventTarget.prototype.addEventListener = function (type, ...rest) {
    if (/^(click|mousedown|mouseup|pointerdown|pointerup)$/.test(type) && this instanceof Element) heard.add(this);
    return add.call(this, type, ...rest);
  };
  const shadow = Element.prototype.attachShadow;
  Element.prototype.attachShadow = function (o) { return shadow.call(this, { ...o, mode: 'open' }); };
  let worker = false;
  if (navigator.serviceWorker) {
    const register = navigator.serviceWorker.register;
    navigator.serviceWorker.register = function (...a) { worker = true; return register.apply(this, a); };
  }
  window.print = () => did.push('opened the print window');
  if (navigator.clipboard) navigator.clipboard.writeText = async () => { did.push('copied text'); };
  const TAGS = 'button,a[href],summary,select,input:not([type=hidden]),textarea,[role=button],[role=link],[role=tab],' +
    '[role^=menuitem],[role=switch],[role=option],[role=checkbox],[role=radio],[role=combobox],[role=slider],[role=treeitem],[onclick]';
  const react = e => Object.keys(e).some(k => k.startsWith('__reactProps$') && e[k] && (e[k].onClick || e[k].onMouseDown || e[k].onPointerDown));
  // A handler on the document (jQuery, Django pages) names no element; the hand cursor its author gave does.
  const hand = e => getComputedStyle(e).cursor === 'pointer' && !(e.parentElement && getComputedStyle(e.parentElement).cursor === 'pointer') &&
    !e.closest(TAGS) && !(e.tagName === 'LABEL' && e.control && shown(e.control));
  const hidden = e => e.tagName === 'LABEL' && e.control && !shown(e.control);
  // React puts a handler that does nothing on its root.
  const empty = f => /\{\s*\}$/.test(String(f));
  const everything = (root, out = []) => {
    for (const e of root.querySelectorAll('*')) { out.push(e); if (e.shadowRoot) everything(e.shadowRoot, out); }
    return out;
  };
  const typing = e => e.tagName === 'TEXTAREA' || (e.tagName === 'INPUT' &&
    !['button', 'submit', 'image', 'reset', 'checkbox', 'radio', 'range', 'file', 'color'].includes(e.type));
  const shown = e => e.getClientRects().length > 0 && getComputedStyle(e).visibility !== 'hidden';
  const text = s => (s || '').replace(/\s+/g, ' ').trim().slice(0, 100);
  const name = e => text(e.getAttribute('aria-label')) || (e.tagName === 'SELECT' ? '' : text(e.innerText || e.textContent)) ||
    text(e.labels && e.labels[0] && e.labels[0].innerText) || text(e.value) || text(e.title) || text(e.placeholder) || text(e.name);
  let had = new WeakSet();
  const all = () => {
    const n = {};
    return everything(document).filter(e => !['HTML', 'BODY'].includes(e.tagName) && (e.matches(TAGS) || heard.has(e) || react(e) || (typeof e.onclick === 'function' && !empty(e.onclick)) || hidden(e) || hand(e)) && shown(e)).map(e => {
      const kind = e.getAttribute('role') || (e.tagName === 'INPUT' ? 'input ' + e.type : e.tagName.toLowerCase());
      const id = [kind, name(e), e.getAttribute('href') || ''].join('|');
      n[id] = (n[id] || 0) + 1;
      const form = e.form && ['submit', 'image'].includes(e.type) ? e.form : null;
      return { e, c: { key: id + '|' + n[id], kind, label: name(e), typing: typing(e), fresh: !had.has(e),
        off: !!e.disabled || e.getAttribute('aria-disabled') === 'true',
        open: ['page', 'true'].includes(e.getAttribute('aria-current')) || e.getAttribute('aria-selected') === 'true',
        href: e.tagName === 'A' ? e.href : null,
        form: form && form.getAttribute('action') !== null ? form.method.toUpperCase() + ' ' + form.action : null } };
    });
  };
  window.__firstUse = {
    list: () => all().map(x => x.c),
    get: key => (all().find(x => x.c.key === key) || {}).e || null,
    mark: () => { had = new WeakSet(all().map(x => x.e)); did.length = 0; },
    fill: (e, mark, typed) => {
      const set = (f, v) => {
        Object.getOwnPropertyDescriptor(Object.getPrototypeOf(f), 'value').set.call(f, v);
        for (const t of ['input', 'change']) f.dispatchEvent(new Event(t, { bubbles: true }));
      };
      const scope = e.closest('form,dialog,[role=dialog]') || document;
      let marked = false;
      for (const f of scope.querySelectorAll('input,textarea,select')) {
        if (f.disabled || f.readOnly || !shown(f)) continue;
        if (f.tagName === 'SELECT') { if (f.value) continue; const o = [...f.options].find(o => o.value); if (o) set(f, o.value); continue; }
        if (!typing(f)) continue;
        const old = f.value, v = typed[f.type] || mark;
        if (old === v) continue;
        set(f, v);
        // A form that is filled in already may save only a change; where the new text is not allowed, the old one stays.
        if (old && !f.validity.valid) set(f, old);
        marked = marked || !typed[f.type];
      }
      return marked;
    },
    worker: () => worker,
    away: () => { if (document.activeElement) document.activeElement.blur(); },
    refused: e => { const f = e.form && !e.form.noValidate && [...e.form.elements].find(x => x.willValidate && !x.validity.valid);
                    return f ? (name(f) || f.type) + ': ' + f.validationMessage : null; },
    state: () => {
      const store = s => { try { return Object.keys(s).map(k => k + '=' + s[k]); } catch (x) { return []; } };
      const els = everything(document);
      const tags = els.map(e => e.tagName + [...e.attributes].map(a => ' ' + a.name + '=' + a.value).join('') + ' ' +
        [...e.childNodes].filter(n => n.nodeType === 3).map(n => n.data).join('') +
        ('value' in e && e.tagName !== 'LI' ? ' value ' + e.value : '') + (e.checked ? ' checked' : '') + (e.scrollTop > 40 ? ' scrolled' : '') +
        (e.popover && e.matches(':popover-open') ? ' popover open' : ''));
      const at = document.activeElement;
      return { tags, store: [...store(localStorage), ...store(sessionStorage)], did: [...did],
               text: document.body ? document.body.innerText : '',
               field: at && (typing(at) || at.tagName === 'SELECT') ? name(at) || at.type : null };
    },
  };
})()"""


def on_this_machine(url: str) -> bool:
    u = urlparse(url)
    if u.scheme == "file":
        return True
    host = (u.hostname or "").lower()
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return str(ipaddress.ip_address(host)) in ("127.0.0.1", "::1")
    except ValueError:
        return False


def _page(url: str) -> str:
    u = urlparse(url)
    return f"{u.scheme}://{u.netloc}{u.path}"


def leads_to(c: dict) -> str:
    """Where the page says this control leads, without pressing it."""
    if c["off"]:
        return "switched off"
    if c["href"]:
        return "this page's top" if c["href"].endswith("#") else c["href"]
    if c["form"]:
        return f"sends the form: {c['form']}"
    if c["typing"]:
        return "a field to type in"
    return "the page does not say; only pressing tells"


def left_alone(c: dict) -> str | None:
    if c["off"] and c["kind"] not in BUTTONS:
        return "switched off"
    if c["typing"]:
        return "a field: filled in before the buttons beside it are pressed; Enter was not pressed in it"
    if c["open"]:
        return "the tab or page already open"
    if SIGN_OUT.search(c["label"]) or SIGN_OUT.search(c["href"] or ""):
        return "signs out"
    if c["href"] and not re.match(r"(https?|file|javascript):", c["href"]):
        return "opens another program"
    if c["href"] and re.match(r"https?:", c["href"]) and not on_this_machine(c["href"]):
        return f"leads off this machine: {c['href']}"
    return None


def _writes(asked: list[str]) -> bool:
    return any(not x.startswith("GET ") for x in asked)


def group(did: dict) -> str:
    if _writes(did["asked"]):
        return "sent"
    if _writes(did["unsure"]):
        return "unsure"
    if did["asked"] or did["opened"]:
        return "read"
    return "screen" if any(not x.startswith("script error") for x in did["other"]) else "nothing"


# ------------------------------------------------------------------------ reading
async def in_frames(page, js: str, arg=None) -> list[tuple[int, object]]:
    from scripts.walkthrough._lib.auth_scope import content_frames  # noqa: PLC0415

    out = []
    for i, frame in enumerate([page.main_frame, *content_frames(page)]):
        try:
            out.append((i, await frame.evaluate(js, arg)))
        except Exception:  # noqa: BLE001 -- a frame that left while it was read
            continue
    return out


async def read(page) -> list[dict]:
    return [{**c, "frame": i, "key": f"{i}|{c['key']}"} for i, cs in await in_frames(page, "() => window.__firstUse.list()") for c in cs]


async def scroll_through(page) -> None:
    """Some of a page is drawn only when it is scrolled to."""
    await in_frames(page, """async () => {
        for (let y = 0, n = 0; n < 12 && y < document.documentElement.scrollHeight; n++, y += innerHeight * .9) {
            scrollTo(0, y); await new Promise(r => setTimeout(r, 40)); }
        scrollTo(0, 0); }""")


async def find(page, c: dict):
    from scripts.walkthrough._lib.auth_scope import content_frames  # noqa: PLC0415

    frames = [page.main_frame, *content_frames(page)]
    if c["frame"] >= len(frames):
        return None
    got = await frames[c["frame"]].evaluate_handle("k => window.__firstUse.get(k)", c["key"].partition("|")[2])
    return got.as_element()


async def state(page) -> dict:
    parts = [s for _, s in await in_frames(page, "() => window.__firstUse.state()")]
    return {"tags": Counter(t for s in parts for t in s["tags"]), "store": sorted(x for s in parts for x in s["store"]),
            "did": [x for s in parts for x in s["did"]], "text": "\n".join(s["text"] for s in parts),
            "field": next((s["field"] for s in parts if s["field"]), None)}


def _shape(tag: str) -> str:  # numbers left out: a clock, a counter
    return re.sub(r"\d+", "0", tag)


def moved(a: dict, b: dict) -> set[str]:
    return {_shape(t) for t in [*(a["tags"] - b["tags"]), *(b["tags"] - a["tags"])]}


# ------------------------------------------------------------------------ pressing
class Copy:
    """One page on this machine, pressed one control at a time, each on a fresh load."""

    def __init__(self, browser, url: str, opts: dict) -> None:
        self.browser, self.url, self.opts = browser, url, opts
        self.by_itself: set[str] = set()  # what it sends when left alone, with what is in it
        self.by_typing: set[str] = set()  # addresses
        self.varies: set[str] = set()  # addresses that got something else each time, when left alone
        self.elsewhere: set[str] = set()
        self.asked: list[str] = []
        self.loaded: list[str] = []
        self.away: list[str] = []
        self.counters: list[str] = []
        self.any_click: Counter = Counter()  # addresses, and how often for one click
        self.worker = False
        self.running = 0

    async def load(self, pages: list) -> tuple:
        self.running = 0  # what the last page left unfinished never reports its end
        ctx = await self.browser.new_context(viewport={"width": 1440, "height": 900}, service_workers="block", **self.opts)
        await ctx.add_init_script(_INIT_JS)
        ctx.on("request", self._request)
        ctx.on("response", self._response)
        for event in ("requestfinished", "requestfailed"):
            ctx.on(event, lambda _r: setattr(self, "running", max(0, self.running - 1)))
        ctx.on("page", pages.append)
        page = await ctx.new_page()
        pages.clear()
        page.on("websocket", lambda ws: ws.on("framesent", lambda d: self.asked.append(f"websocket {urlparse(ws.url).path}#{_shape(str(d))}")))
        await page.goto(self.url, wait_until="load", timeout=30000)
        await self._settle(page, 0.3)
        await scroll_through(page)
        await self._settle(page, 0.2)
        return ctx, page

    def _request(self, r) -> None:
        self.running += 1
        if r.url.startswith("http") and not on_this_machine(r.url):
            self.elsewhere.add(urlparse(r.url).netloc)
            self.away.append(f"{r.method} {urlparse(r.url).netloc}")
        elif r.resource_type == "document" and r.frame.parent_frame is None:
            self.loaded.append(r.url)
            if r.method != "GET":
                self.asked.append(f"{r.method} {urlparse(r.url).path}")
        elif r.resource_type == "ping":
            self.counters.append(f"{r.method} {urlparse(r.url).path} (a beacon, which nobody waits for)")
        elif r.resource_type not in ("image", "stylesheet", "font", "script", "media"):
            # What is sent tells a save from a poll of the same address; its numbers may differ each time.
            sent = f"#{_shape(r.post_data_buffer.decode('utf-8', 'replace'))}" if r.method != "GET" and r.post_data_buffer else ""
            self.asked.append(f"{r.method} {urlparse(r.url).path}{sent}")

    def _response(self, r) -> None:
        if r.status >= 400:
            self.asked.append(f"{r.request.method} {urlparse(r.url).path} answered {r.status}")

    async def _settle(self, page, quiet: float) -> None:
        await page.wait_for_timeout(quiet * 1000)
        until = time.monotonic() + 5
        while self.running and time.monotonic() < until:
            await page.wait_for_timeout(100)
        await page.wait_for_timeout(150)

    async def first(self) -> list[dict]:
        ctx, page = await self.load([])
        if not on_this_machine(page.url):
            raise RuntimeError(f"it leads off this machine, to {page.url}")
        self.asked.clear()
        await page.wait_for_timeout(IDLE_S * 1000)
        found = await read(page)
        self.by_itself = set(self.asked)
        addresses = Counter(x.partition("#")[0] for x in self.by_itself)
        self.varies = {x for x, n in addresses.items() if n > 1}
        self.asked.clear()
        self.worker = any(w for _, w in await in_frames(page, "() => window.__firstUse.worker()"))
        await in_frames(page, "([m, t]) => { window.__firstUse.fill(document.documentElement, m, t); window.__firstUse.away(); }", ["first use 0", TYPED])
        await page.wait_for_timeout(IDLE_S * 1000)
        self.by_typing = {x.partition("#")[0] for x in self.asked if x not in self.by_itself}
        self.asked.clear()
        await in_frames(page, "() => document.body && document.body.dispatchEvent(new MouseEvent('click', { bubbles: true, composed: true }))")
        await self._settle(page, WATCH_S)
        self.any_click = Counter(x.partition("#")[0] for x in self.asked if x not in self.by_itself)
        await ctx.close()
        return found

    def _whose(self, watched: set[str]) -> tuple[list, list, list]:
        """What was asked since the press: (this control's, cannot tell, the page's own)."""
        its, unsure, own = [], [], []
        clicks = Counter(x.partition("#")[0] for x in self.asked if x not in self.by_itself)
        for x in self.asked:
            where = x.partition("#")[0]
            if x in self.by_itself or (x in watched and where not in self.by_typing):
                own.append(where)
            elif where in self.varies or where in self.by_typing or clicks[where] > self.any_click[where] > 0:
                unsure.append(where)
            else:
                (own if self.any_click[where] else its).append(where)
        return tuple(list(dict.fromkeys(x)) for x in (its, unsure, own))

    async def press(self, path: list[dict]) -> tuple[dict, list[dict]]:
        """(what the last control of ``path`` did, the controls it showed)."""
        c = path[-1]
        rec = {"label": " > ".join(x["label"] or f"(no name, {x['kind']})" for x in path), "kind": c["kind"], "why_not": left_alone(c), "missed": False}
        if rec["why_not"]:
            return rec, []
        pages: list = []
        ctx, page = await self.load(pages)
        asks: list[str] = []
        chooser: list = []

        async def on_dialog(d) -> None:
            asks.append(f"asked {d.message[:80]!r}")
            await d.accept("first use" if d.type == "prompt" else "")

        mark = f"first use {abs(hash((c['key'], time.time()))) % 10**6}"

        async def fill(h, step: dict) -> bool:
            if step["kind"] not in BUTTONS and (step["kind"] == "select" or (step["href"] and "#" not in step["href"] and not step["href"].startswith("javascript"))):
                return False
            return await h.evaluate("(e, [m, t]) => window.__firstUse.fill(e, m, t)", [mark, TYPED])

        page.on("dialog", on_dialog)
        page.on("filechooser", chooser.append)
        page.on("pageerror", lambda e: asks.append(f"script error: {str(e)[:100]}"))
        page.on("download", lambda d: asks.append(f"downloaded {d.suggested_filename}"))
        try:
            for step in path[:-1]:
                handle = await find(page, step)
                if handle is None:
                    return {**rec, "missed": True, "why_not": f"{step['label']!r} was not there on a second load"}, []
                await fill(handle, step)
                await handle.click(timeout=3000)
                await self._settle(page, 0.6)
            handle = await find(page, c)
            if handle is None:
                return {**rec, "missed": True, "why_not": "not there on a second load"}, []
            typed = await fill(handle, c)
            if c["off"] and await handle.evaluate("e => !!e.disabled || e.getAttribute('aria-disabled') === 'true'"):
                return {**rec, "why_not": "switched off, also with its fields filled in"}, []
            # What the typing, the pointer and leaving the field set off is over before the press.
            await in_frames(page, "() => window.__firstUse.away()")
            await handle.hover(timeout=3000)
            await self._settle(page, AFTER_TYPING_S if typed else 0.2)
            before = {x["key"] for x in await read(page)}
            a = await state(page)
            self.asked.clear()
            await page.wait_for_timeout(WATCH_S * 1000)
            b = await state(page)
            restless, watched = moved(a, b), set(self.asked)
            await in_frames(page, "() => window.__firstUse.mark()")
            was = page.url
            self.asked.clear()
            self.loaded.clear()
            self.away.clear()
            self.counters.clear()
            asks.clear()
            refused = await handle.evaluate("e => window.__firstUse.refused(e)")
            if c["kind"] == "select":
                other = await handle.evaluate("e => [...e.options].filter(o => !o.disabled && !o.selected).map(o => o.value)[0]")
                if other is None:
                    return {**rec, "why_not": "a list with nothing else to choose"}, []
                await handle.select_option(other, timeout=3000)
            else:
                await handle.click(timeout=3000)
            did, shown = {}, []
            for quiet in LOOKS_S:
                await self._settle(page, quiet)
                now = await state(page)
                asked, unsure, own = self._whose(watched)
                other = [*asks, *now["did"]]
                opened = [x.url for x in pages if on_this_machine(x.url)]
                other += [f"opened a window with no page of this machine ({x.url})" for x in pages if not on_this_machine(x.url)]
                other += [f"tried to reach another machine: {x}" for x in dict.fromkeys(self.away)]
                if page.url.rstrip("#") != was.rstrip("#") or self.loaded:
                    if not self.loaded:
                        other.append(f"changed the address to {page.url}, and loaded no page")
                    elif page.url.partition("#")[0] == was.partition("#")[0]:
                        other.append(f"loaded this same page again ({page.url})")
                    else:
                        opened.append(page.url)
                if chooser:
                    other.append("opened a file chooser")
                if now["store"] != b["store"]:
                    other.append("wrote to this browser's own storage")
                if refused:
                    other.append(f"the form refused it ({refused})")
                if moved(b, now) - restless:
                    other.append("changed the screen")
                elif now["field"] and now["field"] != b["field"]:
                    other.append(f"moved to the field {now['field']!r}")
                if c["href"] and page.url == c["href"]:  # a plain link: it went where it says
                    own, unsure = own + unsure, []
                did = {"asked": asked, "unsure": unsure, "other": other, "opened": opened, "also": sorted({*own, *self.counters})}
                # A changed screen is no reason to stop looking: "Saving..." comes before the save.
                if group(did) == "sent" or self.loaded:
                    break
            if not self.loaded and _page(page.url) == _page(was):
                now = await read(page)
                again = [x for x in now if x["fresh"] and x["key"] in before]
                shown = [x for x in now if x["key"] not in before] + again[:REDRAWN]
                did["redrawn"] = [x["label"] for x in again[REDRAWN:]]
                if "changed the screen" in did["other"] and ONWARD.search(c["label"]):  # one button for every step
                    shown += [x for x in now if x["key"] == c["key"] and x not in shown and not x["off"]]
            elif page.url.partition("#")[0] != was.partition("#")[0]:
                did["other"].append(f"{len(await read(page))} control(s) there, not looked at: give this address of its own")
            if typed and any(re.match(r"(POST|PUT|PATCH|websocket)", x) for x in did["asked"]):
                did["kept"] = await self._there_later(mark)
            return {**rec, "did": did}, shown
        except Exception as e:  # noqa: BLE001 -- one control must not cost the others
            return {**rec, "missed": True, "why_not": f"could not be pressed: {str(e).splitlines()[0][:120]}"}, []
        finally:
            await ctx.close()

    async def _there_later(self, mark: str) -> bool:
        """Is the typed text there for somebody else: a new browser, with none of this one's storage?"""
        ctx, page = await self.load([])
        now = await state(page)
        await ctx.close()
        return mark in now["text"] or any(mark in t for t in now["tags"])


async def look(url: str, who: str, seconds: float, skip: int) -> dict:
    from playwright.async_api import async_playwright

    local = on_this_machine(url)
    opts = fw.context_kwargs(who)
    bearer = opts.pop("bearer", None)
    if local and bearer:
        raise SystemExit("first-use-walk: a page on this machine is pressed, so no agent's token goes with it: "
                         "use --as anon, or --storage-state for a test account of the copy")
    out = {"url": url, "who": who, "local": local, "controls": [], "done": [], "left": [], "elsewhere": [], "by_itself": [], "error": None,
           "deeper": 0, "skipped": 0, "worker": False}
    until = time.monotonic() + seconds
    async with async_playwright() as p:
        browser = await fw.launch_chromium(p, ONLY_THIS_MACHINE if local else [])
        try:
            if not local:
                ctx = await browser.new_context(viewport={"width": 1440, "height": 900}, **opts)
                await ctx.add_init_script(_INIT_JS)
                if bearer:
                    await fw.with_bearer(ctx, [url], bearer)
                page = await ctx.new_page()
                await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                try:
                    await page.wait_for_load_state("networkidle", timeout=fw.IDLE_WAIT_MS)
                except Exception:  # noqa: BLE001 -- a page that polls is never idle
                    pass
                await scroll_through(page)
                await page.wait_for_timeout(fw.SETTLE_MS)
                out["controls"] = await read(page)
                out["landed"] = page.url
                return out
            copy = Copy(browser, url, opts)
            out["controls"] = await copy.first()
            # What deletes comes last: it can take away what the others need.
            order = sorted(out["controls"], key=lambda c: fw.classify_control(c["label"]) == "destroy")
            todo, out["skipped"] = [[c] for c in order[skip:]], min(skip, len(order))
            seen: set[tuple[str, str]] = set()
            while todo:
                path = todo[0]
                if time.monotonic() > until:
                    break
                rec, shown = await copy.press(path)
                todo.pop(0)
                out["done"].append(rec)
                if len(path) < DEPTH:
                    new = [c for c in shown if (path[-1]["key"], c["key"]) not in seen]
                    seen |= {(path[-1]["key"], c["key"]) for c in new}
                    todo = [[*path, c] for c in new] + todo
                elif shown:
                    out["deeper"] += len(shown)
            out["left"] = [" > ".join(x["label"] for x in path) for path in todo]
            # One whose own controls are not all done is begun again: they are only reached through it.
            out["go_on"] = order.index(todo[0][0]) if todo else len(order)
            out["elsewhere"], out["worker"] = sorted(copy.elsewhere), copy.worker
            out["by_itself"] = sorted({x.partition("#")[0] for x in copy.by_itself} | copy.by_typing | set(copy.any_click))
        except Exception as e:  # noqa: BLE001 -- one page must not cost the others
            out["error"] = f"{type(e).__name__}: {str(e).splitlines()[0][:200]}"
        finally:
            await browser.close()
    return out


# ------------------------------------------------------------------------ reporting
def _table(head: tuple, rows: list[tuple]) -> list[str]:
    clean = [[re.sub(r"\s+", " ", str(x)).replace("|", "\\|") for x in row] for row in rows]
    return ["| " + " | ".join(head) + " |", "|" + "---|" * len(head), *("| " + " | ".join(r) + " |" for r in clean), ""]


def _said(did: dict) -> str:
    parts = [f"opened {u}" for u in did["opened"]]
    parts += [f"asked the server: {', '.join(did['asked'])}"] if did["asked"] else []
    parts += [f"CANNOT TELL whether this is its own: {', '.join(did['unsure'])}"] if did["unsure"] else []
    parts += did["other"]
    parts += [f"drew {len(did['redrawn'])} more control(s) anew, not pressed again: {', '.join(did['redrawn'][:8])}"] if did.get("redrawn") else []
    parts += [f"not counted, it happens without this control too: {', '.join(did['also'])}"] if did["also"] else []
    if "kept" in did:
        parts.append("the typed text is there in a new browser" if did["kept"] else "the typed text is NOT on this page in a new browser")
    return "; ".join(parts) or "nothing at all"


def report(pages: list[dict]) -> str:
    out = ["# The controls of each page", ""]
    for d in pages:
        out += [f"## {d['url']} as {fw.identity_label(d['who'])}", ""]
        if d["error"]:
            out += [f"**NOT LOOKED AT: {d['error']}**", ""]
            continue
        if not d["controls"]:
            out += ["**No control was found. That is no result: look at the page yourself.**", ""]
        if not d["local"]:
            out += [f"**NOTHING WAS PRESSED: this is a live page.** Its {len(d['controls'])} controls, by reading it. "
                    "Whether one does anything is not known from this; press them on a copy on this machine.", ""]
            if d.get("landed", d["url"]) != d["url"]:
                out += [f"It landed on {d['landed']}.", ""]
            out += _table(("Control", "Kind", "Leads to"), [(c["label"] or "(no name)", c["kind"], leads_to(c)) for c in d["controls"]])
            continue
        pressed = [r for r in d["done"] if not r["why_not"]]
        out += [f"{len(pressed)} pressed, {len(d['done']) - len(pressed)} not pressed, {len(d['left'])} not reached.", ""]
        out += [f"**The first {d['skipped']} were skipped, as asked.**", ""] if d["skipped"] else []
        out += [f"**{d['deeper']} control(s) appeared only after {DEPTH} presses and were not pressed.**", ""] if d["deeper"] else []
        for key, title in (("nothing", "Did nothing"), ("screen", "Changed only the screen: the page's own server was asked nothing"),
                           ("unsure", "Cannot tell: it sent something to an address the page also uses without it. Try it by hand"),
                           ("read", "Only read from the server, or opened a page: a save does not belong here"),
                           ("sent", "Sent something to the server: see that the address is one that saves")):
            rows = [(r["label"], r["kind"], _said(r["did"])) for r in pressed if group(r["did"]) == key]
            out += [f"### {title}: {len(rows)}", ""] + (_table(("Control", "Kind", "What was seen"), rows) if rows else [])
        rows = [(r["label"], r["kind"], r["why_not"]) for r in d["done"] if r["why_not"]]
        rows += [(x, "", f"not reached in time; go on with --skip {d['go_on']}") for x in d["left"]]
        if rows:
            out += ["### Not pressed", "", *_table(("Control", "Kind", "Why"), rows)]
        if d["by_itself"]:
            out += ["The page asks this when left alone, typed into or clicked anywhere, so by itself it is no sign of a save: " + ", ".join(d["by_itself"]) + ".", ""]
        if d["worker"]:
            out += ["**The page sets up a service worker, which is off here.** With it on, the page may answer its own requests, and "
                    "what is listed as sent may reach no server.", ""]
        if d["elsewhere"]:
            out += ["The page wanted other machines, which this browser cannot reach: " + ", ".join(d["elsewhere"]) + ".", ""]
    out += ["This is what was seen, not a pass. It does not see: a control that appears only on hover or by itself later, or that "
            "has neither a role, a click handler of its own nor a hand cursor; a drawing on a canvas; what starts more than about 4 seconds after "
            "the press; what a second press of the same control does, or a double click, or Enter in a field; a figure nobody computed; an answer made from made-up data, or that a POST only reads. A request is credited by time: a slow poll or a late draft can "
            "make a dead control look as if it had asked something.", ""]
    return "\n".join(out)


def main(urls: list[str], identities: list[str], out: pathlib.Path, seconds: float, skip: int) -> int:
    """0 every control was read (live) or tried (this machine), 3 some were not. Never a verdict on the page."""
    out.mkdir(parents=True, exist_ok=True)
    todo, began, pages = [(u, w) for u in urls for w in identities], time.monotonic(), []
    for i, (url, who) in enumerate(todo):
        pages.append(asyncio.run(look(url, who, (seconds - (time.monotonic() - began)) / (len(todo) - i), skip)))
    text = report(pages)
    (out / "controls.md").write_text(text, encoding="utf-8")
    print(f"controls.md written to {out}/\n{text}")
    return 3 if any(d["error"] or d["left"] or d["deeper"] or not d["controls"] or any(r["missed"] for r in d["done"]) for d in pages) else 0
