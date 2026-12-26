"""Secrets off disk: `canopy agent prepare --runner` writes no secret values, and
`canopy cred env --out / --print-json` hands one turn its env (runner isolation units, §4).

Opt-in: `$CANOPY_TURN_ENV_ROOT` (the runner's tmpfs root for per-turn env files) or
`--no-secret-files`. Without either, prepare writes exactly what it always did — the live
fleet's runners read ~/.<slug>/.env until they opt in (tests/test_agent_prepare.py pins that).
"""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest
from click.testing import CliRunner

from orchestrator import agent_prepare as ap
from orchestrator import cred_cli
from tests.test_agent_prepare import Box, _creds, _prep, _repo


class PipeBox(Box):
    """The fake machine, plus an installer that writes its own copies."""

    def __call__(self, argv, **kw):
        if argv[0] == "bash":
            env = kw.get("env") or {}
            f = env.get("AGENT_ENV_FILE")
            self.setup_saw = (f, Path(f).read_text() if f and Path(f).is_file() else None,
                              oct(Path(f).stat().st_mode & 0o777) if f and Path(f).is_file() else None)
            # An agent installer that writes its own copies, as ACE's does.
            data = Path(env["CLAUDE_PLUGIN_DATA"])
            (data / ".env").write_text("CANOPY_WEB_PAT=x\n")
            (data / "gws-sa-key.json").write_text("{}")
        return super().__call__(argv, **kw)


def _secret_files(*roots: Path) -> list[str]:
    hits = []
    for root in roots:
        for p in root.rglob("*"):
            if p.is_file() and p.name in (".env", ".gws-sa-key.json") and \
                    "plugins/data" not in str(p):
                hits.append(str(p))
    return hits


