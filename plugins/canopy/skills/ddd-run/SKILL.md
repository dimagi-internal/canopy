---
name: ddd-run
description: |
  Render + dual-verdict run (SP4). Orchestrates the full render-then-judge
  sequence for a DDD run: gates on ddd-spec-qa, invokes canopy:walkthrough to
  render the unified_spec into per-scene screenshots + captured page text, then
  dispatches the concept judge (ddd-concept-eval → verdict-concept.yaml +
  design_findings.json) and user-artifact judge (canopy:visual-judge with
  audience="feature user" → verdict-user.yaml) in parallel. Assembles both
  verdicts into run_state.yaml via run_pipeline.assemble_run_state, reports
  convergence via run_pipeline.compute_convergence, and prints the two
  overall_scores + top findings. Gates judging on a deployed fix, and in
  backlog mode re-judges only scenes whose inputs changed.
  Use when asked to "run the ddd walkthrough", "render and judge", or "run SP4".
---

## Preamble (run first)

```bash
_CANOPY_PLUGIN="$(python3 -c "import json,os; d=json.load(open(os.path.expanduser('~/.claude/plugins/installed_plugins.json'))); print(d['plugins']['canopy@canopy'][0]['installPath'])" 2>/dev/null)"
_CANOPY_UPD=$(bash "$_CANOPY_PLUGIN/scripts/canopy-update-check.sh" 2>/dev/null || true)
case "$_CANOPY_UPD" in UPGRADE_AVAILABLE*) echo "$_CANOPY_UPD" ;; esac
```

If output shows `UPGRADE_AVAILABLE <old> <new>`: tell the user "canopy **v{new}** is available (you're on v{old}). Run `/canopy:update` to upgrade." Then continue with the skill — do not block on the upgrade.

# DDD Run — Render + Dual-Verdict

Drives the full render-then-judge sequence for a single DDD iteration:
gate → render → judge (concept + user-artifact in parallel) → assemble → report.

## Inputs

- **`run_id`** — an existing run identifier from `scripts.ddd.runstate.new_run`.
  The run directory must already exist at `<ddd_dir>/runs/<run_id>/`.
- **`unified_spec`** — path to the spec.  This IS a runnable canopy walkthrough
  spec — the render step drives it directly via `canopy:walkthrough`.  Accepts a
  legacy unified `<slug>.yaml` **or** a `<slug>.recipe.yaml`, which the loader
  composes with its `<slug>.narrative.lock.json` before rendering.

  **Before rendering a migrated narrative, check the lock is intact:**
  ```bash
  python -m scripts.ddd.check_locks docs/walkthroughs
  ```
  A failure means a lock was hand-edited or a scene exists on one side only.
  Fix it with `narrative pull <slug> docs/walkthroughs` — never by editing the
  lock.
- **`why_brief`** — path to `why_brief.yaml` (needed by the concept judge for
  provenance cross-checks).
- **`--scene <selector>`** *(optional)* — render only a subset of scenes.
  Same selector grammar as `/canopy:walkthrough --scene`. Use when the
  iteration that just landed only touched one scene's feature and a
  full-spec run would mostly re-render unchanged scenes. The full
  dual-judge rubric still applies — only the render step is filtered.
  When set, `run_state.yaml` carries `scenes_run` (the original 1-based
  spec indices actually rendered) and `scene_filter` (the raw selector)
  so convergence reports and upload checks can tell partial runs from
  full ones. **Upload (`/canopy:ddd-upload`) requires a full run** —
  a partial run cannot be uploaded as a feature package, and a partial run can
  never converge (it ends `stop_partial`). **For the iterate loop prefer backlog
  mode** (Step 2f): render stays full, and only the JUDGING is scoped to what
  changed — which does converge, via a full confirming pass.

## Procedure

### Step 1 — Gate: spec QA

Before rendering, verify the spec is structurally sound (the script lives in the
canopy runtime):

```bash
# resolve the canopy runtime (scripts/ddd ships inside it):
_CANOPY_PLUGIN="$(python3 -c "import json,os; d=json.load(open(os.path.expanduser('~/.claude/plugins/installed_plugins.json'))); print(d['plugins']['canopy@canopy'][0]['installPath'])")"
DDD_REPO="$(bash "$_CANOPY_PLUGIN/scripts/canopy-runtime.sh")" || { echo "ERROR: canopy runtime not found — run /canopy:update"; exit 1; }
# pass the file arg as an absolute path (resolved before the cd):
UNIFIED_SPEC_ABS="$(realpath <unified_spec>)"
(cd "$DDD_REPO" && DDD_DIR="$DDD_DIR" uv run python -m scripts.ddd.spec_qa "$UNIFIED_SPEC_ABS" --run-id "<run_id>")
```

`--run-id` holds the spec to the run's objective (`state.objective`, else
`loop.objective`; `auto` counts as `demo`, so the overview scene is required).

If the exit code is non-zero (verdict: fail), stop immediately and tell the user:

```
ddd-run: BLOCKED — ddd-spec-qa must pass before rendering.
  blocking_reason: <spec_qa blocking_reason>
  Fix the structural issues, re-run /canopy:ddd-spec-qa, then retry /canopy:ddd-run.
```

Do NOT render a spec that fails the QA gate.

### Step 1a — Preflight: resolve every selector before recording

A render is ninety seconds of browser plus a reseed plus an encode, and a scene
whose target does not resolve still produces a screenshot — a plausible-looking
frame the judges then score, reporting findings about the wrong thing. The first
real render of a four-scene narrative went 15/22 actions ok, and five of the
seven failures were knowable without recording anything.

```bash
_CANOPY_PLUGIN="$(python3 -c "import json,os; d=json.load(open(os.path.expanduser('~/.claude/plugins/installed_plugins.json'))); print(d['plugins']['canopy@canopy'][0]['installPath'])")"
DDD_REPO="$(bash "$_CANOPY_PLUGIN/scripts/canopy-runtime.sh")" || { echo "ERROR: canopy runtime not found — run /canopy:update"; exit 1; }
SPEC_ABS="$(realpath <unified_spec>)"
(cd "$DDD_REPO" && uv run python -m scripts.ddd.recipe_preflight "$SPEC_ABS" \
  --cookies "<session-cookies>")
```

**Pass preflight the SAME session you pass the recorder** — the `--cookies`
value from the render invocation below, or `--storage-state <state.json>` where
the recorder uses that (storage_state wins if both are given). Preflight's whole
value is that it navigates the way the recorder will, and a logged-out preflight
of a session-authenticated spec misses EVERY selector: an all-red report on a
correct recipe, indistinguishable from a genuinely broken one. If
you ever see 100% unresolved, read the `hint:` line before touching a selector.

**On a run with an inner loop, preflight the LOCAL build too** — add
`--base-url <inner_loop.base_url>`. A target that resolves on the deployed app
but not locally means that scene's data is not reproducible locally (a clone or
seed that exists only remotely): reproduce it locally (export the clone, extend
the seed) before the scene is admitted. Do not answer it by turning the inner
loop off — a run that loses its inner loop mid-run stops.

Exit 1 means one or more targets will not resolve against the live app. **Fix
the recipe and re-run preflight — do not render.** It walks scenes in order in
one browser and applies state-changing actions as it goes, so it catches the
class the first loop lost most time to: a tab switch a later scene never undid,
and a modal left open whose backdrop blocked everything after it.

**Applying those actions makes preflight a mutator, and it restores the
world on the way out — but only when it CAN.** It reseeds via `setup.command`
before the walk and again after it whenever the render will not reseed
(`rerun: once`, where `record_video.run_setup` skips the command). A recipe that
mutates state and declares **no `setup:` block at all** cannot be restored by
anyone; preflight prints a `WARNING` and carries it on the result as
`restore.warning`. **Treat that warning as a blocker, not a note** — it is the
shape where the payoff action fires during preflight, the
render films already-mutated state, and the no-op scores 10/10 because the click
*dispatched*. Nothing in `run-report.json` models "and it changed something", so
an orchestrator that trusts `failed: 0` burns a full judge round on a take that
was dead on arrival. Give the spec a `setup.command` that resets the keys the
demo mutates.

### Step 1b — Refresh the narrative from canopy-web (one-way; no pause)

canopy-web owns the story. Before rendering, refresh the generated narrative
lock so the run films the user's current narration:

```bash
_CANOPY_PLUGIN="$(python3 -c "import json,os; d=json.load(open(os.path.expanduser('~/.claude/plugins/installed_plugins.json'))); print(d['plugins']['canopy@canopy'][0]['installPath'])")"
DDD_REPO="$(bash "$_CANOPY_PLUGIN/scripts/canopy-runtime.sh")" || { echo "ERROR: canopy runtime not found — run /canopy:update"; exit 1; }
SPEC_ABS="$(realpath <unified_spec>)"
(cd "$DDD_REPO" && uv run python -m scripts.ddd.narrative pull "<narrative-slug>" "$(dirname "$SPEC_ABS")")
```

Returns `{"action": "pulled", "version": N, "lock_path": ..., "scenes": n}`.

> **There is no conflict case, and no `--force`.** The story has exactly one
> writer (canopy-web) and the lock is a generated cache of it, so a pull can only
> fast-forward. This replaced the old reconcile-both-directions command, which
> existed solely because two writers shared one file — deleted along with the
> content hash, the merge, and its conflict outcome. Do not hand-edit a
> `.narrative.lock.json`;
> `scripts.ddd.check_locks` fails the build if a recipe field appears in one.

