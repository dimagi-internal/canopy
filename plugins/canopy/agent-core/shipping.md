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
- **Say who caused the change.** The credential says whose authority; the trailer says who asked.
  When `$CANOPY_REQUESTED_BY` is non-empty, end every commit message with
  `Requested-by: $CANOPY_REQUESTED_BY` and put the same line in the PR body. On a laptop turn
  (no variable), take it from the caller envelope (`who_is_asking`) when someone other than your
  owner caused the work. Nobody in particular (a schedule, your own backlog) = no trailer.

## Public repos — what never goes in commits, PR titles or PR bodies

canopy and canopy-web are **public**, and so are many agent repos. Check with
`gh repo view --json visibility -q .visibility` and don't assume. In a public repo:

- **No customer, partner, funder or person names.** Say "a partner org", "an operator",
  "one machine"; describe the bug class and the fix.
- **No PII, and no secrets**: no emails, phone numbers, tokens, keys, internal URLs carrying
  tokens, transcripts or log excerpts with user data. No working exploit payloads either.
- **An edit is not a delete.** GitHub keeps PR and issue edit history and anyone can read it, so
  get the text right before you post it. Something that leaked needs the owner, not a quiet edit.

The identity lines above (git author, `Requested-by:`) are the deliberate exception.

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
See § Dropped events below.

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
rejected merge: a `merge_queue` rule means no strategy flag (see below). Repos without a queue take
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
| 3 | not settled | run the same command again, or end the turn with `--wake` (below) |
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

## A regression test you never saw FAIL is not evidence of anything

A green suite proves your tests pass. It does not prove they would have caught the bug — and for a
test written *to* catch a specific bug, that is the only property that matters. So before you ship a
fix, **run the new tests against the unfixed code and watch them fail.** Revert the source (not the
tests), run, confirm red, restore, confirm green.

**Use `scripts/falsify.py` — don't hand-roll the revert.** It snapshots, reverts, runs, restores in
a `finally`, and verifies the restore by hash:

```bash
uv run python -m scripts.falsify <the/file/you/fixed> [--base origin/main] -- <run the new tests>
```

Exit codes (0 GATE, 1 DECORATION, 2 usage or tree not restored, 3 INCONCLUSIVE) are in the
`scripts/falsify.py` module docstring. Exit 1 means the test guards nothing; tighten it. Exit 3
means the test never *ran* (died at import/collection) and is not evidence either way.

Why not by hand: `git checkout <file>` restores from a COMMIT, so an uncommitted edit is silently
replaced and nothing errors; and any non-local exit between revert and restore (an exception, a
timeout, Ctrl-C) leaves your branch holding `origin/main`'s version of the file while claiming to
fix it. `falsify` snapshots *content* and refuses to report a verdict until the restore verifies.

**Read *why* it failed, not just that it did.** A test that errors because a helper you added does
not exist yet has told you nothing about the bug; that is the import failing, not the defect being
detected. Only a failure on the assertion that encodes the defect counts. **This is the common case,
not an edge one** — reverting a whole file removes every symbol your fix added, so every test that
imports one dies at collection, which looks exactly like the red you wanted. When `falsify` says
INCONCLUSIVE, revert the *rule* (put the old expression back by hand) instead of the file.

The trap this catches is a test that exercises a **different code path than production does**,
which looks completely correct on the page. The harness you reach for by default is often not the
one the bug lives in:

| you wrote the test against | the bug actually lives in | result |
|---|---|---|
| Django's default (WSGI) test client | an ASGI-only request path (`ASGIRequest.path` is `scope["path"]` verbatim; `WSGIRequest` rebuilds it from `SCRIPT_NAME + PATH_INFO`) | passes on the broken code |
| the host platform | the `win32` branch | never executes |
| a mocked boundary | the real serialisation | passes on the broken code |

