"""`canopy coach` — any agent can coach: read a person's canopy sessions under their coaching grant,
keep a references-only ledger of notes, and record anonymous friction patterns.

The coaching agent is the session's agent (``$CANOPY_AGENT`` / ``$CANOPY_AGENT_SLUG``, the
dispatched turn's agent, the cwd's agent repo); every command refuses when there is none. It reads
canopy-web as that agent's own login (``canopy_web.resolve_token``, strict), never the operator's.

    canopy coach [--caller PATH] whoami | coachees [--me] | list --person P [--since D] [--limit N]
                 | read SESSION --person P
                 | channel list --channel C [--since D] [--limit N] | channel read SESSION --channel C
                 | mine list [--since D] [--limit N] | mine read SESSION
    canopy coach ledger ...     (coach_ledger.py)
    canopy coach friction ...   (coach_friction.py)

Who may do what (the asker is read from the turn's caller envelope, `coach_sessions.py`):
  * a person's sessions and record: that person, the agent's owner/admins, or a scheduled run;
  * a Slack channel's sessions: owner/admins or a scheduled run (canopy-web limits which channels);
  * `mine`: only the verified person asking, reading their own sessions as themselves through
    `canopy act-as get`'s code (a read grant they approved in this turn), only session paths.
A read is a whole session (`full=true`); one canopy-web still reports as partial is refused.
`list`/`read --person` also cover the person's DIRECT sessions (their own Claude Code sessions with an
agent; `kind: direct`, id = the turn id): only those they included in coaching and canopy-web lists for
this coach, read through the turn's bounded messages view and refused when it is cut short. `mine`
does not cover direct sessions: their person-side route answers only the person, never an act-as token.
"""
from __future__ import annotations

import json

import click

from orchestrator import coach_sessions as sessions
from orchestrator.coach_friction import friction_group
from orchestrator.coach_ledger import caller_option, ledger_group

LIST_KEYS = ("id", "title", "created_at", "last_activity_at", "updated_at", "source", "repo", "agent")
CHANNEL_KEYS = ("id", "title", "opening", "created_at", "last_activity_at", "origin", "agent_slug")


def _emit(doc) -> None:
    click.echo(json.dumps(doc, indent=2, default=str))


def _limit(n: int) -> int:
    return max(1, min(n, 500))


@click.group("coach")
@caller_option
def coach_group():
    """Coach people on how they use canopy, as the session's agent.

    \b
    Reads a person's sessions only under their coaching grant to this agent (canopy-web's check)
    and only when the person themselves, the agent's owner/admins or a scheduled run is asking
    (this command's check, from the turn's caller envelope). --caller PATH names that envelope
    and must be under ~/.canopy/caller/; it is accepted here or on any subcommand."""


@coach_group.command("whoami")
@caller_option
def whoami_cmd():
    """What canopy says about who is asking this turn (anyone may ask) (JSON)."""
    _emit(sessions.whoami())
    return 0


@coach_group.command("coachees")
@caller_option
@click.option("--me", is_flag=True, help="Only: is the person asking on it?")
def coachees_cmd(me):
    """Everyone who granted this agent coaching (owner/admins or a scheduled run); with --me, or for
    anyone else, only whether the asker is on it (JSON)."""
    sessions.coach()
    kind, email = sessions.asker(sessions.envelope())
    people = sessions.coachees()
    if me or kind != "privileged":
        on = any((p.get("email") or "").lower() == email for p in people) if email else False
        click.echo(json.dumps({"email": email, "coaching": on}))
    else:
        _emit([{k: p.get(k) for k in ("email", "display_name", "granted_at")} for p in people])
    return 0


def _person_rows(person: str, since: str, limit: int) -> "tuple[dict, list]":
    """(their roster entry, their canopy sessions) — after the asker and grant checks."""
    sessions.coach()
    sessions.may_read(person)
    who = sessions.coachee(person)
    q = f"of_user={who['user_id']}&state=all&limit={_limit(limit)}"
    if since:
        q += f"&since={since}"
    return who, sessions._call("GET", f"/api/canopy-sessions/?{q}") or []


def _session_row(r: dict) -> dict:
    return {"kind": "session", **{k: r.get(k) for k in LIST_KEYS}}


def _direct_row(d: dict) -> dict:
    """A direct session (a local turn) in a session row's keys, so a caller reading `id`, `title` and
    the dates needs no second shape; `kind` says which it is, and `read` takes either id."""
    return {"kind": "direct", "id": str(d.get("turn_id") or ""), "title": d.get("title") or "",
            "created_at": d.get("started_at"), "last_activity_at": d.get("last_activity_at"),
            "updated_at": d.get("last_activity_at"), "source": "direct", "repo": d.get("folder") or None,
            "agent": d.get("agent"), "status": d.get("status")}


