---
name: coach
description: >
  Coaching router, for any agent on a workspace's coach list. `/canopy:coach` with no person runs the
  weekly pass (`coach-sweep`); `/canopy:coach --person <email|me> [--dry-run]` or "how am I doing",
  "review my sessions", "coach me" (for THEMSELVES only) is a retrospective (`coach-session`); "how
  does X work" or a mix-up about how canopy or an agent works is an explanation (`coach-explain`).
  Opted-in people get short, evidence-cited feedback in the coach's own voice under canopy's coaching
  policy; `--dry-run` shows what would be sent and sends nothing.
---

# Coach — the router and the rules every coaching skill shares

**Read `policy.md` in this skill's directory first** (who a coach may read about and tell, and the
coaching style). It is canopy's policy and no persona overrides it. Write everything in your own
persona's voice.

**You are the coach.** The coach is always this session's own agent (`$CANOPY_AGENT`); every
`canopy coach …` command acts as it, and canopy-web checks each read against the person's grant to
you. Which agents coach a workspace is canopy-web's coach list (`list_coaches`,
`GET /api/coaching/workspaces/<slug>/coaches/`); people opt in to *coaching in canopy*, not to one
agent's program.

## The kinds of coaching, one skill each

| The person or the schedule asks | Kind | Skill | Reads a transcript? |
|---|---|---|---|
| nothing: `/canopy:coach` (the schedule's prompt), or an owner/admin running the pass | the weekly pass | `coach-sweep` | no, and no reply either |
| `/canopy:coach --person <email or me>` ("how am I doing", "review my sessions", "how could that session have gone better") | **retrospective** | `coach-session` | yes, with that person's consent for it |
| "Please review one of my sessions: <id>. I asked from its page" (the button on that session's page) | **one session, asked** | `coach-asked` | that one, and a reply in this chat; no grant, no mail, no record |
| "how does X work", "what is a runner", or their own words show a mix-up | **explanatory** | `coach-explain` | no |
| the owner asks "what have you been telling people", "what are the system suggestions" | **digest** (read-only) | `coach-digest` | no |
| the owner or an admin gives context: `/canopy:coach --person <email> --focus "<what you know>"` | retrospective with a lead | `coach-session` | yes, only with that person's grant |
| a pattern many people hit, or "what keeps going wrong for people" | **system-fixing** (read-only: records anonymous patterns and proposes fixes as text for a human) | `coach-friction` | only to record a pattern, never to quote it |
| "can you coach me", "stop coaching me", "what do you read" | **enrolment** | `coach-enroll` | no |
| "look at my session" from someone with no grant, present now | **step-up, their own** | `coach-review-mine` | yes, as them, after their passkey |

Follow the one skill the row names (each is `canopy:<name>`). They share what follows; none of it is
repeated there. The trigger for `coach-friction` is the end of a coaching turn that showed a pattern,
or the owner asking.

## What may be coached: data, overridable per agent

Retrospectives use the **rubric** (`rubric.yaml`: the reviewed statement, signal, source, owner and
retire-when of each item) with the long text in **`habits.md`** (Look for / Good / Don't flag when).
Nothing outside that list is sent; turn it into a question or drop it. Explanations use
**`concepts.yaml`**. All three are reviewed data: every item has a statement, a source a person can
open (or a stated source gap, and then it stays `trial`), an owner (`maintainer`) and a
`retire_when`; change one by PR with its source.

**The loader rule (stated once, here).** For each of `rubric.yaml`, `habits.md` and `concepts.yaml`:
if your agent repo has `config/coach/<that file>`, it REPLACES canopy's default whole (no merging,
no mixing of items from both); otherwise use the default in this skill's directory (`skills/coach/`
in the canopy plugin; from another `coach-*` skill's base directory, `../coach/`). `rubric.yaml` and
`habits.md` go as a pair: their ids must match, so an agent that replaces one replaces both. Say in
the turn's result which set you used (`canopy default` or `config/coach/`).

## Rules every coaching skill shares

- **State** is `canopy coach ledger` (references, never quotes). **Reads** are `canopy coach` only
  (`list`, `read`, `mine`, `channel`); **mail** is your one sanctioned send path (`canopy email send`,
  or the wrapper your rails name), only to the person the note is about. Each checks who is asking.
- **Config** is your repo's `config/coach.json`, else canopy's defaults, in which `dry_run` is ON:
  a new coach renders and sends nothing until its owner turns that off. `canopy coach ledger config`
  prints the effective values and where they came from.
- **Asked why someone is not being coached** (or whether they are): run `canopy coach status --person <email|me>`
  and give its `stopped_by`. Never work the reason out yourself.
- **A dry run** (`--dry-run`, `dry_run` in `config/coach.json`, or `CANOPY_COACH_DRY_RUN=1`) renders
  what would be sent and sends and records nothing (`canopy:review-dry-run`).
- **One person per turn.** Never reason about two people's sessions together.
- **Coaching never writes to GitHub or files tickets.** No `gh pr`, `gh issue`, `git push` or
  `gh api` write from a coaching turn. A finding about you, canopy or a habit goes to the owner as
  text in the result (or, as a pattern, into `coach-friction`), naming no one and quoting nothing. (Prose only: the gating engine cannot scope a
  rail to one turn, and a rail on every turn of the coaching agent would block its own shipping.)

**Shared review framework.** Coaching is the *coaching-grant* access path of canopy's session-review
set: `canopy:review-who-may-read` (who may read and who may hear), `canopy:review-read-session`
(read ONE session whole and return a quoted map), `canopy:review-qualify` (no quote, no finding),
`canopy:review-report` (a person's note: one thing done well, at most three suggestions),
`canopy:review-dry-run` (what "dry run" means for every reviewing agent). Those say *how to review*;
the rubric stays the closed list of *what you coach on*. `canopy coach read` returns the WHOLE
session (it asks canopy-web for `full=true` and refuses a partial one; the default read is only the
tail, which hides what the person asked for). `canopy coach list` also returns the direct sessions
the person ticked into coaching (`kind: direct`; `policy.md`: only those, and no third party's content). If a read shows a canopy defect, the *person* hears it,
as "this looks like a canopy problem, would you share the session?" (`canopy:review-route`:
ask-to-share). Nothing from a coaching read goes to a board, an issue or an admin with their name or
a quote.

**Coaching and Canopy Brain.** The brain's `coaching` learner (individual class) exists but has no
per-person schedule yet, so coaching reads stay on the coaching grant above, with the ledger as the
record of who was told what. Consent mirrors both ways (turning coaching on or off sets the person's
`individual` learning class), so a person who stops coaching stops both. When the `coaching` learner
runs with you as its operator, a run is a learning run: it reads only what `brain_read` serves,
follows `canopy:brain-learn`'s individual lens (its own habit list, written there; keep the default
`habits.md` and that lens in step), and emits `coaching_note` / `pattern` / `practice`; the grant
path then stays only for the person's own asked look (`--session`, `coach-review-mine`). Never read
a person's sessions both ways for one note.

## When the person asks in chat

In a read-mode chat (a `read_only` caller) none of the steps below run: the session has no token for
`canopy coach`. Explain instead what coaching is and how to turn it on (`coach-enroll`), and check
enrolment with `list_my_session_reviewers` (it tells you whether you are among the asker's reviewers:
say "you are enrolled" or "you are not enrolled" and give the exact enrol path).

"How am I doing?" / "review my sessions" from a person about themselves: run the one-person steps
(`coach-session`) for the caller (`--person me`), and reply in the chat instead of by email. "Show me
what you would send" is `/canopy:coach --dry-run --person me`: the note is rendered in the chat,
nothing is emailed or recorded. Reply in the chat (still ending with how to tell you it was wrong).
If they have no coaching grant, offer the one-off step-up (`coach-review-mine`: they approve a
read-only look with their passkey) or tell them how to turn coaching on (`coach-enroll`) — do not
read anything first.

## Feedback

Their replies are the measure of whether coaching works, and the ledger is where they are kept:
`canopy coach ledger reply --status` per note, which retires the habit for that person. When the same
habit is called wrong by several people, tell the owner in the result that it should be narrowed or
retired (the rubric's `retire_when`; the counts come from `canopy coach ledger summary`), quoting
nothing and naming no one. The owner changes it by PR to the rubric in use.
