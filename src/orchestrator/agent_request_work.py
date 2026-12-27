"""`canopy agent request-work` — hand work to the person's agent in ANOTHER organisation.

An agent's login cannot see an agent outside its own organisation, so `canopy agent dispatch`
stops at a 404 there and no `--approved` can carry the person's yes. This asks the person
instead (canopy-web `POST /api/me/work-requests/`): they read the whole brief and what their yes
covers, approve with their passkey, and canopy-web starts that agent's turn as their own
verified request. The work reports back to the conversation that asked.

A person may let one pair of their agents skip the passkey while they are talking to the first; canopy-web
then starts the work in the same call, and decides alone whether it may.
"""
from __future__ import annotations

import json
from pathlib import Path

import click

from orchestrator.agent_client import CanopyError

PATH = "/api/me/work-requests/"
#: canopy-web's own limits, checked here so a long brief fails before anything is sent.
TITLE_MAX, COVERS_MAX, BRIEF_MAX = 160, 300, 12000
_NO_ROUTE = "POST /api/me/work-requests/ -> 404"


def _body(slug: str, title: str, covers: str, brief: str) -> dict:
    fields = {"--slug": (slug, 100), "--title": (title, TITLE_MAX), "--covers": (covers, COVERS_MAX),
              "--prompt or --prompt-file": (brief, BRIEF_MAX)}
    for name, (value, most) in fields.items():
        if not value.strip():
            raise click.UsageError(f"{name} is required")
        if len(value.strip()) > most:
            raise click.UsageError(f"{name} is {len(value.strip())} characters; at most {most}")
    return {"agent": slug.strip(), "title": title.strip(), "covers": covers.strip(), "brief": brief.strip()}


@click.command("request-work")
@click.option("--slug", default="", help="The agent to hand the work to.")
@click.option("--title", default="", help="The work in one line: the first thing the person reads.")
@click.option("--covers", default="",
              help="What the person's yes covers, in their terms (\"build, merge and deploy product mail\"). "
                   "The agent asks again for anything outside it, so name every step they want done.")
@click.option("--prompt", default="", help="Everything the other agent is told; the person reads it word for word.")
@click.option("--prompt-file", type=click.Path(exists=True, dir_okay=False), default=None,
              help="Read the brief from a file.")
@click.option("--id", "request_id", type=int, default=None, help="Read a request you already made.")
@click.option("--json-output", "as_json", is_flag=True, help="Output as JSON")
def request_work(slug, title, covers, prompt, prompt_file, request_id, as_json):
    """Ask your person to hand work to their agent in another organisation.

    \b
    canopy agent request-work --slug ada --title "Let a product send its own mail" \\
        --covers "build, merge and deploy it on canopy-web" --prompt-file brief.md
    canopy agent request-work --id 41          # where it stands

    For an agent `canopy agent dispatch` cannot find because it is in another
    organisation. Inside your organisation, dispatch with --approved: no second yes.
    Nothing starts until the person approves, with their passkey, at the link this
    prints. Give them the link in your reply and end the turn: this conversation is
    told when they decline, and the work reports back here when it is done.

    It starts at once instead when they have let you do that for this agent
    (their Settings > Agents) and are typing to you in canopy now. This prints
    which of the two happened, and why it waits.
    """
    from orchestrator import canopy_web  # noqa: PLC0415 — lazy, like the group's other commands

    if request_id is not None and (slug or title or covers or prompt or prompt_file):
        raise click.UsageError("--id reads a request already made; leave the rest out")
    if prompt and prompt_file:
        raise click.UsageError("pass --prompt or --prompt-file, not both")
    try:
        if request_id is not None:
            got = canopy_web.call("GET", f"{PATH}{request_id}")
        else:
            brief = Path(prompt_file).read_text(encoding="utf-8") if prompt_file else prompt
            got = canopy_web.call("POST", PATH, _body(slug, title, covers, brief))
    except (CanopyError, RuntimeError) as e:
        text = str(e)
        if _NO_ROUTE in text:
            text += "\nThis canopy-web has no work requests yet. Ask the person to dispatch it themselves."
        raise click.ClickException(text)
    if as_json:
        click.echo(json.dumps(got))
        return
    click.echo(f"work request {got.get('id')} to {got.get('agent')}: {got.get('status')}. {got.get('outcome') or ''}".rstrip())
    if got.get("status") == "pending":
        click.echo("Nothing has started. SHOW THIS LINK TO THE PERSON — they read the brief and approve with "
                   "their passkey:")
        click.echo(f"\n  Approve at: {got.get('approve_url')}\n")
        if got.get("waits_because"):
            click.echo(f"It waits because {got['waits_because']}.")
    elif got.get("turn_id"):
        click.echo(f"turn {got['turn_id']} is doing it, and reports back to this conversation.")
        click.echo(f"The person can read what was sent, or stop it, at {got.get('approve_url')}")
