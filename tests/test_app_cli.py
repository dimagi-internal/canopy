"""`canopy app`: the folder it reads, what it sends canopy-web, and that nothing unseen goes live."""
import json
import re
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from orchestrator import app_cli, canopy_web
from orchestrator.app_folder import FolderError, load
from orchestrator.cli import main

LIVE = {"template_version": "1"}
CHECK = {"ok": True, "problem": "", "installed": True, "live_version": "1", "draft_open": False,
         "needs_approval": [], "scenarios": [], "ignored": [], "pages": []}


@pytest.fixture
def app(tmp_path):
    root = tmp_path / "notes"
    (root / "pages").mkdir(parents=True)
    (root / "manifest.json").write_text(json.dumps(
        {"key": "notes", "name": "Notes", "pages": [{"slug": "home", "title": "Home"}, {"slug": "about", "audience": "public"}]}))
    (root / "pages" / "home.jsx").write_text("function View(){return <Tag/>}")
    (root / "shared.jsx").write_text("function Tag(){return null}")
    (root / "fixtures.json").write_text('{"note": [{"body": "x"}]}')
    return root


def _bundle(root: Path, files: dict[str, str]):
    m = json.loads((root / "manifest.json").read_text())
    m["pages"].append({"slug": "web", "kind": "bundle", "entry": "index.html"})
    (root / "manifest.json").write_text(json.dumps(m))
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)


# --- the folder


def test_a_folder_becomes_the_manifest_with_its_parts(app):
    got = load(app)
    assert got.manifest["pages"][0]["code"].startswith("function View") and got.manifest["shared"].startswith("function Tag")
    assert got.manifest["fixtures"] == {"note": [{"body": "x"}]} and got.files == {}
    assert load(app / "manifest.json").digest == got.digest
    (app / "shared.jsx").write_text("function Tag(){return 1}")
    assert load(app).digest != got.digest


def test_the_bundle_folder_holds_the_bundle_and_without_one_everything_else_does(app):
    _bundle(app, {"index.html": "<html></html>", "js/a.js": "1", ".env": "SECRET=1", "js/.cache/x.js": "2"})
    assert sorted(load(app).files) == ["index.html", "js/a.js"]
    (app / "bundle").mkdir()
    (app / "bundle" / "index.html").write_text("<html>b</html>")
    assert load(app).files == {"index.html": b"<html>b</html>"}
    assert sorted(load(app, app / "js").files) == ["a.js"]


def test_a_link_out_of_the_bundle_is_refused(app, tmp_path):
    (tmp_path / "secret.txt").write_text("s")
    _bundle(app, {"bundle/index.html": "x"})
    (app / "bundle" / "leak.txt").symlink_to(tmp_path / "secret.txt")
    with pytest.raises(FolderError, match="links to a file outside"):
        load(app)


def test_a_file_that_goes_nowhere_is_said(app):
    (app / "pages" / "old.jsx").write_text("x")
    m = json.loads((app / "manifest.json").read_text())
    (app / "manifest.json").write_text(json.dumps({**m, "shared": "const a = 1"}))
    assert load(app).notes == ["shared.jsx is not used: the manifest carries `shared` itself",
                               "pages/old.jsx is not used: the manifest has no page 'old'"]


# --- the commands


@pytest.fixture
def web(monkeypatch, tmp_path):
    """canopy-web, answering from `routes`: a path's answer, or an (status, detail) refusal."""
    state = {"calls": [], "routes": {}, "shots": [], "problems": []}

    def call(method, path, body=None, **kw):
        state["calls"].append((method, path, body))
        answer = next((a for (m, p), a in state["routes"].items() if m == method and re.fullmatch(p, path)), (404, "none"))
        if isinstance(answer, tuple):
            raise canopy_web.CanopyError(f"{method} {path} -> {answer[0]}: " + json.dumps({"detail": answer[1]}))
        return answer

    def run(cmd, **kw):
        shots = json.loads(Path(cmd[cmd.index("--shots") + 1]).read_text())
        state["shots"], state["env"] = shots, kw["env"]
        assert "s3cret" not in json.dumps([cmd, shots])
        Path(cmd[cmd.index("--report") + 1]).write_text(json.dumps({"shots": [
            {"id": s["id"], "ok": True, "out": s["out"], "error": None, "read": {"errors": state["problems"]}} for s in shots]}))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(canopy_web, "call", call)
    monkeypatch.setattr(canopy_web, "resolve_token", lambda t=None, **k: "s3cret")
    monkeypatch.setattr(canopy_web, "resolve_base_url", lambda b=None: "https://canopy.test")
    monkeypatch.setattr(app_cli.subprocess, "run", run)
    monkeypatch.setattr(app_cli, "runtime_root", lambda: tmp_path)
    monkeypatch.setattr(app_cli, "STATE", tmp_path / "state")
    draft = {"id": 7, "digest": "d7", "review": {"checks": {"results": []}, "quarantine": [], "template_change": {"risks": []}}}
    state["routes"] = {("GET", "/api/workspace-apps/acme/notes"): LIVE, ("POST", "/api/workspace-app-checks/acme"): dict(CHECK),
                       ("POST", "/api/workspace-apps/acme/notes/draft"): draft, ("GET", "/api/workspace-apps/acme/notes/draft"): draft,
                       ("POST", r"/api/workspace-apps/acme/notes/draft/publish\?digest=d7"): {"template_version": "2"}}
    return state


