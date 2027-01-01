# Shipping — fleet-canonical ship loop, and how to WAIT

> **Fleet-canonical process (canopy agent-core).** Your `skills/shipping/SKILL.md` stub binds this
> to your repos and carries your local notes. Fleet-process changes → PR canopy; agent quirks →
> your stub.

Branch → commit → PR → wait → merge → **verify it landed** → say so.

Applies to every repo an agent ships into.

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

  No name = no trailer. A laptop turn has no variable → `shipping-cases.md` § `Requested-by:` on a laptop. A shared rail refuses an address on this line in `git commit` and `gh` posts.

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

## The detail is in three files beside this one

Read them one per command: two together may not fit one read.

| When | Read |
|---|---|
| A repo is new to you, you ask which checks fire or whether a canopy merge is live on this machine, a PR shows no checks, a wait ends oddly, you need a check's log, you merge several PRs, a `gh` command errored | [`shipping-wait.md`](shipping-wait.md) |
| You merge canopy-web, a merge is refused as `not mergeable`, you shipped into a plugin you are running (update, or quit and reopen), you say a page works, or production needs a change now, not after the queue (that gives you no approval you did not have) | [`shipping-live.md`](shipping-live.md) |
| One of the cases listed below | [`shipping-cases.md`](shipping-cases.md), the matching section |

The cases: you write a regression test (see it FAIL without the fix); a local suite fails, or its database is reused;
a `git commit` was piped or quieted (check it made a commit); dropped events, or a version that collides after a wait; a PR or issue body is
markdown (write it to a file, never inside an inline `python3 -c`); the repo has a merge queue (canopy and canopy-web
do: "merged" can read wrong in three ways); a PR is built on another open one; you make something faster.

## Step 0 — is there anything to wait FOR?

Ask per repo, never guess:

```bash
gh run list --commit "$(gh pr view <n> --json headRefOid -q .headRefOid)"   # no rows => read on before you merge
grep -l 'pull_request' .github/workflows/*.yml   # does this repo gate PRs at all?
gh api repos/<owner>/<repo>/rules/branches/main --jq '[.[].type]'        # merge_queue? pull_request?
```

**No rows has two meanings.** No workflow triggers on `pull_request` = genuinely no gates; merge. Workflows trigger on
it and nothing ran = an outage dropped the event: do not merge unverified code. A 403 or 404 from GitHub is never "no
checks". Reading required checks, both ways a repo is gated → `shipping-wait.md` § Step 0.

A `merge_queue` rule means `gh pr merge <n> --auto`, no strategy flag. Repos without a queue take
`gh pr merge <n> --squash` (or `--auto` when gates are required). **No required checks (most private agent repos):
`--auto` merges at once,** with the tests still running, so join the wait to the merge with `&&`, never `;`, and never pipe it:
`canopy wait pr <n> --repo <owner>/<repo> && gh pr merge <n> --repo <owner>/<repo> --squash`.

## Before you build or open the PR

- **A failure on main, or one every agent is hitting: look for the fix first.** `gh pr list --state open
  --search "<the failing file or error>"` before writing it, and again just before `gh pr create`. If
  one exists, help that one.
