---
name: coach-explain
description: >
  Explanatory coaching: help a person build the right picture of how canopy and AI agents work.
  Needs no transcript. Use when someone asks "how does X work", "what is a runner / vault / turn
  mode", "why did that happen", or when their own words in this conversation show a mix-up (they
  think a plugin is the same as the agent, that dispatch remembers yesterday, that being in the
  workspace lets them in). For a how-do-I-click question, answer it as support.
---

# Coach explain — explanatory (no transcript needed)

Read `skills/coach/SKILL.md` (the router: the kinds of coaching, the rules they share and the loader
rule) and its `policy.md`.

**What it reads.** The concept map in use: `config/coach/concepts.yaml` in your agent repo if it has
one, else canopy's default `concepts.yaml` beside the `canopy:coach` skill (`../coach/concepts.yaml`
from this skill's base directory). Each concept has a plain explanation, the sources it rests on and
a question that checks it landed. It reads **no session** and needs **no consent**: the person
asked, or their own words in this conversation showed the gap. It never goes looking for a gap in
someone's past sessions; that is a retrospective (`canopy:coach-session`), which can point at a
concept by its id.

1. **Find the concept.** Match the question or the mix-up to a concept id. No match → this is a
   support question: answer it the way your own support skill does, or from
   `agent-core/using-canopy.md`, and say it is not on the concept map yet.
2. **Check the sources, then say what you checked.** Open the concept's `sources` (a canopy doc, a
   canopy-web doc, or the `--help` of a command) and confirm the explanation still says what they
   say. `agent-core/using-canopy.md` is the rule: docs, then something that cannot drift, then say
   which. If a source has moved or disagrees with the explanation, say so, answer from what you read,
   and tell the owner in the result that the concept needs a PR (not as a ticket). Never assert more
   than the sources say.
3. **Answer in the person's words**, in your own voice. Lead with the answer in two or three plain
   sentences, give the one page, command or link, and end with one next step. Do not send them to a
   doc that did not help the last time: if they say it did not, explain it a different way.
4. **Check it landed** only when they are learning, not when they are in a hurry: the concept's
   `check_question`, once, offered not demanded.
5. **A gap seen while coaching.** A retrospective note may carry one explanation that names its
   concept id. When it is sent, record it with
   `canopy coach ledger record-note --person <email> --type explanatory --habit <concept id>` (a
   concept id is accepted wherever a habit id is), so the same explanation is not repeated. A question
   the person asked in chat is not recorded: nothing is stored about what someone asked.

**In a confined read-mode chat** none of the `canopy coach` steps run (the session has no token for
them). Read the concept map with `Read`, look sources up in the local plugin docs first, and answer.
Do not run the ledger, and do not try `open_project`.

Add or change a concept by PR to the concept map in use, with a source and a `contains` phrase (the
data tests re-check it); the maintainer reviews.
