"""scripts.first_use.controls: a live page is only read; a page on this machine is pressed, and reaches nothing else."""
from __future__ import annotations

import asyncio
import contextlib
import http.server
import socket
import threading

import pytest

from scripts.first_use import controls as fc

PAGE = """<!doctype html><title>Demo</title><h1>Demo</h1><p id=clock>0</p><p id=out></p><p id=notes></p>
<button>Export report</button>
<button onclick="out.innerHTML='Plan saved <button>Dismiss</button>'">Save plan</button>
<form onsubmit="event.preventDefault();fetch('/api/note',{method:'POST',body:note.value}).then(()=>out.innerText='Saved')">
<input id=note aria-label=Note oninput="fetch('/api/typed',{method:'POST',body:'x'})"><button>Add note</button></form>
<button onclick="fetch('/api/lost',{method:'POST'})">Refresh</button>
<button onclick="setTimeout(()=>fetch('/api/late'),1000)">Late</button>
<button onclick="location='/other?archive=1'">Archive plan</button>
<button disabled>Approve</button><div id=row>Row</div><x-card></x-card>
<button onclick="menu.hidden=false">New plan</button><dialog id=menu2></dialog><div id=menu hidden><button onclick="fetch('/api/a')">Save</button></div>
<button onclick="team.hidden=false">Edit team</button><div id=team hidden><button onclick="out.innerText='Team saved'">Save</button></div>
<button onclick="far()">Far</button>
<a href="#">Help</a><a href="/logout">Sign out</a><a href="http://FAR/away">Away</a>
<script>setInterval(()=>{clock.innerText=Date.now();fetch('/api/poll')},400)
function far(){const w=new Blob(['fetch(`http://FAR/worker`,{method:`POST`,mode:`no-cors`})'])
new SharedWorker(URL.createObjectURL(w));new Worker(URL.createObjectURL(w));navigator.sendBeacon('http://FAR/beacon','x');new WebSocket('ws://FAR/ws')
fetch('http://FAR/x',{method:'POST',mode:'no-cors'}).catch(()=>0);open('http://FAR/popup')
const r=new RTCPeerConnection({iceServers:[{urls:'stun:127.0.0.2:UDP'}]});r.createDataChannel('a');r.createOffer().then(o=>r.setLocalDescription(o))}
row.addEventListener('click',()=>0)
customElements.define('x-card',class extends HTMLElement{connectedCallback(){this.attachShadow({mode:'open'}).innerHTML='<button>Inside</button>'}})
fetch('/api/list').then(r=>r.text()).then(t=>notes.innerText=t)</script>"""


# What a fresh reviewer got past the first version: made-up controls credited with something, or never mentioned.
TRICKS = """<!doctype html><h1>Tricks</h1><p id=o></p>
<form><input name=q aria-label=Q><button>Save profile</button></form>
<button onclick="history.pushState(0,'','?route=saved');o.innerText='Saved!'">Route</button>
<button onclick="navigator.sendBeacon('/api/telemetry','x');o.innerText='Saved'">Tracked</button>
<button onclick="this.innerText=='Edit'?(this.innerText='Store'):(o.innerText='Stored')">Edit</button>
<button onclick="view.innerHTML='<button>Keep</button>'">Billing</button><div id=view><button onclick="fetch('/api/k',{method:'POST'})">Keep</button></div>
<button onclick="prompt('Name?')&&fetch('/events/',{method:'POST'})">Rename</button>
<input aria-label=Draft oninput="setTimeout(()=>fetch('/api/draft',{method:'POST',body:draft()}),700)">
<span style="cursor:pointer">Delegated</span><div id=prop>Prop</div>
<form onsubmit="event.preventDefault();fetch('/graphql',{method:'POST',body:'{save}'})"><input aria-label=T oninput="t.disabled=!value"><button id=t disabled>Typed</button></form>
<script>const draft=()=>'d';document.addEventListener('click',e=>fetch('/api/log',{method:'POST',body:e.target.innerText}));document.querySelector('h1').onclick=function noop(){};navigator.serviceWorker.register('/sw.js').catch(()=>0);prop.onclick=()=>0;setInterval(()=>fetch('/graphql',{method:'POST',body:'{poll}'}),500)</script>"""

