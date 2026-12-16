---
name: review-find-sessions
description: >
  Find sessions for a ONE-OFF review through canopy-web (never local disk): the walk, classifying
  rows from structured fields, sampling. A recurring review is a brain learner instead (the brain
  picks due sessions; no cursor). Use when an asked, step-up, dry-run or coaching review needs a list,
  after `canopy:review-who-may-read`.
---

# Find the sessions — canopy-web only

Part of canopy's `canopy:review-*` set. Run `canopy:review-who-may-read` first.

## Prefer the brain

**A recurring review is a learner, not a sweep.** Canopy Brain decides which sessions are due,
server-side: consent and eligibility, the target's recency window, a session due again when it grew,
best-first triage, and what each learner already read. A learning run (`/canopy:brain-learn`) reads
only what `brain_read` serves and keeps no list or cursor of its own; nothing below applies to it. For
a new recurring need, add a target or a lens (canopy-web `docs/architecture/brain.md` § "Adding a
learner"), never a new sweep.

Use the walk below only for a one-off read the brain does not serve: a step-up read of the asker's
own sessions, an asked question about a window or an agent, a dry run, or a coaching grant.

## The walk

Never local disk: `~/.claude/projects` holds only what ran on one machine. MCP `search_sessions`
(`list_my_sessions` for a person's own view; a coach lists a person's sessions with
`canopy coach list --person <email>`, which also returns the direct sessions they ticked into
coaching as `kind: direct` rows). Pin a workspace: an agent in more than one organisation is
refused an unpinned list (422 `workspace-required`); a parent workspace's pin also covers the
workspaces under it.
- Window: `since` and a frozen `until` = the moment the walk started. Page with `next_cursor` until
  null; `limit` ≤ 500.
- Narrow with `repo`, `q`, `pr`, `branch`, `source`, `origin_key`. `canopy_sessions_list_sessions`
  adds `runner`, `of_user` (needs their grant) and `slack_channel`.
- Say how many you got and the window. An empty list is a finding about access, not proof of a quiet
  week: name the path that returned it.

## Classify each row with the structured fields (not name patterns)

| `turn_origin` | `agent_slug` | It is |
|---|---|---|
| `canopy_scheduler` | set | a scheduled agent turn |
| `email`, `api` | set | an event turn: an inbound email, a dispatch, another agent's brief |
| `canopy_web_chat` | set | a person chatting with the agent in canopy-web |
| empty, opening is a slash command or "You were just brought into an existing Slack thread" | set | an agent turn whose origin was not recorded |
| empty, free-text opening | set | a person's hands-on session in the agent's project |
| empty | null | a person's session in some other repo |

Also keep: `runner_name`, `runner_location`, `turn_mode`, `started_by_you`/`started_by_name`,
`parent_turn_id`/`parent_session_id`, `waiting_on_you`, `close_error`, `status`, `title`, `opening`.
Rows with no runner and no turn are the inbound-mail record, not a session to read.

## Pick what to read (cost control)

Group by agent and person. Sample by signal, not recency alone: `close_error`, long runs, retries,
`waiting_on_you`, a `parent_turn_id`, a fast failed turn, a person's own words. Name what you skipped.
One reader per session (`canopy:review-read-session`).

## No cursor

A one-off read keeps no seen-cursor: if you find yourself wanting one, the need is recurring and
belongs to a learner. (A coach's ledger of who was told what, `canopy coach ledger`, is a record of
notes, not a read cursor.)
