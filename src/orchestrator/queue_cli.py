"""`canopy queue jump|tidy`: the one way to move a pull request to the front of a merge queue.

GitHub's own jump (`enqueuePullRequest` with `jump: true`) rebuilds everything behind it, so the builds
already running for other pull requests are thrown away and start over. The fleet baseline refuses that raw
call in an agent's session (`agent-core/gating-baseline.json`) and names this instead.

    canopy queue jump 42 --reason "main is red until this lands" [-R o/r]
        waits, at most 240 s, until the queue is building nothing for another PR, then moves #42 first. It names
        the PRs it moved past and records the reason in a comment on #42. Exit 3: a build is still
        running and nothing was changed; run it again.
    canopy queue tidy [-R o/r] [--apply]
        the queue runs still going whose queue build is gone. They hold test machines for a commit
        nothing will merge. --apply cancels those, and no other run. `jump` does this too when it jumped.

There is no option to jump over a running build. Only a PR already in the queue can jump: putting one
there is a merge (`gh pr merge <n>`), with its own rules about who may.
"""
from __future__ import annotations

import subprocess

import click

from orchestrator import wait_cli
from orchestrator.wait_cli import BAD, NOT_YET, UNREADABLE, Unreadable, gh_json

#: Queue states in which a build is running, or has finished and is about to merge.
BUILDING = {"AWAITING_CHECKS", "MERGEABLE", "LOCKED"}
_QUEUE_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){pullRequest(number:$number)"
    "{id state headRefOid mergeQueueEntry{position} mergeQueue{entries(first:100){totalCount "
    "nodes{position state pullRequest{number title}}}}}}}")
_DEQUEUE = "mutation($id:ID!){dequeuePullRequest(input:{id:$id}){clientMutationId}}"
_ENQUEUE = ("mutation($id:ID!,$head:GitObjectID!,$jump:Boolean!){enqueuePullRequest("
            "input:{pullRequestId:$id,expectedHeadOid:$head,jump:$jump}){mergeQueueEntry{position}}}")


class Refused(Exception):
    """The jump cannot be made; the message says why."""


def _names(entries: list) -> str:
    return ", ".join(f"#{e['pullRequest']['number']}" for e in entries)


def read_queue(number: int, repo: str) -> tuple[dict, list, list]:
    """(the PR, the other entries in front of it, those of all the others that are building)."""
    pr = wait_cli._pull_request(_QUEUE_QUERY, number, repo, checks=True)
    if not pr:
        raise Unreadable(f"PR #{number} not found")
    entry, queue = pr.get("mergeQueueEntry"), (pr.get("mergeQueue") or {}).get("entries") or {}
    if not entry:
        raise Refused(f"PR #{number} ({pr.get('state')}) is not in a merge queue. Queue it first: gh pr merge {number}")
    nodes = queue.get("nodes") or []
    if (queue.get("totalCount") or 0) > len(nodes):
        raise Unreadable("the queue is longer than one page, so not every running build is known")
    others = [e for e in nodes if e["pullRequest"]["number"] != number]
    return pr, [e for e in others if e["position"] < entry["position"]], [e for e in others if e["state"] in BUILDING]


def _mutate(query: str, **fields) -> dict:
    args = [a for key, value in fields.items()
            for a in ("-F" if isinstance(value, bool) else "-f", f"{key}={str(value).lower() if isinstance(value, bool) else value}")]
    doc = gh_json(["api", "graphql", "-f", f"query={query}", *args])
    if doc.get("errors") or not doc.get("data"):
        raise Unreadable("; ".join(str(e.get("message") or "") for e in doc.get("errors") or [])[:300] or "no answer")
    return doc["data"]


def move_first(pr: dict, number: int) -> None:
    """Out of the queue and back in at the front. Put back in the ordinary way when the front is refused."""
    _mutate(_DEQUEUE, id=pr["id"])
    try:
        _mutate(_ENQUEUE, id=pr["id"], head=pr["headRefOid"], jump=True)
    except Unreadable as exc:
        try:
            _mutate(_ENQUEUE, id=pr["id"], head=pr["headRefOid"], jump=False)
            back = "It is queued again, at the back"
        except Unreadable:
            back = f"It is now OUT of the queue: gh pr merge {number}"
        raise Refused(f"GitHub did not move #{number} to the front: {exc}. {back}") from exc


def _status(doc) -> str:
    return str(doc.get("status") or "") if isinstance(doc, dict) else ""


