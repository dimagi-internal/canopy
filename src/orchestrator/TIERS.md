# orchestrator tiers — the framework/product boundary

> Wave 0 of the framework harvest. The canopy plugin is "Canopy the framework"
> seen from the plugin side; this doc makes its framework/product split **legible**
> and `tests/test_plugin_boundary.py` makes it **enforced**.

## The invariant

> **FRAMEWORK code never imports PRODUCT code. PRODUCT (and the orchestration
> HUBS) import FRAMEWORK freely.**

- **FRAMEWORK** = the generic, *agent-agnostic* agent-runtime substrate: the
  canopy-web client, agent scaffolding, session/transcript capture + discovery,
  scheduling/safety infra, provisioning, version/structure tooling.
  (Agent scaffolding itself — `create_agent`/`AgentSpec`/`templates()` — moved out
  of this tiering entirely: it's the standalone `canopy-agent-factory` package at
  `packages/canopy_agent_factory/`, a real dependency rather than an orchestrator
  submodule, so it carries no tier here.)
  Any agent could reuse these.
- **PRODUCT** = canopy's *own* features: the self-improvement brain (analyze →
  propose → review), DDD/narrative, walkthrough/portfolio/PM. Bespoke to canopy.

Unlike canopy-web (separate Django apps), the plugin is a single importable
package, so the tiers are **per-module**. The boundary is a *direction, not a
wall* — we do not split `orchestrator/` into `framework/` and `product/`
subpackages (the design doc forbids that decomposition); we hold the arrow and
enforce it.

## Tiers

**FRAMEWORK** (agent-runtime substrate — must not import product):
`agent_bootstrap` · `agent_definition` · `agent_definition_cli` · `definition_tests` · `agent_materialize` · `agent_env_file` · `gog_home` · `agent_instance` · `agent_prepare` · `agent_cli` · `agent_client` · `agent_handoff` · `agent_coverage` · `agent_landscape` · `agent_doctor` · `agent_facts` · `dependency_health` · `agent_email` · `caller` · `chat_files` · `agent_gdoc` · `agent_gslides` · `gdoc_email_blocks` · `gdoc_review` · `gdoc_suggest` · `review_receipt` · `agent_web` · `canopy_web` · `canopy_web_routes` · `trial` ·
`inbox_filters` · `inbox_rules` · `capture` · `transcripts` · `scanner` · `circuit_breaker` · `rate_limiter` ·
`scheduler` · `paths` · `repo_map` · `repo_paths` · `repo_evidence` ·
`skill_budget` · `skill_catalog` · `skill_runner` · `run_log` ·
`version_bump` · `version` · `doctor` · `agent_review` · `structure_drift` · `eval_cli` ·
`eval_rubric` · `turn_synthesis` · `session_upload` · `fleet_align` · `session_sources` ·
`session_liveness` ·
`work_cursor` · `file_lock` · `kb_engine` · `kb_cli` · `kb_mcp` · `agent_dispatch` · `dispatch_overlap` · `same_change` · `agent_ask` · `project_dispatch` · `project_cli` · `project_audit` · `project_folder` · `task_folder` · `runner_cli` · `secret_cli` · `people_cli` · `act_as_cli` · `machine_login` · `slack_ingest_cli` · `aws_cli` · `aws_sealed` · `agent_cred_cli` · `cred_cli` · `cred_resolve` · `local_cli` · `agent_use` · `private_runner_session` · `device_key` · `device_key_aws` · `device_key_kms` · `device_key_tpm` · `runner_session` · `vault_cli` · `vault_zk` · `vault_zk_cli` · `vault_mint` · `vault_mint_cli` · `vault_keeper` · `fleet_vouch` · `vault_record` · `fleet_approve_cli` · `connections` · `google_account` · `google_mint` · `workspace_cli` · `onepassword` ·
`llm_output` · `decide_guard_prompt` · `decide_guard_cli` · `closeout` · `closeout_cli` · `ci_cli` · `ci_gates` · `ci_health` · `ci_failing` · `ci_speed` · `ci_caught` · `provenance` · `session_ownership` · `session_ops` ·
`huddle` · `huddle_store` · `huddle_cli` · `checkin_cli` · `huddle_types` · `thread` · `thread_cli` · `turn_cli` · `stop_cli` · `rails_cli` · `wait_cli` · `long_cli` · `pr_view_cli` · `queue_cli` · `restack` · `deploy_cli` · `runner_pin` · `screenshot_cli` · `app_cli` · `app_folder` · `agent_request_work` · `cli_guesses`

