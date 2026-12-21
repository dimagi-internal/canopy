"""Operate canopy-web's session-ownership machinery by hand, and test it end to end.

Every automatic behaviour behind child-session ownership (the orphan reaper, the turn-end
settle of unattended sessions, the one stale-handoff nudge) can also be triggered from here,
with a DRY RUN by default, so an operator or Ada can see what it would do before it does it:

  canopy sessions reap [--apply] [--session ID ...] [--ignore-ttl]
  canopy sessions reaper pause|resume --reason ... | status
  canopy sessions settle [ID] [--apply] [--since 24h] [--agent SLUG]
  canopy sessions settle-state pause|resume --reason ... | status
  canopy sessions nudge-handoffs [--apply]
  canopy sessions doctor            read-only health view
  canopy sessions smoke --agent SLUG [--keep]   the end-to-end self-test

canopy-web routes (all through `canopy_web.call`):

  POST /api/canopy-sessions/reaper/run           {dry_run, session_ids?, ignore_ttl?}
  GET|POST /api/canopy-sessions/reaper/state     {enabled, reason}
  POST /api/canopy-sessions/{id}/settle          {dry_run}
  POST /api/canopy-sessions/settle/run           {dry_run, since?, agent?}
  GET|POST /api/canopy-sessions/settle/state     {enabled, reason}
  POST /api/canopy-sessions/handoff-nudges/run   {dry_run}
  GET  /api/canopy-sessions/lineage-stats?since=
  GET  /api/harness/runners/                     canopy_version / canopy_behind per row

A trigger answers per-session rows `{id, title, agent, action, why}`; a paused reaper refuses a
real run with 409 `reaper_paused`. Every real action is in the session's ownership log with the
caller as actor.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
import re
import time
import uuid
from pathlib import Path
from urllib.parse import quote, urlencode

import click

from orchestrator.session_ownership import (
    SESSIONS_PATH,
    _session_id,
    closed_here,
    current_turn_id,
    is_open,
    needs_action,
    summarize,
)

REAPER_RUN = SESSIONS_PATH + "reaper/run"
REAPER_STATE = SESSIONS_PATH + "reaper/state"
SETTLE_RUN = SESSIONS_PATH + "settle/run"
SETTLE_STATE = SESSIONS_PATH + "settle/state"
NUDGES_RUN = SESSIONS_PATH + "handoff-nudges/run"
LINEAGE_STATS = SESSIONS_PATH + "lineage-stats"
RUNNERS = "/api/harness/runners/"
TURNS = "/api/harness/turns/"

#: The first canopy that sends `--managed | --handoff` on a dispatch. A runner on an older CLI
#: dispatches children canopy-web refuses (`ownership_required`).
OWNERSHIP_CLI = "0.2.926"

SMOKE_PROMPT = "Smoke test: reply 'ok' and end. Do nothing else."
_TERMINAL = {"done", "failed", "lost", "error", "expired", "cancelled", "canceled"}


# ── plumbing ──────────────────────────────────────────────────────────────────────────

def _call(method: str, path: str, body=None):
    from orchestrator import canopy_web

    try:
        return canopy_web.call(method, path, body)
    except (canopy_web.CanopyError, RuntimeError, OSError) as e:
        msg = str(e)
        if "reaper_paused" in msg:
            raise click.ClickException("the reaper is paused (`canopy sessions reaper status`); "
                                       "resume it first. Nothing was changed.")
        if "settle_paused" in msg:
            raise click.ClickException("settling is paused (`canopy sessions settle-state "
                                       "status`); resume it first. Nothing was changed.")
        raise click.ClickException(msg)


def parse_since(value: str, *, now: dt.datetime | None = None) -> str:
    """An ISO timestamp from `24h` / `7d` / `90m` or an ISO date-time; "" for ""."""
    value = (value or "").strip()
    if not value:
        return ""
    m = re.fullmatch(r"(\d+)\s*([mhd])", value.lower())
    if m:
        n, unit = int(m.group(1)), m.group(2)
        delta = {"m": dt.timedelta(minutes=n), "h": dt.timedelta(hours=n),
                 "d": dt.timedelta(days=n)}[unit]
        return ((now or dt.datetime.now(dt.timezone.utc)) - delta).isoformat()
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise click.BadParameter(f"{value!r}: use 24h / 7d / 90m or an ISO date-time")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.isoformat()


def action_rows(body) -> list[dict]:
    """The `{id, title, agent, action, why}` rows of a trigger's answer."""
    if isinstance(body, dict):
        body = (body.get("rows") or body.get("sessions") or body.get("items")
                or body.get("results") or [])
    return [r for r in (body or []) if isinstance(r, dict)]


