"""`canopy app check | preview | publish` — build a workspace app from its folder, without publishing blind.

canopy-web does every judgement: `check` runs its real release and undoes it, `preview` opens the version as a draft
with a test copy of made-up records and photographs canopy's own pages on it, and `publish` puts live the draft that
was previewed. This holds only the folder (`app_folder`), the pictures (`scripts.walkthrough.still`) and the note of
which draft came from which folder. Everything runs as the identity `canopy_web` resolves; no login is written to disk
or printed.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import tempfile
import urllib.parse
from pathlib import Path

import click

from orchestrator import canopy_web
from orchestrator.app_folder import AppFolder, FolderError, load
from orchestrator.screenshot_cli import runtime_root

STATE = Path(os.environ.get("CANOPY_APP_PREVIEWS", Path.home() / ".canopy" / "app-previews"))
#: canopy-web takes about 2.5 MB in one request unless it was told otherwise.
BATCH_CHARS = 1_800_000
#: The capture reads the login from here, never from a file.
TOKEN_ENV = "CANOPY_CAPTURE_BEARER"
_STATUS = re.compile(r" -> (\d{3}): ")


class ApiError(click.ClickException):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


def _call(method: str, path: str, body=None, timeout: int = 180):
    try:
        return canopy_web.call(method, path, body, workspace="", transport=canopy_web.timed_transport(timeout))
    except canopy_web.CanopyError as exc:
        text = str(exc)
        status = int(m.group(1)) if (m := _STATUS.search(text)) else 0
        detail = text.split(": ", 1)[1] if status else text
        try:
            detail = json.loads(detail).get("detail") or detail
        except (ValueError, AttributeError):  # `call` keeps the start of a long answer
            detail = re.sub(r'^.*?"detail": ?"', "", detail).rstrip('"}')
        raise ApiError(str(detail), status) from None
    except (OSError, RuntimeError) as exc:
        raise ApiError(str(exc)) from None


def _workspace(given: str | None) -> str:
    try:
        return canopy_web.require_write_workspace(canopy_web.resolve_workspace(given),
                                                  how_to_set="pass --workspace <slug>")
    except canopy_web.WorkspaceRequiredError as exc:
        raise click.ClickException(str(exc)) from None


def _load(folder: Path, bundle: Path | None) -> AppFolder:
    try:
        app = load(folder, bundle)
    except FolderError as exc:
        raise click.ClickException(str(exc)) from None
    if not app.key:
        raise click.ClickException("the manifest has no `key`")
    for note in app.notes:
        click.echo(f"note: {note}", err=True)
    return app


def _files(ws: str, app: AppFolder) -> list[dict] | None:
    """The bundle's files as a request names them: by hash, their bytes sent first when they are many."""
    if not app.files:
        return None
    packed = [{"path": p, "content_base64": base64.b64encode(b).decode()} for p, b in app.files.items()]
    if sum(len(f["content_base64"]) for f in packed) + len(json.dumps(app.manifest)) <= BATCH_CHARS:
        return packed
    batches: list[list[dict]] = [[]]
    for f in packed:
        if batches[-1] and sum(len(x["content_base64"]) for x in batches[-1]) + len(f["content_base64"]) > BATCH_CHARS:
            batches.append([])
        batches[-1].append(f)
    named = []
    for batch in batches:
        try:
            named += _call("POST", f"/api/workspace-app-bundles/{ws}/blobs", {"files": batch})
        except ApiError as exc:
            if exc.status == 413 or "exceeded" in exc.message:
                raise ApiError(f"{batch[0]['path']} is too large for one request: make it smaller or split it") from None
            raise
    return [{"path": f["path"], "sha256": f["sha256"]} for f in named]


def _body(ws: str, app: AppFolder) -> dict:
    files = _files(ws, app)
    return {"manifest": app.manifest, **({"files": files} if files is not None else {})}


def _check(ws: str, app: AppFolder, body: dict) -> dict:
    return _call("POST", f"/api/workspace-app-checks/{ws}", body)