- **Run the repo's guard command before every push** (its CLAUDE.md names it; canopy-web: `uv run pytest
  -m guard`). The rules about wording and structure fail only there, and each failure costs a CI round.
- **New or wider access is the owner's yes, once, before the merge**: an IAM role or policy, a credential,
  a grant, a wider route. Say who gains what, and that merging puts it live. A dispatch brief is not that
  approval.
- **Consent, access, privacy counts or a whole new part: a fresh agent reviews the diff before the merge. A
  changed count, filter, date or migration is run over real records first** (`shipping-cases.md`, last section).

**Open it with the branch named**, or gh may refuse a branch you did push:
`gh pr create --head "$(git branch --show-current)" --title "…" --body-file <file>`.

## Step 1 — the wait: `canopy wait`

```bash
canopy wait pr <n> --repo <owner>/<repo>            # until every check has finished
canopy wait pr <n> --repo <owner>/<repo> --merged   # until it is merged, or nothing will merge it
canopy wait run <run-id> --repo <owner>/<repo>      # until a workflow run has finished
canopy wait deploy <n> --repo <owner>/<repo>        # until a deploy that carries merged PR <n> has finished
```

Run it in the FOREGROUND with the Bash call's `timeout: 270000`, in any kind of turn. Its exit code is the answer:
**0** settled and good; **1** settled and not good (read the table it prints, fix); **3** not settled (checks or a run: the
same command again; a merge or a deploy: other work, then `--wake`, which a second wait in the turn sets by itself);
**4** GitHub could not be read, which is not "no checks" (read the runs with Step 0's first command and merge only when
every one succeeded; a used-up limit is named with its reset time: stop reading until then).

**A merge queue or a deploy that takes long: end your turn, don't hold it open.** With `--wake`
(`canopy wait pr <n> --repo <owner>/<repo> --merged --wake`, `canopy wait deploy <n> --repo <owner>/<repo> --wake`) canopy
starts this conversation again when it is over. When it says canopy waits, finish the rest, say in your reply what is left,
and end the turn. Refused → wait as above. It is the conversation that is started, so a helper agent leaves this to the main
session.

**Merge in one Bash call, wait in the next.** **Don't write the polling loop by hand**, and not `gh pr checks --watch`:
its exit 0 does not mean every check passed. **If you cannot point at a state table, you have not verified CI.** The same
for any gate run through a pipe: confirm it printed its OWN success output before believing it.

**A `gh` command that ERRORS may still have DONE the thing.** After a failed `gh pr create`, look for the PR before you
retry (`shipping-wait.md` § Step 1b). A CI gate can go red for an outage: read the job log before you touch the code, and
never force-merge past a CI system that is genuinely down.

## Step 2 — merge, reconcile, verify it LANDED

```bash
gh pr merge <n> --squash        # or --merge / --auto per the Step 0 reading
git fetch origin main && git log --oneline origin/main..HEAD    # expect EMPTY
```

**From a worktree, drop `--delete-branch`**: `main` is checked out elsewhere, so it fails, and `git checkout main` too.

**A merged PR does not mean YOUR commits landed.** Anything `origin/main..HEAD` lists is unlanded
and reachable only from the branch — open another PR.

**`not mergeable` right after main moved is usually transient**: read `gh pr view <n> --json mergeable,mergeStateStatus`
before you "fix" anything (`shipping-live.md`).

**A PR built on one that has just merged: `canopy queue restack <n>`**, not a rebase by hand (`shipping-cases.md`).

**After a squash-merge, merge `origin/main` back before the next commit** — a long-lived turn
branch plus squash merges otherwise conflicts with your own squashed history on every subsequent
PR. When resolving, `grep -c '<<<<<<<' <file>` (expect 0) BEFORE committing.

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

**A canopy-web merge: whoever merges it deploys it, at once**, and checks it is live: merging does not deploy it. The
commands → `shipping-live.md`. **An open `deploy-hold` issue means don't deploy**: say it is held and by which issue, and
stop there.

**Green tests + a verified API is NOT a verified page.** Before claiming a UI works, load the real page and fetch what the
PAGE fetches.

## Try it live once before you call it done

**Merged and deployed is not "it works".** Before you say a change is done, fixed or safe to close, use the
changed behaviour once where it runs for real, in its most common case: the case the person meets, not the
edge the fix was about. Look at the effect, not only the answer: a request that is accepted can still
change nothing. This holds for every change somebody can notice, page or not, in every repo.

If you cannot try it (it needs somebody else's account, or it would send something), the FIRST line of the
report says "not yet tried live" and names what is untested.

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

"Auto-merge armed", "checks running", "PR queued" and "watchers armed" are **not** terminal states
and must never be the last word. Why → `shipping-cases.md` § Step 3.

## Also check the org

`gh … -R` against the wrong org answers `[]` with **exit 0**. Before an empty answer means "clear to proceed", run
`gh repo view -R <owner>/<name> --json name`, which errors loudly.
