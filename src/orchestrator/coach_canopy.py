"""Coaching's identity and its best-effort canopy-web calls: who the coach is, and three routes.

The coach is the SESSION's agent, never a name written here: :func:`agent_slug` is
``canopy_web.agent_context_slug()`` (``$CANOPY_AGENT`` / ``$CANOPY_AGENT_SLUG``, the dispatched
turn's agent, the cwd's agent repo) and every ``canopy coach`` command refuses when there is none.
Whose token it signs in with is canopy's rule, not this file's: ``canopy_web.resolve_token(None,
agent_strict=True)`` (the turn's login, a person's own in a local turn, the agent's stored PAT while
one exists; never the operator's workbench-token). Asked once per process.

The best-effort routes (:func:`facts`, :func:`read_state`, :func:`write_state`):

  * POST /api/coaching/facts/ — a closed kind and ids, for analytics. Never free text.
  * GET and PUT /api/agents/<slug>/state-document — the backup of the agent's coaching ledger.
  * GET /api/people/session-reviewers/granted-to-me/ — to turn an email into the id a fact names.

Each has a short timeout (``canopy_web.timed_transport``), and any failure comes back as a value,
never an exception or an exit: a fact must never block a note. No subprocess, no GitHub, no other
route (``tests/test_coach_canopy.py`` pins it).
"""
from __future__ import annotations

import json
import re

from orchestrator import canopy_web, provenance

TIMEOUT_SECONDS = 5
FACTS = "/api/coaching/facts/"
ROSTER = "/api/people/session-reviewers/granted-to-me/"

#: No answer at all: no login on this box, the network, a timeout, or an unreadable reply.
UNREACHED = 0

NOTE_ID = re.compile(r"^n-[0-9a-f]{8}$")
FINDING_ID = re.compile(r"^f-[0-9a-f]{8}$")


class NoAgent(RuntimeError):
    """This session works for no agent, so there is no coach."""


class NoIdentity(RuntimeError):
    """No canopy-web identity for the coaching agent here; the message says why."""


# ---- identity -----------------------------------------------------------------------------------

def agent_slug() -> str:
    """The agent doing the coaching: the session's own. Raises NoAgent when there is none."""
    slug = canopy_web.agent_context_slug()
    if not slug:
        raise NoAgent("this session works for no agent, so there is no coach. Run it in an agent's "
                      "turn (or set CANOPY_AGENT to the agent's slug in its repo).")
    return slug


#: canopy's answer, asked once per process: a token, or the refusal.
_TOKEN: list = []


def reset_identity() -> None:
    """Test seam: forget the answer this process got."""
    _TOKEN.clear()


def agent_token() -> str:
    """The canopy-web token the coach acts with. A refusal is final (raises NoIdentity)."""
    if not _TOKEN:
        try:
            agent_slug()
            _TOKEN.append(canopy_web.resolve_token(None, agent_strict=True))
        except (NoAgent, RuntimeError) as refusal:  # AgentIdentityError, ScopedSessionError
            _TOKEN.append(NoIdentity(f"no canopy-web identity for the coaching agent here: {refusal}"))
    answer = _TOKEN[0]
    if isinstance(answer, NoIdentity):
        raise answer
    return answer


# ---- the best-effort routes ---------------------------------------------------------------------

def state_path() -> str:
    return f"/api/agents/{agent_slug()}/state-document"


def _routes() -> frozenset:
    state = state_path()
    return frozenset({("POST", FACTS), ("GET", ROSTER), ("GET", state), ("PUT", state)})


def _call(method: str, path: str, body: dict | None = None) -> "tuple[int, dict | None]":
    """(status, parsed body). Refuses any route not listed above; never raises otherwise."""
    try:
        allowed = _routes()
    except NoAgent:
        return UNREACHED, None
    if (method, path) not in allowed:
        raise ValueError(f"{method} {path} is not a route coaching may call")
    try:
        try:
            token = agent_token()
        except NoIdentity:
            return UNREACHED, None
        headers = {**provenance.provenance_headers(), "Authorization": f"Bearer {token}",
                   "Content-Type": "application/json"}
        data = json.dumps(body).encode("utf-8") if body is not None else None
        transport = canopy_web.timed_transport(TIMEOUT_SECONDS)
        status, text = transport(method, canopy_web.resolve_base_url(None) + path, headers, data)
        return status, _parsed(text)
    except Exception:  # noqa: BLE001 — every failure here is "no answer"; a note must still go
        return UNREACHED, None


def _parsed(raw: str) -> dict | None:
    try:
        doc = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


# ---- facts --------------------------------------------------------------------------------------

def person_id(email: str) -> int | None:
    """Their canopy id, if this turn may see their live coaching grant."""
    status, body = _call("GET", ROSTER)
    if status != 200 or not body:
        return None
    for person in body.get("people") or []:
        if (person.get("email") or "").lower() == email.lower():
            return person.get("user_id")
    return None


def note_sent(email: str, note_id: str, note_type: str) -> bool:
    who = person_id(email)
    return who is not None and _fact({"kind": "coaching.note_sent", "ref": note_id, "person_id": who,
                                      "note_type": note_type})


def reply(email: str, note_id: str, status: str) -> bool:
    who = person_id(email)
    return who is not None and _fact({"kind": "coaching.reply", "ref": note_id, "person_id": who,
                                      "reply": status})


def finding_routed(finding_id: str, finding_type: str) -> bool:
    """A friction pattern has no one in it, so this has no person. Its `pattern-id` is not sent
    either: a slug a model wrote, which nothing checks for a name, is text."""
    return _fact({"kind": "coaching.finding_routed", "ref": finding_id, "finding_type": finding_type})


def _fact(body: dict) -> bool:
    status, _ = _call("POST", FACTS, body)
    return status == 200


# ---- the ledger's backup ------------------------------------------------------------------------

def read_state() -> "tuple[int, dict | None]":
    try:
        return _call("GET", state_path())
    except NoAgent:
        return UNREACHED, None


def write_state(expected_version: int, document: dict) -> "tuple[int, dict | None]":
    try:
        return _call("PUT", state_path(), {"expected_version": expected_version, "document": document})
    except NoAgent:
        return UNREACHED, None