@pytest.fixture(autouse=True)
def _hermetic(tmp_path, monkeypatch):
    """No test here may read this machine's state: an empty HOME (so no workbench-token,
    no ~/.<slug>/.env, no gog dir) and no canopy-web identity from the environment."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    from orchestrator import canopy_web
    # Resolved at import from the REAL home; point it at the empty one.
    monkeypatch.setattr(canopy_web, "TOKEN_FILE", home / ".claude" / "canopy" / "workbench-token")
    for k in ("CANOPY_TOKEN", "CANOPY_WEB_PAT", "CANOPY_BASE_URL", "CANOPY_WEB_API_URL",
              "CANOPY_TURN_ID", "CANOPY_AGENT", "CANOPY_AGENT_SLUG", "CANOPY_AGENT_ENV_FILE",
              "AGENT_SLUG", "GH_TOKEN",
              "CANOPY_GOG_SECRET_FILE", "CANOPY_ECDH_BROKER"):
        monkeypatch.delenv(k, raising=False)


@pytest.fixture
def turn_root(tmp_path, monkeypatch):
    root = tmp_path / "run" / "canopy" / "1001"
    monkeypatch.setenv("CANOPY_TURN_ENV_ROOT", str(root))
    return root


# ── prepare --runner ──────────────────────────────────────────────────────────

def test_prepare_runner_writes_no_secret_files(tmp_path, turn_root):
    _repo(tmp_path / "agents", setup=True)
    box = PipeBox(tmp_path)
    rep = _prep(tmp_path, box, creds=_creds(
        values={"CANOPY_WEB_PAT": "x", "GDRIVE_ROOT": "y"})).prepare("ace")
    assert rep.env_ok is True and "not written" in rep.env
    assert _secret_files(tmp_path / "home", tmp_path / "agents") == []
    assert not (tmp_path / "home" / ".ace" / ".env").exists()
    # The installer got the values through a 0600 file under the tmpfs root, gone after.
    f, text, mode = box.setup_saw
    assert f.startswith(str(turn_root)) and text == "CANOPY_WEB_PAT=x\nGDRIVE_ROOT=y\n"
    assert mode == "0o600" and not Path(f).exists()
    assert not any(turn_root.iterdir())


def test_prepare_env_only_resolves_in_memory(tmp_path, turn_root):
    _repo(tmp_path / "agents")
    box = PipeBox(tmp_path)
    rep = _prep(tmp_path, box).prepare("ace", env_only=True)
    assert rep.env_ok is True and rep.env.startswith("OK (1 vars")
    assert not box.calls
    assert _secret_files(tmp_path / "home", tmp_path / "agents") == []


def test_prepare_resolve_failure_is_reported(tmp_path, turn_root):
    _repo(tmp_path / "agents")
    creds = ap.RunnerCredentials(error="could not reach canopy-web for ace's credentials: timeout")
    rep = _prep(tmp_path, PipeBox(tmp_path), creds=creds).prepare("ace", env_only=True)
    assert rep.env_ok is False and any("could not reach canopy-web" in n for n in rep.notes)


def test_the_flag_opts_in_without_the_root(tmp_path, monkeypatch):
    monkeypatch.delenv("CANOPY_TURN_ENV_ROOT", raising=False)
    _repo(tmp_path / "agents")
    prep = _prep(tmp_path, PipeBox(tmp_path))
    prep.no_secret_files = True
    assert prep.prepare("ace", env_only=True).env_ok is True
    assert not (tmp_path / "home" / ".ace" / ".env").exists()


def test_without_opt_in_prepare_still_writes_the_legacy_env(tmp_path, monkeypatch):
    monkeypatch.delenv("CANOPY_TURN_ENV_ROOT", raising=False)
    monkeypatch.delenv("CANOPY_NO_SECRET_FILES", raising=False)
    _repo(tmp_path / "agents")
    rep = _prep(tmp_path, Box(tmp_path)).prepare("ace")
    assert rep.env_ok is True and (tmp_path / "home" / ".ace" / ".env").is_file()


# ── cred env --out / --print-json ─────────────────────────────────────────────

@pytest.fixture
def fake_values(monkeypatch):
    got = {}

    def runner_values(slug, *, agent_root, **kw):
        got["runner"] = (slug, agent_root)
        return {"CANOPY_WEB_PAT": "p", "OTHER_VAR": "k", "gog-token": "{\n}"}, "canopy-web"

    monkeypatch.setattr(cred_cli, "runner_env_values", runner_values)
    monkeypatch.setattr(cred_cli, "runner_env_bundle",
                        lambda slug, **kw: (*runner_values(slug, **kw), got.get("extras", {})))
    monkeypatch.setattr(cred_cli, "exec_env", lambda slug, **kw: ({"CANOPY_WEB_PAT": "h"}, "canopy-web"))
    return got


def test_cred_env_out_is_0600_under_the_root(tmp_path, turn_root, fake_values):
    out = turn_root / "turn-1" / "env"
    r = CliRunner().invoke(cred_cli.cred_group, ["env", "--slug", "ace", "--runner",
                                                 "--out", str(out)])
    assert r.exit_code == 0, r.output
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert stat.S_IMODE(out.parent.stat().st_mode) == 0o700
    text = out.read_text()
    assert "CANOPY_WEB_PAT=p\n" in text and "OTHER_VAR=k\n" in text
    assert "gog-token" not in text      # not an env var: never in the file
    assert fake_values["runner"][0] == "ace"


@pytest.mark.parametrize("where", ["outside", "dotdot", "symlink", "the-root-itself"])
def test_cred_env_out_refuses_outside_the_root(tmp_path, turn_root, fake_values, where):
    turn_root.mkdir(parents=True)
    out = {"outside": tmp_path / "home" / ".ace" / ".env",
           "dotdot": turn_root / ".." / "elsewhere" / "env",
           "the-root-itself": turn_root}[where] if where != "symlink" else None
    if where == "symlink":
        (tmp_path / "persist").mkdir()
        (turn_root / "link").symlink_to(tmp_path / "persist")
        out = turn_root / "link" / "env"
    r = CliRunner().invoke(cred_cli.cred_group, ["env", "--slug", "ace", "--runner",
                                                 "--out", str(out)])
    assert r.exit_code == cred_cli.EXIT_USAGE
    assert "outside" in r.output or "is a directory" in r.output
    assert "runner" not in fake_values      # refused before resolving anything
    assert not (tmp_path / "home" / ".ace" / ".env").exists()
    assert not (tmp_path / "persist" / "env").exists()


def test_cred_env_out_anywhere_without_a_root(tmp_path, monkeypatch, fake_values):
    monkeypatch.delenv("CANOPY_TURN_ENV_ROOT", raising=False)
    out = tmp_path / "x" / "env"
    r = CliRunner().invoke(cred_cli.cred_group, ["env", "--agent", "ace", "--out", str(out)])
    assert r.exit_code == 0, r.output
    assert out.read_text().endswith("CANOPY_WEB_PAT=h\n")
    assert stat.S_IMODE(out.stat().st_mode) == 0o600


def test_cred_env_print_json_shape(tmp_path, turn_root, fake_values):
    r = CliRunner().invoke(cred_cli.cred_group, ["env", "--slug", "ace", "--runner",
                                                 "--print-json"])
    assert r.exit_code == 0, r.output
    body = json.loads(r.stdout.strip().splitlines()[-1])
    assert body == {"agent": "ace", "source": "canopy-web",
                    "values": {"CANOPY_WEB_PAT": "p", "OTHER_VAR": "k"}}
    assert not turn_root.exists()       # wrote nothing


def test_cred_env_runner_needs_a_destination(fake_values):
    r = CliRunner().invoke(cred_cli.cred_group, ["env", "--slug", "ace", "--runner"])
    assert r.exit_code == cred_cli.EXIT_USAGE


def test_runner_env_values_resolves_like_prepare(tmp_path, monkeypatch):
    """`cred env --runner` uses the runner's credentials, in memory."""
    _repo(tmp_path / "agents")
    box = PipeBox(tmp_path)
    seen = {}

    def fetch(slug, **kw):
        seen.update(kw)
        return _creds(values={"CANOPY_WEB_PAT": "x", "GDRIVE_ROOT": "y"})
    monkeypatch.setattr(ap, "fetch_runner_credentials", fetch)
    monkeypatch.setenv("CANOPY_TURN_ID", "turn-9")
    values, how = cred_cli.runner_env_values("ace", agent_root=tmp_path / "agents",
                                             base_url="https://canopy.test", token="rt",
                                             runner=box)
    assert values == {"CANOPY_WEB_PAT": "x", "GDRIVE_ROOT": "y"} and how == "canopy-web"
    assert seen["token"] == "rt" and seen["in_turn"] is True
    assert not (tmp_path / "home" / ".ace" / ".env").exists()


