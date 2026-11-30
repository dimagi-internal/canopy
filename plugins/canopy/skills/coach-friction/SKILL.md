---
name: coach-friction
description: >
  System-fixing coaching, in its read-only form: record an anonymous friction pattern (a gap in what
  people know, a mistake many make, or a defect in the coaching agent or canopy) and, for the owner
  or admins, report the patterns that at least three different people hit, as text for a human.
  Records no person and no quote; never opens a pull request, pushes, files an issue or posts to a
  board. Use at the end of a `canopy:coach-session` or `canopy:coach-explain`, or when the owner
  asks "what keeps going wrong for people".
---

# Coach friction — anonymous patterns, proposed to a human (read-only)

Read `skills/coach/SKILL.md` (the router and the rules every coaching skill shares) and its
`policy.md`.

## What this is not

It does not fix anything. It does **not** run `gh pr`, `gh issue`, `git push` or any `gh api` write;
it does not post to the board, a Slack channel or an email. `canopy coach friction` has no way to; it
prints text, and a person reads it and decides. (Its one call out tells canopy-web's analytics that a
finding of some type was recorded: an id and the type, no person, no words.) A change to a rail, a
script, a test, the access list or the consent copy is a task for the owner, never something the
coach makes.

## Record — after a coaching turn, never during the note

Do this only once the person's note or answer is finished and sent (or rendered, in a dry run), and
only if you saw something that is **not about the person**: a pattern. For each, decide the type:

| Type | The test | Example of the pattern (not of a person) |
|---|---|---|
| `knowledge-gap` | canopy behaved as designed and a reasonable person still expected otherwise; a doc, a concept or a skill would have helped | people expect a dispatched agent to remember the last run |
| `session-mistake` | the habit on the rubric; it could have gone better | secrets pasted into a chat |
| `system-defect` | the coaching agent or canopy behaved in a way a reasonable person would not expect: a missing skill, a misleading default, a bad error message | a refusal message that names no next step |

1. `canopy coach friction patterns` — reuse an existing `--pattern-id` if it is the same pattern. Do
   not invent a near-duplicate; the count of different people only works if the same pattern has one
   id.
2. `canopy coach friction record --type <type> --pattern-id <slug> --pattern "<one plain sentence
   about the KIND of trouble>" --area <slug> --person <email|me> [--severity low|medium|high]
   [--concept C-…] [--rubric H…] [--ref <session>:<index> …] [--dry-run]`. In a dry run nothing is
   kept and canopy-web is told nothing: the command only prints what it would record. `dry_run` in
   the config does this by itself; pass `--dry-run` for a run that asked for one with the flag.
   The `--person` and each `--ref` are **hashed by the command and never stored**; the record holds
   only the pseudonymous keys. Write the paraphrase about the pattern, never about what a person
   wrote: no quote, no name, no address, no link, no session id. The command refuses text that looks
   like any of them, and if it refuses, say it more generally rather than trying to get it past the
   check.
3. A system-defect must pass the "already fixed?" check before it is worth recording: read the
   current source (code or docs, as `agent-core/using-canopy.md` says) rather than relying on how
   this session behaved.
4. A secret seen in a chat (H6 in the default rubric) is `session-mistake` with `--rubric H6` and
   nothing more: it is counted, never proposed, and never turned into a ticket.

## Report — owner, admins or a scheduled run only

`canopy coach friction report [--min-people 3] [--since YYYY-MM-DD]` lists the patterns seen by at
least three different people (the floor cannot be lowered), each with its count, dates, area, the
recorders' paraphrases and a proposal: for a `knowledge-gap`, a doc or skill change for a human to
make; for a `system-defect`, an issue draft for a human to file on canopy-web or canopy; for a
`session-mistake`, a note to review the rubric item, with counts only. Give the owner that text in the
result as it is. Do not reword a paraphrase into a claim about a person, do not add names or quotes
you remember, and do not copy free text from a record into a command: the draft is for reading.

Nothing reaches a human by itself. The weekly pass may include `report` in its run report.

A person can ask the coach to forget what it holds about them:
`canopy coach friction forget --person me` (and `canopy coach ledger forget --person me`).
