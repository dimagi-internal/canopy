---
name: review-requester-journey
description: >
  Follow one person's request from ask to outcome: the wait, what they were told, what they had to do
  themselves, and any permission friction on the way. Part of canopy's session-review set. Use for
  turns started by a person via email, Slack, chat or another agent.
---

# Follow a request from the person's side

Part of canopy's `canopy:review-*` set; in a learning run it is a way to read the system lens's
`friction` and `permission` signals (`canopy:brain-learn` §4: a request that died silently, a refusal
with no way forward), emitted as one finding. The agent-side question ("did the turn go well?") hides
the person-side question ("did the requester get what they asked for, and did anyone tell them?").
This lens follows one request end to end. Use it for any turn started by a person, by email, Slack or
chat, or for them by another agent.

For each request, in the person's own words:
1. **The ask.** Who, through which door (email, Slack, chat, a card, a forward), what they wanted.
   Their access: relationship and grade from the caller envelope, the turn mode.
2. **The wait.** Created time, claimed time, first reply, final outcome. A turn `queued — no runner
   has claimed it` or an unclaimed brief is part of their experience. Note runner name and location.
3. **What they were told, when.** Every message they received. Did anything tell them it was blocked,
   waiting on approval, cancelled, or aborted? A draft parked in a manual-mode turn, a turn aborted by
   a guard, a cancelled reply: if the person was not told, that is a finding (`friction`: a request
   that died silently for the requester).
4. **What they had to do themselves.** Steps pushed back to them: "tap approve", "ask an admin", "use
   the UI", a manual re-ask, a second email because the first was lost.
5. **The outcome vs the ask.** Delivered / partly / not, and the evidence.
6. **Permissions on the path.** Any refusal or confinement they met, the words they saw, whether they
   could tell what to do next (`permission`).

Name each finding by the `canopy:brain-learn` §4 signal it is; if your organisation keeps a signal
catalog (for example Dimagi's `review-signals` in the `dimagi/canopy-support` project), add its code
too.

Timestamps: tool results are batch-stamped, so measure the wait from the person's message to the
agent's first and last messages, and from `created_at` on the session. If claim time is not recorded,
say so (that itself is a visibility gap, `canopy:review-qualify` #5).

Return one line per request:
`person-role · door · ask · wait · told? · outcome · what they had to do · access friction`.
Aggregate by door and by access tier so a pattern (every lower-tier requester lands in manual mode
and is never told) shows up as one finding with many examples.

Audience: the line for a named person goes to that person (or to an admin with a step-up read of
them). A pattern across people goes to admins with ids only.