def _print_rows(what: str, body, dry_run: bool, as_json: bool) -> None:
    rows = action_rows(body)
    if as_json:
        click.echo(json.dumps({"dry_run": dry_run, "rows": rows,
                               **({k: v for k, v in body.items() if k not in ("rows",)}
                                  if isinstance(body, dict) else {})},
                              indent=2, default=str))
        return
    head = "DRY RUN — nothing changed" if dry_run else "APPLIED"
    click.echo(f"{what}: {len(rows)} session(s)  [{head}]")
    for r in rows:
        click.echo(f"  {r.get('id')}  {str(r.get('action') or ''):<15} "
                   f"{str(r.get('agent') or ''):<8} {str(r.get('title') or '')[:48]}")
        if r.get("why"):
            click.echo(f"      why: {r['why']}")
    if dry_run and rows:
        click.echo("Re-run with --apply to do it.")


def _state_line(name: str, st: dict) -> str:
    if not isinstance(st, dict) or "enabled" not in st:
        return f"{name}: unknown ({st!r})"
    on = "ENABLED" if st.get("enabled") else "PAUSED"
    who = st.get("changed_by") or st.get("by") or ""
    at = st.get("changed_at") or st.get("at") or ""
    extra = ", ".join(x for x in (f"by {who}" if who else "", f"at {at}" if at else "",
                                  f"reason: {st.get('reason')}" if st.get("reason") else "") if x)
    return f"{name}: {on}" + (f" ({extra})" if extra else "")


def _state_group(name: str, read, write, label: str, what: str):
    """A `pause | resume | status` group over one DB-backed kill switch."""

    @click.group(name, help=f"Pause, resume or read {what} (a switch stored in canopy-web; "
                            "every change logs who, when and why).")
    def group():
        pass

    @group.command("status")
    @click.option("--json-output", "as_json", is_flag=True, help="Output as JSON")
    def status(as_json):
        st = read() or {}
        click.echo(json.dumps(st, indent=2, default=str) if as_json else _state_line(label, st))

    def _set(enabled: bool, reason: str, as_json: bool):
        st = write({"enabled": enabled, "reason": reason.strip()}) or {}
        click.echo(json.dumps(st, indent=2, default=str) if as_json else _state_line(label, st))

    @group.command("pause")
    @click.option("--reason", required=True, help="Why (one line; it is logged).")
    @click.option("--json-output", "as_json", is_flag=True, help="Output as JSON")
    def pause(reason, as_json):
        _set(False, reason, as_json)

    @group.command("resume")
    @click.option("--reason", default="resumed", help="Why (one line; it is logged).")
    @click.option("--json-output", "as_json", is_flag=True, help="Output as JSON")
    def resume(reason, as_json):
        _set(True, reason, as_json)

    return group


# ── triggers ──────────────────────────────────────────────────────────────────────────

@click.command("reap")
@click.option("--apply", "apply_", is_flag=True, help="Do it (default: a dry run).")
@click.option("--session", "session_refs", multiple=True,
              help="Only this session (repeatable). Default: every orphan the sweep finds.")
@click.option("--ignore-ttl", is_flag=True,
              help="Do not wait for SESSION_ORPHAN_TTL (24h); the parent turn must still be "
                   "over and the session not running.")
@click.option("--json-output", "as_json", is_flag=True, help="Output as JSON")
def reap_cmd(apply_, session_refs, ignore_ttl, as_json):
    """Run the orphan reaper now — the same sweep canopy-web's tick runs. A DRY RUN unless
    --apply: each orphaned managed child with what the reaper would do (archive it as inert,
    or mark it needs_judgment) and why."""
    body = {"dry_run": not apply_}
    if session_refs:
        body["session_ids"] = [_session_id(s) for s in session_refs]
    if ignore_ttl:
        body["ignore_ttl"] = True
    _print_rows("Reaper", _call("POST", REAPER_RUN, body), not apply_, as_json)


