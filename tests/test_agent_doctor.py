"""Tests for the per-agent doctor (`canopy agent doctor`)."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from orchestrator.agent_doctor import (
    check_email_auth,
    check_gating,
    check_hook_wiring,
    check_identity,
    check_setup,
    run_agent_doctor,
    verdict,
)
from orchestrator.agent_facts import AgentFacts
from orchestrator.agent_email import gog_data_dir
from orchestrator.canopy_web import CanopyError
from orchestrator.cli import main


# --------------------------------------------------------------------------------------
# fixtures
# --------------------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _secrets_backend_offline(monkeypatch):
    """The secrets-backend check asks canopy-web; keep every test offline with a canopy-vault
    agent this device can open, unless a test is about that check."""
    monkeypatch.setattr("orchestrator.agent_doctor.probe_secrets_backend",
                        lambda slug: {"enabled": True, "kv": 1,
                                      "this_device": True, "error": ""})


@pytest.fixture(autouse=True)
def _env_materialized(monkeypatch, tmp_path_factory):
    """A machine where hal's env is already written (~/.hal/.env), so the 'Secrets
    materialized' check is green unless a test is about that check."""
    monkeypatch.delenv("CANOPY_AGENT_ENV_FILE", raising=False)
    home = tmp_path_factory.mktemp("home")
    (home / ".hal").mkdir()
    (home / ".hal" / ".env").write_text("CANOPY_WEB_PAT=pat-value\n")
    monkeypatch.setenv("HOME", str(home))


def _facts(**kw):
    return AgentFacts(**{"code_host": "none", "mail_kind": "none", "canopy_login": True, "asked": True, **kw})


def _agent_repo(tmp_path, *, email="hal@dimagi-ai.com", slug="hal",
                gating=True, hooks=True, agent_json_extra=None):
    repo = tmp_path / slug
    (repo / ".claude-plugin").mkdir(parents=True)
    (repo / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": slug}))
    (repo / "config").mkdir()
    # The fixture's gog home holds `credentials-<slug>.json`, so the repo declares
    # that client — an agent with no `gog_client` now gets the fleet's `canopy`.
    agent = {"name": slug.title(), "email": email, "gog_client": slug}
    agent.update(agent_json_extra or {})
    (repo / "config" / "agent.json").write_text(json.dumps(agent))
    if gating:
        (repo / "config" / "gating.json").write_text(
            json.dumps({"deny": [{"tool": "Bash", "pattern": "zzz-never-matches",
                                  "message": "m"}],
                        "approve": []}))
    if hooks:
        (repo / "hooks").mkdir()
        (repo / "hooks" / "gating_guard.py").write_text("# guard\n")
        (repo / ".claude").mkdir()
        (repo / ".claude" / "settings.json").write_text(json.dumps({
            "hooks": {"PreToolUse": [{"matcher": "Bash|PowerShell|Edit|Write",
                                      "hooks": [{"type": "command",
                                                 "command": "python3 \"$CLAUDE_PROJECT_DIR/hooks/gating_guard.py\""}]}]}
        }))
    return repo


def _gog_home(tmp_path, *, slug="hal", account="hal@dimagi-ai.com"):
    home = tmp_path / "gogcli"
    home.mkdir(exist_ok=True)
    data = Path(gog_data_dir(str(home)))   # where gog reads the client file on this OS
    data.mkdir(parents=True, exist_ok=True)
    (data / f"credentials-{slug}.json").write_text('{"client_id": "x"}')
    (home / "config.json").write_text(
        json.dumps({"account_clients": {account: slug}}))
    return str(home)


def _ok_runner(cmd, capture_output, text, timeout):
    # `gog auth list` must answer with a real payload: a healthy box has hal@ authed under
    # the client its repo pins, with the core scopes. Returning empty here would read as
    # "this mailbox has no token anywhere" and fail the Auth client check on a green box.
    if cmd[:3] == ["gog", "auth", "list"]:
        return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps({"accounts": [
            {"email": "hal@dimagi-ai.com", "client": "hal",
             "services": ["gmail", "drive", "docs", "sheets", "forms"]}]}))
    return SimpleNamespace(returncode=0, stdout="", stderr="")


def _steps(**status):
    keys = ("repo", "github", "mailbox", "vault", "runner", "job", "first_turn")
    return [{"key": k, "title": k.replace("_", " ").title(), "status": status.get(k, "done"),
             "where": "terminal" if k == "vault" else "web",
             "command": "canopy agent use hal" if k == "vault" else ""} for k in keys]


class _FakeClient:
    def __init__(self, identity, *, error=None, steps=None):
        self._error, self._steps = error, _steps() if steps is None else steps

    def setup_steps(self):
        if self._error:
            raise self._error
        return self._steps


def _client_factory(*, error=None, steps=None):
    return lambda identity: _FakeClient(identity, error=error, steps=steps)


# --------------------------------------------------------------------------------------
# individual checks
# --------------------------------------------------------------------------------------

def test_identity_ok_reports_slug_mailbox_client(tmp_path):
    result, ident = check_identity(_agent_repo(tmp_path))
    assert result.ok
    assert ident.account == "hal@dimagi-ai.com"
    assert "gog_client=hal" in result.detail


def test_an_agent_with_no_mailbox_is_whole(tmp_path):
    result, ident = check_identity(_agent_repo(tmp_path, email=""), _facts())
    assert result.level == "ok" and "mailbox=none" in result.detail
    assert ident.slug == "hal"


def test_canopys_address_wins_over_what_the_file_says(tmp_path):
    result, ident = check_identity(_agent_repo(tmp_path, slug="eva", email="eva@example.com"),
                                   _facts(mail_kind="hosted", mail_address="eva@dimagi.org"))
    assert ident.email == "eva@dimagi.org" and ident.account == ""
    assert result.level == "advice" and "correct the file" in result.detail


def test_a_placeholder_address_is_no_mailbox_when_canopy_cannot_be_asked(tmp_path):
    result, ident = check_identity(_agent_repo(tmp_path, slug="eva", email="eva@example.com"))
    assert result.level == "advice" and "canopy could not say" in result.detail
    assert ident.account == ""


def test_an_agent_whose_code_is_not_here_cannot_run(tmp_path):
    results, ok = run_agent_doctor(tmp_path)
    assert not ok and [r.level for r in results] == ["blocker"]


def test_gating_missing_file_fails(tmp_path):
    result = check_gating(_agent_repo(tmp_path, gating=False))
    assert not result.ok
    assert "no rails" in result.detail


def test_gating_counts_rules(tmp_path):
    result = check_gating(_agent_repo(tmp_path))
    assert result.ok
    # a legacy config (no `channels`) contributes no baseline rails — only its own
    assert "1 effective deny rail(s)" in result.detail and "0 fleet-baseline" in result.detail


def test_email_auth_skipped_without_identity():
    result = check_email_auth(None)
    assert not result.ok
    assert "skipped" in result.detail


def test_setup_404_names_register_command(tmp_path):
    _, ident = check_identity(_agent_repo(tmp_path))
    result = check_setup(
        ident, client_factory=_client_factory(
            error=CanopyError("GET /api/agents/hal/setup -> 404: agent 'hal' not found")))
    assert not result.ok
    assert "agent-publish register" in result.detail


def test_setup_reads_canopy_webs_checklist_not_a_second_opinion(tmp_path):
    _, ident = check_identity(_agent_repo(tmp_path))
    assert check_setup(ident, client_factory=_client_factory()).ok
    optional = _steps(mailbox="optional")
    assert check_setup(ident, client_factory=_client_factory(steps=optional)).ok
    result = check_setup(ident, client_factory=_client_factory(
        steps=_steps(vault="todo", runner="waiting")))
    assert result.level == "advice"      # a to-do list, not something broken
    assert "2 of 7 setup step(s) left" in result.detail
    assert "Vault (todo) — run `canopy agent use hal`" in result.detail
    assert "Runner (waiting)" in result.detail


def test_fix_registers_only_an_unregistered_agent_not_a_step_left(tmp_path):
    from orchestrator.agent_doctor import SETUP_CHECK, CheckResult, heal_agent
    calls = []
    fixers = {SETUP_CHECK: ("register", lambda repo: calls.append(repo) or "ok")}
    heal_agent(tmp_path, [CheckResult(SETUP_CHECK, False, "1 of 7 setup step(s) left")],
               fixers=fixers)
    assert calls == []
    heal_agent(tmp_path, [CheckResult(SETUP_CHECK, False, "agent 'hal' not registered — …")],
               fixers=fixers)
    assert calls == [tmp_path]


# --------------------------------------------------------------------------------------
# composition + CLI
# --------------------------------------------------------------------------------------

def _doctor(tmp_path, repo, facts, **kw):
    return run_agent_doctor(repo, **{"gog_dir": _gog_home(tmp_path), "runner": _ok_runner, "facts": facts,
                                     "client_factory": _client_factory(),
                                     "registry_path": str(_plugin_registry(tmp_path)), **kw})


def test_run_agent_doctor_all_green(tmp_path):
    results, ok = _doctor(tmp_path, _agent_repo(tmp_path), _facts(
        mail_kind="google", mail_address="hal@dimagi-ai.com", google_account="hal@dimagi-ai.com"))
    assert ok and verdict(results) == "ready", [r for r in results if not r.ok]


