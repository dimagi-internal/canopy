"""Who owns a child session — the CLI half of canopy-web's session ownership.

Every session an agent starts as a child declares one mode (agent-core/turn.md § Spawning
sessions: managed or handoff):

  managed  the dispatching turn drives it, consumes its result and CLOSES it (or hands it off)
           before it ends.
  handoff  made for a named person to take over, with a one-line reason; the parent's duty
           ends at the handoff.

This module holds the shared click flags every child-creating command takes
(`ownership_options` / `ownership_from_flags`) and the `canopy sessions children | close |
handoff | take-over` commands. Every canopy-web call goes through `canopy_web.call`:

  GET  /api/canopy-sessions/?parent_turn=<turn>[&ownership=]   this turn's children
  GET  /api/canopy-sessions/?parent_session=<conversation>     its other turns' children
  GET  /api/harness/turns/<turn>/caller-context                a mail turn's thread session
  GET  /api/canopy-sessions/<id>/info                          who closed it, or asked for that, before
  POST /api/canopy-sessions/<id>/close                         {ok, closing, reason}
  POST /api/canopy-sessions/<id>/ownership  {ownership, handoff_to?, reason}

A close this machine relayed is remembered per turn (`~/.canopy/caller/closed-children/`): a
runner-reported session stays listed until the box deletes it, and the plugin's Stop hook
`managed_children_guard.py` must not hold the turn for a child it already closed.
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import quote, urlencode

import click

from orchestrator.agent_dispatch import DispatchError, OWNERSHIP_FIX, ownership_fields

SESSIONS_PATH = "/api/canopy-sessions/"
#: Read at call time so tests can move it. The Stop hook reads the same directory.
CLOSED_ROOT = Path.home() / ".canopy" / "caller" / "closed-children"
_UUID = re.compile(r"^[0-9a-fA-F-]{8,64}$")


# ── the flags every child-creating command takes ──────────────────────────────────────

def ownership_options(fn):
    """`--managed | --handoff [--handoff-reason TEXT] [--handoff-to EMAIL]` on a command."""
    for opt in reversed([
        click.option("--managed", is_flag=True,
                     help="You drive the session this starts: close it (`canopy sessions "
                          "close <id>`) once you have its result. Work that is still running "
                          "when your turn ends stays managed: leave it running, and the "
                          "reaper archives it once it goes quiet. Unattended background "
                          "runs are --managed. One of --managed / --handoff is required."),
        click.option("--handoff", is_flag=True,
                     help="ONLY when a PERSON must act on the session (needs "
                          "--handoff-reason saying what they must do). It becomes theirs and "
                          "sits in their attention list. Never a way to outlive your turn "
                          "or dodge the managed cap."),
        click.option("--handoff-reason", default="",
                     help="With --handoff: one line (max 300 chars), why this person."),
        click.option("--handoff-to", default="",
                     help="With --handoff: their email (default: the person this turn runs "
                          "for)."),
    ]):
        fn = opt(fn)
    return fn


def ownership_from_flags(managed: bool, handoff: bool, handoff_reason: str = "",
                         handoff_to: str = "") -> dict:
    """The payload keys for the chosen mode; a click error naming both choices otherwise.
    Called BEFORE anything is written, so a refusal leaves nothing behind."""
    if managed and handoff:
        raise click.UsageError("pick one of --managed or --handoff, not both")
    if not (managed or handoff):
        raise click.UsageError("say who owns the session this starts: " + OWNERSHIP_FIX)
    if managed and ((handoff_reason or "").strip() or (handoff_to or "").strip()):
        raise click.UsageError("--handoff-reason / --handoff-to only apply with --handoff")
    try:
        return ownership_fields("managed" if managed else "handoff",
                                handoff_to=handoff_to, handoff_reason=handoff_reason)
    except DispatchError as e:
        raise click.UsageError(str(e))


# ── reading this turn's children ──────────────────────────────────────────────────────

def current_turn_id() -> str:
    from orchestrator.provenance import resolve_parent

    try:
        return resolve_parent().get("turn_id") or ""
    except Exception:  # noqa: BLE001 — "no turn" is an answer, not a crash
        return ""


def _rows(body) -> list:
    if isinstance(body, dict):
        body = body.get("items") or body.get("results") or body.get("sessions") or []
    return [r for r in (body or []) if isinstance(r, dict)]


def is_open(row: dict) -> bool:
    return str(row.get("status") or "active").lower() not in ("archived", "closed") \
        and not row.get("archived_at")


def child_state(row: dict) -> str:
    """One word for a child: running | waiting | idle | closed."""
    if not is_open(row):
        return "closed"
    if row.get("running"):
        return "running"
    if row.get("waiting_on_you") or row.get("feed_status") == "parked":
        return "waiting"
    return "idle"


def _read_everywhere(query: str, not_read: Optional[list]) -> list:
    """The session list's rows, from every organisation the caller is in, each row once."""
    from orchestrator import canopy_web

    try:
        orgs = canopy_web.organisation_pins()
    except (canopy_web.CanopyError, RuntimeError, ValueError) as e:
        # Which organisations there are is unknown: the home one still answers, and says so.
        if not_read is not None:
            not_read.append(("any other organisation", str(e)))
        orgs = []
    if len(orgs) < 2:
        return _rows(canopy_web.call("GET", SESSIONS_PATH + "?" + query))
    rows, failed = {}, []
    pins = [ws for org in orgs for ws in org]
    for ws in pins:
        try:
            for r in _rows(canopy_web.call("GET", f"/api/w/{ws}/canopy-sessions/?{query}")):
                rows.setdefault(str(r.get("id")), r)
        except (canopy_web.CanopyError, RuntimeError) as e:
            if not_read is None:
                raise
            failed.append((ws, str(e)))
            last = e
    if len(failed) == len(pins):
        raise last
    if failed:
        not_read.extend(failed)
    return list(rows.values())


