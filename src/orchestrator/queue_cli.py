"""`canopy queue merge|restack|jump|tidy`: several pull requests merged one after another, one moved off another that merged,
and the merge queue's front.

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

    git push && canopy queue merge 11 [-R o/r]
        queues exactly the commit just pushed: it waits until GitHub shows it on the PR.

    canopy queue merge 11 12 13 [-R o/r]
        for a repo with no merge queue. One PR at a time, in the order given: bring it up to date with its base
        branch, wait for its checks, squash-merge it, go on. Exit 3: not finished; run it again, it reads from
        GitHub what is left. With a merge queue it queues them instead.

    canopy queue restack 12 [-R o/r]
        #12 was built on a PR that is merged now, squashed: move only #12's own commits onto main and push them (`restack.py`).

There is no option to jump over a running build. Only a PR already in the queue can jump: putting one
there is a merge (`gh pr merge <n>`), with its own rules about who may.
"""
from __future__ import annotations

import subprocess

import click

from orchestrator import restack, wait_cli
from orchestrator.wait_cli import _MERGE_QUERY, BAD, NOT_YET, UNREADABLE, Unreadable, gh_json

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
    """Merge several PRs one after another; move one off a merged PR it was built on; move one to the front of a merge queue; tidy the queue's runs."""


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


@queue_group.command("restack")
@click.argument("number", type=int)
@_repo
@click.option("--after", default="", metavar="COMMIT", help="The last commit that is NOT this PR's own, when canopy cannot tell.")
def restack_cmd(number: int, repo: str, after: str):
    """Move PR NUMBER off a merged PR it was built on: only its own commits, onto the base branch, and push them.

    Run it in a checkout of that repo, with nothing uncommitted. The move is made in a folder of its own and compared
    with what was there; only then is it pushed, and never over a commit it did not see. On a conflict, or any doubt,
    nothing has changed. It does not merge the PR.

    Exit 0 moved and pushed, 1 refused or not all done (it says which), 3 GitHub has not taken in the last push, 4 GitHub could not be read.
    """
    try:
        click.echo(restack.restack(number, repo, after))
    except restack.Refused as exc:
        click.echo(f"PR #{number} is not moved: {exc}")
        raise SystemExit(BAD) from exc
    except restack.Unfinished as exc:
        click.echo(str(exc))
        raise SystemExit(BAD) from exc
    except restack.NotYet as exc:
        click.echo(f"PR #{number} is not moved yet: {exc}. Run this again")
        raise SystemExit(NOT_YET) from exc
    except Unreadable as exc:
        click.echo(f"GitHub could not be read: {exc}")
        raise SystemExit(UNREADABLE) from exc


MERGED, QUEUED, STOPPED, WAITING = "merged", "queued", "stopped", "waiting"
#: GitHub's own word that nothing stands in the way. UNSTABLE and BLOCKED are not that.
_MAY_MERGE = {"CLEAN", "HAS_HOOKS"}


def _read(number: int, repo: str) -> dict:
    pr = wait_cli._pull_request(_MERGE_QUERY, number, repo, rest=True)
    if not pr:
        raise Unreadable(f"PR #{number} not found")
    return pr


def _pushed_since(dropped: str, pr: dict, repo: str) -> bool:
    """Did the PR get its last commit after the queue dropped it? The commit's own date is when it was made, which can be
    before the drop. What GitHub first ran or was told on it dates the push; nothing yet means it has only just come."""
    where, sha = repo or "{owner}/{repo}", pr["headRefOid"]
    runs = gh_json(["api", f"repos/{where}/actions/runs?head_sha={sha}&per_page=100"])
    statuses = gh_json(["api", f"repos/{where}/commits/{sha}/status"])
    if "workflow_runs" not in runs:         # a token that may not read them
        return pr["commits"]["nodes"][-1]["commit"]["committedDate"] >= dropped
    seen = [r["created_at"] for r in [*runs["workflow_runs"], *(statuses.get("statuses") or [])]]
    return not seen or min(seen) > dropped


def _into_queue(number: int, repo: str, pr: dict) -> tuple[str, str]:
    """The base branch has a merge queue, which does all of this itself: put the PR in, once."""
    if pr["isInMergeQueue"] or pr["autoMergeRequest"]:
        verdict, text = wait_cli.read_merge(number, repo)
        return {0: MERGED, BAD: STOPPED}.get(verdict, QUEUED), text
    verdict, text = wait_cli.read_checks(number, repo)
    if verdict == BAD:
        return STOPPED, text
    if pr.get("over_rest"):
        known = "it is not in the merge queue" if pr["isInMergeQueue"] is False else "whether it is in the merge queue is not known"
        raise Unreadable(f"#{number}: {known}, and only GraphQL can put a PR in a merge queue. Run this again after the reset "
                         f"({pr['over_rest']})")
    dropped = next(iter((pr.get("timelineItems") or {}).get("nodes") or []), None)
    if dropped and not _pushed_since(dropped["createdAt"], pr, repo):
        return STOPPED, f"{wait_cli._ejection(pr)}\nnothing was pushed since. Read why, then: gh pr merge {number} --auto"
    said = _gh("pr", "merge", str(number), "--auto", "--match-head-commit", pr["headRefOid"],
               *(["--repo", repo] if repo else []))
    return (STOPPED, f"GitHub did not queue it: {said}") if said else (QUEUED, "")