def orphan_runs(repo: str) -> list:
    """Queue runs not finished whose queue branch is gone. The branch is read one run at a time,
    after the list, and only GitHub's own 404 counts as gone."""
    where = repo or "{owner}/{repo}"
    runs = [r for status in ("queued", "in_progress")
            for r in gh_json(["api", f"repos/{where}/actions/runs?event=merge_group&status={status}&per_page=100"]
                             ).get("workflow_runs") or []]
    if not runs:
        return []
    # A token that may not read branches is told 404 for every one of them.
    default = gh_json(["api", f"repos/{where}"]).get("default_branch")
    if not (gh_json(["api", f"repos/{where}/git/ref/heads/{default}"]).get("object") or {}).get("sha"):
        raise Unreadable("this token cannot read the repo's branches, so no queue build is known to be gone")
    return [r for r in {r["id"]: r for r in runs}.values()
            if str(r.get("head_branch") or "").startswith("gh-readonly-queue/")
            and _status(gh_json(["api", f"repos/{where}/git/ref/heads/{r['head_branch']}"])) == "404"]


def _gh(*args: str) -> str:
    """Run a gh write; '' when it worked, else what it said."""
    try:
        r = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return str(exc)
    return "" if r.returncode == 0 else ((r.stderr or r.stdout).strip()[:200] or f"gh exited {r.returncode}")


def tidy(repo: str, apply: bool) -> list:
    """One line per run whose queue build is gone, cancelled when `apply`."""
    lines = []
    for run in orphan_runs(repo):
        line = f"run {run['id']} ({run.get('name')}, {run.get('status')}): its queue build {run['head_branch']} is gone"
        if apply:
            said = _gh("api", "-X", "POST", f"repos/{repo or '{owner}/{repo}'}/actions/runs/{run['id']}/cancel")
            line += f"; NOT cancelled: {said}" if said else "; cancelled"
        lines.append(line)
    return lines


_repo = click.option("--repo", "-R", default="", metavar="OWNER/REPO", help="Default: the current directory's repo.")


@click.group("queue")
def queue_group():
    """The merge queue: move one PR to the front without throwing away a running build."""


@queue_group.command("jump")
@click.argument("number", type=int)
@click.option("--reason", required=True, help="Why this one cannot wait its turn. Posted on the PR.")
@_repo
@wait_cli._seconds
def jump_cmd(number: int, reason: str, repo: str, seconds: int):
    """Move queued PR NUMBER to the front, once no other PR's build is running.

    Exit 0 moved (or already first), 1 it cannot be, 3 a build is running: nothing changed, run it again,
    4 GitHub could not be read. Give the Bash call a timeout of 270000.
    """
    if len(reason.split()) < 3:
        raise click.UsageError("--reason: say why this pull request cannot wait its turn, in a sentence.")
    found: dict = {}

    def read():
        pr, ahead, building = read_queue(number, repo)
        found.update(pr=pr, ahead=ahead)
        if not ahead:
            return 0, f"PR #{number} is already at the front of the queue"
        text = f"PR #{number} would move past {_names(ahead)}"
        if building:
            return None, f"{text}. Building now, and a jump would throw it away: {_names(building)}"
        return 0, text

    try:
        code, text = wait_cli.wait_until(read, seconds)
        if code or not found["ahead"]:
            click.echo(text)
            click.echo({0: "nothing to do", NOT_YET: "not moved: a build is running. Run this again"}.get(
                code, "GitHub could not be read"))
            raise SystemExit(code)
        move_first(found["pr"], number)
    except Refused as exc:
        click.echo(str(exc))
        raise SystemExit(BAD) from exc
    except Unreadable as exc:
        click.echo(f"not moved: {exc}")
        raise SystemExit(UNREADABLE) from exc
    past = _names(found["ahead"])
    click.echo(f"PR #{number} is first in the queue, moved past {past}")
    said = _gh("pr", "comment", str(number), *(["--repo", repo] if repo else []), "--body",
               f"Moved to the front of the merge queue, past {past}. No build was running. Reason: {reason}")
    if said:
        click.echo(f"the reason is NOT on the PR ({said}): put it in your report")
    try:
        for line in tidy(repo, True):
            click.echo(line)
    except Unreadable as exc:
        click.echo(f"left-over queue runs not looked for: {exc}")


@queue_group.command("tidy")
@_repo
@click.option("--apply", is_flag=True, help="Cancel them. Without it, only list them.")
def tidy_cmd(repo: str, apply: bool):
    """Queue runs still going whose queue build is gone; --apply cancels those and no others."""
    try:
        lines = tidy(repo, apply)
    except Unreadable as exc:
        click.echo(f"GitHub could not be read: {exc}")
        raise SystemExit(UNREADABLE) from exc
    click.echo("\n".join(lines) or "no queue run is left over")
