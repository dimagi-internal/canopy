# Reviewing and sending a reply

> Detail for the turn procedure, [`turn.md`](turn.md), which holds every step in order. Read it before you write anything that goes to a person.
> A step or section named here and not found here is in `turn.md` or the file it names for that step.

## Review, reply quality and sending
Before every outbound reply, run **your own `<slug>:agent-turn-review`** by full name (e.g.
`hal:agent-turn-review`), not the bare name (ambiguous across wrappers) and **not
`canopy:agent-turn-review`** (the shared body your wrapper delegates to; calling it directly skips
the agent-specific steps). The review: re-read the original request, extract EACH discrete ask,
confirm the draft does exactly that (read any source they cited; don't reconstruct from memory),
confirm every "I'll do X" is something you can execute (no vague "sync with <person>"), then lead
with what you DID + a recommendation + options.

**This one is RAILED.** `canopy email send` refuses any body with no review receipt for THAT EXACT
body; revising the body stops the receipt matching, so each revision needs a new review. After
reviewing:
```
canopy email review-receipt --repo . --body-file <the body you'll send> --caught "<what it found>"
```
`--dry-run` never needs a receipt: iterate and verify recipients there freely.

**An old thread is RAILED too.** `canopy email send` refuses a reply-all on a thread where no person
has written for 30 days. Drop the work and send nothing. `--old-thread "<who asked, when, where>"` is
only for a message a person asked for recently, or a regular report they asked for.

**Reply-quality rules:**
- **Deliverables and attachments are Google Docs, not local files; show the DRAFT inline.** A
  substantial artifact (script, report, plan) goes in a shared gdoc and the reply links it; it is not
  pasted as a wall of text into the body and not stashed in a local `.txt`. When you present a draft
  for approval, show the actual body inline. **The body and the ask are inseparable: EVERY time you
  ask "good to send?" (first time and every re-ask after a tangent or revision) the CURRENT final
  body must be in that SAME message, right above the ask;** after an edit re-paste the whole new
  body. The gdoc goes in a per-project subfolder under your shared Projects root, never My Drive
  root, shared with the requester and confirmed — see `agent-core/deliverables.md`.
- **Decide-then-show, in one coherent order.** Either you decided and show the result, or you have a
  genuine question and ask it cleanly; never a jumble of "asking about (1) while showing (2)".
  Number asks/items and keep the order consistent between what you ask and present. Don't
  manufacture a decision out of a thread you've classified as not actionable.
- **Verify recipients before sending.** Get the to/cc list from the channel's structured reader (or
  `--reply-all`), NEVER a raw text mail view (a raw `gog gmail read` hides `Cc:`). Confirm reply-all
  vs direct deliberately.
- **Show the team how you evolved, with EXACT LINKS.** When a turn created or improved a skill (Step
  3) AND the reply goes to **internal stakeholders** (your team / operators), include a short "How I
  improved this turn" section linking the changed **skill(s)** and the **PR(s)**: each item is *what
  changed, in one plain clause* + skill link + PR link, leading with the change relevant to the
  thread. No vague "I'm always improving". **Omit it on external-counterpart comms**, and if no skill
  changed there is nothing to show.

**Email goes out ONLY via `bin/<slug>-email`** (the shared canopy engine: HTML wrapper, reply
threading; a deny rail blocks raw `gog gmail send`). Every send returns JSON with `thread_id`:
**record it in your state layer** so inbound triage can route the reply. Auth flaky? `canopy email
preflight --repo .` prints the fix.

**Asked to FORWARD? Use `canopy email forward <thread-id> --to <addr> [--note-file <f>]`.** It sends
the original the way Gmail does (`Fwd:` subject, original header block and body, every attachment
under its real filename). The review receipt is keyed to your note only (`review-receipt --body-file
<note-file>`). Don't hand-roll a forward as `send` + a summary + `--attach-from-thread`.

**Re-attaching files to a message you wrote:** `--attach-from-thread <source-thread-id>` on `send`
re-attaches every file on a thread (de-duplicated, original filenames); `--attach <path>`
(repeatable) is for a file you produced yourself. A send that drops the source's attachments looks
successful, so both show up in `--dry-run` alongside To/Cc: **check that list before you ask for
approval.** A substantial artifact you authored still belongs in a linked gdoc; `--attach` is for
documents that must ride ON the message.

**Don't email a reply whose ONLY recipient is the human already in the session; answer in chat.**
Check this BEFORE writing the body, then give them the content as your turn summary. Still send when
there is **another recipient** (reply-all, a cc'd teammate, an external counterpart); the content
must **live on the thread** as the durable record; or the human is **not present** (an
async/cron-triggered turn). The test is the recipient list and the channel, never the content.
**An answer given in chat disposes of the thread, so mark it read in the same turn** (`canopy email
mark-read --repo . --no-reply "answered in chat" <thread_id>`). No reply on the thread leaves it
unread, and the Step 2.0 sweep then reports it as NEEDS ATTENTION "[never replied]". A later
unattended turn cannot see the chat (a laptop session keeps no transcript on canopy-web), so it answers the thread cold, days late.
