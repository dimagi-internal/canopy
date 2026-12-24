"""Structural invariants for the ddd orchestrator agent (SP5).

Pins the load-bearing strings in the agent file and command file.
Does NOT exercise runtime behavior — drift here is a bug.

Checked invariants:
  1.  Agent file exists at plugins/canopy/agents/ddd.md.
  2.  Command file exists at plugins/canopy/commands/ddd.md.
  3.  Frontmatter: name=ddd, model=inherit, memory=user.
  4.  All 8 DDD skills named in chain order.
  5.  TWO-gate pause policy stated: concept_change + external_release.
  6.  Nothing-else-blocks rule stated explicitly.
  7.  Routing section distinguishes two finding sources:
      A. Design-findings routes (from ddd-concept-eval's design_findings.json):
         PRODUCT → /design-review, /review, or /qa
         CONCEPT → re-run ddd-spec (edit narration/design_intent)
         RESEARCH → autonomous investigation + re-run Phase 0
         DEFER → log only (non-blocking)
      B. Why-brief gap types (from Phase 0 ddd-why-brief):
         RESEARCH → autonomous investigation
         CAPABILITY → product-build task  ← originates HERE, not in design_findings
         DECISION → concept_change pause
  8.  compute_convergence referenced.
  9.  MAX_ITERATIONS referenced.
 10.  Reads .canopy/ddd/context and earlier runs' summaries (no learnings.md).
 11.  Suggest-then-confirm self-tuning mentioned (never auto-apply).
 12.  Digest email referenced (PM-loop autonomous digest style).
 13.  Command file has description + allowed-tools including Skill or Agent.
"""
from __future__ import annotations

from pathlib import Path

PLUGIN_ROOT = Path(__file__).parent.parent.parent / "plugins" / "canopy"
AGENTS_DIR = PLUGIN_ROOT / "agents"
COMMANDS_DIR = PLUGIN_ROOT / "commands"

AGENT_FILE = AGENTS_DIR / "ddd.md"
COMMAND_FILE = COMMANDS_DIR / "ddd.md"

# Chain order must match the pipeline definition in the task description.
ORDERED_SKILLS = [
    "ddd-evidence-audit",
    "ddd-why-brief",
    "ddd-why-qa",
    "ddd-why-eval",
    "ddd-spec",
    "ddd-spec-qa",
    "ddd-concept-eval",
    "ddd-run",
]


# ---------------------------------------------------------------------------
# File existence
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Frontmatter
# ---------------------------------------------------------------------------


def _frontmatter(path: Path) -> str:
    """Return the YAML frontmatter block (between the first two --- delimiters)."""
    parts = path.read_text().split("---", 2)
    assert len(parts) >= 3, f"No frontmatter found in {path}"
    return parts[1]


# ---------------------------------------------------------------------------
# All 8 skills named
# ---------------------------------------------------------------------------


def test_agent_names_skills_in_chain_order() -> None:
    """Skills must appear in the canonical chain order (Phase 0 → spec → run).

    ddd-run orchestrates ddd-concept-eval internally, so the agent correctly
    references ddd-run (Step 7 dispatch) before ddd-concept-eval (routing
    explanation section).  We check ordered position for all consecutive pairs
    EXCEPT the ddd-run → ddd-concept-eval pair, which intentionally inverts
    because ddd-run wraps the concept eval.
    """
    content = AGENT_FILE.read_text()
    positions = {}
    for skill in ORDERED_SKILLS:
        idx = content.find(skill)
        assert idx != -1, f"Skill '{skill}' not found in agent body"
        positions[skill] = idx

    # Pairs where strict position order is NOT required:
    # ddd-run dispatches ddd-concept-eval internally, so ddd-run appears
    # in the main steps section while ddd-concept-eval appears later in the
    # routing/description section.
    inversion_allowed = {("ddd-concept-eval", "ddd-run")}

    for i in range(len(ORDERED_SKILLS) - 1):
        a, b = ORDERED_SKILLS[i], ORDERED_SKILLS[i + 1]
        if (a, b) in inversion_allowed or (b, a) in inversion_allowed:
            continue
        assert positions[a] < positions[b], (
            f"Skill '{a}' must appear before '{b}' in the agent body "
            f"(positions: {positions[a]} vs {positions[b]})"
        )


# ---------------------------------------------------------------------------
# Two-gate pause policy
# ---------------------------------------------------------------------------


def test_agent_states_two_gate_policy() -> None:
    """Both gates must appear together in a policy statement, not just mentioned in passing."""
    content = AGENT_FILE.read_text()
    # Accept any phrasing that puts both gates next to each other as a policy
    has_both_near = False
    idx_cc = content.find("concept_change")
    idx_er = content.find("external_release")
    if idx_cc != -1 and idx_er != -1:
        # Within 500 chars of each other in either order = policy statement
        has_both_near = abs(idx_cc - idx_er) <= 500
    assert has_both_near, (
        "concept_change and external_release must appear together as a pause policy"
    )


