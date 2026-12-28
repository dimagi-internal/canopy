"""`canopy pr-view`: `gh pr view`, for a token that may not read check results.

The GitHub token an agent is lent cannot be granted Checks, so in a private repo `gh pr view --json statusCheckRollup`
is refused, whatever else it asked for. This asks GitHub first and passes its answer on. Only when that one field is
refused does it read the rest, fill the field from the workflow jobs and commit statuses, in GitHub's own shape, and run
the caller's `--jq` on it. The fleet's rails run the refused form as this one (agent-core/gating-baseline.json).

Exit: what `gh` said, or 4 when the jobs could not be read either: never an empty list that reads as no checks.
"""
from __future__ import annotations

import json
import subprocess
import sys

import click

from orchestrator.wait_cli import _TOKEN_REFUSED, UNREADABLE, Unreadable, gh_json

FIELD = "statusCheckRollup"
_NOTE = (f"canopy: this token may not read check results, so {FIELD} holds the workflow jobs{{}}. "
         "A check another GitHub App posts is not in it.")


def _take(args: list, *names: str) -> tuple[str, list]:
    """The value of an option in any of its spellings, and the arguments without it."""
    value, rest, i = "", [], 0
    while i < len(args):
        a = args[i]
        if a in names:
            value, i = (args[i + 1] if i + 1 < len(args) else ""), i + 2
            continue
        name = next((n for n in names if n.startswith("--") and a.startswith(n + "=")), "")
        if name:
            value = a[len(name) + 1:]
        else:
            rest.append(a)
        i += 1
    return value, rest


def _listed(path: str, key: str) -> list:
    doc = gh_json(["api", path])
    if key not in doc:      # `gh api` prints a refusal as JSON on stdout
        raise Unreadable(f"{path}: {str(doc.get('message') or 'no answer')[:300]}")
    return doc[key] or []


def _check(item: dict, workflow: str) -> dict:
    return {"__typename": "CheckRun", "name": item.get("name"), "workflowName": workflow,
            "status": (item.get("status") or "").upper(), "conclusion": (item.get("conclusion") or "").upper(),
            "startedAt": item.get("started_at"), "completedAt": item.get("completed_at"), "detailsUrl": item.get("html_url")}


def rollup(sha: str, repo: str) -> tuple[list, str]:
    """The commit's checks as `gh` lists them (a check for each workflow job, and each commit status), and what to
    say about the statuses: a token may be refused those as well."""
    where = repo or "{owner}/{repo}"    # gh fills the placeholders from the checkout
    checks = []
    for run in _listed(f"repos/{where}/actions/runs?head_sha={sha}&per_page=100", "workflow_runs"):
        jobs = _listed(f"repos/{where}/actions/runs/{run['id']}/jobs?per_page=100", "jobs")
        checks += [_check(j, run.get("name")) for j in jobs or [run]]    # a run just queued has no jobs yet
    try:
        statuses = _listed(f"repos/{where}/commits/{sha}/status", "statuses")
    except Unreadable as exc:
        if _TOKEN_REFUSED not in str(exc):
            raise
        return checks, ". It may not read commit statuses either"
    return checks + [
        {"__typename": "StatusContext", "context": s.get("context"), "state": (s.get("state") or "pending").upper(),
         "targetUrl": s.get("target_url"), "startedAt": s.get("created_at")} for s in statuses], " and commit statuses"


@click.command("pr-view", context_settings={"ignore_unknown_options": True, "allow_interspersed_args": False},
               add_help_option=False)
@click.argument("args", nargs=-1, type=click.UNPROCESSED)
def pr_view(args: tuple):
    """`gh pr view`, with the checks filled in when this token may not read them. Takes the same arguments."""
    said = subprocess.run(["gh", "pr", "view", *args], capture_output=True, text=True)
    fields, rest = _take(list(args), "--json")
    template, _ = _take(rest, "--template", "-t")
    if not (said.returncode and _TOKEN_REFUSED in said.stderr and FIELD in fields and not template):
        click.echo(said.stdout, nl=False)
        click.echo(said.stderr, nl=False, err=True)
        sys.exit(said.returncode)
    query, rest = _take(rest, "--jq", "-q")
    repo, _ = _take(rest, "--repo", "-R")
    asked = [f for f in fields.split(",") if f != FIELD]
    try:
        pr = gh_json(["pr", "view", *rest, "--json", ",".join(dict.fromkeys([*asked, "headRefOid"]))])
        checks, statuses = rollup(pr["headRefOid"], repo)
    except Unreadable as exc:
        click.echo(f"{said.stderr.strip()}\nNor could its workflow jobs be read: {exc}", err=True)
        sys.exit(UNREADABLE)
    text = json.dumps({**{f: pr.get(f) for f in asked}, FIELD: checks})
    if query:
        ran = subprocess.run(["jq", "-rc", query], input=text, capture_output=True, text=True)
        if ran.returncode:
            click.echo(ran.stderr.strip(), err=True)
            sys.exit(ran.returncode)
        text = ran.stdout.rstrip("\n")
    click.echo(text)
    click.echo(_NOTE.format(statuses), err=True)
