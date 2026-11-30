---
name: review-route
description: >
  Route each qualified session-review finding to the one place it gets fixed: defect issue, design
  proposal, skill PR, typed approval request, answer, coaching habit, or ask-to-share. Part of
  canopy's session-review set; a coach routes only to the person (habit, ask-to-share) and files
  nothing. Use after `canopy:review-qualify`.
---

# Route each finding to the one place it gets fixed

Part of canopy's `canopy:review-*` set. A finding that goes nowhere is noise. **In a learning run**
the `brain_emit` finding is the record (its `type` is the kind below, `fix_belongs` the owner) and
canopy-web dedupes it by key; acting on it is `canopy:brain-learn` §5, which follows this table: run
the already-fixed check (`canopy:review-qualify` #1) first, since the run could not, and cite the
finding by title, never a quote. Decide the KIND and the OWNER per qualified finding, then use the one
sanctioned path. Prefer a shared fix to N local ones; a friction seen by more than one agent is
canopy's.

| Kind | Meaning | Goes to | Path |
|---|---|---|---|
| **defect** | something broke or misled | canopy-web or canopy | an issue in that repo (`canopy issue`, or the issue path your rails sanction) with the evidence and success measure; a small proven fix ships as a PR |
| **design** | the model or rule is wrong or surprising (permissions, roles, approval flow, defaults) | the owner of that area | a design proposal: the cases (ids), what people expected, what happens, the proposed model, who it changes. Not a patch. File as a board task (`create_tasks`) for the owner to decide |
| **skill** | one agent's skill, bin or persona | that agent's repo | a PR, or a brief via `canopy agent dispatch --slug <agent> --managed` |
| **provision** | a machine, runner, vault or account needs an admin act | the holder of that scope | a typed approval request (`file_approval`, kinds from `list_approval_kinds`), or your organisation's matching admin skill |
| **answer** | the person only needed an explanation, or it is known and fixed | the person | a reply with the page or fix (your support answer, or `canopy:coach-explain` for a concept); add or read the known-issues entry |
| **habit** | the person's own practice | that person only | a coaching note (`canopy:coach`), never an issue or board card |
| **ask-to-share** | a possible defect seen via a coaching or private read | the person | ask them to share the session, or to post it in your organisation's support channel (for example a canopy-support Slack channel); nothing else leaves the coaching channel |

Rules:
- One card per finding, linking every session that shows it; evidence as session ids and short
  quotes (never from a sensitive session or a coaching read).
- Check existing cards, issues and open brain findings before creating (`canopy:review-qualify` #1).
- Writes follow the turn mode and each agent's rails: an admin-side reviewer files with its
  sanctioned publisher; a coach files nothing at all from a coaching turn (its system findings go to
  `canopy:coach-friction` as anonymous patterns, and to its owner as text).
- Each item states a success measure ("no lower-tier request ends silent in manual mode") so the next
  review can check it.
- Also record the fixed ones: a symptom → proven cause → PR → fixed-in version → workaround entry for
  the known-issues knowledge base, so the next person who hits it gets an answer in one step. A brain
  finding whose fix shipped is marked `done` on the brain page; if it comes back, the brain says so.
