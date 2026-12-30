"""`canopy screenshot PAGE OUT` — one picture of one page, with the browser canopy already has.

Agents kept working this out by hand: hunting for a browser on the machine, or downloading one.
This is the shared capture (`scripts.walkthrough.still`) behind one command: it refuses to save a
sign-in page, an error page or a blank one, and says which it was. Many pictures, clicks or clips:
call that module with a shots file (its docstring).

A page of canopy-web itself opens signed in as whoever runs the command: the login goes to the
capture through its environment, and the capture sends it to canopy-web's origin alone.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.parse
from pathlib import Path

import click

from orchestrator import canopy_web
from orchestrator.doctor import _installed_plugin_dir

TOKEN_ENV = "CANOPY_CAPTURE_BEARER"
RESOLVER = Path("scripts") / "canopy-runtime.sh"


def page_url(page: str) -> str:
    """A web address as given; a file on this machine as its file:// address."""
    if page.startswith(("http://", "https://", "file://")):
        return page
    path = Path(page).expanduser().resolve()
    if not path.is_file():
        raise click.ClickException(f"{page!r} is neither a web address (https://…) nor a file on this machine")
    return path.as_uri()


def runtime_root() -> Path:
    """Where canopy's scripts are: this checkout, or what the installed plugin's resolver prints."""
    here = Path(__file__).resolve().parents[2]
    if (here / "scripts" / "walkthrough" / "still.py").is_file():
        return here
    plugin = _installed_plugin_dir(Path.home())
    if plugin is None or not (plugin / RESOLVER).is_file():
        raise click.ClickException("the canopy plugin is not installed here, and the capture ships with it")
    got = subprocess.run(["bash", str(plugin / RESOLVER)], capture_output=True, text=True)
    if got.returncode:
        raise click.ClickException(got.stderr.strip() or "could not find canopy's runtime")
    return Path(got.stdout.strip())


def _origin(url: str) -> tuple:
    parts = urllib.parse.urlsplit(url)
    return parts.scheme, parts.hostname, parts.port or {"http": 80, "https": 443}.get(parts.scheme)


def canopy_login(url: str) -> str | None:
    """This process's canopy-web login when `url` is on canopy-web's own origin, else None."""
    if _origin(url) != _origin(canopy_web.resolve_base_url(None)):
        return None
    try:
        return canopy_web.resolve_token(None)
    except Exception as exc:  # noqa: BLE001 — a public page still opens without one
        click.echo(f"warning: opening the page signed out: {exc}", err=True)
        return None


#: What canopy-web shows, with a good status, at an address it has no page for (`components/NotFound.tsx`).
NO_PAGE = "There’s nothing at this address."
#: The lines it shows, also with a good status, for an agent or a session this login cannot open
#: (`pages/AgentWorkspacePage.tsx`, `components/chat/SessionUnavailable.tsx`).
_NOT_FOUND = re.compile(r"^\s*(agent '[^'\n]+' not found|Agent not found|This session isn[’']t available)\s*$", re.M)
_IN_WORKSPACE = re.compile(r"^/w/([^/]+)(/.*)$")


def picked_workspace(asked: str, landed: str | None) -> str | None:
    """What to say when a canopy address named no workspace and canopy-web opened it in one of several, else None:
    the page of an agent in another one then shows "not found"."""
    got = _IN_WORKSPACE.match(urllib.parse.urlsplit(landed or "").path)
    if got is None or urllib.parse.urlsplit(asked).path.startswith("/w/"):
        return None
    try:
        others = sorted({pin for pins in canopy_web.organisation_pins() for pin in pins} - {got[1]})
    except Exception:  # noqa: BLE001 — the picture is saved; this is only a remark
        return None
    if not others:
        return None
    base = "{0.scheme}://{0.netloc}".format(urllib.parse.urlsplit(asked))
    return (f"the address names no workspace, so canopy opened it in {got[1]}. If that is not the one: "
            + " or ".join(f"{base}/w/{ws}{got[2]}" for ws in others))


@click.command("screenshot")
@click.argument("page")
@click.argument("out", type=click.Path(dir_okay=False, path_type=Path))
@click.option("--phone", is_flag=True, help="As a phone shows it.")
@click.option("--width", type=int, default=1280, show_default=True)
@click.option("--height", type=int, default=800, show_default=True)
@click.option("--viewport-only", is_flag=True, help="Only what fits the window, not the full page.")
@click.option("--expect", multiple=True, metavar="TEXT", help="Fail unless the page shows TEXT (repeatable).")
@click.option("--storage-state", type=click.Path(exists=True, dir_okay=False, path_type=Path),
              help="A Playwright storage state, for a page behind another site's sign-in.")
@click.option("--signed-out", is_flag=True, help="Open a canopy page as a visitor, without your login.")
def screenshot_cmd(page, out, phone, width, height, viewport_only, expect, storage_state, signed_out):
    """Save a picture of PAGE (a web address or a local file) to OUT, a .png.

    Refuses to save a sign-in page, an error page or a blank one. Uses the browser canopy already
    has on this machine: never look for one or download one yourself. A canopy page opens signed
    in as you.
    """
    out = out.expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    shot = {"id": "page", "url": page_url(page), "out": str(out), "phone_only": phone, "phone": phone,
            "viewport": {"width": width, "height": height}, "full_page": not viewport_only,
            "expect_text": list(expect)}
    if storage_state is not None:
        shot["storage_state"] = str(storage_state.resolve())
    env = dict(os.environ)
    login = None if signed_out or storage_state is not None else canopy_login(shot["url"])
    if login:
        shot["bearer_env"], env[TOKEN_ENV] = TOKEN_ENV, login
    with tempfile.TemporaryDirectory() as tmp:
        shots, report = Path(tmp) / "shots.json", Path(tmp) / "report.json"
        shots.write_text(json.dumps([shot]), encoding="utf-8")
        ran = subprocess.run(
            ["uv", "run", "--extra", "browser", "python", "-m", "scripts.walkthrough.still",
             "--shots", str(shots), "--report", str(report)],
            cwd=runtime_root(), capture_output=True, text=True, env=env)
        try:
            got = json.loads(report.read_text(encoding="utf-8"))["shots"][0]
        except (OSError, ValueError, LookupError):
            raise click.ClickException((ran.stderr or ran.stdout).strip()[-1500:] or "the capture did not run") from None
    if not got.get("ok"):
        err = got.get("error") or {}
        raise click.ClickException(f"no picture saved ({err.get('kind', 'failed')}): {err.get('message', '')}")
    for warning in got.get("warnings") or []:
        click.echo(f"warning: {warning}", err=True)
    if login and NO_PAGE in (got.get("page_text") or ""):
        click.echo("warning: canopy says it has no page at this address; the picture shows that", err=True)
    if login and (missing := _NOT_FOUND.search(got.get("page_text") or "")):
        click.echo(f"warning: the picture shows canopy's \"{missing[1]}\", not the page: it does not exist, or your "
                   "login cannot open it there", err=True)
    if login and (said := picked_workspace(shot["url"], got.get("landed_url"))):
        click.echo(f"warning: {said}", err=True)
    click.echo(str(out))
