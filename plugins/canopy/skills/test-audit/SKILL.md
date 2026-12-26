---
name: test-audit
description: Runs canopy's test-suite tools, which show where the time goes, plant bugs to see if the tests notice, and prune worthless tests in a PR. Use when asked to "audit tests", "prune dumb tests", "clean up the test suite", "why is the suite slow", or "test-audit".
---

## Preamble (run first)

```bash
_CANOPY_PLUGIN="$(python3 -c "import json,os; d=json.load(open(os.path.expanduser('~/.claude/plugins/installed_plugins.json'))); print(d['plugins']['canopy@canopy'][0]['installPath'])" 2>/dev/null)"
_CANOPY_UPD=$(bash "$_CANOPY_PLUGIN/scripts/canopy-update-check.sh" 2>/dev/null || true)
case "$_CANOPY_UPD" in UPGRADE_AVAILABLE*) echo "$_CANOPY_UPD" ;; esac
```

If output shows `UPGRADE_AVAILABLE <old> <new>`: tell the user "canopy **v{new}** is available (you're on v{old}). Run `/canopy:update` to upgrade." Then continue with the skill — do not block on the upgrade.

# Test audit: the tools

The method (what to ask first, how to judge a test, what to do about what you find) is
`improving-a-test-suite` in the shared `connect/programmer` guide. **Load it first**
(`project_skill`), and come back here to run the tools. Without access to it, work through the four
steps below in order: all four, not only the pruning.

```bash
CANOPY_ROOT="$(bash "$_CANOPY_PLUGIN/scripts/canopy-runtime.sh")" || { echo "ERROR: canopy runtime not found — run /canopy:update"; exit 1; }
canopy() { uv run --project "$CANOPY_ROOT" canopy "$@"; }   # keeps the folder you are standing in
```

## 1. Where the time goes

```bash
canopy test-audit profile -- uv run pytest tests -n 4      # the repo's own pytest command
canopy test-audit profile --read <folder>                   # rows recorded in CI
canopy test-audit profile --vitest-log <saved output>
```

A slow list hides set-up repeated for every test, because it is spread evenly. This adds it up per
fixture. To record in CI, copy the file `--plugin-path` prints onto a throwaway branch, run each
shard with `CANOPY_PROFILE_OUT=<dir> PYTHONPATH=<its folder>` and `-p canopy_suite_profile`, and keep
`<dir>` as an artifact.

## 2. Would the tests notice a bug

```bash
canopy test-audit mutate -- uv run pytest -x -q {tests}                     # lines this branch wrote
canopy test-audit mutate --file <code file> --max 20 -- uv run pytest -x -q {tests}
canopy test-audit mutate --wider "uv run pytest -x -q -n 4 tests" -- uv run pytest -x -q {tests}   # before calling one a gap
```

Python only. `{tests}` is every test file that names the module; with fewer, a good suite looks bad.
It changes the file in place and puts it back, so use a worktree nobody else is working in.

## 3. What failures turn out to be

`canopy ci caught <owner>/<repo>`, and with `--tests` which tests failed, most noise first.

## 4. Which tests are not worth keeping

### Collect

```bash
canopy test-audit collect .
```

Add `--reruns 2` if the user mentions flaky tests. Add
`--framework=vitest` if auto-detection picked the wrong backend.

**A suite too big to run where you are: take runtime from CI (`--junit`).**
The runner is one serial `pytest` capped at 10 minutes. A suite CI shards
across machines (canopy-web: ~19k tests, three 4-vCPU jobs) cannot finish
that way, least of all on a shared fleet box, and the audit then has no
runtime at all: no slow list, no failing tests. If CI keeps junit XML as
artifacts, pass those instead (pytest only). Give one `--junit` per shard; the
results are merged:

```bash
gh run download <run-id> -R <owner/repo> -p '<junit artifact glob>' -D "$JUNIT_DIR"
canopy test-audit collect . \
  $(for f in "$JUNIT_DIR"/*/*.xml; do printf -- '--junit %s ' "$f"; done)
```

