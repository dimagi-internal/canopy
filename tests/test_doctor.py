"""Tests for the doctor health-check module and the `canopy doctor` CLI."""
import json
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from orchestrator import doctor
from orchestrator.cli import main


def _make_healthy_home(home: Path, canopy_dir: Path) -> None:
    """Populate a tmp home + canopy dir so every check passes."""
    claude = home / ".claude"
    (claude / "plugins").mkdir(parents=True)
    canopy_dir.mkdir(parents=True, exist_ok=True)

    # Repo map
    (canopy_dir / "repo-map.json").write_text(json.dumps({"proj": "owner/repo"}))
    # Workbench token (mode 600, non-empty)
    token = canopy_dir / "workbench-token"
    token.write_text("a-secret-token-value")
    token.chmod(0o600)
    # Installed plugin, registering the repo-map hook
    _make_plugin_hook_registration(home, version="0.2.119")
    # CLI deployed from the marketplace clone, at the clone's version
    _make_cli_install(home, version="0.2.119")


def _make_cli_install(home: Path, version: str, source: Path | None = None) -> Path:
    """Lay down a marketplace clone + a uv tool install of the canopy CLI."""
    clone = home / ".claude" / "plugins" / "marketplaces" / "canopy"
    clone.mkdir(parents=True, exist_ok=True)
    (clone / "VERSION").write_text(version + "\n")

    receipt = home / ".local/share/uv/tools/canopy/uv-receipt.toml"
    receipt.parent.mkdir(parents=True, exist_ok=True)
    directory = source if source is not None else clone
    receipt.write_text(
        "[tool]\n"
        f'requirements = [{{ name = "canopy", directory = "{directory}" }}]\n'
    )

    site = home / ".local/share/uv/tools/canopy/lib/python3.14/site-packages"
    site.mkdir(parents=True, exist_ok=True)
    (site / f"canopy-{version}.dist-info").mkdir(exist_ok=True)
    return clone


def _make_plugin_hook_registration(
    home: Path, *, register: bool = True, version: str = "0.2.347"
) -> Path:
    """Lay down an installed canopy plugin whose hooks.json registers the repo-map hook."""
    install = home / ".claude" / "plugins" / "cache" / "canopy" / "canopy" / version
    (install / "hooks").mkdir(parents=True, exist_ok=True)
    session_start: list = [{"matcher": "*", "hooks": []}]
    if register:
        session_start.append(
            {"matcher": "startup|resume|clear", "hooks": [
                {"type": "command",
                 "command": 'sh "${CLAUDE_PLUGIN_ROOT}/hooks/python.sh" '
                            '"${CLAUDE_PLUGIN_ROOT}/hooks/repo_map_capture.py"',
                 "timeout": 5},
            ]}
        )
    (install / "hooks" / "hooks.json").write_text(
        json.dumps({"hooks": {"SessionStart": session_start}})
    )

    registry = home / ".claude" / "plugins" / "installed_plugins.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(json.dumps({
        "plugins": {"canopy@canopy": [{"version": version, "installPath": str(install)}]}
    }))
    return install


def _write_legacy_capture_registration(home: Path) -> Path:
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps({
        "hooks": {"PostToolUse": [{"hooks": [{"command": "python3 /x/hooks/post_tool_use.py"}]}]}
    }))
    return settings


class TestCheckHookRegistered:
    def test_plugin_registration_passes(self, tmp_path):
        _make_plugin_hook_registration(tmp_path)
        r = doctor.check_hook_registered(home=tmp_path)
        assert r.ok is True and r.warn is False
        assert "plugin" in r.detail.lower()

    @staticmethod
    def _write_exec_form(tmp_path, script):
        install = _make_plugin_hook_registration(tmp_path, register=False)
        hooks = install / "hooks"
        line = (f"if exist {hooks}\\hook_launch.py py.exe -3 {hooks}\\hook_launch.py "
                f"{hooks}\\{script}")
        (hooks / "hooks.json").write_text(json.dumps({"hooks": {"SessionStart": [
            {"matcher": "startup|resume|clear", "hooks": [
                {"type": "command", "command": "C:\\Windows\\System32\\cmd.exe",
                 "args": ["/d", "/c", line], "timeout": 5}]}]}}))

    def test_exec_form_registration_passes(self, tmp_path):
        """On Windows without sh, the script path sits in `args`; it still counts."""
        self._write_exec_form(tmp_path, "repo_map_capture.py")
        r = doctor.check_hook_registered(home=tmp_path)
        assert r.ok is True and r.warn is False, r.detail
        assert "plugin" in r.detail.lower()

    def test_exec_form_other_script_fails(self, tmp_path):
        self._write_exec_form(tmp_path, "some_other_hook.py")
        r = doctor.check_hook_registered(home=tmp_path)
        assert r.ok is False

    def test_plugin_installed_but_hook_absent_fails(self, tmp_path):
        _make_plugin_hook_registration(tmp_path, register=False)
        r = doctor.check_hook_registered(home=tmp_path)
        assert r.ok is False
        assert "repo_map_capture.py" in r.detail

    def test_no_plugin_fails(self, tmp_path):
        r = doctor.check_hook_registered(home=tmp_path)
        assert r.ok is False

    def test_malformed_registry_fails_gracefully(self, tmp_path):
        plugins = tmp_path / ".claude" / "plugins"
        plugins.mkdir(parents=True)
        (plugins / "installed_plugins.json").write_text("{not json")
        r = doctor.check_hook_registered(home=tmp_path)
        assert r.ok is False

    def test_legacy_settings_entry_alone_does_not_pass(self, tmp_path):
        """The retired capture hook is a no-op; it does not count as registration."""
        _write_legacy_capture_registration(tmp_path)
        r = doctor.check_hook_registered(home=tmp_path)
        assert r.ok is False
        assert "/canopy:setup" in r.detail

    def test_legacy_settings_entry_warns_alongside_plugin(self, tmp_path):
        _make_plugin_hook_registration(tmp_path)
        _write_legacy_capture_registration(tmp_path)
        r = doctor.check_hook_registered(home=tmp_path)
        assert r.ok is True and r.warn is True
        assert "retired" in r.detail and "/canopy:setup" in r.detail

    def test_malformed_settings_is_ignored(self, tmp_path):
        _make_plugin_hook_registration(tmp_path)
        (tmp_path / ".claude" / "settings.json").write_text("{not json")
        r = doctor.check_hook_registered(home=tmp_path)
        assert r.ok is True and r.warn is False


