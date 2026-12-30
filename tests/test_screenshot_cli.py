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
        seen["shot"], seen["env"], seen["cmd"] = shot, kw["env"], cmd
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


@pytest.fixture
def login(monkeypatch):
    monkeypatch.setenv("CANOPY_WEB_API_URL", "https://canopy.example")
    monkeypatch.setattr(screenshot_cli.canopy_web, "resolve_token", lambda token: "s3cret")


def test_a_canopy_page_opens_signed_in_and_the_login_is_only_in_the_environment(capture, login, tmp_path):
    got = CliRunner().invoke(main, ["screenshot", "https://canopy.example:443/w/x/pulse", str(tmp_path / "s.png")])
    assert got.exit_code == 0, got.output
    assert capture["env"][capture["shot"]["bearer_env"]] == "s3cret"
    assert "s3cret" not in got.output + json.dumps(capture["shot"]) + " ".join(capture["cmd"])


@pytest.mark.parametrize("url", ["https://example.org/", "http://canopy.example/", "https://canopy.example.evil.org/",
                                 "https://canopy.example:8443/", "https://canopy.example@evil.org/"])
def test_no_other_site_gets_the_login(capture, login, tmp_path, url):
    got = CliRunner().invoke(main, ["screenshot", url, str(tmp_path / "s.png")])
    assert got.exit_code == 0, got.output
    assert "bearer_env" not in capture["shot"] and "s3cret" not in capture["env"].values()


def test_signed_out_and_a_given_storage_state_send_no_login(capture, login, tmp_path):
    state = tmp_path / "state.json"
    state.write_text("{}")
    for extra in (["--signed-out"], ["--storage-state", str(state)]):
        got = CliRunner().invoke(main, ["screenshot", "https://canopy.example/x", str(tmp_path / "s.png"), *extra])
        assert got.exit_code == 0 and "bearer_env" not in capture["shot"], got.output


def test_without_a_login_a_canopy_page_opens_signed_out_and_says_so(capture, login, monkeypatch, tmp_path):
    def none(token):
        raise RuntimeError("no login here")

    monkeypatch.setattr(screenshot_cli.canopy_web, "resolve_token", none)
    got = CliRunner().invoke(main, ["screenshot", "https://canopy.example/x", str(tmp_path / "s.png")])
    assert got.exit_code == 0 and "signed out: no login here" in got.output
    assert "bearer_env" not in capture["shot"]


def test_the_turn_procedure_names_it():
    turn = Path(__file__).parent.parent / "plugins" / "canopy" / "agent-core" / "turn.md"
    assert "canopy screenshot" in turn.read_text(encoding="utf-8")


@pytest.fixture
def two_organisations(monkeypatch):
    monkeypatch.setattr(screenshot_cli.canopy_web, "organisation_pins", lambda: [["home"], ["other"]])


def _shoot(capture, tmp_path, path, landed, **result):
    capture["result"] = {"ok": True, "warnings": [], "error": None, "landed_url": f"https://canopy.example{landed}",
                         **result}
    got = CliRunner().invoke(main, ["screenshot", f"https://canopy.example{path}", str(tmp_path / "s.png")])
    assert got.exit_code == 0, got.output
    return got.output


def test_a_page_canopy_opened_in_a_workspace_nobody_named_says_which(capture, login, two_organisations, tmp_path):
    said = _shoot(capture, tmp_path, "/agents/ada", "/w/other/agents/ada")
    assert "opened it in other" in said and "https://canopy.example/w/home/agents/ada" in said


@pytest.mark.parametrize("path, landed", [("/w/other/agents/ada", "/w/other/agents/ada"), ("/home", "/home")])
def test_a_named_workspace_or_a_page_of_no_workspace_gets_no_remark(capture, login, two_organisations, tmp_path, path, landed):
    assert "warning" not in _shoot(capture, tmp_path, path, landed)


def test_one_organisation_gets_no_remark(capture, login, monkeypatch, tmp_path):
    monkeypatch.setattr(screenshot_cli.canopy_web, "organisation_pins", lambda: [["home"]])
    assert "warning" not in _shoot(capture, tmp_path, "/agents/ada", "/w/home/agents/ada")


def test_canopys_own_not_found_page_is_named(capture, login, tmp_path):
    said = _shoot(capture, tmp_path, "/w/x/nothing", "/w/x/nothing", page_text=f"Page not found\n{screenshot_cli.NO_PAGE}")
    assert "no page at this address" in said


@pytest.mark.parametrize("line", ["agent 'ada' not found", "Agent not found", "This session isn’t available"])
def test_an_agent_or_session_canopy_cannot_show_is_named(capture, login, tmp_path, line):
    said = _shoot(capture, tmp_path, "/w/x/agents/ada", "/w/x/agents/ada", page_text=f"Agents\n{line}\nBack")
    assert f'the picture shows canopy\'s "{line}"' in said


def test_a_page_that_mentions_a_missing_agent_gets_no_remark(capture, login, tmp_path):
    said = _shoot(capture, tmp_path, "/w/x/sessions/1", "/w/x/sessions/1", page_text="It said agent 'ada' not found today.")
    assert "warning" not in said
