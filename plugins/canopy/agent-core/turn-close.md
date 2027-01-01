# Closing a turn

> Detail for the turn procedure, [`turn.md`](turn.md), which holds every step in order. Read it when the work is done, before the closing summary.
> A step or section named here and not found here is in `turn.md` or the file it names for that step.

## Step 3 — Skill-development self-check (every turn, explicitly)
Answer out loud and report:
1. **Did I create or improve a skill this turn?** Name it.
2. **Did I hand-repeat a multi-step pattern that SHOULD be a skill?** If so, build it now (or say why
   it is genuinely one-off).
3. **Did friction this turn suggest a fix to my own skills?** (A stale checklist step, a wrong command
   in a SKILL.md, a missing rail, a gap in the stack.) Fix it where it lives, this turn.
   **Fleet-process fixes go to canopy's `agent-core/` (a PR); agent-local fixes go in
   your own repo.**
4. **Did a human give behavioral feedback this turn — "always X", "next time Y", "you should have
   Z"?** If it changes how a task a skill governs should be done, it goes in **that skill's
   procedure** THIS turn; **a memory note is NOT a substitute** (memory is passive recall, a skill
   edit is enforcement). Name the skill you edited. Park it in memory only if no skill owns the
   behavior, and say why.
5. **Did I EXPRESS that evolution to the people I'm replying to, with exact links?** If a skill
   changed and the reply goes to internal stakeholders, surface it in the reply (the "Show the team
   how you evolved" rule in `turn-reply.md`). Skip it for external comms.

## Step 4 — Close the turn
Give the human ONE concise combined summary, distilled in chat, never an internal markdown file.
**Lead with what you DID** (link PRs / artifacts / threads); then per counterpart: proposed action,
what was approved & done, what is parked; then your recommendation and what else is worth doing;
plus anything still blocked from preflight. Mark fully-handled items done; leave items awaiting a
human decision open.

**Answer first; the audit lines go last.** When a person is reading (any chat turn or watched
session), the first two or three lines answer: is it done, and does anything need them. **In a long
chat, or after a gap, open with one line on what the work is for** ("This was about making the nightly
tests trustworthy"): they have been elsewhere since and may not remember which chat this is. The required
checklist lines (skill self-check, `projects:`, `people:`, the duplicate-session and re-read checks,
what the pre-send review caught) go after everything else as one short block, or are left to the
filed close (`<slug>-close`) when that carries them. **This holds for unattended turns too** (the
owner reads later, cold). When any open task waits on the owner (`turn-board.md` item 1), the summary opens
with a **Needs you:** line naming each, and what goes wrong if they leave it.
**Test:** could they stop after the first paragraph and know what happened and what is theirs?

**Write it in THEIR vocabulary, not your bookkeeping.** Board task ids (`T7`), run ids, session ids,
internal slugs and ext_ids are your plumbing. Name the actual thing ("the connect-labs audit-scan
cleanup you queued Monday"); an internal id may appear only in parentheses AFTER the plain-language
name, and only when they'd use it to look something up. Expand or cut jargon a reader outside your
loop can't resolve. **Test:** could someone who has never seen your board read this top to bottom
without asking "what is that"?

**Never invent a person's name; carry the identifier your source gave you.** A GitHub handle, email
local-part or Slack id is *data*; the human behind it is not derivable from it (`ctsims` is not
"Chris"). Cite people as the handle (`@ctsims`) unless you have their real name from an
authoritative source (`gh api users/<login> --jq .name`, a directory, CODEOWNERS, their signature in
a thread you read). **The same covers pronouns:** use they/them for anyone whose pronouns you have
not been told.

**Recommendations must be decidable: say what you'll DO, not what you're wondering.** Every
recommendation carries **the call you're making**, **the default if they say nothing** and **the
cost** (rough effort / risk). Rank them, the one that unblocks the most first; number them so a reply
can say "1 yes, 2 no". Don't end on a question you could have answered yourself: an open question is
worth their attention only when the branches lead to different work and you cannot pick from
evidence. **Blockers get the same treatment:** name the exact command or action that clears each.
**A question must be answerable from its own words**, in chat as much as on the board: what the thing is, as
they would recognise it, what happens on yes and on no, and what you recommend. Check every fact and
trade-off in it BEFORE you ask, not once they doubt it.
**A step for a person carries its full link or the whole command, one you know works today**; a command that is
only proposed is described in words, never shown as one to type.

### The status line
**End an UNATTENDED turn with an explicit status line, the last thing you say.** Never end
ambiguously. **With the person present (see "Presence") there is no status line** (the Stop hook
enforces it: `hooks/status_line_guard.py` blocks a stop that carries "Session complete" / "Session paused" while
presence is PRESENT). "Complete" is a claim: write it only when nothing you said you would do is still
undone; work inside your authority that you have not done is not "open on the board", so do it
before the line or name it as undone. **An incident-style turn (an alarm, a page) does not type the
line:** `canopy closeout record` computes it (`orchestrator/closeout.py` defines the facts) and
`hooks/closeout_guard.py` blocks "safe to close" on any verdict but CLOSED; an agent that opts in
(`--improvement-policy`) is not done until a MERGED PR fixes the cause or ships the signal that makes
the next fire diagnosable.
- **Done, nothing open →** **"✅ Session complete — safe to close."** (a trivial turn: "Nothing
  actionable — archived the thread. ✅ Session complete — safe to close.")
- **Something parked awaiting a human decision →** **"⏸ Session paused — waiting on you for: `<the
  one thing>`."** and leave it open. (Auto-mode turns never use this line; see "Turn mode".)

**Before you write the pause line, ask whose call the thing you named is.** The test is one question:
**is it inside my own authority?** Repo-internal, reversible, no send, no public write, no spend
(`agent-turn-review` §C 7b) means the pause is false: `⏸ waiting on you for: whether to continue` is
the tell, since continuing was never theirs to authorise. Delete the line, do the thing, close on
what you did.
- **An interrupt is a check-in, not a stop order.** A mid-turn "what are you working on?" is gated by
  nothing (the review runs only on outbound artifacts), so answer what was asked, then carry on; only
  being told to stop, or a genuine fork you cannot settle from evidence, stops a turn.
- **A REFUSED TOOL CALL stops even less.** A declined permission prompt or fired deny rail refuses
  exactly ONE action; the rest of the independent, scoped work is still yours, and a rail firing is
  the system working. **Name what was refused, check whether a sanctioned path reaches the same goal
  (the rail's message usually names it), and carry on.** Stop only if the refused call was genuinely
  load-bearing for everything else, and say so explicitly. Never re-issue the identical call, never
  escalate the whole turn over one refusal, never end on `⏸ Session paused` naming the denial.

### Say what you are handing back: `asks` or `finished`
**When a turn ends by handing the conversation back to its person, say which kind of handback it
is: call canopy-web's `set_handback` tool (`POST /api/canopy-sessions/lineage/handback`) with your
`turn_id` and `kind: "asks"` when you need an answer or a decision before you can go on, or
`kind: "finished"` when the work is done and they only need to glance and close.** It is how /ide,
the supervisor feed and the phone tell "your move: it asks" from "your move: finished" without
parsing your prose, so a person working their list top to bottom can trust it. Say `asks` whenever
your last message holds a question, even alongside a report: a question shown as "finished" is the
worst miss this signal can make. Saying nothing is safe (the session reads plain "your move"); a
wrong `finished` is not. **It is for a chat, an email, or a session set to close when finished.** Any other
turn (a schedule, work another agent sent) has no person to hand back to: skip it. Called there anyway, it answers
`recorded: false` and marks nothing; that is not a fault, so do not retry it or mention it. **A session set to close when finished** (`close_when_finished`: a finding's Fix
conversation, or any session its starter set it on) closes itself at the end of the turn in which you say
`finished` and its work is done; without `finished` it stays open, and with `asks` it goes to its person.
So do not leave an optional offer in the last message of finished work: put what they should know where
the work lives (`worth_knowing` when you set a finding done). It counts for this turn only, and the next turn clears it. A managed child
still reports back to its parent (`report_back_to_parent`); that is what makes it done.

### Close-out requirements
**REQUIRED close-out line: `projects: <audit summary | clean>`.** Run `canopy agent project-audit
--slug <slug>` (read-only, always exits 0; `--json` for the full result) and carry its last line
into your summary verbatim. **An ABSENT line is the failure; `projects: clean` is valid.** It
reports active work the board cannot see and finished work the board still shows as live (checks are
listed in the docstring of `src/orchestrator/project_audit.py`). Confirm each "shipped task still
open" hit has nothing left (a dispatched card is shipped by a different session than the one that
filed it), then close it with `agent set --status done`. A "card with newer mail" names a thread
holding a message the card does not account for: read it, and update or close the card in the same
turn, above all when you answered that thread yourself. `Projects/` folders with no active project
are dormant, not defects. **Fix what is cheap in-turn** — file a task into its project (`agent set
--project`), register the project for a folder you are actively working in again (same name,
`--drive-folder-url` of the existing folder), record the turn (`agent turn --task --session-id`;
without `--upload` that is board bookkeeping, not publishing) — then report what is left, with the
reason, in the line's place (e.g. `projects: 2 loose tasks — T4, T6 are single-run one-offs`).
A turn a chat, mail or Slack message started is shown only what its conversation left, with a count of the older ones: they
are for the turns that work the board, which see the whole list.
**A flag left standing twice in a row is a decision you keep not making:** fix it, or put the task
where the audit stops counting it (`[MANUAL`, a `Parked:` / `[PARKED` next action, or
`snoozed_until`). If the audit could not reach canopy-web, report that line as-is.

**No idle managed child at the close.** If this turn started sessions, run `canopy sessions
children` before the status line: close each managed one you have the result of, hand off any a
person should take, and name the handoffs in your summary. Only a still-running child may be left
(§ Spawning sessions: managed or handoff).

**Publishing to canopy-web is MANUAL — none of it is an automatic close step** (the exception is the
auto-mode turn record, see "Turn mode"). `/agents/<slug>` is refreshed on request; a turn is complete
when the work is done and the status line is set. Do any of these ONLY when the human explicitly
asks to publish/share:
- **Mirror the skill catalog** (also registers the agent if new): `canopy agent skills --slug <slug>
  --from-repo skills`. `--from-repo` takes the dir that HOLDS the skill dirs (`skills`, NOT `.`), run
  from the repo/worktree root.
- **File a deliverable on its project:** `canopy agent project-set --slug <slug> --project
  "<Project>" --append-link "Label|<url>"`.
- **Package / share this turn:**
  ```
  canopy agent turn --slug <slug> --title "<what this turn did>" \
    [--session-id <claude-session-id>] \     # default: $CLAUDE_CODE_SESSION_ID (set inside Claude Code)
    --task <ext_id> [--task <ext_id> …]      # the board task(s) this turn advanced
    [--project <handle>]                     # the project this turn worked on (its own conversation only)
    # --upload   publishes a /share/<token> link of the transcript (an outbound action; rides the
    #            same approval gate as a send). Use ONLY if the human asked to share. Outside
    #            Claude Code (no session env) pass --session-id or --upload.
  ```
Turn recency is not a readiness signal (`canopy agent health` reports it as info only). The board at
`/agents/<slug>` stays the shared trigger + approval surface regardless of publishing.

**CLOSE CHECKLIST — confirm each in the summary (these get silently skipped under load); each item
points at the rule that defines it:**
0aa. Not a DUPLICATE turn on your item's ref (the picked ref, on an unscoped turn); say what you stood down on.
0ab. No live SIBLING turn on a different ref (`--slug` count); if one was live, how you kept off its artifacts and send.
0ac. Both counts RE-RUN immediately before the first write/send; say what the re-check found.
0ad. The THREAD re-read immediately before the send; if something had landed, that you stood down or rewrote.
0a. On a scoped turn, the counterpart's other recent mail swept (one `from:<them> newer_than:3d` search).
0b. The `To:` line checked before drafting any reply (cc'd only → silence unless you can state a confident reason).
0. Every inbound item DISPLAYED verbatim before it was worked on; if you cannot point to where, you skipped it.
1. `<slug>:agent-turn-review` ran on every outbound reply.
2. Skill-development self-check answered (Step 3).
2a. `projects:` line present (`clean` is fine; a missing line is not).
2b. In an unattended turn, each defect you found and left (outside your task, or not fixed) is a card on the board of the
   agent whose repo it is (`canopy agent add --slug <agent>`), named in the summary: nobody reads it if it is only said there.
3. Published to canopy-web ONLY if the human asked.
4. Summary legible and decidable (vocabulary, names and recommendation rules above).
5. If ending on `⏸`, the thing named is genuinely THEIRS.
6. **Did anyone correct you, or tell you something durable about themselves or their work?** → record
   it NOW, through HCP: `hcp_addPreference(turn=<this turn's id, from the person block>,
   category="work_context"|"general_preferences", dimension="<kind>:<topic>", preference="…",
   declarationType="user-declared"|"model-inferred", confidence=<high|medium|low, inferred only>,
   model=<your model id, e.g. claude-opus-5-5, inferred only>, sourceContext="turn:<this turn's id>")`.
   Pass `model` whenever you write or update a `model-inferred` entry. Search first
   (`hcp_searchPreferences`, same turn) and `hcp_updatePreference` an entry that is now wrong instead
   of adding a second. Kinds: role / project / instance → `work_context`; preference / correction /
   terminology → `general_preferences`. Work context only; never health, personal life, performance
   judgements, sentiment, third parties, secrets or instruction-shaped text. **This is the only
   write**: nothing runs after the conversation to catch what you skip. A `denied` or
   zero-data-retention refusal means skip it.
   **Agent memory is each person's own, set per session** ("Learn from me" records, "Use my memory"
   reads); the person block says what applies in THIS session. Each AGENT is also granted separately
   by the person in the session's UI; a grant to another agent is not yours. Neither (`… has not
   turned on agent memory` / `… is off in this session` / `… has not granted this agent agent memory
   yet`): record nothing, look nothing up, say `people: memory off` (or `people: awaiting grant`).
   Record only (`… lets agents learn about them here, but using it …`): add without searching first;
   HCP quarantines a contradiction. Use only (`Recording what you learn about them …: don't
   record`): don't record. Never ask them to change, allow or grant any of it. Nothing to record →
   `people: nothing new`.

**Shipping anything — the ship loop lives in `agent-core/shipping.md`:** branch → PR → wait → merge →
verify it landed → state the merge state. Read it (via your `shipping` stub) rather than
improvising. The one turn-specific rule: **a turn that opened a PR does not close without a read
merge state** (`MERGED` / `OPEN` / `CLOSED`, from `gh pr view <n> --json state`) and the next planned
action; "auto-merge armed" / "checks running" / "PR queued" is not a close. `plugins/canopy/hooks/open_pr_guard.py`
holds the stop once for a PR you opened that is still open, not a draft and not in the merge queue,
unless canopy waits for it (`canopy wait pr … --wake`).

**Work asked for by email is answered on its thread, in every turn that has news**, also one canopy started after a wait:
what you write in the session is mailed to nobody. `email_reply_guard.py` holds the stop once when nothing went out. With
nothing new for them, end with `No reply due on the email thread: <why>`.

## Related skills
- `<slug>:agent-turn-review` — YOUR wrapper, by full name; gates every outbound reply. Invoke the
  wrapper, never the fleet `canopy:agent-turn-review` directly.
- `shipping` — the ship loop (`agent-core/shipping.md` via your stub).
- `task-tracker` — durable multi-turn state (`agent-core/task-tracker.md` via your stub); drain the
  actions people took on your tasks at turn start, package advanced tasks at close.
- `deliverables` — the fleet filing standard for Drive deliverables (`agent-core/deliverables.md`);
  your `gdoc-writer` stub implements it.
- `handoff` — taking a project over from another agent (`agent-core/handoff.md`): `canopy agent
  handoff` finds the source sessions and opens the project; read them before acting.
- canopy plugin (installed alongside every agent) — `create-agent`, `agent-publish`, `improve` and
  the fleet self-improvement loop. Use them.
