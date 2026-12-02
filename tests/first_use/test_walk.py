"""scripts.first_use.walk: the evidence half of the first-use-review skill.

What is pinned here is what is easy to get silently wrong by hand: which controls commit
or destroy, a member walk that was really a guest, a form that grows with URLs x widths
instead of with what differs, and the conversion a DDD run reads.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys

import pytest

from scripts.first_use import walk as fw


def _row(identity="anon", tag="u1-anon-1440", width=1440, url="https://x.test/a", text="Hello", controls=()):
    return dict(tag=tag, requested=url, url=url, identity=identity, width=width, status=200, error=None,
                title="T", h1="T", page_title="T", headings=["H1: T"], text=text, network_idle=True,
                scroller={"scrollHeight": 900, "clientHeight": 900, "boxes": []}, scroll_shots=0,
                controls=[dict(tag="button", label=c, visible=True, role=None, type=None, risk=None) for c in controls],
                risky=[], risky_all=[], frames=0)


# ---------------------------------------------------------------- the classifier
@pytest.mark.parametrize("label,risk", [
    ("Submit — approve & build", "commit"),
    ("Delete and send", "destroy"),
    ("Send suggestions", "commit"),
    ("Preview (does not send)", None),
    ("Why delete this?", None),
    ("Sender settings", None),
    ("", None),
])
def test_classify_control(label, risk):
    assert fw.classify_control(label) == risk


def test_only_real_buttons_are_action_controls():
    assert fw.is_action_control({"tag": "button"})
    assert not fw.is_action_control({"tag": "a", "role": "link"})
    assert not fw.is_action_control({"tag": "button", "expanded": True})
    assert not fw.is_action_control({"tag": "summary", "in_summary": True})


# -------------------------------------------------------------------- identity
def test_member_walk_on_a_sign_in_prompt_is_called_out():
    member = _row("self", tag="u1-self-1440", controls=["Sign in with Google"])
    assert "sign-in" in fw.guest_reason(member, _row())


def test_member_walk_identical_to_anon_is_a_guest_walk():
    assert fw.guest_reason(_row("self", tag="u1-self-1440"), _row()) is not None
    assert fw.guest_reason(_row("self", tag="u1-self-1440", text="Signed in as ace"), _row()) is None


def test_self_is_canopys_identity_for_the_caller(monkeypatch):
    from orchestrator import canopy_web

    seen = {}

    def fake(_tok, agent_strict=False):
        seen["agent"], seen["strict"] = __import__("os").environ.get("CANOPY_AGENT"), agent_strict
        return "TOKEN"

    monkeypatch.delenv("CANOPY_AGENT", raising=False)
    monkeypatch.setattr(canopy_web, "resolve_token", fake)
    assert fw.caller_token("ace") == "TOKEN"
    assert seen == {"agent": "ace", "strict": True}


def test_a_refusal_walks_anonymous_only_and_says_so(monkeypatch):
    def refuse(_slug):
        raise fw.IdentityError("this session works for 'eva', not 'ace'")

    monkeypatch.setenv("CANOPY_AGENT", "ace")
    monkeypatch.setattr(fw, "caller_token", refuse)
    ids, warns = fw.default_identities()
    assert ids == ["anon"]
    assert fw.NO_IDENTITY in warns[0] and "not 'ace'" in warns[0]


def test_there_is_no_borrowed_agent_identity():
    with pytest.raises(SystemExit):
        fw.context_kwargs("hal")


def test_bearer_stays_on_the_pages_own_origin():
    page = "https://canopy.dimagi.com/w/dimagi/apps/sales/coach"
    assert fw.wants_auth(page, "https://canopy.dimagi.com/api/workspace-apps/dimagi/sales")
    assert not fw.wants_auth(page, "https://fonts.googleapis.com/css2")
    assert not fw.wants_auth(page, "https://canopy.dimagi.com/assets/index.js")
    assert not fw.wants_auth(page, "https://canopy.dimagi.com/app-bundles/abc/coach.html")


# ---------------------------------------------------------------------- frames
class _Frame:
    def __init__(self, url, info=None, boom=False):
        self.url, self._info, self._boom = url, info, boom

    async def evaluate(self, _js):
        if self._boom:
            raise RuntimeError("cross-origin")
        return dict(self._info)


class _Page:
    def __init__(self, main, frames):
        self.main_frame, self.frames = main, [main, *frames]

    async def evaluate(self, js):
        return await self.main_frame.evaluate(js)


def test_iframe_content_is_read_and_the_chat_widget_is_not():
    shell = dict(title="Canopy", url="https://c.test/apps/sales/coach", text="Apps Sales", h1=None,
                 headings=[], controls=[])
    bundle = dict(title="", url="", text="Generate Your Daily Briefing", h1="Sales Coach",
                  headings=["H1: Sales Coach"], controls=[{"tag": "button", "label": "Quick briefing"}])
    widget = dict(bundle, text="Ask Canopy AI")
    page = _Page(_Frame(shell["url"], shell), [
        _Frame("https://c.test/app-bundles/x/coach.html", bundle),
        _Frame("https://c.test/embed/chat", widget),
        _Frame("https://other.test/x", boom=True),
        _Frame("about:blank", bundle),
    ])
    info = asyncio.run(fw.read_frames(page))
    assert "Daily Briefing" in info["text"] and "Canopy AI" not in info["text"]
    assert info["h1"] == "Sales Coach" and info["frames"] == 1
    assert [c["label"] for c in info["controls"]] == ["Quick briefing"]


# -------------------------------------------------------------- the findings form
def test_views_that_landed_on_the_same_screen_share_one_section():
    wall = dict(url="https://accounts.google.com/v3/signin/identifier?x=1", text="Sign in")
    rows = [_row(tag=f"u{i}-anon-1440", url=f"https://x.test/{i}") | wall for i in range(1, 4)]
    rows.append(_row("self", tag="u1-self-1440", text="Sales"))
    md = fw.findings_template(rows)
    assert "## u1-anon-1440, u2-anon-1440, u3-anon-1440 — anon @ 1440px" in md
    assert md.count("| 1 | What is this page for?") == 2


def test_a_phone_view_asks_only_the_phone_question():
    md = fw.findings_template([_row(tag="u1-anon-390", width=390)])
    asked = [ln for ln in md.splitlines() if ln.startswith("| ") and ln[2].isdigit()]
    assert len(asked) == 1 and asked[0].startswith(f"| {fw.PHONE_QUESTION} |")


def test_a_failed_walk_is_never_grouped_away():
    bad = [_row(tag=f"u{i}-self-1440") | {"error": "Timeout"} for i in (1, 2)]
    assert fw.findings_template(bad).count("Walk FAILED") == 2


def test_gate_blocks_until_the_cold_read_and_ledger_are_filled(tmp_path):
    (tmp_path / "findings.md").write_text(fw.findings_template([_row()]))
    assert fw.check_findings(tmp_path)
    filled = (tmp_path / "findings.md").read_text().replace("TODO", "x")
    (tmp_path / "findings.md").write_text(filled)
    assert fw.check_findings(tmp_path) == []


def test_check_findings_cli_exit_code(tmp_path):
    (tmp_path / "findings.md").write_text(fw.findings_template([_row()]))
    run = subprocess.run([sys.executable, "-m", "scripts.first_use.walk", "--check-findings", str(tmp_path)],
                         capture_output=True, text=True)
    assert run.returncode == 1 and "incomplete" in run.stderr


def test_long_passages_and_figures():
    text = " ".join(["word"] * 45) + "\nNew leads 0\n" + "short line"
    assert fw.long_passages(text)[0][0] == 45
    assert fw.figures(text) == ["New leads 0"]


# ------------------------------------------------------------- the DDD conversion
FILLED = """# First-use findings