def _say_ignored(keys: list[str]) -> None:
    for key in keys:
        click.echo(f"  ignored: canopy does not know `{key}`, so it does nothing. Is it misspelt?")


def _say_check(got: dict) -> None:
    for s in got["scenarios"]:
        click.echo(f"  {'ok  ' if s['ok'] else 'FAIL'} scenario: {s['name']}" + ("" if s["ok"] else f" ({s['error']})"))
    _say_ignored(got["ignored"])
    for change in got["needs_approval"]:
        click.echo(f"  needs an admin (or a `permissions` maintainer): it {change}")
    if not got["ok"]:
        click.echo(f"  refused: {got['problem']}")
    if got["draft_open"]:
        click.echo("  this app has a draft open")


def _installed(ws: str, key: str) -> dict | None:
    try:
        return _call("GET", f"/api/workspace-apps/{ws}/{key}")
    except ApiError as exc:
        if exc.status == 404:
            return None
        raise


def _draft(ws: str, key: str) -> dict | None:
    try:
        return _call("GET", f"/api/workspace-apps/{ws}/{key}/draft")
    except ApiError as exc:
        if exc.status == 404:
            return None
        raise


def _note_path(ws: str, key: str) -> Path:
    host = urllib.parse.urlsplit(canopy_web.resolve_base_url(None)).netloc.replace(":", "_")
    return STATE / host / ws / f"{key}.json"


def _open_draft(ws: str, app: AppFolder, body: dict, note: str) -> dict:
    draft = _call("POST", f"/api/workspace-apps/{ws}/{app.key}/draft", {**body, "note": note})
    path = _note_path(ws, app.key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"folder": app.digest, "draft": draft["id"], "digest": draft["digest"], "seen": False}),
                    encoding="utf-8")
    return draft


def _page_url(ws: str, key: str, page: str, draft: int) -> str:
    slug, _, query = page.partition("?")
    params = [*urllib.parse.parse_qsl(query), ("draft", str(draft))]
    return canopy_web.resolve_base_url(None) + f"/w/{ws}/apps/{key}/{slug}?{urllib.parse.urlencode(params)}"


def _shoot(ws: str, key: str, pages: list[str], draft: int, out: Path) -> list[dict]:
    """Each page on a desktop and a phone, as canopy draws it, with what went wrong on it."""
    out.mkdir(parents=True, exist_ok=True)
    shots = []
    for page in pages:
        name = re.sub(r"[^a-z0-9]+", "-", page.lower()).strip("-")
        for size in ("desktop", "phone"):
            shots.append({"id": f"{page} ({size})", "url": _page_url(ws, key, page, draft),
                          "out": str(out / f"{name}-{size}.png"), "phone_only": size == "phone", "until": "load",
                          "bearer_env": TOKEN_ENV, "allow_blank": True, "wait_for_timeout_s": 30,
                          "quiet_s": 15,
                          "wait_for": "[data-app-drawn], [data-app-error]", "read": {"errors": "[data-app-error]"}})
    with tempfile.TemporaryDirectory() as tmp:
        ask, report = Path(tmp) / "shots.json", Path(tmp) / "report.json"
        ask.write_text(json.dumps(shots), encoding="utf-8")
        ran = subprocess.run(
            ["uv", "run", "--extra", "browser", "python", "-m", "scripts.walkthrough.still",
             "--shots", str(ask), "--report", str(report)],
            cwd=runtime_root(), capture_output=True, text=True,
            env={**os.environ, TOKEN_ENV: canopy_web.resolve_token(None)})
        try:
            return json.loads(report.read_text(encoding="utf-8"))["shots"]
        except (OSError, ValueError, LookupError):
            raise click.ClickException((ran.stderr or ran.stdout).strip()[-1500:] or "the capture did not run") from None


def _page_problems(shot: dict) -> list[str]:
    said = [*(shot.get("read") or {}).get("errors", []), *shot.get("page_errors", [])]
    if shot.get("error"):
        said.append("it did not draw in 30 seconds" if shot["error"]["kind"] == "wait_for_timeout" else shot["error"]["message"])
    return list(dict.fromkeys(s.strip() for s in said if s.strip()))


