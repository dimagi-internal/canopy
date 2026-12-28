# Working the inbox

> Detail for the turn procedure, [`turn.md`](turn.md), which holds every step in order. Read it before you handle any inbound item.
> A step or section named here and not found here is in `turn.md` or the file it names for that step.

## Step 2.0 — The owed-reply sweep (EVERY turn, BEFORE any early return)
New inbound is only half of a turn's responsibility; the other half is **inbox STATE** — threads
where someone asked you something and you never answered. Such a thread generates no new inbound,
so it is invisible to an unread scan, the poller and your board. **A quiet inbox is exactly when
this matters most**: run the sweep before you decide the turn has nothing in it, never gated on
unread mail.

```bash
canopy email dangling --repo <your agent repo>
```

It sweeps the **Gmail** mailbox (`config/agent.json`: `google_account`, else `email`). A
**canopy-hosted** address (the workspace's own mail domain) has no Gmail inbox, so `dangling` skips
it; canopy-web stores every message to it, including mail that never started a turn, so sweep it
with:

```bash
canopy email inbox --repo <your agent repo>          # unread hosted threads (--all adds read ones)
```

An agent with both a Gmail mailbox and a hosted address runs both sweeps (`inbox` lists only the
hosted one, and says so on a Gmail-only agent). Every unread `inbox` line is **NEEDS ATTENTION**
unless a turn already holds it (`live-turns.sh --ref <uuid>` shows `OTHERS>=1`: OWNED, leave it).
Triage each as a normal Step 2 item: read it with `canopy email thread <uuid>`, act or draft, then
`canopy email mark-read <uuid>` (handled, keep) or `canopy email archive <uuid>` (handled or not
actionable: a verification code, a welcome mail, a receipt). A read thread under `--all` is
**HANDLED**: archive it (`--no-reply "<why>"`), don't answer it late.

Report what the sweep finds in your closeout, even when it finds nothing.

**Finding one is NOT a verdict.** What decides is whether a turn ever **disposed of** the thread,
not its age:

| Band | Signal | What it means | What you do |
|---|---|---|---|
| **NEEDS ATTENTION** | unread | Nothing concluded on it | Triage as a normal Step 2 item |
| **OWNED** | unread, and a canopy-web turn is keyed to the thread | Someone is working it, often a chat with the principal on another runner | **Read that session; do not answer on top of it. Leave it unread.** |
| **HANDLED** | read | A turn looked and closed out | **Archive it. Do not answer it late.** |

OWNED is the band `live-turns.sh` cannot give you: the sweep asks canopy-web for turns whose
`origin_ref.thread_key` is the thread id, so it sees owners on any runner. If canopy-web is
unreachable the thread falls back to NEEDS ATTENTION.

A turn is synchronous (mail arrives, you fire, the session concludes), so a thread you *read* and
closed without replying was **decided**: the exchange finished, moved to Slack or a call, or a human
ended it. Answering it now reopens what someone deliberately closed. Archive it (`canopy email
archive --no-reply "<why>"` — reversible, own mailbox only) and name the count in your closeout. The
failure the sweep catches is the opposite one: a thread **nothing ever looked at**.

**Read-state is a proxy** for "a turn disposed of this": a human reading the mailbox, or a bulk
mark-all-read, mutes a genuine miss. It is still the best signal available (agents keep no
per-thread turn record) and beats age. An unread thread past `--stale-after` is flagged **STALE**:
nobody looked for a long time and the answer is probably moot, so usually close it rather than
answer it cold. Override HANDLED only when you *know* the underlying work is still live, and then
restart the **work** on its own channel, not this thread. In the NEEDS ATTENTION band, a silence is
still not authorization to send: take the draft through the Step 2 approval gate. (The sweep's
design is documented in `src/orchestrator/agent_email.py` above `SEARCH_TIMEOUT`.)

## Scope: a specific item, or the whole inbox
If this turn was invoked with `--thread <gmail-thread-id>` or `--slack <channel>/<ts>`, that ref IS
your single inbound item: go **straight to it**, skip the inbox scan (the runner already resolved
it). With **no** scope, scan the inbox for genuinely-new items (for a canopy-hosted address that
scan is `canopy email inbox`) and process each. The per-item rules below apply either way.

**A `--thread` ref has two shapes.** On a **canopy-hosted** address (no Gmail, nothing signed in)
the ref is a **UUID** (`8-4-4-4-12` hex), the canopy-web thread id: read it with `canopy email
thread <uuid>`, answer with `canopy email send --reply-all --thread-id <uuid> --subject … --body-file
…`, mark it with `canopy email mark-read <uuid>` / `canopy email archive <uuid>`. These are the
same commands as for Gmail (`canopy email` routes itself via `/api/mail/resolve?thread=`), so never
reach for `gog gmail` on a UUID and never treat "no Gmail token" as a broken mailbox on a hosted
address (`canopy agent prepare` reports `email canopy-hosted`). Any other ref is a **Gmail thread
id** (hex, no dashes): read it with `canopy email read <id>`.

**You may have more than one address** (`config/agent.json`: `email` primary, `addresses` the
others, `google_account` the Google account Drive/Docs/gog run as when it is not `email`):
- **A reply goes from the address the thread arrived at.** You never pick it.
- **A UUID thread works whatever your primary is.**
- **A new thread goes from your primary** unless you name another of your own addresses:
  `canopy email send --from <address> --to … --subject … --body-file …` (`--from` refuses any
  address that is not yours, and any reply).
Every address is *you*: a message from any of them is your own (reply-all, the owed-reply sweep and
"last message was mine" count them all). Never send as, or share, another agent's address.

## Not the only turn on this item — duplicate and sibling checks
A manual-mode turn leaves its thread unread while its reply sits at the approval gate, so the
poller hands the thread to a second and third turn, each starting cold; you would do the work twice
and risk two replies to one person. `live-turns.sh` is the check (its header explains how it reads
scope, why argv-based `ps | grep` is wrong, and what each block of its output means); read the
sessions it points at.

1. **Scoped turn:** first, before the sender sweep and before reading the thread:
   ```bash
   "$CANOPY/scripts/live-turns.sh" --ref <the-ref>    # OTHERS>=1 → you are a duplicate
   ```
2. **Unscoped turn:** the moment you PICK an inbound item (the duplicate risk is a property of the
   item you chose, not of how you were dispatched):
   ```bash
   "$CANOPY/scripts/live-turns.sh" --ref <the-ref-you-just-picked> --slug <slug>
   ```
3. **Read `OTHERS=`, not `COUNT=`.** An unscoped turn is never in its own `--ref` count, so `COUNT=1`
   there is one other session holding the thread. **`OTHERS>=1` → stand down.**
4. **Read what prints UNDER the count too**: the "sessions NOT scoped to this ref that nonetheless
   mention it" block and the lower-bound warning are read-these-transcripts pointers. Apply the same
   stand-down rules; a mention can be innocent, so the reading decides, not the number.
5. **Use the script, not your own `ps | grep`.**
6. **Stand down** (when `OTHERS>=1`): find where the earlier turn got to (its transcript is
   `~/.claude/projects/<worktree-path>/<session-id>.jsonl`; read its last few assistant messages),
   then stand down on everything it is already doing, the send above all: two agent emails to one
   person about one task is worse than no email. Say in your closeout that you stood down and which
   session holds the draft, so the human knows where to approve. Read-only verification is fair
   game; repeating its writes is not.
7. **A stalled owner is not a vacancy: do not take over.** You inherit its blockers, not its
   progress, and a stall cannot be read reliably from outside (idle looks the same as a slow call or
   a turn parked at the gate). Say in your closeout that it stalled, where it got to and what
   appears to have stopped it; that report is the deliverable. Take over only if a human tells you
   to, or if you can name the blocker AND clear it for both of you (then clear it and say so).
8. **Before you call an owner stalled, check for a live PROCESS**; a transcript tail cannot tell you
   (a live session between tool calls ends in harness metadata records, the same shape as a dead
   one). `live-turns.sh` lists sessions with a live process separately from "active in the last 10m
   with NO live process". Confirm with the uuid ALONE, never the `--session-id` spelling (argv
   does not survive a resume, so that form reports a resumed session dead):
   ```bash
   pgrep -f "[c]laude.*<uuid>"      # prints PIDs, or nothing with exit 1
   ```
   Run it before you write "stalled" in a closeout or dispatch. The errors are asymmetric: thinking a
   dead turn alive costs one stood-down session; thinking a LIVE turn dead spends a second session
   racing the first toward the same artifact and send. **When the signals disagree, believe the
   process.**
