"""`canopy agent prepare --runner` — the one per-agent preparation every runner calls.

Each test pins a lesson canopy-web's runner/ec2/bootstrap_agents.sh learned the hard way;
the logic here keeps all of them:
- the agent's env and the gog client both come from the values canopy-web resolved for the
  runner (the Canopy vault, workspace vault layered under the agent's);
- the GitHub token rides one git command's environment, never argv or the box;
- a clone whose pull failed is still provisioned; no clone at all fails the agent but
  still reports;
- required plugins are pulled every pass, get node deps when the lockfile moved, and get their
  key files from the agent's Canopy vault;
- the mailbox is the INSTANCE's (canopy-web), never the repo's;
- readiness is tri-state: "did not check" is never reported as broken;
- canopy-web unreachable is not "unregistered".
"""
from __future__ import annotations

import json
import subprocess
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator import agent_prepare as ap
from orchestrator.agent_prepare import RunnerCredentials, RunnerPreparer, turn_readiness

GH = "ghp_OWNER"


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    """Every path under ~ (~/.<slug>/.env, its stamp, gog, plugins) lands in tmp — a test
    must never touch the real machine's agent state."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    # GH_TOKEN too: a cloud runner exports its own, and the box's token would read as the
    # preparer leaking the agent's into a non-git call.
    for k in ("AGENT_SLUG", "GH_TOKEN"):
        monkeypatch.delenv(k, raising=False)


def _token(client="canopy", email="ace@dimagi-ai.com", created="2026-10-01T00:00:00Z"):
    return json.dumps({"client": client, "email": email, "created_at": created,
                       "refresh_token": "r"})


class Box:
    """A fake machine: records every command, answers git/claude/npm/gog."""

    def __init__(self, tmp: Path, *, pull_fails=False, clone_fails=False,
                 gog_live=True, accounts=None):
        self.tmp, self.calls = tmp, []
        self.pull_fails, self.clone_fails = pull_fails, clone_fails
        self.gog_live, self.accounts = gog_live, accounts or []
        self.markets, self.plugins = set(), set()
        self.envs = []               # (argv, full env) per call
        self.setup_result = None     # what `bash bin/<slug>-setup` returns (default: ok)

    def __call__(self, argv, **kw):
        env = kw.get("env") or {}
        self.calls.append((list(argv), None, env.get("GH_TOKEN"), kw.get("cwd")))
        self.envs.append((list(argv), dict(env)))
        ok = SimpleNamespace(returncode=0, stdout="", stderr="")
        bad = lambda e: SimpleNamespace(returncode=1, stdout="", stderr=e)  # noqa: E731
        cmd = argv[0]
        if cmd == "git":
            sub = [a for a in argv if not a.startswith("credential.") and a != "-c"]
            if "clone" in sub:
                if self.clone_fails:
                    return bad("fatal: repository not found")
                dest = Path(sub[-1])
                (dest / ".git").mkdir(parents=True, exist_ok=True)
                (dest / ".claude-plugin").mkdir(exist_ok=True)
                (dest / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": dest.name}))
                return ok
            return bad("fatal: could not read Username") if self.pull_fails else ok
        if cmd == "claude":
            if argv[2:4] == ["marketplace", "list"]:
                return SimpleNamespace(returncode=0, stdout="\n".join(self.markets), stderr="")
            if argv[2] == "list":
                return SimpleNamespace(returncode=0, stdout="\n".join(self.plugins), stderr="")
            if argv[2:4] == ["marketplace", "add"]:
                self.markets.add(Path(argv[4]).name)
                return ok
            if argv[2] == "install":
                self.plugins.add(argv[3])
                return ok
        if cmd == "npm":
            nm = Path(kw["cwd"]) / "node_modules"
            nm.mkdir(exist_ok=True)
            (nm / ".package-lock.json").write_text("{}")
            return ok
        if cmd == "gog":
            if argv[1:3] == ["auth", "list"]:
                return SimpleNamespace(returncode=0, stdout=json.dumps({"accounts": self.accounts}),
                                       stderr="")
            return ok
        if cmd == "bash":
            return self.setup_result or ok
        return ok

    def ran(self, head):
        return [c for c in self.calls if c[0][:len(head)] == head]


def _repo(root: Path, slug="ace", *, gog_client="canopy", required=None, setup=False):
    repo = root / slug
    (repo / ".git").mkdir(parents=True, exist_ok=True)
    (repo / ".claude-plugin").mkdir(exist_ok=True)
    (repo / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": slug}))
    (repo / ".claude-plugin" / "marketplace.json").write_text(json.dumps({"name": slug}))
    (repo / "config").mkdir(exist_ok=True)
    cfg = {"email": "repo-says@dimagi-ai.com", "gog_client": gog_client}
    if required:
        cfg["required_plugins"] = required
    (repo / "config" / "agent.json").write_text(json.dumps(cfg))
    if setup:
        (repo / "bin").mkdir(exist_ok=True)
        (repo / "bin" / f"{slug}-setup").write_text("#!/bin/bash\n")
    return repo


def _creds(**over):
    base = dict(repo_url="https://github.com/dimagi-internal/ace",
                github_token=GH, mailbox="ace@dimagi-ai.com",
                web_gog_token=_token(),
                values={"CANOPY_WEB_PAT": "x", "gog-oauth-client": '{"installed": {}}'})
    return RunnerCredentials(**{**base, **over})


def _prep(tmp, box, creds=None, reports=None, verify_ok=True):
    reports = reports if reports is not None else []

    def transport(method, url, headers, data):
        reports.append((method, url, json.loads(data) if data else None))
        return 200, "{}"

    return RunnerPreparer(
        base_url="https://canopy.test", token="runner-pat", agent_root=tmp / "agents",
        plugin_deps_root=tmp / "deps", transport=transport,
        creds_for=lambda s: creds or _creds(), runner_name="cloud-test",
        runner=box, gog_dir=str(tmp / "gog"), home=tmp / "home",
        verify=lambda ident, gog_dir=None: (verify_ok, ["x"]), echo=lambda _m: None,
        platform="linux")


def test_the_gog_token_and_client_come_from_canopy_web_and_the_canopy_vault(tmp_path):
    _repo(tmp_path / "agents")
    box = Box(tmp_path)
    rep = _prep(tmp_path, box).prepare("ace")
    assert rep.env_ok is True and rep.client_creds_ok and rep.gog_client == "canopy"
    assert rep.token.startswith("canopy-web canopy")


def test_the_github_token_rides_one_git_commands_env_never_argv(tmp_path):
    box = Box(tmp_path)
    _prep(tmp_path, box).prepare("ace", credentials_only=False)
    git = box.ran(["git"])
    assert git and all(c[2] == GH for c in git)
    assert all(GH not in " ".join(c[0]) for c in box.calls)
    assert all(c[2] is None for c in box.calls if c[0][0] != "git")


def test_a_clone_whose_pull_failed_is_still_provisioned(tmp_path):
    _repo(tmp_path / "agents")
    box = Box(tmp_path, pull_fails=True)
    rep = _prep(tmp_path, box).prepare("ace")
    assert any("repo not updated" in n for n in rep.notes)
    assert rep.env_ok is True and (tmp_path / "home" / ".ace" / ".env").is_file()


def test_no_clone_at_all_fails_the_agent_but_still_reports(tmp_path):
    reports = []
    rep = _prep(tmp_path, Box(tmp_path, clone_fails=True), reports=reports).prepare("ace")
    assert not rep.ok and any("clone of" in n for n in rep.notes)
    assert [r[0] for r in reports] == ["POST"]
    assert reports[0][1].endswith("/api/agents/ace/bootstrap-report")


def test_required_plugins_are_pulled_every_pass_get_deps_and_key_files(tmp_path):
    _repo(tmp_path / "agents", required=[{"name": "chrome-sales",
                                         "marketplace": "dimagi-internal/chrome-sales"}])
    dep = tmp_path / "deps" / "chrome-sales"
    (dep / ".git").mkdir(parents=True)
    (dep / "package.json").write_text("{}")
    (dep / "config").mkdir()
    (dep / "config" / "secrets.yaml").write_text(
        "secrets:\n  - name: gws-sa-key\n"
        "    target: '{repo}/.gws-sa-key.json'\n"
        "  - name: sf\n    target: '{repo}/sf'\n"
        "    optional: true\n")
    box = Box(tmp_path)
    creds = _creds(values={"CANOPY_WEB_PAT": "x", "gws-sa-key": "KEYFILE"})
    rep = _prep(tmp_path, box, creds=creds).prepare("ace")
    assert box.ran(["git", "-c"]) and any(dep.as_posix() in " ".join(c[0]) and "pull" in c[0]
                                          for c in box.ran(["git"]))
    assert [c[3] for c in box.ran(["npm"])] == [str(dep)]
    assert (dep / ".gws-sa-key.json").read_text() == "KEYFILE"      # the agent's vault
    assert not (dep / "sf").exists()                                   # optional: never staged
    assert "chrome-sales@chrome-sales" in box.plugins and "ace@ace" in box.plugins
    assert not [n for n in rep.notes if n.startswith("plugins:")], rep.notes


def _canopy_updater(home: Path) -> Path:
    cache = home / ".claude" / "plugins" / "cache" / "canopy" / "canopy" / "0.2.900"
    (cache / "hooks").mkdir(parents=True)
    (cache / "hooks" / "fleet_session_start_update.py").write_text("def refresh_plugin(): ...\n")
    (home / ".claude" / "plugins" / "installed_plugins.json").write_text(json.dumps(
        {"plugins": {"canopy@canopy": [{"installPath": str(cache)}]}}))
    return cache / "hooks" / "fleet_session_start_update.py"


def test_an_installed_directory_plugin_is_refreshed_from_its_clone_not_left_as_installed(tmp_path):
    _repo(tmp_path / "agents", required=[{"name": "chrome-sales",
                                         "marketplace": "dimagi-internal/chrome-sales"}])
    (tmp_path / "deps" / "chrome-sales" / ".git").mkdir(parents=True)
    updater = _canopy_updater(tmp_path / "home")
    box = Box(tmp_path)
    box.markets |= {"ace", "chrome-sales"}
    box.plugins |= {"ace@ace", "chrome-sales@chrome-sales"}

    rep = _prep(tmp_path, box).prepare("ace")

    refreshed = [c[0] for c in box.ran(["python3", str(updater), "--refresh"])]
    assert refreshed == [
        ["python3", str(updater), "--refresh", "ace", "--clone", str(tmp_path / "agents" / "ace")],
        ["python3", str(updater), "--refresh", "chrome-sales",
         "--clone", str(tmp_path / "deps" / "chrome-sales")]]
    assert not box.ran(["claude", "plugin", "install"])
    assert rep.plugins == "2 ok", rep.notes


def _registered_elsewhere(tmp_path, box, origins, kind="directory"):
    """`chrome-sales` is installed on this box from its own agent's clone, and `ace` requires
    it, which clones it a second time under deps. `origins`: {clone path: its origin}."""
    _repo(tmp_path / "agents", required=[{"name": "chrome-sales",
                                         "marketplace": "dimagi-internal/chrome-sales"}])
    own, dep = tmp_path / "agents" / "chrome-sales", tmp_path / "deps" / "chrome-sales"
    for d in (own, dep):
        (d / ".git").mkdir(parents=True)
    updater = _canopy_updater(tmp_path / "home")
    (tmp_path / "home" / ".claude" / "plugins" / "known_marketplaces.json").write_text(json.dumps(
        {"chrome-sales": {"source": {"source": kind}, "installLocation": str(own)}}))
    box.markets |= {"ace", "chrome-sales"}
    box.plugins |= {"ace@ace", "chrome-sales@chrome-sales"}

    def run(argv, **kw):
        if argv[:1] == ["git"] and argv[3:] == ["remote", "get-url", "origin"]:
            box(argv, **kw)
            return SimpleNamespace(returncode=0, stdout=origins[Path(argv[2]).parent.name] + "\n", stderr="")
        return box(argv, **kw)

    return own, dep, updater, run


def test_a_required_plugin_installed_from_its_own_agents_clone_is_refreshed_from_there(tmp_path):
    """One box, one install: it is current from the clone it came from, not "not installed"."""
    box = Box(tmp_path)
    own, dep, updater, run = _registered_elsewhere(tmp_path, box, {
        "agents": "git@github.com:dimagi-internal/chrome-sales.git",
        "deps": "https://github.com/Dimagi-Internal/chrome-sales"})

    rep = _prep(tmp_path, run).prepare("ace")

    refreshed = [c[0][3:] for c in box.ran(["python3", str(updater), "--refresh"])]
    assert ["chrome-sales", "--clone", str(own)] in refreshed
    assert not any(str(dep) in r for r in refreshed)
    assert any(str(own) in c[0] and "pull" in c[0] for c in box.ran(["git"])), "pulled first"
    assert rep.plugins == "2 ok", rep.notes


def test_a_different_repo_under_the_same_marketplace_name_is_not_taken_for_it(tmp_path):
    box = Box(tmp_path)
    own, dep, updater, run = _registered_elsewhere(tmp_path, box, {
        "agents": "https://github.com/someone/chrome-sales.git",
        "deps": "https://github.com/dimagi-internal/chrome-sales.git"})
    _prep(tmp_path, run).prepare("ace")
    refreshed = [c[0][3:] for c in box.ran(["python3", str(updater), "--refresh"])]
    assert ["chrome-sales", "--clone", str(dep)] in refreshed      # which refuses, and says so
    assert not any(str(own) in r for r in refreshed)


def test_a_marketplace_claude_code_cloned_itself_is_updated_by_claude(tmp_path):
    box = Box(tmp_path)
    same = "https://github.com/dimagi-internal/chrome-sales.git"
    _, _, updater, run = _registered_elsewhere(tmp_path, box, {"agents": same, "deps": same}, "github")
    rep = _prep(tmp_path, run).prepare("ace")
    ran = [c[0] for c in box.calls]
    assert ["claude", "plugin", "marketplace", "update", "chrome-sales"] in ran
    assert ["claude", "plugin", "update", "chrome-sales@chrome-sales"] in ran
    assert rep.plugins == "2 ok", rep.notes


def test_an_updater_without_refresh_is_never_run(tmp_path):
    """An older canopy updater ignores `--refresh` and runs a whole-fleet update instead."""
    _repo(tmp_path / "agents")
    updater = _canopy_updater(tmp_path / "home")
    updater.write_text("def main(): ...\n")
    box = Box(tmp_path)
    box.markets.add("ace")
    box.plugins.add("ace@ace")
    rep = _prep(tmp_path, box).prepare("ace")
    assert not box.ran(["python3"]) and rep.plugins == "1 ok"


def test_a_failed_refresh_fails_the_plugins_step_with_the_updaters_reason(tmp_path):
    _repo(tmp_path / "agents")
    _canopy_updater(tmp_path / "home")
    box = Box(tmp_path)
    box.markets.add("ace")
    box.plugins.add("ace@ace")
    real = box.__call__

    def run(argv, **kw):
        if argv[:1] == ["python3"]:
            return SimpleNamespace(returncode=1, stdout="ace error: sync: copy failed", stderr="")
        return real(argv, **kw)

    rep = _prep(tmp_path, run).prepare("ace")
    assert any("refresh ace: ace error: sync: copy failed" in n for n in rep.notes), rep.notes



def test_a_plugin_whose_marketplace_points_at_another_repo_is_updated_by_claude(tmp_path):
    """nova's marketplace.json now names a url source: the clone holds no plugin to copy, so the
    updater cannot refresh it; `claude plugin update` fetches it from that repo."""
    _repo(tmp_path / "agents", required=[{"name": "nova", "marketplace": "dimagi-internal/nova",
                                         "marketplace_name": "nova-marketplace"}])
    dep = tmp_path / "deps" / "nova"
    (dep / ".git").mkdir(parents=True)
    (dep / ".claude-plugin").mkdir()
    (dep / ".claude-plugin" / "marketplace.json").write_text(json.dumps(
        {"name": "nova-marketplace", "plugins": [{"name": "nova", "source": {
            "source": "url", "url": "https://github.com/voidcraft-labs/nova-plugin.git"}}]}))
    updater = _canopy_updater(tmp_path / "home")
    box = Box(tmp_path)
    box.markets |= {"ace", "nova-marketplace"}
    box.plugins |= {"ace@ace", "nova@nova-marketplace"}

    rep = _prep(tmp_path, box).prepare("ace")

    refreshed = [c[0][3] for c in box.ran(["python3", str(updater), "--refresh"])]
    assert refreshed == ["ace"], "the updater is never asked to copy a remote-source plugin"
    assert ["claude", "plugin", "update", "nova@nova-marketplace"] in [c[0] for c in box.calls]
    assert rep.plugins == "2 ok", rep.notes


def test_a_crashed_refresh_reports_the_exception_not_the_traceback_header(tmp_path):
    _repo(tmp_path / "agents")
    _canopy_updater(tmp_path / "home")
    box = Box(tmp_path)
    box.markets.add("ace")
    box.plugins.add("ace@ace")
    real = box.__call__

    def run(argv, **kw):
        if argv[:1] == ["python3"]:
            return SimpleNamespace(returncode=1, stdout="", stderr=(
                "Traceback (most recent call last):\n  File \"x.py\", line 1, in <module>\n"
                "TypeError: unsupported operand type(s) for /: 'PosixPath' and 'dict'\n"))
        return real(argv, **kw)

    rep = _prep(tmp_path, run).prepare("ace")
    assert any("refresh ace: TypeError: unsupported operand" in n for n in rep.notes), rep.notes

def test_an_agent_repo_without_a_marketplace_file_is_given_one_and_installed(tmp_path):
    """Several agents' repos carry only plugin.json: their plugin was never installed."""
    repo = _repo(tmp_path / "agents")
    (repo / ".claude-plugin" / "marketplace.json").unlink()
    rep = _prep(tmp_path, Box(tmp_path)).prepare("ace")
    assert rep.plugins == "1 ok", rep.notes
    market = json.loads((repo / ".claude-plugin" / "marketplace.json").read_text())
    assert market["name"] == "ace" and market["plugins"] == [{"name": "ace", "source": "./"}]


