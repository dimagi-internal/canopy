"""agent_session_start: an agent's laptop/emdash session keeps its env current from the Canopy vault.

Pins: inert outside agent sessions; borrowed credentials are staged for a person's own session
but never in a confined caller turn or a runner turn; `cred sync` runs unless the turn has its
own env file; every failure is fail-open and says why.
"""
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "plugins/canopy/hooks/agent_session_start.py"


def _fake_canopy(tmp_path, sync="unchanged", sync_rc=0):
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    log = tmp_path / "canopy-args"
    script = bindir / "canopy"
    script.write_text(f"#!/bin/sh\necho \"$@\" >> {log}\n"
                      f"[ \"$2\" = stage-delegated ] && exit 0\n"
                      f"[ \"$1\" = cred ] && {{ echo \"[canopy cred] $4: {sync}\" >&2; exit {sync_rc}; }}\n"
                      "exit 0\n")
    script.chmod(0o755)
    return str(bindir), log


def _run(tmp_path, *, slug="eva", env_file=True, sync="unchanged", sync_rc=0, turn_id=None, more=None):
    bindir, log = _fake_canopy(tmp_path, sync, sync_rc)
    env = {k: v for k, v in os.environ.items()
           if k not in ("CANOPY_AGENT", "CLAUDE_ENV_FILE", "CANOPY_TURN_ID", "CANOPY_REQUESTED_BY", "AWS_CONFIG_FILE")}
    env.update(more or {})
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env["HOME"] = str(home)
    env["PATH"] = bindir + os.pathsep + env["PATH"]
    if slug:
        env["CANOPY_AGENT"] = slug
    if turn_id:
        env["CANOPY_TURN_ID"] = turn_id
    ef = tmp_path / "session.env"
    if env_file:
        env["CLAUDE_ENV_FILE"] = str(ef)
    r = subprocess.run([sys.executable, str(HOOK)], capture_output=True, text=True, env=env, timeout=30)
    return r, ef, log


def _beyond_the_rails(r):
    """What the hook said besides the standing line about refused commands."""
    return "".join(ln for ln in r.stdout.splitlines(True) if "Refused most often" not in ln)