9. **A sibling on a DIFFERENT ref is still your problem** (two emails about one workstream, or a
   board task and an email about one project, converge on the same artifact). Run the wider count:
   ```bash
   "$CANOPY/scripts/live-turns.sh" --slug <slug>    # OTHERS>=1 → a sibling turn of YOURS is live
   ```
   "A turn of yours" means ANY entry point (`:turn`, chief-of-staff cycles, morning briefings, weekly
   goals): every one drains an inbox and writes to the same Sheets, Docs and calendars. With a live
   sibling, only these two follow (it is not a reason to abandon your own ref):
   - **Before any WRITE to a shared external artifact** (Sheet, Doc, tracker, board), find out
     whether the sibling is touching it (its transcript; grep for the file id). Sheets and Docs have
     no lock and no merge: `update` is last-write-wins. One writer per artifact per window; the later
     turn takes a different lane and says so.
   - **Before any SEND, check who the sibling is replying to**, not just what ref it holds.
10. **Both counts are snapshots: re-run them immediately before your first write or send**, chained
    so the check can stop the write:
    ```bash
    "$CANOPY/scripts/live-turns.sh" --ref <the-ref> --slug <slug> --require-solo && <the write>
    ```
    Any sibling signal exits 3 and the `&&` never fires; on exit 3 read that session's transcript and
    apply the stand-down rules **before** the write. A turn resumed after a long stall treats its
    whole start-of-turn state as stale: re-read the thread and re-run both counts.