def test_an_agent_with_no_google_account_is_never_asked_about_google(tmp_path, monkeypatch):
    monkeypatch.setattr("orchestrator.agent_doctor.check_auth_client",
                        lambda *a, **k: pytest.fail("it has no Google account"))
    results, _ = _doctor(tmp_path, _agent_repo(tmp_path, email=""), _facts(
        code_host="canopy", mail_kind="hosted", mail_address="hal@dimagi.org"))
    assert verdict(results) == "ready", [r for r in results if not r.ok]
    assert [r.detail for r in results if r.name == "Google account"] == ["it uses none"]


def test_mail_canopy_hosts_needs_no_gmail_whatever_the_google_account_is_for(tmp_path, monkeypatch):
    monkeypatch.setattr("orchestrator.agent_doctor.check_email_auth",
                        lambda *a, **k: pytest.fail("its mail is not in Gmail"))

    def runner(cmd, **kw):
        out = json.dumps({"accounts": [{"email": "hal@dimagi-ai.com", "client": "hal",
                                        "services": ["drive", "docs", "sheets", "forms"]}]})
        return SimpleNamespace(returncode=0, stderr="", stdout=out if cmd[:3] == ["gog", "auth", "list"] else "")
    results, _ = _doctor(tmp_path, _agent_repo(tmp_path), _facts(
        mail_kind="hosted", mail_address="hal@dimagi.org", google_account="hal@dimagi-ai.com"), runner=runner)
    assert verdict(results) == "ready", [r for r in results if not r.ok]


def _drive_check(tmp_path, monkeypatch, *, skill, facts, env=""):
    from orchestrator.agent_doctor import check_drive_folder
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GDRIVE_ROOT_FOLDER", "ANOTHER-AGENTS")
    (tmp_path / "home" / ".hal").mkdir(parents=True)
    (tmp_path / "home" / ".hal" / ".env").write_text(env)
    repo = _agent_repo(tmp_path)
    (repo / "skills" / "bets").mkdir(parents=True)
    (repo / "skills" / "bets" / "SKILL.md").write_text(skill)
    return check_drive_folder(repo, check_identity(repo, facts)[1], facts)


GOOGLE = {"mail_kind": "google", "mail_address": "hal@dimagi-ai.com", "google_account": "hal@dimagi-ai.com"}
SAVES = "One page per bet, in Hal's Drive folder."


@pytest.mark.parametrize("skill, facts, env, level, says", [
    (SAVES, {}, "", "advice", "no Google account"),
    ("Run `canopy gdoc publish --project P`.", GOOGLE, "", "advice", "GDRIVE_ROOT_FOLDER"),
    (SAVES, GOOGLE, "GDRIVE_ROOT_FOLDER=F1\n", "ok", "set"),
    (SAVES, {**GOOGLE, "secrets": ("GDRIVE_ROOT_FOLDER",)}, "", "ok", "set"),
    ("Post it to the board.", {}, "", "ok", "none of its skills"),
])
def test_skills_that_save_to_drive_need_somewhere_to_save(tmp_path, monkeypatch, skill, facts, env, level, says):
    r = _drive_check(tmp_path, monkeypatch, skill=skill, facts=_facts(**facts), env=env)
    assert (r.level, says in r.detail) == (level, True), r
    assert level == "ok" or "bets" in r.detail


def test_the_doctor_runs_the_drive_folder_check(tmp_path):
    repo = _agent_repo(tmp_path, email="")
    (repo / "skills" / "bets").mkdir(parents=True)
    (repo / "skills" / "bets" / "SKILL.md").write_text(SAVES)
    results, ok = _doctor(tmp_path, repo, _facts())
    assert ok and [r.level for r in results if r.name == "Drive folder"] == ["advice"]


def test_a_scope_the_agent_never_said_it_uses_is_advice_and_one_it_did_is_a_problem():
    from orchestrator.agent_doctor import check_auth_services
    runner = _accounts_runner([{"email": "hal@dimagi-ai.com", "client": "hal", "services": ["gmail"]}])
    assert check_auth_services(_hal_identity(), runner=runner).level == "advice"


def test_a_problem_never_stops_the_agent_and_rails_not_in_force_do(tmp_path):
    repo = _agent_repo(tmp_path, email="")
    no_secrets = str(tmp_path / "none.json")
    results, ok = _doctor(tmp_path, repo, _facts(canopy_login=False), registry_path=no_secrets)
    assert ok and verdict(results) == "problems"
    assert [r.name for r in results if not r.ok] == ["canopy-web setup"]
    (repo / "config" / "gating.json").unlink()
    (repo / "bin").mkdir()
    (repo / "bin" / "hal-email").write_text("")
    results, ok = _doctor(tmp_path, repo, _facts())
    assert not ok and verdict(results) == "cannot_run"


def test_secrets_are_asked_for_only_when_some_are_declared(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "bare"))
    from orchestrator.agent_doctor import check_secrets_materialized
    repo = _agent_repo(tmp_path)
    assert check_secrets_materialized(repo, declared=()).level == "ok"
    needs = check_secrets_materialized(repo, declared=("X",))
    assert needs.level == "problem" and needs.fixed_by == "machine"


def test_not_opening_the_vault_is_fine_once_the_values_are_here(tmp_path):
    from orchestrator.agent_doctor import check_secrets_backend
    _, ident = check_identity(_agent_repo(tmp_path))
    shut = lambda slug: {"enabled": True, "kv": 1, "this_device": False, "error": ""}  # noqa: E731
    assert check_secrets_backend(ident, probe=shut, written=True).level == "ok"
    assert check_secrets_backend(ident, probe=shut).level == "problem"


def _github(*codes):
    import io
    import urllib.error
    answers = iter(codes)

    def opener(req, timeout):
        raise urllib.error.HTTPError(req.full_url, next(answers), "", {}, io.BytesIO())
    return opener


def test_github_is_asked_only_of_an_agent_whose_code_is_there():
    from orchestrator.agent_doctor import check_github
    never = lambda *a, **k: pytest.fail("no GitHub repo to ask about")  # noqa: E731
    assert check_github(_facts(code_host="canopy"), token="t", opener=never) is None
    there = _facts(code_host="github", github_repo="org/hal")
    assert check_github(there, token="t", opener=_github(422, 422)).level == "ok"
    refused = check_github(there, token="t", opener=_github(422, 403))
    assert refused.level == "problem" and "cannot push on org/hal" in refused.detail
    assert check_github(there, token="", opener=never).level == "problem"
    assert check_github(there, token="t", opener=_github(500)).level == "advice"
    assert "reconnect" in check_github(there, token="t", opener=_github(401)).detail


FACTS = json.dumps({"code_host": "canopy", "github_repo": "", "google_account": "", "canopy_login": True,
                    "mail": {"kind": "none", "address": "", "live": None}, "secrets": []})
REPORT = "https://canopy.test/api/harness/drills/7/report?t=x"


@pytest.fixture
def reported(monkeypatch):
    """What the report link was sent."""
    sent = []
    monkeypatch.setattr("orchestrator.agent_facts.send_report", lambda url, body, **k: sent.append((url, body)))
    monkeypatch.setattr("orchestrator.agent_doctor.AgentClient", _client_factory())
    return sent


def test_a_readiness_check_reports_every_finding_and_who_fixes_it(tmp_path, monkeypatch, reported):
    monkeypatch.chdir(_agent_repo(tmp_path, email=""))
    result = CliRunner().invoke(main, ["agent", "doctor", "--slug", "hal", "--report", REPORT,
                                       "--facts", FACTS, "--problem", "the sales database refuses its key"])
    assert result.exit_code == 0, result.output
    [(url, body)] = reported
    assert url == REPORT and body["outcome"] == "warn"
    assert "the sales database refuses its key" in body["summary"]
    assert "code: kept by canopy" in body["checks"][0]["detail"]
    assert {"name": "Found by the agent", "level": "problem", "owner": "agent",
            "detail": "the sales database refuses its key"} in body["checks"]


def test_a_readiness_check_reports_even_when_the_agents_files_are_not_here(tmp_path, monkeypatch, reported):
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(main, ["agent", "doctor", "--slug", "nobody-here", "--report", REPORT])
    assert result.exit_code == 0, result.output
    assert reported[0][1]["outcome"] == "fail" and reported[0][1]["checks"][0]["level"] == "blocker"


def test_a_report_that_was_refused_is_said(tmp_path, monkeypatch, reported):
    monkeypatch.chdir(_agent_repo(tmp_path, email=""))

    def refuse(*a, **k):
        raise OSError("HTTP Error 404")
    monkeypatch.setattr("orchestrator.agent_facts.send_report", refuse)
    result = CliRunner().invoke(main, ["agent", "doctor", "--slug", "hal", "--report", REPORT])
    assert result.exit_code != 0 and "NOT accepted" in result.output


def test_facts_that_are_not_json_are_refused(tmp_path):
    assert CliRunner().invoke(main, ["agent", "doctor", "--facts", "nope"]).exit_code == 2


