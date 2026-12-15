"""Descript (its MCP server): fixed endpoints, so a plaintext naming any host is refused.
A refresh may rotate the refresh token. The access token goes to
``https://api.descript.com/v2/mcp`` as a bearer."""
from __future__ import annotations

from orchestrator.connections.providers import base
from orchestrator.connections.providers.base import ProviderError

TOKEN_URL = "https://auth.descript.com/v1/oauth2/token"
REVOKE_URL = "https://auth.descript.com/v1/oauth2/revoke"


class Provider(base.Provider):
    name = "descript"
    title = "Descript"
    # None by name: Descript's token answer does not reliably list the MCP scopes; canopy-web
    # checks a new grant by calling the MCP server instead (canopy-web apps/connections/providers/descript.py).
    required_scopes = ()
    rotates_refresh_token = True

    def check_hosts(self, plain: dict) -> None:
        if plain["login_host"] != "" or plain["instance_url"] != "":
            raise ProviderError("bad-host", "a Descript connection names no host of its own")

    def token_url(self, plain: dict) -> str:
        return TOKEN_URL

    def revoke_url(self, plain: dict) -> str:
        return REVOKE_URL
