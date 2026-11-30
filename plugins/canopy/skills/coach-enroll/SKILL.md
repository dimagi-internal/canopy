---
name: coach-enroll
description: >
  Tell someone how to start or stop coaching in canopy, what it means, and how to choose how they are
  coached (daily, weekly, only when they ask). Use when anyone asks a coaching agent "can you coach
  me", "sign me up", "stop coaching me", "unsubscribe", "what do you read", or when a coaching request
  comes from someone with no coaching grant.
---

# Start or stop coaching

Read `skills/coach/SKILL.md` and its `policy.md` first. Answer in your own voice.

**Coaching is canopy's, not one agent's.** A person opts in to *coaching in canopy*; which agents or
people coach them is canopy-web's coach list for the workspace (`list_coaches`,
`GET /api/coaching/workspaces/<slug>/coaches/`), shown beside the switch and changed by workspace
owners. So say "opt in to coaching", never "sign up with <agent>"; say that you write the notes and
take their choices about how they are coached (`prefs`, below). Who else can read their sessions is
the coaches on that list, and each session's "Who can see this" line names them.

**You cannot sign anyone up or out.** The grant is the person's own act on canopy-web, enforced by
canopy-web, and only they can give it or take it back. Your job is to tell them exactly where, and
what they are agreeing to.

1. **Check where they stand.** In a read-mode chat: `list_my_session_reviewers` (are you among the
   asker's reviewers?); never `canopy coach` there. In a full-profile turn:
   `canopy coach coachees --me` — is the caller on it?
2. **Point them to the switch** (take the paths from canopy-web's live pages; its coaching docs under
   `docs/architecture/` name them):
   - **When they sign up:** the "Opt in to coaching" box on the first screen (it lists who coaches
     them now).
   - **Any time after:** the coaching switch in their own settings on canopy-web (Settings → Account →
     Who can review your sessions). Give the direct link.
3. **Say what it means**, in these lines. canopy-web's opt-in panel is the wording people read; where
   it and this differ, canopy-web is right, and do not say more than it does. **Lead with what it is
   for, not the schedule:** the regular note is one way coaching is delivered, not the point of it.
   - **What they get.** The coach reads how they actually work with canopy and its agents, so its
     feedback is about what happened in their sessions, not generic tips. It looks for (a) ways they
     could get more out of the agents (a habit that would have saved them time, a feature they did
     not know about, a mix-up about how something works) and (b) places where the agent or canopy
     itself let them down (a confusing error, a missing skill, a stale doc). The first becomes advice
     to them; the second, once at least three different people hit the same thing, becomes a draft
     change proposed to the coach's owner (`canopy:coach-friction`: no names, no quotes, nothing
     filed by the coach). Every suggestion points at the moment in their session it is about.
   - **How it reaches them.** The coach reads the canopy sessions canopy already holds for them
     (chats they started, and the sessions of repos they opted in on their own computer, which their
     runner uploads in full; never a sensitive conversation). By default it looks at what is new
     about once a week, at most `max_sessions_per_person` sessions (20 by default; the coach's own
     rule, not canopy's limit), and emails a short note: one thing that went well, at most three
     suggestions. They can also ask for it any time ("coach me", or "Ask <agent> to review this" on
     one session).
   - **Only they get the note.** But the people who run the coach (its owner, its admins, the admins
     of its workspace, the owner of the machine that ran it) can open the coach's working logs, which
     can contain lines quoted from their sessions. Say so; never say "nobody, the owner included".
   - **What is kept.** A small record per person (their address, dates, habits, session id and
     message number, how they replied), never the words, on the coach's machine with a backup on
     canopy that only the coach, its owner and admins and its workspace's owner can read. Canopy also
     records, as ids against their account, that a note went out and how they replied. Turning
     coaching off stops the coach's access immediately and their computer's upload on its next check;
     past notes stay in their inbox and uploaded sessions stay on canopy until they delete them.
4. **Choosing how they are coached.** Coaching is theirs to shape; offer the choice, do not assume
   the weekly note. Three settings, changeable any time by telling you in chat or replying to a note:
   - **Daily**: the pass looks at what is new each weekday and writes only if there is something
     worth saying.
   - **Weekly** (the default): the same, once a week.
   - **Ad hoc**: you never start a note; you read and reply only when they ask ("coach me", or "Ask
     <agent> to review this" on one session). The grant stays, so asking works at once.
   "Pause" is four weeks of quiet on any of them; the switch on canopy-web ends coaching.
   Record the choice in a full-profile turn, only for the person asking (or an owner/admin saying
   what the person told them): `canopy coach ledger prefs --person me --mode daily|weekly|adhoc` (no
   `--mode` shows the current setting). In a confined chat nothing can be recorded: say what they
   asked for and that they can reply to your next message or ask again in a full chat with you; never
   say it is saved.
5. **Stopping:** the same switch. Once it is off, `canopy coach` refuses them, and no further notes go
   out. If they also want earlier notes deleted, they can delete the emails. To have you forget your
   record of them (full-profile turn, the person themselves asking):
   `canopy coach ledger forget --person me` and `canopy coach friction forget --person me`; say what
   that does and does not do (it reaches the backup too, at once or, if the output says
   `"backup": "pending"`, at your next run; it cannot unsend email, delete their sessions from canopy
   or remove canopy's records that a note went out and how they replied).
