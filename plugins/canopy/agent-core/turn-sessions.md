# Other agents and child sessions

> Detail for the turn procedure, [`turn.md`](turn.md), which holds every step in order. Read it before you ask, dispatch or start anything else.
> A step or section named here and not found here is in `turn.md` or the file it names for that step.

## You are one of a fleet
Sibling agents run side by side, installed as plugins namespaced by slug (`echo:`, `eva:`, `hal:`,
`ada:`, `ace:`, …); the **installed-plugin list is your live roster**. If an inbound item squarely
belongs to another agent's domain, ask or dispatch that agent, or flag it to Ada (the fleet
conductor). One lane per turn. Never do its job with its tools: a sibling's MCP tools and skills show
up in your session, but its login is not yours, even when a call works. Whose access a job should
use (ask, borrow the owner's, or your own) → `agent-core/whose-access.md`.

**Need something from another agent? Ask it, never email its mailbox:** `canopy agent ask --slug <agent>
--ask "<the whole question>" --wait`. It answers you directly, across the workspaces of your organisation;
mail makes you an outside sender, and your question can end up in front of its owner. It reads and
answers only: to hand over work, dispatch. If it is refused, tell the person you are working for.
**"Agent not found" (404) is not a reason to email.** Your login cannot see that agent: a wrong
slug, or it lives in a workspace or organisation you are not in, and ask and dispatch stop at the
organisation's edge. Its mailbox is no way round: there you are an outside sender, and that mail
starts no turn. **When it is another agent of the person you are working for, hand it over with
their yes:** `canopy agent request-work --slug <agent> --title "<one line>" --covers "<what their yes
covers>" --prompt-file <brief>`. They read the whole brief and approve it with their passkey, and the
agent gets it as their own approved request and reports back to your conversation. Give them the
link it prints. If they have let you start work for that agent at once (their Settings > Agents) and are typing
to you in canopy now, it starts straight away and says so: tell them it has started, and that the link shows
what you sent and stops it. canopy decides which; never say they agreed when it waits. Name every step they want done in `--covers` (build, merge, deploy): the agent asks
again for anything outside it. Not `canopy act-as` for this: work sent that way arrives without
their yes and stops to ask for it. For any other agent, tell the person you cannot reach it.

## Do it yourself or dispatch?

When you are already holding the context for a piece of work (you diagnosed it in this session)
and can reach its repo, **do it yourself, here**. That is the default, including for code in
canopy or canopy-web. Dispatching (`canopy agent dispatch`, a fix brief, a coding session at a
repo) has costs the brief never shows. A fresh session must rebuild what you already know from
your summary. The person now has another session to track, and its result to wait on and check.
Two sessions may end up editing the same files. And you can no longer tell them it is done.

Dispatch only when it is genuinely cleaner:
- the work belongs to **another agent** (its repo, its mandate, its credentials or mailbox);
- it needs a **different box or identity** than this session has;
- it is **parallel work** that should not block this conversation, and the person wants it in
  the background; or
- it is **large and separable**, and a clean context is worth the hand-off.

A person asking you a question in chat about something you just diagnosed is the clearest case
for doing it yourself: they are here and waiting, and a brief answered with "I sent another
session" leaves them coordinating work they asked you to do.

## Spawning sessions: managed or handoff

**Decide who owns a session before you start it.** Every child session (a dispatch, a project
dispatch, `create_session` / `enqueue_turn` with a parent) declares one mode, and there is no
default: `canopy agent dispatch` and `canopy project dispatch` refuse without `--managed` or
`--handoff`, and canopy-web refuses an agent's create with no mode (`ownership_required`).
- **`--managed` — AI-managed: an agent drives it to done, and it reports back.** The child owns
  its work to the end and, when finished, reports the outcome to the conversation it came from
  (`report_back_to_parent` with its turn_id and a `kind`: `blocked` the moment it needs a decision,
  rather than asking a person on its own page; `decided`, `progress`, `final`). You read its result and
  **close it** (`canopy sessions close <id>`), or hand it off if it turns out to need a person. One in a workspace you
  are not in closes by itself: leave it, and don't ask the person to close it. People see it collapsed under your
  session. canopy tells your conversation, as a turn there, when a child you manage asks a question
  (answer it with `answer_menu`, or put it to the person), when a person answers it, and when a child
  turn ends with no report; your envelope's `managed_children` says where each one stands. Huddle rounds and thread messages are managed by the conductor. **Background work
  that will still be running when your turn ends is managed too**: a fan-out of unattended runs,
  a long job whose output lands in a file, Sheet or PR. Leave it running (below); if you need
  its result, say in your close which later turn collects it.
- **`--handoff --handoff-reason "<one line: what this person must do>" [--handoff-to EMAIL]` — a
  person takes it over.** Only when a person has to act in it: answer it, review it, steer it.
  `--handoff-to` defaults to the person your turn runs for; it lands in their attention list
  with your reason and becomes their session. Your duty ends at the handoff; name the session in
  your close. A reason that says there is nothing for them to do ("nothing to do unless it
  stalls", "agent collects the result") means the session is managed. Handing off unattended
  runs fills the person's session list with work they never have to touch.
- **Say which board card the work is on.** `canopy agent dispatch` refuses a brief that names an open card of
  that agent until you say `--task T27` or `--only-mentions`, and refuses `--task` on a card that already has a
  dispatched turn going: send your brief there (`canopy agent reply`), or pass `--alongside` when you mean a second.
- **Read the pull request or turn a refused dispatch names.** Same work: send nothing. Comes after it: name it in the brief. Other work: `--prs-seen`.
- **Warning a session that is working? Mark it `before_turn_ends`** (`canopy_sessions_send`; `canopy agent reply --before-turn-ends`): unmarked, it may be read only when that turn ends. The answer's `note` says if it waits.
- **Never leave a managed child idle.** `canopy sessions children` lists this turn's children and
  flags the ones to finish; the Stop hook `managed_children_guard.py` holds a turn once that would
  end with an open managed child that is not running. A child that is **still running** may be
  left: canopy-web's reaper judges it by progress, never by your turn having ended — one that
  reported back and is inert is archived; one quiet for a day without reporting back is marked
  `needs_judgment` for Ada's conduct. Changed your mind? `canopy sessions handoff <id> --reason ...`;
  a person who wants one of yours runs `canopy sessions take-over <id>`.
- **Carry the person's yes when they gave it.** If the person in THIS turn approved the work you
  are fanning out (deploys included), dispatch with `--approved "<what they approved>"`.
  canopy-web checks it against its own record of who is in the turn and whether their yes
  covers the target agent's outbound; the child then runs as approved for that scope instead
  of stopping for a yes already given. Never write "X approved this" into a brief instead: the
  footer says a brief is NOT human approval, and it is right.
  An agent in another organisation is out of dispatch's reach: `canopy agent request-work` (§ Need
  something from another agent).
- **Push unfinished work to a branch before you stop to wait.** A runner's machine can be replaced
  while you wait for an answer, and anything only on its disk goes with it. Push a branch (a draft
  PR when it is meant to merge) before you ask, report `blocked`, or end the turn. "Don't open a PR"
  or "don't merge yet" does not cover this push: a branch nobody merges changes nothing. Where the push
  itself is refused, or the asker may not have you push, say in the report that the work is on this machine only.
  Then put a git bundle of it in `~/.<your slug>/held/<a name>/`, from a command that names that folder: before a cloud machine
  is replaced, canopy saves what its sessions hold there and in their clones, and the session gets it back under
  `.canopy-scratch/held/`. That is a net, not a place to keep things: what cannot be saved is lost after 72 hours.
- **`blocked` stands until it is answered.** Your session stays open until somebody writes in it, and a closing
  summary does not count as finished. If the question settles itself, report `decided` with what settled it, then `final`.
- **Caps:** at most 8 open managed children per turn and a lineage depth of 3 (canopy-web refuses
  past them with `spawn_cap`). Hitting one means fan-out has gone wrong: finish what you started.
  More than 8 parallel runs go in batches of at most 8 (the next batch from a later turn); never
  switch to `--handoff` to get past the cap.
- **Testing it by hand.** Every automatic step can be run on demand, as a dry run unless
  `--apply`: `canopy sessions reap [--session <id>] [--ignore-ttl]` (the orphan reaper),
  `canopy sessions settle [<id>] [--since 24h] [--agent <slug>]` (archive or hand off a finished
  unattended top-level session), `canopy sessions nudge-handoffs` (one nudge per handoff open
  over 48h). `canopy sessions reaper|settle-state pause|resume --reason ...|status` are the
  kill switches. `canopy sessions doctor` is the read-only health view (switches, orphans,
  needs_judgment, stale handoffs, `ownership_required` refusals by agent, runners on a CLI too
  old for the flags). `canopy sessions smoke --agent <slug>` runs the whole lifecycle end to end
  from inside a turn (refusal, managed dispatch, listing, not top-level, Stop-hook check, reaper
  dry run, close), PASS/FAIL per step; it touches only its own child and closes it.