def test_a_report_goes_only_to_a_secure_link(tmp_path):
    result = CliRunner().invoke(main, ["agent", "doctor", "--report", "http://elsewhere.test/x"])
    assert result.exit_code == 2


def test_facts_come_from_canopy_and_an_unreachable_canopy_is_said():
    from orchestrator.agent_doctor import check_facts, facts_for

    class Web:
        def __init__(self, cfg):
            pass

        def facts(self):
            return {"code_host": "canopy", "github_repo": "", "google_account": "", "canopy_login": True,
                    "mail": {"kind": "none", "address": "", "live": None}, "secrets": []}
    facts = facts_for("hal", client_factory=Web)
    assert facts.asked and facts.code_host == "canopy" and facts.secrets == ()
    assert check_facts(facts).level == "ok"

    def offline(cfg):
        raise RuntimeError("no login")
    assert "no login" in check_facts(facts_for("hal", client_factory=offline)).detail


def test_cli_agent_doctor_json_and_exit_code(tmp_path, monkeypatch):
    repo = _agent_repo(tmp_path)
    monkeypatch.setattr("orchestrator.agent_doctor.preflight",
                        lambda identity, gog_dir=None, runner=None: (True, ["OK: gog Gmail ready"]))
    monkeypatch.setattr("orchestrator.agent_doctor.AgentClient", _client_factory(error=CanopyError("not found")))
    result = CliRunner().invoke(main, ["agent", "doctor", "--repo", str(repo), "--json-output"])
    payload = json.loads(result.output)
    # Something to fix, and it can work: the exit code says only the second.
    assert result.exit_code == 0 and payload["ok"] is True and payload["verdict"] == "problems"
    assert all(c["level"] in ("ok", "advice", "problem", "blocker") for c in payload["checks"])
    (repo / ".claude-plugin" / "plugin.json").unlink()
    result = CliRunner().invoke(main, ["agent", "doctor", "--repo", str(repo), "--json-output"])
    assert result.exit_code == 1 and json.loads(result.output)["ok"] is False


def test_cli_agent_doctor_all_sweeps_fleet_and_gates_on_any_failure(tmp_path, monkeypatch):
    # `--all` discovers every agent, runs the per-agent doctor on each, and exits non-zero if ANY
    # agent has a failing check — the fleet readiness gate.
    from orchestrator.doctor import CheckResult
    from orchestrator.fleet_align import Agent

    good, bad = tmp_path / "good", tmp_path / "bad"
    monkeypatch.setattr(
        "orchestrator.fleet_align.discover_agents",
        lambda *a, **k: [Agent("good", good, True), Agent("bad", bad, True)])

    def fake_doctor(path, **kw):
        if path == good:
            return [CheckResult("Identity", True, "ok")], True
        return [CheckResult("Identity", False, "mailbox is the factory PLACEHOLDER")], False
    monkeypatch.setattr("orchestrator.agent_doctor.run_agent_doctor", fake_doctor)

    result = CliRunner().invoke(main, ["agent", "doctor", "--all", "--json-output"])
    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["ok"] is False
    assert {a["slug"]: a["ok"] for a in payload["agents"]} == {"good": True, "bad": False}


# --------------------------------------------------------------------------------------
# hook wiring, zero-rails, self-managed provisioning,
# full remediation
# --------------------------------------------------------------------------------------

def test_hook_wiring_warns_when_agent_still_registers_its_own_guard(tmp_path):
    """canopy's session hook enforces config/gating.json. An agent hook is a
    leftover — WARN (so fleet health names it), never FAIL."""
    result = check_hook_wiring(_agent_repo(tmp_path))
    assert result.ok and result.warn
    assert ".claude/settings.json" in result.detail and "hooks/gating_guard.py" in result.detail


def test_hook_wiring_green_without_any_agent_hook(tmp_path):
    repo = _agent_repo(tmp_path, hooks=False)
    result = check_hook_wiring(repo)
    assert result.ok and not result.warn and "session gating hook" in result.detail


def test_hook_wiring_green_when_settings_dont_reference_guard(tmp_path):
    repo = _agent_repo(tmp_path)
    (repo / ".claude" / "settings.json").write_text(json.dumps(
        {"env": {"CANOPY_AGENT": "hal"}, "hooks": {"PreToolUse": []}}))
    result = check_hook_wiring(repo)
    assert result.ok and not result.warn


def test_gating_zero_rails_fails_for_outbound_capable_agent(tmp_path):
    repo = _agent_repo(tmp_path)
    (repo / "config" / "gating.json").write_text(json.dumps({"deny": [], "approve": []}))
    (repo / "bin").mkdir()
    (repo / "bin" / "hal-email").write_text("#!/usr/bin/env python3\n")
    result = check_gating(repo)
    assert not result.ok and "outbound-capable" in result.detail


def test_gating_zero_rails_ok_without_email_shim(tmp_path):
    repo = _agent_repo(tmp_path)
    (repo / "config" / "gating.json").write_text(json.dumps({"deny": [], "approve": []}))
    result = check_gating(repo)
    assert result.ok


def test_email_auth_keeps_full_multiline_remediation():
    ident = SimpleNamespace(slug="hal", account="hal@dimagi-ai.com", client="hal")
    def runner(cmd, capture_output, text, timeout):
        return SimpleNamespace(returncode=1, stdout="", stderr="oauth broken")
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        result = check_email_auth(ident, gog_dir=d, runner=runner)
    assert not result.ok
    # the FULL fix block survives, not just line 1 (an early line AND the last line both present)
    assert "canopy agent bootstrap --slug hal" in result.detail
    assert "SHARED fleet OAuth client" in result.detail


# --------------------------------------------------------------------------------------
# check_auth_services — Apps Script (and full service surface) coverage
# --------------------------------------------------------------------------------------

def _auth_list_runner(services):
    """Fake `gog auth list --json` returning hal's account with the given services."""
    payload = json.dumps({"accounts": [
        {"email": "hal@dimagi-ai.com", "client": "hal", "services": list(services)}]})

    def run(cmd, capture_output, text, timeout):
        return SimpleNamespace(returncode=0, stdout=payload, stderr="")
    return run


def _hal_identity():
    from orchestrator.agent_email import EmailIdentity
    return EmailIdentity(slug="hal", account="hal@dimagi-ai.com", client="hal")


def test_auth_services_passes_when_all_granted():
    from orchestrator.agent_doctor import check_auth_services
    from orchestrator.agent_email import LOGIN_SERVICES
    services = [s.strip() for s in LOGIN_SERVICES.split(",")]
    r = check_auth_services(_hal_identity(), runner=_auth_list_runner(services))
    assert r.ok and "granted" in r.detail


def test_auth_services_does_not_require_appscript_by_default():
    """hal/ace never use Apps Script. Requiring the fleet-wide LOGIN_SERVICES of every agent
    reported both as broken over a scope they don't use — a false positive that would have
    sent a human through a pointless browser re-login."""
    from orchestrator.agent_doctor import check_auth_services
    r = check_auth_services(
        _hal_identity(),
        runner=_auth_list_runner(["gmail", "drive", "docs", "sheets", "forms"]))
    assert r.ok and "appscript" not in r.detail


def _identity_with_repo(tmp_path, services, *, slug="echo"):
    from orchestrator.agent_email import EmailIdentity
    repo = tmp_path / slug
    (repo / "config").mkdir(parents=True)
    (repo / "config" / "agent.json").write_text(json.dumps(
        {"name": slug.title(), "email": f"{slug}@dimagi-ai.com", "gog_services": services}))
    return EmailIdentity(slug=slug, account=f"{slug}@dimagi-ai.com", client=slug, repo=repo)


def test_auth_services_honours_per_agent_declared_services(tmp_path):
    """echo genuinely needs `slides`, which LOGIN_SERVICES omits — so the old fleet-wide
    check could never have caught it missing."""
    from orchestrator.agent_doctor import check_auth_services
    ident = _identity_with_repo(tmp_path, ["gmail", "drive", "slides"])

    def runner(cmd, capture_output, text, timeout):
        payload = json.dumps({"accounts": [
            {"email": "echo@dimagi-ai.com", "client": "echo",
             "services": ["gmail", "drive"]}]})
        return SimpleNamespace(returncode=0, stdout=payload, stderr="")

    r = check_auth_services(ident, runner=runner)
    assert not r.ok and "slides" in r.detail and "gog_services" in r.detail


def test_auth_services_remediation_preserves_already_granted_scopes(tmp_path):
    """`gog login --services` REPLACES the grant set, so the fix command must re-request the
    scopes the agent already has — otherwise remediating one gap silently revokes others."""
    from orchestrator.agent_doctor import check_auth_services
    ident = _identity_with_repo(tmp_path, ["gmail", "slides"])

    def runner(cmd, capture_output, text, timeout):
        payload = json.dumps({"accounts": [
            {"email": "echo@dimagi-ai.com", "client": "echo",
             "services": ["gmail", "drive", "appscript"]}]})
        return SimpleNamespace(returncode=0, stdout=payload, stderr="")

    r = check_auth_services(ident, runner=runner)
    assert not r.ok
    cmd = r.detail.split("--services ", 1)[1]
    for svc in ("appscript", "drive", "gmail", "slides"):
        assert svc in cmd