def _module(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(mod)
    return mod


def test_an_agent_session_is_told_the_commands_refused_most_and_what_works(tmp_path, monkeypatch):
    """Sessions met the same few rails afresh each time, and lost the rest of the call with them.
    Both halves are run through the rails: what it warns of is refused, what it offers is not."""
    r, _, _ = _run(tmp_path, turn_id="t-1")
    plugin = ROOT / "plugins/canopy"
    monkeypatch.setenv("CANOPY_PLUGIN_DIR", str(plugin))
    monkeypatch.setenv("CANOPY_AGENT", "eva")
    hook = _module("agent_session_start_t", HOOK)
    gate = _module("gating_guard_start_t", plugin / "agent-core/gating_guard.py")
    waits = _module("sleep_cap_guard_start_t", plugin / "hooks/sleep_cap_guard.py")
    (tmp_path / "config").mkdir()
    (tmp_path / "config/gating.json").write_text(
        json.dumps({"slug": "eva", "channels": [], "deny": [], "approve": []}))

    def refused(cmd):
        gated = gate.run(str(tmp_path), {"tool_name": "Bash", "tool_input": {"command": cmd}})
        return gated[0] == 2 or bool(waits.decide("Bash", {"command": cmd, "timeout": 900000}))

    assert 0 < len(hook.OFTEN_REFUSED) <= 6
    for no, yes in hook.OFTEN_REFUSED:
        assert no in r.stdout and yes in r.stdout
        assert refused(no), no
        assert not refused(yes.replace("<name>", "chrome").replace("<n>", "12")), yes


def test_a_callers_confined_turn_is_not_told_of_the_rails(tmp_path, monkeypatch):
    monkeypatch.setenv("CANOPY_PROFILE", "caller")
    assert _run(tmp_path)[0].stdout == ""


def test_stages_borrowed_creds_then_syncs(tmp_path):
    r, _, log = _run(tmp_path)
    assert r.returncode == 0
    assert log.read_text().splitlines() == ["agent stage-delegated --slug eva",
                                            "cred sync --agent eva"]
    assert _beyond_the_rails(r) == ""              # an unchanged vault says nothing


def test_inert_outside_an_agent_session(tmp_path):
    r, ef, log = _run(tmp_path, slug="")
    assert r.returncode == 0 and r.stdout == "" and not ef.exists() and not log.exists()


def test_a_vault_change_is_reported_in_one_line(tmp_path):
    r, _, _ = _run(tmp_path, sync="re-injected from canopy-web")
    assert r.returncode == 0 and "credentials changed on canopy-web" in r.stdout


def test_a_failed_sync_is_fail_open_and_says_why(tmp_path):
    r, _, _ = _run(tmp_path, sync="canopy-web unreachable", sync_rc=1)
    assert r.returncode == 0
    assert "may be stale" in r.stdout and "canopy-web unreachable" in r.stdout


def test_a_callers_confined_turn_never_stages_borrowed_creds(tmp_path, monkeypatch):
    monkeypatch.setenv("CANOPY_PROFILE", "caller")
    _, _, log = _run(tmp_path)
    logged = log.read_text() if log.exists() else ""
    assert "stage-delegated" not in logged and "cred sync" not in logged


def test_a_runner_turn_never_stages_borrowed_creds_itself(tmp_path):
    # The cloud runner already staged them with ITS credentials; the hook would ask
    # /credentials/resolve with the agent's own PAT, which 403s.
    r, _, log = _run(tmp_path, turn_id="6f1c0000-0000-0000-0000-000000000001")
    assert r.returncode == 0
    assert log.read_text().splitlines() == ["cred sync --agent eva"]


def test_registered_on_session_start():
    hooks = json.loads((ROOT / "plugins/canopy/hooks/hooks.json").read_text())["hooks"]["SessionStart"]
    entry = next(h for m in hooks for h in m["hooks"] if "agent_session_start.py" in h["command"])
    assert not entry.get("async"), "must finish before the first Bash command"


def test_a_runner_turn_is_told_what_its_vaults_could_not_hand_it(tmp_path, monkeypatch):
    monkeypatch.setenv("CANOPY_VAULT_GAPS", "signing.pem: its name cannot be an environment variable")
    r, _, _ = _run(tmp_path, turn_id="t-1")
    assert r.returncode == 0 and "signing.pem: its name" in r.stdout and "eva" in r.stdout
    monkeypatch.delenv("CANOPY_VAULT_GAPS")
    assert _beyond_the_rails(_run(tmp_path, turn_id="t-1")[0]) == ""


ADDS_LOG_READING = "aws profile --role labs-read"


def test_a_cloud_machine_gets_the_profile_that_reads_the_server_logs(tmp_path):
    """A fresh machine had none, and an agent that may read the logs took that to mean it may not."""
    r, _, log = _run(tmp_path, turn_id="t-1", more={"CANOPY_REQUESTED_BY": ""})
    assert log.read_text().splitlines().count(ADDS_LOG_READING) == 1
    assert _beyond_the_rails(r) == "", "a machine that is being set up has nothing to tell the agent"
    config = tmp_path / "home" / ".aws" / "config"
    config.parent.mkdir()
    config.write_text("[profile labs-read]\nregion = x\n")
    log.unlink()
    _run(tmp_path, turn_id="t-1", more={"CANOPY_REQUESTED_BY": ""})
    assert ADDS_LOG_READING not in log.read_text(), "it is there already"


@pytest.mark.parametrize("turn_id,more", [
    (None, {}), ("t-1", {}), ("t-1", {"CANOPY_REQUESTED_BY": "a", "CANOPY_PROFILE": "caller"})])
def test_a_persons_own_machine_and_a_confined_turn_get_no_profile(tmp_path, turn_id, more):
    _, _, log = _run(tmp_path, turn_id=turn_id, more=more)
    assert ADDS_LOG_READING not in (log.read_text() if log.exists() else "")