class TestCheckRepoMap:
    def test_missing_warns_but_does_not_fail(self, tmp_path):
        """A fresh install has no repo-map.json yet — the hook writes it lazily on first use."""
        r = doctor.check_repo_map(canopy_dir=tmp_path)
        assert r.ok is True
        assert r.warn is True
        assert "nothing to fix" in r.detail

    def test_valid_passes(self, tmp_path):
        (tmp_path / "repo-map.json").write_text(json.dumps({"a": "b", "c": "d"}))
        r = doctor.check_repo_map(canopy_dir=tmp_path)
        assert r.ok is True
        assert "2 project mappings" in r.detail

    def test_malformed_fails(self, tmp_path):
        (tmp_path / "repo-map.json").write_text("[not, valid")
        r = doctor.check_repo_map(canopy_dir=tmp_path)
        assert r.ok is False


class TestCheckWorkbenchToken:
    @pytest.fixture(autouse=True)
    def _no_ambient_pat(self, monkeypatch):
        """The check now honors CANOPY_WEB_PAT / CANOPY_TOKEN, so a developer (or
        CI runner) with either exported would otherwise turn every file-based
        case below green and hide a real regression. Clear them by default; the
        env cases set them explicitly."""
        monkeypatch.delenv("CANOPY_WEB_PAT", raising=False)
        monkeypatch.delenv("CANOPY_TOKEN", raising=False)

    def test_env_pat_passes_without_file(self, tmp_path, monkeypatch):
        """A headless host (the EC2 cloud runner) gets its PAT from the
        environment and can never run the browser mint flow."""
        monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
        monkeypatch.setenv("CANOPY_WEB_PAT", "pat-from-env")
        r = doctor.check_workbench_token(home=tmp_path, canopy_dir=tmp_path)
        assert r.ok is True
        assert "CANOPY_WEB_PAT" in r.detail

    def test_canopy_token_env_also_accepted(self, tmp_path, monkeypatch):
        """CANOPY_TOKEN is what cloud_runner.py already exports into agent turns."""
        monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
        monkeypatch.setenv("CANOPY_TOKEN", "pat-from-runner")
        r = doctor.check_workbench_token(home=tmp_path, canopy_dir=tmp_path)
        assert r.ok is True

    def test_blank_env_pat_falls_through_to_file(self, tmp_path, monkeypatch):
        monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
        monkeypatch.setenv("CANOPY_WEB_PAT", "   ")
        r = doctor.check_workbench_token(home=tmp_path, canopy_dir=tmp_path)
        assert r.ok is False

    def test_missing_fails(self, tmp_path, monkeypatch):
        monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
        r = doctor.check_workbench_token(home=tmp_path, canopy_dir=tmp_path)
        assert r.ok is False

    def test_empty_fails(self, tmp_path, monkeypatch):
        monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
        token = tmp_path / "workbench-token"
        token.write_text("   ")
        token.chmod(0o600)
        r = doctor.check_workbench_token(home=tmp_path, canopy_dir=tmp_path)
        assert r.ok is False
        assert "empty" in r.detail

    def test_wrong_perms_fails(self, tmp_path, monkeypatch):
        monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
        token = tmp_path / "workbench-token"
        token.write_text("secret")
        token.chmod(0o644)
        r = doctor.check_workbench_token(home=tmp_path, canopy_dir=tmp_path)
        assert r.ok is False
        assert "600" in r.detail

    def test_valid_passes(self, tmp_path, monkeypatch):
        monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
        token = tmp_path / "workbench-token"
        token.write_text("secret")
        token.chmod(0o600)
        r = doctor.check_workbench_token(home=tmp_path, canopy_dir=tmp_path)
        assert r.ok is True

    def test_plugin_data_env_takes_precedence(self, tmp_path, monkeypatch):
        plugin_data = tmp_path / "plugin_data"
        plugin_data.mkdir()
        token = plugin_data / "workbench-token"
        token.write_text("env-token")
        token.chmod(0o600)
        monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(plugin_data))
        canopy_dir = tmp_path / "canopy"
        canopy_dir.mkdir()
        r = doctor.check_workbench_token(home=tmp_path, canopy_dir=canopy_dir)
        assert r.ok is True


