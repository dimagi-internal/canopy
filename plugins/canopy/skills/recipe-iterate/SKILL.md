---
name: recipe-iterate
description: Improve a captured recipe by running it one-shot, scoring each run, diagnosing the gaps and revising the prompt — repeated until scores stop moving. The ACE-run ethos (many independent runs, judged, fixed at the source) for any repeatable work in canopy. Use for "iterate on this recipe", "run the recipe for <unit>", "improve the one-shot prompt". Needs a recipe from recipe-capture.
---

# Recipe iterate

`recipe-capture` writes a recipe; this skill makes it good. Each **version** of the prompt is run
one-shot on a few **units** (countries, programs, documents), scored by `recipe-eval`, diagnosed,
revised, and logged in `.canopy/recipes/<slug>.yaml`. The person who owns the work reviews every
version; nothing a run produces goes outward without them.

## Inputs

- `.canopy/recipes/<slug>.yaml` and the recipe skill it names.
- Units to run: at least one **scored** unit (has a reference) and one **new** unit (doesn't), so a
  version is judged both on matching the past and on working where nobody has been.

## The loop

### 1. Run one-shot, one unit per turn

- A run gets the rendered prompt and nothing else: a fresh agent (`Agent`, general-purpose) or a
  fresh canopy turn — never your own context, which knows the answer.
- **Per-turn tool caps are shared by every subagent in a turn.** WebSearch allows about 200 searches
  per turn across ALL agents: four parallel country agents in one turn spend it, and the next agents
  get zero searches. For anything search-heavy, run each
  unit as its **own canopy turn** (`create_session` + `enqueue_turn`, parent = this turn, ownership
  `managed`), or run units in sequence and give each its share of the budget in the prompt.
- **Unit runs are managed, never handed off**, even when they outlast this turn: nobody has to
  act in them, and a handoff puts each one in the owner's session list. Dispatch with
  `canopy agent dispatch ... --managed --title "<recipe> v<N>: <unit>"` (the title names the
  session), at most 8 per turn (the managed cap); more units go in a later turn's batch. Each run
  writes its output to a named place (a Drive folder, `runs/<version>/`), and your close says
  which later turn collects and scores them.
- If the recipe has stages, give each stage its own budget in the prompt and run them in sequence
  inside the unit's turn.
- Keep every run's raw output (`runs/<version>/<unit>.*`) and the run's own report.

### 2. Score — `recipe-eval`

Recall vs the reference by group, grounding precision, field provenance, overlap between runs.
Read the run's report too: its "what blocked me" is the cheapest diagnosis there is.

### 3. Diagnose — find the cause, not the symptom

For each weak metric, name the cause in the run's evidence, e.g.:
- *Applicants recall 14%* → the run looked organisations up one by one and ran out of budget; the
  reference harvested member lists. Fix: make list-harvesting the method, with named list types.
- *Emails 10%* → discovery and contact lookup competed for one budget. Fix: a separate stage.
- *Zero searches* → the per-turn cap (above). Fix: one turn per unit, not a prompt change.

Separate **prompt** causes (change the recipe) from **harness** causes (change how it is run) and
from **reference** causes (the reference missed it: a new row that `recipe-eval` grounds is a gain,
not a false positive).

### 4. Revise and log

Write version N+1 of the skill. Start it with "Changes from vN" and the numbers that drove them.
Append to the yaml:

```yaml
  - v: 2
    date: 2026-12-03
    change: "split into stages A/B/C with budgets; list-harvest applicants; email stage"
    diagnosis: "v1 applicants recall 0.14-0.31; emails 10-29%; budget exhausted"
    scores: {benin: {recall: 0.35, grounded: 0.78, email_rate: 0.54}, liberia: {...}}
    runs: <folder url>
```

### 5. Stop rule

Stop when a version moves no headline metric by more than about 5 points on the scored units AND
the new units hold up, or after the number of versions the owner set. Report the curve, not just
the last score.

## Review with the owner

After each version, show the owner: the prompt diff, the scores against the last version, three
good and three bad rows from the new units, and what you will change next. They own the taste
calls ("is a list-only organisation good enough?"); the loop owns the mechanics.

## Union, don't pick

Independent runs of a good recipe overlap far less than you expect (two runs for Liberia shared
5 of 53 applicants). The best deliverable is usually the **deduplicated union** of the runs, with a
"found in" column. Report the universe estimate from `recipe-eval` so people know how much is still
out there.