When the two differ, **make the platform- or protocol-specific logic a pure, parameterised function
and test both branches** — `f(x, plat)` rather than reading `platform()` inside. Otherwise the branch
you cannot run locally is exactly the branch that stays broken, while the suite reports green.

And when a branch genuinely *cannot* be reproduced on this machine, say so **in the test**, and pin
the defect's underlying class with something that does run — then state the limit in the PR rather
than implying coverage you do not have.

**A test double that is more PERMISSIVE than the tool it doubles cannot fail.** The table above is
about reaching for the wrong *harness*; this is encoding the wrong *contract*, and it is harder to
see because the double is usually yours and looks right. A hand-written fake records what you
believed the tool does, so a rule you did not know about is missing from it **by construction** —
and every test built on it then passes against code the real tool rejects. Write the double's
REFUSALS first: each non-zero exit and precondition you have actually observed goes in before the
happy path, so the fake is stricter than the tool rather than kinder. (Example: `gog docs export
--out <path>` refuses a path that already EXISTS; a fake that writes the file whatever path it is
handed never shows a verifier passing it a `NamedTemporaryFile` path — see
`src/orchestrator/agent_gdoc.py::verify_published_render`.)

This compounds badly with a **fail-open** check, which is otherwise a sound design — degrade to
"unverified" rather than fail a good deliverable. Fail-open plus fail-*silent* means a check that
never runs is indistinguishable from a check that passes. **If a check may fail open, make it say
so on the way**; a permanent failure should be visible the first time, not archaeological.

## Local gates — a suite you contaminate reports a FALSE failure

Running the repo's suite in the background and then poking at a database in the foreground is the
natural shape of a turn. It is also how you manufacture a red result that has nothing to do with
your change.

Django's pytest plugin reuses **one** database per repo where `--reuse-db` is in `addopts`, named
`test_<db>`. A backgrounded `pytest` owns it for the whole run. Any other process that writes
there — a scratch `manage.py` command, an inline script that inserts rows, a psql session — is
mutating state the suite is asserting against, and the failures surface somewhere unrelated to what
you touched.

**So: while a suite is running, do not touch its test DB.** If you need a database to experiment in,
use the dev database (`postgres`, not `test_postgres`), or wait. If you have already done it, the
run is void — kill it, drop the database, re-run. Use psycopg2 rather than `psql`, which is
frequently not installed:

    pkill -f 'pytest <pkg>'
    # then, in python: terminate backends on test_postgres, DROP DATABASE, and re-run pytest

`--create-db` is NOT the escape hatch: it fails with *"database is being accessed by other users"*
while the suite still holds a connection, which reads like a permissions problem and isn't. A
contaminated run reports a real `F` in a file you never touched; the readings "flaky suite" and "my
change broke something subtle" are both wrong.

### The OTHER flavour: a reused DB that has gone stale reports failures nobody caused

The section above is about a CONCURRENT writer. This one needs no second writer at all — it is
`--reuse-db` accumulating drift across many runs, and it looks completely different: a stable,
reproducible set of failures in files you never touched, which survives re-running and therefore
reads as a real upstream breakage rather than as noise.

The tells:

- `cannot truncate a table referenced in a foreign key constraint` from any
  `django_db(transaction=True)` test — the flush is missing a table Django no longer knows about,
  because the reused DB still has it.
- `check_migration_drift` reporting `N file(s) on disk, 1 recorded` — the DB predates migrations
  that have since landed.
- a data-migration test failing because its seeded row isn't there (it was seeded into a DB built
  before that migration existed).
- a count assertion off by leaked rows (`assert 9 == 3`).

**Baselining on a clean checkout does NOT distinguish this from a real breakage, and that is the
trap.** Checking out `origin/main` into a fresh worktree and re-running proves only "my branch did
not cause it" — the clean checkout uses the SAME stale database, so it fails identically. That is a
correct answer to *attribution* and the wrong answer to *"is main broken?"*.