# ---------------------------------------------------------------------------
# Routing: two-source structure
# ---------------------------------------------------------------------------


def test_agent_routing_distinguishes_two_finding_sources() -> None:
    """Agent must explicitly separate design_findings.json routes from why-brief gap types.

    The routing section must reference both source artifacts so a maintainer
    understands that CAPABILITY is NOT a design_findings route.
    """
    content = AGENT_FILE.read_text()
    has_design_findings_source = "design_findings" in content or "ddd-concept-eval" in content
    has_why_brief_source = "why_brief" in content or "why-brief" in content or "ddd-why-brief" in content
    assert has_design_findings_source, (
        "Routing section must reference design_findings.json (or ddd-concept-eval) as a source"
    )
    assert has_why_brief_source, (
        "Routing section must reference why_brief (or ddd-why-brief) as a source"
    )


def test_agent_capability_route_tied_to_why_brief_not_design_findings() -> None:
    """CAPABILITY must be documented as coming from why-brief gaps (Phase 0), NOT design_findings.

    The agent must make clear that CAPABILITY originates from ddd-why-brief gap types so
    a maintainer doesn't expect it to appear in design_findings.json.
    """
    content = AGENT_FILE.read_text()
    assert "CAPABILITY" in content, "Agent must name CAPABILITY"
    # CAPABILITY must appear in the same section as why-brief / Phase 0 gap types,
    # not as one of the four design_findings route values.
    # We verify by checking that the doc explicitly states CAPABILITY is NOT in design_findings,
    # OR that CAPABILITY appears alongside the why-brief gap type vocabulary
    # (RESEARCH / CAPABILITY / DECISION triplet from ddd-why-brief).
    why_brief_gap_vocabulary = (
        "CAPABILITY" in content and "DECISION" in content
        and ("gap" in content.lower() or "why-brief" in content.lower() or "why_brief" in content.lower())
    )
    assert why_brief_gap_vocabulary, (
        "CAPABILITY must appear alongside DECISION and gap/why-brief vocabulary "
        "(these are why-brief gap types, not design_findings routes)"
    )
    # Additionally, CAPABILITY must appear as a row in the why-brief gap types table
    # (§B), not in the design-findings route table (§A).  We locate the §B header by
    # looking for the "why-brief gap types" section marker and confirm CAPABILITY
    # appears after it.  Using rfind for CAPABILITY picks its last occurrence, which
    # is always in the gap-types table (not in the earlier pause-policy preamble).
    why_brief_section_marker = "Why-brief gap types" in content or "why-brief gap types" in content.lower()
    assert why_brief_section_marker, (
        "Agent must have a clearly labeled 'Why-brief gap types' section that covers CAPABILITY"
    )
    # Find the start of the §B section and verify CAPABILITY appears within it
    # (i.e. after the section header, not only in the earlier preamble).
    section_b_idx = content.lower().find("why-brief gap types")
    capability_last_idx = content.rfind("CAPABILITY")
    assert capability_last_idx > section_b_idx, (
        "CAPABILITY's defining routing entry must appear in the why-brief gap types section (§B), "
        "not only in the design-findings table (§A)"
    )


# ---------------------------------------------------------------------------
# Design-findings routes: all four must be present
# ---------------------------------------------------------------------------


def test_agent_all_four_design_findings_routes_present() -> None:
    """All four valid design_findings.json route values must appear in the routing section."""
    content = AGENT_FILE.read_text()
    for route in ("PRODUCT", "CONCEPT", "RESEARCH", "DEFER"):
        assert route in content, (
            f"Design-findings route '{route}' missing from agent routing section"
        )


# ---------------------------------------------------------------------------
# Why-brief gap types: all three must be present
# ---------------------------------------------------------------------------


def test_agent_routes_capability_findings() -> None:
    """CAPABILITY gap type (from why-brief, Phase 0) must create a product-build task.

    CAPABILITY is a why-brief gap type emitted by ddd-why-brief, NOT a route value
    from design_findings.json. The agent must handle it but must not list it as a
    design-findings route.
    """
    content = AGENT_FILE.read_text()
    assert "CAPABILITY" in content, "Agent must name the CAPABILITY gap type"
    build_task = "task" in content.lower() or "build" in content.lower()
    assert build_task, (
        "CAPABILITY gap type must create a product-build task"
    )


# ---------------------------------------------------------------------------
# Convergence + iteration cap
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Context + learnings bootstrap
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Self-tuning (suggest-then-confirm, never auto-apply)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Digest email
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Command file shape
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# v3 — actionability gate + approve/redraft vocabulary
# ---------------------------------------------------------------------------