FOLDER = click.argument("folder", type=click.Path(exists=True, path_type=Path), default=".")
WORKSPACE = click.option("--workspace", metavar="SLUG", help="The workspace the app is in (default: this session's).")
BUNDLE = click.option("--bundle", type=click.Path(exists=True, file_okay=False, path_type=Path),
                      help="The folder of its bundle pages' files (default: bundle/, else beside the manifest).")
JSON_OUT = click.option("--json", "as_json", is_flag=True, help="Print the result as JSON.")


@click.group("app")
def app_group():
    """Check, preview and publish a workspace app from its folder (manifest.json, pages/, shared.jsx, bundle/)."""


@app_group.command("check")
@FOLDER
@WORKSPACE
@BUNDLE
@JSON_OUT
def check_cmd(folder, workspace, bundle, as_json):
    """Say what publishing the app in FOLDER would do, changing nothing.

    canopy runs the whole release (its validator, who would see and do more, every scenario) and undoes it. Exits 1
    when it would be refused.
    """
    ws, app = _workspace(workspace), _load(folder, bundle)
    got = _check(ws, app, _body(ws, app))
    if as_json:
        click.echo(json.dumps(got, indent=2))
    else:
        where = f"over version {got['live_version']}" if got["installed"] else "a new app"
        click.echo(f"{app.key} in {ws}, {where}: {'ok' if got['ok'] else 'would be refused'}")
        _say_check(got)
    raise SystemExit(0 if got["ok"] else 1)


@app_group.command("preview")
@FOLDER
@WORKSPACE
@BUNDLE
@click.option("--page", "pages", multiple=True, metavar="SLUG[?params]", help="Only this page (repeatable). Default: every member page.")
@click.option("--out", type=click.Path(file_okay=False, path_type=Path), help="Where the pictures go (default: a new temporary folder).")
@click.option("--note", default="", help="What this version changes, for whoever reviews the draft.")
@JSON_OUT
def preview_cmd(folder, workspace, bundle, pages, out, note, as_json):
    """Try the app in FOLDER on canopy's real pages, with its made-up records, without publishing it.

    Opens the version as the app's draft (replacing an earlier one opened this way), photographs its pages on a
    desktop and a phone, and reports each page's errors. The draft stays open for a person to look at and for
    `canopy app publish`. Look at the pictures. Exits 1 when a page or a scenario fails.
    """
    ws, app = _workspace(workspace), _load(folder, bundle)
    if _installed(ws, app.key) is None:
        raise click.ClickException(
            f"'{app.key}' is not installed in {ws}, and a preview needs somewhere to run. Run `canopy app check`, then "
            "`canopy app publish --install --off`: it installs switched off, and previews work from then on")
    member = [p["slug"] for p in app.manifest.get("pages") or [] if p.get("audience", "member") == "member"]
    unknown = [p for p in pages if p.partition("?")[0] not in member]
    if unknown:
        raise click.ClickException(f"no member page {', '.join(unknown)}: it has {', '.join(member)}")
    body = _body(ws, app)
    ignored = _check(ws, app, body)["ignored"]
    draft = _open_draft(ws, app, body, note)
    out = (out or Path(tempfile.mkdtemp(prefix=f"canopy-app-{app.key}-"))).expanduser().resolve()
    shots = _shoot(ws, app.key, list(pages) or member, draft["id"], out)
    review = draft["review"]
    failed = [s for s in (review.get("checks") or {}).get("results", []) if not s["ok"]]
    result = {
        "draft": draft["id"], "digest": draft["digest"],
        "url": _page_url(ws, app.key, (list(pages) or member)[0], draft["id"]),
        "customize": f"{canopy_web.resolve_base_url(None)}/w/{ws}/apps/{app.key}/customize",
        "ignored": ignored, "scenarios_failed": failed, "set_aside": review.get("quarantine") or [],
        "needs_approval": (review.get("template_change") or {}).get("risks") or [],
        "pages": [{"page": s["id"], "picture": s["out"] if s["ok"] else None, "problems": _page_problems(s),
                   "warnings": s.get("warnings") or []} for s in shots]}
    ok = not failed and not result["set_aside"] and not any(p["problems"] for p in result["pages"])
    result["ok"] = ok
    path = _note_path(ws, app.key)
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "seen": ok}), encoding="utf-8")
    if as_json:
        click.echo(json.dumps(result, indent=2))
    else:
        for p in result["pages"]:
            click.echo(f"{'ok  ' if not p['problems'] else 'FAIL'} {p['page']}  {p['picture'] or ''}".rstrip())
            for line in [*p["problems"], *p["warnings"]]:
                click.echo(f"       {line}")
        _say_ignored(ignored)
        for s in failed:
            click.echo(f"FAIL scenario: {s['name']} ({s['error']})")
        for q in result["set_aside"]:
            click.echo(f"FAIL the workspace's own change no longer fits: {q['summary']} ({q['reason']})")
        for change in result["needs_approval"]:
            click.echo(f"needs an admin (or a `permissions` maintainer) to publish: it {change}")
        click.echo(f"draft {draft['id']}, with a test copy of made-up records: {result['url']}")
        click.echo("Look at the pictures, then `canopy app publish`." if ok else "Fix these and preview again.")
    raise SystemExit(0 if ok else 1)


