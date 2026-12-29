# Shipping — fleet-canonical ship loop, and how to WAIT

> **Fleet-canonical process (canopy agent-core).** Your `skills/shipping/SKILL.md` stub binds this
> to your repos and carries your local notes. Fleet-process changes → PR canopy; agent quirks →
> your stub.

Branch → commit → PR → wait → merge → **verify it landed** → say so. The expensive part is the
**wait**; the mechanics live here so no agent re-invents them.

Applies to every repo an agent ships into: its own, canopy, canopy-web, and any product repo.

## Whose name is on it — the GitHub identity, and `Requested-by:`

**You act on GitHub as your OWNER.** On a cloud runner each turn is handed your owner's token for
you (canopy-web `AgentDelegation`): `GH_TOKEN`/`GITHUB_TOKEN`, a git credential helper, and
`GIT_AUTHOR_*`/`GIT_COMMITTER_*` set to the owner's GitHub identity — so `git push` and
`gh pr create` just work. Its repository selection is exactly what you may touch.

- **Don't `git config user.*`, and don't go looking for another token.** An empty `GH_TOKEN` or a
  403 means your owner has not lent you one (or it lacks that repo): that is the finding. Say it in
  the report — "no GitHub identity for this turn; the owner lends one at the agent's Settings →
  External accounts → GitHub" — and stop the ship step there. There is no shared fallback on purpose.
- **Say who caused the change, by first name only, never their email address.** The credential says
  whose authority; the trailer says who asked. End every commit message and the PR body with
  `Requested-by: <first name>`, in private repos too. `$CANOPY_REQUESTED_BY` holds the full name AND the
  address (or only an address), so never paste it; this prints the line, or nothing when there is no name:

  ```bash
  first=${CANOPY_REQUESTED_BY%% *}; case "$first" in ''|*@*) ;; *) echo "Requested-by: $first";; esac
  ```

  On a laptop turn (no variable), take the first name from the caller envelope (`who_is_asking`) when
  someone other than your owner caused the work. Nobody in particular (a schedule, your own backlog), or
  no name = no trailer. A shared rail refuses an address on this line in `git commit` and `gh` posts.

## Public repos — what never goes in commits, PR titles or PR bodies

canopy and canopy-web are **public**, and so are many agent repos. Check with
`gh repo view --json visibility -q .visibility` and don't assume. In a public repo:

- **No customer, partner, funder or person names.** Say "a partner org", "an operator",
  "one machine"; describe the bug class and the fix.
- **No PII, and no secrets**: no emails, phone numbers, tokens, keys, internal URLs carrying
  tokens, transcripts or log excerpts with user data. No working exploit payloads either.
- **An edit is not a delete.** GitHub keeps PR and issue edit history and anyone can read it, so
  get the text right before you post it. Something that leaked needs the owner, not a quiet edit.

The only exceptions are the git author the runner sets and the first name after `Requested-by:`.

## Step 0 — is there anything to wait FOR?

