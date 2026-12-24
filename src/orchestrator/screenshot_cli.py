"""`canopy screenshot PAGE OUT` — one picture of one page, with the browser canopy already has.

Agents kept working this out by hand: hunting for a browser on the machine, or downloading one.
This is the shared capture (`scripts.walkthrough.still`) behind one command: it refuses to save a
sign-in page, an error page or a blank one, and says which it was. Many pictures, clicks or clips:
call that module with a shots file (its docstring).
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import click

from orchestrator.doctor import _installed_plugin_dir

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


@click.command("screenshot")
@click.argument("page")
@click.argument("out", type=click.Path(dir_okay=False, path_type=Path))
@click.option("--phone", is_flag=True, help="As a phone shows it.")
@click.option("--width", type=int, default=1280, show_default=True)
@click.option("--height", type=int, default=800, show_default=True)
@click.option("--viewport-only", is_flag=True, help="Only what fits the window, not the full page.")
@click.option("--expect", multiple=True, metavar="TEXT", help="Fail unless the page shows TEXT (repeatable).")
@click.option("--storage-state", type=click.Path(exists=True, dir_okay=False, path_type=Path),
              help="A Playwright storage state, for a page behind a sign-in.")
def screenshot_cmd(page, out, phone, width, height, viewport_only, expect, storage_state):
    """Save a picture of PAGE (a web address or a local file) to OUT, a .png.

    Refuses to save a sign-in page, an error page or a blank one. Uses the browser canopy already
    has on this machine: never look for one or download one yourself.
    """
    out = out.expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    shot = {"id": "page", "url": page_url(page), "out": str(out), "phone_only": phone, "phone": phone,
            "viewport": {"width": width, "height": height}, "full_page": not viewport_only,
            "expect_text": list(expect)}
    if storage_state is not None:
        shot["storage_state"] = str(storage_state.resolve())
    with tempfile.TemporaryDirectory() as tmp:
        shots, report = Path(tmp) / "shots.json", Path(tmp) / "report.json"
        shots.write_text(json.dumps([shot]), encoding="utf-8")
        ran = subprocess.run(
            ["uv", "run", "--extra", "browser", "python", "-m", "scripts.walkthrough.still",
             "--shots", str(shots), "--report", str(report)],
            cwd=runtime_root(), capture_output=True, text=True)
        try:
            got = json.loads(report.read_text(encoding="utf-8"))["shots"][0]
        except (OSError, ValueError, LookupError):
            raise click.ClickException((ran.stderr or ran.stdout).strip()[-1500:] or "the capture did not run") from None
    if not got.get("ok"):
        err = got.get("error") or {}
        raise click.ClickException(f"no picture saved ({err.get('kind', 'failed')}): {err.get('message', '')}")
    for warning in got.get("warnings") or []:
        click.echo(f"warning: {warning}", err=True)
    click.echo(str(out))
