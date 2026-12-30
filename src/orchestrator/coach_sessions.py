"""Who is asking a coaching turn, and the coach's ONLY way to read a person's canopy sessions.

Two checks, one on each side:
  * canopy-web enforces the person's coaching grant (`SessionReviewGrant`): the coaching agent's
    login sees a person's sessions only while they have one, and never their sensitive ones.
  * this module enforces WHO IS ASKING in this turn: the person themselves, or the agent's
    owner/admins or a scheduled run (the coaching pass). Anyone else — a colleague asking the agent
    about someone — is refused, even though the grant exists.

The coaching agent is the session's agent (``coach_canopy.agent_slug``), never a fixed name.

Who is asking comes from this turn's caller envelope, read ONLY from ``--caller <path>`` (a path
under ~/.canopy/caller/, as a slash-command prompt names it) or from canopy's own file for this
turn, ~/.canopy/caller/<turn id>.json (turn id: $CANOPY_TURN_ID, else canopy's by-task record).
There is no environment variable that points this at some other file.

The step-up path (``mine``) reads the asker's OWN sessions as them, through the same code as
``canopy act-as get`` (a read grant they approved with their passkey in this turn), and only
``/api/canopy-sessions/`` paths.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import click

from orchestrator import canopy_web, coach_canopy, provenance

PRIVILEGED = ("owner", "admin")
PROG = "canopy coach"

_UUID = re.compile(r"^[0-9a-fA-F-]{8,64}$")
#: Set from `--caller` by the CLI; the one explicit way to name an envelope.
_CALLER_ARG = ""


def set_caller(path: str) -> None:
    global _CALLER_ARG
    _CALLER_ARG = path or ""


def refuse(msg: str, prog: str = PROG):
    sys.exit(f"{prog}: REFUSED — {msg}")


def coach(prog: str = PROG) -> str:
    """The coaching agent's slug, or a clear refusal."""
    try:
        return coach_canopy.agent_slug()
    except coach_canopy.NoAgent as e:
        refuse(str(e), prog)


# ---- the caller envelope ------------------------------------------------------------------------

def caller_root() -> Path:
    """Where canopy's runner and hook leave caller envelopes (~/.canopy/caller), symlinks resolved."""
    return Path(os.path.realpath(provenance.caller_root()))


def _turn_id() -> str:
    """This turn's id: what the runner exports ($CANOPY_TURN_ID), else canopy's own by-task record
    (a laptop session, where the runner cannot set env vars)."""
    turn = os.environ.get("CANOPY_TURN_ID", "").strip()
    if not _UUID.match(turn):
        try:
            turn = str((provenance.resolve_parent() or {}).get("turn_id") or "").strip()
        except Exception:  # noqa: BLE001 — an unknown turn is an unknown caller
            turn = ""
    return turn if _UUID.match(turn) else ""


def envelope_path(explicit: str = "") -> Path | None:
    """The file to read the caller envelope from, or None when there is none.

    `explicit` (--caller) must resolve to a file under the caller root: refused otherwise, so the
    flag cannot point at a file the model wrote somewhere else. With no flag, canopy's canonical
    file for this turn. Never an environment variable naming a path (a Bash call can set one)."""
    root = caller_root()
    if explicit:
        path = Path(os.path.realpath(os.path.expanduser(explicit)))
        if path.parent != root and root not in path.parents:
            refuse(f"--caller {explicit} is not under {root} — the caller envelope is canopy's file "
                   "for this turn, not a path to choose.")
        return path
    turn = _turn_id()
    return root / f"{turn}.json" if turn else None


def envelope() -> dict:
    """This turn's caller envelope — canopy's word on who asked. {} when none can be read, which
    every check treats as an unknown caller. A file whose own `turn_id` is not the id in its name
    is not canopy's file for that turn and reads as none."""
    path = envelope_path(_CALLER_ARG)
    if path is None:
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(doc, dict):
        return {}
    named = str(doc.get("turn_id") or "")
    if named and named != path.stem:
        return {}
    return doc


def asker(env: dict) -> "tuple[str, str]":
    """(kind, email) of who asked; kind is 'privileged', 'person' or 'unknown'. A turn the coaching
    pass dispatched for one person answers to that person alone: canopy-web's `reads_for`."""
    scoped = str((env.get("reads_for") or {}).get("email") or "").lower()
    if scoped:
        return "person", scoped
    who = env.get("who") or {}
    email = ((who.get("user") or {}).get("email") or "").lower()
    if who.get("kind") == "system" or env.get("relationship") in PRIVILEGED:
        return "privileged", email
    if who.get("kind") == "user" and email:
        return "person", email
    return "unknown", email