def test_print_json_requires_runner(fake_values):
    r = CliRunner().invoke(cred_cli.cred_group, ["env", "--slug", "ace", "--print-json"])
    assert r.exit_code == cred_cli.EXIT_USAGE and "--runner" in r.output
    assert "CANOPY_WEB_PAT" not in r.output


def test_every_missing_parent_is_created_0700(tmp_path, turn_root, fake_values):
    old = os.umask(0o022)
    try:
        out = turn_root / "a" / "b" / "env"
        r = CliRunner().invoke(cred_cli.cred_group, ["env", "--slug", "ace", "--runner",
                                                     "--out", str(out)])
    finally:
        os.umask(old)
    assert r.exit_code == 0, r.output
    for d in (tmp_path / "run", tmp_path / "run" / "canopy", turn_root, turn_root / "a",
              turn_root / "a" / "b"):
        assert stat.S_IMODE(d.stat().st_mode) == 0o700, d


def test_an_existing_parent_is_left_alone(tmp_path, monkeypatch, fake_values):
    monkeypatch.delenv("CANOPY_TURN_ENV_ROOT", raising=False)
    (tmp_path / "shared").mkdir(mode=0o755)
    os.chmod(tmp_path / "shared", 0o755)
    r = CliRunner().invoke(cred_cli.cred_group, ["env", "--agent", "ace", "--out",
                                                 str(tmp_path / "shared" / "t" / "env")])
    assert r.exit_code == 0, r.output
    assert stat.S_IMODE((tmp_path / "shared").stat().st_mode) == 0o755
    assert stat.S_IMODE((tmp_path / "shared" / "t").stat().st_mode) == 0o700


def test_the_transient_root_is_created_0700(tmp_path, turn_root):
    _repo(tmp_path / "agents", setup=True)
    old = os.umask(0o022)
    try:
        _prep(tmp_path, PipeBox(tmp_path)).prepare("ace")
    finally:
        os.umask(old)
    for d in (tmp_path / "run", tmp_path / "run" / "canopy", turn_root):
        assert stat.S_IMODE(d.stat().st_mode) == 0o700, d


