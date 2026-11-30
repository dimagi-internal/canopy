---
name: review-report
description: >
  The report shape per audience after a session review: a coaching note for a person, a ranked
  digest for admins and the owner, and where each lands. Part of canopy's session-review set, for any
  reviewing or coaching agent. Use last, before the agent's pre-send review.
---

# Report — one shape per audience

Part of canopy's `canopy:review-*` set. Pick the audience first (`canopy:review-who-may-read` §2 and
§3); the shape follows. Write in your own persona's voice; a coach also follows canopy's coaching
policy (`policy.md` beside `canopy:coach`).

## For a person (coach)

One thing they did well, with where. Then at most three suggestions, ranked by how much each would
change their day; zero is fine. Each: what happened (quoted, with the session link), the habit in
plain words, what to try next time, three or four lines. Never quote a secret: say where it was. End
with how to say it was wrong or not useful, and how to stop. Only about them.

## For admins / the owner (digest)

A learning run writes no digest: its findings are the digest, on the workspace's brain page
(Findings), read by the learner's audience. Write the shape below only for a review outside a run, or
when the owner asks for a digest of brain findings in the chat (then list them, do not re-derive
them).

Lead with the answer: how many sessions, which path read them, what window, what was not covered.
Then at most ten findings, highest severity first. Each: title · kind
(`defect|design|skill|provision|answer`) · severity · who it hurt (role/door, not names, unless the
reader is the admin who can already see them) · evidence (session id + a short verbatim quote) ·
proven vs inferred · proposed fix and owning repo · already-fixed check result · how many sessions. A
permissions finding says: what the person saw, what they needed to know, the role that would have
fixed it, and, for a design finding, the model you propose. Close with the top three decisions that
are the owner's.

## Where it lands

- The board and issues via `canopy:review-route`; the digest in the chat when the owner is present.
- No transcript dumps. No quotes from sensitive sessions or coaching reads.
- Record nothing about what you read: in a learning run canopy-web records it; a one-off read keeps
  no cursor (`canopy:review-find-sessions`). Never a record of what you concluded about people (a
  coach's ledger holds ids and dates only, never a conclusion in words).

## Before it goes out

Run the agent's pre-send review (`<agent>:agent-turn-review`, else `canopy:agent-turn-review`).
Every claim traces to a quoted line; nothing about a person goes to anyone but them. In manual mode
the owner approves the send; in auto it goes after the review. In a dry run nothing goes out
(`canopy:review-dry-run`).