Tests CI does not run in those jobs (a repo's separately-run sub-suites) keep
`runtime: null`: count them before reading "no runtime" as a finding.
`--no-run` (static only) is the last resort; it loses flakiness,
env-fragility and every speed signal.

**The stamp dir is written inside the repo** (`.canopy/test-audits/<stamp>/`).
Its `corpus.yaml` holds every test's source, tens of thousands of lines, and a
repo guard that walks the tree scans it too: canopy-web's code-text guard
failed on one. Move the stamp dir out, or don't run the repo's tests while it
is there, and never `git add` it.

The CLI prints `stamp_dir:`, `corpus:`, and `framework:` paths. Note them —
the framework decides what `apply` does.

**Non-conventional repo layouts (`--source-roots`).** The architecture pass
defaults to scanning `src/`, `lib/`, `app/`, `source/` for source modules.
Many real projects don't fit that shape — ACE has `lib/ mcp/ skills/ agents/
commands/ hooks/ scripts/ templates/`; CommCare Connect has its app-specific
layout. If the project has top-level dirs containing source code that aren't
in the defaults, pass them explicitly:

```bash
canopy test-audit collect . \
  --source-roots=lib,mcp,scripts
```

How to decide: `ls -d */ | grep -v -E '^(node_modules|dist|build|coverage|\.|test|tests|docs|migrations|fixtures)/'`
and inspect `package.json`'s `workspaces`/`exports`/`main` fields. Pass every
dir that contains code you'd expect to have tests for. Skip prompt-only dirs
(`skills/`, `agents/`, `commands/`) here: see "What has no test at all".

After collection, sanity-check: if `architecture.modules` in `corpus.yaml`
is empty or has fewer entries than `ls lib/*.ts | wc -l` suggests, the scan
missed the layout — re-collect with explicit `--source-roots`.

Pytest and vitest are supported, and the collector picks whichever has more tests. **Check
`test_count` against what you expect**: a wrong pick is silent.

**Known faults in the data:**

- **`static.has_real_assertion`**: a static scan can mis-flag tests whose `expect()`
  args nest parens (e.g. `expect(obj.has('x')).toBe(true)`) or use
  `expect(...).rejects.toThrow()`. If the field's `false` count looks
  implausibly high, ignore the flag and read the body.
- **`runtime: null` on every test (vitest)**: the runtime pass did not
  parse the runner's output. The `investigate` verdict and `env-fragile`
  special case can't fire when runtime is null suite-wide — re-collect
  with a current canopy or skip those verdicts for the run.
- **Pytest: an `assert`-line scan undercounts verification.** `pytest.raises`,
  `mock.assert_called_once_with(...)`, `assert_not_called()`, `assertRaises`,
  and a bare call to a function that RAISES on bad input are all real
  assertions that contain no `assert` statement. Tests using them show up as
  "zero assertions" and read as slop until you open them. Treat
  `assertion_count == 0` as *read this*, never as *this is worthless*.
- **Duplicate nodeids**: when two `it(...)` blocks under different
  `describe` parents share the same leaf name, they collapse to the same
  nodeid. Disambiguate in `verdicts.yaml` by suffixing `#L<line>` to the
  nodeid (e.g. `foo.test.ts::handles X#L42`). Don't silently drop one.

### Judge, and write `verdicts.yaml`

Read `corpus.yaml` a file at a time, in your own context: seeing neighbours together is how you find
copies. Each test has its `source`, `static` facts and `runtime`. Past about 2,000 tests, choose what
to read by shape over the whole corpus (no check at all, one check that something exists, bodies that
are the same but for a value, more mocks than checks), and say in the report that you did.

One entry per test, in `<stamp_dir>/verdicts.yaml`:

```yaml
verdicts:
  - nodeid: tests/test_foo.py::test_always_true
    score: 1            # 0-10
    verdict: prune      # keep | refactor | prune | investigate
    reason_code: tautology
    reason: assert True with no behavior under test.
```

- `keep` 7 or more. `refactor` when a better check is clear; also for an empty test under a name that
  states a real rule. `prune` 3 or less, or a copy of a neighbour (name the one to keep).
  `investigate` when a meaningful test fails.
- `reason_code`: `ok`, `tautology`, `no-meaningful-assertion`, `mock-of-cut`, `name-mismatch`,
  `redundant-with-sibling`, `env-fragile`, `unclear-purpose`, `weak-assertion`, `over-mocked`,
  `slow-and-low-value`.
- A test that errors for want of Docker, a module or a connection is `prune` + `env-fragile`: it is
  marked skipped, not deleted.
- **Before you prune a copy, plant the bug it is about** and see the test you keep fail.

### What has no test at all

`architecture` in `corpus.yaml` lists source files without tests, files with more mocks than checks,
and slow tests and files. **Sanity-check these numbers before reporting any of them.** They are derived
from layout heuristics that do not fit every repo, and a wrong one is worse
than a missing one because it reads as a finding. Specifically: if
`untested_modules` is ~100% of `modules`, the scan did not understand the
layout — say so and drop the signal rather than reporting the count. Same if
every `modules[]` entry looks empty: check you are reading the right key
(`module_name`, not `name`) before blaming the collector. And `mock_density`
has `total_mocks`/`total_assertions` but **no** `ratio` field — computing one
yourself is fine, reading a missing key and reporting 0.00 is not.

It sees only code. Where a repo's working parts are prompts (`skills/*/SKILL.md`, `agents/*.md`,
`commands/*.md`) or MCP servers, count by hand which have a test or an eval, name the untested ones
that change something, and say so if they are covered by evals at run time instead.

### Report

`<stamp_dir>/audit-report.md` becomes the PR text, so keep it short: the counts, what is pruned and
why, what to strengthen, what has no test, the time and planted-bug results, and a score out of 10
with the one thing that limits it (the tests there are, what is not covered, or how the suite is
built).

### Apply

By default, open a PR:

```bash
canopy test-audit apply <stamp_dir>
```

Add `--aggressive` only if the user explicitly asks (this also applies
prunes with score 4–6, not just 0–3).

Use `--dry-run` if the user asked for a report-only audit — this plans the
changes without touching files or opening a PR.

**Framework asymmetry — vitest does not delete.** The pytest applier
deletes test functions outright when verdict=prune & score≤3. The vitest
applier does NOT — it only marks `.skip(...)` with an `// audit: <reason>`
comment, even for low-score prunes. Reason: JS/TS deletion needs a real
parser to be safe (regex literals + JSX + nested template strings break
brace counting), and a test-audit applier that occasionally corrupts source
is worse than useless. The audit-report.md still lists deletion candidates
prominently so the user can delete them manually in the same PR.

### Print the summary

The `apply` CLI prints a one-screen summary (counts, branch, PR URL). Just
relay that to the user. Don't paraphrase the audit-report.md — the PR body
IS the report. If `gh` wasn't authenticated, the apply step writes a
`.patch` file instead and prints its path.

For vitest audits, also remind the user: "Deletions are flagged in the PR
body but not auto-applied — delete by hand in the same branch if you agree."

### What the applier touches

The pytest applier only touches a test if:

| Verdict + reason | Action |
|------------------|--------|
| `prune`, env-fragile | `@pytest.mark.skip(reason="audit: ...")` |
| `prune`, score ≤ 3 | `git rm` the test |
| `prune`, score 4–6 | reported only (need `--aggressive`) |
| `refactor` / `investigate` | reported only, never applied |
| `keep` | no action |

The vitest applier:

| Verdict + reason | Action |
|------------------|--------|
| `prune`, env-fragile | `it.skip(...)` + `// audit: ...` comment |
| `prune`, score ≤ 3 | `it.skip(...)` (NOT deletion) — flagged for human in audit-report.md |
| `prune`, score 4–6 | reported only |
| `refactor` / `investigate` | reported only |
| `keep` | no action |

## Rules

- Pytest and vitest only. Other frameworks unsupported.
- Never push to main, never force-push. The applier always opens a PR on
  a fresh branch.
- If `gh` isn't authenticated, the applier writes a patch file — don't
  crash, don't ask the user to install gh.
- Don't dump the full report to chat. The user wants terse output and the
  PR body is the audit.
- If the suite is huge (>1000 tests), batch your reading of corpus.yaml
  by `offset`/`limit` and judge in passes by directory. Still write one
  combined `verdicts.yaml` at the end.