def cannot_hand_off() -> str:
    """Why this turn's coaching pass can hand nobody to a turn of their own, or "". canopy-web lets a
    turn be scoped to one person (`--reads-for`) only from one nobody stands behind, so any other
    pass would be refused at every dispatch. The envelope's `unattended` says which it is; one from a
    canopy-web without it is read as `turn_asker` reads the turn: its schedule's creator is behind it."""
    env = envelope()
    who = env.get("who") or {}
    unattended = env.get("unattended")
    if unattended is None:
        kind, person = who.get("kind"), (who.get("user") or {}).get("email")
        unattended = kind == "agent" or (kind == "system" and not person)
    if unattended and asker(env)[0] == "privileged":  # the ledger's own rule for a pass (`may_read`)
        return ""
    behind = "a schedule somebody set up" if who.get("kind") == "system" else "somebody or another agent"
    return (f"this pass was started by {behind}, and canopy-web lets a pass hand people off only when it is its "
            "agent's own, with nobody behind it, so nobody was handed off. Running it again, or from another "
            "schedule, gives the same answer; `/canopy:coach --person <email>`, asked by that person, coaches them")


def whoami() -> dict:
    """What canopy says about who is asking this turn — the same facts as the hook's summary, read
    from the envelope file. Use this instead of guessing a turn id for `who_is_asking`."""
    env = envelope()
    kind, email = asker(env)
    who = env.get("who") or {}
    return {
        "turn_id": env.get("turn_id") or _turn_id() or None,
        "asker": kind,
        "email": email or None,
        "who_kind": who.get("kind"),
        "relationship": env.get("relationship"),
        "verified": bool(env.get("verified")),
        "profile": env.get("profile"),
        "role": env.get("role"),
        "origin": (env.get("trigger") or {}).get("origin"),
        "turn_mode": (env.get("turn_mode") or {}).get("mode"),
        "envelope_found": bool(env),
    }


# ---- the rules ----------------------------------------------------------------------------------

def may_read(person: str, prog: str = PROG):
    kind, email = asker(envelope())
    if kind == "privileged" or (kind == "person" and email == person.lower()):
        return
    refuse(f"only the person themselves, or {coach(prog)}'s owner/admins or a scheduled coaching run, "
           f"may read {person}'s sessions. This turn was asked by {email or 'an unknown caller'}.", prog)


def may_review_channel(prog: str = PROG):
    """Reviewing a channel's sessions is the support sweep's: owner/admins or a scheduled run."""
    kind, email = asker(envelope())
    if kind != "privileged":
        refuse(f"only {coach(prog)}'s owner/admins or a scheduled run may read a channel's sessions "
               f"(this turn was asked by {email or 'an unknown caller'}). A person's own sessions "
               "are read with --person, under their coaching grant.", prog)


def may_act_as_asker(prog: str = PROG) -> str:
    """Step-up reads are the asker's own: act-as always acts as whoever started the turn, so this
    only needs a real, verified person — never a scheduled run or an unknown caller."""
    kind, email = asker(envelope())
    if kind == "unknown" or not email:
        refuse("no verified person is asking in this turn, so there is no one to step up as. "
               "A scheduled run reads only people with a coaching grant (--person).", prog)
    return email


# ---- reading, as the coaching agent's own login -------------------------------------------------

def _call(method: str, path: str):
    """As the coaching agent's OWN login — the one canopy-web's coaching grant names, never an
    operator's. Whose token that is, canopy decides (`coach_canopy.agent_token`)."""
    try:
        token = coach_canopy.agent_token()
    except coach_canopy.NoIdentity as refusal:
        sys.exit(f"{PROG}: {refusal}")
    try:
        return canopy_web.call(method, path, None, token=token)
    except (canopy_web.CanopyError, OSError) as e:
        sys.exit(f"{PROG}: {e}")


def coachees() -> list:
    body = _call("GET", "/api/people/session-reviewers/granted-to-me/") or {}
    return body.get("people") or []