def test_an_agent_repo_with_no_plugin_at_all_fails_the_plugins_step(tmp_path):
    repo = _repo(tmp_path / "agents")
    (repo / ".claude-plugin" / "marketplace.json").unlink()
    (repo / ".claude-plugin" / "plugin.json").unlink()
    rep = _prep(tmp_path, Box(tmp_path)).prepare("ace")
    assert not rep.ok and any("no plugin to install" in n for n in rep.notes), rep.notes


def test_the_added_marketplace_file_leaves_the_clone_clean_and_gives_way_to_the_repos_own(tmp_path):
    from orchestrator.agent_prepare import add_marketplace_manifest

    def git(where, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", str(where), *args],
                              check=True, capture_output=True, text=True).stdout
    origin, clone = tmp_path / "origin", tmp_path / "clone"
    (origin / ".claude-plugin").mkdir(parents=True)
    (origin / ".claude-plugin" / "plugin.json").write_text('{"name": "sift"}')
    git(origin, "init", "-q")
    git(origin, "add", "-A")
    git(origin, "commit", "-qm", "one")
    git(tmp_path, "clone", "-q", str(origin), str(clone))
    assert add_marketplace_manifest(clone) == ""
    assert git(clone, "status", "--porcelain") == ""
    (origin / ".claude-plugin" / "marketplace.json").write_text('{"name": "its-own"}')
    git(origin, "add", "-A")
    git(origin, "commit", "-qm", "two")
    git(clone, "pull", "-q", "--ff-only")
    assert "its-own" in (clone / ".claude-plugin" / "marketplace.json").read_text()