# Real saves a fresh reviewer saw called dead, and controls that were left out.
REAL = """<!doctype html><h1>Real</h1><p id=o></p>
<form onsubmit="event.preventDefault();n.value!='Ann'&&fetch('/api/name',{method:'POST',body:n.value})"><input id=n aria-label=N value=Ann><button>Save name</button></form>
<button onclick="o.innerText='Saving...';setTimeout(()=>fetch('/api/plan',{method:'POST'}),900)">Save plan</button>
<button onclick="step.innerText=='1'?step.innerText='2':wiz.innerHTML='<button onclick=fetch(`/api/make`,{method:`POST`})>Create</button>'">Next</button><i id=step>1</i><div id=wiz></div>
<a href="?tab=team">Team</a><div><input aria-label=L id=l><a href="#" onclick="l.value&&fetch('/api/link',{method:'POST'})">Save link</a></div>
<button popovertarget=pop>Menu</button><div popover id=pop>Open</div><button>Dead</button>
<button onclick="fetch('/api/beat',{method:'POST',body:'save'})">Shared</button>
<div style="height:3000px"></div><div id=low></div>
<script>setInterval(()=>fetch('/api/beat',{method:'POST',body:Math.random().toString(36)+'x'}),250)
new IntersectionObserver((s,w)=>s[0].isIntersecting&&(low.innerHTML='<button onclick=fetch(`/api/low`,{method:`POST`})>Low</button>',w.disconnect())).observe(low)</script>"""
PAGES = {"/": PAGE, "/tricks": TRICKS, "/real": REAL}