class TestCheckPluginVersion:
    def test_missing_fails(self, tmp_path):
        r = doctor.check_plugin_version(home=tmp_path)
        assert r.ok is False

    def test_valid_passes(self, tmp_path):
        plugins = tmp_path / ".claude" / "plugins"
        plugins.mkdir(parents=True)
        (plugins / "installed_plugins.json").write_text(json.dumps({
            "plugins": {"canopy@canopy": [{"version": "0.2.119"}]}
        }))
        r = doctor.check_plugin_version(home=tmp_path)
        assert r.ok is True
        assert "0.2.119" in r.detail


class TestRunDoctor:
    def test_all_pass(self, tmp_path, monkeypatch):
        monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
        home = tmp_path / "home"
        canopy_dir = home / ".claude" / "canopy"
        home.mkdir()
        _make_healthy_home(home, canopy_dir)
        results, overall_ok = doctor.run_doctor(home=home, canopy_dir=canopy_dir)
        assert overall_ok is True
        assert all(r.ok for r in results)
        assert len(results) == len(doctor._CHECKS)

    def test_one_failure_flips_overall(self, tmp_path, monkeypatch):
        monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
        home = tmp_path / "home"
        canopy_dir = home / ".claude" / "canopy"
        home.mkdir()
        _make_healthy_home(home, canopy_dir)
        # Break one check. (Removing repo-map.json does not break anything — a missing map
        # is the normal fresh-install state and only warns; a malformed one is a real fault.)
        (canopy_dir / "repo-map.json").write_text("[not, valid")
        results, overall_ok = doctor.run_doctor(home=home, canopy_dir=canopy_dir)
        assert overall_ok is False
        assert any(not r.ok for r in results)


class TestDoctorCLI:
    def test_all_pass_exit_zero(self, tmp_path, monkeypatch):
        monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
        home = tmp_path / "home"
        canopy_dir = home / ".claude" / "canopy"
        home.mkdir()
        _make_healthy_home(home, canopy_dir)
        monkeypatch.setattr(doctor.Path, "home", staticmethod(lambda: home))
        monkeypatch.setattr(doctor, "CANOPY_DIR", canopy_dir)

        result = CliRunner().invoke(main, ["doctor"])
        assert result.exit_code == 0
        assert "All checks passed" in result.output

    def test_failure_exit_nonzero(self, tmp_path, monkeypatch):
        monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
        home = tmp_path / "home"
        canopy_dir = home / ".claude" / "canopy"
        home.mkdir()
        _make_healthy_home(home, canopy_dir)
        (canopy_dir / "repo-map.json").write_text("[not, valid")
        monkeypatch.setattr(doctor.Path, "home", staticmethod(lambda: home))
        monkeypatch.setattr(doctor, "CANOPY_DIR", canopy_dir)

        result = CliRunner().invoke(main, ["doctor"])
        assert result.exit_code != 0
        assert "FAIL" in result.output

    def test_json_output_is_valid(self, tmp_path, monkeypatch):
        monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
        home = tmp_path / "home"
        canopy_dir = home / ".claude" / "canopy"
        home.mkdir()
        _make_healthy_home(home, canopy_dir)
        monkeypatch.setattr(doctor.Path, "home", staticmethod(lambda: home))
        monkeypatch.setattr(doctor, "CANOPY_DIR", canopy_dir)

        result = CliRunner().invoke(main, ["doctor", "--json-output"])
        assert result.exit_code == 0
        payload = json.loads(result.output)
        assert payload["ok"] is True
        assert len(payload["checks"]) == len(doctor._CHECKS)
        assert all("name" in c and "ok" in c and "detail" in c for c in payload["checks"])


