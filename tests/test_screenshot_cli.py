"""`canopy screenshot`: one command over the shared capture, for a web address or a local file."""
import json
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from orchestrator import screenshot_cli
from orchestrator.cli import main

PNG = b"\x89PNG"


@pytest.fixture
def capture(monkeypatch):
    """Stands in for the browser run: records the shot and writes the report it is told to."""
    seen = {"result": {"ok": True, "warnings": [], "error": None}}

    def run(cmd, **kw):
        shot = json.loads(Path(cmd[cmd.index("--shots") + 1]).read_text())[0]
        seen["shot"] = shot
        if seen["result"]["ok"]:
            Path(shot["out"]).write_bytes(PNG)
        Path(cmd[cmd.index("--report") + 1]).write_text(json.dumps({"shots": [seen["result"]]}))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(screenshot_cli.subprocess, "run", run)
    return seen


def test_a_local_file_is_captured_and_its_path_printed(capture, tmp_path):
    page = tmp_path / "a page.html"
    page.write_text("<p>hello</p>")
    out = tmp_path / "new" / "shot.png"
    got = CliRunner().invoke(main, ["screenshot", str(page), str(out), "--expect", "hello"])
    assert got.exit_code == 0, got.output
    assert got.output.strip() == str(out) and out.read_bytes() == PNG
    assert capture["shot"]["url"] == page.as_uri() and capture["shot"]["expect_text"] == ["hello"]


def test_a_refused_page_says_why_and_saves_nothing(capture, tmp_path):
    capture["result"] = {"ok": False, "error": {"kind": "auth_bounce", "message": "landed on /login"}}
    out = tmp_path / "shot.png"
    got = CliRunner().invoke(main, ["screenshot", "https://example.org/x", str(out)])
    assert got.exit_code == 1 and "auth_bounce" in got.output and "/login" in got.output
    assert not out.exists()


def test_neither_an_address_nor_a_file_is_refused_before_any_browser(capture, tmp_path):
    got = CliRunner().invoke(main, ["screenshot", "nowhere.html", str(tmp_path / "s.png")])
    assert got.exit_code == 1 and "neither a web address" in got.output
    assert "shot" not in capture


def test_the_turn_procedure_names_it():
    turn = Path(__file__).parent.parent / "plugins" / "canopy" / "agent-core" / "turn.md"
    assert "canopy screenshot" in turn.read_text(encoding="utf-8")