def test_auth_services_skips_when_not_introspectable():
    from orchestrator.agent_doctor import check_auth_services

    def gog_missing(cmd, capture_output, text, timeout):
        return SimpleNamespace(returncode=1, stdout="", stderr="err")
    r = check_auth_services(_hal_identity(), runner=gog_missing)
    assert r.ok and "skipped" in r.detail  # email-auth owns the hard failure, not this


def test_auth_services_skipped_without_identity():
    from orchestrator.agent_doctor import check_auth_services
    r = check_auth_services(None)
    assert not r.ok and "identity" in r.detail


# --------------------------------------------------------------------------------------
# check_gating — fleet-baseline rails mounted via `channels` count as rails
# --------------------------------------------------------------------------------------

def _fleet_baseline(tmp_path, rails=("email",)):
    """A stand-in installed canopy plugin dir holding agent-core/gating-baseline.json."""
    plugin = tmp_path / "canopy-plugin"
    (plugin / "agent-core").mkdir(parents=True)
    (plugin / "agent-core" / "gating-baseline.json").write_text(json.dumps({
        "channels": {ch: [{"tool": "Bash", "pattern": "gog gmail send",
                           "message": "use bin/{slug}-email"}] for ch in rails}
    }))
    return plugin


def test_gating_channels_baseline_counts_as_effective_rails(tmp_path, monkeypatch):
    """echo/hal ship `"deny": []` + `"channels": ["email"]`. gating_guard merges the fleet
    baseline in front of the local list at call time, so they ARE railed — counting only the
    local array reported both as unrailed outbound agents."""
    monkeypatch.setenv("CANOPY_PLUGIN_DIR", str(_fleet_baseline(tmp_path)))
    repo = _agent_repo(tmp_path)
    (repo / "config" / "gating.json").write_text(
        json.dumps({"slug": "hal", "channels": ["email"], "deny": [], "approve": []}))
    (repo / "bin").mkdir()
    (repo / "bin" / "hal-email").write_text("#!/usr/bin/env python3\n")
    result = check_gating(repo)
    assert result.ok and "fleet-baseline" in result.detail


def test_gating_unresolvable_baseline_fails_because_guard_fails_closed(tmp_path, monkeypatch):
    """Channels mounted but the baseline unreadable is the state where gating_guard blocks
    EVERY guarded call — a hard failure, not a pass."""
    monkeypatch.setenv("CANOPY_PLUGIN_DIR", str(tmp_path / "nonexistent"))
    repo = _agent_repo(tmp_path)
    (repo / "config" / "gating.json").write_text(
        json.dumps({"slug": "hal", "channels": ["email"], "deny": [], "approve": []}))
    result = check_gating(repo)
    assert not result.ok and "fails CLOSED" in result.detail


def test_gating_still_fails_when_no_channels_and_no_local_rails(tmp_path):
    """The original protection survives: an outbound agent mounting nothing and declaring
    nothing is genuinely unrailed."""
    repo = _agent_repo(tmp_path)
    (repo / "config" / "gating.json").write_text(json.dumps({"deny": [], "approve": []}))
    (repo / "bin").mkdir()
    (repo / "bin" / "hal-email").write_text("#!/usr/bin/env python3\n")
    result = check_gating(repo)
    assert not result.ok and "0 effective deny rails" in result.detail


# --------------------------------------------------------------------------------------
# check_hook_wiring — a plugin-registered agent hook is the one that fires everywhere
# --------------------------------------------------------------------------------------

def test_hook_wiring_warns_on_plugin_style_hooks_json(tmp_path):
    """ace registers its guard in hooks/hooks.json — and because plugins are installed
    user-scope, it fired in every session on the machine."""
    repo = _agent_repo(tmp_path, hooks=False)
    (repo / "hooks").mkdir()
    (repo / "hooks" / "hooks.json").write_text(json.dumps({
        "hooks": {"PreToolUse": [{"matcher": "Bash|PowerShell", "hooks": [
            {"type": "command",
             "command": 'python3 "${CLAUDE_PLUGIN_ROOT}/hooks/gating_guard.py"'}]}]}
    }))
    result = check_hook_wiring(repo)
    assert result.ok and result.warn and "hooks/hooks.json" in result.detail


# --------------------------------------------------------------------------------------
# check_plugin_install — repo cloned but plugin never installed
# --------------------------------------------------------------------------------------

def _plugin_registry(tmp_path, *, plugins=("hal",), scope="user", version="0.1.5"):
    reg = tmp_path / "installed_plugins.json"
    reg.write_text(json.dumps({"version": 2, "plugins": {
        f"{p}@{p}": [{"scope": scope, "version": version}] for p in plugins}}))
    return reg


def test_plugin_install_ok_when_registered(tmp_path):
    from orchestrator.agent_doctor import check_plugin_install
    repo = _agent_repo(tmp_path)
    r = check_plugin_install(repo, registry_path=str(_plugin_registry(tmp_path)))
    assert r.ok and "hal@hal installed" in r.detail and "user scope" in r.detail


def test_plugin_install_fails_when_repo_present_but_plugin_absent(tmp_path):
    """The dominant new-machine gap: full checkout, valid config, every other check green —
    and not one of the agent's skills can be invoked."""
    from orchestrator.agent_doctor import check_plugin_install
    repo = _agent_repo(tmp_path, agent_json_extra={"repo": "dimagi-internal/hal"})
    r = check_plugin_install(repo, registry_path=str(_plugin_registry(tmp_path, plugins=("ace",))))
    assert not r.ok
    assert "NOT installed" in r.detail
    assert "/plugin marketplace add dimagi-internal/hal" in r.detail
    assert "/plugin install hal@hal" in r.detail


def test_plugin_install_remediation_names_a_source_from_a_relative_repo(tmp_path, monkeypatch):
    """`--repo .` is the DOCUMENTED invocation, and it used to render the fix as
    "`/plugin marketplace add ` then ..." — an empty argument.

    All three legs of `_plugin_source` are empty on a freshly-scaffolded agent:
    `create-agent` writes no `repo` key and `git init`s with no remote, so the
    last resort (`Path(repo).name`) decides — and unresolved, `Path(".").name`
    is `""`. That is precisely the reader least able to guess what was omitted.
    """
    from orchestrator.agent_doctor import check_plugin_install
    repo = _agent_repo(tmp_path, slug="scout")
    monkeypatch.chdir(repo)
    r = check_plugin_install(Path("."), registry_path=str(_plugin_registry(tmp_path)))
    assert not r.ok
    assert "/plugin marketplace add scout" in r.detail
    assert "/plugin marketplace add `" not in r.detail  # the empty-argument regression


def test_plugin_install_skipped_when_registry_absent(tmp_path):
    """Absence of introspection is not evidence of breakage (same rule as auth services)."""
    from orchestrator.agent_doctor import check_plugin_install
    repo = _agent_repo(tmp_path)
    r = check_plugin_install(repo, registry_path=str(tmp_path / "nope.json"))
    assert r.ok and "skipped" in r.detail


def test_plugin_install_na_without_plugin_manifest(tmp_path):
    from orchestrator.agent_doctor import check_plugin_install
    repo = _agent_repo(tmp_path)
    (repo / ".claude-plugin" / "plugin.json").unlink()
    r = check_plugin_install(repo, registry_path=str(_plugin_registry(tmp_path)))
    assert r.ok and "n/a" in r.detail


# --------------------------------------------------------------------------------------
# check_required_plugins — sibling plugins the agent's own skills call
# --------------------------------------------------------------------------------------

def test_required_plugins_na_when_none_declared(tmp_path):
    from orchestrator.agent_doctor import check_required_plugins
    r = check_required_plugins(_agent_repo(tmp_path),
                               registry_path=str(_plugin_registry(tmp_path)))
    assert r.ok and "n/a" in r.detail


def test_required_plugins_fails_when_dependency_absent(tmp_path):
    """A real state (eva): her OWN plugin installed, chrome-sales — which every
    Salesforce/Drive tool she calls comes from — not installed, and only prose said so."""
    from orchestrator.agent_doctor import check_required_plugins
    repo = _agent_repo(tmp_path, slug="eva", email="eva@dimagi-ai.com", agent_json_extra={
        "required_plugins": [{"name": "chrome-sales",
                              "marketplace": "dimagi-internal/chrome-sales",
                              "note": "then run the chrome-sales:setup skill"}]})
    r = check_required_plugins(repo, registry_path=str(_plugin_registry(tmp_path,
                                                                       plugins=("eva",))))
    assert not r.ok
    assert "chrome-sales" in r.detail
    assert "/plugin marketplace add dimagi-internal/chrome-sales" in r.detail
    assert "/plugin install chrome-sales@chrome-sales" in r.detail
    assert "chrome-sales:setup skill" in r.detail


def test_required_plugins_accepts_bare_string_entries(tmp_path):
    from orchestrator.agent_doctor import check_required_plugins
    repo = _agent_repo(tmp_path, agent_json_extra={"required_plugins": ["chrome-sales"]})
    r = check_required_plugins(repo, registry_path=str(_plugin_registry(tmp_path)))
    assert not r.ok and "/plugin install chrome-sales@chrome-sales" in r.detail


