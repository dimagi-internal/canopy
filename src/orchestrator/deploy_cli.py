"""`canopy deploy <pr>`: start the deploy that puts a merged PR live, unless one already does.

Sessions whose changes merge close together each started a deploy of their own, and one was thrown away.

    canopy deploy 42 [-R o/r]           starts one only when the change is not live and no run will carry it
    canopy deploy 42 --wake             and then end your turn: canopy starts this conversation again when it is live

It counts as the `gh workflow run` it is for every rule about that (agent-core/gating_guard.py `_stands_for`).
Exit: 0 live, on its way or started · 1 not started, and why · 3 a run just began and has not said what it ships: run
it again · 4 GitHub could not be read, so nothing was started.
"""
from __future__ import annotations

import base64
import getpass
import os

import click
import yaml

from orchestrator import wait_cli
from orchestrator.canopy_web import agent_context_slug
from orchestrator.queue_cli import _gh
from orchestrator.wait_cli import BAD, Deploys, Unreadable

#: How long to wait for a run that just began to say what it ships.
_SAYS_WITHIN = 60


def _workflow(repo: str, workflow: str, base: str) -> tuple[set, bool]:
    """(the inputs a hand-started run takes, whether a waiting run ships the branch as it is once it starts)."""
    doc = wait_cli.gh_json(["api", f"repos/{repo or '{owner}/{repo}'}/contents/.github/workflows/{workflow}?ref={base}"])
    if "content" not in doc:
        raise Unreadable(f"{workflow}: {doc.get('message') or 'no answer'}")
    text = base64.b64decode(doc["content"]).decode("utf-8", "replace")
    try:
        parsed = yaml.safe_load(text)
        started_by = parsed.get("on", parsed.get(True))         # YAML reads a bare `on` as true
        by_hand = started_by.get("workflow_dispatch") if isinstance(started_by, dict) else None
        inputs = set((by_hand or {}).get("inputs") or {})
    except (yaml.YAMLError, AttributeError) as exc:
        raise Unreadable(f"{workflow} could not be understood: {exc}") from exc
    return inputs, wait_cli.SHIPS_TIP in text


def _me() -> str:
    session = os.environ.get("CLAUDE_CODE_SESSION_ID", "")[:8]
    return " ".join(filter(None, [agent_context_slug() or getpass.getuser(), session]))


@click.command("deploy")
@wait_cli._pr_number
@click.option("--reason", default="", help="What ships. Default: the PR's number and title.")
@click.option("--workflow", default=wait_cli.DEPLOY, show_default=True, help="The deploy workflow's file name.")
@wait_cli._wake_flag
@wait_cli._hours
@wait_cli._repo
@click.pass_context
def deploy_cmd(ctx: click.Context, number: int, reason: str, workflow: str, wake: bool, hours: int, repo: str):
    """Start the deploy that puts merged PR NUMBER live, unless it is live or a run on its way carries it.

    An open `deploy-hold` issue stops it. Exit 0 live, on its way or started, 1 not started, 3 not known yet (run it
    again), 4 GitHub could not be read. Follow it with `canopy wait deploy NUMBER`, or with --wake here.
    """
    found: dict = {}

    def read():
        deploys = found["deploys"] = Deploys(number, repo, workflow)
        if deploys.state != "MERGED":
            return BAD, f"{deploys.head}. Merge it first"
        if deploys.live or any(carries for _, carries in deploys.going):
            return 0, deploys.reading(workflow)[1]
        found["inputs"], ships_tip = _workflow(repo, workflow, deploys.base)
        if ships_tip and (waiting := [run for run, _ in deploys.going if run["status"] != "in_progress"]):
            return 0, (f"{deploys.head}\nrun {waiting[-1]['databaseId']}: {waiting[-1]['status']}, and it ships "
                       f"{deploys.base} as it is when it starts, so it will carry this")
        if any(run["status"] == "in_progress" for run, _ in deploys.going):
            return None, deploys.reading(workflow)[1]
        found["start"] = True
        return 0, "\n".join([deploys.head, *(f"run {run['databaseId']}: {run['conclusion']}, and it carried this change"
                                             for run in deploys.failed)])

    code, text = wait_cli.wait_until(read, _SAYS_WITHIN)
    click.echo(text)
    if code:
        raise SystemExit(code)
    in_repo = ["--repo", repo] if repo else []
    if found.get("start"):
        try:
            holds = wait_cli.gh_json(["issue", "list", "--label", "deploy-hold", "--state", "open", "--json", "title,url", *in_repo])
        except Unreadable as exc:
            click.echo(f"not started: whether deploys are on hold could not be read: {exc}")
            raise SystemExit(wait_cli.UNREADABLE) from None
        if holds:
            click.echo("not started, deploys are on hold: " + "; ".join(f"{h['title']} {h['url']}" for h in holds))
            raise SystemExit(BAD)
        says = {"reason": reason or f"#{number}: {found['deploys'].title}", "session": _me()}
        said = _gh("workflow", "run", workflow, "--ref", found["deploys"].base, *in_repo,
                   *(a for name in sorted(found["inputs"] & set(says)) for a in ("-f", f"{name}={says[name]}")))
        if said:
            click.echo(f"not started: {said}")
            raise SystemExit(BAD)
        click.echo("started a deploy")
    else:
        click.echo("no deploy started: none is needed")
    if wake and not found["deploys"].live:
        ctx.invoke(wait_cli.wait_deploy, number=number, workflow=workflow, wake=True, hours=hours, repo=repo,
                   seconds=wait_cli.DEFAULT_WAIT)
