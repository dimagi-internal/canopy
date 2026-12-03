---
name: recipe-capture
description: Turn a piece of work someone did once with AI (a list, a report, a tracker) into a recipe — a one-shot prompt anyone can re-run, a reference to score re-runs against, and an iteration log. Reconstructs how the original was made from its sessions and the artifact's revision history. Use for "make this repeatable", "how did they build X", "capture this as a recipe". Pair with recipe-iterate to improve it.
---

# Recipe capture

A **recipe** is a piece of work made repeatable: one prompt that, given its inputs, reproduces the
work in one shot, plus what it takes to tell a good run from a bad one. Capture is step one: find
out how the original was actually made (not how it looks), and write that down so a run can beat it.

The canonical case: a colleague's agent swarm built a 850-row outreach tracker in a morning; the
recipe reproduced it for new countries the same day and scored itself against the original.

## Inputs

- The **artifact** (a Sheet, Doc, folder, repo path) and who made it.
- Where it was made, if known: the canopy sessions, the agent, the Slack thread.
- A slug for the recipe (kebab-case, what it makes: `rfi-outreach-list`).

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

## 2. Reconstruct the timeline

Write the passes in order, each with who/what did it and what changed, e.g.:

1. 08:49 — first import (agent swarm, one agent per country): 875 rows, 4 tabs, 34% with email.
2. 09:01 — second agent: email lookup on one tab, provenance column added.
3. 11:46 — the person: 25 rows moved to "Removed" (no web presence).
4. 12:36 — second agent: email lookup on all tabs → 66% with email.

Then read each **correction** as a rule the original prompt was missing ("rows with no web presence
are removed" → *every row needs a source page that names it*). Those rules are the most valuable
thing capture produces: they are what the person knew and the first prompt did not.

## 3. Write the recipe

In the repo that owns the work (an agent's plugin, a project repo):

- `skills/<slug>/SKILL.md` — the **one-shot prompt** as a skill: inputs (placeholders), what to make,
  rules (including every rule from the corrections), output format, and what to report back for the
  next iteration ("the three searches that paid off most", "what blocked you").
- `.canopy/recipes/<slug>.yaml`:

```yaml
slug: rfi-outreach-list
skill: ace:rfi-outreach-list          # the prompt
made_from:                            # the capture evidence
  artifact: <url>
  sessions: [<id or "private: asked <person> on <date>">]
  timeline: <doc url or inline list>
reference:                            # what a run is scored against (recipe-eval)
  path: <url or local export>
  note: "AI-made itself; not ground truth"
unit: country                         # one run = one unit; split units across turns (recipe-iterate)
metrics: [recall_vs_reference, grounded_rate, email_provenance_rate, rows_per_group]
versions:                             # appended by recipe-iterate
  - v: 1
    date: 2026-12-03
    change: "first capture"
    scores: {}
```

## 4. Report

What the original was, how it was made (the timeline), which sessions you could and could not read,
the rules you lifted from corrections, and the recipe's paths. Then hand to `recipe-iterate`.

## Rules

- Private sessions stay private: act-as-you or ask. Never read a hidden transcript any other way.
- The reference is **an** answer, not **the** answer. Say so in the yaml; `recipe-eval` estimates how
  much of the universe it covers.
- Capture what was done, not what you would have done; improvements belong to `recipe-iterate`.