@click.command("settle")
@click.argument("session_ref", required=False)
@click.option("--apply", "apply_", is_flag=True, help="Do it (default: a dry run).")
@click.option("--since", default="", help="With no ID: finished since (24h, 7d or ISO; "
                                          "canopy-web's default is 24h).")
@click.option("--agent", default="", help="With no ID: only this agent's sessions.")
@click.option("--json-output", "as_json", is_flag=True, help="Output as JSON")
def settle_cmd(session_ref, apply_, since, agent, as_json):
    """Settle finished unattended top-level sessions: archive the inert ones, hand the ones
    whose last reply asks a person something to that person, leave the rest. One session by
    ID, or a sweep of recent ones. A DRY RUN unless --apply."""
    if session_ref:
        if since or agent:
            raise click.UsageError("--since / --agent apply to the sweep, not to one session")
        sid = _session_id(session_ref)
        out = _call("POST", f"{SESSIONS_PATH}{quote(sid)}/settle", {"dry_run": not apply_})
    else:
        body = {"dry_run": not apply_}
        if since:
            body["since"] = parse_since(since)
        if agent.strip():
            body["agent"] = agent.strip()
        out = _call("POST", SETTLE_RUN, body)
    if isinstance(out, dict) and not action_rows(out) and out.get("id"):
        out = {"rows": [out]}   # one session's answer may be the row itself
    _print_rows("Settle", out, not apply_, as_json)


@click.command("nudge-handoffs")
@click.option("--apply", "apply_", is_flag=True, help="Do it (default: a dry run).")
@click.option("--json-output", "as_json", is_flag=True, help="Output as JSON")
def nudge_handoffs_cmd(apply_, as_json):
    """Nudge, once, the person of each handoff open longer than SESSION_HANDOFF_STALE (48h) and
    untouched since. A DRY RUN unless --apply."""
    _print_rows("Handoff nudges", _call("POST", NUDGES_RUN, {"dry_run": not apply_}),
                not apply_, as_json)


reaper_group = _state_group(
    "reaper", lambda: _call("GET", REAPER_STATE), lambda b: _call("POST", REAPER_STATE, b),
    "Reaper", "the orphan reaper")
settle_state_group = _state_group(
    "settle-state", lambda: _call("GET", SETTLE_STATE), lambda b: _call("POST", SETTLE_STATE, b),
    "Settle", "the turn-end settle of unattended sessions")


# ── doctor ────────────────────────────────────────────────────────────────────────────

def _ver(v) -> tuple:
    m = re.match(r"^\s*v?(\d+)\.(\d+)\.(\d+)", str(v or ""))
    return tuple(int(x) for x in m.groups()) if m else ()


def runner_versions(rows) -> list[dict]:
    """One row per runner: its canopy CLI and whether it is too old for ownership flags.
    `canopy_version` null → "unknown", never flagged."""
    if isinstance(rows, dict):
        rows = rows.get("items") or rows.get("results") or []
    out = []
    for r in rows or []:
        if not isinstance(r, dict) or str(r.get("status") or "") == "retired":
            continue
        have = r.get("canopy_version") or None
        too_old = bool(have and _ver(have) and _ver(have) < _ver(OWNERSHIP_CLI))
        out.append({"name": r.get("name") or r.get("id"), "status": r.get("status") or "",
                    "canopy_version": have or "unknown",
                    "expected": r.get("expected_canopy_version") or "",
                    "behind": bool(r.get("canopy_behind")), "too_old": too_old})
    return out


def _try(fn):
    try:
        return fn(), ""
    except click.ClickException as e:
        return None, e.format_message()