## u1-self-1440 — self @ 1440px
https://x.test/coach

| S | Finding | Kind (UI/data/misread) | file:line | Proposed fix (structure, not copy) |
|---|---|---|---|---|
| S4 | Prompt editors shown to every rep | UI | settings.ts:10 | Move them behind a maintainer role |
| S2 | Says to connect via the extension | UI | kanban.ts:4 | Link to canopy's connection |
| S3 | Wrong, I misread the tab | misread | — | — |

## u1-self-390, u2-self-390 — self @ 390px
https://x.test/coach
https://x.test/kanban

| S | Finding | Kind (UI/data/misread) | file:line |
|---|---|---|---|
| S2 | Says to connect via the extension | UI | kanban.ts:4 |
| — | No new finding | — | — |
"""


def test_ddd_findings_rank_merge_and_drop_misreads(tmp_path):
    (tmp_path / "findings.md").write_text(FILLED)
    got = fw.ddd_findings(tmp_path)
    assert [g["first_use_severity"] for g in got] == ["S2", "S4"]
    s2 = got[0]
    assert s2["severity"] == "high" and s2["route"] == "PRODUCT" and s2["dimension"] == "first_use"
    assert s2["views"] == ["u1-self-1440", "u1-self-390", "u2-self-390"]
    assert s2["fix_recommendation"] == "Link to canopy's connection" and s2["location"] == "kanban.ts:4"
    assert got[1]["severity"] == "low"


def test_ddd_findings_cli_refuses_an_unfinished_read(tmp_path):
    (tmp_path / "findings.md").write_text(fw.findings_template([_row()]))
    out = tmp_path / "first_use_findings.json"
    run = subprocess.run([sys.executable, "-m", "scripts.first_use.walk", "--ddd-findings", str(tmp_path), str(out)],
                         capture_output=True, text=True)
    assert run.returncode == 1 and not out.exists()


def test_assemble_loads_first_use_findings_as_a_product_source(tmp_path):
    from scripts.ddd import objective
    from scripts.ddd.assemble import _load_findings

    (tmp_path / "findings.md").write_text(FILLED)
    (tmp_path / "first_use_findings.json").write_text(json.dumps({"findings": fw.ddd_findings(tmp_path)}))
    got = [f for f in _load_findings(tmp_path) if f["source"] == "first_use"]
    assert len(got) == 2 and all(objective.is_product_finding(f) for f in got)
    assert all(f["route"] == "DEFER" for f in _load_findings(tmp_path, demo=True) if f["source"] == "first_use")


def test_entry_urls_parse_from_config():
    from scripts.ddd.loop_config import _parse_product

    cfg = _parse_product({"entry_urls": ["https://x.test/a", "  https://x.test/b ", "not a url", 7]})
    assert cfg.entry_urls == ("https://x.test/a", "https://x.test/b")
    assert _parse_product({}).entry_urls == ()


# ------------------------------------------------------------- a missing browser
class _Chromium:
    def __init__(self, fails):
        self.fails, self.calls = fails, 0

    async def launch(self):
        self.calls += 1
        if self.calls <= self.fails:
            raise RuntimeError("BrowserType.launch: Executable doesn't exist at /x/chrome-headless-shell")
        return "browser"


class _P:
    def __init__(self, fails):
        self.chromium = _Chromium(fails)


def test_a_missing_browser_is_installed_once_then_launched(monkeypatch):
    installs = []
    monkeypatch.setattr(fw, "install_chromium", lambda: installs.append(1) or True)
    p = _P(fails=1)
    assert asyncio.run(fw.launch_chromium(p)) == "browser"
    assert installs == [1] and p.chromium.calls == 2


def test_other_launch_errors_are_not_swallowed(monkeypatch):
    monkeypatch.setattr(fw, "install_chromium", lambda: pytest.fail("must not install"))

    class _Bad:
        async def launch(self):
            raise RuntimeError("Host system is missing dependencies")

    p = _P(0)
    p.chromium = _Bad()
    with pytest.raises(RuntimeError, match="missing dependencies"):
        asyncio.run(fw.launch_chromium(p))


# ------------------------------------------------- whose login, and which identities
def test_the_canopy_runtime_is_not_the_caller(tmp_path, monkeypatch):
    """The walk runs from the canopy runtime, whose plugin.json says "canopy": that is not
    an agent, so an operator's session is never labelled "canopy (the calling agent)"."""
    (tmp_path / ".claude-plugin").mkdir()
    (tmp_path / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "canopy"}))
    for var in ("CANOPY_AGENT", "CANOPY_AGENT_SLUG"):
        monkeypatch.delenv(var, raising=False)
    from orchestrator import canopy_web
    monkeypatch.setattr(canopy_web, "_dispatched_agent_slug", lambda: "")
    monkeypatch.chdir(tmp_path)
    assert fw.caller_slug() == (None, None)
    monkeypatch.setenv("CANOPY_AGENT", "hal")
    assert fw.caller_slug() == ("hal", "CANOPY_AGENT")


