# Shipping: after the merge

> Detail for the ship loop, [`shipping.md`](shipping.md). Read it when you merged canopy-web, a merge is refused as not mergeable, you are about to say a page works, or production needs a change now. A step named here and not found here is there.

## Merging from a worktree, and work that stranded

**From a worktree, drop `--delete-branch`.** emdash runs each turn in a worktree while `main` is
checked out elsewhere, so `git checkout main` and `gh pr merge --delete-branch` fail with "main
already checked out."

**A merged PR does not mean YOUR commits landed.** Anything `origin/main..HEAD` lists is unlanded
and reachable only from the branch — open another PR. Nothing errors when work strands, which is
what makes this check load-bearing.

## `not mergeable` right after the base branch moved

**`not mergeable` right after the base branch moved is usually TRANSIENT — re-read before you
"fix" anything.** When a sibling's PR lands while your turn is open, the sequence is:

```
$ gh pr merge 202 --squash
GraphQL: Base branch was modified. Review and try the merge again.   # real: main moved
$ git fetch origin main && git merge origin/main && git push
$ gh pr merge 202 --squash
GraphQL: Pull Request is not mergeable (mergePullRequest)            # usually NOT real
```

The second error reads like a conflict and is not one. GitHub recomputes mergeability
asynchronously after a push, and `gh pr merge` refuses while that is still `UNKNOWN`. **Read the
state instead of believing the error:**

```bash
gh pr view <n> --json mergeable,mergeStateStatus -q '{m:.mergeable,s:.mergeStateStatus}'
# MERGEABLE / CLEAN  -> transient; just call gh pr merge again
# CONFLICTING / DIRTY -> real; resolve it
```

Doing this backwards is the expensive part: a turn that trusts the message starts resolving a
conflict that does not exist — re-merging, or force-pushing over a clean branch.

## A canopy-web merge: whoever merges it deploys it, at once

Merging canopy-web does not deploy it, and a merged change that sits undeployed is not shipped. So
the one who merged a canopy-web change deploys it straight after, and checks it is live:

```bash
canopy deploy <pr number> --repo dimagi-internal/canopy-web --wake     # then end your turn
```

`canopy deploy` starts a deploy only when your change is not live and no run on its way carries it, and not while a
`deploy-hold` issue is open. When another session started one seconds before, it cancels its own and names the other. A run ships main as it is when the run starts, so one that is already waiting carries a merge
that landed first. With `--wake` canopy starts this conversation again when it is live; where that is refused,
`canopy wait deploy <pr number>` waits. It follows your change, not a run number: a newer waiting deploy cancels an older one.

- **An open `deploy-hold` issue means don't deploy**: say it is held and by which issue, and stop there.
- **Live means checked, not dispatched.** About 5 minutes after the run is green, ask canopy what
  went wrong since your commit: `list_product_problems` with `product=canopy` and `since_release=<commit>`
  (no log access needed). Nothing new there, then confirm the change itself answers (the page, or
  `/api/openapi.json` for a new route). A rollback by the post-deploy watch is a failed ship: report it.
- **Don't ask before deploying.** A change that needed the owner's yes got it before the merge (`shipping.md` § Merge and deploy are one decision).

## Green tests + a verified API is NOT a verified page

Component tests green, backend suite green, and the endpoint hand-verified as returning the new
fields can all be true while the page is blank: the UI may read a DIFFERENT serializer than the one
you touched (a payload with several authors, the new fields added to two of them), and a
fixture-fed component test never asserts the endpoint produces the fixture's shape.

So, before claiming a UI works:

- **Fetch what the PAGE fetches**, not the endpoint you happened to touch.
  Open devtools or read the route's loader; a sibling endpoint returning
  the right thing proves nothing.
- **Assert the field list a component reads** in a test against the
  SERIALIZER, not just against the component. Parametrise over the fields
  so adding a column means adding it there first.
- **`grep` for every place that shape is built.** "I added the field" is a
  claim about one function; the payload may have several authors.

The seam between a fixture-fed component test and a hand-checked endpoint is exactly where this
hides, and only loading the real page closes it.

## An urgent operational change

A resize or a config value that production needs now does not wait for the queue. If the change has
its own command and you already hold the approval that command needs, apply it first and open the PR
that keeps it in the same turn, so the next deploy does not undo it. This gives you no approval you did not have.
If it can only go through the queue, tell the person at the start how long that takes (read the last
few queue runs), not when they ask.

## You shipped into a plugin you are running

**Reconcile the running session** when you shipped into a plugin you are running: `/canopy:update`
after a canopy merge (the next `canopy` call otherwise refuses mid-flight), your own agent's
update command after your repo merges. If the change touched MCP server code, a plugin reload is
NOT enough — MCP subprocesses bind their tool list and schemas at spawn, so quit and reopen.

## Related
- `turn.md` — the turn close-out; it defers to `shipping.md` for anything ship-shaped.
- `agent-turn-review` (your wrapper) — gates the *report* about the merge, never the merge.
- `task-tracker.md` — where a multi-PR initiative's state lives across turns.
