---
name: review-qualify
description: >
  What a reviewing or routing agent adds to the one qualify gate (which lives in `canopy:brain-learn`
  §3): the already-fixed check against source, what was not read, severity, the validator,
  visibility gaps. Default is "not a finding": no quote, no finding. Use before reporting or routing
  any finding, in or outside a learning run.
---

# Qualify — default is "not a finding"

Part of canopy's `canopy:review-*` set. **The gate itself lives in one place: `canopy:brain-learn`
§3 "Qualify, then emit"** (a real quote at a real position, it fits the lens and its "don't emit
when" does not apply, repetition or cost, proven vs inferred said out loud, one finding per problem
with every session's evidence, check the open and dismissed findings first). A learning run applies
it there and the brain enforces the rest (quote grounding, fold by key, dismissals). Outside a run (a
step-up read, a dry run, a coaching pass, an asked review) apply the same gate: read
`canopy:brain-learn` §3 and treat a message number or timestamp as the position. Do not restate it
here. For a coach, the lens is the habit list in use (`canopy:coach` § What may be coached): a
candidate that fits no habit is dropped or turned into a question.

What this skill adds, because `canopy:brain-learn` cannot do it (a run reads no repo, so every
finding says `not_checked`) and whoever ROUTES a finding must:

1. **Already-fixed check, run against SOURCE**, before anything is filed or built. Look at the target
   repo's current `main`, recent merges and open PRs and issues (`gh pr list --search`,
   `gh issue list --search`, `git log`), not the deployed behaviour, which lags. `gh` text search is
   weak: also search by file path or error string (`gh search prs --repo … "<string>"`,
   `gh search issues --repo … "<string>"`, `git log -S"<string>" --oneline`), and say how many queries
   you ran and what they showed. "Merged" is not "live": check the deploy and the runner's code
   version. Fixed but not deployed becomes "deploy/update X" (an admin call), not "build X". Already a
   board card, issue or open brain finding: link it and add the evidence, never a second. (A coaching
   turn reads source and docs for this check; it files nothing, `canopy:coach` § rules.)
2. **What was NOT read.** A truncated or partial read caps confidence; say so. A partial transcript
   is never the ground for a coaching suggestion.
3. **Severity** as `canopy:brain-learn` defines it (`high` / `medium` / `low`). Two solid findings
   beat six.
4. **Agent invariants** go through the shared validator: `canopy agent-review --qualify-file
   <findings.yaml>`. Never hand-edit a finding to pass it.
5. **A visibility gap is the finding.** If canopy's records cannot prove the cause, the fix is the
   logging that would have, shipped in the same pass.