def _run(*args):
    got = CliRunner().invoke(main, ["app", *map(str, args), "--workspace", "acme"])
    assert "s3cret" not in got.output
    return got


def _posted(web) -> list[str]:
    return [p for m, p, _ in web["calls"] if m == "POST"]


def test_check_says_what_canopy_says_and_fails_when_it_would_be_refused(web, app):
    web["routes"][("POST", "/api/workspace-app-checks/acme")] = {
        **CHECK, "ok": False, "problem": "pages[0].code: no View", "ignored": ["conections"], "needs_approval": ["adds the role 'x'"]}
    got = _run("check", app)
    assert got.exit_code == 1
    assert "no View" in got.output and "`conections`" in got.output and "adds the role 'x'" in got.output
    assert _posted(web) == ["/api/workspace-app-checks/acme"]


def test_preview_photographs_each_member_page_twice_and_publish_puts_that_draft_live(web, app):
    web["routes"][("POST", "/api/workspace-app-checks/acme")]["ignored"] = ["conections"]
    got = _run("preview", app)
    assert got.exit_code == 0 and "`conections`" in got.output, got.output
    assert [s["url"] for s in web["shots"]] == ["https://canopy.test/w/acme/apps/notes/home?draft=7"] * 2
    assert [s["phone_only"] for s in web["shots"]] == [False, True]
    assert web["env"][app_cli.TOKEN_ENV] == "s3cret"
    done = _run("publish", app)
    assert done.exit_code == 0 and "version 2 is live" in done.output, done.output
    assert _posted(web)[-1].endswith("publish?digest=d7") and _posted(web).count("/api/workspace-apps/acme/notes/draft") == 1


@pytest.mark.parametrize("spoil, why", [
    (lambda web, app: (app / "shared.jsx").write_text("changed"), "changed since the preview"),
    (lambda web, app: web["routes"][("GET", "/api/workspace-apps/acme/notes/draft")].update(digest="other"), "changed since the preview"),
    (lambda web, app: web["routes"].pop(("GET", "/api/workspace-apps/acme/notes/draft")), "no open preview"),
])
def test_what_was_not_previewed_does_not_go_live(web, app, spoil, why):
    web["routes"][("GET", "/api/workspace-apps/acme/notes/draft")] = dict(web["routes"][("GET", "/api/workspace-apps/acme/notes/draft")])
    assert _run("preview", app).exit_code == 0
    spoil(web, app)
    got = _run("publish", app)
    assert got.exit_code == 1 and why in got.output
    assert not any("publish" in p for p in _posted(web))


def test_a_page_error_fails_the_preview_and_holds_the_publish(web, app):
    web["problems"] = ["x is not defined"]
    got = _run("preview", app)
    assert got.exit_code == 1 and "x is not defined" in got.output
    held = _run("publish", app)
    assert held.exit_code == 1 and "had a problem" in held.output
    assert _run("publish", app, "--unseen").exit_code == 0


def test_a_version_that_widens_access_waits_for_an_admin(web, app):
    _run("preview", app)
    web["routes"][("POST", r"/api/workspace-apps/acme/notes/draft/publish\?digest=d7")] = (403, "this version adds the role 'x' — needs an admin")
    got = _run("publish", app)
    assert got.exit_code == 1 and "adds the role 'x'" in got.output and "apps/notes/customize" in got.output


def test_a_new_app_is_installed_only_when_asked_and_only_when_it_checks(web, app):
    web["routes"].pop(("GET", "/api/workspace-apps/acme/notes"))
    web["routes"][("POST", "/api/workspace-apps/acme/")] = {}
    assert "--install" in _run("publish", app).output and "not installed" in _run("preview", app).output
    assert _posted(web) == []
    assert _run("publish", app, "--install", "--off").exit_code == 0
    assert web["calls"][-1][2]["enabled"] is False


def test_a_large_bundle_goes_first_in_batches_and_is_named_by_hash(web, app, monkeypatch):
    _bundle(app, {f"bundle/{n}.js": n * 400 for n in "abc"} | {"bundle/index.html": "<html></html>"})
    monkeypatch.setattr(app_cli, "BATCH_CHARS", 1200)
    sent = []
    real = canopy_web.call

    def call(method, path, body=None, **kw):
        if path.endswith("/blobs"):
            sent.append([f["path"] for f in body["files"]])
            return [{"path": f["path"], "sha256": "h-" + f["path"], "size": 1} for f in body["files"]]
        return real(method, path, body, **kw)

    monkeypatch.setattr(canopy_web, "call", call)
    assert _run("check", app).exit_code == 0
    assert sent == [["a.js", "b.js"], ["c.js", "index.html"]]
    assert web["calls"][-1][2]["files"][0] == {"path": "a.js", "sha256": "h-a.js"}
