# Testing standard

What a test suite in one of our repos is for, and how it runs. The repo's own CLAUDE.md or testing doc
gives the commands.

## What earns a test

- **A rule someone would be hurt by if it broke**: who can see or change what, secrets, money, data loss,
  a published contract, a page that stops working. Test it through the route or function a person's
  action reaches.
- **A failure path and an edge**, and every bug that happened, written so it fails without the fix.
- **Not**: a sentence appearing in a document, a constant equal to itself, a mock called with what the
  test handed it, a class name, a page that merely renders. Delete these when you meet them.

## What blocks a merge

- **Blocking**: behaviour, access, contracts, migrations, type checks, undefined names.
- **Advisory** (`@pytest.mark.advisory`, `*.advisory.test.ts`): wording, docs, comment history, counts
  that only shrink. They run on the PR as warnings and never turn it red.
- **A flaky test is a bug**, fixed at its cause: frozen clocks, no shared state, no fixed sleeps. Never
  retried or skipped green, except behind a tracked issue.

## Is a check worth it

`canopy ci caught <owner>/<repo>` reads the merge queue's failures and says, per check, how often the pull
request then changed (it caught something) and how often the same code merged anyway (noise), plus what
was reverted. Look before adding a slow check, and when a queue feels stuck. Before deleting a test of
real code, plant a bug in that code: if nothing else fails, keep the test.

## How it runs

- **On the engine production uses.** PostgreSQL code is tested on PostgreSQL.
- **Once per tree.** The PR runs what the PR alone can break; the merge queue runs the whole suite on the
  merged result; a push to main does not repeat what the queue just passed.
- **In parallel, in random order where the suite allows it**, split by measured time.
- **Fake only what is outside the repo**, and type the fake against the real thing, so a changed answer
  fails the type check instead of passing against an old one.
- **Shared set-up lives in one helper**, not a copy per file.