def list_children(turn_id: str, *, ownership: str = "",
                  not_read: Optional[list] = None) -> list[dict]:
    """The sessions started as children of `turn_id`, newest first as served.

    Filtered here as well as on the server: a canopy-web that ignores `parent_turn` would
    otherwise hand back every session the caller can see, and the Stop hook would hold the
    turn for sessions that are not its children.

    Asked with `state=all`, and whether a child is still open is decided HERE from what was
    written (`is_open`: status / archived_at). The list's default, `state=active`, also
    drops a DERIVED retirement: canopy-web's `staleness.unseen_q` retires a cloud-held
    session that ran on its own (auto mode, started by an agent) the moment no turn on it is
    in flight. It writes nothing; it only stops listing it. That is every auto-mode managed
    child on a cloud box: asked that way, the parent would stop seeing it the instant it
    finished, and the Stop hook would never ask for the close agent-core/turn.md requires
    (`canopy sessions smoke` step f checks it). The parent's question is "what did I start
    that nobody has closed", not "what would the open-sessions list show".

    Every ORGANISATION the caller is in is read: a turn may dispatch into another one, and a
    flat list answers from the home organisation alone, so that child was "no child sessions".
    A workspace that could not be read is put in ``not_read`` as ``(slug, why)``; without that
    list, it raises."""
    q = {"parent_turn": turn_id, "state": "all"}
    if ownership:
        q["ownership"] = ownership
    rows = _read_everywhere(urlencode(q), not_read)
    out = [r for r in rows if str(r.get("parent_turn_id") or "").lower() == turn_id.lower()]
    if ownership:
        out = [r for r in out if str(r.get("ownership") or "") == ownership]
    return out


def conversation_ids(turn_id: str, turn: dict, read) -> list[str]:
    """The sessions `turn`'s conversation is filed under. A mail turn has two: the one it ran in, and its mail
    thread's, which canopy-web files its children under."""
    ids = [turn.get("canopy_session_id")]
    if turn.get("origin") == "email":
        envelope = (read("GET", f"/api/harness/turns/{quote(turn_id)}/caller-context") or {}).get("envelope") or {}
        ids.append((envelope.get("conversation") or {}).get("session_id"))
    return list(dict.fromkeys(str(i).lower() for i in ids if i))