**A narrative that does not exist on canopy-web yet** (a first-ever draft) has
nothing to pull — post it via `/canopy:ddd-narrative-review` first, then split the
draft into `<slug>.recipe.yaml` + its lock. See that skill's "After the gate
resolves".

The only durable human approval in the routine loop remains the
**`external_release`** gate at upload.

### Step 2 — Render: invoke the canopy walkthrough engine

**Plan the target first** (inner loop + judge tiering, `scripts.ddd.target`):

```bash
(cd "$DDD_REPO" && uv run python -m scripts.ddd.target plan "<run_id>")
```

It stamps `state.current_target` = `{target: deploy|inner, base_url, judges,
checkpoint}`. `target: inner` (only when the repo configured `inner_loop:` and
this is not a checkpoint) → start/refresh the local build (`inner_loop.setup`,
under the watchdog), `python -m scripts.ddd.target ready <run_id>`, and pass
`--base-url <base_url>` to the recorder. The periodic full passes (every
`loop.full_rejudge_every`-th batch) also run locally; only a pass after
`checkpoint` / `confirm_full` renders the real deploy target
(`inner_loop.deploy_checkpoints: true` restores deploy for every full pass).

**Render with ONE command** — never re-assemble the recorder call by hand:

```bash
(cd "$DDD_REPO" && DDD_DIR="$DDD_DIR" uv run python -m scripts.ddd.iteration render "<run_id>" \
  --spec "<unified_spec>" [--storage-state <file> | --cookies <file>] [-- <extra recorder flags>])
```

It stamps `<run_dir>/.render_start`, takes `--base-url` from the target
`target plan` stamped for this iteration (an inner-loop pass renders the local
build), runs `record_video.py` with the DDD flag set below under the watchdog
(`render` budget from `timeouts:`) into `render-iter<N>.log`, and writes the
exit code to `.render_rc`; its own exit code is the recorder's. The flag set is
written down once, in `scripts.ddd.iteration.recorder_command`. On the first
live product-objective run the orchestrator re-assembled this by hand every
iteration — reading an old run's render log to recover the command, adding
`PYTHONPATH` and the Playwright extra by trial and error.

**What gets filmed is decided for you** (`scripts.ddd.capture_scope`)
and printed as `capture` in the JSON:

- `full` — every scene. **With video** only where a video is the thing being
  made: the first capture, a new render target, a spec change outside its
  scenes, a changed scene set. Every checkpoint / full-judge pass is `full`
  **as stills** (`--no-video`): no per-pass judge reads the clip
  (`motion_friction` is scored from the still + the action trace).
- `scenes` — stills only (`--capture-scenes N,M --no-video`). After a
  recipe-only batch: the scenes whose recipe changed (url, actions, viewport,
  persona, pace, `before:`). After a PRODUCT batch — named scenes or not —
  **every** scene (`verify_by_impact: true`): a shared template reaches scenes
  the batch did not name, so `judge_scope plan` decides per scene from the
  impact fingerprint (region DOM, region crops, layout guard) which actually
  changed, and the rest keep their verdicts. The recorder replays earlier
  scenes off the record when a target needs their state (a reseeding `setup`, a
  scene with no url, a `${var}` captured earlier) and MERGES the targets into
  the existing snapshots / `run-report.json` / manifest.
- `none` — the batch changed only words (narration, why-brief, scene-less arc
  findings): no recorder runs; the judge scope re-judges the scenes whose spec
  changed against their existing frames, and the arc judge re-runs.

A finding the judges name by spec id or title (`scene: partner-benchmarks`) is
attributed to its index at `assemble`; one with no scene at all goes to
`batch_plan.global` and never forces a video re-film.

After every successful capture, `iteration render` runs the pre-judge frame
lint (`scripts.ddd.product_lint`: run ids / `ace <opp>/` on screen, jargon like
`n<1`, a floating element over text, content past the frame edge, ellipsis
truncation) and prints its counts as `lint`; the findings carry scene ids and
an `owner` tag and reach the batch through `lint_findings.json` like a judge's.
A scene with a lint finding is still judged on every other dimension.

`python -m scripts.ddd.capture_scope report <run_dir>` prints, per pass, what
was filmed (video / stills / nothing) and re-judged, and why — and flags scenes
re-judged on the judge context alone. Read it when a run feels slow.

The full narrated video is made once, by the Video phase, after convergence.
`--full-capture` forces `full` with video (logged in `capture-plan.json`); pass
it only for a pass that judges motion / pacing off the clip itself — the
checkpoints already are the safety net.

What the render produces (the `canopy:walkthrough` engine underneath):

- `scene_<N>.png` — per-scene screenshot for each scene in the spec.
- `scene_<N>_page_text.json` — captured page text (`$B text` output) per scene.
- The walkthrough JSON sidecar into the run dir.

If invoked with `--scene <selector>`, pass it through verbatim to
`canopy:walkthrough` so only the matching scenes get rendered. The skill
preserves original scene_index in filenames (so `--scene 2` produces
`scene_2.png` and `scene_2_page_text.json`, not `scene_1.png`), keeping
artifact paths stable across partial and full runs.

All output lands in the run directory (`<ddd_dir>/runs/<run_id>/`).

> **Live labs note:** For live Connect Labs features, the render step also
> requires the connect-labs recorder rig, a freshness guard (confirming the
> deployed code is current), and a seeded demo.  Those are wired in the
> rooftop run — not here.  For dry runs and unit tests, the render step is
> exercised separately.

> **Multi-persona specs (`auth.type: form`):** the recorder signs each persona in
> off camera before recording and swaps identity per scene from the scene's
> `persona:` field — nothing to pass on the CLI. A switch forces that scene's
> navigation even under `--skip-same-url`, so a scene that changes persona cannot
> also be a continuation scene. See walkthrough SKILL § "Off-camera personas".

#### Recording CLI flag matrix

The `canopy:walkthrough` skill drives `scripts/walkthrough/record_video.py`
under the hood. Several CLI flags are author-controlled and matter for a DDD
run specifically — the defaults are tuned for one-off `/canopy:walkthrough`
calls, not for the dual-judge pipeline. When invoking the recorder, pass the
flags below.

A `style: recorded` spec records with `video_recorder_config.cursor_path: natural`
by default (the cursor arcs and eases like a hand instead of sliding in a
straight line); set `cursor_path` explicitly in `video_recorder_config` to
override. Every other spec records exactly as before. The full recorded-cut
procedure is the `ddd-recorded-walkthrough` skill.