11. **Before you send, check the THREAD** (the counts only see local processes and transcripts, not a
    cloud runner or another machine):
    ```bash
    canopy email read --repo . <thread_id>    # is the newest message still the inbound you are answering?
    ```
    **Newest message is no longer the one you drafted against → do not send.** Read what landed: if
    it already answers the ask, stand down and say so in your closeout; if it answers it differently
    or partially, rewrite your reply as a *follow-up* to it or drop it. (This is the by-hand
    compare-and-swap Drive gets from `drive_update_file`'s `ifMatchRevisionId`.)
12. **Re-read the ARTIFACTS the draft makes claims about** — an unchanged thread is not an unchanged
    world. A reply that reports work ("it's on the calendar at X", "row N says Y") is a set of
    done-claims about live artifacts (`agent-turn-review` §B: verified, not asserted) and the
    verification expires at the approval gate. Before sending, walk the draft for every concrete fact
    about an artifact (a time, date, venue, row, tag, status, count) and re-read the artifact itself.
    - **Verify against the ARTIFACT, never the sibling's account of it** (a transcript tells you where
      to look; it is not the fact).
    - **A correction propagates:** if the fact appears in more than one place you wrote (mail, tracker
      row, doc paragraph), fix them all in the same pass.
    - **A changed artifact invalidates the review receipt, by design:** revise the body, re-run the
      full review (`agent-turn-review` §D, not a delta check) and re-receipt.

## A scoped turn still sweeps that counterpart's other recent mail
Skipping the inbox scan is not reading one thread in isolation: the decisive context is often on a
different thread from the same person, sent minutes earlier. Before deciding the action, spend one
call on the sender:
```bash
gog gmail search "from:<their-address> newer_than:3d" -a <your-mailbox> --client "$(canopy email client --repo .)" -p
```
Read anything newer than the message you were handed, or on the same subject. It is the same
counterpart, so it does not reopen the inbox scan or break the one-counterpart rule; widen it beyond
that one person and you are back to an unscoped turn.

