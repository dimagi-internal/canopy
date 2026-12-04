---
name: recipe-iterate
description: Improve a recipe on canopy by running it one-shot, recording each run on canopy (request, units with their sessions and skills, artifacts, verdicts, diagnosis), scoring it, and adding a new version of the prompt — repeated until scores stop moving. The ACE-run ethos (many independent runs, judged, fixed at the source) for any repeatable work in canopy. Use for "iterate on this recipe", "run the recipe for <unit>", "run it again", "improve the one-shot prompt". Needs a recipe from recipe-capture.
---

# Recipe iterate

`recipe-capture` creates a recipe on canopy; this skill makes it good. Each **version** of the
prompt is run one-shot on a few **units** (countries, programs, documents), scored by
`recipe-eval`, diagnosed and revised. Every run is a **recipe run** on canopy, so the recipe's page
on canopy (`/w/<ws>/recipes/<slug>`) shows each attempt: the request as a person would have sent
it, what each unit did, what came out, and why the next version changed. The person who owns the
work reviews every version; nothing a run produces goes outward without them.

The tools are canopy-web's (`mcp__plugin_canopy_canopy-web__<name>`): `recipes_get` (the recipe and
its versions), `recipes_runs_list`, `recipes_run_get`, `recipes_run_create`, `recipes_run_update`,
`recipes_run_copy`, `recipes_version_add`, `recipes_run_share`, `recipes_run_delete`. Read each body's
fields from the tool schema before calling.

## Inputs

- The recipe (`recipes_get` with its slug) and the skill it names.
- Units to run: at least one **scored** unit (has a reference) and one **new** unit (doesn't), so a
  version is judged both on matching the past and on working where nobody has been.

## The loop

### 1. Start the run on canopy

`recipes_run_create` (`slug`) before any unit starts:

- `version`: a number, or `latest`. `agent`: omit for the recipe's own.
- `inputs`: the values for the prompt's `{{placeholders}}` (and anything else a re-run needs).
- `title`: what this run is, in a few words ("v3 · Blind recreation, 12 countries"); it is the
  run's heading on canopy.
- `request_as_sent`: the person's REAL message that started this run, verbatim, with
  `request_as_sent_by` (who) and `request_source` (where and when: "Slack DM to ACE, 3 Dec 2026").
  Never a paraphrase or the version's template: when no person asked for this run (you started the
  next iteration yourself), leave it empty and say so in `request_source`.
- `start`: `fresh` or `builds_on` (with `builds_on`, the earlier runs' ids; see § Running again).
- `delete_after`: when the owner wants the run gone after sharing it.

It returns the run's `ext_id` (`<slug>-YYYY-MM-DD-NNN`) and the composed `prompt`: give each unit
that prompt, rendered for the unit. What a unit's agent receives is what canopy must show: record it
exactly (next step), wrapper message included.

### 2. Run one-shot, one unit per turn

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
- Keep every run's raw output and the run's own report.

### 3. Record units as they finish

`recipes_run_update` (`ext_id`) each time a unit finishes, with the whole `units` list (it is
replaced, not merged). Each unit:

- `unit` (the country, program, document), `session_id` (the canopy session it ran in).
- `skills`: chips `[{name, n}]` derived from the session's activity or transcript: each `Skill`
  call by name, and the tools that did the work (`WebSearch` with its count of successful calls). A
  refused call is not a use. canopy sums the chips into the run's skills line.
- `note`: one line a person can read ("84 rows; grounded 99%; email on 40% of rows").
- `prompt`: the EXACT text that unit's agent received, byte for byte: the dispatch message and any
  brief file it was told to read. When every unit got the same text, set the run's `prompt` instead
  (setting it marks the run's prompt as exact).

Record steps and outputs on the same call: `steps` (`key`, `title`, `status`; e.g. `run`, `eval`),
then `artifacts` on a step (`step_key`, `name`, `url`, `role`, e.g. the combined Sheet and each
unit's) — a step must exist before an artifact or verdict names it.

### 4. Score — `recipe-eval`

Recall vs the reference by group, grounding precision, field provenance, overlap between runs.
`recipe-eval` writes each metric as a verdict on the run. Read the run's report too: its "what
blocked me" is the cheapest diagnosis there is.

### 5. Diagnose — find the cause, not the symptom

For each weak metric, name the cause in the run's evidence, e.g.:
- *Applicants recall 14%* → the run looked organisations up one by one and ran out of budget; the
  reference harvested member lists. Fix: make list-harvesting the method, with named list types.
- *Emails 10%* → discovery and contact lookup competed for one budget. Fix: a separate stage.
- *Zero searches* → the per-turn cap (above). Fix: one turn per unit, not a prompt change.

Separate **prompt** causes (change the recipe) from **harness** causes (change how it is run) and
from **reference** causes (the reference missed it: a new row that `recipe-eval` grounds is a gain,
not a false positive).

Close the run with `recipes_run_update`: `diagnosis`, `next_change`, `headline` (the few numbers
that matter, e.g. `{rows, recall_vs_reference, email_rate, grounded_rate}`) and `status: complete`.

### 6. Add the next version

Update the skill's prompt, then `recipes_version_add` (`slug`) with the new `prompt`, its
`request_template` (unchanged unless what a person asks for changed) and `changes`: what changed
and the numbers that drove it ("v1 applicants recall 0.31 / 0.14, emails 29% / 10% → stages with
budgets; list harvest for applicants"). Versions are append-only.

### 7. Stop rule

Stop when a version moves no headline metric by more than about 5 points on the scored units AND
the new units hold up, or after the number of versions the owner set. Report the curve across runs
(`recipes_runs_list`), not just the last score.

## Running again

`recipes_run_copy` (`ext_id` of the run to copy) starts a new attempt on the same agent, with the
copied run's request and inputs (`inputs` here override them; `request_as_sent` replaces the
request; `version` defaults to `latest`):

- **`start: fresh`** — the run carries nothing of any earlier run. It is a **clean test of the
  recipe**: the only thing that differs from the last run is the prompt version. Use it to score a
  version.
- **`start: builds_on`** — the earlier runs' outputs (their artifacts' links) and diagnoses are
  fed into the prompt (`builds_on`: their ids; default, the run copied), and the run is told to
  extend and correct them. It makes a **better product**, not a clean test: its scores say how
  good the union is, not how good the recipe is.
- **Never feed a reference list into a recreation.** A run scored against a reference must not see
  it, as an input, a builds-on artifact or anywhere in its prompt: it would only be copying.

`dispatch: true` (on `recipes_run_create` or `recipes_run_copy`) also queues a turn for the agent
under the usual turn gates; otherwise you run the units as above.

## Sharing and retention

`recipes_run_share` (`rotate`) mints a link to one run's page (request, steps, skills, artifacts,
verdicts, diagnosis; never a session, the state or the prompt); `revoke` stops it. A run the owner
wants gone after sharing gets `delete_after` (or `recipes_run_delete` now): canopy deletes the run's
record, never the Sheets or Docs it links to.

## Review with the owner

After each version, show the owner: the recipe's page on canopy, the prompt diff, the scores
against the last version, three good and three bad rows from the new units, and what you will
change next. They own the taste calls ("is a list-only organisation good enough?"); the loop owns
the mechanics.

## Union, don't pick

Independent runs of a good recipe overlap far less than you expect (two runs for one country shared
5 of 53 applicants). The best deliverable is usually the **deduplicated union** of the runs, with a
"found in" column. Report the universe estimate from `recipe-eval` so people know how much is still
out there.