@click.command("doctor")
@click.option("--since", default="7d", help="Window for the lineage counts (default 7d).")
@click.option("--json-output", "as_json", is_flag=True, help="Output as JSON")
def doctor_cmd(since, as_json):
    """Read-only health of child-session ownership: reaper and settle switches, lineage
    counts by agent (orphans, needs_judgment, stale handoffs, ownership_required refusals),
    and runners on a canopy CLI older than the ownership flags."""
    since_iso = parse_since(since)
    reaper, reaper_err = _try(lambda: _call("GET", REAPER_STATE))
    settle, settle_err = _try(lambda: _call("GET", SETTLE_STATE))
    stats, stats_err = _try(lambda: _call("GET", LINEAGE_STATS + "?" + urlencode({"since": since_iso})))
    runners, runners_err = _try(lambda: _call("GET", RUNNERS))
    agents = [a for a in ((stats or {}).get("agents") or []) if isinstance(a, dict)]
    keys = ("orphaned", "needs_judgment", "handoffs_open_stale", "ownership_refusals",
            "spawn_cap_refusals", "reaped")
    totals = {k: sum(int(a.get(k) or 0) for a in agents) for k in keys}
    rv = runner_versions(runners) if runners is not None else []
    doc = {"reaper": reaper or {"error": reaper_err}, "settle": settle or {"error": settle_err},
           "since": since_iso, "totals": totals, "agents": agents,
           "lineage_error": stats_err, "runners": rv, "runners_error": runners_err,
           "runners_too_old": [r["name"] for r in rv if r["too_old"]]}
    if as_json:
        click.echo(json.dumps(doc, indent=2, default=str))
        return
    click.echo(_state_line("Reaper", reaper) if reaper is not None
               else f"Reaper: unavailable ({reaper_err})")
    click.echo(_state_line("Settle", settle) if settle is not None
               else f"Settle: unavailable ({settle_err})")
    if stats is None:
        click.echo(f"Lineage: unavailable ({stats_err})")
    else:
        click.echo(f"Lineage since {since_iso}: "
                   + ", ".join(f"{k}={v}" for k, v in totals.items()))
        for a in agents:
            if any(int(a.get(k) or 0) for k in keys):
                click.echo(f"  {a.get('agent_slug') or '(none)':<12} "
                           + "  ".join(f"{k}={int(a.get(k) or 0)}" for k in keys))
    if runners is None:
        click.echo(f"Runners: unavailable ({runners_err})")
    else:
        old = [r for r in rv if r["too_old"]]
        unknown = [r for r in rv if r["canopy_version"] == "unknown"]
        click.echo(f"Runners: {len(rv)} — {len(old)} on a CLI older than {OWNERSHIP_CLI}, "
                   f"{len(unknown)} unknown")
        for r in rv:
            flag = ("  ← older than ownership flags" if r["too_old"]
                    else "  (behind release)" if r["behind"] else "")
            click.echo(f"  {str(r['name']):<24} {r['status']:<9} canopy {r['canopy_version']}"
                       f"{flag}")


# ── smoke ─────────────────────────────────────────────────────────────────────────────

class _Smoke:
    def __init__(self):
        self.steps: list[dict] = []

    def record(self, step: str, verdict: str, evidence: str) -> bool:
        self.steps.append({"step": step, "result": verdict, "evidence": evidence})
        click.echo(f"[{verdict}] {step}: {evidence}")
        return verdict != "FAIL"

    def ok(self, step, evidence):
        return self.record(step, "PASS", evidence)

    def fail(self, step, evidence):
        return self.record(step, "FAIL", evidence)

    def skip(self, step, evidence):
        return self.record(step, "SKIP", evidence)

    @property
    def failed(self) -> bool:
        return any(s["result"] == "FAIL" for s in self.steps)


def _run_dispatch(args: list[str]):
    """Run the REAL `canopy agent dispatch` command in-process (what agents run), so the smoke
    tests the shipped path. Returns (parsed JSON or None, error text or "")."""
    from orchestrator.agent_cli import agent_dispatch

    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            agent_dispatch.main(args, prog_name="canopy agent dispatch", standalone_mode=False)
    except click.ClickException as e:
        return None, e.format_message()
    except click.exceptions.Exit:
        pass
    text = out.getvalue().strip()
    try:
        return json.loads(text), ""
    except ValueError:
        return None, f"no JSON from dispatch: {text[:200]}"


def _raw(method, path, body=None):
    """canopy-web, or the error text — the smoke reports refusals, it does not die on them."""
    from orchestrator import canopy_web

    try:
        return canopy_web.call(method, path, body), ""
    except (canopy_web.CanopyError, RuntimeError, OSError) as e:
        return None, str(e)