def open_from_other_turns(turn_id: str, not_read: Optional[list] = None) -> list[dict]:
    """The open children other turns of `turn_id`'s conversation started, newest first as served: a person who says
    "close the sub-sessions" means the conversation's, and a chat runs one turn per message."""
    from orchestrator import canopy_web

    turn = canopy_web.call("GET", f"/api/harness/turns/{quote(turn_id)}") or {}
    if not isinstance(turn, dict):
        return []
    rows, missed = {}, {}
    for conversation in conversation_ids(turn_id, turn, canopy_web.call):
        unread: list = []
        for r in _read_everywhere(urlencode({"parent_session": conversation, "state": "all"}), unread):
            if (str(r.get("parent_session_id") or "").lower() == conversation
                    and str(r.get("parent_turn_id") or "").lower() != turn_id.lower() and is_open(r)):
                rows.setdefault(str(r.get("id")), r)
        missed.update(unread)
    if not_read is not None:
        not_read.extend(missed.items())
    return sorted(rows.values(), key=lambda r: str(r.get("created_at") or ""), reverse=True)


def closed_here(turn_id: str) -> set:
    """Children this machine already closed for `turn_id` (still listed while a box deletes
    them)."""
    if not turn_id or not _UUID.match(turn_id):
        return set()
    try:
        rec = json.loads((CLOSED_ROOT / f"{turn_id}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {str(s) for s in (rec.get("sessions") or [])} if isinstance(rec, dict) else set()


def remember_closed(turn_id: str, session_id: str) -> None:
    """Best-effort, 0600: never fails the close it records."""
    if not turn_id or not _UUID.match(turn_id):
        return
    ids = sorted(closed_here(turn_id) | {session_id})
    path = CLOSED_ROOT / f"{turn_id}.json"
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"turn_id": turn_id, "sessions": ids, "at": time.time()}, fh)
        os.replace(tmp, path)
    except OSError:
        pass


def summarize(row: dict, closed: set = frozenset()) -> dict:
    sid = str(row.get("id") or "")
    state = "closing" if sid in closed and is_open(row) else child_state(row)
    return {
        "id": sid,
        "title": row.get("title") or "",
        "agent_slug": row.get("agent_slug") or "",
        "ownership": row.get("ownership") or "",
        "handoff_to": row.get("handoff_to") or None,
        "handoff_reason": row.get("handoff_reason") or "",
        "reap_state": row.get("reap_state") or "",
        "state": state,
        "running": bool(row.get("running")),
        "last_activity_at": row.get("last_activity_at"),
    }


def needs_action(child: dict) -> bool:
    """A managed child the parent must close or hand off before it ends: open, not running,
    and not already closed from here. A RUNNING one may be left — the reaper owns it then.

    Open means not closed in WRITING (`is_open`). A finished cloud child that canopy-web's
    open list has already retired by derivation (`list_children`) still counts: the derived
    rule is a list heuristic that writes nothing and reverses on the next turn, not a close,
    and it leaves no record of who finished the child. Closing it (`sessions close`) does:
    canopy-web archives it and logs the close in the session's `ownership_log`."""
    return child["ownership"] == "managed" and child["state"] in ("idle", "waiting")


# ── the commands (registered on `canopy sessions` in cli.py) ──────────────────────────

def _session_id(ref: str) -> str:
    ref = (ref or "").strip()
    m = re.search(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
                  ref)
    if not m:
        raise click.UsageError(f"{ref!r} is not a session id (or a canopy-web link to one)")
    return m.group(0).lower()


def _call(method: str, path: str, body=None):
    from orchestrator import canopy_web

    try:
        return canopy_web.call(method, path, body)
    except (canopy_web.CanopyError, RuntimeError) as e:
        raise click.ClickException(str(e))


def _echo_child(k: dict, flag: str) -> None:
    who = (f"handoff → {k['handoff_to'] or '(the person this turn runs for)'}"
           if k["ownership"] == "handoff" else k["ownership"] or "(no mode)")
    click.echo(f"  {k['id']}  {k['state']:<8} {who:<28} {k['agent_slug']:<8} {str(k['title'])[:48]}{flag}")


@click.command("children")
@click.option("--turn", "turn_id", default="", help="The parent turn's id.")
@click.option("--current", is_flag=True,
              help="This session's own turn (the default when --turn is not given).")
@click.option("--ownership", type=click.Choice(["managed", "handoff"]), default=None,
              help="Only children of this mode.")