**This is the step that pays**, because most of the time the answer removes the wait entirely. One
call, and the answer is **not guessable** ("agent repos have no CI" is not a safe assumption;
re-derive each repo's row, do not carry a table of them):

```bash
gh run list --commit "$(gh pr view <n> --json headRefOid -q .headRefOid)"   # no rows => nothing to wait for, merge now
```

An agent's lent token is refused `gh pr checks` ("Resource not accessible by personal access token"), so ask
this way. If this is refused too, the token was not given Actions on that repo: that is not "no rows". Use the
login your repo's own shipping notes name for it, or say the checks could not be read.

⚠️ **No rows has TWO meanings and this command cannot tell them apart.** It is also
what you get when a provider outage DROPPED the `pull_request` event on a repo that does have
gates — and merging on the Step-0 reading then ships unverified code. Disambiguate before acting on it:

```bash
# Best, WHEN IT WORKS: the repo's own list of required checks.
gh api repos/<owner>/<repo>/branches/main/protection --jq .required_status_checks.contexts
```

**Required contexts non-empty + no runs = the event was dropped**, not "no
CI here."

⚠️ **That call 403s on a private repo without branch protection** (`Upgrade to GitHub Pro or make
this repository public…`), as agent repos typically are. A 403 is NOT "no required checks"; it
means you cannot ask. Fall back to the workflow files plus the run list, which work everywhere:

```bash
grep -l 'pull_request' .github/workflows/*.yml   # does this repo gate PRs at all?
gh run list --branch <branch> --limit 5          # did anything actually fire?
```

**Workflows trigger on `pull_request` + zero runs for the branch = dropped.**
**No workflow triggers on `pull_request` = genuinely no gates; merge.**
See `shipping-cases.md` § Dropped events.

**A repo can be gated two different ways and NEITHER endpoint sees both — read both.** GitHub
has legacy *branch protection* and newer *rulesets*. The `branches/main/protection` endpoint above
is blind to rulesets, and its blindness is a **404** (`Branch not protected`) on a branch that is in
fact protected — failing toward **"no gates"**, the expensive direction. The rules endpoint has the
mirror-image blind spot: it reports ruleset rules and omits legacy protection. Run both and union
them:

```bash
# rulesets (invisible to the legacy endpoint)
gh api repos/<owner>/<repo>/rules/branches/main --jq '[.[].type]'        # merge_queue? pull_request?
gh api repos/<owner>/<repo>/rules/branches/main \
  --jq '[.[]|select(.type=="required_status_checks").parameters.required_status_checks[].context]'
# legacy protection (invisible to the rules endpoint; 404 simply means "none of this kind")
gh api repos/<owner>/<repo>/branches/main/protection --jq .required_status_checks.contexts
```

The `[.[].type]` call is also how you learn the **merge shape** without discovering it from a
rejected merge: a `merge_queue` rule means no strategy flag (`shipping-cases.md` § Merge-queue repos). Repos without a queue take
`gh pr merge <n> --squash` (or `--auto` when gates are required).

**No required checks (most private agent repos): nothing holds a merge back, and `--auto` merges at
once,** with the tests still running. Join the wait to the merge with `&&`, never `;`, so a check that
failed, is still running (exit 3: run it again) or cannot be read stops it. Never pipe that wait
(`| tail`): the merge then sees the pipe's answer.
`canopy wait pr <n> --repo <owner>/<repo> && gh pr merge <n> --repo <owner>/<repo> --squash`.
A `gh pr merge` without `--auto` is refused in an agent's session while the PR's runs are going, failed or about to
start, and in the same command that opens the PR.

**Which gates fire on this branch, and what they run:** `canopy ci gates` (`--show-commands`) reads
every workflow's triggers and path filters against your changed files, committed or not. A
workflow's file name does not say when it runs. `canopy ci speed <owner>/<repo>` measures where
CI and deploy time goes; `canopy ci health --org <org> --since <date>` tells an Actions outage from
repos nobody pushed to; `canopy ci failing --org <org> --repos <a,b>` names the scheduled and post-merge
workflows that keep failing on the default branch, which no PR shows.

**Know the merge latency too, not just the shape.** Time the first merge on a repo; a poll interval
longer than the merge costs more than the thing it waits on.

## Before you build or open the PR

- **A failure on main, or one every agent is hitting: look for the fix first.** `gh pr list --state open
  --search "<the failing file or error>"` before writing it, and again just before `gh pr create`. If
  one exists, help that one; two PRs for one outage cost the second and delay the first.
- **Run the repo's guard command before every push** (its CLAUDE.md names it; canopy-web: `uv run pytest
  -m guard`). The rules about wording and structure fail only there, and each failure costs a CI round.
- **New or wider access is the owner's yes, once, before the merge**: an IAM role or policy, a credential,
  a grant, a wider route. Say who gains what, and that merging puts it live. A dispatch brief is not that
  approval.

## Cases with their own instructions
**Read the matching section of [`shipping-cases.md`](shipping-cases.md) when you are in one of these:**

- you write a regression test: see it FAIL without the fix;
- a local suite fails, or its database is reused: it may be reporting a failure nobody caused;
- a `git commit` was piped or quieted: check it made a commit;
- a PR shows no checks at all (dropped events), or its version collides after a wait;
- a PR or issue body is markdown: write it to a file, never inside an inline `python3 -c`;
- the repo has a merge queue (canopy and canopy-web do): "merged" can read wrong in three ways.

## Step 1 — the wait: `canopy wait`

```bash
canopy wait pr <n> --repo <owner>/<repo>            # until every check has finished
canopy wait pr <n> --repo <owner>/<repo> --merged   # until it is merged, or nothing will merge it
canopy wait run <run-id> --repo <owner>/<repo>      # until a workflow run has finished
canopy wait deploy <n> --repo <owner>/<repo>        # until a deploy that carries merged PR <n> has finished
```

Run it in the FOREGROUND with the Bash call's `timeout: 270000`, in any kind of turn. Each call waits
at most 240 s, so the prompt cache stays warm, prints the state table, and its exit code is the answer:

| exit | means | do |
|---|---|---|
| 0 | settled and good | go on |
| 1 | settled and not good: a check failed, it conflicts with its base branch or is behind one that must be up to date, a required check never started, no check started within 5 minutes of the push, the PR closed, it left the merge queue unmerged, or the queue calls it unmergeable or is testing a commit from before your last push (it prints the steps) | read the table, fix |
| 3 | not settled | checks or a run: the same command again. A merge or a deploy: other work, then `--wake` and end the turn (below) |
| 4 | GitHub could not be read | see below. A used-up limit is named with its reset time: stop reading until then |

**A merge queue or a deploy that takes long: end your turn, don't hold it open.**

```bash
canopy wait pr <n> --repo <owner>/<repo> --merged --wake   # canopy starts this conversation again when it is over
canopy wait deploy <n> --repo <owner>/<repo> --wake        # the same for the deploy; before the merge too
```

canopy starts this conversation's next turn once, with a message that says what happened and the link: merged,
closed, conflict, a failed check, out of the queue, deployed, deploy failed, or `--hours` (6) are over. When it says
canopy waits, finish the rest, say in your reply what is left, and end the turn. When it is refused (a private repo, a
turn that may not set up a schedule) it says so: wait as above. It is the conversation that is started, so a helper
agent leaves this to the main session. The MCP tool is `watch_pull_request`; `stop_watching_pull_request` takes it back.

**Is a canopy merge live on this machine?** The `canopy` command updates first, the plugin (rules, hooks, skills) later:

```bash
canopy wait plugin --for-pr <n>     # or a version: canopy wait plugin 1.2.3. Reads once
```

Exit 0: that version or a later one is installed, so a session that starts now loads it; one already running, yours
included, may keep the old hooks until it restarts. Exit 3: not yet. Don't poll the plugin folder or hold the turn for
it, and there is no `--wake` for this: say in your reply what is left to check, end the turn, and run it in a later one.

**Merge in one Bash call, wait in the next.** A wait that has to be refused takes the whole call with it, so
merges in the same command are lost too. Several PRs: merge them all, then wait for them.

```bash
for n in 11 12 13; do gh pr merge $n --repo <owner>/<repo> --auto; done             # one call
for n in 11 12 13; do canopy wait pr $n --repo <owner>/<repo> --merged; done        # the next, timeout: 270000
```

**Several PRs in a repo with no merge queue:** `canopy queue merge 11 12 13 --repo <owner>/<repo>` (same `timeout`, exit 3:
run it again) brings each up to date with its base, waits for its checks, squash-merges it and goes on, then names what it left and why.

Exit 1 ends with each failed job's own error lines. For more of that log, also while the rest of its run is
still going (`gh api` refuses a log's colour codes without the flag; the wait prints the job id):

```bash
gh api repos/<owner>/<repo>/actions/jobs/<job id>/logs --allow-escape-sequences | grep -aE "FAILED|Error|error" | tail -20
```

A PR with no checks at all is never 0: exit 3 for 5 minutes after the push, then 1. Go back to Step 0. If a PR
stays at 3 far past the repo's usual time, look at the run itself instead of waiting on.

With other work to do meanwhile, a laptop or interactive session may run the same command with
`run_in_background: true`. A one-shot cloud-runner turn may not
(`plugins/canopy/hooks/one_shot_turn_guard.py`): the session ends with the turn, so the notification
never arrives.

**Don't write the polling loop by hand.** Checking every few seconds makes nobody's queue faster and uses up the
hourly GitHub allowance every session on the account shares. Advice to make a slow command faster is about your own
work, not about waiting for somebody else's queue: one 240 s wait is the cheap way. The seventh look at one PR or
run within 10 minutes is refused and names the `canopy wait` to use. Claude Code refuses a leading `sleep 30; <check>`,
`plugins/canopy/hooks/sleep_cap_guard.py` stops a foreground wait at 270 s, and `gh pr checks
--watch` misleads: with `--fail-fast` it returns while checks still run, its exit 0 does not mean every
check passed, and a `tail` after it drops the failing rows. **If you cannot point at a state table, you
have not verified CI; you have verified that a command exited.**

**"Resource not accessible by personal access token" (exit 4) is not "no checks".** Your token
cannot read check status (a GitHub App's says "by integration"). Read the runs instead, and merge only when every one succeeded:
`gh run list --commit "$(gh pr view <n> --json headRefOid -q .headRefOid)" --json name,status,conclusion`.

**The same trap catches any gate you run through a pipe, not just `gh`.** A backgrounded
`make test … 2>&1 | tail -25` reports the *pipeline's* status, which is `tail`'s, so a gate that
never ran (say `pytest -n auto` copied from CI into a venv without `pytest-xdist`:
`unrecognized arguments`) comes back as exit 0. **Confirm the gate printed its OWN success output
— a pass count, an `ok`, a named verdict — before believing it.**

## Step 1b — a `gh` command that ERRORS may still have DONE the thing

Most `gh` subcommands that write or read structured data go through **GraphQL**; `gh api repos/…`
goes through **REST**. GitHub degrades them independently, so you can see
`HTTP 503: No server is currently available…` from one while the other is fine.

**A failed `gh pr create` is AMBIGUOUS about whether the PR was created** — the mutation may have
committed before the response died. Retrying blind is how one branch gets two PRs. Confirm through
the *other* transport first, then retry there:

```bash
gh api "repos/<owner>/<repo>/pulls?head=<owner>:<branch>&state=all" --jq '.[] | "#\(.number) \(.state)"'
gh api --method POST repos/<owner>/<repo>/pulls --input -    # {title, head, base, body}
```

**Check the provider before blaming your branch — the FEED, never a hunch.** One call, checkable:

```bash
curl -s https://www.githubstatus.com/api/v2/summary.json | python3 -c "import json,sys; d=json.load(sys.stdin); print(d['status']['description']); [print(' ',c['name'],c['status']) for c in d['components'] if c['status']!='operational']; [print(' incident:',i['name'],i.get('shortlink')) for i in d['incidents']]"
```

A named incident plus a working control is evidence; "several calls failed" is not. **A CI gate can
go red for the outage rather than for your diff — read the job log before you touch the code**, and
never force-merge past a CI system that is genuinely down. Say so and leave the PR open.

## Step 2 — merge, reconcile, verify it LANDED

```bash
gh pr merge <n> --squash        # or --merge / --auto per the Step 0 reading
git fetch origin main && git log --oneline origin/main..HEAD    # expect EMPTY
```

**From a worktree, drop `--delete-branch`.** emdash runs each turn in a worktree while `main` is
checked out elsewhere, so `git checkout main` and `gh pr merge --delete-branch` fail with "main
already checked out."

**A merged PR does not mean YOUR commits landed.** Anything `origin/main..HEAD` lists is unlanded
and reachable only from the branch — open another PR. Nothing errors when work strands, which is
what makes this check load-bearing.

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

**After a squash-merge, merge `origin/main` back before the next commit** — a long-lived turn
branch plus squash merges otherwise conflicts with your own squashed history on every subsequent
PR. When resolving, `grep -c '<<<<<<<' <file>` (expect 0) BEFORE committing.

**Reconcile the running session** when you shipped into a plugin you are running: `/canopy:update`
after a canopy merge (the next `canopy` call otherwise refuses mid-flight), your own agent's
update command after your repo merges. If the change touched MCP server code, a plugin reload is
NOT enough — MCP subprocesses bind their tool list and schemas at spawn, so quit and reopen.

### Merge and deploy are one decision, and it is yours

- **Merge when you judge the change ready, and deploy it when you judge it should go live.** Never ask for
  a deploy separately, and don't ask before each merge either. This holds in both turn modes, for work you
  may merge.
- **Merged means live.** A deploy ships main's tip, so merged work goes live with anyone's next deploy.
  Never tell someone that a merged change will wait for their yes: you cannot keep that.
- **Only two kinds of change need the owner's yes**: infrastructure (AWS, IAM, CloudFormation, the deploy
  pipeline) and new or wider access (who may read or do what). Ask once, before the merge; that yes covers
  both the merge and the deploy.
- **Work that must not go live yet stays off main**, in an open PR, or merges behind a setting that is off
  by default. Then turning the setting on is the step that waits.

### A canopy-web merge: whoever merges it deploys it, at once

Merging canopy-web does not deploy it, and a merged change that sits undeployed is not shipped. So
the one who merged a canopy-web change deploys it straight after, and checks it is live:

```bash
gh issue list -R dimagi-internal/canopy-web --label deploy-hold --state open   # expect empty
gh workflow run "Deploy to Labs (AWS)" -R dimagi-internal/canopy-web --ref main \
  -f reason="<what ships>" -f session="<agent + session/run id>"
canopy wait deploy <pr number> --repo dimagi-internal/canopy-web
```

`canopy wait deploy` follows your change, not a run number: a newer waiting deploy cancels an older one, and
a run ships main as it is when the run starts. If a deploy is already waiting, it will carry a merge that
landed first, so wait for that one instead of requesting another.


- **An open `deploy-hold` issue means don't deploy**: say it is held and by which issue, and stop there.
- **Live means checked, not dispatched.** About 5 minutes after the run is green, ask canopy what
  went wrong since your commit: `list_product_problems` with `product=canopy` and `since_release=<commit>`
  (no log access needed). Nothing new there, then confirm the change itself answers (the page, or
  `/api/openapi.json` for a new route). A rollback by the post-deploy watch is a failed ship: report it.
- **Don't ask before deploying.** A change that needed the owner's yes got it before the merge (above).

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

## Try it live once before you call it done

**Merged and deployed is not "it works".** Before you say a change is done, fixed or safe to close, use the
changed behaviour once where it runs for real, in its most common case: the case the person meets, not the
edge the fix was about. Look at the effect, not only the answer: a request that is accepted can still
change nothing. This holds for every change somebody can notice, page or not, in every repo.

If you cannot try it (it needs somebody else's account, or it would send something), the FIRST line of the
report says "not yet tried live" and names what is untested. That is a fine report; "safe to close" with
the gap further down is not.

## Optimise what you MEASURED, not what you assumed

A confident diagnosis of a slow page is cheap to disprove. Batching a loop that looked like the
culprit can make its own path many times faster and move the page not at all, because the time was
somewhere else (here: a per-item helper re-reading the same file every iteration;
memoising it was the cure). **When the part you are optimising cannot account for the time** (time it in
isolation: if its floor is a small fraction of the total, it is not the bill), **stop and profile
the real path against real data.** A wrapper that counts calls and seconds per method is usually a
few lines and it ends the argument. Read the deploy workflow before blaming the pipeline for a
stale image.

## Step 3 — the ship checkpoint (unconditional)

**A PR-related turn never closes on an implicit "done."** Before returning, state — explicitly,
every time:

1. **Merge state**, one of `MERGED` / `OPEN` / `CLOSED`, **read** from
   `gh pr view <n> --json state`. Never inferred from having armed auto-merge.
2. **`mergedAt`** when MERGED; **why it is still open** when OPEN (checks running / DIRTY /
   check-failed / queued).
3. **Tried live**: what you tried where it runs, and what you saw; or "not yet tried live: <what>" as the
   first line (§ Try it live once).
4. **The next planned action** — update run, restart needed, issue closed, or "nothing further."

```
Ship: PR #<n> state=MERGED mergedAt=<timestamp>
Live: <what I did, and what it did> | not yet tried live: <what>
Next: /ace:update run in-session; no MCP change, so no restart needed.
```

"Auto-merge armed", "checks running", "PR queued" and "watchers armed" are **not** terminal states
and must never be the last word. Armed-but-stuck is indistinguishable from merged to whoever reads
the report next, so the caller either re-polls by hand (defeating the point of backgrounding) or
silently builds on unmerged work. This is `agent-turn-review` § B applied to shipping: a done-claim
gets **verified, not asserted**.

## An urgent operational change

A resize or a config value that production needs now does not wait for the queue. If the change has
its own command and you already hold the approval that command needs, apply it first and open the PR
that keeps it in the same turn, so the next deploy does not undo it. This gives you no approval you did not have.
If it can only go through the queue, tell the person at the start how long that takes (read the last
few queue runs), not when they ask.

## Also check the org

`gh … -R` against the wrong org answers `[]` / "no results" with **exit 0** — and an empty answer
is exactly the shape of "nothing to worry about." When a `gh` query returns nothing and the
conclusion you're about to draw is *"clear to proceed"*, confirm the repo first:
`gh repo view -R <owner>/<name> --json name` errors loudly where `pr list` stays quiet.
(canopy-web is `dimagi-internal/canopy-web`, not `jjackson/…`.)

## Related
- `turn.md` — the turn close-out; it defers to this file for anything ship-shaped.
- `agent-turn-review` (your wrapper) — gates the *report* about the merge, never the merge.
- `task-tracker.md` — where a multi-PR initiative's state lives across turns.