# ── --print-json against old and new servers ──

def _resolve_transport(body):
    """canopy-web: /runtime, /credentials/resolve (answering `body`)."""
    calls = []

    def transport(method, url, headers, data):
        calls.append(url)
        if "/credentials/resolve" in url:
            return 200, json.dumps(body)
        return 200, json.dumps({"repo_url": ""})
    return transport, calls


@pytest.mark.parametrize("body,want", [
    # an OLD server still sends op_sa_token / op_vault: never passed through
    ({"values": {"CANOPY_WEB_PAT": "w"}, "op_sa_token": "ops_K", "op_vault": "Agent-Ace"}, {}),
    ({"values": {"CANOPY_WEB_PAT": "w"}, "delegated": None}, {}),
    ({"values": {"CANOPY_WEB_PAT": "w"}}, {}),
    # empty diagnostics are left out, like an empty delegated
    ({"values": {"CANOPY_WEB_PAT": "w"}, "sealed_skipped": [], "vault_layers": []}, {}),
    # the diagnostics a runner needs to say why a vault value never reached a turn
    ({"values": {"CANOPY_WEB_PAT": "w"},
      "sealed_skipped": [{"name": "X", "why": "sealed to 2 other devices"}]},
     {"sealed_skipped": [{"name": "X", "why": "sealed to 2 other devices"}]}),
])
def test_print_json_passes_through_only_the_resolves_current_extras(tmp_path, turn_root,
                                                                    monkeypatch, body, want):
    from orchestrator import agent_prepare
    transport, calls = _resolve_transport(body)
    real = agent_prepare.fetch_runner_credentials
    monkeypatch.setattr(agent_prepare, "fetch_runner_credentials",
                        lambda slug, **kw: real(slug, **{**kw, "transport": transport}))
    monkeypatch.setenv("CANOPY_BASE_URL", "https://canopy.test")
    monkeypatch.setenv("CANOPY_TOKEN", "runner-token")
    r = CliRunner().invoke(cred_cli.cred_group, ["env", "--slug", "ace", "--runner",
                                                 "--agent-root", str(tmp_path / "agents"),
                                                 "--print-json"])
    assert r.exit_code == 0, r.output
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert out == {"agent": "ace", "source": "canopy-web",
                   "values": {"CANOPY_WEB_PAT": "w"}, **want}
    assert all(v is not None for v in out.values())
    # one resolve call carried all of it
    assert sum("/credentials/resolve" in u for u in calls) == 1
    # and nothing was written anywhere
    assert not turn_root.exists()
    assert _secret_files(tmp_path) == []
    assert not (tmp_path / "home" / ".ace").exists()


def test_print_json_extras_still_need_runner(fake_values):
    fake_values["extras"] = {"delegated": {"GH": "tok"}}
    r = CliRunner().invoke(cred_cli.cred_group, ["env", "--slug", "ace", "--print-json"])
    assert r.exit_code == cred_cli.EXIT_USAGE and "tok" not in r.output


def test_out_never_writes_the_extras(tmp_path, turn_root, monkeypatch):
    from orchestrator import agent_prepare
    transport, _ = _resolve_transport({"values": {"CANOPY_WEB_PAT": "w"},
                                       "op_sa_token": "tok"})
    real = agent_prepare.fetch_runner_credentials
    monkeypatch.setattr(agent_prepare, "fetch_runner_credentials",
                        lambda slug, **kw: real(slug, **{**kw, "transport": transport}))
    monkeypatch.setenv("CANOPY_BASE_URL", "https://canopy.test")
    monkeypatch.setenv("CANOPY_TOKEN", "runner-token")
    out = turn_root / "t" / "env"
    r = CliRunner().invoke(cred_cli.cred_group, ["env", "--slug", "ace", "--runner",
                                                 "--agent-root", str(tmp_path / "agents"),
                                                 "--out", str(out)])
    assert r.exit_code == 0, r.output
    assert "tok" not in out.read_text() and "CANOPY_WEB_PAT=w" in out.read_text()


