---
name: recipe-capture
description: Turn a piece of work someone did once with AI (a list, a report, a tracker) into a recipe on canopy — a one-shot prompt anyone can re-run, the request a person would send for it, a reference to score re-runs against, and the evidence it was captured from. Reconstructs how the original was made from its sessions and the artifact's revision history, then creates the canopy Recipe and its version 1. Use for "make this repeatable", "how did they build X", "capture this as a recipe". Pair with recipe-iterate to improve it.
---

# Recipe capture

A **recipe** is a piece of work made repeatable: one prompt that, given its inputs, reproduces the
work in one shot, plus what it takes to tell a good run from a bad one. Capture is step one: find
out how the original was actually made (not how it looks), and write that down so a run can beat it.

The recipe's home is **canopy-web's Recipe record**: the recipe, its versions and its runs live
there, and the recipe's page on canopy (`/w/<ws>/recipes/<slug>`) is what people read. The repo
that owns the work holds the prompt as a skill; there is no second log in the repo.

The canonical case: a colleague's agent swarm built an 875-row outreach tracker in a morning; the
recipe reproduced it for new countries the same day and scored itself against the original.

## Inputs

- The **artifact** (a Sheet, Doc, folder, repo path) and who made it.
- Where it was made, if known: the canopy sessions, the agent, the Slack thread.
- A slug for the recipe (kebab-case, what it makes: `rfi-outreach-list`), the canopy workspace it
  belongs in, and the agent that will run it.

## 1. Gather the evidence — read, never guess

Read every source you can reach, and say which you could not.

- **Sessions.** `search_sessions` (q = the artifact name, the topic, the agent) in the workspace;
  `agents_list_turns` for the agent that made it. A turn with `content_hidden: true` or a session you
  get 404/403 on is **private**: never route around it. If the person who started your turn owns it,
  `canopy:act-as-you` (read scope, one session). If someone else owns it, ask them to share it
  (`add_my_session_reviewer` on their side, or a canopy session share) and carry on from the artifact.
- **The artifact's own history** — it is often the best record of the iterations:
  - Google Sheets/Docs: Drive `revisions.list` (fields `*`) gives each saved version with who and
    when, and `exportLinks` per revision (xlsx/csv). Download every revision and diff them: rows
    added, removed (a "Removed" tab is a correction), columns added (a later enrichment pass).
  - Repos: `git log -p` on the path.
- **The conversation around it**: the Slack thread or email where it was shared, what people said it
  was for, what they asked to change.
- **The first request.** When the original session is readable, copy the person's real first message:
  it becomes the version's `request_template`.

## 2. Reconstruct the timeline

Write the passes in order, each with who/what did it and what changed, e.g.:

1. 08:49 — first import (agent swarm, one agent per country): 875 rows, 4 tabs, 34% with email.
2. 09:01 — second agent: email lookup on one tab, provenance column added.
3. 11:46 — the person: 25 rows moved to "Removed" (no web presence).
4. 12:36 — second agent: email lookup on all tabs → 66% with email.

Then read each **correction** as a rule the original prompt was missing ("rows with no web presence
are removed" → *every row needs a source page that names it*). Those rules are the most valuable
thing capture produces: they are what the person knew and the first prompt did not.

## 3. Write the prompt as a skill

In the repo that owns the work (an agent's plugin, a project repo), `skills/<slug>/SKILL.md` holds
the **one-shot prompt**: inputs as `{{name}}` placeholders (the Recipe API renders that form),
what to make, rules (including every rule from the corrections), output format, and what to report
back for the next iteration ("the three searches that paid off most", "what blocked you").

## 4. Create the recipe on canopy

Two canopy-web tools (`mcp__plugin_canopy_canopy-web__<name>`; `workspace` names the tenant). Read
the bodies' fields from the tool schemas before calling.

**`recipes_create`** — the recipe:

- `slug`, `title`, `purpose` (one plain line a person would understand: "Build a list of who to
  contact so more local organisations apply to an open call, per country").
- `access_scope`: `workspace` by default (every member of the workspace reads it). `project` with
  `project` (a handle or `<ws>/<handle>`) when only a project's people should see it; `agent` with
  `agent` when only that agent's access list should.
- `agent`: the agent that runs it (a run with no agent named goes there). `skill`: the skill that
  holds the prompt (`ace:rfi-outreach-list`).
- `reference`: what a run is scored against, never ground truth. Who made it, its size, and a
  `note` saying how far it can be trusted (`recipe-eval` checks this: run the verifier on it too).
  Leave out a link that its owner has not shared.
- `metrics`: the keys `recipe-eval` reports, each with its question (`recall_vs_reference`,
  `grounded_rate`, `email_provenance_rate`, `universe_estimate`, …).
- `made_from`: the capture evidence: the artifact, its revisions (time, who, what changed), the
  sessions read (and with whose approval), what was not on canopy, and the rules lifted from
  corrections.

**`recipes_version_add`** (`slug`) — version 1:

- `prompt`: the engineered one-shot prompt, as in the skill.
- `request_template`: the plain-language message a person would actually send for it, with the
  same placeholders ("Find organisations and people we should contact in {{country}} to get more
  applications to the call… Give me a sheet with emails where you can find them."). When the
  original session is readable, its real first message.
- `changes`: "First capture" and what the capture added (the rules from the corrections).

`recipes_create` also takes `first_version` with the same three fields; use it when you have the
prompt ready at creation. Versions are append-only: a change is always a new version.

## 5. Report

What the original was, how it was made (the timeline), which sessions you could and could not
read, the rules you lifted from corrections, the skill's path and the recipe's page on canopy. Then
hand to `recipe-iterate`.

## Rules

- Private sessions stay private: act-as-you or ask. Never read a hidden transcript any other way.
- The reference is **an** answer, not **the** answer. Say so in `reference.note`; `recipe-eval`
  estimates how much of the universe it covers.
- Capture what was done, not what you would have done; improvements belong to `recipe-iterate`.
- A repo that already keeps `.canopy/recipes/<slug>.yaml` keeps it only as a history mirror; new
  versions and runs go to canopy.
