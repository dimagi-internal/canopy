"""`canopy agent cred` — an agent asks someone who manages its vault to change values in it.

An agent may not write its own vault (`PUT /api/agents/<slug>/credentials` refuses its login). It
files a request instead (`POST /api/agents/<slug>/credential-requests`): names to set, names to
delete, and why. canopy-web seals each value to the agent's readers as it arrives and keeps no
plaintext; someone who manages the vault approves it with a passkey on the approval page, and
canopy-web then writes exactly that. The approver sees each name as new, changed or deleted with a
length and fingerprint, never a value, except one filed with `--config` (non-secret configuration
such as a version pin), which is shown.
"""
from __future__ import annotations

import json
import sys
from typing import Callable, Optional

import click

from orchestrator import canopy_web

#: The longest value canopy-web takes in a request (its `credential_changes.MAX_VALUE_LEN`). It also
#: refuses a shorter one that is too long once sealed to every reader, which only it can work out.
MAX_VALUE_LEN = 8192


def _pairs(items: tuple[str, ...], flag: str, stdin=None) -> dict[str, str]:
    """`KEY=VALUE` pairs; `KEY=-` reads the value from stdin (once), so a secret need not sit in
    the shell's history or the process list."""
    out: dict[str, str] = {}
    used_stdin = False
    for item in items:
        name, sep, value = item.partition("=")
        name = name.strip()
        if not sep or not name:
            raise click.UsageError(f"{flag} takes KEY=VALUE (or KEY=- to read the value from stdin): {item!r}")
        if value == "-":
            if used_stdin:
                raise click.UsageError("only one value can be read from stdin")
            used_stdin = True
            value = (stdin or sys.stdin).read().rstrip("\n")
        if name in out:
            raise click.UsageError(f"{name} is named twice")
        out[name] = value
    return out


def request_change(agent: str, *, values: dict[str, str], config: dict[str, str], delete: list[str],
                   reason: str, call: Optional[Callable] = None) -> dict:
    """File the request; the request's card (names, what happens to each, fingerprints, the
    approval page). `config` values are non-secret and shown to the approver."""
    call = call or canopy_web.call
    reason = " ".join((reason or "").split())
    if not reason:
        raise click.UsageError("--reason must say why the agent needs this now; the approver reads it.")
    if not agent:
        raise click.ClickException("no agent: run inside an agent's session, or pass --agent <slug>")
    clash = sorted(set(values) & set(config))
    if clash:
        raise click.UsageError(f"named as both --set and --config: {', '.join(clash)}")
    if not (values or config or delete):
        raise click.UsageError("name at least one --set, --config or --delete")
    long = [f"{name} ({len(value)})" for name, value in sorted({**values, **config}.items())
            if len(value) > MAX_VALUE_LEN]
    if long:
        raise click.ClickException(f"too long to store: {', '.join(long)}. A vault value is at most {MAX_VALUE_LEN} "
                                   "characters; nothing was requested. Store one secret per name, not a bundle.")
    body = {"values": {**values, **config}, "delete": list(delete), "show": sorted(config), "reason": reason}
    try:
        return call("POST", f"/api/agents/{agent}/credential-requests", body)
    except canopy_web.CanopyError as exc:
        raise click.ClickException(f"canopy-web refused the credential change for {agent}: {exc}")


def describe(card: dict) -> str:
    """The request in a few lines: id, status, each name, and the approval page while pending."""
    lines = [f"#{card.get('id')} {card.get('status')} — {card.get('reason', '')}"]
    for c in card.get("changes") or []:
        what = c.get("change", "")
        if c.get("value") is not None:
            what += f" = {c['value']!r} (shown: non-secret)"
        elif c.get("fingerprint"):
            what += f" (hidden; {c.get('length')} chars, fingerprint {c['fingerprint']})"
        lines.append(f"  {c.get('name')}: {what}")
    if card.get("status") == "pending" and card.get("approval_url"):
        lines.append(f"  approve: {card['approval_url']}")
    elif card.get("error"):
        lines.append(f"  error: {card['error']}")
    elif card.get("decided_by"):
        lines.append(f"  decided by {card['decided_by']}")
    return "\n".join(lines)


@click.group("cred")
def agent_cred_group():
    """An agent's own vault: ask someone who manages it to change values in it."""


@agent_cred_group.command("request")
@click.option("--set", "sets", multiple=True, metavar="KEY=VALUE",
              help="A secret to set (new or changed). KEY=- reads the value from stdin. Never shown to anyone.")
@click.option("--config", "configs", multiple=True, metavar="KEY=VALUE",
              help="A NON-secret value to set (a version pin, a URL): shown to the approver as it is.")
@click.option("--delete", "deletes", multiple=True, metavar="KEY", help="A stored value to remove.")
@click.option("--reason", required=True, help="Why the agent needs this now, in one specific line. The approver reads it.")
@click.option("--agent", default="", help="Which agent's vault. Default: this session's agent.")
@click.option("--json", "as_json", is_flag=True, help="Print the request as JSON.")
def request_cmd(sets, configs, deletes, reason, agent, as_json):
    """Ask someone who manages this agent's vault to set or delete values in it; prints the approval page."""
    agent = agent or canopy_web.agent_context_slug()
    card = request_change(agent, values=_pairs(sets, "--set"), config=_pairs(configs, "--config"),
                          delete=list(deletes), reason=reason)
    if as_json:
        click.echo(json.dumps(card, indent=2))
        return
    click.echo(f"{agent}: credential change requested (#{card.get('id')}, {card.get('status')}). Someone who "
               f"manages {agent}'s vault approves it with a passkey; nothing changes until then.")
    click.echo(describe(card))


@agent_cred_group.command("requests")
@click.option("--status", default="", help="Only this status (pending, applied, failed, declined, cancelled, expired).")
@click.option("--agent", default="", help="Which agent. Default: this session's agent.")
@click.option("--json", "as_json", is_flag=True, help="Print the requests as JSON.")
def requests_cmd(status, agent, as_json):
    """This agent's credential change requests, newest first."""
    agent = agent or canopy_web.agent_context_slug()
    if not agent:
        raise click.ClickException("no agent: run inside an agent's session, or pass --agent <slug>")
    path = f"/api/agents/{agent}/credential-requests" + (f"?status={status}" if status else "")
    try:
        rows = canopy_web.call("GET", path)
    except canopy_web.CanopyError as exc:
        raise click.ClickException(f"canopy-web refused {agent}'s credential change requests: {exc}")
    if as_json:
        click.echo(json.dumps(rows, indent=2))
        return
    if not rows:
        click.echo(f"{agent}: no credential change requests")
        return
    for card in rows:
        click.echo(describe(card))


@agent_cred_group.command("withdraw")
@click.argument("request_id", type=int)
@click.option("--agent", default="", help="Which agent. Default: this session's agent.")
def withdraw_cmd(request_id, agent):
    """Withdraw a credential change request still waiting; nothing is changed."""
    agent = agent or canopy_web.agent_context_slug()
    if not agent:
        raise click.ClickException("no agent: run inside an agent's session, or pass --agent <slug>")
    try:
        card = canopy_web.call("DELETE", f"/api/agents/{agent}/credential-requests/{request_id}")
    except canopy_web.CanopyError as exc:
        raise click.ClickException(f"canopy-web refused to withdraw #{request_id} for {agent}: {exc}")
    click.echo(describe(card))
