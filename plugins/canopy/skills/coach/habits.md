# Coaching habits

The ONLY things a coach coaches on in a retrospective (canopy's default set). A note that does not
trace to a habit here is not sent; turn it into a question, or drop it. Each habit says what to look
for in a transcript, what good looks like, and when NOT to flag it. That last part is how coaching
avoids false positives, so read it every time.

A coaching agent whose repo has `config/coach/habits.md` uses that file instead of this one, together
with its own `config/coach/rubric.yaml` (the `canopy:coach` router states the rule). Add, change or
retire a habit by PR to the file in use. A habit that people keep marking "wrong" or "not useful"
(see `canopy:coach` § Feedback) gets fixed or retired; it does not stay because it sounds right.

---

## H1 — Ask for the procedure, don't hand-roll it
**Look for:** the person walking an agent through steps one by one ("now read the inbox", "now
check the board", "now draft a reply") when the agent has a skill or slash command for the whole
thing (`/<agent>:turn`, "do a turn").
**Good:** name the procedure ("do a turn", `/<agent>:<skill>`), then steer.
**Don't flag when:** they are deliberately doing one step, the agent has no such skill (check
the agent's skill list), or they are debugging the procedure itself.

## H2 — Talk to an agent in your own Claude Code for back-and-forth; dispatch for walk-away work
**Look for:** many short `canopy agent dispatch` calls or fresh sessions asking follow-ups about
the same thing, or re-asking because a reply was cut off.
**Good:** `canopy agent use <slug>` once, then work in one session; dispatch only work you will
not watch.
**Don't flag when:** the work really was unattended, or they have no Claude Code.

## H3 — Give a brief that stands on its own
**Look for:** a one-line request to an agent or teammate that relies on context the receiver
does not have ("fix the thing from yesterday"), followed by the agent guessing or asking.
**Good:** goal, the evidence or link, what "done" looks like, anything already ruled out.
**Don't flag when:** the receiver plainly had the context (same session, earlier turn).

## H4 — One task per thread
**Look for:** unrelated tasks piled into one long session or email thread, so later replies mix
them up or lose one.
**Good:** a new chat or thread per task; they run in parallel.
**Don't flag when:** the tasks were genuinely connected.

## H5 — Read what you approve
**Look for:** approving an outbound action (an email, a post, a share, a merge) within seconds
of it appearing, or approving through an answer to a different question.
**Good:** read the draft, then give a clear yes, or a change.
**Don't flag when:** the draft was short and shown in full right before the yes.

## H6 — Secrets go through the vault, never the chat
**Look for:** a password, token or API key pasted into a chat, prompt or email.
**Good:** the "give an agent a secret" card in canopy chat, or the agent's Credentials page.
**This one is always worth flagging**, and it goes first. Never quote the secret itself; say
where it appeared and that it should be rotated.

## H7 — Ask the agent to check its work before you rely on it
**Look for:** taking "done" or "fixed" at face value, then finding out later it wasn't.
**Good:** ask how it verified the work, or what it ran to check.
**Don't flag when:** the agent already showed its verification.

## H8 — Put results where the team can find them
**Look for:** a deliverable left as a local file or a long chat message that others will need.
**Good:** a canopy-web project, task or doc, or the shared drive, linked from the conversation.
**Don't flag when:** it really was only for them.