def _squash(number: int, repo: str, head: str, over_rest: bool) -> str:
    """Squash-merge the PR as commit ``head``; "" when it worked, else what GitHub said. `gh pr merge` is GraphQL, so with
    that allowance used up it is the REST merge, which is bound to the same commit and the same rules."""
    if not over_rest:
        said = _gh("pr", "merge", str(number), "--squash", "--match-head-commit", head, *(["--repo", repo] if repo else []))
        if not wait_cli._is_rate_limit(said):
            return said
    return _gh("api", "-X", "PUT", f"repos/{repo or '{owner}/{repo}'}/pulls/{number}/merge", "-f", "merge_method=squash",
               "-f", f"sha={head}")


def advance(number: int, repo: str, tried: set) -> tuple[str, str]:
    """Take one PR as far towards its merge as it goes now: (where it stands, why).

    ``tried`` is what this call has seen or asked for, by commit. The head is read before its checks and the merge is
    bound to it, so a push in between is refused by GitHub, never merged unchecked."""
    pr = _read(number, repo)
    head, base = pr["headRefOid"], pr["baseRefName"]
    if pr["state"] == "MERGED":
        return MERGED, wait_cli._last_push(number, pr, repo)[1]
    if pr["state"] != "OPEN":
        return STOPPED, "it was closed without a merge"
    if pr["isDraft"]:
        return STOPPED, "it is a draft"
    pushed, said = wait_cli._last_push(number, pr, repo)
    if pushed != 0:         # right after a push GitHub may still show, and queue, the commit from before it
        return (WAITING if pushed is None else STOPPED), said
    if pr["isMergeQueueEnabled"]:
        return _into_queue(number, repo, pr)
    verdict, text = wait_cli.read_checks(number, repo)      # a conflict too
    if verdict == BAD:
        return STOPPED, text
    where = repo or "{owner}/{repo}"
    compared = gh_json(["api", f"repos/{where}/compare/{base}...{head}?per_page=1"])
    if "behind_by" not in compared:
        raise Unreadable(f"#{number} against {base}: {compared.get('message') or 'no answer'}")
    if compared["behind_by"]:
        if ("update", head) not in tried:
            tried.add(("update", head))
            if said := _gh("api", "-X", "PUT", f"repos/{where}/pulls/{number}/update-branch", "-f", f"expected_head_sha={head}"):
                return STOPPED, f"GitHub did not bring it up to date with {base}: {said}"
        return WAITING, f"being brought up to date with {base}, then its checks run again"
    if verdict is None:
        return WAITING, text
    state = pr["mergeStateStatus"]
    if state not in _MAY_MERGE:
        # Read once more before believing it: GitHub works this out a moment after the last check ends.
        if state == "UNKNOWN" or ("state", head) not in tried:
            tried.add(("state", head))
            return WAITING, f"its checks passed; GitHub calls it {state}"
        return STOPPED, f"its checks passed, but GitHub calls it {state}: a review or another rule of {base} is not met"
    said = _squash(number, repo, head, bool(pr.get("over_rest")))
    if _read(number, repo)["state"] == "MERGED":        # an error can still have merged it
        return MERGED, ""
    return (STOPPED, f"GitHub did not merge it: {said}") if said else (WAITING, "merge asked for")


@queue_group.command("merge")
@click.argument("numbers", type=int, nargs=-1, required=True)
@_repo
@wait_cli._seconds
def merge_cmd(numbers: tuple, repo: str, seconds: int):
    """Merge PRs NUMBERS one after another, each up to date with its base branch and with its checks passed.

    For a repo with no merge queue; with one, they are queued instead. Right after a push it waits until GitHub shows the
    pushed commit, so `git push && canopy queue merge N` merges that one and never the one before it. A PR that cannot merge (a failed or missing
    check, a draft, a conflict, a rule of the branch) is left alone and named, and the rest go on. It squash-merges with
    your own GitHub sign-in and never past a rule.

    Exit 0 all merged, 1 finished but not all of them merged, 3 not finished (run it again) or in a merge queue,
    4 GitHub could not be read. Give the Bash call a timeout of 270000.
    """
    numbers = tuple(dict.fromkeys(numbers))
    done: dict = {}
    tried: set = set()

    def read():
        for number in numbers:
            if number not in done:
                status, why = advance(number, repo, tried)
                if status == WAITING:
                    return None, f"waiting for #{number}: {why}"
                done[number] = status, why
        return 0, ""

    code, text = wait_cli.wait_until(read, seconds)
    for number, (status, why) in done.items():
        if status == STOPPED:
            click.echo("\n".join(filter(None, [f"#{number} is not merged: {why}", wait_cli._why(why)])))
        elif status == MERGED and why:
            click.echo(why)
    if text:
        click.echo(text)
    named = {status: ", ".join(f"#{n}" for n in numbers if done.get(n, ("",))[0] == status) for status in (MERGED, QUEUED)}
    if named[MERGED]:
        click.echo(f"merged: {named[MERGED]}")
    if named[QUEUED]:
        click.echo(f"this branch has a merge queue, which merges them by itself. Queued, not merged yet: {named[QUEUED]}. Wait: "
                   f"canopy wait pr <n>{f' --repo {repo}' if repo else ''} --merged")
    if later := [f"#{n}" for n in numbers if n not in done][1:]:
        click.echo(f"not looked at yet: {', '.join(later)}")
    if code == NOT_YET:
        click.echo("not finished: run this again")
    elif code == 0:
        code = BAD if any(s == STOPPED or (s == MERGED and why) for s, why in done.values()) else NOT_YET if named[QUEUED] else 0
    raise SystemExit(code)