def test_a_pretty_printed_json_key_reaches_the_command_on_one_line():
    """A service-account key saved as the downloaded file (line breaks between fields) used
    to be dropped; it now arrives as the same JSON on one line. A PEM keeps its lines."""
    import json
    key = '{\n  "type": "service_account",\n  "private_key": "-----BEGIN-----\\nabc\\n-----END-----\\n"\n}'
    pem = "-----BEGIN KEY-----\nabc\n-----END KEY-----"
    usable, skipped = cred_cli.env_values({"SA_JSON": key, "PEM": pem, "PLAIN": "x"})
    assert "\n" not in usable["SA_JSON"]
    assert json.loads(usable["SA_JSON"]) == json.loads(key)
    assert json.loads(usable["SA_JSON"])["private_key"].count("\n") == 3
    assert usable["PLAIN"] == "x" and usable["PEM"] == pem and skipped == []


PEM = "-----BEGIN KEY-----\nabc=\nNAME=not-a-variable\n-----END KEY-----\n"


def _live_resolve(monkeypatch, values):
    from orchestrator import agent_prepare
    transport, _ = _resolve_transport({"values": values})
    real = agent_prepare.fetch_runner_credentials
    monkeypatch.setattr(agent_prepare, "fetch_runner_credentials",
                        lambda slug, **kw: real(slug, **{**kw, "transport": transport}))
    monkeypatch.setenv("CANOPY_BASE_URL", "https://canopy.test")
    monkeypatch.setenv("CANOPY_TOKEN", "runner-token")


def test_the_runner_is_handed_a_multi_line_value_and_the_names_it_cannot_have(tmp_path, turn_root, monkeypatch):
    _live_resolve(monkeypatch, {"SIGNING_KEY": PEM, "signing.pem": "s3cret-a", "NUL": "s3cret\0b",
                                "HUGE": "h" * 200_000, "gog-token": "{}"})
    r = CliRunner().invoke(cred_cli.cred_group, ["env", "--slug", "ace", "--runner", "--print-json",
                                                 "--agent-root", str(tmp_path / "agents")])
    assert r.exit_code == 0, r.output
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert out["values"] == {"SIGNING_KEY": PEM}
    assert [n["name"] for n in out["not_handed"]] == ["HUGE", "NUL", "signing.pem"]   # not canopy's own gog-token
    assert "s3cret" not in json.dumps(out["not_handed"])


def test_an_env_file_carries_a_multi_line_value_past_every_line_reader(tmp_path, turn_root, monkeypatch):
    import subprocess
    from orchestrator import agent_env_file
    _live_resolve(monkeypatch, {"SIGNING_KEY": PEM, "CANOPY_WEB_PAT": "w"})
    out = turn_root / "t" / "env"
    r = CliRunner().invoke(cred_cli.cred_group, ["env", "--slug", "ace", "--runner", "--out", str(out),
                                                 "--agent-root", str(tmp_path / "agents")])
    assert r.exit_code == 0, r.output
    environ = {"CANOPY_AGENT_ENV_FILE": str(out), "CANOPY_AGENT": "ace"}
    assert agent_env_file.turn_env_values("ace", environ) == {"SIGNING_KEY": PEM, "CANOPY_WEB_PAT": "w"}
    assert agent_env_file.read_env_value("ace", "SIGNING_KEY", environ=environ) == PEM
    # A shell and a `NAME=value` reader see only the other variable, and no stray one from the key.
    sh = subprocess.run(["bash", "-c", '. "$0"; echo "$CANOPY_WEB_PAT|$NAME|$SIGNING_KEY"', str(out)],
                        capture_output=True, text=True, env={"PATH": os.environ["PATH"]})
    assert (sh.stdout, sh.stderr) == ("w||\n", "")
    assert [ln for ln in out.read_text().splitlines() if not ln.startswith("#")] == ["CANOPY_WEB_PAT=w"]


def test_readiness_names_a_value_no_turn_can_have(tmp_path, monkeypatch):
    rep = ap.RunnerReport(slug="ace")
    ap.RunnerPreparer._note_not_handed({"signing.pem": "s3cret", "OK": "x"}, rep)
    assert "signing.pem" in rep.detail() and "store it under a name" in rep.detail()
    assert "s3cret" not in rep.detail()