def test_required_plugins_passes_when_installed(tmp_path):
    from orchestrator.agent_doctor import check_required_plugins
    repo = _agent_repo(tmp_path, agent_json_extra={"required_plugins": ["chrome-sales"]})
    reg = _plugin_registry(tmp_path, plugins=("hal", "chrome-sales"))
    r = check_required_plugins(repo, registry_path=str(reg))
    assert r.ok and "all 1 declared plugin(s) installed" in r.detail and "chrome-sales" in r.detail


def test_required_plugins_ignores_marketplace_suffix_when_matching(tmp_path):
    """Registry keys are `plugin@marketplace`; a dependency installed from a differently-named
    marketplace still counts as present."""
    from orchestrator.agent_doctor import check_required_plugins
    repo = _agent_repo(tmp_path, agent_json_extra={"required_plugins": ["chrome-sales"]})
    reg = tmp_path / "reg.json"
    reg.write_text(json.dumps({"version": 2, "plugins": {
        "chrome-sales@dimagi-internal": [{"scope": "user", "version": "2.0.0"}]}}))
    r = check_required_plugins(repo, registry_path=str(reg))
    assert r.ok


def test_required_plugins_skipped_when_registry_absent(tmp_path):
    """Absence of introspection is not evidence of breakage."""
    from orchestrator.agent_doctor import check_required_plugins
    repo = _agent_repo(tmp_path, agent_json_extra={"required_plugins": ["chrome-sales"]})
    r = check_required_plugins(repo, registry_path=str(tmp_path / "nope.json"))
    assert r.ok and "skipped" in r.detail


# --------------------------------------------------------------------------------------
# check_secrets_materialized — the env file exists HERE and holds values
# --------------------------------------------------------------------------------------

def test_secrets_materialized_checks_the_agents_own_env_home(tmp_path):
    """`canopy agent env` writes ~/.<slug>/.env; it must exist and every var must hold a value."""
    from orchestrator.agent_doctor import check_secrets_materialized
    repo = _agent_repo(tmp_path)
    home = tmp_path / "home"
    r = check_secrets_materialized(repo, home=home)
    assert not r.ok and "does not exist" in r.detail and "/hal:setup" in r.detail
    (home / ".hal").mkdir(parents=True)
    (home / ".hal" / ".env").write_text("A=lit\nCANOPY_WEB_PAT=\n")
    r = check_secrets_materialized(repo, home=home)
    assert not r.ok and "empty CANOPY_WEB_PAT" in r.detail and "Canopy vault" in r.detail
    (home / ".hal" / ".env").write_text("A=lit\nCANOPY_WEB_PAT=secret-value\n")
    r = check_secrets_materialized(repo, home=home)
    assert r.ok and "all 2 var(s)" in r.detail and "secret-value" not in r.detail


# --------------------------------------------------------------------------------------
# check_rails_fire — configured vs actually ENFORCED
# --------------------------------------------------------------------------------------

def _railed_repo(tmp_path, monkeypatch, guard_body):
    """The probe targets canopy's ENGINE (session mode), not the agent's legacy loader."""
    plugin = _fleet_baseline(tmp_path)
    (plugin / "agent-core" / "gating_guard.py").write_text(guard_body)
    monkeypatch.setenv("CANOPY_PLUGIN_DIR", str(plugin))
    repo = _agent_repo(tmp_path, hooks=False)
    (repo / "config" / "gating.json").write_text(
        json.dumps({"slug": "hal", "channels": ["email"], "deny": [], "approve": []}))
    return repo


def test_rails_fire_passes_when_guard_blocks_the_probe(tmp_path, monkeypatch):
    from orchestrator.agent_doctor import check_rails_fire
    repo = _railed_repo(tmp_path, monkeypatch, "import sys\nsys.exit(2)\n")
    r = check_rails_fire(repo)
    assert r.ok and "in force" in r.detail


def test_rails_fire_probes_the_session_hook_from_the_agents_own_project(tmp_path, monkeypatch):
    """The probe must look like the agent's own session — `--session`, project dir = repo."""
    from orchestrator.agent_doctor import check_rails_fire
    guard = ("import os, sys\n"
             "ok = '--session' in sys.argv and os.environ.get('CLAUDE_PROJECT_DIR')\n"
             "sys.exit(2 if ok and os.path.isdir(os.environ['CLAUDE_PROJECT_DIR']) else 0)\n")
    repo = _railed_repo(tmp_path, monkeypatch, guard)
    assert check_rails_fire(repo).ok


def test_rails_fire_runs_the_real_engine(tmp_path, monkeypatch):
    """End to end against the shipped engine + baseline: an email-mounting agent's raw send
    is blocked by canopy's session hook with no agent hook registered at all."""
    from orchestrator.agent_doctor import check_rails_fire
    plugin = Path(__file__).resolve().parents[1] / "plugins" / "canopy"
    monkeypatch.setenv("CANOPY_PLUGIN_DIR", str(plugin))
    repo = _agent_repo(tmp_path, hooks=False)
    (repo / "config" / "gating.json").write_text(
        json.dumps({"slug": "hal", "channels": ["email"], "deny": [], "approve": []}))
    r = check_rails_fire(repo)
    assert r.ok and "in force" in r.detail, r.detail


def test_rails_fire_fails_without_the_canopy_engine(tmp_path, monkeypatch):
    from orchestrator.agent_doctor import check_rails_fire
    repo = _railed_repo(tmp_path, monkeypatch, "import sys\nsys.exit(2)\n")
    (tmp_path / "canopy-plugin" / "agent-core" / "gating_guard.py").unlink()
    r = check_rails_fire(repo)
    assert not r.ok and "not installed" in r.detail


def test_rails_fire_catches_configured_but_unenforced(tmp_path, monkeypatch):
    """The failure only an ACTIVE probe can see: valid config, guard that stops nothing —
    a broken import or bad interpreter leaves every file-reading check green."""
    from orchestrator.agent_doctor import check_rails_fire
    repo = _railed_repo(tmp_path, monkeypatch, "import sys\nsys.exit(0)\n")
    r = check_rails_fire(repo)
    assert not r.ok and "DECLARED BUT NOT ENFORCED" in r.detail


def test_rails_fire_catches_a_guard_that_only_blocks_bash(tmp_path, monkeypatch):
    """The shape the old engine had: blocks the Bash probe, waves the identical PowerShell one
    through. A Bash-only probe called this 'rails are in force'."""
    from orchestrator.agent_doctor import check_rails_fire
    guard = ("import json, sys\n"
             "p = json.load(sys.stdin)\n"
             "sys.exit(2 if p['tool_name'] == 'Bash' else 0)\n")
    repo = _railed_repo(tmp_path, monkeypatch, guard)
    r = check_rails_fire(repo)
    assert not r.ok and "PowerShell" in r.detail and "NOT ENFORCED" in r.detail


def test_rails_fire_skips_when_no_rail_predicts_a_block(tmp_path, monkeypatch):
    """Never assert a block the agent's own config doesn't call for."""
    from orchestrator.agent_doctor import check_rails_fire
    monkeypatch.setenv("CANOPY_PLUGIN_DIR", str(_fleet_baseline(tmp_path, rails=())))
    repo = _agent_repo(tmp_path)
    (repo / "config" / "gating.json").write_text(
        json.dumps({"slug": "hal", "channels": [], "deny": [], "approve": []}))
    r = check_rails_fire(repo)
    assert r.ok and "skipped" in r.detail


# --------------------------------------------------------------------------------------
# heal_agent — --fix applies only the safe, non-interactive repairs
# --------------------------------------------------------------------------------------

def test_heal_agent_runs_fixer_only_for_failing_checks(tmp_path):
    from orchestrator.agent_doctor import heal_agent
    from orchestrator.doctor import CheckResult
    called = []
    fixers = {"Secrets materialized": ("fix", lambda repo: called.append(repo) or "did it")}
    results = [CheckResult("Secrets materialized", False, "missing"),
               CheckResult("Email auth (gog)", False, "dead token")]
    actions = heal_agent(tmp_path, results, fixers=fixers)
    assert actions == [("fix", True, "did it")]
    assert len(called) == 1  # the un-fixable check was left alone, not half-attempted


def test_heal_agent_reports_fixer_failure_without_raising(tmp_path):
    from orchestrator.agent_doctor import heal_agent
    from orchestrator.doctor import CheckResult

    def boom(repo):
        raise RuntimeError("canopy-web unreachable")

    actions = heal_agent(tmp_path, [CheckResult("Secrets materialized", False, "missing")],
                         fixers={"Secrets materialized": ("fix", boom)})
    assert actions == [("fix", False, "canopy-web unreachable")]


def test_heal_agent_noop_when_all_green(tmp_path):
    from orchestrator.agent_doctor import heal_agent
    from orchestrator.doctor import CheckResult
    assert heal_agent(tmp_path, [CheckResult("Secrets materialized", True, "fine")]) == []


# --------------------------------------------------------------------------------------
# check_auth_client — the mailbox is authed, but under which OAuth client?
#
# A state that NOTHING in the shared doctor would otherwise see:
# the cloud box has a live echo@ token under the `echo` client while the repo pinned
# `canopy`. `granted_services` looks up (account, client) as a pair, so a mismatch reads as
# "account not found" -> None -> check_auth_services would return OK/"skipped". The one check
# that could name the problem must not go green on it.
# --------------------------------------------------------------------------------------