def _direct_rows(who: dict, since: str) -> list:
    """The direct sessions they included in coaching that canopy-web lists for this coach, active on or
    after `since` (the route takes no date, so the filter is here)."""
    rows = [_direct_row(d) for d in sessions.direct_sessions(who["user_id"])]
    return [r for r in rows if not since or str(r.get("last_activity_at") or "")[:10] >= since]


@coach_group.command("list")
@caller_option
@click.option("--person", required=True, metavar="EMAIL")
@click.option("--since", default="", help="YYYY-MM-DD.")
@click.option("--limit", type=int, default=50, show_default=True, help="1-500.")
def list_cmd(person, since, limit):
    """A person's sessions this agent may read (ids, titles, dates), latest activity first: their canopy
    sessions (`kind: session`) and the direct sessions they included in coaching (`kind: direct`) (JSON)."""
    who, rows = _person_rows(person, since, limit)
    merged = [_session_row(r) for r in rows] + _direct_rows(who, since)
    merged.sort(key=lambda r: str(r.get("last_activity_at") or r.get("created_at") or ""), reverse=True)
    _emit(merged[:_limit(limit)])
    return 0


@coach_group.command("read")
@caller_option
@click.argument("session_id")
@click.option("--person", required=True, metavar="EMAIL")
def read_cmd(session_id, person):
    """One of a person's sessions, read in full (refuses a partial transcript) (JSON). A direct session
    is read only when it is on the list canopy-web gives this coach for them."""
    who, rows = _person_rows(person, "", 500)
    if any(str(r.get("id")) == session_id for r in rows):
        doc = sessions.read_whole(session_id)
        _emit({"kind": "session", **doc} if isinstance(doc, dict) else doc)
        return 0
    direct = next((r for r in _direct_rows(who, "") if r["id"] == session_id), None)
    if direct is None:
        sessions.refuse(f"session {session_id} is not one of {person}'s sessions {sessions.coach()} may read "
                        "(widen --since on `list` if it is older; a direct session is readable only once "
                        "they include it in coaching, in Settings → Learning).")
    body = sessions.read_direct(session_id)
    _emit({**direct, "messages": body.get("messages") or [], "truncated": False})
    return 0


@coach_group.group("channel")
@caller_option
def channel_group():
    """The sessions in a Slack channel an admin gave this agent to review (owner/admins or a
    scheduled run; canopy-web limits what the agent's login sees to those channels)."""


@channel_group.command("list")
@caller_option
@click.option("--channel", required=True, metavar="C-ID")
@click.option("--since", default="", help="YYYY-MM-DD.")
@click.option("--limit", type=int, default=50, show_default=True, help="1-500.")
def channel_list_cmd(channel, since, limit):
    """The channel's sessions this agent may review (JSON)."""
    sessions.coach()
    sessions.may_review_channel()
    rows = sessions.channel_sessions(channel, since, limit)
    _emit([{k: r.get(k) for k in CHANNEL_KEYS} for r in rows])
    return 0


@channel_group.command("read")
@caller_option
@click.argument("session_id")
@click.option("--channel", required=True, metavar="C-ID")
def channel_read_cmd(session_id, channel):
    """One of the channel's sessions, read in full (JSON)."""
    agent = sessions.coach()
    sessions.may_review_channel()
    rows = sessions.channel_sessions(channel, "", 500)
    if not any(str(r.get("id")) == session_id for r in rows):
        sessions.refuse(f"session {session_id} is not one of the sessions in {channel} that {agent} may "
                        "review — an admin gives the agent a channel's sessions on the Slack settings page.")
    _emit(sessions.read_whole(session_id))
    return 0


@coach_group.group("mine")
@caller_option
def mine_group():
    """STEP-UP: the person asking reads THEIR OWN sessions, as themselves, under a read-only
    `canopy act-as` grant they approved with their passkey in this turn. No standing coaching grant
    needed. Only the asker, only GET, only sessions."""


def _mine_rows(since: str, limit: int) -> list:
    sessions.coach()
    sessions.may_act_as_asker()
    q = f"state=all&limit={_limit(limit)}"
    if since:
        q += f"&since={since}"
    return sessions.act_as_get(f"/api/canopy-sessions/?{q}") or []


@mine_group.command("list")
@caller_option
@click.option("--since", default="", help="YYYY-MM-DD.")
@click.option("--limit", type=int, default=50, show_default=True, help="1-500.")
def mine_list_cmd(since, limit):
    """Your own recent sessions (JSON)."""
    _emit([{k: r.get(k) for k in LIST_KEYS} for r in _mine_rows(since, limit)])
    return 0


@mine_group.command("read")
@caller_option
@click.argument("session_id")
def mine_read_cmd(session_id):
    """One of your own sessions, read in full (JSON)."""
    rows = _mine_rows("", 500)
    if not any(str(r.get("id")) == session_id for r in rows):
        sessions.refuse(f"session {session_id} is not in your recent sessions (widen --limit on `list`).")
    _emit(sessions.whole(sessions.act_as_get, session_id))
    return 0


coach_group.add_command(ledger_group)
coach_group.add_command(friction_group)