def test_the_mailbox_is_the_instances_and_a_token_for_another_is_refused(tmp_path):
    _repo(tmp_path / "agents")
    box = Box(tmp_path)
    rep = _prep(tmp_path, box, creds=_creds(
        web_gog_token=_token(email="someone-else@dimagi-ai.com"))).prepare("ace")
    assert any("NOT importing" in n for n in rep.notes)
    assert not box.ran(["gog", "auth", "tokens", "import"])


def test_a_canopy_web_client_token_gets_its_client_from_the_canopy_vault(tmp_path):
    _repo(tmp_path / "agents")
    box = Box(tmp_path)
    creds = _creds(web_gog_token=_token(client="canopy-web", created="2026-10-01T00:00:00Z"),
                   values={"gog-oauth-client-web": "{}"})
    rep = _prep(tmp_path, box, creds=creds).prepare("ace")
    assert rep.gog_client == "canopy-web" and rep.token.startswith("canopy-web canopy-web")
    # turns declare `canopy`; a canopy-web token serves them (one app, two sign-in routes)
    assert (rep.turn_client, rep.turn_ready) == ("canopy-web", True)
    assert rep.client_creds_ok


def test_readiness_is_tri_state_and_did_not_check_is_never_broken(tmp_path):
    _repo(tmp_path / "agents")
    rep = _prep(tmp_path, Box(tmp_path), creds=_creds(web_gog_token=None)).prepare(
        "ace", credentials_only=True)
    payload = rep.payload("cloud-test")
    assert payload["turn_ready"] is None and payload["env_ok"] is None
    assert payload["mailbox_ok"] is False