def test_as_and_explicit_credentials_are_walked_together():
    ids, warns = fw.resolve_identities("anon,self", ["token:ACE_PAT", "state:/x/s.json"])
    assert ids == ["anon", "self", "token:ACE_PAT", "state:/x/s.json"] and warns == []
    assert fw.resolve_identities(None, ["token:V"])[0] == ["anon", "token:V"]
    assert fw.resolve_identities("anon,token:V", ["token:V"])[0] == ["anon", "token:V"]


# ------------------------------------------------------- frames are photographed
class _El:
    def __init__(self, log):
        self.log = log

    async def scroll_into_view_if_needed(self, timeout=None):
        self.log.append("into-view")

    async def screenshot(self, path):
        self.log.append(("shot", path))


class _ScrollFrame:
    def __init__(self, url, sc, log, boom=False):
        self.url, self._sc, self.log, self._boom = url, sc, log, boom

    async def evaluate(self, js, arg=None):
        if self._boom:
            raise RuntimeError("cross-origin")
        if js is fw._SCROLLERS_JS:
            return json.loads(json.dumps(self._sc))
        self.log.append(("eval", self.url, arg))

    async def wait_for_timeout(self, _ms):
        pass

    async def frame_element(self):
        return _El(self.log)


def test_a_scrolling_iframe_is_scrolled_and_shot_inside():
    log: list = []
    tall = {"scrollHeight": 2500, "clientHeight": 900, "boxes": [], "inner": False}
    flat = {"scrollHeight": 900, "clientHeight": 900, "boxes": [], "inner": False}
    main = _ScrollFrame("https://c.test/apps/x", flat, log)
    page = _Page(main, [
        _ScrollFrame("https://c.test/app-bundles/x/app.html", tall, log),
        _ScrollFrame("https://c.test/embed/chat", tall, log),
        _ScrollFrame("https://c.test/app-bundles/y/flat.html", flat, log),
        _ScrollFrame("https://other.test/x", tall, log, boom=True),
    ])
    count = {"shots": 2}
    frames = asyncio.run(fw.capture_frames(page, lambda n: f"s{n:02d}.png", count, max_shots=25))
    shots = [x[1] for x in log if isinstance(x, tuple) and x[0] == "shot"]
    assert shots == ["s03.png", "s04.png", "s05.png"]  # top, then two viewports down
    assert [f["url"] for f in frames] == ["https://c.test/app-bundles/x/app.html", "https://other.test/x"]
    assert frames[0]["first_shot"] == 3 and frames[0]["last_shot"] == 5 and frames[0]["complete"]
    assert "error" in frames[1] and count["shots"] == 5
    assert not any(x[1] == "https://c.test/embed/chat" for x in log if isinstance(x, tuple) and x[0] == "eval")
    md = fw.summary([dict(_row(), scroller={**_row()["scroller"], "frames": frames}, scroll_shots=5)])
    assert "frame https://c.test/app-bundles/x/app.html: document 2500px → shots 03-05" in md
    assert "NOT CAPTURED (RuntimeError" in md