def _info(sid: str) -> dict:
    body, _ = _raw("GET", f"{SESSIONS_PATH}{quote(sid)}/info")
    if isinstance(body, dict) and isinstance(body.get("session"), dict):
        return body["session"]
    return body if isinstance(body, dict) else {}


def _session_rows(body) -> list[dict]:
    if isinstance(body, dict):
        body = body.get("items") or body.get("results") or body.get("sessions") or []
    return [r for r in (body or []) if isinstance(r, dict)]


def _hook_predicate():
    """The Stop hook's own `to_finish`, when its file is found; else the CLI twin it mirrors."""
    roots = [os.environ.get("CLAUDE_PLUGIN_ROOT", ""),
             str(Path(__file__).resolve().parents[2] / "plugins" / "canopy")]
    for root in roots:
        path = Path(root) / "hooks" / "managed_children_guard.py" if root else None
        if path and path.is_file():
            try:
                spec = importlib.util.spec_from_file_location("_managed_children_guard", path)
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                return mod.to_finish, "managed_children_guard.to_finish"
            except Exception:  # noqa: BLE001 — fall back to the CLI twin
                pass
    return (lambda doc: [k for k in doc.get("children") or [] if needs_action(k)],
            "session_ownership.needs_action")


@click.command("smoke")
@click.option("--agent", "slug", required=True, help="The agent to dispatch the test child to.")
@click.option("--keep", is_flag=True,
              help="Do not close the child: hand it off, take it over, and leave it open.")
@click.option("--timeout", default=600, type=int, show_default=True,
              help="Seconds to wait for the child session to appear and finish.")