def test_unreachable_canopy_web_is_not_unregistered(tmp_path):
    creds = RunnerCredentials(error="could not reach canopy-web for ace's credentials: timeout")
    rep = _prep(tmp_path, Box(tmp_path), creds=creds).prepare("ace", credentials_only=True)
    assert any("could not reach canopy-web" in n for n in rep.notes)
    assert not any("PUT /api/agents" in n for n in rep.notes)


def test_credentials_only_never_clones_or_reprovisions_a_live_agent(tmp_path):
    _repo(tmp_path / "agents", setup=True)
    box = Box(tmp_path)
    _prep(tmp_path, box).prepare("ace", credentials_only=True)
    assert not box.ran(["git"]) and not box.ran(["claude"]) and not box.ran(["bash"])


def test_env_only_writes_the_env_from_the_resolved_values(tmp_path):
    """The claim-time refresh writes ~/.<slug>/.env from the values canopy-web resolved for
    this runner, 0600."""
    _repo(tmp_path / "agents")
    box = Box(tmp_path)
    rep = _prep(tmp_path, box).prepare("ace", env_only=True)
    assert rep.env_ok is True and rep.env == "OK (1 vars from canopy-web)"
    env = tmp_path / "home" / ".ace" / ".env"
    assert "CANOPY_WEB_PAT=x" in env.read_text() and oct(env.stat().st_mode)[-3:] == "600"
    assert not box.calls


def test_the_provisioner_runs_the_agents_setup(tmp_path):
    _repo(tmp_path / "agents", setup=True)
    box = Box(tmp_path)
    _prep(tmp_path, box).prepare("ace")
    (setup,) = box.ran(["bash"])
    assert setup[0][-1] == "--skip-doctor"


def test_the_provisioner_is_handed_the_env_this_pass_filled(tmp_path):
    """bin/<slug>-setup must not re-resolve what prepare already did: re-resolving goes
    through `canopy agent env`, which needs a person's token a runner never has
    (setup would fail every pass at exactly that step)."""
    _repo(tmp_path / "agents", setup=True)
    box = Box(tmp_path)
    rep = _prep(tmp_path, box).prepare("ace")
    assert rep.env_ok is True
    ((argv, env),) = [e for e in box.envs if e[0][0] == "bash"]
    assert env["AGENT_SLUG"] == "ace"
    assert env["AGENT_ENV_FILE"] == str(tmp_path / "home" / ".ace" / ".env")
    assert "CANOPY_WEB_PAT=x" in Path(env["AGENT_ENV_FILE"]).read_text()
    assert env["CLAUDE_PLUGIN_DATA"].endswith("plugins/data/ace-ace")