# ------------------------------------------------- structural fixes reach a decision
def test_the_fix_column_maps_to_fix_kind(tmp_path):
    assert fw.FIX_KIND_HEADER in fw.findings_template([_row()])
    assert [fw.fix_kind(x) for x in ("redesign", "Structural", "options", "mechanical", "", "—")] == \
        ["redesign", "redesign", "options", "mechanical", "mechanical", "mechanical"]
    (tmp_path / "findings.md").write_text(FILLED.replace(
        "| Move them behind a maintainer role |", "| Move them behind a maintainer role | redesign |").replace(
        "| S2 | Says to connect via the extension | UI | kanban.ts:4 |\n|", "| S2 | Says to connect via the extension | UI | kanban.ts:4 | | options |\n|"))
    got = {g["first_use_severity"]: g["fix_kind"] for g in fw.ddd_findings(tmp_path)}
    assert got == {"S4": "redesign", "S2": "options"}  # one view calling it options escalates the merge


def test_an_unfilled_fix_cell_blocks_the_gate(tmp_path):
    md = fw.findings_template([_row()]).replace("TODO", "x")
    lines = md.splitlines()
    i = next(n for n, line in enumerate(lines) if line.startswith("| x | x | x | x | x | x |"))
    lines[i] = "| x | x | x | x | x | TODO |"
    (tmp_path / "findings.md").write_text("\n".join(lines))
    assert len(fw.check_findings(tmp_path)) == 1