def _accounts_runner(accounts, *, returncode=0):
    payload = json.dumps({"accounts": accounts})

    def run(cmd, capture_output, text, timeout):
        return SimpleNamespace(returncode=returncode, stdout=payload, stderr="")
    return run


def test_auth_client_passes_when_the_pin_matches_the_token():
    from orchestrator.agent_doctor import check_auth_client
    r = check_auth_client(_hal_identity(), runner=_accounts_runner([
        {"email": "hal@dimagi-ai.com", "client": "hal", "services": ["gmail"]}]))
    assert r.ok and "hal" in r.detail


def test_auth_client_fails_when_mailbox_is_authed_under_another_client():
    """The exact cloud-box state. This must FAIL loudly and name the re-login, not skip."""
    from orchestrator.agent_doctor import check_auth_client
    from orchestrator.agent_email import EmailIdentity
    ident = EmailIdentity(slug="echo", account="echo@dimagi-ai.com", client="canopy")
    r = check_auth_client(ident, runner=_accounts_runner([
        {"email": "echo@dimagi-ai.com", "client": "echo",
         "services": ["gmail", "drive"]}]))
    assert not r.ok
    assert "`echo`" in r.detail and "canopy" in r.detail
    assert "gog login echo@dimagi-ai.com --client canopy" in r.detail


@pytest.mark.parametrize("declared,held", [("canopy", "canopy-web"), ("canopy-web", "canopy")])
def test_auth_client_passes_when_the_other_fleet_client_holds_the_mailbox(declared, held):
    """`canopy` and `canopy-web` are one app (FLEET_CLIENTS). A mailbox signed in through
    canopy-web's button (canopy-web) serves a repo that declares `canopy`, and turns
    resolve to it — not drift, and no re-login to suggest."""
    from orchestrator.agent_doctor import check_auth_client
    from orchestrator.agent_email import EmailIdentity
    ident = EmailIdentity(slug="ada", account="ada@dimagi-ai.com", client=declared)
    r = check_auth_client(ident, runner=_accounts_runner([
        {"email": "ada@dimagi-ai.com", "client": held, "services": ["gmail", "drive"]}]))
    assert r.ok, r.detail
    assert f"`{held}`" in r.detail and "gog login" not in r.detail


def test_relogin_remedies_never_name_the_web_client():
    """`canopy-web` is a Web client: gog's loopback login cannot run under it. A remedy for
    a mailbox resolved to `canopy-web` must say `--client canopy`, and offer the button."""
    from orchestrator.agent_doctor import check_auth_client
    from orchestrator.agent_email import EmailIdentity, login_command
    assert "--client canopy " in login_command("ada@dimagi-ai.com", "canopy-web")
    assert "--client echo " in login_command("echo@dimagi-ai.com", "echo")
    ident = EmailIdentity(slug="ada", account="ada@dimagi-ai.com", client="canopy-web")
    r = check_auth_client(ident, runner=_accounts_runner([
        {"email": "someone-else@dimagi-ai.com", "client": "canopy", "services": ["gmail"]}]))
    assert not r.ok
    assert "--client canopy-web" not in r.detail
    assert "Connect Google" in r.detail


def test_auth_client_relogin_fix_preserves_granted_scopes():
    """`gog login --services` REPLACES the grant set. A re-login onto the configured client
    must re-request what the stray token already had, or fixing the client silently revokes
    scopes the agent uses."""
    from orchestrator.agent_doctor import check_auth_client
    from orchestrator.agent_email import EmailIdentity
    ident = EmailIdentity(slug="echo", account="echo@dimagi-ai.com", client="canopy")
    r = check_auth_client(ident, runner=_accounts_runner([
        {"email": "echo@dimagi-ai.com", "client": "echo",
         "services": ["gmail", "drive", "appscript"]}]))
    cmd = r.detail.split("--services ", 1)[1]
    for svc in ("appscript", "drive", "gmail"):
        assert svc in cmd


def test_auth_client_reports_no_token_at_all_distinctly():
    from orchestrator.agent_doctor import check_auth_client
    r = check_auth_client(_hal_identity(), runner=_accounts_runner([
        {"email": "someone-else@dimagi-ai.com", "client": "canopy", "services": ["gmail"]}]))
    assert not r.ok and "no gog token" in r.detail.lower()


def test_auth_client_skips_when_gog_cannot_be_introspected():
    from orchestrator.agent_doctor import check_auth_client
    r = check_auth_client(_hal_identity(), runner=_accounts_runner([], returncode=1))
    assert r.ok and "skipped" in r.detail


def test_auth_client_skipped_without_identity():
    from orchestrator.agent_doctor import check_auth_client
    r = check_auth_client(None)
    assert not r.ok and "identity" in r.detail


def test_auth_services_scores_the_client_that_actually_holds_the_token(tmp_path):
    """The regression that hid the cloud-box failure: with the pin pointing at a client that
    has no token, this used to report "not introspectable" and pass. It must instead score
    the mailbox's real grant set — here, missing `slides`."""
    from orchestrator.agent_doctor import check_auth_services
    ident = _identity_with_repo(tmp_path, ["gmail", "drive", "slides"])
    ident.client = "canopy"                      # repo pin
    r = check_auth_services(ident, runner=_accounts_runner([
        {"email": "echo@dimagi-ai.com", "client": "echo",   # token lives here
         "services": ["gmail", "drive"]}]))
    assert not r.ok and "slides" in r.detail


def test_auth_services_still_skips_when_the_mailbox_has_no_token_anywhere():
    """No token at all is check_auth_client's finding (and email-auth's) — not a second,
    duplicate red herring from the services check."""
    from orchestrator.agent_doctor import check_auth_services
    r = check_auth_services(_hal_identity(), runner=_accounts_runner([]))
    assert r.ok and "skipped" in r.detail


def test_agent_doctor_runs_the_auth_client_check(tmp_path):
    from orchestrator.agent_doctor import run_agent_doctor
    repo = _agent_repo(tmp_path)
    results, _ = run_agent_doctor(repo, runner=_accounts_runner([]),
                                  client_factory=_FakeClient)
    assert any(r.name == "Auth client" for r in results)


def test_auth_client_offers_both_directions_not_just_a_relogin():
    """Which side is stale is not knowable from here: the box may have missed the client
    migration, or the checkout may predate a pin that already moved. A one-way "go re-login"
    is wrong half the time, and wrong costs a browser round-trip and a scope-REPLACING grant.
    So the detail offers both directions."""
    from orchestrator.agent_doctor import check_auth_client
    from orchestrator.agent_email import EmailIdentity
    ident = EmailIdentity(slug="echo", account="echo@dimagi-ai.com", client="echo")
    r = check_auth_client(ident, runner=_accounts_runner([
        {"email": "echo@dimagi-ai.com", "client": "canopy", "services": ["gmail"]}]))
    assert not r.ok
    assert "gog login echo@dimagi-ai.com --client echo" in r.detail   # migrate the box
    assert "gog_client" in r.detail and "`canopy`" in r.detail        # or move the pin
    assert "pull first" in r.detail


# --------------------------------------------------------------------------------------
# The doctor's half of the same blind spot.
#
# `gog auth list` collapses to one row per ACCOUNT, so a mailbox holding tokens under two
# clients shows only one. Without the token store, both checks below would speak confidently
# about a box they can only half see: the client check would demand a browser re-login that
# was already done, and the services check would score a grant set that isn't the one in use.
# --------------------------------------------------------------------------------------

def _accounts_and_tokens_runner(accounts, token_keys, *, returncode=0):
    accounts_payload = json.dumps({"accounts": accounts})
    tokens_payload = json.dumps({"keys": list(token_keys)})

    def run(cmd, capture_output, text, timeout):
        if cmd[:4] == ["gog", "auth", "tokens", "list"]:
            return SimpleNamespace(returncode=returncode, stdout=tokens_payload, stderr="")
        return SimpleNamespace(returncode=returncode, stdout=accounts_payload, stderr="")
    return run


def test_auth_client_passes_when_only_the_token_store_proves_the_pin():
    """Repo pins `canopy`, `token:canopy:echo@` exists, and the account listing shows
    only `echo`. The check must not report "this box and this checkout disagree" and
    prescribe a scope-replacing browser re-login that is not needed."""
    from orchestrator.agent_doctor import check_auth_client
    from orchestrator.agent_email import EmailIdentity
    ident = EmailIdentity(slug="echo", account="echo@dimagi-ai.com", client="canopy")
    r = check_auth_client(ident, runner=_accounts_and_tokens_runner(
        [{"email": "echo@dimagi-ai.com", "client": "echo", "services": ["gmail", "drive"]}],
        ["token:echo:echo@dimagi-ai.com", "token:canopy:echo@dimagi-ai.com"]))
    assert r.ok
    assert "canopy" in r.detail
    assert "gog login" not in r.detail


