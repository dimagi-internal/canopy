---
name: review-read-session
description: >
  Read ONE session fully (not the tail) and return a verbatim-quoted map: the person's words,
  outcome, friction events, claims and access facts. Part of canopy's session-review set, for any
  reviewing or coaching agent. Use one reader per session, after `canopy:review-who-may-read`.
---

# Read ONE session and return a map

Part of canopy's `canopy:review-*` set. One reader per session, so the signal is not buried. The
reader returns a map, not the transcript.

## Read all of it

- **In a learning run** the session comes from `brain_read`, whole, paged by `next_index`
  (`canopy:brain-learn` §2). Cite `{source, index, quote}`; the brain checks every quote against the
  row.
- **Outside a run**, `canopy_sessions_get_session` returns only **the tail** unless `full=true`. The
  opening ask is where intent lives: use `full=true`; the result is saved to a file, so extract with
  `jq`/`python3 -I` instead of printing it. A turn's raw JSONL: `read_turn_transcript`; one turn's
  events: `read_turn_events`. The agent's own reader may wrap this (a coach reads through
  `canopy coach read`, which asks for the whole session and refuses a partial one; for a direct
  session the person included in coaching it reads the turn's messages and refuses a cut-short view). If a read is
  still partial, say so under "not read", and nothing is coached or concluded about the part you did
  not see.

## Extract, in this order

1. **The person's words.** Every human message, verbatim, with its position. Reconstruct what they
   asked for and decided from their words, not the agent's summary. A brief another agent wrote and a
   compaction summary are not the person's words.
2. **Outcome.** The final agent message, `status`, `close_error`, whether the person got what they
   asked for, how long it took, and whether anyone told them when it stalled.
3. **Friction events** (your organisation's signal catalog if it has one, for example Dimagi's
   `review-signals` in the `dimagi/canopy-support` project; else the signal classes in
   `canopy:brain-learn` §4): tool errors and what the agent did next, retries and loops, rail/guard
   blocks and which rule, refusals and the exact words shown, workarounds, hand-built commands, "I
   can't see", and every pushback or correction from the person, quoted with what triggered it.
4. **Claims.** What the agent said it did or verified, and whether the session shows ground truth for
   it (VERIFIED, ASSERTED, or FIXED-CLAIM).
5. **Access facts:** the caller envelope (relationship, grade, profile), `turn_mode`, the runner, and
   any permission wording the person or agent saw. Tool-result timestamps are batched: measure waits
   from the person's and the agent's own messages.

## Return

`{session_id, who (role only for a coach), agent, runner, turn_origin, window, asked, outcome, time_to_outcome, friction:[{what, quote, ref}], pushback:[...], claims:[...], access:[...], not_read:[...]}`.
Every `quote` is verbatim and carries its position (message index in a run) so the qualify gate can
check it. No quote, no friction item. Never put a secret in the map: say where it appeared.
