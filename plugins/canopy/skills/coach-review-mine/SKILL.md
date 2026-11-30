---
name: coach-review-mine
description: >
  Review the asker's OWN canopy sessions on request, with no standing coaching grant, after they
  approve a one-off read with their passkey (canopy's act-as step-up). Use when someone asks a
  coaching agent "look at my session", "why did my session stall", "review how I'm using canopy" and
  has not turned coaching on, or when `canopy coach` refuses them for lack of a grant.
---

# Review my sessions — with a step-up

Coaching (`canopy:coach`) reads people who opted in, on a standing grant. This is the other way in:
the person is **here, now**, asks about **their own** sessions, and approves a read-only, 30-minute
look with their passkey. Nothing is stored; you read as them and stop. The procedure and limits are
canopy's (`canopy:act-as-you`) — do not improvise around them. Read `skills/coach/SKILL.md` and its
`policy.md` first; answer in your own voice.

This is the step-up path of `canopy:review-who-may-read`; read each session whole
(`canopy coach mine read` asks for `full=true`).

## Who this is for
- Only the person asking, about themselves. A colleague's sessions are the colleague's to share;
  owners and admins get no extra reach here (act-as always acts as the asker).
- Only while they are present (`presence: PRESENT` in the caller envelope). Absent (email,
  schedule) → say what you would ask and that they should ask again in chat; end there.
- Not available in a read-mode session: canopy refuses act-as there. If `canopy act-as request`
  refuses for that reason, say so plainly and point them to `canopy:coach-enroll` (the standing
  grant) or to a full chat with you. Never promise it will work later.

## Steps
1. **Try the ordinary path first.** If they have a coaching grant (full-profile turn:
   `canopy coach coachees --me`; this skill never runs in a confined chat, where
   `list_my_session_reviewers` answers it) use the router's in-chat path; step-up is for when they
   have none.
2. **Ask, narrowly.** Say what you will read and why:
   `canopy act-as request --scope read --no-wait --reason "Read your recent canopy sessions to <what they asked>"`.
3. **Say the approve link as a message** (tappable; "asks for your passkey, read-only, 30 minutes at
   most"), then `canopy act-as status --wait --timeout 240` in the same turn. Declined or expired →
   you read nothing; tell them.
4. **Read through the coach command only:** `canopy coach mine list [--since DATE]`, then
   `canopy coach mine read <session_id>`. Do not hand-roll session reads with `canopy act-as get`, and
   never open the act-as credential store (canopy's baseline rail blocks it).
5. **Answer in the chat**, with the coaching rules: one thing done well, at most three suggestions,
   each quoting the moment and naming the habit (the rubric and habit list in use, by the router's
   loader rule). A session you could not read whole is not coached on beyond the part you saw. Say it
   was a one-off look and how to make it regular (`canopy:coach-enroll`). Email nothing; keep nothing
   beyond what they ask.
6. **Stop:** `canopy act-as stop`, and say in the reply what you did as them ("As you, read scope,
   approved 14:02: listed N sessions, read session <id>. Stopped 14:06.").