@click.option("--poll", default=5.0, type=float, help="Seconds between polls.", hidden=True)
@click.option("--json-output", "as_json", is_flag=True, help="Also print the steps as JSON.")
def smoke_cmd(slug, keep, timeout, poll, as_json):
    """End-to-end self-test of child-session ownership, safe to run any time: it touches only
    the one child it dispatches, and closes it at the end (even on a failure) unless --keep.

    \b
    Run inside a canopy turn (the child's parent is this turn). Steps, each PASS/FAIL:
      a  a dispatch with no mode is refused by the CLI, and by canopy-web (ownership_required)
      b  `canopy agent dispatch --managed` starts a trivial child under this turn
      c  the turn canopy-web made says ownership=managed
      d  `sessions children --turn` lists the child, managed, with its owner agent
      e  `?parent_turn=` finds it, and it is not top-level in /ide (managed + parent listed)
      f  once it finishes, the Stop hook's check lists it as still to close
      g  `reap --session <id> --ignore-ttl` (dry run) classifies it
      h  `sessions close` closes it and it reads archived (--keep: hand off, take over)
    Exits 1 on any FAIL."""
    from orchestrator.agent_dispatch import (DispatchError, TURNS_PATH, build_turn_payload,
                                             local_agent_slug)

    s = _Smoke()
    turn_id = current_turn_id()
    if not turn_id:
        s.fail("setup", "not in a canopy turn, so the child has no parent to belong to — run "
                        "it from an agent's turn (or a session started by one)")
        _finish(s, as_json)
        return
    me_agent = local_agent_slug()
    run = uuid.uuid4().hex[:10]
    deadline = time.monotonic() + max(timeout, 1)
    child_turn = ""
    sid = ""
    closed = False
    click.echo(f"Smoke {run}: parent turn {turn_id}, child agent {slug}")

    try:
        # (a) no mode: refused by the CLI before anything is written, and by canopy-web.
        _, err = _run_dispatch(["--slug", slug, "--no-task", "--prompt", SMOKE_PROMPT,
                                "--idempotency-key", f"smoke-{run}-nomode", "--json-output"])
        if err and "--managed" in err and "--handoff" in err:
            s.ok("a.client", f"refused: {err.splitlines()[0][:140]}")
        else:
            s.fail("a.client", f"expected a refusal naming --managed and --handoff, got "
                               f"{err or 'a dispatch'}")
        try:
            raw = build_turn_payload(slug, prompt=SMOKE_PROMPT, sender=me_agent or None,
                                     idempotency_key=f"smoke-{run}-raw", ownership="managed")
        except DispatchError as e:
            raw = None
            s.fail("a.server", f"could not build the payload: {e}")
        if raw is not None:
            for k in ("ownership", "handoff_to", "handoff_reason"):
                raw.pop(k, None)
            made, err = _raw("POST", TURNS_PATH, raw)
            if "ownership_required" in err:
                s.ok("a.server", f"canopy-web refused: {err[:160]}")
            elif made is not None:
                rid = str((made or {}).get("id") or "")
                _, cerr = _raw("POST", f"{TURNS}{quote(rid)}/cancel") if rid else (None, "no id")
                note = f"cancelled turn {rid}" if not cerr else f"could NOT cancel turn {rid}: {cerr}"
                if me_agent:
                    s.fail("a.server", f"canopy-web accepted a dispatch with no ownership; {note}")
                else:
                    s.skip("a.server", "accepted: a person's credential is not refused by "
                                       f"design (run it as an agent to test this); {note}")
            else:
                s.fail("a.server", f"expected 422 ownership_required, got {err[:200]}")

        # (b) the real dispatch, managed, under this turn.
        before = {str(r.get("id")) for r in _children_raw(turn_id)}
        out, err = _run_dispatch(["--slug", slug, "--no-task", "--prompt", SMOKE_PROMPT,
                                  "--managed", "--idempotency-key", f"smoke-{run}",
                                  "--json-output"])
        child_turn = str(((out or {}).get("turn") or {}).get("id") or "")
        if not child_turn:
            s.fail("b.dispatch", f"no turn: {err or out}")
            return
        turn, terr = _raw("GET", f"{TURNS}{quote(child_turn)}")
        turn = turn or {}
        ptid = str(turn.get("parent_turn_id") or "")
        if ptid.lower() == turn_id.lower():
            s.ok("b.dispatch", f"turn {child_turn}, parent_turn_id={ptid}")
        else:
            s.fail("b.dispatch", f"turn {child_turn} parent_turn_id={ptid or terr or 'none'}, "
                                 f"expected {turn_id}")

        # (c) the turn echoes ownership=managed.
        rec = ((out or {}).get("ownership") or {}).get("recorded")
        if rec == "managed" and turn.get("ownership") == "managed":
            s.ok("c.turn-ownership", "dispatch recorded=managed, GET turn ownership=managed")
        else:
            s.fail("c.turn-ownership", f"dispatch recorded={rec!r}, GET turn "
                                       f"ownership={turn.get('ownership')!r}")

        # Wait for the runner to make the child session (it is not in the dispatch answer).
        sid = _wait_for_child(child_turn, turn_id, before, deadline, poll)
        if not sid:
            s.fail("d.children", f"no child session appeared within {timeout}s (turn "
                                 f"{child_turn}); is a runner serving {slug}?")
            return

        # (d) listed by `sessions children --turn`, managed, with its owner agent.
        from orchestrator.session_ownership import list_children

        rows = {str(r.get("id")): r for r in list_children(turn_id)}
        row = rows.get(sid)
        if row is None:
            s.fail("d.children", f"session {sid} not in `children --turn {turn_id}`")
        else:
            owner = row.get("owner_agent_slug") or ""
            good = row.get("ownership") == "managed" and owner and (
                not me_agent or owner == me_agent)
            (s.ok if good else s.fail)(
                "d.children", f"session {sid} ownership={row.get('ownership')!r} "
                              f"owner_agent_slug={owner!r}"
                              + (f" (expected {me_agent})" if me_agent and owner != me_agent else ""))

        # (e) the raw filter finds it, and the /ide rule would not show it top-level.
        # `state=all`: a fast child may already have finished, and a finished auto-mode cloud
        # child is out of `state=active` at once (session_ownership.list_children).
        listed, lerr = _raw("GET", SESSIONS_PATH + "?" + urlencode({"parent_turn": turn_id,
                                                                     "state": "all"}))
        found = sid in {str(r.get("id")) for r in _session_rows(listed)}
        info = _info(sid)
        psid = str(info.get("parent_session_id") or "")
        parent_listed, how = _parent_listed(psid)
        # The /ide rule (canopy-web frontend/src/pages/ide/ideTree.ts `collapsedIds`): a
        # `managed` child whose parent session has a row in the list shows only under it.
        nested = info.get("ownership") == "managed" and bool(psid) and parent_listed
        if found and nested:
            s.ok("e.not-top-level", f"?parent_turn= lists it; managed under parent session "
                                    f"{psid} ({how}) — collapsed by /ide's collapsedIds rule")
        else:
            s.fail("e.not-top-level", f"?parent_turn= lists it: {found}{' ' + lerr if lerr else ''}; "
                                      f"ownership={info.get('ownership')!r} "
                                      f"parent_session_id={psid or None} parent listed: "
                                      f"{parent_listed} ({how})")

        # (f) once it has finished, the Stop hook would hold this turn for it.
        info = _wait_finished(sid, child_turn, deadline, poll)
        if info.get("running"):
            s.fail("f.stop-hook", f"session {sid} still running after {timeout}s")
        else:
            predicate, name = _hook_predicate()
            kids = [summarize(r, closed_here(turn_id)) for r in list_children(turn_id, ownership="managed")]
            held = [k["id"] for k in predicate({"children": kids})]
            if sid in held:
                s.ok("f.stop-hook", f"{name} lists {len(held)} child(ren) to finish; "
                                    f"includes {sid}")
            else:
                s.fail("f.stop-hook", f"{name} lists {len(held)} child(ren) to finish; does "
                                      f"NOT include {sid}; {_why_not_held(sid, kids)}")

        # (g) the reaper classifies it (dry run: changes nothing).
        out, err = _raw("POST", REAPER_RUN, {"dry_run": True, "session_ids": [sid],
                                             "ignore_ttl": True})
        mine = [r for r in action_rows(out) if str(r.get("id")) == sid]
        if mine and mine[0].get("action"):
            s.ok("g.reap-dry-run", f"action={mine[0].get('action')!r} why={mine[0].get('why')!r}")
        else:
            s.fail("g.reap-dry-run", f"no classification for {sid}: {err[:200] or out}")

        # (h) close it (or, with --keep, hand it off and take it over).
        if keep:
            _h_keep(s, sid)
        else:
            closed = _h_close(s, sid, deadline, poll)
    finally:
        if not keep and not closed:
            _cleanup(sid, child_turn)
        _finish(s, as_json)


