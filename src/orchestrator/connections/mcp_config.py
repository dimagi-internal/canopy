"""Render a turn's connection MCP manifest into a harness's own config (canopy-web docs/design/connection-mcp.md).

canopy-web generates the manifest from its one model (`GET /api/harness/runners/{rid}/turns/{tid}/connections/mcp`):
each provider MCP server the turn's agent is given, its URL, the account it acts as, and which tools are allowed.
This module only renders it; it decides nothing. A renderer per harness:

- `render_claude`: Claude Code's `--mcp-config` JSON (one `http` server per entry, its bearer supplied by
  `canopy cred connection-token <provider> --agent <slug> --mcp-headers --expect-account <label>`, which Claude
  Code re-runs at each connection and after a 401) and the `--disallowedTools` names (`mcp__<name>__<tool>`).

FAIL CLOSED. The allowed list is what holds: every tool a server answers with that is not allowed is refused,
including ones the provider added after canopy-web's catalog was taken (`live_tools`, the server's own
`tools/list`). A server is left out when its tools cannot be listed, when a name in it is not a plain tool name,
when its provider has no token staged on this box, or when the staged token is another account's than the
manifest's (the classes were decided for that account). The headers helper repeats the account check each time.
"""
from __future__ import annotations

import re
import shlex
from typing import Callable, Mapping, Optional

#: Server and tool names canopy-web may send; anything else never reaches a config or an argv.
_NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_TOOL = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,127}")


def _names(value) -> Optional[list[str]]:
    """The tool names, or None when any is not a plain name (the server is then left out, not half-refused)."""
    if not isinstance(value, list) or not all(isinstance(t, str) and _TOOL.fullmatch(t) for t in value):
        return None
    return list(value)


def _entries(manifest: dict, staged: Mapping[str, str]) -> list[dict]:
    out = []
    for s in (manifest or {}).get("servers") or []:
        if not isinstance(s, dict):
            continue
        name, provider, url, label = s.get("name"), s.get("provider"), s.get("url"), s.get("account_label")
        if not (isinstance(name, str) and _NAME.fullmatch(name) and isinstance(provider, str)
                and _NAME.fullmatch(provider) and isinstance(url, str) and url.startswith("https://")
                and isinstance(label, str)):
            continue
        if provider not in staged or staged[provider] != label:
            continue
        allowed, denied = _names(s.get("allowed_tools") or []), _names(s.get("denied_tools") or [])
        if allowed is None or denied is None:
            continue
        out.append({"name": name, "provider": provider, "url": url, "label": label, "allowed": allowed,
                    "denied": denied})
    return out


def headers_command(provider: str, slug: str, account_label: str, cli: str = "canopy") -> str:
    return " ".join(shlex.quote(a) for a in (cli, "cred", "connection-token", provider, "--agent", slug,
                                             "--mcp-headers", "--expect-account", account_label))


def render_claude(manifest: dict, slug: str, staged: Mapping[str, str], *, cli: str = "canopy",
                  live_tools: Optional[Callable[[str], Optional[list[str]]]] = None) -> tuple[dict, list[str]]:
    """(the `--mcp-config` object, the `--disallowedTools` names) for Claude Code. `staged` maps each provider
    whose token this box staged for the turn to that token's account label. `live_tools(url)` lists the
    server's tools as it answers now (None: cannot tell, and the server is left out)."""
    servers, disallowed = {}, []
    for e in _entries(manifest, staged):
        refused = set(e["denied"])
        if live_tools is not None:
            live = live_tools(e["url"])
            if live is None or any(not (isinstance(t, str) and _TOOL.fullmatch(t)) for t in live):
                continue  # cannot refuse what we cannot name: no server rather than a hole
            refused |= set(live)
        refused -= set(e["allowed"])
        servers[e["name"]] = {"type": "http", "url": e["url"],
                              "headersHelper": headers_command(e["provider"], slug, e["label"], cli)}
        disallowed += [f"mcp__{e['name']}__{t}" for t in sorted(refused)]
    return {"mcpServers": servers}, disallowed