def test_a_failed_env_step_hands_the_provisioner_no_env_file(tmp_path):
    _repo(tmp_path / "agents", setup=True)
    box = Box(tmp_path)
    # Unwritable home: the env step fails, so there is no freshly filled env to hand over.
    blocker = tmp_path / "home" / ".ace"
    blocker.parent.mkdir(parents=True, exist_ok=True)
    blocker.write_text("not a directory")
    rep = _prep(tmp_path, box).prepare("ace")
    assert rep.env_ok is False
    ((argv, env),) = [e for e in box.envs if e[0][0] == "bash"]
    assert "AGENT_ENV_FILE" not in env


def test_a_failed_provisioner_reports_its_fail_line_not_its_info_banner(tmp_path):
    _repo(tmp_path / "agents", setup=True)
    box = Box(tmp_path)
    box.setup_result = SimpleNamespace(returncode=1, stderr="", stdout=(
        "INFO plugin_root=/home/ubuntu/.claude/plugins/cache/ace/ace/0.13.2041 (source=x)\n"
        "PASS plugin: installed\n"
        "FAIL instance: canopy could not resolve this install's ACE instance and vault. "
        "canopy said:\n"
        "Error: not signed in to canopy-web — run /canopy:canopy-web-pat-mint, then re-run.\n"
        "  fix: several instances → re-run /ace:setup --agent <instance>\n"))
    rep = _prep(tmp_path, box).prepare("ace")
    (note,) = [n for n in rep.notes if n.startswith("provisioner:")]
    assert "INFO plugin_root" not in note
    assert "FAIL instance: canopy could not resolve" in note
    assert "not signed in to canopy-web" in note


def test_setup_failure_falls_back_to_the_last_line():
    assert ap._setup_failure("INFO a\nsomething broke\n", "") == "something broke"
    assert ap._setup_failure("", "") == "(no output)"
    assert ap._setup_failure("INFO a\n", "fatal: repository not found\n") == \
        "fatal: repository not found"


def test_turn_readiness_names_a_real_mismatch(tmp_path):
    repo = _repo(tmp_path / "agents", gog_client="canopy")
    tok = SimpleNamespace(client="ace-legacy")
    assert turn_readiness(repo, tok, True) == ("canopy", False)
    assert turn_readiness(repo, None, False) == ("canopy", None)


def test_the_repo_is_canopy_webs_record_never_a_naming_convention(tmp_path):
    box = Box(tmp_path)
    _prep(tmp_path, box, creds=_creds(repo_url="https://github.com/other-org/ace-fork")).prepare("ace")
    (clone,) = [c for c in box.ran(["git"]) if "clone" in c[0]]
    assert "https://github.com/other-org/ace-fork.git" in clone[0]
    rep = _prep(tmp_path / "x", Box(tmp_path / "x"), creds=_creds(repo_url="")).prepare("ace")
    assert any("records no repository" in n for n in rep.notes) and not rep.ok


def test_runner_credentials_read_the_repo_from_runtime():
    calls = []

    def transport(method, url, headers, data):
        calls.append(url)
        if url.endswith("/runtime"):
            return 200, '{"repo_url": "https://github.com/o/r"}'
        return 200, '{"mailbox": "a@b"}'

    c = ap.fetch_runner_credentials("ace", base_url="https://c.test", token="t",
                                    transport=transport)
    assert (c.repo_url, c.mailbox) == ("https://github.com/o/r", "a@b")


def test_runner_credentials_say_they_are_a_box_refresh():
    """The runner-update timer refreshes outside any turn; without the
    purpose header canopy-web emailed the owner 'read outside a turn' every hour."""
    seen = []

    def transport(method, url, headers, data):
        if "/credentials/resolve" in url:
            seen.append(dict(headers))
        return 200, '{"values": {}}'

    ap.fetch_runner_credentials("ace", base_url="https://c.test", token="t", transport=transport)
    assert seen and seen[0]["X-Canopy-Read-Purpose"] == "runner-refresh"


def test_a_verification_run_labels_its_reads_as_a_check():
    """A person's (or agent's) `prepare --check WHY` is not the box's refresh: it says so,
    and canopy-web alerts on it worded as that check (never silently)."""
    seen = []

    def transport(method, url, headers, data):
        if "/credentials/resolve" in url:
            seen.append(dict(headers))
        return 200, '{"values": {}}'

    purpose = ap.verification_purpose("vault laptop check")
    ap.fetch_runner_credentials("ace", base_url="https://c.test", token="t", transport=transport,
                                purpose=purpose)
    got = seen[0]["X-Canopy-Read-Purpose"]
    assert got.startswith("check: vault laptop check (by ") and got.endswith(")")


def test_prepare_purpose_from_the_cli(monkeypatch):
    from orchestrator import agent_cli

    assert agent_cli._prepare_purpose("why").startswith("check: why (by ")
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert agent_cli._prepare_purpose(None) == ""                 # the box's own refresh
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.delenv("CANOPY_TURN_ID", raising=False)
    assert agent_cli._prepare_purpose(None).startswith("check: interactive run (by ")


# ── the credentials-only pass asks for only what it uses ──────

def _recording(secret_refs):
    resolves = []

    def transport(method, url, headers, data):
        if url.endswith("/runtime"):
            return 200, json.dumps({"repo_url": "u", "secret_refs": secret_refs})
        if "/credentials/resolve" in url:
            resolves.append(url)
            # A scoped answer: the extras ride beside `values`, never inside it.
            return 200, '{"values": {"gog-token": "{}"}}'
        return 200, "{}"
    return transport, resolves


REFRESH_URL = ("resolve?refs=gog-token,gog-oauth-client,gog-oauth-client-web")


def test_the_refresh_asks_only_for_the_gog_token_and_its_clients():
    """Not the agent's PAT, Salesforce, GitHub token or anything else: the timer pass
    writes no env, so every other secret it read went on the wire every 30 minutes. The
    OAuth clients ride with the token: a box that never fully prepared the agent has no
    client on disk, and without them it can never import the token."""
    transport, resolves = _recording(["CANOPY_WEB_PAT", "gog-token", "salesforce"])
    c = ap.fetch_runner_credentials("hal", base_url="https://c.test", token="t",
                                    transport=transport, minimal=True)
    assert resolves == ["https://c.test/api/agents/hal/credentials/" + REFRESH_URL], \
        "exactly one scoped read, never the unscoped fallback"
    assert (c.web_gog_token, c.values) == ("{}", {"gog-token": "{}"})


