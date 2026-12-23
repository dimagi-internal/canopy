"""An agent's stored canopy login, signed for by this machine.

The stored login (`CANOPY_WEB_PAT` in ``~/.<slug>/.env``) is a bearer token: a copy works
anywhere. Work outside a turn (a script, cron, an MCP connection) trades it, with a proof
from this machine's approved device key, for a login canopy-web issues to THIS machine for
12 hours (`POST /api/agents/{slug}/machine-login`). canopy-web can require that trade per
agent; until it does, any miss here (no approved key, an older canopy-web, no answer) returns
"" and the caller uses the stored login as before.

Answers are cached per agent (0600), refusals for `REFUSED_TTL`. The cache is tied to the
stored login and the server it was traded at, so a rotated login is traded again. Opt out
with the turn login's switch: ``CANOPY_TURN_AGENT_TOKEN=0``.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from typing import Optional

from orchestrator import turn_agent_token

_SLUG = re.compile(r"^[a-z0-9][a-z0-9_-]*$", re.I)
#: How long a refusal is remembered, so a script does not ask on every call.
REFUSED_TTL = 900


def _key(slug: str) -> str:
    return f"machine-{slug.lower()}"


def _tie(stored: str, base: str) -> str:
    return hashlib.sha256(f"{base}\n{stored}".encode()).hexdigest()


def resolve(slug: str, stored: str, *, base_url: Optional[str] = None, transport=None,
            now=time.time) -> str:
    """The login this machine signed for as agent ``slug``, or "" (use ``stored`` itself).
    Never raises."""
    if not stored or not _SLUG.match(slug or ""):
        return ""
    if os.environ.get("CANOPY_TURN_AGENT_TOKEN", "1").strip() == "0":
        return ""
    try:
        return _resolve(slug, stored, base_url, transport, now())
    except Exception:  # noqa: BLE001 — identity lookup must never crash a call
        return ""


def forget(slug: str) -> None:
    """Drop the cached login, for one canopy-web refuses (its key was revoked)."""
    try:
        turn_agent_token._cache_path(_key(slug)).unlink()
    except OSError:
        pass


def _resolve(slug: str, stored: str, base_url, transport, now: float) -> str:
    from orchestrator import canopy_web, device_key, provenance

    if turn_agent_token.refusal(slug) or turn_agent_token.miss_code(slug) == "turn-token-refused-409":
        return ""  # canopy-web gives this turn no login of the agent's: do not get one here
    base = canopy_web.resolve_base_url(base_url)
    tie = _tie(stored, base)
    try:
        doc = json.loads(turn_agent_token._cache_path(_key(slug)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        doc = {}
    if isinstance(doc, dict) and doc.get("tie") == tie:
        if doc.get("token") and float(doc.get("exp") or 0) - now > turn_agent_token.RENEW_SECONDS:
            return str(doc["token"])
        if now < float(doc.get("refused_until") or 0):
            return ""
    path = f"/api/agents/{slug}/machine-login"
    proof = device_key.proof_headers("POST", base + path)
    if not proof:
        return ""  # no approved key here; nothing to remember, it costs no request
    status, text = (transport or canopy_web.urllib_transport)(
        "POST", base + path,
        {**provenance.provenance_headers(), "Authorization": f"Bearer {stored}",
         "Content-Type": "application/json", **proof}, None)
    body = json.loads(text) if 200 <= status < 300 and text.strip() else {}
    token = str(body.get("token") or "") if isinstance(body, dict) else ""
    if not token or body.get("agent_slug") != slug:
        turn_agent_token._write_cache(_key(slug), {"tie": tie, "refused_until": now + REFUSED_TTL,
                                                   "status": status})
        return ""
    turn_agent_token._write_cache(_key(slug), {"tie": tie, "token": token,
                                               "exp": turn_agent_token._expires(body.get("expires_at"))})
    return token