def test_auth_services_skips_rather_than_failing_when_no_scopes_are_readable():
    """gog publishes no per-pair scopes, so a mailbox known only from the token store has an
    UNKNOWN grant set. Reading that as an empty one would report every required scope as
    missing — a red on a box that may be perfectly authorized."""
    from orchestrator.agent_doctor import check_auth_services
    from orchestrator.agent_email import EmailIdentity
    ident = EmailIdentity(slug="echo", account="echo@dimagi-ai.com", client="canopy")

    def runner(cmd, capture_output, text, timeout):
        if cmd[:4] == ["gog", "auth", "tokens", "list"]:
            return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(
                {"keys": ["token:canopy:echo@dimagi-ai.com"]}))
        return SimpleNamespace(returncode=1, stdout="", stderr="boom")

    r = check_auth_services(ident, runner=runner)
    assert r.ok and "skipped" in r.detail


# --------------------------------------------------------------------------------------
# secrets backend: canopy vault
# --------------------------------------------------------------------------------------

def _ident(slug="hal"):
    return SimpleNamespace(slug=slug)


@pytest.mark.parametrize("probe,ok,warn,want", [
    ({"enabled": True, "kv": 1, "this_device": True},
     True, False, "secrets: canopy vault (zero-knowledge, kv 1), this device has access: yes"),
    ({"enabled": True, "kv": 2, "this_device": False},
     False, False, "this device has access: no — `canopy agent use hal` says who grants it"),
    ({"enabled": True, "kv": 0, "this_device": False},
     True, False, "kv 0"),
    ({"enabled": None, "kv": None, "this_device": None},
     True, False, "only an admin of hal can see"),
    ({"enabled": False},
     True, False, "canopy-web holds the values"),
    ({"error": "GET … -> 503"}, True, True, "could not ask canopy-web"),
])
def test_secrets_backend_says_where_secrets_live(probe, ok, warn, want):
    from orchestrator.agent_doctor import check_secrets_backend
    r = check_secrets_backend(_ident(), probe=lambda slug: {"error": "", **probe})
    assert (r.ok, r.warn) == (ok, warn) and want in r.detail


def test_secrets_backend_skips_without_identity_and_survives_a_probe_crash():
    from orchestrator.agent_doctor import check_secrets_backend

    def boom(slug):
        raise RuntimeError("down")

    assert "skipped" in check_secrets_backend(None).detail
    r = check_secrets_backend(_ident(), probe=boom)
    assert r.ok and r.warn and "down" in r.detail


def test_check_setup_reports_an_unreachable_canopy_web_instead_of_crashing():
    import urllib.error

    from orchestrator import agent_doctor

    class Offline:
        def __init__(self, cfg):
            pass

        def setup_steps(self):
            raise urllib.error.URLError("no route")

    ident = type("I", (), {"slug": "hal"})()
    res = agent_doctor.check_setup(ident, client_factory=Offline)
    assert res.ok is False and "canopy-web unreachable" in res.detail


# ── canopy-web token source ─────────────────────────────────────────────────────────────
from orchestrator.agent_doctor import check_token_source  # noqa: E402


def _script(repo, rel, text):
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


def test_token_source_passes_when_scripts_ask_canopy(tmp_path):
    _script(tmp_path, "bin/_http.py",
            'subprocess.run(["canopy", "agent", "token", "--slug", S])\n'
            'fallback = os.environ.get("CANOPY_WEB_PAT")  # phase-1, behind canopy\n')
    _script(tmp_path, "bin/other", "from _http import token\n")
    assert check_token_source(tmp_path).ok


def test_token_source_fails_a_script_that_reads_the_pat_itself(tmp_path):
    _script(tmp_path, "bin/feed", 'tok = os.environ["CANOPY_WEB_PAT"]\n')
    r = check_token_source(tmp_path)
    assert not r.ok and "bin/feed" in r.detail and "canopy agent token" in r.detail


def test_token_source_fails_the_workbench_token_even_behind_canopy(tmp_path):
    _script(tmp_path, "lib/pat.ts",
            "execFileSync('canopy', ['agent', 'token', '--slug', 'ace'])\n"
            "readFileSync(home + '/.claude/canopy/workbench-token')\n")
    assert not check_token_source(tmp_path).ok


def test_token_source_honours_the_allow_marker_and_skips_tests(tmp_path):
    _script(tmp_path, "bin/park",
            "# canopy-token: allow (acts as the runner owner)\n"
            "open('~/.claude/canopy/workbench-token')\n")
    _script(tmp_path, "tests/test_x.py", 'os.environ["CANOPY_WEB_PAT"] = "t"\n')
    _script(tmp_path, "lib/x.test.ts", "process.env.CANOPY_WEB_PAT\n")
    assert check_token_source(tmp_path).ok


def test_token_source_ignores_prose_that_names_the_workbench_token(tmp_path):
    _script(tmp_path, "bin/_tok.py",
            '"""Never the operator\'s ~/.claude/canopy/workbench-token."""\n'
            'r = subprocess.run([exe, "agent", "token", "--slug", "hal"])  # not canopy/workbench-token\n')
    _script(tmp_path, "lib/pat.ts", "// never ~/.claude/canopy/workbench-token\n/* nor canopy/workbench-token */\n")
    _script(tmp_path, "scripts/setup.sh", "# ~/.claude/canopy/workbench-token is the operator's\n")
    assert check_token_source(tmp_path).ok


def test_token_source_counts_reads_not_mentions_of_the_pat(tmp_path):
    _script(tmp_path, "lib/env.ts", "const ALLOW = /^(?:NOVA_API_KEY$|CANOPY_WEB_PAT$)/;\n")
    _script(tmp_path, "bin/smoke", 'os.environ.pop("CANOPY_WEB_PAT", None)\n')
    assert check_token_source(tmp_path).ok
    for name, body in [("bin/a.sh", 'curl -H "Authorization: Bearer $CANOPY_WEB_PAT"\n'),
                       ("lib/b.ts", "const t = process.env.CANOPY_WEB_PAT;\n"),
                       ("bin/c.py", 'tok = load().get("CANOPY_WEB_PAT")\n'),
                       ("bin/d.py", 'TOKEN = Path.home() / ".claude/canopy/workbench-token"\n')]:
        d = tmp_path / name.replace("/", "_")
        _script(d, name, body)
        assert not check_token_source(d).ok, name


# --------------------------------------------------------------------------------------
# State files: a folder that lists but does not download
# --------------------------------------------------------------------------------------

def _state_runner(download):
    """gog over a Drive holding a Doc and one cursor file in `Process State`."""
    import subprocess

    def run(cmd, **kw):
        out, code, err = "{}", 0, ""
        if cmd[1:3] == ["drive", "ls"] and "ROOT-HAL" in cmd:
            out = json.dumps({"files": [{"id": "STATE", "name": "Process State",
                                         "mimeType": "application/vnd.google-apps.folder"}]})
        elif cmd[1:3] == ["drive", "ls"] and "STATE" in cmd:
            out = json.dumps([
                {"id": "doc", "name": "Notes", "mimeType": "application/vnd.google-apps.document"},
                {"id": "cur", "name": "hal--x.cursor.json", "mimeType": "application/json"}])
        elif cmd[1:3] == ["drive", "download"]:
            assert cmd[3] == "cur"
            out, code, err = download
        elif cmd[1:3] == ["drive", "mkdir"]:
            pytest.fail("a doctor creates nothing")
        return subprocess.CompletedProcess(cmd, code, out, err)
    return run


def _state_check(tmp_path, monkeypatch, runner, env="GDRIVE_ROOT_FOLDER=ROOT-HAL\n", gog_ok=True):
    from orchestrator.agent_doctor import check_state_readable
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    # Under --all this process carries another agent's root: it must not be the one read.
    monkeypatch.setenv("GDRIVE_ROOT_FOLDER", "ROOT-OTHER")
    (tmp_path / "home" / ".hal").mkdir(parents=True)
    (tmp_path / "home" / ".hal" / ".env").write_text(env)
    repo = _agent_repo(tmp_path)
    _, ident = check_identity(repo)
    return check_state_readable(repo, ident, gog_ok=gog_ok, runner=runner)


def test_state_check_downloads_one_of_the_agents_own_files(tmp_path, monkeypatch):
    r = _state_check(tmp_path, monkeypatch, _state_runner(("{}", 0, "")))
    assert r.ok and r.detail == "read hal--x.cursor.json"


def test_state_check_names_the_folder_and_the_setting_when_downloading_is_off(tmp_path, monkeypatch):
    r = _state_check(tmp_path, monkeypatch, _state_runner(
        ("", 1, "Google API error (403 cannotDownloadFile): This file cannot be downloaded by the user.")))
    assert not r.ok
    assert "drive.google.com/drive/folders/STATE" in r.detail and "Share > Settings" in r.detail


def test_state_check_skips_what_other_checks_own(tmp_path, monkeypatch):
    r = _state_check(tmp_path, monkeypatch, lambda *a, **k: pytest.fail("no call"), gog_ok=False)
    assert r.ok and r.detail.startswith("skipped")


# --------------------------------------------------------------------------------------
# the agent's own scripts, connected tools, coaching
# --------------------------------------------------------------------------------------

def _bin_script(repo, name, body):
    path = repo / "bin" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)


def _rows(tmp_path, repo, facts=None, **kw):
    results, ok = _doctor(tmp_path, repo, facts or _facts(), **kw)
    return {r.name: r for r in results}, ok