def test_a_refresh_does_not_depend_on_what_the_agent_declares():
    """A read is not gated by a declared list: the refresh names `gog-token` for every
    agent and gets it back when one is stored (an agent whose token was minted on a runner
    never declared it)."""
    transport, resolves = _recording([])
    c = ap.fetch_runner_credentials("eva", base_url="https://c.test", token="t",
                                    transport=transport, minimal=True)
    assert resolves == ["https://c.test/api/agents/eva/credentials/" + REFRESH_URL]
    assert c.web_gog_token == "{}"


def test_a_full_prepare_still_resolves_everything():
    transport, resolves = _recording(["CANOPY_WEB_PAT", "gog-token"])
    ap.fetch_runner_credentials("hal", base_url="https://c.test", token="t", transport=transport)
    assert resolves == ["https://c.test/api/agents/hal/credentials/resolve"]


def test_prepare_scopes_only_the_credentials_only_pass(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(ap, "fetch_runner_credentials",
                        lambda s, **kw: seen.append(kw["minimal"]) or ap.RunnerCredentials(
                            error="stop here"))
    for kwargs, want in (({"credentials_only": True}, True), ({"env_only": True}, False),
                         ({}, False)):
        p = ap.RunnerPreparer(base_url="https://c.test", token="t",
                              agent_root=tmp_path / "agents", home=tmp_path / "home",
                              dry_run=True)
        p.prepare("hal", report=False, **kwargs)
        assert seen[-1] is want, kwargs


# ── the agent's env comes from the Canopy vault ───────────────────────────────

def test_an_agents_env_comes_from_the_values_canopy_web_resolved(tmp_path):
    """The env is the values canopy-web resolved for this runner, written 0600."""
    _repo(tmp_path / "agents")
    box = Box(tmp_path)
    creds = _creds(values={"CANOPY_WEB_PAT": "cpat_FROM_WEB", "gog-token": "{\n}"})
    rep = _prep(tmp_path, box, creds=creds).prepare("ace", env_only=True)
    assert rep.env_ok is True and rep.env == "OK (1 vars from canopy-web)"
    env = (tmp_path / "home" / ".ace" / ".env")
    assert "CANOPY_WEB_PAT=cpat_FROM_WEB" in env.read_text() and "gog-token" not in env.read_text()
    assert oct(env.stat().st_mode)[-3:] == "600"
    assert not box.calls


def test_the_full_env_step_takes_the_same_path(tmp_path):
    repo = _repo(tmp_path / "agents")
    box = Box(tmp_path)
    p = _prep(tmp_path, box, creds=_creds(values={"CANOPY_WEB_PAT": "x"}))
    rep = ap.RunnerReport(slug="ace")
    p._env("ace", repo, rep)
    assert rep.env_ok is True and not box.calls


def test_runner_credentials_carry_the_values_and_tolerate_old_server_fields():
    """An older canopy-web still sends op_vault / op_sa_token: they are ignored, never
    required, and never appear on the credentials."""
    def transport(method, url, headers, data):
        if url.endswith("/runtime"):
            return 200, "{}"
        return 200, '{"values": {"A": "1"}, "op_vault": "V", "op_sa_token": "k"}'

    c = ap.fetch_runner_credentials("ace", base_url="https://c.test", token="t",
                                    transport=transport)
    assert c.values == {"A": "1"} and c.extras == {}
    assert not hasattr(c, "key") and not hasattr(c, "vault")


def test_runner_credentials_work_against_a_server_without_the_old_fields():
    def transport(method, url, headers, data):
        return 200, '{"values": {"A": "1"}}' if "resolve" in url else "{}"

    c = ap.fetch_runner_credentials("ace", base_url="https://c.test", token="t",
                                    transport=transport)
    assert c.values == {"A": "1"} and c.error == ""


def test_a_canopy_hosted_mailbox_needs_no_gmail_token_and_is_ready(tmp_path):
    # An address on the workspace's own mail domain: canopy-web receives and sends it, so a
    # missing gog token is not a broken mailbox (it used to fail "no gog token" forever).
    _repo(tmp_path / "agents")
    creds = _creds(mailbox="scout@marshellis.com", mailbox_backend="ses")
    rep = _prep(tmp_path, Box(tmp_path), creds=creds).prepare("ace", credentials_only=True)
    assert rep.ok, rep.notes
    assert rep.gmail == "canopy-hosted" and rep.mailbox_ok and rep.turn_ready is True
    assert any("canopy-hosted email" in n for n in rep.notes)


def test_a_hosted_mailbox_stages_an_optional_google_sign_in_for_drive(tmp_path):
    _repo(tmp_path / "agents")
    box = Box(tmp_path)
    rep = _prep(tmp_path, box, creds=_creds(mailbox_backend="ses")).prepare("ace", credentials_only=True)
    assert rep.ok and rep.gmail == "canopy-hosted" and rep.gog_client == "canopy"
    assert any("Drive" in n for n in rep.notes)


# ── an agent's Google account is not always its mailbox ─────────────────────────────────

def test_an_ses_primary_agent_stages_its_separate_google_account_token(tmp_path):
    """An SES-primary agent (ace@dimagi.ai, canopy-hosted) does Drive/Docs as a separate
    Google account. canopy-web names it (`google_account`), and the token for THAT
    account is the one to stage — not refused as "another mailbox"."""
    _repo(tmp_path / "agents")
    box = Box(tmp_path)
    creds = _creds(mailbox="ace@dimagi.ai", mailbox_backend="ses",
                   google_account="ace@dimagi-ai.com")
    rep = _prep(tmp_path, box, creds=creds).prepare("ace", credentials_only=True)
    assert rep.ok and rep.gog_client == "canopy", rep.notes
    assert not any("NOT importing" in n for n in rep.notes)
    assert any("Google sign-in staged" in n for n in rep.notes)


def test_without_google_account_the_token_is_still_compared_to_the_mailbox(tmp_path):
    """An older canopy-web sends no `google_account`: the mailbox stays the comparison,
    so a token for any other address is still refused."""
    _repo(tmp_path / "agents")
    box = Box(tmp_path)
    prep = _prep(tmp_path, box, creds=_creds(
        mailbox="ace@dimagi.ai", mailbox_backend="ses",
        web_gog_token=_token(email="ace@dimagi-ai.com")))
    assert prep.expected_mailbox("ace", tmp_path) == "ace@dimagi.ai"
    rep = prep.prepare("ace", credentials_only=True)
    assert not box.ran(["gog", "auth", "tokens", "import"])
    assert any("not staged" in n for n in rep.notes)


def test_runner_credentials_carry_google_account_when_canopy_web_sends_it():
    def transport(method, url, headers, data):
        if url.endswith("/runtime"):
            return 200, "{}"
        return 200, json.dumps({"mailbox": "ace@dimagi.ai", "mailbox_backend": "ses",
                                "google_account": "ace@dimagi-ai.com"})

    c = ap.fetch_runner_credentials("ace", base_url="https://c.test", token="t",
                                    transport=transport)
    assert (c.mailbox, c.google_account) == ("ace@dimagi.ai", "ace@dimagi-ai.com")


def test_the_client_file_comes_from_the_workspace_vault():
    """A shared OAuth client a workspace vault holds arrives in the box's own resolve
    (merged under the agent's values); the box writes it from there — the only source."""
    from orchestrator.agent_prepare import RunnerCredentials, RunnerPreparer

    p = RunnerPreparer.__new__(RunnerPreparer)
    p._creds = {"ace": RunnerCredentials(values={"gog-oauth-client-web": '{"installed": {}}'})}
    p.creds = lambda slug: p._creds[slug]
    assert p.client_from_vault("ace", "canopy-web") == '{"installed": {}}'
    assert p.client_from_vault("ace", "canopy") is None
    assert p.client_from_vault("ace", "someone-elses-client") is None


def test_a_missing_client_says_why_the_box_could_not_read_it():
    """The box's own refusal, or the vault it could not open, is the report — never a
    generic "needs a key to the Shared vault", which sends an owner to grant a key the
    box may already hold."""
    from orchestrator.agent_prepare import RunnerCredentials, RunnerPreparer

    p = RunnerPreparer.__new__(RunnerPreparer)
    p._creds = {
        "fizzy": RunnerCredentials(error="403: cloud-ec2-live does not run fizzy"),
        "otto": RunnerCredentials(values={}, extras={"vault_layers": [
            {"vault": "Shared", "opened": False, "fix": "ask a key holder to grant it"}]}),
        "ace": RunnerCredentials(values={}, extras={"vault_layers": [
            {"vault": "Shared", "opened": True, "names": ["gog-oauth-client"]}]}),
    }
    p.creds = lambda slug: p._creds[slug]
    assert "cloud-ec2-live does not run fizzy" in p.client_vault_why("fizzy", "canopy-web")
    assert "Shared vault (ask a key holder to grant it)" in p.client_vault_why("otto", "canopy-web")
    assert "opened (Shared) hold no 'gog-oauth-client-web'" in p.client_vault_why("ace", "canopy-web")


def test_with_no_token_from_resolve_git_uses_the_turns_gh_token(tmp_path, monkeypatch):
    """canopy-web stopped returning the agent's GitHub token from credentials/resolve;
    a runner preparing an agent in a turn hands over that turn's token, which only git
    gets (it leaves the environment, so no other child inherits it)."""
    monkeypatch.setenv(ap.TURN_GITHUB_TOKEN_ENV, "ghp_TURN")
    box = Box(tmp_path)
    _prep(tmp_path, box, creds=_creds(github_token="")).prepare("ace", credentials_only=False)
    git = box.ran(["git"])
    assert git and all(c[2] == "ghp_TURN" for c in git)
    assert all(c[2] is None for c in box.calls if c[0][0] != "git")
    assert ap.TURN_GITHUB_TOKEN_ENV not in os.environ


def test_a_repo_record_that_is_not_a_github_repo_is_never_handed_to_git(tmp_path):
    for bad in ("ext::sh -c touch% /tmp/pwned", "--upload-pack=touch /tmp/pwned",
                "file:///etc", "https://evil.example/o/r"):
        box = Box(tmp_path / "b")
        rep = _prep(tmp_path / "b", box, creds=_creds(repo_url=bad)).prepare("ace")
        assert not [c for c in box.ran(["git"]) if "clone" in c[0]], bad
        assert not rep.ok and any("not a GitHub repo" in n for n in rep.notes), bad


def test_the_clone_ends_option_parsing_before_the_url(tmp_path):
    box = Box(tmp_path)
    _prep(tmp_path, box, creds=_creds(repo_url="dimagi-internal/ace")).prepare("ace")
    (clone,) = [c for c in box.ran(["git"]) if "clone" in c[0]]
    argv = clone[0]
    assert argv[argv.index("--") + 1] == "https://github.com/dimagi-internal/ace.git"


# ── stored agents: step 1 materializes instead of cloning ────────────────────────────────

def _stored_prep(tmp, box, materialize, **over):
    p = _prep(tmp, box, creds=_creds(repo_url="", definition={"source": "stored", "revision": 3,
                                                              "root_sha256": "ab" * 32}, **over))
    p._materialize = materialize
    return p


def test_a_stored_agent_is_materialized_not_cloned(tmp_path):
    seen = []

    def materialize(slug, dest):
        seen.append((slug, dest))
        _repo(tmp_path / "agents")              # what materialize leaves: a git dir
        return {"slug": slug, "revision": 3, "root_sha256": "ab" * 32, "commit": "c0ffee12" * 5,
                "changed": True}

    box = Box(tmp_path)
    rep = _stored_prep(tmp_path, box, materialize).prepare("ace")
    assert seen == [("ace", tmp_path / "agents" / "ace")]
    assert not [c for c in box.ran(["git"]) if "clone" in c[0] or "pull" in c[0]]
    assert any("definition revision 3 (c0ffee12, changed)" in n for n in rep.notes)
    assert "ace@ace" in box.plugins                   # later steps unchanged
    assert not any("records no repository" in n for n in rep.notes)


def test_a_stored_agent_whose_materialize_fails_keeps_its_dir(tmp_path):
    _repo(tmp_path / "agents")

    def boom(slug, dest):
        raise RuntimeError("GET /definition/archive -> 503: down")

    rep = _stored_prep(tmp_path, Box(tmp_path), boom).prepare("ace")
    assert any(n.startswith("repo not updated: GET /definition/archive -> 503") for n in rep.notes)
    assert rep.env_ok is True


def test_a_stored_agent_with_no_dir_and_no_archive_fails(tmp_path):
    def boom(slug, dest):
        raise RuntimeError("root mismatch")

    rep = _stored_prep(tmp_path, Box(tmp_path), boom).prepare("ace")
    assert not rep.ok and any("could not materialize ace's definition: root mismatch" in n
                              for n in rep.notes)


def test_a_stored_agent_is_fetched_from_the_resolve_payloads_git_url(tmp_path, monkeypatch):
    from orchestrator import agent_materialize as am
    seen = {}

    def materialize(slug, dest, **kw):
        seen.update(kw, slug=slug)
        _repo(tmp_path / "agents")
        return {"slug": slug, "revision": 3, "root_sha256": "ab" * 32, "commit": "c0ffee12" * 5,
                "changed": False}

    monkeypatch.setattr(am, "materialize", materialize)
    url = "https://canopy.test/git/connect/ace.git"
    p = _prep(tmp_path, Box(tmp_path), creds=_creds(
        repo_url="", definition={"source": "stored", "revision": 3, "git_url": url}))
    p.prepare("ace")
    assert seen["git_url"] == url and seen["runner"] is True and seen["token"] == "runner-pat"


def test_an_exported_agents_stored_dir_is_repointed_at_github_then_pulled(tmp_path):
    """Stored → exported (source=repo, repo_url=GitHub): the dir's canopy origin moves to the
    GitHub repo and the ordinary pull runs; nothing is re-cloned, .env stays."""
    import subprocess as sp
    dest = tmp_path / "agents" / "ace"
    sp.run(["git", "init", "-q", str(dest)], check=True)
    sp.run(["git", "-C", str(dest), "remote", "add", "origin",
            "https://canopy.test/git/connect/ace.git"], check=True)
    sp.run(["git", "-C", str(dest), "config", "canopy.slug", "ace"], check=True)
    (dest / ".env").write_text("KEEP=1")
    _repo(tmp_path / "agents")
    box = Box(tmp_path)
    rep = _prep(tmp_path, box, creds=_creds(
        repo_url="https://github.com/dimagi-internal/ace",
        definition={"source": "repo"})).prepare("ace")
    origin = sp.run(["git", "-C", str(dest), "remote", "get-url", "origin"], capture_output=True,
                    text=True).stdout.strip()
    assert origin == "https://github.com/dimagi-internal/ace.git"
    assert any("moved from canopy-web" in n for n in rep.notes)
    assert [c for c in box.ran(["git"]) if "pull" in c[0]]
    assert not [c for c in box.ran(["git"]) if "clone" in c[0]]
    assert (dest / ".env").read_text() == "KEEP=1"


def test_runner_credentials_carry_the_definition_block():
    def transport(method, url, headers, data):
        if url.endswith("/runtime"):
            return 200, '{"repo_url": ""}'
        return 200, ('{"mailbox": "a@b", "definition": {"source": "stored", "revision": 2, '
                     '"root_sha256": "ff"}}')

    c = ap.fetch_runner_credentials("ace", base_url="https://c.test", token="t",
                                    transport=transport)
    assert c.definition == {"source": "stored", "revision": 2, "root_sha256": "ff"}
    assert c.repo_url == ""


def test_a_failed_clone_reports_gits_reason_not_its_progress_line():
    out = ("Cloning into '/home/x/agents/fizzy'...\n"
           "remote: Repository not found.\n"
           "fatal: repository 'https://github.com/o/fizzy.git/' not found\n")
    assert ap.git_error(out) == "fatal: repository 'https://github.com/o/fizzy.git/' not found"
    assert ap.git_error("Cloning into 'x'...\nsomething odd\n") == "something odd"
    assert ap.git_error("") == "(no output)"


def _upstream(tmp_path):
    def git(*a, cwd=None):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@x.com", *a], cwd=cwd, check=True,
                              capture_output=True, text=True).stdout
    up = tmp_path / "up"
    git("init", "-q", "-b", "main", str(up))
    for n in ("one", "two", "three"):
        (up / "f").write_text(n)
        git("add", "f", cwd=up)
        git("commit", "-qm", n, cwd=up)
    return git, up