def _why_not_held(sid: str, kids: list[dict]) -> str:
    """What the next trace needs when step f fails: what the parent saw, what is WRITTEN on the
    child, and who closed it and when (canopy-web's `ownership_log`), so it does not stop at
    "status=archived"."""
    mine = [k for k in kids if k.get("id") == sid]
    seen = (f"listed as state={mine[0]['state']} running={mine[0]['running']}" if mine
            else "not in this turn's children at all")
    body, err = _raw("GET", f"{SESSIONS_PATH}{quote(sid)}/info")
    if not isinstance(body, dict):
        return f"{seen}; /info unreadable: {err[:120]}"
    row = body.get("session") if isinstance(body.get("session"), dict) else body
    closes = [e for e in (body.get("ownership_log") or [])
              if isinstance(e, dict) and e.get("kind") in ("closed", "reaped")]
    who = (f"{closes[-1]['kind']} by {closes[-1].get('actor') or '?'} at {closes[-1].get('at')}"
           if closes else "no close or reap logged (a derived retirement writes nothing)")
    return (f"{seen}; written status={row.get('status')!r} "
            f"archived_at={row.get('archived_at')!r} reap_state={row.get('reap_state')!r}; {who}")


def _children_raw(turn_id: str) -> list[dict]:
    from orchestrator.session_ownership import list_children

    try:
        return list_children(turn_id)
    except Exception:  # noqa: BLE001
        return []


def _wait_for_child(child_turn: str, turn_id: str, before: set, deadline: float,
                    poll: float) -> str:
    """The child session: the turn's `canopy_session_id` once reported, else the one new
    `?parent_turn=` row since the dispatch."""
    while True:
        turn, _ = _raw("GET", f"{TURNS}{quote(child_turn)}")
        sid = str((turn or {}).get("canopy_session_id") or "")
        if sid:
            return sid
        new = [str(r.get("id")) for r in _children_raw(turn_id) if str(r.get("id")) not in before]
        if len(new) == 1:
            return new[0]
        if time.monotonic() >= deadline:
            return ""
        time.sleep(poll)