def test_an_agents_own_script_that_fails_is_a_problem_naming_its_exit_code(tmp_path):
    repo = _agent_repo(tmp_path, agent_json_extra={"smoke": [
        {"name": "Weekly report", "run": ["bin/report", "--dry-run"]}, {"run": ["bin/fine"]}]})
    _bin_script(repo, "report", 'echo "asked with $1"; echo "no sign-in for the sheet" >&2; exit 3')
    _bin_script(repo, "fine", "exit 0")
    rows, ok = _rows(tmp_path, repo, smoke=True)
    bad = rows["Own script: Weekly report"]
    assert ok and bad.level == "problem"
    assert "exited 3" in bad.detail and "no sign-in for the sheet" not in bad.detail
    assert rows["Own script: bin/fine"].level == "ok"


def test_scripts_run_only_when_asked_for(tmp_path):
    repo = _agent_repo(tmp_path, agent_json_extra={"smoke": [{"run": ["bin/mark"]}]})
    _bin_script(repo, "mark", "touch ran")
    _rows(tmp_path, repo)
    assert not (repo / "ran").exists()


@pytest.mark.parametrize("entry,says", [
    ({"run": ["/bin/sh", "-c", "touch ran"]}, "agent's repo"),
    ({"run": ["../outside"]}, "agent's repo"),
    ({"run": ["bin/not-there"]}, "agent's repo"),
    ({"run": "bin/x --dry-run"}, '"run": ['),
    ("bin/x", '"run": ['),
    ({"run": ["bin/slow"], "timeout": 1}, "did not finish"),
    ({"run": ["bin/plain"]}, "could not start"),
])
def test_an_entry_that_cannot_run_says_why(tmp_path, entry, says):
    from orchestrator.agent_doctor import check_smoke
    repo = _agent_repo(tmp_path, agent_json_extra={"smoke": [entry]})
    _bin_script(repo, "slow", "exec sleep 5")
    (repo / "bin" / "plain").write_text("not executable")
    (repo.parent / "outside").write_text("#!/bin/sh\n")
    [row] = check_smoke(repo)
    assert row.level == "problem" and says in row.detail
    assert not (repo / "ran").exists()


def _smoke_rows(tmp_path, *entries, **scripts):
    from orchestrator.agent_doctor import check_smoke
    repo = _agent_repo(tmp_path, agent_json_extra={"smoke": list(entries)})
    for name, body in scripts.items():
        _bin_script(repo, name, body)
    return repo, check_smoke(repo)


def test_what_a_script_printed_stays_on_this_machine(tmp_path):
    secret = "ghp_" + "a1B2" * 9
    _, rows = _smoke_rows(
        tmp_path, {"run": ["bin/plain"]}, {"run": ["bin/py"]}, {"run": ["bin/arg", secret], "name": f"With {secret}"},
        plain=f'echo "not allowed: {secret}" >&2; exit 2', arg="exit 4",
        py=f"cat >&2 <<'EOF'\nTraceback (most recent call last):\n  File \"x\"\ngoogle.auth.RefreshError: {secret}\nEOF\nexit 1")
    assert secret not in str([r.to_dict() for r in rows])
    assert [("exited 2" in rows[0].detail), ("exited 1 (RefreshError)" in rows[1].detail),
            ("exited 4" in rows[2].detail)] == [True] * 3


@pytest.mark.parametrize("arg", ["--send", "--apply", "--publish", "--delete", "--fix", "--FIX", "--send=yes",
                                 "x --delete"])
def test_a_command_that_plainly_writes_is_not_run(tmp_path, arg):
    repo, [row] = _smoke_rows(tmp_path, {"run": ["bin/mark", arg]}, mark="touch ran")
    assert row.level == "problem" and "was not run" in row.detail and not (repo / "ran").exists()


def test_a_command_declared_twice_runs_once(tmp_path):
    repo, rows = _smoke_rows(tmp_path, {"run": ["bin/mark"]}, {"run": ["bin/mark"], "name": "Again"},
                             mark="echo x >> ran")
    assert len(rows) == 1 and (repo / "ran").read_text() == "x\n"


@pytest.mark.parametrize("fails", [True, False])
def test_with_fix_each_script_still_runs_once(tmp_path, monkeypatch, fails):
    from orchestrator import agent_doctor
    from orchestrator.cli import main
    repo = _agent_repo(tmp_path, agent_json_extra={"smoke": [{"run": ["bin/mark"]}]})
    _bin_script(repo, "mark", "echo x >> ran" + ("; exit 1" if fails else ""))
    monkeypatch.setattr(agent_doctor, "heal_agent", lambda path, results: [("something", True, "fixed")])
    monkeypatch.setattr(agent_doctor, "facts_for", lambda slug, **kw: _facts())
    out = CliRunner().invoke(main, ["agent", "doctor", "--repo", str(repo), "--fix", "--json-output"])
    assert (repo / "ran").read_text() == "x\n", out.output
    assert "Own script: bin/mark" in out.output


def test_at_the_timeout_what_the_script_started_ends_too(tmp_path):
    import time
    repo, [row] = _smoke_rows(tmp_path, {"run": ["bin/slow"], "timeout": 1},
                              slow="(sleep 2; touch late) &\nsleep 20")
    assert "did not finish in 1s" in row.detail
    time.sleep(2)
    assert not (repo / "late").exists()


@pytest.mark.parametrize("timeout", ["soon", float("nan"), float("inf"), 10**400, [5], {"s": 1}, True, None, -3])
def test_a_timeout_that_is_no_number_does_not_stop_the_check(tmp_path, timeout):
    _, [row] = _smoke_rows(tmp_path, {"run": ["bin/fine"], "timeout": timeout}, fine="exit 0")
    assert row.level == "ok"


WRITES = {"plugin_canopy_canopy-web": ["salesforce_create_record", "salesforce_delete_record"]}


@pytest.mark.parametrize("deny,named", [
    ([], []),
    ([{"tool": "Bash", "pattern": "salesforce", "message": "m"}], []),
    ([{"pattern": "salesforce", "message": "m"}], []),            # about any call, so about none
    ([{"tool_pattern": "__salesforce_delete_", "message": "m"}], ["salesforce_delete_record"]),
    ([{"tool_pattern": "__salesforce_", "message": "m"}], ["salesforce_create_record", "salesforce_delete_record"]),
])
def test_a_connected_tool_that_writes_and_no_rail_names_is_said_as_advice(tmp_path, deny, named):
    repo = _agent_repo(tmp_path)
    (repo / "config" / "gating.json").write_text(json.dumps({"deny": deny, "approve": []}))
    rows, ok = _rows(tmp_path, repo, _facts(write_tools=WRITES, said_for_check=True))
    row = rows["Connected tools that change things"]
    bare = [t for t in WRITES["plugin_canopy_canopy-web"] if t not in named]
    assert ok and row.level == ("advice" if bare else "ok")
    assert [t for t in WRITES["plugin_canopy_canopy-web"] if t in row.detail] == bare


def test_an_agent_with_no_such_tool_or_an_older_canopy_has_no_such_row(tmp_path):
    repo = _agent_repo(tmp_path)
    for facts in (_facts(write_tools={}, said_for_check=True), _facts()):
        rows, _ = _rows(tmp_path, repo, facts)
        assert "Connected tools that change things" not in rows and "Coaching" not in rows


@pytest.mark.parametrize("waiting,schedule,settings,level,says", [
    (True, "", None, "problem", "no config/coach.json"),
    (True, "", {}, "problem", "dry_run"),
    (True, "", {"dry_run": True}, "problem", "dry_run"),
    (True, "no schedule runs it", {"dry_run": False}, "problem", "no schedule runs it"),
    (True, "", {"dry_run": False}, "ok", "notes go out"),
    (False, "no schedule runs it", None, "ok", "nobody has opted in"),
])
def test_people_who_opted_in_to_a_coach_that_sends_nothing(tmp_path, waiting, schedule, settings, level, says):
    repo = _agent_repo(tmp_path)
    if settings is not None:
        (repo / "config" / "coach.json").write_text(json.dumps(settings))
    rows, ok = _rows(tmp_path, repo, _facts(
        write_tools={}, said_for_check=True, coaching={"people_waiting": waiting, "schedule_problem": schedule}))
    assert ok and rows["Coaching"].level == level and says in rows["Coaching"].detail


def test_what_a_checks_prompt_leaves_out_is_asked_of_canopy(tmp_path):
    """The prompt's facts are written for whoever reads the chat; these two are the agent's own."""
    class Web:
        def __init__(self, cfg):
            pass

        def facts(self):
            return {"code_host": "github", "write_tools": WRITES,
                    "coaching": {"people_waiting": True, "schedule_problem": "no schedule runs it"}}

        def __getattr__(self, name):
            return getattr(_client_factory()({}), name)
    rows, _ = _rows(tmp_path, _agent_repo(tmp_path), _facts(code_host="canopy"), client_factory=Web)
    assert rows["Coaching"].level == "problem" and rows["Connected tools that change things"].level == "advice"
    assert "kept by canopy" in rows["What it is made of"].detail   # the prompt's own answer stands
