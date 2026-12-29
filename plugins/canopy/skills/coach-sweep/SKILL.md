---
name: coach-sweep
description: >
  The weekly coaching pass: who has opted in to coaching with this agent, who is due, and one turn per
  person who is, handed to that person. Reviews nobody and reads no session itself. Started by the `canopy:coach`
  router for `/canopy:coach` with no person (the schedule's prompt), or by the coaching agent's
  owner/admins. Use `canopy:coach-session` for one person.
---

# Coach sweep — the weekly pass (`/canopy:coach [--dry-run]`, no person)

Read `skills/coach/SKILL.md` (the router: the kinds of coaching and the rules they share) and its
`policy.md`.

The pass runs every weekday, because some people chose daily; `gate` decides per person (a weekly
person is skipped until their week is up, an ad hoc person always), so a quiet day is a list of
recorded skips.

The pass reviews nobody itself and reads no session and no reply. Its job is that **every enrolled
person is either handed to their own turn or skipped for a reason it can say**, and that the run
reports it. Never silence.

1. `canopy coach ledger config [--dry-run]` — read `dry_run` (the flag, `config/coach.json` or
   `CANOPY_COACH_DRY_RUN` can each switch it on; canopy's default is on). Say in the result whether
   this is a dry run. `cannot_hand_off` not empty → the result is that one line, and the pass ends here:
   list nobody and dispatch nobody.
2. `canopy coach coachees` lists everyone with a live coaching grant to you. Nobody else is ever
   reviewed. **None at all** → the result says so in one line ("nobody has turned coaching on yet;
   the switch is Settings → Account → Who can review your sessions") and ends.
3. For each one: `canopy coach ledger gate --person <email>` (ledger only; it lists no session).
   `dispatch: false` is a recorded skip, never an error:
   - `paused` — they asked for quiet;
   - `adhoc_only` — they chose to be coached only when they ask; never a problem, never nudged;
   - `contacted_this_week` — a note or message went to them inside their gap (7 days, or today for a
     daily person);
   - `not_a_scheduled_pass` — step 1's `cannot_hand_off`: stop, as there;
   - `backup_unreachable` — this box has no ledger and its backup on canopy-web could not be read;
     put that in the report, because nobody is coached until it can be.
4. For each person to dispatch, start ONE turn per person: one person per turn is the rule that
   stops one person's sessions bleeding into another's note.
   `canopy agent dispatch --slug <your slug> --no-task --reads-for <email> --handoff --handoff-to <email> --handoff-reason "Coaching on <email>'s own sessions: the note is theirs to read and answer" --prompt "/canopy:coach --person <email>"`
   (append ` --dry-run` inside the prompt when step 1 said dry run). Do not review anyone in this
   turn. `<your slug>` is your own (`$CANOPY_AGENT`): a coach never dispatches another agent to
   coach. `--no-task`: a person's coaching never goes on a board others read. **A handoff to that person, never `--managed`:** this pass reads no reply, so it does not
   drive the session; the person it is about does.
5. End with the run report (for the full picture across people, the owner runs `coach-digest`),
   emails only and counts: enrolled N; dispatched (emails); skipped (email and reason); dry run
   yes/no. That report is how the owner sees that the pass ran.

`--reads-for` is what lets that turn read them at all. canopy-web holds it to that one person's
sessions, lets it write mail only to them, and gives it no GitHub identity. A dispatch without it
reads no one, and this pass itself reads no session: if a dispatch is refused, report the refusal and
go on.

Who is told what is decided in each person's own turn (`canopy:coach-session`): coached, told
plainly why there is nothing (nothing readable, nothing new, nothing to flag), or skipped for a
recorded reason. This pass only guarantees that nobody is dropped without a line in the report.
