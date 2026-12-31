"""Where an agent's resolved env lives: ``$CANOPY_AGENT_ENV_FILE`` first, else ``~/.<slug>/.env``.

A runner that keeps secrets off disk (canopy-web runner isolation units, spec §4) writes
each turn's values to a tmpfs file (``/run/canopy/<uid>/<turn>/env``, 0600) that is gone
when the turn ends, and hands the turn its path as ``CANOPY_AGENT_ENV_FILE``. Every reader
of an agent's env asks :func:`agent_env_path` so it finds that file first. It has to stay a
FILE (not just process env): Claude Code strips secret variables before an MCP
``headersHelper`` runs, so the helper reads the agent's PAT from disk.

The turn file belongs to ONE agent: the turn's (``$CANOPY_AGENT_SLUG`` / ``$CANOPY_AGENT``).
A reader asking for a different slug never gets it — it gets that slug's legacy path, as
before. A named file that does not exist (yet) also falls back to the legacy path, so a
runner on older code, or a turn whose file was never written, behaves exactly as today.

A value with line breaks (a PEM key) does not fit ``NAME=value``, and the file's other readers
(shells, each agent's ``bin/_env.py``) go line by line. It is written as ONE comment line they
skip, ``#canopy:multiline {"name": ..., "value": ...}`` (:func:`multiline_line`), which
:func:`turn_env_values` and :func:`read_env_value` read back exactly. canopy-web's
``runner/ec2/cloud_runner.py`` writes and reads the same line: change both together.

A value named in :data:`READ_ON_USE` is in neither: it opens other agents' accounts, so no
session holds it until the one command that uses it reads it (:func:`on_use_value`). A runner
hands it over in a second file, ``$CANOPY_ON_USE_FILE``, written the same way; elsewhere the
command reads the vault. canopy-web's ``runner/ec2/cloud_runner.py`` names the same values:
change both together.

Writers (``canopy cred env`` without ``--out``, ``cred sync``, the SessionStart hook) never
write the turn file: the runner owns it.

stdlib only.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Mapping, Optional

ENV_VAR = "CANOPY_AGENT_ENV_FILE"
#: The file that holds this turn's :data:`READ_ON_USE` values, and only those.
ON_USE_VAR = "CANOPY_ON_USE_FILE"
#: Values no environment and no env file holds: each opens accounts beyond the agent's own.
READ_ON_USE = frozenset({"GOOGLE_PROVISIONER_KEY"})
#: Starts the comment line that holds one value with line breaks.
MULTILINE_MARK = "#canopy:multiline "
#: What this turn's vaults hold but the runner could not hand it: names and reasons, never a value.
GAPS_VAR = "CANOPY_VAULT_GAPS"
#: The variables that name the turn's agent (strongest first), as cred_cli / gating_guard.
AGENT_VARS = ("CANOPY_AGENT_SLUG", "CANOPY_AGENT")


def is_multiline(value: str) -> bool:
    """Would ``value`` span lines for any reader of the file (every break `str.splitlines` knows)?"""
    return bool(value) and value.splitlines() != [value]


def multiline_line(name: str, value: str) -> str:
    """The one comment line that carries ``value``, line breaks and all."""
    return MULTILINE_MARK + json.dumps({"name": name, "value": value})


def read_multiline(line: str) -> Optional[tuple]:
    """``(name, value)`` from a :func:`multiline_line`, or None for any other line."""
    if not line.startswith(MULTILINE_MARK):
        return None
    try:
        doc = json.loads(line[len(MULTILINE_MARK):])
        name, value = doc["name"], doc["value"]
    except (ValueError, KeyError, TypeError):
        return None
    return (name, value) if isinstance(name, str) and isinstance(value, str) else None


def legacy_env_path(slug: str, home: Optional[Path] = None) -> Path:
    """``~/.<slug>/.env`` — where every agent's env lived before per-turn files."""
    return (home or Path.home()) / f".{slug}" / ".env"


def turn_env_file(slug: str, environ: Optional[Mapping[str, str]] = None) -> Optional[Path]:
    """``$CANOPY_AGENT_ENV_FILE`` when it is set, names an existing file, and this session's
    agent is ``slug`` (or the session names no agent); else None."""
    env = os.environ if environ is None else environ
    raw = (env.get(ENV_VAR) or "").strip()
    if not raw or not slug:
        return None
    for var in AGENT_VARS:
        owner = (env.get(var) or "").strip().lower()
        if owner:
            if owner != slug.lower():
                return None
            break
    path = Path(raw).expanduser()
    return path if path.is_file() else None


def agent_env_path(slug: str, home: Optional[Path] = None,
                   environ: Optional[Mapping[str, str]] = None) -> Path:
    """The env file to READ for agent ``slug``: the turn's file, else the legacy home."""
    return turn_env_file(slug, environ) or legacy_env_path(slug, home)


def read_env_value(slug: str, key: str, home: Optional[Path] = None,
                   environ: Optional[Mapping[str, str]] = None) -> str:
    """``key`` out of the agent's env file (see :func:`agent_env_path`), or ""."""
    try:
        text = agent_env_path(slug, home, environ).read_text(encoding="utf-8")
    except OSError:
        return ""
    for line in text.splitlines():
        line = line.strip()
        multi = read_multiline(line)
        if multi is not None and multi[0] == key:
            return multi[1]
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if line.startswith(f"{key}="):
            return line.partition("=")[2].strip().strip('"').strip("'")
    return ""


def on_use_value(name: str, environ: Optional[Mapping[str, str]] = None) -> str:
    """``name`` out of this turn's ``$CANOPY_ON_USE_FILE``, or "" (no such file or value)."""
    env = os.environ if environ is None else environ
    raw = (env.get(ON_USE_VAR) or "").strip()
    if not raw:
        return ""
    try:
        return _parse(Path(raw).read_text(encoding="utf-8")).get(name, "")
    except OSError:
        return ""


def turn_env_values(slug: str, environ: Optional[Mapping[str, str]] = None) -> Optional[dict]:
    """Every ``{NAME: value}`` in this turn's env file, or None when the turn has none for
    ``slug`` (:func:`turn_env_file`). One matching outer quote pair is taken off and the rest
    kept, as `cred_cli._env_line` writes it."""
    path = turn_env_file(slug, environ)
    if path is None:
        return None
    try:
        return _parse(path.read_text(encoding="utf-8"))
    except OSError:
        return None


def _parse(text: str) -> dict:
    """Every ``{NAME: value}`` in an env file's text."""
    out = {}
    for line in text.splitlines():
        multi = read_multiline(line.strip())
        if multi is not None:
            out[multi[0]] = multi[1]
            continue
        line = line.strip().removeprefix("export ").strip()
        name, eq, value = line.partition("=")
        if not eq or not name or name.startswith("#"):
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[name.strip()] = value
    return out
