# Choosing the board work

> Detail for the turn procedure, [`turn.md`](turn.md), which holds every step in order. Read it when the inbound is drained and the board is what's left, before you pick a task or name one as waiting on the owner.
> A step or section named here and not found here is in `turn.md` or the file it names for that step.

## Step 2.9 — Choosing the board work: leverage, not list order
When the inbound is drained and the board is what's left, "first actionable task" is not a choice.
Before you start, close every open task with no activity for over 30 days (`canopy agent project-audit
--whole-board` lists them) and write to nobody about it: old work is dropped, not revived (`task-tracker.md`).

1. **Owner-waiting items come first, as an ask, not as work.** List every open task whose next step
   is the owner's (`waiting_on_email` set, an open ask, a next action saying "waiting on <owner>" /
   "needs <owner>'s OK"). Each goes at the top of your summary, written for someone who has not seen
   the task: what it is, why they'd care, exactly what to do, and what happens if they do nothing.
   Answer that last one before you write the ask: **if nothing breaks and nothing waits, it is not an
   ask**, so drop the wait and leave it out. More than three left? Lead with the three that cost most
   to leave, then one line with the count and the link to the rest.
   **A card is a claim, not a fact: re-check each one before you repeat it.** Run its `done_when`
   when it has one, read the PR, page or state it names, and look at `canopy agent tasks --slug
   <slug> --stale` (work ran after the card was last reported on, or it has waited for days). Already
   done? Close it with the evidence (`set --status done --verified pass --verified-note …`). The
   owner's part done? Drop the wait (`--waiting-on-email ""`) and carry on. Still really theirs?
   Only then set `waiting_on_email` on one that says so only in text, with `--ask "<the one thing they
   should answer>"` (canopy-web refuses a wait with no question), so it reaches their page, and
   record what you checked (`--verified-note`). Never promote a card's text to a wait unchecked: that
   is how finished work sat on an owner's page as an ask. **Never write "nothing waiting on you"
   while such a task is open**: check the list, don't recall it.
2. **Rank the top three candidates by what each moves for the owner** (a launch it unblocks, a person
   it unsticks, a risk it closes) over effort. Skip `[MANUAL` and parked/snoozed tasks. Pick the
   winner and say in one line in the summary why it beat the other two.
3. **Do the step the task names, to its end.** A precursor question in it ("first find out why X") is
   a TIMEBOX: answer it, record the answer, then do the named work. An optimisation or cleanup found
   on the way becomes its own task (`agent add`, finding as rationale) unless it is minutes of work.
   At the close: **did the task's named next step get done? If not, why was what you did instead
   worth more?** Say it.