#: canopy-web lets a scheduled run read for the PERSON who set the schedule up
#: (`turn_asker._standing_of`). An agent's own login is no person, and a schedule's creator never changes.
NO_PERSON = ("its schedule was set up by the agent's own login, so canopy-web shows it nobody's coaching permission. "
             "This says nothing about whether anyone turned coaching on. A person must set the schedule up again: in "
             "the agent's Triggers on canopy-web, or by asking the agent for it, by email or Slack as well as in a chat")


def own_email() -> str:
    """The email of the login this agent acts with, lower case."""
    return str((_call("GET", "/api/me/") or {}).get("email") or "").lower()


def no_person_behind() -> bool:
    """Is this a run canopy started for a schedule the agent's own login set up?"""
    who = envelope().get("who") or {}
    email = str((who.get("user") or {}).get("email") or "").lower()
    return who.get("kind") == "system" and bool(email) and email == own_email()


def coachee(email: str) -> dict:
    people = coachees()
    for p in people:
        if (p.get("email") or "").lower() == email.lower():
            return p
    if not people and no_person_behind():
        refuse(f"this run may read nobody's sessions: {NO_PERSON}.")
    refuse(f"{email} has no live coaching grant to {coach()} — nothing of theirs may be read. "
           "They can turn coaching on from their canopy-web settings (Who can review your sessions).")


def channel_sessions(channel: str, since: str = "", limit: int = 50) -> list:
    """The sessions in `channel` that canopy-web lets the agent's login read. Empty when no admin
    gave the agent that channel's sessions — canopy-web is the check, not this module."""
    q = f"slack_channel={channel}&state=all&limit={max(1, min(limit, 500))}"
    if since:
        q += f"&since={since}"
    return _call("GET", f"/api/canopy-sessions/?{q}") or []


def read_whole(session_id: str):
    """One session READ IN FULL as the agent's own login (see :func:`whole`)."""
    return _checked_whole(session_id, _call("GET", f"/api/canopy-sessions/{session_id}?full=true"))


def whole(fetch, session_id: str):
    """One session READ IN FULL. canopy-web returns only the last 60 messages unless asked for
    `full=true`; a coaching note built on the tail never sees what the person asked for. If
    canopy-web still says earlier messages exist, refuse rather than coach on a partial read."""
    return _checked_whole(session_id, fetch(f"/api/canopy-sessions/{session_id}?full=true"))


def direct_sessions(user_id) -> list:
    """The DIRECT sessions (the person's own Claude Code sessions with an agent: a local turn, no
    canopy session) they ticked into coaching in Settings → Learning, that this coach may read now.
    canopy-web is the check (`coaching_inclusions.included_for_coach`): anything not ticked, revoked,
    sensitive or outside the coach's reach is simply not on the list."""
    body = _call("GET", f"/api/people/session-reviewers/granted-to-me/{int(user_id)}/direct-sessions/") or {}
    return body.get("sessions") or []


def read_direct(turn_id: str) -> dict:
    """One direct session's transcript READ IN FULL, as the agent's own login, through the turn's
    bounded reading view (secrets scrubbed). A view canopy-web cut short (`truncated`) is refused,
    as a partial session read is. Only call this for a turn id on :func:`direct_sessions`."""
    d = _call("GET", f"/api/harness/turns/{turn_id}/messages") or {}
    if d.get("truncated"):
        refuse(f"direct session {turn_id}: canopy-web cut its transcript short (too many messages) — "
               "do not coach on a partial transcript; say it was not read in full.")
    return d


def _checked_whole(session_id: str, d):
    if isinstance(d, dict) and d.get("has_more_before"):
        refuse(f"session {session_id}: canopy-web still reports earlier messages after full=true — "
               "do not coach on a partial transcript; say it was not read in full.")
    return d


# ---- reading as the asker (step-up) -------------------------------------------------------------

def act_as_get(path: str):
    """GET `path` as the asker through `canopy act-as get`'s own code (never the credential file
    itself). Needs an approved read grant: `canopy act-as request --scope read` first."""
    if not path.startswith("/api/canopy-sessions/"):
        refuse(f"step-up reads are for sessions only, not {path}")
    from orchestrator import act_as_cli

    try:
        return act_as_cli.get_as_person(path)
    except click.ClickException as e:
        refuse(e.message or "no approved act-as grant — ask with `canopy act-as request --scope read` "
               "and wait for the person's passkey.")
