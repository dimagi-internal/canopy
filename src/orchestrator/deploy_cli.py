"""`canopy deploy <pr>`: start the deploy that puts a merged PR live, unless one already does.

Sessions whose changes merge close together each started a deploy of their own, seconds apart. So it looks before it
starts one and again after: when a run started earlier carries the change too, it cancels the one it started itself, and
no other.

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
import re
import subprocess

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


def _start(*args: str) -> tuple[int, str]:
    """(the id of the run it started, 0 when gh did not name it; what went wrong)."""
    try:
        r = subprocess.run(["gh", "workflow", "run", *args], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 0, str(exc)
    if r.returncode:
        return 0, (r.stderr or r.stdout).strip()[:200] or f"gh exited {r.returncode}"
    named = re.search(r"/actions/runs/(\d+)", r.stdout + r.stderr)
    return int(named[1]) if named else 0, ""


def _one_of_two(mine: int, number: int, repo: str, workflow: str, ships_tip: bool) -> str:
    """Another session may have started one in the seconds between the look and the start. When a run started before ``mine``
    carries the change and stays, cancel ``mine``; what was done, as text. GitHub itself replaces a waiting run by a newer
    one, so an earlier one still waiting counts only when it is there at two reads in a row."""
    seen: dict = {}
    found: dict = {}

    def read():
        deploys = Deploys(number, repo, workflow)
        ours = next((run for run, _ in deploys.going if run["databaseId"] == mine), None)
        if mine not in deploys.listed:
            return None, ""
        if ours is None or ours["status"] == "in_progress" or deploys.live:
            return 0, ""
        unsure = False
        for run, carries in deploys.going:
            begun = run["status"] == "in_progress"
            if run["databaseId"] >= mine or not (carries or begun or ships_tip):
                continue
            seen[run["databaseId"]] = seen.get(run["databaseId"], 0) + 1
            if carries and begun or (not begun and seen[run["databaseId"]] > 1):
                found["other"] = run
                return 0, ""
            unsure = True           # it has not said what it ships, or was seen waiting once
        return (None if unsure else 0), ""

    code, _ = wait_cli.wait_until(read, _SAYS_WITHIN, every=5)
    if code or not (other := found.get("other")):
        return ""
    if said := _gh("run", "cancel", str(mine), *(["--repo", repo] if repo else [])):
        return f"run {other['databaseId']} was started first and carries it too; run {mine} was NOT cancelled: {said}"
    return f"run {other['databaseId']} was started first and carries it: run {mine}, started by this command, is cancelled"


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
        found["inputs"], ships_tip = found["workflow"] = _workflow(repo, workflow, deploys.base)
        if ships_tip and (waiting := [run for run, _ in deploys.going if run["status"] != "in_progress"]):
            return 0, (f"{deploys.head}\nrun {waiting[-1]['databaseId']}: {waiting[-1]['status']}, and it ships "
                       f"{deploys.base} as it is when it starts, so it will carry this")
        if deploys.unread or deploys.unsure or any(run["status"] == "in_progress" for run, _ in deploys.going):
            return None, deploys.reading(workflow)[1]
        if not found.get("looked"):     # GitHub may list a run late: another look after a pause, before a second one is started
            found["looked"] = True
            return None, deploys.reading(workflow)[1]
        found["start"] = True
        return 0, "\n".join([deploys.head, *(f"run {run['databaseId']}: {run['conclusion']}, and it carried this change"
                                             for run in deploys.failed)])

    code, text = wait_cli.wait_until(wait_cli._first_say(read), _SAYS_WITHIN)
    if not code and not found["deploys"].live:
        wait_cli._answer_now()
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
        mine, said = _start(workflow, "--ref", found["deploys"].base, *in_repo,
                   *(a for name in sorted(found["inputs"] & set(says)) for a in ("-f", f"{name}={says[name]}")))
        if said:
            click.echo(f"not started: {said}")
            raise SystemExit(BAD)
        click.echo(f"started a deploy{f': run {mine}' if mine else ''}")
        if mine and (double := _one_of_two(mine, number, repo, workflow, found["workflow"][1])):
            click.echo(double)
    else:
        click.echo("no deploy started: none is needed")
    if wake and not found["deploys"].live:
        ctx.invoke(wait_cli.wait_deploy, number=number, workflow=workflow, wake=True, hours=hours, repo=repo,
                   seconds=wait_cli.DEFAULT_WAIT)