| Flag | When to pass | Why |
| --- | --- | --- |
| `--cookies <path>` | Always when the spec's `auth: type: session` | Without this the recorder hits the login wall. |
| `--snapshots <dir>` | **Always** for DDD runs | Concept-eval needs per-scene PNG + page_text JSON inputs. The visual-judge can't dual-judge without them. |
| `--snapshot-empty-scenes` | Almost never | Empty scenes (narrative-only back-halves) have no meaningful state to snapshot. |
| `--report <path>` | Always | The accumulator JSON tells you which actions silently failed (and which `must_succeed` ones aborted). |
| `--manifest <path>` | **Always** for DDD runs | Writes the canonical render manifest (`walkthrough-run-data.json`) — the single artifact the deck (`generate_presentation`), the external-systems links, and `assemble_run_state` read. Without it `ddd-upload` raises `DeckMissingError`. Point it at `<run_dir>/walkthrough-run-data.json`. (Emitted even on a partial render, so a failed scene still leaves an inspectable manifest of what rendered.) |
| `--skip-empty-scenes` | When the spec has narrative-only back-half scenes (no `actions`) | The mp4 doesn't waste `min_hold_ms` on identical static pages. Deck slides still cover them. |
| `--skip-same-url` | When the spec uses continue-scene patterns (scenes that operate on the previous scene's URL) | Avoids re-navs that wipe JS state between scenes. |
| `--capture-action-frames` | **Always** for DDD runs | For each scene with an effecting action, also writes `scene_<N>_before.png` (the action loop's starting line). The dual-judge passes the `{before, after}` pair to `canopy:visual-judge` so it can judge the state CHANGE, not just the end-frame — closing the single-still-frame blind spot. Single-frame scenes (no effecting action) are unaffected. |
| `--base-url <origin>` | Only on an **inner-loop** pass (`target plan` says `target: inner`) | Renders against the locally served fix branch instead of the spec's `base_url`; the manifest records the origin used. Never on a checkpoint pass. |
| `--input <run.json>` | Only for `--scene` partial runs (when reusing a previous walkthrough's capture set) | Without this, the spec is the only source of truth. |
| `--skip-setup` | **Never in the iterate loop** | Specs with a `setup:` block run their synthetic generator before every render (`rerun: per_render`) — that reseed is load-bearing for state-mutating demos (a scene that creates an audit must find no audit on the next take). `--skip-setup` is a human escape hatch for one-off re-renders on known-fresh, non-mutating data; the orchestrator must not pass it. |
| `--allow-viewport-change` | **Never in the iterate loop** | The recorder writes the resolved default viewport to `<run_dir>/snapshots/render-viewport.json` and REFUSES a later render at a different size: a spec rebuilt mid-run that dropped `video_viewport_width`/`_height` would otherwise re-render a 1440x900 run at 1280x720, breaking every scroll offset and the cross-iteration score stall. On that refusal, restore the two keys the error names; don't override. The flag is for a deliberate frame-size change, after which scores are not like-for-like with earlier iterations. |
| `--prewarm` / `--no-prewarm` | Usually neither — the spec's `prewarm:` value is the right default and the recorder honors it automatically (CLI overrides per invocation, CLI wins) | The pre-warm pass visits each unique resolved scene URL once in a NON-recorded context before filming, so cold caches (first-hit page renders, remote image fetches) are paid off camera instead of as frozen frames mid-scene. Best-effort: failures land in `run-report.json` (`prewarm` key: `{pages, duration_seconds, failures}`), never abort the render. Full model: walkthrough SKILL § "Recording time & dead space". |

**DDD orchestrator default flag set** — what `iteration render` passes to
`record_video.py` (reference; do not hand-run it):

```bash
_CANOPY_PLUGIN="$(python3 -c "import json,os; d=json.load(open(os.path.expanduser('~/.claude/plugins/installed_plugins.json'))); print(d['plugins']['canopy@canopy'][0]['installPath'])")"
DDD_REPO="$(bash "$_CANOPY_PLUGIN/scripts/canopy-runtime.sh")" || { echo "ERROR: canopy runtime not found — run /canopy:update"; exit 1; }
REC="$DDD_REPO/scripts/walkthrough/record_video.py"
uv run --project "$DDD_REPO" --extra browser python "$REC" \
  --spec "<unified_spec>" \
  --output "<run_dir>/iter${state.iteration}_clip.mp4" \
  --cookies "<session-cookies>" \
  --snapshots "<run_dir>/snapshots/" \
  --report "<run_dir>/run-report.json" \
  --manifest "<run_dir>/walkthrough-run-data.json" \
  --skip-empty-scenes \
  --skip-same-url \
  --capture-action-frames \
  --ddd-orchestrated
```

`--extra browser` installs the recorder's Playwright dependency into the
runtime's environment on first use. Without it, a fresh plugin runtime fails the
render on `playwright not installed` and the agent has to `uv sync` it by hand.

`--manifest` WRITES the manifest (the deck/links/run-state all read it; upload
raises `DeckMissingError` without it). Do NOT pass `--input` on a first render —
`--input` only *consumes* an existing capture and is for `--scene` partial re-runs
that reuse a prior walkthrough's capture set (see the flag matrix above).

`--ddd-orchestrated` is **required** here: the recorder refuses to write into a
`<runs-root>/<run_id>/` directory without it (the hand-drive guard). That
guard exists because rendering a run by hand — calling `record_video.py` or
dispatching judge sub-agents directly instead of going through THIS skill —
leaves `run_state.yaml` with no assembled verdict, so the run looks stale/done,
can't be resumed cleanly, and `ddd-upload` has nothing converged to publish.
`/canopy:ddd-run` is the only path that should pass this flag.

The flag alone is not enough: the recorder also refuses a run dir (any dir with
`run_state.yaml`) that has no `capture-plan.json` entry for the run's current
iteration — the plan `iteration render` writes just before it starts the
recorder. On ACE noora iterations 3–5 this command was copied out of a render
log, flag included, so no plan was made and every pass re-filmed every scene
as video. A deliberate one-off passes `--unplanned-capture "<why>"`; the reason
is kept in `capture-plan.json` `overrides` and `capture_scope report` flags it.

**Data setup runs inside the recorder — don't pre-run it here.** When the spec
declares a `setup:` block (the data-setup contract — see ddd-spec Step 5), the
recorder itself runs the synthetic generator before opening any browser,
resolves `${var}` placeholders in scene URLs / action targets from its outputs
JSON, and aborts loudly on failure. The orchestrator's job is only to NOT
defeat it: never pass `--skip-setup` in the iterate loop (re-renders of
state-mutating demos need the reseed), and treat a setup failure as a blocked
render, not a graded run. Provenance lands in `run-report.json` (`setup` key:
command, exit code, duration, resolved variables) and in
`<run_dir>/snapshots/setup-vars.json` — part of the run's evidence chain.

**Late binding (`capture`) needs nothing from the orchestrator.** A spec may
mint a `${var}` ON CAMERA with a `capture` action (create an entity mid-render,
read its id off the page, use it in later scenes — a fresh lifecycle each render
with no fixed IDs). The recorder resolves those vars lazily at runtime; pre-warm
skips capture-bound URLs automatically. Each capture is recorded in
`run-report.json` (`kind=capture, var, ok, value`) and printed in the run
summary — a failed required capture aborts the render like any `must_succeed`
action, so treat it as a blocked render. See the walkthrough SKILL § "Capture +
late binding".

After the recorder exits, scan `<run_dir>/run-report.json` for non-zero
`failed` counts before letting the judges run. A scene whose
`must_succeed: true` action failed will surface here as an `ok: false`
result with a clear `error_kind` — that's the orchestrator's signal to
either retry the render or treat the scene as blocked, not to grade a
half-rendered scene.

### Step 2b — Upload artifacts to canopy-web (auto, every iteration)

**Publish with ONE command**, after `iteration render`:

```bash
(cd "$DDD_REPO" && DDD_DIR="$DDD_DIR" uv run python -m scripts.ddd.iteration publish "<run_id>" \
  --spec "<unified_spec>" [--title "<name>"] [--private])
```

In order, it:

1. **Refuses a failed or stale render (M16)** — `render_check` against the
   `.render_start` / `.render_rc` that `iteration render` wrote: a non-zero exit
   or any manifest / run-report / scene PNG / clip older than the render start
   is exit 1 and NO upload (a wrapper that returned 0 over a failed recorder once
   uploaded the PREVIOUS iteration's deck as the new one). A content frame that
   rendered blank (no text and no canvas / image / video / svg, still so on a
   re-read) is exit 1 too: it is a failed load, not a finding. A frame meant to be
   empty goes in the spec's `capture.allow_blank_frames` (walkthrough SKILL spec
   reference); maps, charts, video and image frames need no entry. A page that films a
   "no location" warning because the recorder's browser denied `navigator.geolocation`
   is a spec gap, not a product finding: set `capture.geolocation` (ddd-spec SKILL). The verdict is stamped
   on `state.steps.render_check`; `ddd-upload` refuses to package an iteration
   whose render failed.
2. **Generates `iter<N>_deck.html`** (scene anchors `id="scene-<N>"` for deep links).
3. **Uploads the deck, then the clip**, grouped under the run (`--run-id`,
   `--feature`, `--role deck|clip`, `--public` unless `--private`), reading each
   URL from the `View:` line — never the `Share:` line, which carries a `?t=`
   token. The clip gets its companion links: the deck ("Still-frame
   walkthrough"), the narrative review (`state.narrative_review_url`, "Back to
   the narrative"), and one "Explore in the app" link per scene `url` in the spec.
4. **Stamps `iteration_decks[N]` / `iteration_clips[N]`** through
   `runstate.save` (so the run store writes them through to canopy-web) — no
   inline `python -c` editing run_state.

A `capture: none` pass has no new frames: `publish` stamps an ok render check
and uploads nothing (the last deck still shows every scene). A `scenes` pass
has no clip; its deck shows the re-filmed scenes beside the carried ones.

It prints `{deck_url, clip_url, upload_errors}`. Do this immediately after the
render and BEFORE the judges, so every consumer — judges, surfaced findings,
the digest — has hosted URLs.

**On upload failure:** `publish` logs it to `<run_dir>/upload-errors.md` with
the iteration number and reason, leaves that URL unset, and still exits 0 —
CONTINUE to the judge step. The judges still score from the local
PNGs; the orchestrator's surface step will then fall back to a verbal
description per the artifact-link-or-verbal-description rule in
`agents/ddd.md`. **NEVER** fall back to `file://` paths.

**Deep-linking a scene:** consumers append `#scene-<N>` to the hosted
deck URL, where N is the original spec scene index. Example:
`<DECK_URL>#scene-2`. The deck generator emits stable anchors.

### Step 2c — Render pacing audit (deterministic, runs BEFORE the judges)

The LLM visual-judge scores one frozen frame per scene — it is structurally
**blind to time**: it cannot see a 4-second held-frame stall, a loading spinner
shown on camera, or a `wait_for` that timed out. Those are deterministic and
measurable from the final mp4 + the run-report, with no LLM and no variance. Run
the pacing audit on the rendered clip before dispatching the judges:

```bash
_CANOPY_PLUGIN="$(python3 -c "import json,os; d=json.load(open(os.path.expanduser('~/.claude/plugins/installed_plugins.json'))); print(d['plugins']['canopy@canopy'][0]['installPath'])")"
DDD_REPO="$(bash "$_CANOPY_PLUGIN/scripts/canopy-runtime.sh")" || { echo "ERROR: canopy runtime not found — run /canopy:update"; exit 1; }
(cd "$DDD_REPO" && uv run python -m scripts.ddd.render_pacing_audit \
  "<run_dir>/iter${state.iteration}_clip.mp4" "<run_dir>/run-report.json" "<unified_spec.name>" \
  --no-audio-expected)
```

`--no-audio-expected` is for this silent iteration clip only: with no audio
track, DEAD-AIR / SILENT-MOTION would flag every cursor dwell, so they are
skipped (BLANK frames and recording bugs still report). Never pass it for a
narrated video — there a missing audio track must read as 100% silent.

It classifies the video's silent budget and prints a timestamped issue list:

- **RECORDING BUG** — a `must_succeed`/any action `ok:false` or a `wait_for`
  timeout in the run-report. **This BLOCKS the grade** — do NOT judge a broken
  take; treat the scene as blocked and re-render (or fix the spec) first. (Step 2
  already scans `failed` counts; this names the offending action.)
- **VIEWING ISSUE · dead-air** — a frozen + silent stretch mid-video > 1.5s (a
  held-frame stall the cap missed). Carry each as a render finding with a
  `#t=<int_seconds>` deep-link into the UPLOADED clip (Step 2b), so the reviewer
  jumps straight to the stall.
- **VIEWING ISSUE · silent-motion** — silent + moving footage > 3s (loading shown
  on camera, or narration too sparse for the on-screen activity).
- Intro/outro cards are auto-excluded (static+silent by design).

These complement the visual-judge: it scores whether each FRAME is good; the
pacing audit scores whether the TIME is well-used. Fold the dead-air /
silent-motion regions into the findings the orchestrator surfaces (same
`#t=`/`#scene-<N>` deep-link contract). Two runs are directly comparable — the
audit is how you tell a real regression from take-to-take noise.

### Step 2d — Deterministic lenses (run BEFORE the judges)

Four checks that cost milliseconds and repeatedly consumed whole judge rounds
when they did not exist. Run them on the fresh capture; fold their findings in
with the judges'.

```bash
_CANOPY_PLUGIN="$(python3 -c "import json,os; d=json.load(open(os.path.expanduser('~/.claude/plugins/installed_plugins.json'))); print(d['plugins']['canopy@canopy'][0]['installPath'])")"
DDD_REPO="$(bash "$_CANOPY_PLUGIN/scripts/canopy-runtime.sh")" || exit 1
RUN_DIR="<run_dir>"; SPEC_ABS="$(realpath <unified_spec>)"

# 1. Did this iteration break something the last one had working?
(cd "$DDD_REPO" && uv run python -m scripts.ddd.regression_guard "$RUN_DIR")

# 2. Does the world read as observed, or as generated?
(cd "$DDD_REPO" && uv run python -m scripts.ddd.data_fidelity "$RUN_DIR/snapshots")

# 3. Is every number the narration speaks actually on the screen?
(cd "$DDD_REPO" && uv run python -m scripts.ddd.narrated_numbers "$RUN_DIR" "$SPEC_ABS")

# 4. Is the element carrying the claim actually VISIBLE? (exits 1 on a hard fail)
(cd "$DDD_REPO" && uv run python -m scripts.ddd.visual_geometry "$RUN_DIR" "$SPEC_ABS")

# 5. Is the PRODUCT accreting prose, drifting off its vocabulary or design system?
#    Writes lint_findings.json; assemble reads it (no hand-folding). Never a hard fail.
(cd "$DDD_REPO" && DDD_DIR="$DDD_DIR" uv run python -m scripts.ddd.product_lint "$RUN_DIR" --spec "$SPEC_ABS")
```

- **regression_guard** — an action that passed last iteration and fails now is a hard
  fail; a score that moved is reported, not gated (a judge is not
  deterministic). An action that ran last iteration and is simply **absent**
  this iteration is a `warn` (`?` lines) — actions are keyed by their spec-form target, so a
  reseeded `${var}` id is the same action, not a disappeared one: confirm the recipe dropped it on purpose — the
  documented `scroll_to` → pixel `scroll` framing fix does exactly that — and
  move on. The guard exists because a correct fix in one iteration can remove
  the control the next scene clicks, and nothing else notices.
- **data_fidelity** — identical derived columns, duplicate rows, round-robin
  ids, implausibly flat ratios (judges re-find these from a new angle every
  round unless a mechanical check holds them).
- **narrated_numbers** — "Kukawa is eleven days out" over a screen that says
  nine; only a judge who happened to check would catch it.
- **product_lint** — words per screen, prose lines of 20+ words (table rows
  excluded), explanatory lines ADDED since the run's first render
  (`lint-baseline.json`), banned terms from `product.lint.glossary` (screens
  and narration), and fonts outside `product.lint.fonts`. In the `product` objective these block (severity medium/high); in `demo`
  they are reported only — except `prose_density`, which blocks in both
  (prose accreting on a screen is a product defect whatever the
  loop optimizes).
- **visual_geometry** — the first lens in this pipeline that is not reading
  text. Invisible-element defects (chart bars at 0px, labels at contrast 2.47,
  a red rendering near-black) score full marks on `data_fidelity` and
  `narrated_numbers`: text presence and text legibility are different
  properties, and only this lens measures the second. Reads
  `scene_<N>_visual.json`, written by the recorder from the same frame as the
  PNG. A zero-height element the narration NAMES exits 1 (the frame does not
  show what is being said about it); everything else is a warn you fold in with
  the judges' findings. A run recorded without this capture reports
  `skip` with the reason, never a green that means nothing.

### Step 2e — Judge gate: deployed fix + no deterministic hard-fail

Two measured ways a judge round was burned for nothing: judging a render taken
before the fix batch was fully deployed (the judges re-find the same caps), and
judging a take a millisecond check already failed. Before ANY judge dispatch:

```bash
_CANOPY_PLUGIN="$(python3 -c "import json,os; d=json.load(open(os.path.expanduser('~/.claude/plugins/installed_plugins.json'))); print(d['plugins']['canopy@canopy'][0]['installPath'])")"
DDD_REPO="$(bash "$_CANOPY_PLUGIN/scripts/canopy-runtime.sh")" || { echo "ERROR: canopy runtime not found — run /canopy:update"; exit 1; }
(cd "$DDD_REPO" && uv run python -m scripts.ddd.judge_gate check "<run_id>" \
  --lens regression_guard=<pass|warn|fail> \
  --lens visual_geometry=<pass|warn|fail|skip> \
  --lens render_pacing_audit=<pass|recording_bug>)
```

- **Deploy half** — configured per target repo in `.canopy/ddd/config.yaml`
  (`deploy_gate: {health_url, sha_field, samples, interval_seconds, attempts,
  retry_seconds}`). It samples the health URL `samples` times per round and
  requires EVERY sample to report `state.last_fix_sha` (stamped by the
  orchestrator after merging a fix batch: `judge_gate set-fix-sha <run_id>
  <sha>`). Rolling deploys serve old tasks mid-rollout, so one good sample
  proves nothing. No config or no recorded SHA → `skipped`. A recipe-only
  batch (`target plan` said `deploy_gate: skip`) → `skipped`: nothing deployed.
  When the deploy half ran, no `inner_loop` is configured, and the batch has
  waited longer than `loop.inner_loop_hint_minutes` (default 15) since its
  fixer finished, `check` prints a one-line `RECOMMENDATION` (also in the JSON
  as `recommendation`) to configure one — pass it on in the digest.
- **Lens half** — pass the Step 2c/2d verdicts. A regression-guard `fail`, a
  visual-geometry `fail`, or a pacing-audit recording bug means the take is
  already known-defective.

Exit 0 → judge. Exit 1 → do NOT judge: `wait_deploy` (the render predates the
fix — wait, re-render, re-check) or `fix_render` (apply the lens's mechanical
fix, re-render). No verdict is assembled for a skipped round, so it adds no
point to the progress history.

### Step 2f — Judge scope (backlog mode: re-judge only what changed)

Rendering is always FULL — it is cheap, and it is what makes scenes comparable.
Judging need not be. Plan the scope from the fresh capture:

```bash
_CANOPY_PLUGIN="$(python3 -c "import json,os; d=json.load(open(os.path.expanduser('~/.claude/plugins/installed_plugins.json'))); print(d['plugins']['canopy@canopy'][0]['installPath'])")"
DDD_REPO="$(bash "$_CANOPY_PLUGIN/scripts/canopy-runtime.sh")" || { echo "ERROR: canopy runtime not found — run /canopy:update"; exit 1; }
RUN_DIR="$(realpath <run_dir>)"; SPEC_ABS="$(realpath <unified_spec>)"
RUBRIC="$_CANOPY_PLUGIN/skills/ddd-concept-eval/rubric.yaml"
(cd "$DDD_REPO" && uv run python -m scripts.ddd.judge_scope plan "$RUN_DIR" "$SPEC_ABS" --context "$RUBRIC")
(cd "$DDD_REPO" && uv run python -m scripts.ddd.judge_scope carry "$RUN_DIR")
```

**Pass no scope flags.** `plan` reads `<run_dir>/run_state.yaml` and derives
full vs incremental, tiering and any recipe-only scene list from the loop's own
decision (`target.expected_scope`). Never type a literal `--full`, and never
re-use an earlier pass's command line: a copied `plan ... --full` judges every
scene with all three judges on a pass the loop made incremental, and the record
says only "full pass requested". A `--full` that contradicts
run_state exits 2; if a pass genuinely must be full anyway, pass
`--full --reason "<why>"` — the reason is written to `judge-scope.json`
(`override`) and printed by `assemble`. `plan` also refuses when run_state was
rewritten after the last `assemble` or when that `assemble` returned a stop
(see `scripts.ddd.decision` below).

`plan` fingerprints each scene's judge INPUTS per component and compares each
with the ledger of the last judged iteration (`judge-cache/`) — impact-aware
(`scripts.ddd.impact`): a scene re-judges only when an input its
judges read COULD have changed the verdict. The components:

- `context` (why-brief + rubric), `spec` (the scene's spec entry), `trace` (its
  action trace, targets in `${var}` spec form);
- `page_text` — the captured page text minus the render stamp, reseeded ids in
  `${var}` form, and VOLATILE stamps (clock times, ISO timestamps, "N minutes
  ago"). The whole page, below the fold included: the judges read and cite it;
- `region_dom` — the DOM text and state attributes of what the scene is ABOUT:
  its action and `wait_for` targets and the elements its narration names, from
  `scene_<N>_regions.json` (the recorder writes it beside every frame);
- `region_image` — those elements' crops out of the frame, compared with an
  anti-aliasing tolerance (a crop changes at 16+ pixels moved by 40+ on a
  channel). A crop follows its element, so content that merely moved is not a
  change to it;
- `layout` — the guard: the whole after/before frame as 16px cells; more than
  20% of cells moved (or a new frame size) re-judges even when the region
  looks the same.

With no `scene_<N>_regions.json` (an older render) the region is the whole
frame, still tolerance-compared. A reused scene keeps the ledger entry its cells
were judged on, so sub-tolerance drift cannot accumulate across passes.
`changed_components` in `judge-scope.json` names which input moved per scene
and `impact` the image comparisons behind it; they are written on FULL passes
too (with `would_reuse`), and every plan is appended to `judge-scope.json`
`passes` — the run's whole scope history, never overwritten. It writes
`judge-scope.json`:

- `full: true` (first judge, `state.next_judge_full`, or the scene set changed)
  → judge every scene and the arc, exactly as before.
- `full: false` → `rejudge` = scenes whose inputs changed; `reuse` = scenes
  whose inputs are byte-identical. Re-drawing identical inputs only samples
  judge noise, so their confirmed cells are carried forward. `arc` is true iff
  anything changed. `rejudge: []` means the last batch changed nothing visible.

`carry` archives the re-judged scenes' stale pass files and restores the reused
scenes' SEALED pass files (payload + seal, byte-for-byte), so the concept eval's
`passes manifest --expect` counts them and Step 6b's validation still holds.
Its output's `expect_concept_passes` + one per re-judged scene is the `--expect`.

**Judge tiering** (`loop.judge_tiering`, `auto` = on in backlog mode): an
incremental pass runs the concept judge on the `rejudge` scenes and, FLOOR-FIRST
(`loop.floor_first`, default on; `scripts.ddd.floor`), the judge holding the
gating floor (`state.gating_floor`, stamped by the last `assemble`) on the
floor's scenes when they changed: `judges: ["concept", "user"]` with
`user_scenes: [5]` when the user-artifact judge holds the floor on scene 5, or
`"arc"` with `arc: true` when the arc does. An untouched floor scene is carried
(the reason says so — the last batch did not touch the floor). `carry` restores
the last verdict of every judge that does not run. Dispatch exactly the judges
in `judges`. Checkpoints and every decision run all three judges; a partial or
inner-loop pass that would decide anything returns `checkpoint` instead
(Step 5). Before floor-first, a floor on the user-artifact judge could move only
at a checkpoint: two of every three passes on ACE Spark `-002` could not change
the gating score.

`state.next_judge_full` is set by the previous iteration's decision: polish mode
judges in full every pass; backlog mode judges incrementally and in full every
`loop.full_rejudge_every`-th batch (default 3). **Convergence is never declared
on an incremental pass** — Step 5 answers `confirm_full` instead.

**Recipe-only batches** (`state.batch_plan.scope == "recipe"`, stamped by the
`continue` that asked for the batch): every fix is recorder framing, narration
or why-brief — no product code. `target plan` then says `deploy_gate: skip`:
there is nothing to merge, wait on in CI, or deploy, so do NOT open a product
PR, do NOT wait on CI/deploy, and do NOT run `judge_gate set-fix-sha` (the
render reads the recipe from the local checkout; commit it with the next
product batch). The render stays full; `plan` re-judges only the scenes the
batch edited and HOLDS every other scene to its ledger cells even if a reseed
moved its frame bytes (`held` in `judge-scope.json`). A pass that held scenes
cannot decide anything — a stop or convergence becomes `checkpoint` — and the
held scenes keep their old ledger fingerprint, so the next full pass judges
them fresh. Checkpoints never take this shortcut.

**The decision is sealed (`scripts.ddd.decision`).** `assemble` seals the action
it returns together with a digest of the state it rests on (progress, score and
finding-fingerprint history, `next_judge_full`, loop mode). `target plan`,
`judge_scope plan` and `judge_gate check` refuse to start a pass when that
state was rewritten afterwards, or when the sealed action was `stop_max_iter`,
`stop_unclear`, `stop_concept_change` or `stop_done`. Advance iterations with
`python -m scripts.ddd.decision bump <run_id>` (not a hand-written script). To
overrule the loop — a re-locked narrative, a history spanning two narrative
versions — say so first:
`python -m scripts.ddd.decision override <run_id> --reason "<why>"`. It is
recorded in `state.decision_overrides` and printed by every later `assemble`.

### Step 3 — Judge (parallel dispatch)

**Scope first (Step 2f).** On an incremental pass: dispatch the concept judge
ONLY for `judge-scope.json` `rejudge` scenes (the reused scenes' sealed passes
are already in `passes/concept/` — their caps are already confirmed, never
re-confirm them); dispatch the user-artifact judge only when `judges` lists
`user`, only for `carry`'s `user_scenes` (the floor's changed scenes on a
floor-first pass, else the `rejudge` scenes), write that partial verdict to
`<run_dir>/verdict-user.partial.yaml`, then merge it over the ledger's rows with
`python -m scripts.ddd.judge_scope merge-user <run_dir>
<run_dir>/verdict-user.partial.yaml` (writes `verdict-user.yaml`; it reads both
the `per_scene` and the `scenes:` list shapes); run the arc judge only when
`arc: true` (otherwise its verdict and sealed pass were carried). On a full
pass, everything below applies unchanged.

**Time every judge** (`assemble` records each pass's fix, render
and per-judge minutes in `state.pass_timings`): wrap each dispatch in the
watchdog, `python -m scripts.ddd.watchdog start <run_id> judge:<concept|user|arc>`
before and `... finish <run_id> judge:<name> --status ok|failed` after. A judge
without a `judge:` step is timed from its verdict file's mtime instead (marked
`judge_timing_source: files`). `python -m scripts.ddd.pass_timing <run_dir>`
prints the table.

**Never wait on a hung judge.** Each judge has a budget (`timeouts.judge_minutes`,
default 20 — healthy judges take 2–10 min; a user judge once ran 98 min and the
whole pass waited). Dispatch judges in the background and poll
`python -m scripts.ddd.watchdog check <run_id> judge:<name>`; on exit 3
(`timed_out`) stop that judge, `watchdog finish <run_id> judge:<name> --status
timed_out`, leave its PREVIOUS verdict file in place (do not delete or
half-write it), and go on to Step 4. `assemble` treats that judge's cells as
unchanged from the last pass, drops it from the pass's judges (so the pass
cannot declare convergence), and says `JUDGE TIMEOUT` in the reason.

**Confirm caps only when it can matter** (k=3, Step 4a of `ddd-concept-eval`):
before the two extra draws per capping cell, ask
`python -m scripts.ddd.denoise plan-confirm <run_dir> --caps '<json list of {scene, dimension, score}>'`
and confirm only the cells it returns under `confirm`. It skips caps on pinned
cells and, while another judge's carried workable cell holds the floor at <= 2,
every cap (no median could change the score or a stop); it always confirms a
cell the last batch predicted to move. If it skips all of them, write
`distribution.confirmation: skipped` into the concept verdict.

Dispatch **both judges simultaneously** — they are independent and can run in
parallel:

**3a. Concept judge** — invoke `ddd-concept-eval` (via Skill tool or
`/canopy:ddd-concept-eval`) with:
- `run_dir`: `<ddd_dir>/runs/<run_id>/`
- `unified_spec_path`: `<unified_spec>`
- `why_brief_path`: `<why_brief>`

Outputs: `verdict-concept.yaml` + `design_findings.json` inside the run dir.

**3b. User-artifact judge** — invoke `canopy:visual-judge` (via Skill tool)
over the rendered screenshots + page text, with `audience="feature user"`.

**Build the per-scene `action_trace` first** so the judge can tell a scene that
filled+submitted a form from one that only HOVERED (same end-frame, different
act). Read `run-report.json` and slice its `actions` by `scene_index`:

```python
import json
from scripts.walkthrough._lib.results import action_trace_by_scene

report = json.load(open(f"{run_dir}/run-report.json"))
traces = action_trace_by_scene(report)   # {scene_index: [{kind, target, ok, must_succeed, note}, ...]}
# For scene N: trace = traces.get(N, [])  — empty for narrative-only scenes.
```

Pass that scene's `action_trace` AND its full `narrative` into the
visual-judge `context` (both optional — a scene with no actions passes
`action_trace: []`, and the judge then behaves exactly as before).

When the render used `--capture-action-frames`, a `scene_<N>_before.png` exists
beside the canonical `scene_<N>.png` for each effecting scene. Pass it as the
`frames` before/after pair so the judge can also score the CHANGE the actions
produced, not just the end-frame (omit `frames` for a scene with no
before-frame — single-still behavior):

```python
import os
before = f'{run_dir}/scene_{N}_before.png'
frames = {'before': before, 'after': f'{run_dir}/scene_{N}.png'} if os.path.exists(before) else None

Skill('canopy:visual-judge', args={
    'screenshot_path': '<run_dir>/scene_<N>.png',   # per scene; always the after-frame
    **({'frames': frames} if frames else {}),
    'page_text': '<captured page text from scene_<N>_page_text.json>',
    'rubric': {
        'name': 'user-artifact',
        'default_score': 3,
        'overall_rule': 'lowest',
        'dimensions': [
            {
                'id': 'task_completion',
                'label': 'Task completion',
                'weight': 0.40,
                'anchor': {
                    '5': 'Feature user can complete the target task without help, first try.',
                    '4': 'Task completable; one minor friction point. Name it.',
                    '3': 'Task completable with some trial-and-error. (DEFAULT)',
                    '2': 'Task requires assistance or a workaround.',
                    '1': 'Task cannot be completed — blocker present.',
                },
                'deduction_rules': [
                    'Broken flow that stops task mid-way: max 1',
                    'Required field unlabelled or missing: max 2',
                    # Action-fidelity (only bites when context.action_trace is present):
                    'Scene narration asserts an effecting action (create / fill out / submit / select / award / publish) but action_trace contains no fill/click/select/type/press/draw that effects it (only hover/scroll/wait): max 2 — the task is CLAIMED, not SHOWN.',
                    'Any action_trace entry has ok:false (the demo action failed or timed out): max 2.',
                ],
            },
            {
                'id': 'clarity',
                'label': 'UI clarity for target user',
                'weight': 0.35,
                'anchor': {
                    '5': 'Every label, CTA, and state self-explains to a non-technical user.',
                    '4': 'Clear; one label or affordance could be sharper. Name it.',
                    '3': 'Understandable with a moment of thought. (DEFAULT)',
                    '2': 'At least one element confuses the target user.',
                    '1': 'Core action is hidden or mislabelled.',
                },
                'deduction_rules': [
                    'Jargon visible to non-technical users: max 2',
                ],
            },
            {
                'id': 'trust',
                'label': 'Trust / data confidence',
                'weight': 0.25,
                'anchor': {
                    '5': 'Numbers, sources, and recency are unambiguous; user trusts the output.',
                    '4': 'High trust; one data-provenance signal missing. Name it.',
                    '3': 'Reasonable trust; user may wonder about freshness. (DEFAULT)',
                    '2': 'Data looks stale or sourcing is unclear.',
                    '1': 'Outputs appear fabricated or internally inconsistent.',
                },
                'deduction_rules': [
                    'ENTITY-LEVEL placeholder / test data visible (test-user, Untitled, lorem, impossible values): max 2',
                    'EXEMPT — never a trust deduction: an explicit TOP-LEVEL synthetic/demo-environment marker (a program picker reading "Labs Synthetic", a demo banner, a sandbox label). Honest framing that the demo is synthetic is intended and desirable — showing real program data would be worse. Only the entity-level records (names, orgs, dates, amounts) must look real.',
                ],
            },
        ],
    },
    'context': {
        'audience': {
            'name': 'feature user',
            'decision': 'deciding whether this feature solves their day-to-day problem',
        },
        'domain': '<unified_spec.name>',
        # Action-aware judging — the scene's FULL narration + what the demo
        # actually did. The visual-judge compares claim↔action and applies the
        # task_completion action-fidelity deductions above. Pass [] for a
        # narrative-only scene (no actions) — the judge then behaves as before.
        'narrative': '<scene.narrative>',
        'action_trace': traces.get(<N>, []),   # from action_trace_by_scene above
    },
})
```

Collect the verdict object and write it as `verdict-user.yaml` in the run dir,
stamping the unified verdict metadata at the top:

```yaml
kind: user_artifact
gate: gating              # participates in render-loop convergence
live_state_verified: true # visual-judge scores live per-scene screenshots
calibration: provisional
```

**Per-finding `fix_kind` on user-artifact findings.** For each dimension that
scored ≤ 3, the visual-judge verdict carries a `fix_recommendation`. Add a
`fix_kind` tag alongside it so the orchestrator can decide auto-apply vs ask
without re-parsing prose. Same vocabulary as `ddd-concept-eval`:

- `mechanical` — your recommendation names ONE concrete change (add a picker,
  rename a label, fix a URL). The orchestrator can apply via Edit + PR + deploy.
- `options` — recommendation lists 2+ paths and you couldn't pick. Smell:
  contains "Alternative:", "or", "could also". Requires user pick.
- `redesign` — underlying idea needs rethinking; no single fix would address it.

When in doubt, prefer `options` over `mechanical` — a wrongly auto-applied
finding is worse than one extra prompt.

The user-artifact verdict YAML carries these inside per-dimension entries:

```yaml
dimensions:
  task_completion:
    score: 2
    weight: 0.40
    justification: "Ambiguous rows offer only Skip — no inline disambiguation..."
    fix_recommendation: "Add an inline LGA picker per ambiguous row, populated from candidate list."
    fix_kind: mechanical
```

For dimensions that scored ≥ 4 (no finding emitted), `fix_recommendation` and
`fix_kind` are omitted.

An entry of the verdict's `findings:` list may also carry
`product_clarity: "<what was ambiguous>"` when the feature user could not tell
what the product does from the product itself — same meaning as in
`ddd-concept-eval` Step 3; at the run's end it becomes a documentation / UI-copy
issue in the product repo (`scripts.ddd.owner_routing`). Omit it otherwise.

**Gate the verdict before Step 4 loads it.** `verdict-user.yaml` is
written here and not checked until `load_verdict` in Step 4, so a contract
mismatch surfaces as an assembly `ValidationError` — after both judge dispatches
are paid for, and reading like a run failure rather than a schema one. One call
moves that failure to the point where it is cheap and says which field is wrong:

```bash
_CANOPY_PLUGIN="$(python3 -c "import json,os; d=json.load(open(os.path.expanduser('~/.claude/plugins/installed_plugins.json'))); print(d['plugins']['canopy@canopy'][0]['installPath'])")"
DDD_REPO="$(bash "$_CANOPY_PLUGIN/scripts/canopy-runtime.sh")" || { echo "ERROR: canopy runtime not found — run /canopy:update"; exit 1; }
(cd "$DDD_REPO" && uv run python -m scripts.ddd.validate verdict "$(realpath <run_dir>/verdict-user.yaml)") || exit 1
```

Two traps this catches:

- **the judge's own field name.** `canopy:visual-judge` is a general-purpose
  skill with its own output shape; the verdict it hands back is *collected* here,
  not authored here, so its top-level key may not be the contract's. It may emit
  `overall_verdict`, where `load_verdict` requires `verdict`. **Rename it when
  you write the file — do not alias it in the loader.** Aliasing turns one
  contract into two and every later judge inherits the ambiguity.
- **a `fix_kind` outside the vocabulary above.** `compute_auto_iterate`
  dispatches on this field, matching `mechanical` and `options`/`redesign` by
  exact string, so a fourth value is routed by neither branch and drops out of
  the loop decision in silence.

**3c. Arc judge** — invoke `ddd-arc-eval` (via Skill tool). Unlike the other
two this is ONE dispatch over ALL scenes in order, because it is the only lens
that can see repetition, a sagging middle, or a payoff that lands before its
setup. Every per-scene judge is structurally blind to those. Outputs
`verdict-arc.yaml` + `arc_findings.json`, and it is `gate: gating` — a
narrative that passes every per-scene judge and has no arc is not converged.

**3d. Product lens** — on every FULL pass of a run whose objective is not
`demo` (`state.objective` / `.canopy/ddd/config.yaml` `loop.objective`; an
unresolved `auto` runs it), invoke `ddd-product-review` (Skill tool) — ONE
dispatch over all scenes, as the persona doing the job. Outputs
`product_findings.json` (severity-graded; these are what block in the product
objective) + advisory `verdict-product.yaml`. Skip it on incremental passes:
its last findings stay in the run dir and are re-judged at the next checkpoint.

**3e. Entry-URL lens (first look)** — on the same passes as 3d, when
`.canopy/ddd/config.yaml` lists `product.entry_urls`: run `canopy:first-use-review`
in report mode on those URLs, with the why-brief's persona as the audience. Every
scene judge sees the product through the script; this lens sees the pages people
actually open, unscripted, as a guest and on a phone. Walk into
`<run_dir>/first_use/`, fill its `findings.md` (the skill's step 3), then convert:

```bash
(cd "$CANOPY_ROOT" && uv run python -m scripts.first_use.walk --ddd-findings "<run_dir>/first_use" "<run_dir>/first_use_findings.json")
```

`assemble` loads `first_use_findings.json` as `source: first_use`, a product
source: S1/S2 → `high` and S3 → `medium` block in the product objective, S4 →
`low` rides the polish pass. No `entry_urls` → skip it. With `entry_urls` set, a
full pass whose `first_use_findings.json` is missing or older than the pass gets a
`FIRST-USE LENS MISSING|STALE` warning at the head of `assemble`'s reason: run the
lens, then re-run `assemble`.

### Step 4 — Assemble + convergence (one command)

```bash
_CANOPY_PLUGIN="$(python3 -c "import json,os; d=json.load(open(os.path.expanduser('~/.claude/plugins/installed_plugins.json'))); print(d['plugins']['canopy@canopy'][0]['installPath'])")"
DDD_REPO="$(bash "$_CANOPY_PLUGIN/scripts/canopy-runtime.sh")" || { echo "ERROR: canopy runtime not found — run /canopy:update"; exit 1; }
(cd "$DDD_REPO" && uv run python -m scripts.ddd.assemble "<run_id>" --spec "$(realpath <unified_spec>)")
```

**Do not hand-write an assemble script.** `scripts.ddd.assemble` is the one
implementation of Steps 4–5: it loads the gating pair through
`verdicts.load_verdict`, discovers every extra verdict via
`verdicts.discover_extra_verdicts` (`verdict-arc.yaml` — gating — plus the
advisory `verdict-timing.json` / `verdict-video.json` / `verdict-why.yaml` /
`verdict-actionability.yaml`), merges `design_findings.json` +
`arc_findings.json` + the user-artifact verdict's `findings:` (stamped
`source: user_artifact`, `route: PRODUCT` unless set — one findings contract, so
never fold user findings in by hand), calls
`run_pipeline.assemble_run_state` (manifest → `scenes_run` / `scene_filter`),
`compute_convergence`, and `compute_auto_iterate` with the concept verdict's
`distribution:` block, the pass's `judge-scope.json` (full vs incremental) and
the repo's `loop:` config; stamps `auto_iterate_next_action` /
`auto_iterate_reason` / `terminal_status`; saves; and records the judge ledger
(`judge-cache/`) the next pass reuses from. `--json` prints the same as data.

Advisory verdicts are recorded and reported but never block convergence — each
verdict's `gate` field decides its participation.

`assemble` also locates the gating FLOOR (`scripts.ddd.floor`: the judge,
dimension(s) and scene(s) holding the score down), classifies each floor
finding in or out of the loop's edit scope, stamps both on
`state.gating_floor` (printed as `Floor:`), and appends this pass's timing to
`state.pass_timings` (printed as `Pass timing:`). Out of scope = `route: DEFER`;
a `[DATA]` / `[REGISTRY]` / `[EXTERNAL]` / `[UPSTREAM]` / `[SEED]` fix (unless
that scope is listed in `loop.writable_scopes`); a
narration edit (`[NARRATION]`, `fix_scope: narrative`) while the spec is
`narrative_locked`; a match on `loop.fixed_surfaces`; or a fix a fixer declined
(`python -m scripts.ddd.floor decline <run_dir> --match "<text>" --reason
"<where the fix lives>"`, recorded in `out_of_scope.json`).

**Upload gate.** `state.scene_filter is not None` means this is a
partial run — `/canopy:ddd-upload` MUST refuse to upload it. A
feature is only uploadable when convergence has been demonstrated
against the full spec.

### Step 5 — Report + auto_iterate signal

Step 4's `assemble` already computed the signal through
`run_pipeline.compute_auto_iterate` — the single source of truth; never
re-implement the decision tree. What it does, in order:

- **normalizes findings** (`finding_class`): an ACCURACY finding is forced
  `mechanical`; only STRATEGY findings can open the concept gate;
- gives every finding a stable `finding_id` (a re-worded finding keeps its id)
  and stamps its `edit_scope` (in/out, with the reason, owner and issue);
- builds the **per-cell floor** (`state.cell_floor`, `scripts.ddd.floor`): a
  cell below the bar whose findings are ALL out of scope is **PINNED** —
  reported (owner, issue, finding) and parked out of the workable objective;
  every other cell is workable. Both the true score and the workable score are
  recorded; convergence still reads the true score;
- scores the last batch's predictions (`scripts.ddd.predict`) against the cells
  re-judged this pass, into `state.prediction_calibration`;
- records a **progress point** — gating score, workable score, open (non-DEFER)
  findings, mean concept cell, confirmed caps (pinned caps excluded) — in
  `state.progress_history`;
- decides:

```
any decision from an inner-loop or
  concept-only pass                        -> checkpoint  (land the batches; full pass on the deploy target decides;
                                              stop_out_of_scope, stop_prediction_failed and a STALL
                                              are exempt unless scenes were held)
converged on an INCREMENTAL pass           -> confirm_full  (full re-render + full judge, no fixes)
converged on a full pass                   -> stop_done / stop_partial
every re-judged cell the last batch
  predicted to move stayed in the band     -> stop_prediction_failed  (terminal: stopped_prediction_failed)
a cell is pinned and no workable cell
  below the bar has in-scope work left     -> stop_out_of_scope  (terminal: blocked_out_of_scope)
  (pinned cells alone do NOT stop the run: the loop keeps fixing the workable ones)
STRATEGY redesign + mechanical pending,
  first deferral or last pass progressed   -> continue  (gate deferred)
a STRATEGY finding + mechanical work on
  scenes it does NOT touch, still progressing -> park_and_continue (post the gate, park its scenes)
every strategy finding on a parked scene   -> continue while unparked work remains
a STRATEGY CONCEPT/redesign finding        -> stop_concept_change
FLAT: `loop.plateau_rounds` (3) full judges
  with neither the score nor the open
  backlog improving (findings may churn)   -> stop_max_iter   (a DIRECTION question)
STALLED: no progress signal improved
  across the last 2 iterations (an open-
  findings fall within 15% of the best
  count is a trickle, not progress)        -> stop_max_iter   (checked BEFORE pending mechanical work)
mechanical pending, no plateau, under cap  -> continue
  ...but backlog mode + deploy_gate + no
  inner_loop (nor `off` + a reason)        -> stop_inner_loop_required
identical findings + no progress           -> stop_max_iter  (plateau)
hard-cap backstop                          -> stop_max_iter
any options/redesign left                  -> stop_unclear
```

A `continue` with workable work says `PREDICT FIRST`: before the fixers run,
`python -m scripts.ddd.predict declare <run_id> --batch <items.json>` (one item
per batch finding: `finding_id, scene, dimension, in_scope, from, expected_to`).
Exit 3 means no workable cell is predicted to improve: the decision becomes
`stop_no_predicted_gain` (sealed; terminal `stopped_no_predicted_gain`) and the
fixers do not run. `target plan` / `judge_scope plan` / `judge_gate check` refuse
the next pass until the batch is declared (or `decision override` says why not).
Every stop, and every pass with a pinned cell, writes `blocked_report.json` and
`assemble` prints its summary — what is blocked and by whom, what improved, and
predicted vs actual (`python -m scripts.ddd.predict report <run_id>` reprints it).

- **before any gate-opening or terminal action** (`stop_concept_change`,
  `stop_max_iter`, `stop_unclear`, `park_and_continue`): if a confirmed cap
  (`distribution.capping_cells`, confirmed ≤ 2) carries only mechanical
  RECIPE-scope findings (`scripts.ddd.fix_scope` — explicit `fix_scope: recipe`,
  a `[SCRIPTING]` tag, or `motion_friction` phrased as recorder actions),
  returns **`rejudge_scenes`** instead, records `state.recipe_rejudge`, and
  leaves no progress point behind. Fix the recipe, re-render, re-plan the
  judge scope (unchanged scenes reuse), re-judge, and re-run Step 4 for the
  SAME iteration. It fires once per iteration (M17);
- `terminal_status: diverging` needs the floor AND the mean cell AND the open
  findings to fall beyond their noise bands on the last step
  (`progress.declined`) — one capped cell is not a decline;
- on `continue` (`loop.floor_first`, default on), the in-scope findings on the
  gating floor are stamped `floor: true`, ordered FIRST in `state.findings`, and
  listed at the head of the reason (`FLOOR FIRST — ...`): the batch must fix
  them before anything else;
- on `continue`, sets `state.loop_mode` (chosen on full passes: `backlog` when
  open findings ≥ `loop.backlog_min_findings`, default 8, else `polish`, unless
  the config pins one) and `state.next_judge_full` for Step 2f.

**Why stall reads four signals, not the floor.** The gating score is a minimum
over ~70 cells and can sit pinned while the mean cell rises and open findings
fall; a floor-only stall would stop real progress. A pinned floor with a
shrinking backlog keeps going, and a run where nothing improves stops.

**A trickle is not a shrinking backlog.** The judges find new nits as old ones
are fixed, so open findings can fall 1–3 per iteration while the mean cell and
the capped cells do not move. An open-findings fall counts only when it exceeds
`progress.TRICKLE_FRACTION` (15%) of the best count so far (below ~7 findings
every fix still counts). It is not filtered by severity: most concept findings
are `low`, so a severity filter would leave the signal almost empty.

**Two things the score alone cannot tell you, both folded in:**

- **The noise band.** Per-cell judge variance is ±1 on byte-identical frames, so a
  move smaller than `denoise.NOISE_BAND` (0.5) is not evidence of improvement OR
  of regression. Reading noise as either records a round of real fixes
  as a stall.
- **The finding plateau.** Two iterations producing an identical
  finding-fingerprint set with no real score move means the loop is re-deriving,
  not progressing. Unlike the score, this signal does not wobble: the judge's
  number for a cell moves; the defect it names does not.

> **Why this is a function call, not inline logic.** The trajectory-gating decision
> (progress-aware loop, not a raw `MAX_ITERATIONS=3` count) lives in ONE place —
> `run_pipeline.compute_auto_iterate`, which is unit-tested. Re-implementing it in
> this SKILL would drift from the code. A raw count stops good runs mid-progress
> and is blind to regressions; trajectory-gating keeps looping while the score
> improves and stops the instant it stalls or regresses.

`assemble` has already stamped `auto_iterate_next_action`, `auto_iterate_reason`
and **`state.terminal_status`** — `converged_clean` |
`converged_with_open_questions` | `stopped_not_converged` | `diverging` |
`running`. Report it: "converged, good", "converged, still failing" and
"diverging" are genuinely different endings and must never print the same.
Every verdict line comes from `run_pipeline.format_verdict_line` (the
`assemble` output already uses it) — a capped verdict renders as
`4.0/5 (pass — capped from 4.8, not live-state verified)`, never as a bare
`4.0/5`. Print the summary:

```
DDD Run — <run_id>
══════════════════════════════════════
  Spec: <unified_spec>
  Scope: --scene <selector> → rendered scenes <indices> of <total>      # only if filtered
  Run dir: <run_dir>
  Hosted deck (iter <N>): <DECK_URL>                                    # NEW — from Step 2b
  Hosted clip (iter <N>): <CLIP_URL>                                    # NEW — only if recorded

  Concept judge:       <concept_line>
  User-artifact judge: <user_line>
  Advisory:            <kind>: <advisory_lines[kind]>                   # one line per extra verdict, if any

  Judge pass: FULL | incremental (<n> re-judged, <m> reused)            # from assemble
  Progress:   score <s>  open findings <f>  mean cell <m>  confirmed caps <c>   # vs last iteration
  Loop mode:  backlog | polish   (next judge: full | incremental)

  Rubric:     <source> — <n>/<m> criteria passing                      # the run's target rubric
  Convergence (filtered): YES | NO                                      # "filtered" tag if partial

  Auto-iterate: <action>  (<reason>)                                    # NEW
  Termination:  <terminal_status>                                       # NEW

  Top findings (<N> total):
    [PRODUCT mechanical]  Scene N: <detail>     <DECK_URL>#scene-<N>    # deep-link per finding
    [CONCEPT options]     Scene M: <detail>     <DECK_URL>#scene-<M>
    [RESEARCH mechanical] Scene K: <detail>     <DECK_URL>#scene-<K>
    [DEFER ]              Scene J: <detail>     <DECK_URL>#scene-<J>
    ...

  run_state.yaml updated → phase: judged
```

Each finding's deep-link uses the hosted deck URL from Step 2b plus the
`#scene-<N>` anchor for the scene the finding is about. If Step 2b's
upload failed (no entry in `state.iteration_decks[state.iteration]`),
drop the deep-link column and print a one-line note above the findings
table explaining the upload failure — never substitute a `file://` path.

The per-finding tag in the listing is `[<route> <fix_kind>]` so the reader
can see at a glance which findings the orchestrator will auto-apply
(`mechanical`) vs which need attention (`options`/`redesign`/DEFER).

**Tail messages by `auto_iterate_next_action`:**

- `stop_done` — "Both judges passed. Run is converged — proceed to promotion."
- `stop_partial` — "Filtered scope passed. Drop `--scene` and re-fire for promotion."
- `stop_concept_change` — "Strategy finding present (the artifact, not the wording, is wrong) — surface to user via canopy-web review surface." Deferred once if `mechanical` findings are still pending, so the user judges direction over a clean artifact rather than one with known defects.
- `stop_unclear` — "Findings with `options`/`redesign` fix_kind block auto-iteration. List them and ask the user to pick or redesign."
- `stop_max_iter` — "Loop stopped making progress (stall, plateau, flat score, or backstop). Stop and surface remaining findings." On a `FLAT:` reason, put its direction question to the owner with the open cells it lists: which matter for this narrative, which are non-blocking.
- `stop_out_of_scope` — "Nothing in the loop's edit scope can move a cell below the bar; the pinned cells are held by findings this loop may not fix (data, registry, a configured fixed surface, a locked narration, a deferred or declined fix). Report the blocked summary: each pinned cell, its finding, owner and issue." Terminal; `terminal_status: blocked_out_of_scope`.
- `stop_no_predicted_gain` — "The declared batch predicts no workable cell above its current value. The fixers were not run. Report the blocked summary." Terminal; set by `predict declare`.
- `stop_prediction_failed` — "Every re-judged cell the last batch predicted to move stayed within the noise band. Report predicted vs actual (`blocked_report.json` `calibration_rows`)." Terminal.
- `continue` with `PINNED:` — the listed cells are parked (reported, not batched); the batch works the workable cells. With `PREDICT FIRST:` — declare the batch (`predict declare`) before any fixer runs.
- `stop_inner_loop_required` — "A backlog loop on a repo with a `deploy_gate` and no `inner_loop:`. Configure `inner_loop` (or `inner_loop: off` + `inner_loop_off_reason`) in `.canopy/ddd/config.yaml`, `decision override --reason`, then proceed as the quoted `continue`." See the agent's section of the same name.
- `continue` — "Apply ALL mechanical findings as ONE batch (one PR, one deploy; parallel fixers fine), record the merge SHA (`judge_gate set-fix-sha`), `decision bump`, and re-fire `/canopy:ddd-run`." In backlog mode the next judge pass is incremental unless `next_judge_full`. If the reason says **RECIPE-ONLY**, there is no PR, CI, deploy or `set-fix-sha`: edit the recipe/spec locally and re-fire.
- `confirm_full` — "An incremental pass would converge. Re-fire `/canopy:ddd-run` with no fixes; `next_judge_full` is set, so every scene and the arc are judged fresh. Only that pass can return `stop_done`."

**Unattended runs never wait on a stuck stop.** With no human in the loop
(`gates.is_unattended()`), every stuck stop is terminal: upload the `--stuck`
package, report `terminal_status` plus the open strategy findings, and finish.
Resolve any gate through `scripts.ddd.gates.resolve(...)`, which returns the
gate's declared no-human default (`concept_change` → `defer`,
`external_release` → `hold`) instead of polling for a click nobody will make.

### Step 5b — review_mode gate (human mode posts a findings review instead of auto-applying)

The spec's optional **`review_mode`** key (`UnifiedSpec.review_mode`,
default `autonomous`) decides what happens to PRODUCT findings after the
report. Check it before acting on `auto_iterate_next_action`:

