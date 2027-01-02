"""The guesses agents type run as the command they mean (orchestrator/cli_guesses.py)."""
import json
from unittest import mock

import click
import pytest
from click.testing import CliRunner

from orchestrator import cli_guesses
from orchestrator.cli import main


def run(*args, **env):
    return CliRunner(env=env).invoke(main, list(args), prog_name="canopy")


@pytest.mark.parametrize("typed", sorted(cli_guesses.COMMANDS))
def test_a_guessed_command_is_there_and_hidden(typed):
    real = cli_guesses.find(main, cli_guesses.COMMANDS[typed])
    alias = cli_guesses.find(main, typed)
    assert alias.hidden and not real.hidden
    assert run(*typed.split(), "--help").exit_code == 0


@pytest.mark.parametrize("args", [
    ["agent", "cred", "requests", "--slug", "ada"],
    ["agent", "tasks", "--agent", "ada"],
    ["agent", "set", "--slug", "ada", "--ext-id", "T1", "--append-links", "a|b", "--quote", "x"],
    ["email", "read", "--thread-id", "abc"],
    ["email", "read", "--thread", "abc"],
])
def test_a_guessed_flag_reaches_the_command(args):
    n = next(i for i, a in enumerate(args) if a.startswith("--"))
    cmd = cli_guesses.find(main, " ".join(args[:n]))
    ctx = cmd.make_context(cmd.name, args[n:])
    got = {k: v for k, v in ctx.params.items() if v}
    assert got and set(map(str, args[n:])) >= {v for v in got.values() if isinstance(v, str)}


@pytest.mark.parametrize("typed, real", [
    ("agent schedules", "agent schedule list"), ("agent definition ls", "agent definition files"),
    ("agent definition list", "agent definition files"),
])
def test_what_was_still_typed_wrong_in_late_december(typed, real):
    assert cli_guesses.find(main, typed).callback is cli_guesses.find(main, real).callback


@pytest.mark.parametrize("args", [["pr", "7", "--checks"], ["checks", "7"], ["checks", "7", "--checks", "-R", "o/r"]])
def test_waiting_for_the_checks_may_be_said(args):
    """`--checks` is what `canopy wait pr` does without `--merged`."""
    with mock.patch("orchestrator.wait_cli.read_checks", return_value=(0, "all passed")) as checks, \
            mock.patch("orchestrator.wait_cli.read_merge") as merge:
        out = run("wait", *args, "--seconds", "0")
    assert out.exit_code == 0 and "all passed" in out.output
    assert checks.called and not merge.called


@pytest.mark.parametrize("args", [["pr", "7", "--checks", "--merged"], ["checks", "7", "--merged"]])
def test_checks_and_merged_together_wait_for_neither(args):
    with mock.patch("orchestrator.wait_cli.wait_until") as wait:
        out = run("wait", *args)
    assert out.exit_code == 2 and not wait.called and "--merged" in out.output


@pytest.mark.parametrize("args", [["--slug", "ada"], ["list", "--slug", "ada"], ["--agent", "ada"]])
def test_agent_schedules_lists_them(args):
    cmd = cli_guesses.find(main, "agent schedules")
    assert cmd.make_context("schedules", args).params["slug"] == "ada"
    assert run("agent", "schedule", "list", "list", "--slug", "ada").exit_code == 2, "the real command is unchanged"


def test_the_flags_value_lands_under_the_real_name():
    cmd = cli_guesses.find(main, "agent set")
    params = cmd.make_context("set", ["--agent", "ada", "--ext-id", "T1", "--add-link", "a|b", "--append-link", "c"]).params
    assert (params["slug"], params["task_id"]) == ("ada", "T1")
    assert set(params["append_link"]) == {"a|b", "c"}


def _commands(group, path=""):
    for name, cmd in group.commands.items():
        yield f"{path} {name}".strip(), cmd
        if isinstance(cmd, click.Group):
            yield from _commands(cmd, f"{path} {name}".strip())


def test_json_output_is_asked_for_by_either_name_on_every_command_that_has_it():
    """Agents type either name, so neither may be refused where the other works."""
    names = ("--json", "--json-output")
    checked, refused = set(), []
    root = click.Context(main, **main.context_settings)
    for path, cmd in _commands(main):
        if not any(isinstance(p, click.Option) and p.is_flag and set(p.opts) & set(names) for p in cmd.params):
            continue
        checked.add(path)
        parser = cmd.make_parser(click.Context(cmd, parent=root))
        refused += [f"{path} {n}" for n in names if n not in parser._long_opt]
    assert {"agent turns", "agent tasks", "doctor"} <= checked and not refused


def test_the_other_name_sets_the_same_switch():
    turns = cli_guesses.find(main, "agent turns")
    assert turns.make_context("turns", ["--slug", "ada", "--json"]).params["as_json"] is True
    assert turns.make_context("turns", ["--slug", "ada"]).params["as_json"] is False


def test_a_json_flag_that_takes_a_value_gets_no_second_name():
    @click.command()
    @click.option("--json", "body")
    def send(body):
        click.echo(body)
    cli_guesses._more_flags(send)
    assert CliRunner().invoke(send, ["--json-output", "x"]).exit_code == 2


def test_a_command_that_has_both_flags_keeps_their_meanings():
    @click.command()
    @click.option("--slug")
    @click.option("--agent")
    def both(slug, agent):
        click.echo(f"{slug} {agent}")
    cli_guesses._more_flags(both)
    assert CliRunner().invoke(both, ["--slug", "a", "--agent", "b"]).output == "a b\n"