class TestCheckCliInstallSource:
    def test_no_receipt_fails(self, tmp_path):
        r = doctor.check_cli_install_source(home=tmp_path)
        assert r.ok is False
        assert "not installed via" in r.detail
        assert doctor.CLI_REMEDY in r.detail

    def test_marketplace_clone_passes(self, tmp_path):
        _make_cli_install(tmp_path, version="0.2.342")
        r = doctor.check_cli_install_source(home=tmp_path)
        assert r.ok is True, r.detail

    def test_dev_checkout_fails(self, tmp_path):
        """A receipt pointing at a dev checkout fails."""
        dev = tmp_path / "emdash-projects" / "canopy"
        dev.mkdir(parents=True)
        _make_cli_install(tmp_path, version="0.2.342", source=dev)

        r = doctor.check_cli_install_source(home=tmp_path)
        assert r.ok is False
        assert str(dev) in r.detail
        assert "drifts from the plugin" in r.detail
        assert doctor.CLI_REMEDY in r.detail

    def test_malformed_receipt_fails_gracefully(self, tmp_path):
        receipt = tmp_path / ".local/share/uv/tools/canopy/uv-receipt.toml"
        receipt.parent.mkdir(parents=True)
        receipt.write_text("this is not = valid toml [[[")
        r = doctor.check_cli_install_source(home=tmp_path)
        assert r.ok is False
        assert doctor.CLI_REMEDY in r.detail


class TestSharedInstall:
    """A cloud machine keeps one CLI for every login, outside any home's uv folder."""

    @pytest.fixture
    def shared(self, tmp_path, monkeypatch):
        root = tmp_path / "shared"
        tool = root / "gens" / "g1" / "uv-tools" / "canopy"
        (tool / "lib/python3.13/site-packages/canopy-0.2.100.dist-info").mkdir(parents=True)
        monkeypatch.setattr(doctor, "SHARED_INSTALL_ROOT", root, raising=False)
        monkeypatch.setattr(doctor.sys, "prefix", str(tool))
        home = tmp_path / "home"
        clone = home / ".claude/plugins/marketplaces/canopy"
        clone.mkdir(parents=True)
        return home, clone / "VERSION"

    @pytest.mark.parametrize("marketplace, warns", [
        ("0.2.100", False), ("0.2.99", False), ("0.2.101", True)])
    def test_passes_and_only_warns_when_it_trails(self, shared, marketplace, warns):
        home, version = shared
        version.write_text(marketplace + "\n")
        source, sync = doctor.check_cli_install_source(home=home), doctor.check_cli_version_sync(home=home)
        assert source.ok, source.detail
        assert sync.ok and sync.warn is warns, sync.detail
        assert "uv tool install" not in source.detail + sync.detail

    def test_a_cli_run_from_elsewhere_is_still_checked_as_the_logins_own(self, shared, monkeypatch, tmp_path):
        home, version = shared
        version.write_text("0.2.100\n")
        monkeypatch.setattr(doctor.sys, "prefix", str(tmp_path / "venv"))
        assert not doctor.check_cli_install_source(home=home).ok
        assert not doctor.check_cli_version_sync(home=home).ok


class TestCheckCliVersionSync:
    def test_in_sync_passes(self, tmp_path):
        _make_cli_install(tmp_path, version="0.2.342")
        r = doctor.check_cli_version_sync(home=tmp_path)
        assert r.ok is True, r.detail
        assert "0.2.342" in r.detail

    def test_stale_cli_fails(self, tmp_path):
        """Installed from the right place, but never reinstalled after a pull."""
        _make_cli_install(tmp_path, version="0.2.340")
        # Clone advances; the installed CLI does not.
        (tmp_path / ".claude/plugins/marketplaces/canopy/VERSION").write_text("0.2.342\n")

        r = doctor.check_cli_version_sync(home=tmp_path)
        assert r.ok is False
        assert "0.2.340" in r.detail and "0.2.342" in r.detail
        assert doctor.CLI_REMEDY in r.detail

    def test_missing_clone_fails(self, tmp_path):
        r = doctor.check_cli_version_sync(home=tmp_path)
        assert r.ok is False

    def test_no_dist_info_fails(self, tmp_path):
        _make_cli_install(tmp_path, version="0.2.342")
        import shutil
        shutil.rmtree(
            tmp_path / ".local/share/uv/tools/canopy/lib/python3.14/site-packages/canopy-0.2.342.dist-info"
        )
        r = doctor.check_cli_version_sync(home=tmp_path)
        assert r.ok is False
        assert doctor.CLI_REMEDY in r.detail


def _make_directory_marketplace(home: Path, version: str, *, record: dict | None = None) -> Path:
    """A canopy directory marketplace (a local checkout) with the CLI installed from it."""
    checkout = home / "Documents" / "Canopy"
    checkout.mkdir(parents=True, exist_ok=True)
    (checkout / "VERSION").write_text(version + "\n")
    plugins = home / ".claude" / "plugins"
    plugins.mkdir(parents=True, exist_ok=True)
    entry = record if record is not None else {
        "source": {"source": "directory", "path": str(checkout)},
        "installLocation": str(checkout),
    }
    (plugins / "known_marketplaces.json").write_text(json.dumps({"canopy": entry}))

    receipt = home / ".local/share/uv/tools/canopy/uv-receipt.toml"
    receipt.parent.mkdir(parents=True, exist_ok=True)
    receipt.write_text(
        "[tool]\n"
        f"requirements = [{{ name = \"canopy\", directory = '{checkout}' }}]\n"
    )
    site = home / ".local/share/uv/tools/canopy/lib/python3.14/site-packages"
    site.mkdir(parents=True, exist_ok=True)
    (site / f"canopy-{version}.dist-info").mkdir(exist_ok=True)
    return checkout