**The discriminator is CI, and it costs one call:**

```bash
gh run list --repo <owner>/<repo> --workflow ci.yml --branch main --limit 5 \
  --json conclusion,headSha --jq '.[] | "\(.conclusion) \(.headSha[0:8])"'
```

CI always builds a fresh database. Green there plus red locally means the local DB is stale — full
stop. Then drop it and re-run; do not go looking for the bug. Never report "main is broken" to
someone else on the strength of a local baseline alone: when a checker and the thing it checks
disagree, **the checker is a suspect too**.

```python
# Drop the stale test DB, then re-run. psycopg2 rather than psql, which is
# frequently not installed. Confirm no suite is running first:
#   pgrep -fl pytest
import re, urllib.parse as up, psycopg2
from psycopg2.extensions import ISOLATION_LEVEL_AUTOCOMMIT

url = re.search(r"^DATABASE_URL=(.+)$", open(".env").read(), re.M).group(1).strip().strip('"')
p = up.urlparse(url)
target = "test_" + (p.path or "").lstrip("/")

conn = psycopg2.connect(dbname="postgres", user=p.username, password=p.password,
                        host=p.hostname, port=p.port or 5432)
conn.set_isolation_level(ISOLATION_LEVEL_AUTOCOMMIT)
cur = conn.cursor()
cur.execute("""SELECT pg_terminate_backend(pid) FROM pg_stat_activity
               WHERE datname=%s AND pid <> pg_backend_pid()""", (target,))
cur.execute(f'DROP DATABASE IF EXISTS "{target}"')
```

## A `git commit` that FAILED looks exactly like one that worked, if you piped it away

`pre-commit` runs on commit and **fails the commit when a hook rewrites a file**
(black, isort). That is by design — you re-stage and commit again. But chain it
as `git add -A && git commit -q -m ... >/dev/null 2>&1 && echo DONE` and the
failure is invisible: DONE never prints, or prints from the next clause, and the
work simply is not committed. A PR can then merge its source files and none of its
tests while the body lists the tests as shipped.

Two rules, and the second is the one that actually catches it:

- **Never redirect or `-q` a `git commit`.** The hook output is the signal.
- **Verify HEAD moved.** `git log --oneline -1` after committing, and
  `git diff --cached --stat` before. Cheap, and it fails loudly when the commit
  did not happen.

After a squash-merge, confirm what actually landed rather than trusting the PR:

```bash
git ls-tree HEAD <path> --name-only     # the file is really on main
gh pr view <n> --json files --jq '.files[].path'
```

Same class as a `pip install` that exits 0 through a pipe while installing nothing: **a local
check that reports success without having done the thing.** Those are worse than no check,
because they are trusted.

## Dropped events — an Actions outage silently un-CIs your PR

During a GitHub Actions **major outage** the branch pushes and the PR opens normally, and **zero
workflow runs are ever created**. Not queued, not failed, not `startup_failure` — absent. `gh pr
checks` reports "no checks reported", which is exactly the Step 0 string meaning "merge now."

Four facts:

1. **The dropped event is never replayed.** GitHub builds check runs from the webhook; one lost to
   an outage is gone. The PR sits at `mergeStateStatus: BLOCKED` with no runs, silently,
   indefinitely — nothing times out and nothing complains. **Something has to push again** to
   re-fire it:
   ```bash
   git commit --allow-empty -m "chore: re-fire CI after an Actions outage dropped the PR event"
   git push
   ```

2. **`--admin` does not rescue it.** Admin merge bypasses a check that FAILED; it refuses one that
   never reported — `Required status check "<name>" is expected. (mergePullRequest)`. There is no
   force path, which is the correct outcome.

3. **Arm auto-merge and let it finish.** It survives the outage, survives later pushes, and merges
   the instant the gates go green — no second turn:
   ```bash
   gh pr merge <n> --squash --auto
   canopy wait pr <n> --merged --seconds 0   # "auto-merge on" or "in the merge queue"
   ```
   Don't read `autoMergeRequest` for this: it goes back to null once the PR enters a merge queue.

