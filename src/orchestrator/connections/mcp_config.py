"""Render a turn's connection MCP manifest into a harness's own config (canopy-web docs/design/connection-mcp.md).

canopy-web generates the manifest from its one model (`GET /api/harness/runners/{rid}/turns/{tid}/connections/mcp`):
each provider MCP server the turn's agent is given, its URL, and which tools are allowed or denied. This module only
renders it; it decides nothing. A renderer per harness, each a pure function of the manifest:

- `render_claude`: Claude Code's `--mcp-config` JSON (one `http` server per entry, its bearer supplied by
  `canopy cred connection-token <provider> --agent <slug> --mcp-headers`, which Claude Code re-runs at each
  connection and after a 401) and the `--disallowedTools` names (`mcp__<name>__<tool>`).

A server whose provider has no staged token on this box is left out: its headers helper could only fail.
"""
from __future__ import annotations

import re
import shlex
from typing import Iterable

#: Server and tool names canopy-web may send; anything else never reaches a config or an argv.
_NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_TOOL = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,127}")


def _entries(manifest: dict, staged: Iterable[str]) -> list[dict]:
    staged = set(staged)
    out = []
    for s in (manifest or {}).get("servers") or []:
        if not isinstance(s, dict):
            continue
        name, provider, url = s.get("name"), s.get("provider"), s.get("url")
        if not (isinstance(name, str) and _NAME.fullmatch(name) and isinstance(provider, str)
                and _NAME.fullmatch(provider) and isinstance(url, str) and url.startswith("https://")):
            continue
        if provider not in staged:
            continue
        denied = [t for t in s.get("denied_tools") or [] if isinstance(t, str) and _TOOL.fullmatch(t)]
        out.append({"name": name, "provider": provider, "url": url, "denied": denied})
    return out


def headers_command(provider: str, slug: str, cli: str = "canopy") -> str:
    return " ".join(shlex.quote(a) for a in (cli, "cred", "connection-token", provider, "--agent", slug,
                                             "--mcp-headers"))


def render_claude(manifest: dict, slug: str, staged: Iterable[str], *, cli: str = "canopy") -> tuple[dict, list[str]]:
    """(the `--mcp-config` object, the `--disallowedTools` names) for Claude Code."""
    servers, disallowed = {}, []
    for e in _entries(manifest, staged):
        servers[e["name"]] = {"type": "http", "url": e["url"], "headersHelper": headers_command(e["provider"], slug, cli)}
        disallowed += [f"mcp__{e['name']}__{t}" for t in e["denied"]]
    return {"mcpServers": servers}, disallowed