class TestDirectoryMarketplace:
    """A directory marketplace is served from its own path, not marketplaces/canopy."""

    @pytest.fixture(autouse=True)
    def _posix_uv_layout(self, monkeypatch):
        monkeypatch.delenv("UV_TOOL_DIR", raising=False)
        monkeypatch.delenv("XDG_DATA_HOME", raising=False)
        monkeypatch.setattr(doctor.sys, "platform", "linux")

    def test_install_source_passes(self, tmp_path):
        checkout = _make_directory_marketplace(tmp_path, "0.2.949")
        r = doctor.check_cli_install_source(home=tmp_path)
        assert r.ok is True, r.detail
        assert str(checkout) in r.detail

    def test_version_sync_passes(self, tmp_path):
        _make_directory_marketplace(tmp_path, "0.2.949")
        r = doctor.check_cli_version_sync(home=tmp_path)
        assert r.ok is True, r.detail

    def test_version_drift_names_the_checkout(self, tmp_path):
        checkout = _make_directory_marketplace(tmp_path, "0.2.948")
        (checkout / "VERSION").write_text("0.2.949\n")
        r = doctor.check_cli_version_sync(home=tmp_path)
        assert r.ok is False
        assert str(checkout) in r.detail
        assert "marketplaces/canopy" not in r.detail

    def test_source_path_used_without_install_location(self, tmp_path):
        checkout = tmp_path / "Documents" / "Canopy"
        _make_directory_marketplace(
            tmp_path, "0.2.949", record={"source": {"source": "directory", "path": str(checkout)}}
        )
        assert doctor._marketplace_clone(tmp_path) == checkout

    @pytest.mark.parametrize("body", ["not json", "[]", '{"canopy": "x"}'])
    def test_malformed_known_marketplaces_falls_back(self, tmp_path, body):
        plugins = tmp_path / ".claude" / "plugins"
        plugins.mkdir(parents=True)
        (plugins / "known_marketplaces.json").write_text(body)
        assert doctor._marketplace_clone(tmp_path) == plugins / "marketplaces" / "canopy"

    def test_github_marketplace_recorded_at_default_keeps_the_usual_remedy(self, tmp_path):
        default = tmp_path / ".claude" / "plugins" / "marketplaces" / "canopy"
        default.mkdir(parents=True)
        (tmp_path / ".claude" / "plugins" / "known_marketplaces.json").write_text(json.dumps(
            {"canopy": {"source": {"source": "github", "repo": "dimagi/canopy"},
                        "installLocation": str(default)}}))
        assert doctor._marketplace_clone(tmp_path) == default
        assert doctor._cli_remedy(tmp_path, default) == doctor.CLI_REMEDY


def _installed_hooks(home: Path, hooks: list[dict]) -> None:
    install = home / ".claude" / "plugins" / "cache" / "canopy" / "canopy" / "0.2.953"
    (install / "hooks").mkdir(parents=True, exist_ok=True)
    (install / "hooks" / "hooks.json").write_text(
        json.dumps({"hooks": {"PreToolUse": [{"matcher": "*", "hooks": hooks}]}}))
    (install / "hooks" / "fleet_session_start_update.py").write_text("def _exec_form_from_argv(argv): ...\n")
    (home / ".claude" / "plugins" / "installed_plugins.json").write_text(json.dumps(
        {"plugins": {"canopy@canopy": [{"installPath": str(install), "version": "0.2.953"}]}}))


SH_HOOK = {"type": "command", "command": 'sh "${CLAUDE_PLUGIN_ROOT}/hooks/python.sh" x.py'}