@click.option("--json-output", "as_json", is_flag=True, help="Output as JSON")
def children_cmd(turn_id, current, ownership, as_json):
    """The sessions this turn started, with who owns each and what state it is in, and those
    earlier turns of its conversation left open (not with --turn).

    \b
    Every managed child that is idle or waiting must be closed (`canopy sessions close <id>`)
    or handed to a person (`canopy sessions handoff <id> --reason ...`) before your turn
    ends; a running one may be left, and canopy-web's reaper owns it after your turn."""
    if turn_id and current:
        raise click.UsageError("pass --turn <id> or --current, not both")
    named = (turn_id or "").strip()
    turn_id = named or current_turn_id()
    if not turn_id:
        raise click.ClickException("no turn: this session is not running a canopy turn — pass "
                                   "--turn <id>")
    from orchestrator import canopy_web

    try:
        not_read: list = []
        rows = list_children(turn_id, ownership=ownership or "", not_read=not_read)
    except (canopy_web.CanopyError, RuntimeError) as e:
        raise click.ClickException(str(e))
    earlier, earlier_unread = [], ""
    if not named:
        try:
            missed: list = []
            earlier = [r for r in open_from_other_turns(turn_id, missed)
                       if not ownership or r.get("ownership") == ownership]
            not_read += [m for m in missed if m[0] not in {ws for ws, _ in not_read}]
        except (canopy_web.CanopyError, RuntimeError) as e:
            earlier_unread = str(e)
    closed = closed_here(turn_id)
    kids = [summarize(r, closed) for r in rows]
    earlier = [{**summarize(r, closed), "turn_id": r.get("parent_turn_id")} for r in earlier]
    todo = [k for k in kids if needs_action(k)]
    if as_json:
        click.echo(json.dumps({"turn_id": turn_id, "children": kids, "open_from_other_turns": earlier,
                               "needs_action": [k["id"] for k in todo],
                               "not_read": [ws for ws, _ in not_read]}, indent=2, default=str))
        return
    for ws, why in not_read:
        click.echo(f"Not looked in: {ws} ({why[:200]}). A child there is not listed.")
    if earlier_unread:
        click.echo(f"Could not look for children of this conversation's other turns ({earlier_unread[:200]}).")
    if not kids:
        click.echo(f"Turn {turn_id}: no child sessions"
                   f"{' where it could look' if not_read else ''}.")
    else:
        click.echo(f"Turn {turn_id}: {len(kids)} child session(s)")
    for k in kids:
        _echo_child(k, "  ← close or hand off" if needs_action(k) else "")
    if earlier:
        click.echo(f"{len(earlier)} still open from other turns of this conversation:")
    for k in earlier:
        _echo_child(k, f"  started by turn {k['turn_id']}" if k["turn_id"] else "")
    if todo:
        click.echo(f"\n{len(todo)} managed child(ren) to close or hand off before this turn "
                   "ends: canopy sessions close <id> | canopy sessions handoff <id> --reason ...")


def _closed_before(sid: str, asked_at: Optional[datetime] = None) -> str:
    """" at <when>, by <who>" of a session closed before `asked_at`, from its ownership log, or "" when canopy-web does
    not say. A close that arrives late is logged too, so ours is left out and the oldest of the last run is the one.
    Without `asked_at` ours was just taken, so it is the log's last entry."""
    from orchestrator import canopy_web

    try:
        log = (canopy_web.call("GET", f"{SESSIONS_PATH}{quote(sid)}/info") or {}).get("ownership_log") or []
        first = None
        for event in reversed(log if asked_at else log[:-1]):
            if event.get("kind") not in ("closed", "reaped", "settled"):
                break
            at = datetime.fromisoformat(str(event.get("at")).replace("Z", "+00:00"))
            if asked_at is None or at < asked_at:
                first = (at, event.get("actor"))
    except (canopy_web.CanopyError, RuntimeError, ValueError, TypeError, AttributeError):
        return ""
    if first is None:
        return ""
    at, who = first
    return f" at {at:%Y-%m-%d %H:%M} UTC" + (f", by {who}" if who else "")


@click.command("close")
@click.argument("session_ref")
@click.option("--even-if-in-use", is_flag=True,
              help="Close it although it is working or a person wrote in it lately: only when its "
                   "person asked for this very session to end.")
