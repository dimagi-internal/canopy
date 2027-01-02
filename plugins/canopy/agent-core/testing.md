# Testing standard

What a test suite in one of our repos is for, and how it runs. The repo's own CLAUDE.md or testing doc
gives the commands. **How to write a good test, and how to judge or speed up a whole suite, is method, and lives
in the shared `connect/programmer` guide**: `testing-a-change` before you write one, `improving-a-test-suite` for a
suite (`project_skill`). This file is only what our repos agree on.

## What earns a test

- **A rule someone would be hurt by if it broke**: who can see or change what, secrets, money, data loss,
  a published contract, a page that stops working. Test it through the route or function a person's
  action reaches.
- **A failure path and an edge**, and every bug that happened, written so it fails without the fix.
- **The value, at its limit.** Not that something exists or answered 200. Where the code says `>=`, test the
  limit and one step past it.
- **Not**: a sentence appearing in a document, a constant equal to itself, a mock called with what the
  test handed it, a class name, a page that merely renders. Delete these when you meet them.

## What blocks a merge

- **Blocking**: behaviour, access, contracts, migrations, type checks, undefined names.
- **Advisory** (`@pytest.mark.advisory`, `*.advisory.test.ts`): wording, docs, comment history, counts
  that only shrink. They run on the PR as warnings and never turn it red;
  a run on main keeps one issue (`advisory-checks`) saying which fail there.
- **A flaky test is a bug**, fixed at its cause: frozen clocks, no shared state, no fixed sleeps. Never
  retried or skipped green, except behind a tracked issue.

## Is a check worth it

`canopy ci caught <owner>/<repo>` reads the merge queue's failures and says, per check, how often the pull
request then changed (it caught something) and how often the same code merged anyway (noise), plus what
was reverted. `--tests` names the tests, most noise first: fix from the top. A check that runs on every
change and may fail without blocking goes red on main unseen (one of ours stayed red for two days):
make it block, or move it to a nightly run that files an issue. Look before adding a slow check, and when a queue feels stuck. Before deleting a test of
real code, plant a bug in that code: if nothing else fails, keep the test.

## A suite longer than one call

A Bash call ends at its time limit and takes the tests in it along, with no result. Start a whole suite, a build, anything
that may take minutes, with:

```bash
canopy long -- uv run pytest -q        # in the repo's folder; the words of the command, no quotes around it all
```

It runs apart from the call and waits what fits in one. Exit 0: passed. 1: failed, with the end of the output and the
file that holds all of it. **3: still running, run the same command again** (or `--ask <id>`): it asks, it does not start a second.
4: no result (stopped, killed, over its 60 minutes (`--limit`), the machine restarted, or files changed since it started in
the checkout it runs in or one its words name, so leave them alone meanwhile; it says so when it cannot see changes), which is never a pass. 2: refused by a rail, or given input by a pipe or heredoc, which
it does not pass on (put it in a file). Another `HOME` goes after the `--`: `env HOME=… cmd`. Join what needs a pass with `&&`; several commands are `canopy long -- bash -c '…'`, where a failure inside
a pipe counts (so write `| sed -n 1,3p`, not `| head -3`, which ends the writer), whatever options stand before the `-c` (not with `sh -c`, nor in a script without `set -o pipefail`). `--stop <id>` ends it. Ask until it is over before you end
your turn.

## How it runs

- **On the engine production uses.** PostgreSQL code is tested on PostgreSQL.
- **Once per tree.** The PR runs what the PR alone can break; the merge queue runs the whole suite on the
  merged result; a push to main does not repeat what the queue just passed.
- **In parallel, in random order where the suite allows it**, split by measured time.
- **Fake only what is outside the repo**, and type the fake against the real thing, so a changed answer
  fails the type check instead of passing against an old one.
- **Rows are built once per file**, each test in its own savepoint over them: `@built_once` from the canopy SDK
  in a Django repo. Shared set-up lives in one helper, not a copy per file.
- **Set-up under a fifth of all test time.** `canopy test-audit profile` says how much it is and which set-up is
  repeated. Look at it when a suite gets slow, before adding machines.
- **The tests of code where a mistake hurts notice planted bugs.** `canopy test-audit mutate` plants them.
- **The code scanner reads the code we ship, not the tests**: made-up passwords there only raise false alarms.
