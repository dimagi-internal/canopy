"""`canopy pr-view`, `pr-list` and `pr-checks`: `gh pr view`, `list` and `checks`, for a token that may not read check results.

The GitHub token an agent is lent cannot be granted Checks, so in a private repo `gh pr checks`, and any
`--json statusCheckRollup`, is refused, whatever else it asked for. Each of these asks GitHub first, with the arguments as
given, and passes its answer on. Only when the checks are refused does it read the rest, fill them in from the workflow
jobs and commit statuses, in GitHub's own shape, and run the caller's `--jq` on it. The fleet's rails run the refused
forms as these (agent-core/gating-baseline.json).

Exit: what `gh` said, or 4 when the jobs could not be read either: never an empty list that reads as no checks.
`pr-checks` without `--json` answers as `canopy wait pr` does: 0 passed, 1 failed, 3 still running.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import click

from orchestrator.wait_cli import (_TOKEN_REFUSED, DEFAULT_WAIT, UNREADABLE, Unreadable, _bucket, _finish, gh_json,
                                   read_checks, wait_until)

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


def _repo_of(url: str) -> str:
    """The `owner/repo` a pull request's address names: the one asked about, whichever checkout this runs in."""
    m = re.match(r"https?://[^/]+/([^/]+/[^/]+)/pull/", url or "")
    return m.group(1) if m else ""


def _ask(verb: str, args: list) -> tuple[subprocess.CompletedProcess, bool]:
    """GitHub's own answer, and whether it refused this token the checks."""
    said = subprocess.run(["gh", "pr", verb, *args], capture_output=True, text=True)
    return said, bool(said.returncode and _TOKEN_REFUSED in said.stderr)


def _pass_on(said: subprocess.CompletedProcess) -> None:
    click.echo(said.stdout, nl=False)
    click.echo(said.stderr, nl=False, err=True)
    sys.exit(said.returncode)


def _unreadable(said: subprocess.CompletedProcess, exc: Exception) -> None:
    click.echo(f"{said.stderr.strip()}\nNor could its workflow jobs be read: {exc}", err=True)
    sys.exit(UNREADABLE)


def _print(doc, query: str, statuses: str) -> None:
    text = json.dumps(doc)
    if query:
        ran = subprocess.run(["jq", "-rc", query], input=text, capture_output=True, text=True)
        if ran.returncode:
            click.echo(ran.stderr.strip(), err=True)
            sys.exit(ran.returncode)
        text = ran.stdout.rstrip("\n")
    click.echo(text)
    click.echo(_NOTE.format(statuses), err=True)


_AS_GIVEN = {"context_settings": {"ignore_unknown_options": True, "allow_interspersed_args": False}, "add_help_option": False}


def _fields_filled(verb: str, args: list) -> None:
    """`gh pr view|list <args>`, with `statusCheckRollup` filled in when it is refused."""
    said, refused = _ask(verb, args)
    fields, rest = _take(args, "--json")
    template, _ = _take(rest, "--template", "-t")
    if not (refused and FIELD in fields.split(",") and not template):
        _pass_on(said)
    query, rest = _take(rest, "--jq", "-q")
    asked = [f for f in fields.split(",") if f != FIELD]
    try:
        got = gh_json(["pr", verb, *rest, "--json", ",".join(dict.fromkeys([*asked, "headRefOid", "url"]))])
        prs = got if isinstance(got, list) else [got]
        with ThreadPoolExecutor(4) as pool:
            read = list(pool.map(lambda pr: rollup(pr["headRefOid"], _repo_of(pr.get("url"))), prs))
    except Unreadable as exc:
        _unreadable(said, exc)
    filled = [{**{f: pr.get(f) for f in asked}, FIELD: checks} for pr, (checks, _) in zip(prs, read, strict=True)]
    _print(filled if isinstance(got, list) else filled[0], query, next((s for _, s in read), ""))


@click.command("pr-view", **_AS_GIVEN)
@click.argument("args", nargs=-1, type=click.UNPROCESSED)
def pr_view(args: tuple):
    """`gh pr view`, with the checks filled in when this token may not read them. Takes the same arguments."""
    _fields_filled("view", list(args))


@click.command("pr-list", **_AS_GIVEN)
@click.argument("args", nargs=-1, type=click.UNPROCESSED)
def pr_list(args: tuple):
    """`gh pr list`, with the checks filled in when this token may not read them. Takes the same arguments."""
    _fields_filled("list", list(args))


#: `gh pr checks --json` names, from the shape `rollup` gives.
def _as_check(c: dict) -> dict:
    state = c.get("state") or (c.get("conclusion") if c.get("status") == "COMPLETED" else c.get("status")) or "PENDING"
    return {"name": c.get("name") or c.get("context"), "state": state, "bucket": _bucket(state),
            "workflow": c.get("workflowName") or "", "link": c.get("detailsUrl") or c.get("targetUrl") or "",
            "startedAt": c.get("startedAt"), "completedAt": c.get("completedAt"), "description": "", "event": ""}


@click.command("pr-checks", **_AS_GIVEN)
@click.argument("args", nargs=-1, type=click.UNPROCESSED)
def pr_checks(args: tuple):
    """`gh pr checks`, read from the workflow jobs when this token may not read them. Takes the same arguments."""
    said, refused = _ask("checks", list(args))
    if not refused:
        _pass_on(said)
    fields, rest = _take(list(args), "--json")
    query, rest = _take(rest, "--jq", "-q")
    template, rest = _take(rest, "--template", "-t")
    _, rest = _take(rest, "--interval", "-i")
    if template:
        _pass_on(said)
    watch = "--watch" in rest
    if "--required" in rest:
        click.echo("canopy: this token cannot tell which checks are required, so all of them are here.", err=True)
    rest = [a for a in rest if a not in ("--watch", "--required", "--fail-fast", "--web", "-w")]
    try:
        pr = gh_json(["pr", "view", *rest, "--json", "number,headRefOid,url"])
        repo = _repo_of(pr.get("url"))
        if fields:
            checks, statuses = rollup(pr["headRefOid"], repo)
    except Unreadable as exc:
        _unreadable(said, exc)
    if fields:
        return _print([{f: _as_check(c).get(f) for f in fields.split(",")} for c in checks], query, statuses)
    _finish(*wait_until(lambda: read_checks(pr["number"], repo), DEFAULT_WAIT if watch else 0))