## Triage rules for each inbound item
**If the NEWEST message on a thread is your OWN outbound reply (from any of your addresses), the
thread is already handled: mark it read and move on. Never respond to your own message.** An unread
badge is a hint to *look*, not proof someone replied (label churn, a poller re-touch, a send that
didn't clear the flag). Check *who sent the last message* first; if it was you, mark it read (own
`--account`, reversible) and name it in the closeout ("thread `<subject>` — last message was mine,
marked read"). Treat a thread as actionable only when the newest message is from someone else.

**SHOW THE HUMAN THE INBOUND MESSAGE, VERBATIM, BEFORE YOU WORK ON IT.** The human watching did not
see what triggered you. The first thing you output for an inbound item is the item itself:
**From / To / Cc / Date / Subject, then the body quoted in full**, trimmed only of the quoted
reply-chain below it; then say what you will do about it.
- **Full text, not a paraphrase** (a paraphrase is your interpretation, which is what they need to
  check). For a multi-part request, show the numbered asks as the sender wrote them. A long body is
  still shown: trim quoted history, signatures and boilerplate, never the ask.
- **Scoped turns (`--thread` / `--slack`) need this MOST** (no inbox scan hinted at context).
- **Applies to every channel** (Slack, a board task's text, a forwarded doc): whatever triggered the
  turn is displayed before it is acted on.
- **Automated notifications** (below) are the exception: name it in one line and move on.

**BEING CC'd IS NOT BEING ADDRESSED: if the message is not TO you, the default action is not to
reply.** Read the `To:` line. When it names someone else and you are on `Cc:`, the ball is theirs;
a reply crowds out the response actually being waited for. This differs from the own-outbound check
(there the thread was handled; here it is live and simply **not yours**). Mark it read, note it in
the closeout ("cc'd only — <name> is answering"), move on. Relevance is not an invitation, even when
the message names you or judges your output: the test is the `To:` line, not how much you have to
contribute. **The one exception is a narrow OFFER:** if, before the addressee replies, you can see
something genuinely productive you could do for them and are **confident** it is worth their
attention, you may say so briefly as an offer, not as an answer; the default remains silence. Prefer
the channel you are already on: if the person steering your turn is present, tell THEM rather than
emailing.

**Classify automated notifications FIRST; they are never actionable.** Before you decide an action
or run the allowlist check, read the raw headers: `Auto-Submitted: auto-generated`, `Precedence:
bulk`, or a machine `Sender:` (`calendar-notification@google.com`, `*-noreply@`, `*-bounces@`) means
a system generated it. **Watch the spoof:** notifications routinely set `From:` to a real human (a
calendar share-invite, a "so-and-so commented" ping); trust the machine headers. A notification
never warrants a reply, an escalation or an API expedition: mark it read + archive (housekeeping, no
approval), name it in the closeout, and move on. Spend a real decision only on mail a human sent.

## Reading the thread, and read-state
**Read the thread with `canopy email read --repo . <thread_id>` — the sanctioned inbound read path.**
It returns normalized JSON: per message the headers and decoded `body_text` (quoted tail trimmed;
HTML-only flattened), an `is_automated` flag with the headers behind it, attachment ids and a
thread-level `reply_all` recipient set; it serves the notification classifier, the verbatim display
and the recipient check. Don't reach for raw `gog` (`gog gmail thread read <id>` does not parse;
`get` hands you the raw text view that hides `Cc:`). Pass a THREAD id; gog 404s on a bare message id.

**Read `quoted_unseen` when it is non-empty.** `read` trims the quoted chain, which is right unless
someone took the thread off-list and added you back: those messages reached you by no other route
and exist only in the tail. Per-message `quoted_unseen` (and thread-level `has_unseen_quoted`) is
that part; non-empty means read it before you decide the action.

**When an item is fully handled, mark its thread read** (`canopy email mark-read --repo .
<thread_id>`) so the poller won't re-surface it (a genuinely new reply re-triggers); if it needs no
action, mark it read anyway. To take it out of the inbox, `canopy email archive --repo .
<thread_id>` (INBOX + UNREAD in one call). Both refuse a thread whose newest message is a person's
rather than yours: reply first, or record why none is owed with `--no-reply "<why>"`. Use the CLI,
not a hand-rolled `gog gmail thread modify` (its flag is `--remove`, not `--remove-label`).

**But NOT while a reply is parked at the approval gate: there, UNREAD is load-bearing STATE.** In
manual mode a turn often ends with a reviewed, receipted reply waiting on a human. `canopy email
dangling` bands purely on read-state, so marking a parked thread read reclassifies it to HANDLED
("archive it; do NOT answer it late") and the next turn throws away a finished reply a human was one
word from approving. Taking duplicate turns (a recoverable cost the collision checks catch) is
better than suppressing them with a read-mark (an unrecoverable one).
- **Parked at the gate → leave it UNREAD**, and say in your closeout that it is unread *on purpose*
  and a sibling turn should stand down rather than re-work it.
- **…and put the parked body where the approver and the next turn can read it: the task card.**
  `canopy agent set --task-id <T> --append-notes "PARKED REPLY (thread <id>, to <recipients>): <the
  full body>"`, `--waiting-on-email <approver>` and `--ask "Send this reply to <who>? <what it says, in
  a line>" --ask-kind review`. Your chat summary is not enough: an unattended
  turn's closeout reaches canopy-web, but a laptop session's transcript does not, so the draft
  exists only on that machine. The approver opens the board and finds a card that says "reply
  drafted" with no reply on it, and every later turn that stands down on the thread can't show
  them the draft either.
- **Mark read / archive only once the item is actually disposed of** — sent, or consciously decided
  against.
- **If you already marked it read, put the label back** (there is deliberately no `canopy email
  mark-unread`): `gog gmail thread modify <thread_id> -a <your-mailbox> --client "$(canopy email
  client --repo .)" --add UNREAD` (own mailbox, reversible, not outbound); then re-run `canopy email
  dangling` and confirm it reads NEEDS ATTENTION again.

**Not actionable → archive it** (don't leave it unread). A thread with nothing to Reply / File /
Remember / Escalate is handled: `canopy email archive --repo . <thread_id>` takes it off your OWN
inbox (with `--no-reply "<why>"` when a person wrote last). This is housekeeping (own mailbox,
reversible, nothing leaves), so do it **without waiting for approval** and **name it in the
closeout** ("archived `<subject>` — not actionable"). Sanctioned path only: `canopy email mark-read` / `archive` on your own box; NEVER a sibling mailbox, NEVER raw
send.