@app_group.command("publish")
@FOLDER
@WORKSPACE
@BUNDLE
@click.option("--install", is_flag=True, help="It is a new app: install it.")
@click.option("--off", is_flag=True, help="With --install: leave it switched off.")
@click.option("--unseen", is_flag=True, help="Publish without a clean preview of exactly this folder.")
@click.option("--note", default="", help="What this version changes, for the app's history.")
def publish_cmd(folder, workspace, bundle, install, off, unseen, note):
    """Make the app in FOLDER live: exactly the draft `canopy app preview` showed.

    Refused when the folder or the draft changed since, or the preview had a problem. A version that changes who can
    see or do what is published by an admin (or a `permissions` maintainer): the draft waits for them.
    """
    ws, app = _workspace(workspace), _load(folder, bundle)
    if off and not install:
        raise click.UsageError("--off goes with --install")
    live = _installed(ws, app.key)
    if live is None:
        if not install:
            raise click.ClickException(f"'{app.key}' is not installed in {ws}: add --install if it is new")
        body = _body(ws, app)
        got = _check(ws, app, body)
        if not got["ok"]:
            _say_check(got)
            raise click.ClickException("not installed")
        _call("POST", f"/api/workspace-apps/{ws}/", {**body, "enabled": not off})
        click.echo(f"installed {app.key} in {ws}" + (", switched off" if off else ""))
        return
    if install:
        raise click.ClickException(f"'{app.key}' is already installed in {ws}: publish without --install")
    draft, path = _draft(ws, app.key), _note_path(ws, app.key)
    noted = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    same = bool(draft) and noted.get("folder") == app.digest and noted.get("digest") == draft["digest"]
    if not unseen and not (same and noted.get("seen")):
        why = ("this folder has no open preview" if not draft or not noted
               else "the last preview had a problem" if same else "the folder or the draft changed since the preview")
        raise click.ClickException(f"{why}: run `canopy app preview` and look at it (or pass --unseen)")
    if not same:
        draft = _open_draft(ws, app, _body(ws, app), note)
    try:
        done = _call("POST", f"/api/workspace-apps/{ws}/{app.key}/draft/publish?digest={draft['digest']}")
    except ApiError as exc:
        if exc.status == 403:
            raise ApiError(f"{exc.message}\nThe draft stays open for them: "
                           f"{canopy_web.resolve_base_url(None)}/w/{ws}/apps/{app.key}/customize", 403) from None
        raise
    path.unlink(missing_ok=True)
    click.echo(f"{app.key} version {done['template_version']} is live in {ws} (it was {live['template_version']})")
