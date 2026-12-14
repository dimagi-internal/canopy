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
    required_scopes = ("openid", "mcp:call_tool")
    rotates_refresh_token = True

    def check_hosts(self, plain: dict) -> None:
        if plain["login_host"] != "" or plain["instance_url"] != "":
            raise ProviderError("bad-host", "a Descript connection names no host of its own")

    def token_url(self, plain: dict) -> str:
        return TOKEN_URL

    def revoke_url(self, plain: dict) -> str:
        return REVOKE_URL