def close_cmd(session_ref, even_if_in_use):
    """Close a session for good (a child you managed, once you have its result).

    canopy-web refuses an agent a session somebody is using, unless the agent manages it."""
    sid = _session_id(session_ref)
    asked_at = datetime.now(timezone.utc)
    out = _call("POST", f"{SESSIONS_PATH}{quote(sid)}/close?take_reports=true"
                        + ("&even_if_in_use=true" if even_if_in_use else "")) or {}
    if not out.get("ok") and out.get("reason") != "already_closed":
        if out.get("reason") == "in_use":
            raise click.ClickException(
                f"canopy-web did not close {sid}: somebody is using it (it is working now, or a person wrote "
                "in it in the last hours). Leave it out of a clean-up. If its person asked for exactly this "
                f"session to end: canopy sessions close {sid} --even-if-in-use")
        raise click.ClickException(f"canopy-web did not close {sid}: "
                                   f"{out.get('detail') or out.get('reason') or 'no reason given'}")
    remember_closed(current_turn_id(), sid)
    if out.get("reason") == "already_closed":
        click.echo(f"{sid} was already closed{_closed_before(sid, asked_at)}. Nothing changed.")
    elif out.get("closing"):
        if before := _closed_before(sid):
            click.echo(f"Closing {sid}: a close was already asked for{before}, and its runner has not reported it "
                       "gone yet. Relayed again.")
        else:
            click.echo(f"Closing {sid}: relayed to its runner, which deletes it on its next report.")
    else:
        click.echo(f"Closed {sid}.")
    for report in out.get("reports") or []:
        click.echo(f"\nIt had reported this and you had not been given it yet; it will not come as a message:\n{report}")


def _transition(sid: str, body: dict) -> dict:
    return _call("POST", f"{SESSIONS_PATH}{quote(sid)}/ownership", body) or {}


@click.command("handoff")
@click.argument("session_ref")
@click.option("--reason", required=True, help="One line (max 300 chars): why this person.")
@click.option("--to", "to", default="",
              help="Their email (default: the person this turn runs for).")
def handoff_cmd(session_ref, reason, to):
    """Hand a session to a person to take over; it joins their attention list."""
    sid = _session_id(session_ref)
    try:
        fields = ownership_fields("handoff", handoff_to=to, handoff_reason=reason)
    except DispatchError as e:
        raise click.UsageError(str(e).replace("--handoff-reason", "--reason")
                               .replace("--handoff-to", "--to"))
    body = {"ownership": "handoff", "reason": fields["handoff_reason"]}
    if fields.get("handoff_to"):
        body["handoff_to"] = fields["handoff_to"]
    out = _transition(sid, body)
    who = out.get("handoff_to") or body.get("handoff_to") or "the person this turn runs for"
    click.echo(f"Handed {sid} to {who}: {fields['handoff_reason']}")


@click.command("take-over")
@click.argument("session_ref")
@click.option("--reason", default="", help="One line, optional (default: \"taken over\").")
def take_over_cmd(session_ref, reason):
    """Take a managed session over yourself: it becomes a handoff to you, so the agent that
    started it stops driving it."""
    sid = _session_id(session_ref)
    from orchestrator import canopy_web

    try:
        me = (canopy_web.call("GET", canopy_web.ME_PATH) or {}).get("email") or ""
    except (canopy_web.CanopyError, RuntimeError) as e:
        raise click.ClickException(f"could not read who you are from canopy-web: {e}")
    if not me:
        # Never send it without a name: canopy-web would default the handoff to the person the
        # parent turn runs for, who is not necessarily you.
        raise click.ClickException("canopy-web did not say who you are, so the take-over would "
                                   "not name you; nothing was changed")
    try:
        fields = ownership_fields("handoff", handoff_to=me,
                                  handoff_reason=reason or "taken over")
    except DispatchError as e:
        raise click.UsageError(str(e).replace("--handoff-reason", "--reason"))
    _transition(sid, {"ownership": "handoff", "handoff_to": me,
                      "reason": fields["handoff_reason"]})
    click.echo(f"Took over {sid}: it is handed to you ({me}).")


COMMANDS = (children_cmd, close_cmd, handoff_cmd, take_over_cmd)