4. **A partial recovery re-drops it.** Actions can come back long enough to run one set of checks,
   then go down again, dropping a later force-push. Re-check the provider feed after every push
   during an incident; do not assume one successful run means recovery.

**Reproducing the gates locally while you wait is worth something — but only if `main` has not
moved.** Run each gate's own `run:` commands, then:

```bash
git rev-list --count HEAD..origin/main    # 0 => your branch head IS the merge result CI builds
```

Non-zero and your green says nothing about the merge commit CI would evaluate; the honest report
is "unverified", not "passes locally".

## Version collision — the failure that ONLY happens because you waited

A long wait is itself a hazard on any repo whose CI asserts the VERSION advances past `main`
(`ace`; not `canopy`, which bumps after merge). While your PR sits unmerged, a sibling PR merges *your* version number, and the
gate that then fails is not about your change at all:

```
##[error]VERSION 0.13.999 is ALREADY on origin/main. Merging would put two different
trees behind one version, and the plugin cache is keyed by version.
```

Recover **without losing the race** — disable auto-merge FIRST, or it races your rebase:

```bash
gh pr merge <n> --disable-auto
git rebase origin/main
bash scripts/version-bump.sh --rebase-first     # your repo's own bump script
git push --force-with-lease
gh pr merge <n> --squash --auto                 # re-arm only after the new VERSION is pushed
```

Then **re-run the suite before trusting it**: the rebase pulled in main's new commits, so a
pre-rebase green is void by the rule above. The canopy repo has no per-PR bump: a workflow bumps
its version on main after each merge.

## Step 1c — never build a markdown PR/issue body inside an inline `python3 -c`

A PR body is markdown: backticks, parentheses, markdown links, quotes, `$`. An inline
`python3 -c "…body='''…'''…"` — or any heredoc whose delimiter is **unquoted** — puts all of that
somewhere bash still expands, where backticks and `$(…)` are command substitution and the quoting
collapses on the first link. That is not a "be careful with escaping" problem; it is unfixable in
the general case, and every minute spent re-quoting it is wasted.

**Write the body to a file first, with a SINGLE-QUOTED heredoc, then read it back:**

```bash
cat > /tmp/.../body.md <<'EOF'
## What changed
- see [the GitHub incident](https://www.githubstatus.com/incidents/abc)
- `gh pr create` went through GraphQL and 503'd
EOF

# --head: a `--depth 1` clone tracks only main, so without it gh aborts with "you must first push".
gh pr create --head "$(git branch --show-current)" --title "…" --body-file /tmp/.../body.md
# or, over REST when GraphQL is browning out (Step 1b):
python3 -c "import json,subprocess; body=open('/tmp/.../body.md').read(); ..."
```

`<<'EOF'` — **quoted** delimiter — is the load-bearing part: it disables ALL expansion inside the
heredoc, so the markdown arrives byte-for-byte. Prefer `--body-file` when `gh` is healthy; when
falling back to `gh api`/python, still read the body from that file rather than inlining it.