def test_an_agents_clone_has_its_history_so_an_older_version_can_be_read(tmp_path):
    git, up = _upstream(tmp_path)
    prep = _prep(tmp_path, subprocess.run)
    dest = tmp_path / "clone"
    assert prep.clone_or_pull(f"file://{up}", dest, "") == ""
    assert git("show", "HEAD~2:f", cwd=dest) == "one"


def test_a_clone_made_without_its_history_gets_it_at_the_next_prepare(tmp_path):
    git, up = _upstream(tmp_path)
    dest = tmp_path / "clone"
    git("clone", "-q", "--depth", "1", f"file://{up}", str(dest))
    prep = _prep(tmp_path, subprocess.run)
    assert prep.clone_or_pull(f"file://{up}", dest, "") == ""
    assert git("show", "HEAD~2:f", cwd=dest) == "one"
    up.rename(tmp_path / "gone")                       # nothing more is fetched once it is whole
    prep._deepen(dest, "")
    assert git("rev-parse", "--is-shallow-repository", cwd=dest).strip() == "false"


def test_a_clone_that_cannot_be_deepened_is_still_used(tmp_path):
    git, up = _upstream(tmp_path)
    dest = tmp_path / "clone"
    git("clone", "-q", "--depth", "1", f"file://{up}", str(dest))

    def run(argv, **kw):
        if "--unshallow" in argv:
            raise subprocess.TimeoutExpired(argv, 1)
        return subprocess.run(argv, **kw)
    assert _prep(tmp_path, run).clone_or_pull(f"file://{up}", dest, "") == ""