@pytest.fixture
def site(monkeypatch):
    """A page on this machine (it answers at once, so the waits are short), and a second server standing for a live one: reached by the machine's own name."""
    for name, value in {"IDLE_S": 1, "WATCH_S": 0.5, "AFTER_TYPING_S": 0.5, "LOOKS_S": (0.4, 1.2)}.items():
        monkeypatch.setattr(fc, name, value)
    got, far, notes = [], [], []

    def serve(log, far_host=""):
        class Handler(http.server.BaseHTTPRequestHandler):
            def _answer(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                log.append(f"{self.command} {self.path}")
                if self.path == "/api/note":
                    notes.append(body)
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                page = PAGES.get(self.path.partition("?")[0], "ok").replace("FAR", far_host).replace("UDP", str(udp.getsockname()[1]))
                self.wfile.write((" ".join(notes) if self.path == "/api/list" else page).encode())

            do_GET = do_POST = _answer

            def log_message(self, *a):
                pass

        server = http.server.ThreadingHTTPServer(("0.0.0.0", 0), Handler)  # noqa: S104 -- the far one must answer on 127.0.0.2
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.bind(("0.0.0.0", 0))  # noqa: S104 -- as above
    udp.setblocking(False)
    other = serve(far)
    home = serve(got, f"127.0.0.2:{other.server_port}")
    yield home.server_port, got, far
    with contextlib.suppress(BlockingIOError):
        far.append(f"UDP {udp.recv(100)!r}")
    udp.close()
    assert far == [], "something left this machine"
    home.shutdown()
    other.shutdown()


def _rows(text, title):
    part = text.split(f"### {title}", 1)[1].split("###", 1)[0]
    return {line.split(" | ")[0][2:]: line for line in part.splitlines() if line.startswith("| ") and "| Kind |" not in line}


def test_a_copy_on_this_machine_is_pressed_and_reaches_nothing_else(site, tmp_path):
    port, got, far = site
    assert fc.main([f"http://127.0.0.1:{port}/"], ["anon"], tmp_path, 240, 0) == 0
    text = (tmp_path / "controls.md").read_text()
    assert set(_rows(text, "Did nothing")) == {"Export report", "Row", "Inside", "Help", "Save plan > Dismiss"}
    assert set(_rows(text, "Changed only the screen")) == {"Save plan", "New plan", "Edit team", "Edit team > Save", "Far"}
    asked = _rows(text, "Sent something")
    assert set(asked) == {"Add note", "Refresh"}
    assert set(_rows(text, "Only read")) == {"Late", "Archive plan", "New plan > Save"}
    assert "is there in a new browser" in asked["Add note"]
    assert set(_rows(text, "Not pressed")) >= {"Approve", "Sign out", "Away", "Note"}
    assert "tried to reach another machine: POST 127.0.0.2" in _rows(text, "Changed only the screen")["Far"]
    assert far == [], "a request left this machine"
    assert not [x for x in got if "logout" in x]


def test_what_only_looks_like_a_save_is_not_listed_as_one(site, tmp_path):
    port, _, _ = site
    assert fc.main([f"http://127.0.0.1:{port}/tricks"], ["anon"], tmp_path, 240, 0) == 0
    text = (tmp_path / "controls.md").read_text()
    assert set(_rows(text, "Did nothing")) == {"Delegated", "Prop", "Billing > Keep"}
    assert set(_rows(text, "Changed only the screen")) == {"Route", "Tracked", "Edit", "Edit > Store", "Billing"}
    assert set(_rows(text, "Sent something")) == {"Keep", "Typed", "Rename"}
    assert set(_rows(text, "Only read")) == {"Save profile"}
    assert "sets up a service worker" in text and "POST /api/log" in text and "POST /api/draft" in text


def test_a_real_save_is_not_called_dead_and_no_step_is_left_out(site, tmp_path):
    port, got, _ = site
    assert fc.main([f"http://127.0.0.1:{port}/real"], ["anon"], tmp_path, 240, 0) == 0
    text = (tmp_path / "controls.md").read_text()
    assert set(_rows(text, "Sent something")) == {"Save name", "Save plan", "Save link", "Low", "Next > Next > Create"}
    assert set(_rows(text, "Only read")) == {"Team"} and "not looked at: give this address of its own" in _rows(text, "Only read")["Team"]
    # The page sends something else to this address all the time: neither is called a save, and neither is called dead.
    unsure = _rows(text, "Cannot tell")
    assert {"Shared", "Dead", "Menu"} <= set(unsure)
    assert "changed the screen" in unsure["Menu"] and "changed the screen" not in unsure["Dead"]


def test_a_live_page_is_only_read(site, tmp_path, monkeypatch):
    port, got, _ = site
    monkeypatch.setattr(fc, "on_this_machine", lambda url: False)
    assert fc.main([f"http://127.0.0.1:{port}/"], ["anon"], tmp_path, 60, 0) == 0
    text = (tmp_path / "controls.md").read_text()
    assert "NOTHING WAS PRESSED" in text and "Export report" in text and "only pressing tells" in text
    assert {x for x in got} <= {"GET /", "GET /api/list", "GET /api/poll", "GET /favicon.ico"}


def test_a_run_that_is_cut_says_what_it_did_not_reach(site, tmp_path):
    port, _, _ = site
    assert fc.main([f"http://127.0.0.1:{port}/"], ["anon"], tmp_path, 8, 0) == 3
    text = (tmp_path / "controls.md").read_text()
    assert "not reached in time; go on with --skip" in text and "Sign out" in text


@pytest.mark.parametrize("url,local", [
    ("http://localhost:8000/", True), ("http://127.0.0.1/", True), ("http://[::1]:3/", True), ("file:///tmp/a.html", True),
    ("http://app.localhost:3/", True), ("https://labs.connect.dimagi.com/", False), ("http://localhost.example.org/", False),
    ("http://127.0.0.1.nip.io/", False), ("http://127.0.0.1@example.org/", False), ("http://169.254.169.254/", False),
    ("http://10.0.0.4/", False), ("http://0.0.0.0/", False),
])
def test_what_counts_as_this_machine(url, local):
    assert fc.on_this_machine(url) is local


def test_no_agents_token_goes_with_a_press(tmp_path, monkeypatch):
    monkeypatch.setattr(fc.fw, "context_kwargs", lambda who: {"bearer": "secret"})
    with pytest.raises(SystemExit):
        asyncio.run(fc.look("http://localhost:1/", "self", 5, 0))
