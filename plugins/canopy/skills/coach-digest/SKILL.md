---
name: coach-digest
description: >
  The coaching agent's owner's one view of coaching: what this coach has told each enrolled person,
  how they replied, and the system suggestions it has raised. Owner or admins only. Use for "what
  have you been telling people", "show me the coaching suggestions", "what are the system
  suggestions", "is coaching running". Read-only: sends nothing, records nothing, files nothing.
---

# Coach digest — what was said to whom, and what to fix (owner/admins)

Read `skills/coach/SKILL.md` and its `policy.md` first. Run only when `canopy coach whoami` shows the
owner or an admin (`asker` is `privileged`), or a scheduled run. Anyone else: say it is the owner's
view and stop. Names are fine here, because the owner already reads these logs; **never carry a
quote of a session out of a turn result into anywhere else.**

1. **Is it running at all?** `canopy coach status` says whether you can coach now, on request and
   weekly, and the first thing stopping it. Then `canopy coach coachees` (who has a grant, since when),
   the schedule's `last_status` (`list_schedules <your slug>`), and `list_coaches` for the workspace
   (are you on its coach list). Put these first: when coaching is stopped, or you are missing from the
   list, no note has gone out, and the digest must say so before anything else.
2. **Per enrolled person**, `canopy coach ledger show --person <email>`: each note's date, type,
   habits, `<session>:<index>` references, thread id and reply (`useful` | `wrong` | `already_knew` |
   `pause` | `none`), and any pause. `canopy coach ledger summary` for the counts by habit and reply
   (a habit with several `wrong` replies is one to narrow or retire in the rubric in use).
3. **What the notes said.** The ledger holds no text. The text is in (a) each coaching turn's result
   note (`agents_list_turns <your slug>`, the turns whose prompt starts `/canopy:coach --person`;
   `get_turn` gives `result_note`, written to the shape in `canopy:coach-session` step 9), and (b) for
   notes actually sent, the thread in your mailbox (`list_mail_threads` for your slug, folder sent).
   Quote neither beyond the suggestion's own words; list each note as: person, date, sent or dry run,
   one line per suggestion (habit, what it was about).
4. **System suggestions.** `canopy coach friction patterns` (every pattern id with its type and how
   many different people hit it) and `canopy coach friction report` (those at three or more, as draft
   text for a human). Add the "For the system" parts of the coaching turn results from step 3,
   including ones a single person raised (they are leads, not yet patterns). Group by target: you
   (the coaching agent), a skill or doc, canopy-web or canopy, another agent.
5. **Report** in this order: status of coaching; people and notes; system suggestions by target,
   each with its count of people and the one change proposed; what you could not read and why.
   Propose, in text, the next move for each (reply to a person, a doc or skill PR, an issue draft).
   Open and file nothing (`canopy:coach-friction` § What this is not).