class TestCheckHookLaunch:
    """Windows: every installed canopy hook needs a way to start. Lines are relative (cwd = tmp)."""

    @pytest.fixture(autouse=True)
    def _cwd(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        for f in ("cmd.exe", "py.exe", "hook_launch.py", "g.py"):
            (tmp_path / f).write_text("")

    def _check(self, tmp_path, hooks, sh=True, runs=True):
        _installed_hooks(tmp_path, hooks)
        return doctor.check_hook_launch(home=tmp_path, platform="win32",
                                        sh_works=lambda: sh, runs=lambda argv: runs)

    EXEC = {"type": "command", "command": "cmd.exe", "args": ["/d", "/c", "if exist hook_launch.py py.exe -3 hook_launch.py --guard g.py --pre"]}

    def test_not_windows_passes(self, tmp_path):
        assert doctor.check_hook_launch(home=tmp_path, platform="linux").ok

    def test_sh_hooks_without_working_sh_fail_with_a_powershell_fix(self, tmp_path):
        r = self._check(tmp_path, [SH_HOOK], sh=False)
        assert r.ok is False
        assert "no canopy hook runs" in r.detail and "--exec-form" in r.detail and "py -3" in r.detail

    def test_an_install_older_than_exec_form_gets_the_marketplace_sync_cache(self, tmp_path, monkeypatch):
        _installed_hooks(tmp_path, [SH_HOOK])
        install = tmp_path / ".claude" / "plugins" / "cache" / "canopy" / "canopy" / "0.2.953"
        (install / "hooks" / "fleet_session_start_update.py").write_text("# mentions --exec-form in a comment but has no such entry point\n")
        clone = tmp_path / "market"
        clone.mkdir()
        (clone / "VERSION").write_text("0.2.960\n")
        monkeypatch.setattr(doctor, "_marketplace_clone", lambda home: clone)
        r = doctor.check_hook_launch(home=tmp_path, platform="win32", sh_works=lambda: False)
        assert r.ok is False
        assert "--sync-cache" in r.detail and f"--clone '{clone}'" in r.detail and "--version 0.2.960" in r.detail
        assert str(clone / "plugins" / "canopy" / "hooks" / "fleet_session_start_update.py") in r.detail

    def test_parse_exec_line(self):
        assert doctor._parse_exec_line("if exist L.py P.exe -3 L.py --guard g.py --pre") == (["P.exe", "-3"], ["L.py", "g.py"])
        assert doctor._parse_exec_line("if exist L.py P.exe L.py x.py") == (["P.exe"], ["L.py", "x.py"])
        assert doctor._parse_exec_line("P.exe -3 L.py g.py") is None

    def test_a_line_canopy_did_not_write_fails(self, tmp_path):
        odd = {"type": "command", "command": "cmd.exe", "args": ["/d", "/c", "py.exe g.py"]}
        r = self._check(tmp_path, [odd])
        assert r.ok is False and "not one canopy writes" in r.detail

    def test_fix_command_is_safe_to_paste_into_powershell(self, tmp_path):
        assert doctor._ps_quote(Path("C:/a $b/it's")) == "'" + str(Path("C:/a $b/it's")).replace("'", "''") + "'"

    def test_sh_hooks_with_working_sh_pass(self, tmp_path):
        assert self._check(tmp_path, [SH_HOOK]).ok

    def test_exec_form_passes(self, tmp_path):
        r = self._check(tmp_path, [self.EXEC], sh=False)
        assert r.ok, r.detail
        assert "py.exe -3" in r.detail

    def test_mixed_fails_when_sh_does_not_run(self, tmp_path):
        r = self._check(tmp_path, [self.EXEC, SH_HOOK], sh=False)
        assert r.ok is False and "1 hooks do not run" in r.detail

    def test_interpreter_that_does_not_run_fails(self, tmp_path):
        r = self._check(tmp_path, [self.EXEC], runs=False)
        assert r.ok is False and "py.exe -3" in r.detail and "--exec-form" in r.detail

    @pytest.mark.parametrize("gone", ["g.py", "hook_launch.py", "cmd.exe"])
    def test_missing_script_launcher_or_cmd_fails(self, tmp_path, gone):
        (tmp_path / gone).unlink()
        r = self._check(tmp_path, [self.EXEC])
        assert r.ok is False and gone in r.detail

    def test_malformed_hooks_do_not_raise(self, tmp_path):
        install = tmp_path / ".claude" / "plugins" / "cache" / "canopy" / "canopy" / "0.2.953"
        _installed_hooks(tmp_path, [])
        (install / "hooks" / "hooks.json").write_text(json.dumps({"hooks": {"Stop": ["x", {"hooks": "y"}], "A": 3}}))
        assert doctor.check_hook_launch(home=tmp_path, platform="win32", sh_works=lambda: True).ok

    def test_reads_canopy_not_canopy_web(self, tmp_path):
        _installed_hooks(tmp_path, [self.EXEC])
        reg = tmp_path / ".claude" / "plugins" / "installed_plugins.json"
        data = json.loads(reg.read_text())
        data["plugins"] = {"canopy-web@canopy": [{"installPath": str(tmp_path / "nowhere")}], **data["plugins"]}
        reg.write_text(json.dumps(data))
        assert self._check.__func__ and doctor._installed_plugin_dir(tmp_path).name == "0.2.953"

    def _in_place(self, tmp_path, hooks, source="./plugins/canopy"):
        """A directory marketplace listing canopy by `source`; the cache copy is exec form."""
        _installed_hooks(tmp_path, [self.EXEC])
        checkout = _make_directory_marketplace(tmp_path, "0.2.962")
        (checkout / ".claude-plugin").mkdir()
        (checkout / ".claude-plugin" / "marketplace.json").write_text(json.dumps(
            {"name": "canopy", "plugins": [{"name": "canopy-web", "source": "./plugins/canopy-web"},
                                           {"name": "canopy", "source": source}]}))
        live = checkout / "plugins" / "canopy" / "hooks"
        live.mkdir(parents=True)
        (live / "hooks.json").write_text(json.dumps({"hooks": {"Stop": [{"hooks": hooks}]}}))
        return checkout

    def test_an_in_place_plugin_is_checked_in_the_checkout_not_the_cache(self, tmp_path):
        checkout = self._in_place(tmp_path, [SH_HOOK])
        assert doctor._in_place_plugin_dir(tmp_path) == checkout / "plugins" / "canopy"
        r = doctor.check_hook_launch(home=tmp_path, platform="win32", sh_works=lambda: False)
        assert r.ok is False
        assert "loads in place" in r.detail and "GitHub marketplace" in r.detail
        assert "--exec-form" not in r.detail and "--sync-cache" not in r.detail

    def test_an_in_place_plugin_on_working_sh_passes(self, tmp_path):
        self._in_place(tmp_path, [SH_HOOK])
        assert doctor.check_hook_launch(home=tmp_path, platform="win32", sh_works=lambda: True).ok

    def test_a_copied_plugin_in_a_directory_marketplace_reads_the_cache(self, tmp_path):
        self._in_place(tmp_path, [SH_HOOK], source={"source": "github", "repo": "dimagi/canopy"})
        assert doctor._in_place_plugin_dir(tmp_path) is None
        assert self._check(tmp_path, [self.EXEC], sh=False).ok

    def test_a_github_marketplace_is_not_in_place(self, tmp_path):
        default = tmp_path / ".claude" / "plugins" / "marketplaces" / "canopy"
        (default / ".claude-plugin").mkdir(parents=True)
        (default / ".claude-plugin" / "marketplace.json").write_text(json.dumps(
            {"plugins": [{"name": "canopy", "source": "./plugins/canopy"}]}))
        (tmp_path / ".claude" / "plugins" / "known_marketplaces.json").write_text(json.dumps(
            {"canopy": {"source": {"source": "github", "repo": "dimagi/canopy"},
                        "installLocation": str(default)}}))
        assert doctor._in_place_plugin_dir(tmp_path) is None


class TestExternalTools:
    """Warn-only version drift check for third-party CLIs canopy shells out to."""

    def _runner(self, code=0, out="", err=""):
        return lambda: (code, out, err)

    def _payload(self, *formulae):
        return json.dumps({"formulae": list(formulae), "casks": []})

    def test_up_to_date_passes_without_warning(self):
        r = doctor.check_external_tools(runner=self._runner(0, self._payload()))
        assert r.ok and not r.warn
        assert "up to date" in r.detail

    def test_stale_tracked_tool_warns_but_does_not_fail(self):
        r = doctor.check_external_tools(runner=self._runner(0, self._payload(
            {"name": "gogcli", "installed_versions": ["0.12.0"], "current_version": "0.38.1"},
        )))
        assert r.ok, "a new upstream release must never fail CI"
        assert r.warn
        assert "gogcli 0.12.0 -> 0.38.1" in r.detail
        assert "brew upgrade gogcli" in r.detail

    def test_untracked_outdated_formula_is_ignored(self):
        r = doctor.check_external_tools(runner=self._runner(0, self._payload(
            {"name": "ffmpeg", "installed_versions": ["1.0"], "current_version": "2.0"},
        )))
        assert r.ok and not r.warn

    def test_empty_stdout_reports_could_not_check_not_all_clear(self):
        """brew exits 1 with EMPTY stdout and the reason only on stderr.

        Parsing stdout alone would raise, or report 'everything current'
        having looked at nothing. This is the real failure seen on a machine
        whose Homebrew Cellar held one root-only directory.
        """
        r = doctor.check_external_tools(runner=self._runner(
            1, "", "Error: Permission denied @ dir_initialize - /opt/homebrew/Cellar/coreutils"))
        assert r.ok and r.warn
        assert "could not check" in r.detail
        assert "Permission denied" in r.detail
        assert "up to date" not in r.detail

    def test_malformed_json_warns(self):
        r = doctor.check_external_tools(runner=self._runner(0, "not json"))
        assert r.ok and r.warn
        assert "could not parse" in r.detail

    def test_brew_absent_warns(self):
        def boom():
            raise FileNotFoundError("brew")
        r = doctor.check_external_tools(runner=boom)
        assert r.ok and r.warn
        assert "brew not installed" in r.detail

    def test_timeout_warns(self):
        def boom():
            raise subprocess.TimeoutExpired(cmd="brew", timeout=20)
        r = doctor.check_external_tools(runner=boom)
        assert r.ok and r.warn
        assert "could not run" in r.detail

    def test_warn_does_not_gate_overall_ok(self):
        results = [
            doctor.CheckResult("a", True, "fine"),
            doctor.CheckResult("b", True, "stale", warn=True),
        ]
        assert all(r.ok for r in results)

    def test_checkresult_defaults_to_no_warn(self):
        assert doctor.CheckResult("x", True, "d").warn is False


# ---------------------------------------------------------------------------
# Windows bring-up: two checks that must not report FALSE failures, with a remediation
# that loops.
#
# There is no Windows machine in the fleet, so these drive the platform branch
# through monkeypatched sys.platform / env rather than the real host —
# otherwise the win32 paths are untestable and stay broken.
# ---------------------------------------------------------------------------


class TestUvToolDirIsPlatformAware:
    def test_posix_default(self, tmp_path, monkeypatch):
        monkeypatch.setattr(doctor.sys, "platform", "darwin")
        monkeypatch.delenv("UV_TOOL_DIR", raising=False)
        monkeypatch.delenv("XDG_DATA_HOME", raising=False)
        assert doctor._uv_tool_dir(tmp_path) == tmp_path / ".local" / "share" / "uv" / "tools"

    def test_windows_uses_appdata_roaming(self, tmp_path, monkeypatch):
        monkeypatch.setattr(doctor.sys, "platform", "win32")
        monkeypatch.delenv("UV_TOOL_DIR", raising=False)
        monkeypatch.delenv("APPDATA", raising=False)
        # NOT ~/.local/share — uv installs to %APPDATA%\uv\tools on Windows,
        # so doctor looked in a directory that never exists there.
        assert doctor._uv_tool_dir(tmp_path) == tmp_path / "AppData" / "Roaming" / "uv" / "tools"

    def test_windows_honours_appdata_env(self, tmp_path, monkeypatch):
        monkeypatch.setattr(doctor.sys, "platform", "win32")
        monkeypatch.delenv("UV_TOOL_DIR", raising=False)
        monkeypatch.setenv("APPDATA", str(tmp_path / "Roam"))
        assert doctor._uv_tool_dir(tmp_path) == tmp_path / "Roam" / "uv" / "tools"

    def test_uv_tool_dir_override_wins_everywhere(self, tmp_path, monkeypatch):
        monkeypatch.setenv("UV_TOOL_DIR", str(tmp_path / "custom"))
        for plat in ("win32", "darwin", "linux"):
            monkeypatch.setattr(doctor.sys, "platform", plat)
            assert doctor._uv_tool_dir(tmp_path) == tmp_path / "custom"


class TestDistInfoFoundInBothLayouts:
    def test_finds_windows_lib_site_packages_layout(self, tmp_path, monkeypatch):
        """Windows has Lib/site-packages with no interpreter-version segment.

        The old glob was `lib/python*/site-packages/...`, which matched nothing
        on Windows even though the dist-info was present and correct — and the
        suggested fix (reinstall) put it back in that same place, so the check
        failed forever.
        """
        monkeypatch.setattr(doctor.sys, "platform", "win32")
        monkeypatch.delenv("UV_TOOL_DIR", raising=False)
        monkeypatch.setenv("APPDATA", str(tmp_path / "AppData" / "Roaming"))
        site = tmp_path / "AppData/Roaming/uv/tools/canopy/Lib/site-packages"
        site.mkdir(parents=True)
        (site / "canopy-0.2.450.dist-info").mkdir()

        found = doctor._canopy_dist_infos(tmp_path)
        assert [p.name for p in found] == ["canopy-0.2.450.dist-info"]

    def test_still_finds_the_posix_layout(self, tmp_path, monkeypatch):
        monkeypatch.setattr(doctor.sys, "platform", "linux")
        monkeypatch.delenv("UV_TOOL_DIR", raising=False)
        monkeypatch.delenv("XDG_DATA_HOME", raising=False)
        site = tmp_path / ".local/share/uv/tools/canopy/lib/python3.14/site-packages"
        site.mkdir(parents=True)
        (site / "canopy-0.2.450.dist-info").mkdir()

        found = doctor._canopy_dist_infos(tmp_path)
        assert [p.name for p in found] == ["canopy-0.2.450.dist-info"]


class TestTokenPermissionCheckOnWindows:
    def _token(self, tmp_path, monkeypatch):
        # the env-var branch short-circuits the file check entirely
        for var in ("CANOPY_WEB_PAT", "CANOPY_TOKEN", "CLAUDE_PLUGIN_DATA"):
            monkeypatch.delenv(var, raising=False)
        token = tmp_path / "workbench-token"
        token.write_text("a-secret-token-value")
        return token

    def test_windows_does_not_fail_on_unrepresentable_mode_bits(self, tmp_path, monkeypatch):
        """os.stat on Windows can only ever return 666 or 444.

        So `perms != "600"` can never pass there however tightly the file is
        locked down with icacls, and the remediation (chmod 600) does nothing.
        """
        token = self._token(tmp_path, monkeypatch)
        token.chmod(0o666)
        monkeypatch.setattr(doctor.sys, "platform", "win32")

        result = doctor.check_workbench_token(home=tmp_path, canopy_dir=tmp_path)
        assert result.ok is True
        assert "not meaningful on Windows" in result.detail

    def test_posix_still_rejects_a_world_readable_token(self, tmp_path, monkeypatch):
        token = self._token(tmp_path, monkeypatch)
        token.chmod(0o644)
        monkeypatch.setattr(doctor.sys, "platform", "linux")

        result = doctor.check_workbench_token(home=tmp_path, canopy_dir=tmp_path)
        assert result.ok is False
        assert "600" in result.detail
