---
name: review-dry-run
description: >
  What a dry run of any session review or coaching pass is, for every agent: read as the real run
  would, render what would be sent, send and record nothing. Part of canopy's session-review set. Use
  whenever an owner wants to see a pass before it goes live, or an agent's config says dry_run.
---

# Dry run — the shared rule

Part of canopy's `canopy:review-*` set. Any agent that reviews sessions and then sends something (a
coaching note, a digest, a board card) honours this one convention, so "dry run" means the same thing
for every coach, every admin-side reviewer and any agent added later.

## What a dry run is

1. **Same access path, same reads.** It reads exactly what the real run would, through the same path
   (`canopy:review-who-may-read`) and with the same grant. A dry run is not a way to read more or
   less; if the real run could not read it, neither can the dry run. Say the path line
   (`path · scope · audience · sensitive`) at the top.
2. **Renders, does not deliver.** Every note, mail, card or digest the real run would send is written
   out in full, to the conversation or to a scratch file the agent's own tool names (a coach:
   `canopy coach ledger scratch --person <email>`), headed "DRY RUN". Nothing is emailed, posted,
   filed, dispatched to a person or published.
3. **Records nothing.** No ledger row, no cursor bump, no "told" mark, no analytics fact, no
   state-document push. The next real run must see the world as if this one never happened. Tools
   that record take a `--dry-run` flag (a coach: `canopy coach ledger record-note --dry-run` and
   `canopy coach friction record --dry-run` show what they would record).
4. **Same gates.** The pre-send review (`<agent>:agent-turn-review`) and the qualify gate
   (`canopy:review-qualify`) still run, because the point is to see what would survive them. A
   candidate dropped there is dropped here.
5. **Reports its own limits.** Say what the dry run does NOT exercise: the send path, the ledger and
   its backup, delivery to a thread.

**A learning run has no dry run:** every `brain_read` is recorded and a clean end marks the sessions
learned. To see what a learner would find, Run now on a narrow target with a low budget (the brain
page) and dismiss what is wrong; dismissals are remembered. This skill is for reviews outside the
brain.

## Who may see the render

A render quotes the person's sessions. It is read by the people who can read the turn's working log
(the owner, the agent's admins, the workspace's admins, the owner of the machine that ran it - see
canopy's coaching policy, `policy.md` beside `canopy:coach`). It is not wider than the real note would
have been to them, but it is a real read: get the owner's yes before a dry run covers people other
than the owner, and prefer the owner's own sessions first.

## Switches

Any of: a `--dry-run` flag on the command, `dry_run` in the agent's config, an environment variable
the agent documents (a coach: `CANOPY_COACH_DRY_RUN=1`; `dry_run` in `config/coach.json` is on by
default). Any one is enough to switch it on; none of them can switch a configured dry run off for one
person.

## Scheduled and dispatched runs

A weekly sweep that dispatches one turn per person passes the dry-run switch on to each turn. The
sweep's run report says "dry run: yes". A dispatch that loses the switch is a defect, not a dry run.
