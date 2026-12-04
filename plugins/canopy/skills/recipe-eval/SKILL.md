---
name: recipe-eval
description: Score one run of a recipe (a list or table an agent produced) against a reference and against the web — recall by group, grounding precision, field provenance and an estimate of how much the reference itself misses. Use inside recipe-iterate, or on its own to compare two AI-made lists. Lists today (CSV with a name column); the contract extends to other outputs.
---

## Preamble (run first)

```bash
_CANOPY_PLUGIN="$(python3 -c "import json,os; d=json.load(open(os.path.expanduser('~/.claude/plugins/installed_plugins.json'))); print(d['plugins']['canopy@canopy'][0]['installPath'])")"
CANOPY_ROOT="$(bash "$_CANOPY_PLUGIN/scripts/canopy-runtime.sh")" || { echo "ERROR: canopy runtime not found — run /canopy:update"; exit 1; }
```

# Recipe eval

A run is judged on four things. Report all four; none of them alone is the score.

| Metric | Question | Tool |
|---|---|---|
| **Recall vs reference** (per group) | Did the run find what the original found? | `score_list` |
| **Grounded rate** | Does each row's source page load and name it? | `verify_rows` |
| **Provenance rate** | Is each key field (an email) on the page cited for it? | `verify_rows` |
| **Universe estimate** | How big is the real set, so how much does the *reference* miss? | `score_list` |

Both scripts are stdlib-only and take CSVs. `score_list` matches rows by normalised name, acronym
and own-domain (shared domains are ignored, so two rows citing one newspaper never pair up);
`verify_rows` fetches with a browser user agent, reads PDFs with `pdftotext` when present and
decodes Cloudflare-protected emails.

```bash
(cd "$CANOPY_ROOT" && uv run python -m scripts.recipe.score_list --run <run.csv> --ref <ref.csv> --filter "Country=<unit>" --json <out.json>)
(cd "$CANOPY_ROOT" && uv run python -m scripts.recipe.verify_rows --csv <run.csv> --out <verdicts.csv>)
```

Defaults fit the outreach-list shape (`Name`, `Tab`, `Website`, `Email or contact channel`,
`Source`, `Email source`); pass `--name-col`, `--group-col`, `--url-cols`, `--src-cols`,
`--email-col` for others.

## Reading the numbers

- **Run the verifier on the reference too.** An AI-made reference has its own error rate; the KC
  tracker's emails were on their cited page for fewer than half of those a script could check,
  while v1 of the recipe's were for 90%. A run below the reference on recall can be above it on
  trust.
- **Low recall + high grounded rate + large universe estimate = the reference is a sample**, not a
  ceiling. Count the run's grounded new rows as gains.
- `name_absent` is a prompt to look, not a verdict: JS-rendered pages, xlsx sources and translated
  names all read as absent. Spot-check five before blaming the run.
- Matching is fuzzy. Read the `matches` list in the JSON once per eval for false pairs (acronym
  initials collide across unrelated organisations) before trusting a recall number.

## Output

Per run: a table of the four metrics by group, the five most suspicious rows (name_absent with an
email, or email_unseen), and one line on what the numbers say about the recipe rather than the run.

When the run is a recipe run on canopy, write each metric as a **verdict on the run**:
`recipes_run_update` (`mcp__plugin_canopy_canopy-web__recipes_run_update`, the run's `ext_id`) with a
step for the eval (`steps: [{key: "eval", title, status: "complete"}]`) and one entry per metric in
`verdicts`:

- `step_key: "eval"`, `kind: "qa"` (a scripted check; `judge` is for a model's judgment).
- `score`: the overall number (recall, grounded rate, provenance rate), or null for the universe
  estimate.
- `criteria`: `{metric: <the recipe's metric key>, by_group: {...}, by_unit: {...}}`, plus the
  reference's own figure where you measured it.
- `rationale`: one line with the counts behind the score ("761 of 863 rows' pages name them; the
  reference scores 0.78 on the same check").

Verdicts are added, never replaced: write each metric once per eval. Put the outputs you scored
(the CSVs, the verdict files) in `artifacts` on the same step when they have a link. The recipe's
page on canopy shows them beside the run.
