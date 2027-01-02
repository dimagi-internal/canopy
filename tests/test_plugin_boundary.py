"""Architecture boundary test for the canopy plugin's `orchestrator` package.

Same one-way invariant as canopy-web (see src/orchestrator/TIERS.md): FRAMEWORK
modules (the generic, agent-agnostic agent-runtime substrate) must never import
PRODUCT modules (canopy's own self-improvement / DDD / portfolio features).
PRODUCT and the orchestration HUBS may import framework freely.

Unlike canopy-web (separate Django apps) the plugin is one importable package, so
the tiers are per-module. Pure stdlib `ast` — no new dependency.

Failing? Either move the product import out of the framework module, or — if you
added a genuine new orchestration hub — add it to HUBS here and in TIERS.md with a
reason. Don't relabel a module just to pass.
"""
from __future__ import annotations

import pytest
import ast
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
PKG = ROOT / "src" / "orchestrator"

# ── Tiers (canonical copy lives in src/orchestrator/TIERS.md; keep in sync) ─────
FRAMEWORK = {
    "agent_bootstrap", "file_lock", "agent_definition", "agent_definition_cli", "definition_tests", "agent_materialize", "agent_env_file", "gog_home", "agent_instance", "agent_prepare", "agent_cli", "agent_client", "agent_handoff", "agent_coverage", "agent_landscape", "agent_doctor", "agent_facts", "dependency_health", "agent_email", "caller", "chat_files", "agent_gdoc", "agent_gslides", "gdoc_email_blocks", "gdoc_review", "gdoc_suggest", "review_receipt", "agent_health", "agent_web", "canopy_web", "canopy_web_routes", "trial",
    "inbox_filters", "inbox_rules",
    "capture", "transcripts", "scanner", "circuit_breaker", "rate_limiter",
    "scheduler", "paths", "repo_map", "repo_paths", "repo_evidence",
    "skill_budget", "skill_catalog", "skill_runner", "run_log",
    "version_bump", "version", "doctor", "agent_review", "structure_drift",
    "eval_cli", "eval_rubric", "turn_synthesis", "session_upload", "fleet_align",
    "decide_guard_prompt", "decide_guard_cli", "closeout", "closeout_cli", "ci_cli", "ci_gates", "ci_health", "ci_failing", "ci_speed", "ci_caught",
    "session_sources", "session_liveness", "work_cursor", "kb_engine", "kb_cli", "kb_remote", "kb_mcp", "agent_dispatch", "dispatch_overlap", "same_change", "agent_ask", "llm_output",
    "project_dispatch", "project_cli", "project_audit", "project_folder", "task_folder", "runner_cli", "secret_cli", "people_cli", "act_as_cli", "slack_ingest_cli", "aws_cli", "aws_sealed", "agent_cred_cli", "cred_cli", "cred_resolve", "local_cli", "agent_use", "private_runner_session", "device_key", "device_key_aws", "device_key_kms", "device_key_tpm", "runner_session", "machine_login", "turn_agent_token", "vault_cli", "vault_zk", "vault_zk_cli", "vault_mint", "vault_mint_cli", "vault_keeper", "fleet_vouch", "vault_record", "fleet_approve_cli", "connections", "google_account", "google_mint", "workspace_cli", "onepassword",
    "provenance", "session_ownership", "session_ops",
    "huddle", "huddle_store", "huddle_cli", "checkin_cli", "huddle_types", "thread", "thread_cli", "turn_cli", "stop_cli", "rails_cli", "wait_cli", "long_cli", "pr_view_cli", "queue_cli", "restack", "deploy_cli", "runner_pin", "screenshot_cli", "app_cli", "app_folder", "agent_request_work", "cli_guesses",
}
# Orchestration hubs / composition roots — wire product features into the CLI, the
# improvement pipeline, and the web server. Allowed to import product (like
# canopy-web's `api` app). Kept deliberately small.
HUBS = {"cli", "pipeline", "server"}
PRODUCT = {
    "analyzer", "proposer", "reviewer", "briefing", "observations", "proposals",
    "campaigns", "tracker", "labels", "patterns", "router", "digest", "harvest", "project_history",
    "shareout", "openclaw_harvest",
    "issue_origin", "verify_findings", "corpus", "test_audit", "prompts",
    "coach_cli", "coach_canopy", "coach_sessions", "coach_ledger", "coach_friction",
}


def _imported_orchestrator_modules(path: pathlib.Path) -> set[str]:
    """Submodules of `orchestrator` that this file imports."""
    tree = ast.parse(path.read_text(), filename=str(path))
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module == "orchestrator":
                out.update(a.name for a in node.names)          # from orchestrator import X
            elif node.module.startswith("orchestrator."):
                out.add(node.module.split(".")[1])              # from orchestrator.X import ...
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("orchestrator."):
                    out.add(alias.name.split(".")[1])           # import orchestrator.X
    return out


def _code_modules() -> set[str]:
    """Every importable top-level module / subpackage of orchestrator (sans __init__)."""
    mods = {p.stem for p in PKG.glob("*.py") if p.stem != "__init__"}
    mods |= {p.name for p in PKG.iterdir() if p.is_dir() and (p / "__init__.py").exists()}
    return mods


def test_framework_modules_do_not_import_product() -> None:
    violations: list[str] = []
    for mod in sorted(FRAMEWORK):
        path = PKG / f"{mod}.py"
        if not path.exists():  # framework subpackages are all single modules today
            continue
        leaked = _imported_orchestrator_modules(path) & PRODUCT
        if leaked:
            violations.append(f"{mod}.py imports product module(s) {sorted(leaked)}")
    assert not violations, (
        "FRAMEWORK modules must not import PRODUCT modules (see src/orchestrator/TIERS.md):\n  "
        + "\n  ".join(violations)
    )


def test_every_orchestrator_module_is_tiered() -> None:
    """A new module can't dodge the boundary — it must be tiered explicitly."""
    assert FRAMEWORK.isdisjoint(PRODUCT) and FRAMEWORK.isdisjoint(HUBS) and PRODUCT.isdisjoint(HUBS)
    untiered = _code_modules() - (FRAMEWORK | HUBS | PRODUCT)
    assert not untiered, (
        f"untiered orchestrator module(s) {sorted(untiered)} — add each to "
        "FRAMEWORK / HUBS / PRODUCT here and in src/orchestrator/TIERS.md"
    )