def _wait_finished(sid: str, child_turn: str, deadline: float, poll: float) -> dict:
    while True:
        info = _info(sid)
        turn, _ = _raw("GET", f"{TURNS}{quote(child_turn)}")
        done = str((turn or {}).get("status") or "").lower() in _TERMINAL
        if (done and info and not info.get("running")) or time.monotonic() >= deadline:
            return info
        time.sleep(poll)


def _parent_listed(psid: str) -> tuple[bool, str]:
    """Whether the parent session has a row of its own in the caller's list."""
    if not psid:
        return False, "no parent session"
    body, err = _raw("GET", SESSIONS_PATH + "?" + urlencode({"limit": 500}))
    if psid in {str(r.get("id")) for r in _session_rows(body)}:
        return True, "in the session list"
    # Past the newest 500: it is listed if the caller can read it and it is open.
    info = _info(psid)
    if info and is_open(info):
        return True, "readable and open (beyond the first 500 rows)"
    return False, err or "not listed"


def _h_close(s: _Smoke, sid: str, deadline: float, poll: float) -> bool:
    out, err = _raw("POST", f"{SESSIONS_PATH}{quote(sid)}/close")
    if err or not (out or {}).get("ok") and (out or {}).get("reason") != "already_closed":
        s.fail("h.close", f"close refused: {err or out}")
        return False
    from orchestrator.session_ownership import remember_closed

    remember_closed(current_turn_id(), sid)
    end = max(deadline, time.monotonic() + 120)
    while True:
        info = _info(sid)
        if info and not is_open(info):
            s.ok("h.close", f"closed; status={info.get('status')!r}")
            return True
        if time.monotonic() >= end:
            s.fail("h.close", f"close {'relayed' if (out or {}).get('closing') else 'sent'} but "
                              f"status={info.get('status')!r} after waiting")
            return True   # the close was sent; do not send it again in cleanup
        time.sleep(poll)


def _h_keep(s: _Smoke, sid: str) -> None:
    _, err = _raw("POST", f"{SESSIONS_PATH}{quote(sid)}/ownership",
                  {"ownership": "handoff", "reason": "canopy sessions smoke --keep: hand-off check"})
    if err:
        s.fail("h.handoff", err[:200])
        return
    info = _info(sid)
    (s.ok if info.get("ownership") == "handoff" else s.fail)(
        "h.handoff", f"ownership={info.get('ownership')!r} handoff_to={info.get('handoff_to')!r}")
    from orchestrator import canopy_web

    me, merr = _raw("GET", canopy_web.ME_PATH)
    email = (me or {}).get("email") or ""
    if not email:
        s.fail("h.take-over", f"could not read who you are: {merr}")
        return
    _, err = _raw("POST", f"{SESSIONS_PATH}{quote(sid)}/ownership",
                  {"ownership": "handoff", "handoff_to": email, "reason": "taken over"})
    info = _info(sid)
    good = not err and str(info.get("handoff_to") or "").lower() == email.lower()
    (s.ok if good else s.fail)("h.take-over", err[:200] if err else
                               f"handoff_to={info.get('handoff_to')!r}; left open (--keep): {sid}")


def _cleanup(sid: str, child_turn: str) -> None:
    """Best effort: close the child (or cancel its turn if no session came)."""
    if sid:
        _, err = _raw("POST", f"{SESSIONS_PATH}{quote(sid)}/close")
        click.echo(f"cleanup: closed {sid}" if not err else f"cleanup: could not close {sid}: {err}")
    elif child_turn:
        _, err = _raw("POST", f"{TURNS}{quote(child_turn)}/cancel")
        click.echo(f"cleanup: cancelled turn {child_turn}" if not err
                   else f"cleanup: could not cancel turn {child_turn}: {err[:160]}")


def _finish(s: _Smoke, as_json: bool) -> None:
    n = {v: sum(1 for x in s.steps if x["result"] == v) for v in ("PASS", "FAIL", "SKIP")}
    if as_json:
        click.echo(json.dumps({"ok": not s.failed, "steps": s.steps}, indent=2))
    click.echo(f"smoke: {n['PASS']} passed, {n['FAIL']} failed, {n['SKIP']} skipped")
    if s.failed:
        raise click.exceptions.Exit(1)


COMMANDS = (reap_cmd, reaper_group, settle_cmd, settle_state_group, nudge_handoffs_cmd,
            doctor_cmd, smoke_cmd)
