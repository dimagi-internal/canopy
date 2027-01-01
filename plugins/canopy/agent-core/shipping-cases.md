# Shipping: the cases with their own instructions

> Detail for the ship loop, [`shipping.md`](shipping.md). Read the section that matches; a step named here and not found here is there.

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

## Tests, commit and push in one command

Where calls run without a prompt, `git push` and `gh pr create` stop when a pytest, unittest, npm, vitest or jest run earlier
in the same command did not pass, also behind `| tail`, or never ran because the `cd x &&` or `source y &&` before it failed. A later passing run clears it, and `! pytest x`, or tests run again after `git stash`, count as meant to fail. When the failure is otherwise expected, or the push is
right all the same: `CANOPY_PUSH_ANYWAY=1 git push …` (the same in front of `gh pr create`). It does not see tests run
inside `bash -c`, a script or `make`, and not a command that puts a job in the background: join those with `&&`.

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
pre-rebase green is void. The canopy repo has no per-PR bump: a workflow bumps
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
# or, over REST when GraphQL is browning out (shipping-wait.md, Step 1b):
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
that job before you re-queue, and never call it a GitHub hiccup without having read it. Pushed a fix? A plain
`gh pr merge --auto` may give the queue the version from before the push. This one waits until GitHub shows the pushed commit:
`git push && canopy queue merge <n> --repo <owner>/<repo>`.

**A long queue is waited for, not jumped.** Moving a PR to the front throws away the builds already
running for others. When one really cannot wait (main is red until it lands), `canopy queue jump <n>
--reason "<why>"` waits until no other build is running, then moves it and records why; the raw jump is
refused. `canopy queue tidy --apply` cancels queue runs whose build is gone, which hold test machines for nothing.

**Never report "shipped" on a merge-queue repo without `state=MERGED`.**

## A PR built on another open PR

The queue squashes what it merges, so main gets the first PR's work as one new commit. The second PR still
carries the old commits, conflicts with it, and loses its finished checks. Queue the second only after the
first has merged and its own commits are moved onto main. In a checkout of the repo, with nothing uncommitted:

```bash
canopy queue restack <n> --repo <owner>/<repo> && canopy queue merge <n> --repo <owner>/<repo>
```

It moves and pushes only that PR's own commits, or refuses, says why and changes nothing. When it cannot tell which
are its own, name the last one that is not with `--after <commit>`; everything in the commits up to there is left out. On a conflict it prints the rebase to do by hand.
Three deep: one at a time, from the bottom, each after the one below it has merged.

When the second does not need the first's code, branch it from main instead.

## Optimise what you MEASURED, not what you assumed

A confident diagnosis of a slow page is cheap to disprove. Batching a loop that looked like the
culprit can make its own path many times faster and move the page not at all, because the time was
somewhere else (here: a per-item helper re-reading the same file every iteration;
memoising it was the cure). **When the part you are optimising cannot account for the time** (time it in
isolation: if its floor is a small fraction of the total, it is not the bill), **stop and profile
the real path against real data.** A wrapper that counts calls and seconds per method is usually a
few lines and it ends the argument. Read the deploy workflow before blaming the pipeline for a
stale image.

## Step 3: the shape of the ship line, and why "auto-merge armed" is not a close

```
Ship: PR #<n> state=MERGED mergedAt=<timestamp>
Live: <what I did, and what it did> | not yet tried live: <what>
Next: /ace:update run in-session; no MCP change, so no restart needed.
```

Armed-but-stuck is indistinguishable from merged to whoever reads
the report next, so the caller either re-polls by hand (defeating the point of backgrounding) or
silently builds on unmerged work. This is `agent-turn-review` § B applied to shipping: a done-claim
gets **verified, not asserted**.

## `Requested-by:` on a laptop turn, or with no name

On a laptop turn (no variable), take the first name from the caller envelope (`who_is_asking`) when
someone other than your owner caused the work. Nobody in particular (a schedule, your own backlog), or
no name = no trailer.

## Before the merge: a fresh review, and a run over real records

**Consent, who may see what, counting people for privacy, or a whole new part of the system.** An agent that did
not write the change reviews its diff before the merge. Give it the change and what it must guarantee, not your
conclusion. Fix what it finds, then merge, and say in the PR that it was done. A review after the deploy finds the
same faults while they are live.

**A change that counts, filters, dates or migrates existing records.** Run the new rule over the real records,
read-only, and read a few rows on each side of it yourself: tests hold only the rows you thought of. Check which
moment a date field records (when it happened, or when it was stored) and whether a list stops at a limit. For a
data migration, also say what the version still serving does to the same rows meanwhile.