@pytest.mark.parametrize("path", ["", "wait", "wait run", "queue jump", "agent turn-status"])
def test_dash_h_prints_the_help_of_every_command(path):
    said = run(*path.split(), "-h")
    assert said.exit_code == 0 and said.output == run(*path.split(), "--help").output


def test_help_and_errors_keep_the_real_names():
    assert "--ext-id" not in run("agent", "set", "--help").output
    assert "whoami" not in run("--help").output.split("Commands:")[1]


def test_agent_list_is_about_the_sessions_own_agent():
    cmd = cli_guesses.find(main, "agent list")
    with mock.patch.dict("os.environ", {"CANOPY_AGENT": "ada"}):
        assert cmd.make_context("list", []).params["slug"] == "ada"
    assert "Missing option" in run("agent", "landscape", CANOPY_AGENT="ada").output


class TestApi:
    def test_it_reads_and_prints(self):
        with mock.patch("orchestrator.canopy_web.call", return_value={"a": 1}) as call:
            out = run("api", "api/agents/ada/", "--workspace", "w")
        assert json.loads(out.output) == {"a": 1}
        call.assert_called_once_with("GET", "/api/agents/ada/", workspace="w")

    @pytest.mark.parametrize("path", [
        "/api/agents/ada/credentials/resolve", "/api/agents/ada/secret-requests/1", "/api/tokens/",
        "/api/agents/ada/vault/x", "/api/x/../agents/ada", "/api/agents/ada/cred%65ntials", "/admin/", "POST",
        "https://example.com/api/x", "/api/me/act-as-requests/7", "api/me/act-as-requests/7/",
        "/api/w/dimagi/me/act-as-requests/7?x=1", "/api/me//act-as-requests/7", "/api/me/ACT-AS-REQUESTS/7",
    ])
    def test_a_credential_a_way_round_or_another_address_is_refused(self, path):
        with mock.patch("orchestrator.canopy_web.call") as call:
            assert run("api", path).exit_code == 1
        call.assert_not_called()

    def test_an_act_as_request_is_refused_with_the_command_that_reads_it(self):
        with mock.patch("orchestrator.canopy_web.call") as call:
            out = run("api", "/api/me/act-as-requests/7")
        call.assert_not_called()
        assert "canopy act-as status" in out.output

    def test_the_list_of_act_as_requests_carries_no_token_and_is_read(self):
        with mock.patch("orchestrator.canopy_web.call", return_value=[]) as call:
            assert run("api", "/api/me/act-as-requests/").exit_code == 0
        call.assert_called_once()


def test_sessions_show_prints_the_sessions_state_and_none_of_the_rest():
    sid = "00000000-0000-0000-0000-000000000001"
    with mock.patch("orchestrator.canopy_web.call", return_value={"session": {"id": sid}, "turns": ["x"]}) as call:
        out = run("sessions", "show", sid, "--workspace", "w")
    assert json.loads(out.output) == {"id": sid}
    call.assert_called_once_with("GET", f"/api/canopy-sessions/{sid}/info", workspace="w")


class TestUpdate:
    def say(self, tmp_path, line, *args):
        plugin = tmp_path / "plugin"
        (plugin / "scripts").mkdir(parents=True)
        (plugin / "scripts" / "canopy-update-check.sh").write_text(f"echo '{line}'\n")
        registry = tmp_path / ".claude" / "plugins"
        registry.mkdir(parents=True)
        (registry / "installed_plugins.json").write_text(
            json.dumps({"plugins": {"canopy@canopy": [{"installPath": str(plugin)}]}}))
        with mock.patch("pathlib.Path.home", return_value=tmp_path):
            return run("update", *args)

    def test_check_is_what_it_does_anyway(self, tmp_path):
        out = self.say(tmp_path, "UP_TO_DATE 1.0.0", "--check")
        assert out.exit_code == 0 and "Nothing to do" in out.output

    @pytest.mark.parametrize("line, hint", [
        ("UP_TO_DATE 1.0.0", "Nothing to do"), ("UPGRADE_AVAILABLE 1.0.0 1.0.1", "canopy:update skill"),
        ("ERROR read_only", "installs it by itself"),
    ])
    def test_it_says_what_was_found_and_what_to_do(self, tmp_path, line, hint):
        out = self.say(tmp_path, line)
        assert out.exit_code == 0 and line in out.output and hint in out.output

    def test_a_failed_check_is_not_a_pass(self, tmp_path):
        assert self.say(tmp_path, "ERROR fetch_failed").exit_code == 1

    def test_no_plugin_is_said_plainly(self, tmp_path):
        with mock.patch("pathlib.Path.home", return_value=tmp_path):
            out = run("update")
        assert out.exit_code == 1 and "could not be checked" in out.output


def test_several_addresses_are_read_in_one_call():
    with mock.patch("orchestrator.canopy_web.call", side_effect=lambda m, p, workspace=None: {"at": p}):
        out = run("api", "/api/agents/ada/", "api/agents/hal/")
        assert json.loads(out.output) == {p: {"at": p} for p in ("/api/agents/ada/", "/api/agents/hal/")}


def test_one_address_that_may_not_be_read_stops_them_all_before_any_is():
    with mock.patch("orchestrator.canopy_web.call") as call:
        assert run("api", "/api/agents/ada/", "/api/tokens/").exit_code == 1
        call.assert_not_called()
