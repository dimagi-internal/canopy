"""`canopy agent ask` — one agent asks another for something and reads the answer.

A thin client of canopy-web's agent tasks (`/api/agent-tasks/`, docs/architecture/agent-tasks.md
there). The agent asked gets one turn with the question and must submit an answer matching a
JSON Schema. The agent asking needs no membership of the other's workspace inside one
organisation: the ask gets what its email would have got on that agent's access list.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import click

from orchestrator.agent_client import CanopyError
from orchestrator.agent_dispatch import ownership_fields, unreachable_agent_hint

PATH = "/api/agent-tasks/"
#: What an ask with no --schema answers with: its words.
ANSWER_SCHEMA = {"type": "object", "required": ["answer"], "additionalProperties": False,
                 "properties": {"answer": {"type": "string", "description": "The answer, in plain words."}}}
OPEN = ("queued", "running")
#: The server's long-poll ceiling, under the HTTP client's own timeout.
POLL_S = 20
#: How long past the ask's own deadline to keep reading, for the server to say it expired.
GRACE_S = 60

_monotonic = time.monotonic


def _read_schema(path: str | None) -> dict:
    if not path:
        return ANSWER_SCHEMA
    try:
        schema = json.loads(Path(path).read_text(encoding="utf-8"))
    except ValueError as e:
        raise click.ClickException(f"--schema is not JSON: {e}")
    if not isinstance(schema, dict):
        raise click.ClickException("--schema must be a JSON Schema object")
    return schema


def _wait(call, task: dict) -> dict:
    until = _monotonic() + float(task.get("timeout_s") or 900) + GRACE_S
    while task.get("status") in OPEN and _monotonic() < until:
        task = call("GET", f"{PATH}{task['id']}?wait_s={POLL_S}")
    return task


@click.command("ask")
@click.option("--slug", default="", help="The agent to ask.")
@click.option("--ask", "question", default="", help="What you are asking for, complete in itself.")
@click.option("--schema", type=click.Path(exists=True, dir_okay=False), default=None,
              help="A JSON Schema file the answer must match (default: {\"answer\": \"<text>\"}).")
@click.option("--name", default="ask", show_default=True,
              help="What kind of task it is; naming one of the agent's skills tells it to use that skill.")
@click.option("--timeout", "timeout_s", type=click.IntRange(30, 3600), default=900, show_default=True,
              help="Seconds before the ask fails unanswered.")
@click.option("--wait", is_flag=True, help="Wait for the answer and print it.")
@click.option("--id", "task_id", default="", help="Read an ask you already made instead of making one.")
def ask(slug, question, schema, name, timeout_s, wait, task_id):
    """Ask another agent for something and get its answer back.

    \b
    canopy agent ask --slug eva --ask "Which source is the funder list built from?" --wait
    canopy agent ask --id <id> --wait          # read it later

    Use this, not email to the agent's mailbox. The agent reads and answers only: it
    takes no outbound action for an ask. To hand it WORK, use `canopy agent dispatch`.
    Prints one JSON object {id, status, result, notes, error, turn_id}; exits 1 when the ask
    failed or was cancelled.
    """
    from orchestrator import canopy_web  # noqa: PLC0415 — lazy, like the group's other commands

    if task_id and (slug or question):
        raise click.UsageError("--id reads an ask already made; leave out --slug and --ask")
    if not task_id and not (slug.strip() and question.strip()):
        raise click.UsageError("pass --slug and --ask (or --id to read an ask already made)")
    try:
        if task_id:
            task = canopy_web.call("GET", f"{PATH}{task_id}")
        else:
            task = canopy_web.call("POST", PATH, {
                "agent": slug.strip(), "name": name, "instructions": question, "input": None,
                "output_schema": _read_schema(schema), "timeout_s": timeout_s,
                # canopy-web refuses an agent's ask with no owner (422 `ownership_required`). An ask
                # is read-and-answer, so its session is always AI-managed: there is nothing to hand off.
                **ownership_fields("managed")})
    except (CanopyError, RuntimeError) as e:
        raise click.ClickException(unreachable_agent_hint(slug, e) if slug else str(e))
    if wait:
        try:
            task = _wait(canopy_web.call, task)
        except (CanopyError, RuntimeError) as e:
            # The ask stands: say how to read it, or the next move is to ask again.
            raise click.ClickException(f"{e}\nThe ask was made. Read it with: canopy agent ask --id {task['id']} --wait")
    click.echo(json.dumps({k: task.get(k) for k in ("id", "status", "result", "notes", "error", "turn_id")}))
    if task.get("status") in OPEN:
        click.echo(f"Not answered yet. Read it with: canopy agent ask --id {task.get('id')} --wait", err=True)
    elif task.get("status") != "done":
        raise SystemExit(1)
