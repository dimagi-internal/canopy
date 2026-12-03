"""The env files canopy writes read back the same from a shell and from every small parser."""
import json
import shutil
import subprocess

import pytest

from orchestrator import agent_env_file, agent_prepare, cred_cli

VALUES = {
    "PLAIN": "ace@example.com",
    "URL": "https://x.example/a?b=1&c=2",
    "SPACES": "FlyV1 fm2_abc=,fm2_d",
    "SYMBOLS": 'p!a ss&$HOME#y`z`|"q"',
    "APOSTROPHE": "it's here",
    "BACKSLASH": "a\\b c",
    "EQUALS_FIRST": "=ls",
    "EMPTY": "",
    "JSON": json.dumps({"k": "a b", "pem": "-----X\nY\n"}),
    "JSON_APOSTROPHE": json.dumps({"note": "it's $5"}),
}


def _same(name, got):
    if name == "JSON_APOSTROPHE":
        return json.loads(got) == json.loads(VALUES[name])
    return got == VALUES[name]


def _one_pair(text):
    """The rule of every agent's bin/_env.py: take one matching outer pair, keep the rest."""
    out = {}
    for line in text.splitlines():
        if "=" not in line or line.startswith("#"):
            continue
        k, v = line.split("=", 1)
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
            v = v[1:-1]
        out[k] = v
    return out


def _written(tmp_path, how):
    if how == "from_values":
        out = tmp_path / ".eva" / ".env"
        cred_cli.write_env_from_values("eva", out, VALUES)
        return out
    prep = agent_prepare.RunnerPreparer.__new__(agent_prepare.RunnerPreparer)
    return prep._transient_env("eva", VALUES)


@pytest.mark.parametrize("how", ["from_values", "transient"])
@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_sourcing_prints_nothing_and_gives_the_values(tmp_path, monkeypatch, how, shell):
    if not shutil.which(shell):
        pytest.skip(f"no {shell} here")
    monkeypatch.setenv("CANOPY_TURN_ENV_ROOT", str(tmp_path / "t"))
    f = _written(tmp_path, how)
    for name in VALUES:
        r = subprocess.run([shell, "-c", f'. "$0"; printf %s "${name}"', str(f)],
                           capture_output=True, text=True)
        assert r.stderr == "" and _same(name, r.stdout), name


@pytest.mark.parametrize("how", ["from_values", "transient"])
def test_parsers_read_the_same_values(tmp_path, monkeypatch, how):
    f = _written(tmp_path, how)
    got = _one_pair(f.read_text())
    monkeypatch.setenv("CANOPY_AGENT_ENV_FILE", str(f))
    monkeypatch.setenv("CANOPY_AGENT", "eva")
    for name in VALUES:
        assert _same(name, got[name]), name
        assert _same(name, agent_env_file.read_env_value("eva", name)), name


def test_safe_values_stay_bare_and_unquotable_ones_are_left_for_parsers():
    assert cred_cli._env_line("T", "ghp_Ab1-_.:/@%+=,x") == "T=ghp_Ab1-_.:/@%+=,x"
    assert cred_cli._env_line("T", "") == "T="
    assert cred_cli._env_line("T", "it's $5") == "T=it's $5"
    assert cred_cli._env_line("T", "a b\\") == "T=a b\\"