**HUBS** (orchestration / composition roots — wire product into the CLI, the
improvement pipeline, and the web server; allowed to import product, like
canopy-web's `api` app):
`cli` · `pipeline` · `server`

**PRODUCT** (canopy's own features — may import framework):
`analyzer` · `proposer` · `reviewer` · `briefing` · `observations` · `proposals` ·
`campaigns` · `tracker` · `labels` · `patterns` · `router` · `digest` · `harvest` ·
`project_history` ·
`shareout` · `openclaw_harvest` ·
`issue_origin` · `verify_findings` · `corpus` · `test_audit` · `prompts` ·
`coach_cli` · `coach_canopy` · `coach_sessions` · `coach_ledger` · `coach_friction`

> `turn_synthesis` was re-tiered PRODUCT → FRAMEWORK: it's a generic,
> dependency-free transcript reducer (stdlib only, no product imports) — the
> agent-agnostic substrate shared by share-session, harvest, and now
> `session_upload` (the packageable transcript uploader behind `canopy agent turn`).

> `session_sources` is FRAMEWORK: the typed, N-source seam for enumerating
> readable session-transcript corpora: `local` (`/Users/*/.claude/projects`, or
> the current user's own home on a Linux box) and `canopy-web` (an agent's turn
> transcripts fetched from canopy-web into `~/.claude/canopy/session-cache/`, so
> cloud-runner turns are reviewable from anywhere). `agent_coverage` (framework) depends on
> it directly; `harvest` (product) now delegates its `user_session_roots` to it
> too, so the `/Users/*/.claude/projects` glob lives in exactly one place.

> `session_liveness` is FRAMEWORK: the generic "is this session still being
> written to?" probe. Agent-agnostic and stdlib-only; it exists so a checklist
> verdict is never passed over a turn that has not finished (canopy#593), and it
> mirrors `plugins/canopy/scripts/live-turns.sh` so the fleet's duplicate check and
> its self-review cannot drift apart about what "live" means.
>
> `llm_output` is FRAMEWORK: the one parser that turns a `claude -p` answer into
> the YAML list the prompt asked for. It replaces five copy-pasted implementations
> (`agent_review`, `analyzer`, `proposer`, `verify_findings`, `harvest`) that each
> stripped a code fence only when the response *started* with one — so a model that
> wrote a sentence before its block had its verdict discarded (canopy#487). Both
> tiers parse LLM output, so the helper has to sit below the boundary.

> `work_cursor` is FRAMEWORK: the generic "what have I already processed?"
> watermark for any skill that runs on a cadence. It replaces four ad-hoc
> implementations (`ada/bin/ada-run-cursor`, `eva/bin/cos-state`,
> `shareout.resolve_default_range`, and `ada/skills/self-review`'s deliberate
> no-state stance). Pure logic is Drive-free and injectable; `DriveCursorStore`
> reuses `agent_gdoc`'s per-agent identity so it works for any agent without
> per-agent code.

> `huddle` · `huddle_store` · `huddle_cli` · `huddle_types` are FRAMEWORK: a huddle
> (a team of agents syncing, led by one of them) is fleet runtime any team can run, the
> same family as `agent_dispatch` and `work_cursor`. They tag dispatches, read canopy-web
> and write the leader's own Drive — through framework modules only. `thread` · `thread_cli`
> (agent threads: bounded, moderated agent↔agent conversations) are the same family.

Top-level `scripts/` (ddd, narrative, walkthrough), `video-engine/`, and
`plugins/canopy/{skills,commands,agents}/` are all **product** — correct for a
product plugin. The framework substrate is the 30 modules above.

## Enforcement

`tests/test_plugin_boundary.py` (stdlib `ast`, in the normal `uv run pytest` job)
fails if any framework module imports a product module, and if a **new**
`orchestrator` module is left untiered. Keep the tier sets there in sync with this
doc.

> Today every framework module is import-clean — the boundary already holds; this
> just documents + locks it. The only product→framework coupling lives in the 3
> hubs, by design.