**The same trap bites PATCH SCRIPTS, not just PR bodies.** Any `python3 - <<PY` / `cat > f <<EOF`
whose delimiter is unquoted will have its backticks and `$(…)` eaten before python or the file ever
sees them — and when the payload is markdown you are *editing into a doc*, the corruption lands
silently in the file rather than erroring. Quote the delimiter unless you specifically want
expansion, and re-read the file after writing it.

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
- **Live means checked, not dispatched.** Once the run is green, read the error logs about 5 minutes
  later (log group `/ecs/labs-jj-canopy-web`) and confirm the change itself answers (the page, or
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

## Merge-queue repos — the verify step lies THREE ways

**Do not carry a list of which repos these are — check.** The repo's table of habits may predict a
plain merge where a queue exists. One call settles it:

```bash
gh api repos/<owner>/<repo>/rulesets --jq '.[]|"\(.id) \(.name)"'
gh api repos/<owner>/<repo>/rulesets/<id> --jq '[.rules[].type]'   # "merge_queue" present?
```

Where a queue exists:

1. **Strategy flags are refused, and the PR is enqueued anyway.** `gh pr merge <n> --squash` prints
   `! The merge strategy for main is set by the merge queue` — which reads as a refusal, **but it
   worked.**
2. **Re-reading the PR lies a second time.** It shows `state=OPEN mergedAt=null`, which reads as
   independent confirmation that nothing happened. It isn't: the queue merges minutes later, after
   re-running the required checks against the *queued merge result*.
3. **`--delete-branch` is refused and does NOT enqueue — the one case where the error is real.**
   `gh pr merge <n> --squash --delete-branch` fails with
   `X Cannot use '-d' or '--delete-branch' when merge queue enabled` and **nothing happens at all**.
   This is the trap inside the trap: having learned that (1) succeeds despite its error, the
   natural read of a *second* error is that it also succeeded. It did not. Drop both flags.

```bash
gh pr merge <n>                                # no strategy flag, no --delete-branch
```

**Is it queued? `canopy wait pr <n> --merged --seconds 0` says so.** Auto-merge reads as OFF while a PR is in the
queue, so a null `autoMergeRequest` does not mean the queue threw it out. The field behind it is
`isInMergeQueue`, and it is GraphQL-only. `gh pr view --json` does not
expose it (it errors with `Unknown JSON field: "isInMergeQueue"`), and `mergeStateStatus` is **not**
a queue indicator — a queued PR reads `CLEAN`, exactly like an un-queued mergeable one:

```bash
gh api graphql -f query='{repository(owner:"<owner>",name:"<repo>"){
  pullRequest(number:<n>){ state isInMergeQueue mergeStateStatus }}}' \
  --jq .data.repository.pullRequest
# {"isInMergeQueue":true,"mergeStateStatus":"CLEAN","state":"OPEN"}  <- enqueued, working
```

**A queued PR can sit at `OPEN` for minutes with everything green, by configuration.** Read
`min_entries_to_merge_wait_minutes` off the ruleset before concluding anything is stuck: a single
PR waits that long for a batch that never comes and then merges alone. Nothing is wrong during that
window; an agent that goes looking will find only healthy state and may "help" by re-pushing.

```bash
gh api repos/<owner>/<repo>/rulesets/<id> --jq '.rules[]|select(.type=="merge_queue")|.parameters'
```

Then wait for `MERGED` per Step 1 (bound it — the queue's own check timeout is 60min). Treat
`OPEN` + `CLEAN` + "already queued" as **merging**, not failed. The failure this prevents is
*acting on the false negative* — re-pushing, force-merging, or opening a duplicate PR on top of a
merge already in flight.

**Dropped from the queue?** The queue tests your PR merged with main, so the failure is not on the
PR's own checks. `canopy wait pr <n> --merged` names the job that failed there, with its link, also
while the PR is still queued. Read
that job before you re-queue, and never call it a GitHub hiccup without having read it. Pushed a fix? Queue it with the
commit named, or the queue may test the version from before the push:
`gh pr merge <n> --repo <owner>/<repo> --auto --match-head-commit "$(git rev-parse HEAD)"`.

**A long queue is waited for, not jumped.** Moving a PR to the front throws away the builds already
running for others. When one really cannot wait (main is red until it lands), `canopy queue jump <n>
--reason "<why>"` waits until no other build is running, then moves it and records why; the raw jump is
refused. `canopy queue tidy --apply` cancels queue runs whose build is gone, which hold test machines for nothing.

**Never report "shipped" on a merge-queue repo without `state=MERGED`.**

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