```bash
_CANOPY_PLUGIN="$(python3 -c "import json,os; d=json.load(open(os.path.expanduser('~/.claude/plugins/installed_plugins.json'))); print(d['plugins']['canopy@canopy'][0]['installPath'])")"
DDD_REPO="$(bash "$_CANOPY_PLUGIN/scripts/canopy-runtime.sh")" || { echo "ERROR: canopy runtime not found — run /canopy:update"; exit 1; }
UNIFIED_SPEC_ABS="$(realpath <unified_spec>)"
(cd "$DDD_REPO" && uv run python -m scripts.ddd.findings_review mode "$UNIFIED_SPEC_ABS")
# prints: autonomous | human
```

- **`autonomous`** (default): proceed exactly as the tail messages above say —
  `continue` auto-applies mechanical PRODUCT findings and re-fires.
- **`human`**: do NOT auto-apply ANY PRODUCT finding (mechanical included).
  When the run did not converge and PRODUCT findings exist, post the
  **product-findings review** instead and stop the loop until it resolves:

  ```bash
  _CANOPY_PLUGIN="$(python3 -c "import json,os; d=json.load(open(os.path.expanduser('~/.claude/plugins/installed_plugins.json'))); print(d['plugins']['canopy@canopy'][0]['installPath'])")"
  DDD_REPO="$(bash "$_CANOPY_PLUGIN/scripts/canopy-runtime.sh")" || { echo "ERROR: canopy runtime not found — run /canopy:update"; exit 1; }
  (cd "$DDD_REPO" && uv run python -m scripts.ddd.findings_review post "<run_id>")
  ```

  It clusters PRODUCT findings (concept `design_findings.json` + user-artifact
  dimension findings), attaches per-cluster evidence deep-links — the Step 2b
  deck URL with `#scene-<N>` and the clip URL with `#t=<seconds>` (the scene's
  start offset from `run-report.json`'s per-scene timings) — posts ONE
  `gate: product_findings` review, and stamps `findings_review_id` /
  `findings_review_url` onto run_state. Then present the single review URL +
  a compact summary table in chat and follow
  `skills/ddd-findings-review/SKILL.md` (await → `apply` → route the
  implement/skip/defer selection). CONCEPT / RESEARCH / DEFER findings keep
  their standard routing in either mode.

### Always link findings when you surface them to the user — gate or no gate

The `findings_review post` machinery above ONLY fires for `review_mode: human`
AND ONLY clusters PRODUCT findings. But the rule it encodes is universal:
**any time you present findings, judge verdicts, or a "fix vs pause" decision to
the user — including in autonomous mode, when the blocker is a CONCEPT / USER
`visual_polish` score the gate skips, or when you are just reporting in chat —
give per-finding deep-links the user can click to SEE the finding. Never a
link-less prose / markdown table of findings.** A findings table the user cannot
click into is the exact failure this gate exists to prevent (no hand-written
chat tables, no scrubbing the clip).

When the auto-gate does not post, build the links by hand:

- **Video moment** — `<canopy-base>/w/<id>#t=<int_seconds>`, the scene's start
  offset in the UPLOADED video. Compute it from the cumulative `seconds` of the
  explainer beats in `/tmp/ddd/vo-<slug>/explainer_spec.yaml` — NOT the raw
  clip's `run-report` offsets, which differ after de-dwelling + VO. For a moment
  that happens late in a long `pace: teach` beat (e.g. a popover that opens near
  the end), offset INTO the beat; don't just link its start.
- **Deck still** — `<DECK_URL>#scene-<N>` when a Step 2b deck exists.
- Plus the `/ddd/<slug>` run page for the whole thing.

## Output files

| File | Producer | Notes |
|------|----------|-------|
| `<run_dir>/snapshots/scene_<N>_visual.json` | walkthrough recorder | Geometry + colour of the judged frame; input to the visual_geometry lens |
| `<run_dir>/verdict-concept.yaml` | ddd-concept-eval | Concept judge verdict |
| `<run_dir>/design_findings.json` | ddd-concept-eval | Tagged design findings |
| `<run_dir>/verdict-user.yaml` | canopy:visual-judge (user-artifact) | User-artifact judge verdict |
| `<run_dir>/run_state.yaml` | assemble_run_state + save | phase=judged, verdict paths (gating pair + any extras), findings |
| `<run_dir>/verdict-timing.json` / `verdict-video.json` / `verdict-why.yaml` / `verdict-actionability.yaml` | other DDD skills (optional) | Advisory verdicts — discovered by Step 4 when present, recorded + reported, never convergence-blocking |
| `<run_dir>/judge-scope.json` | `judge_scope plan` (Step 2f) | full vs incremental; `rejudge` / `reuse` scene lists; whether the arc re-runs |
| `<run_dir>/judge-cache/` | `judge_scope record` (via `assemble --spec`) | Ledger of the last judged iteration: per-scene input fingerprints, sealed concept + arc passes, verdicts — the source of reused cells |
| `<run_dir>/gaps.json` | `ddd-gap-walk` (before the first render) | Scenes whose claims the product cannot show yet |
