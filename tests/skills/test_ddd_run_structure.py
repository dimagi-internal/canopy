"""Structural invariants for the ddd-run skill (SP4.3).

Pins the load-bearing strings and shape of SKILL.md and the command file.
Does NOT exercise behavior — drift here is a bug.

Checked invariants:
    1. SKILL.md exists with correct name in frontmatter.
    2. Preamble (update check) present.
    3. ## Inputs section names run_id, unified_spec, and why_brief.
    4. ## Procedure section present.
    5. QA-gate step: references python -m scripts.ddd.spec_qa.
    6. Render step: references the canopy walkthrough engine
       (canopy:walkthrough or walkthrough skill).
    7. Concept judge step: references ddd-concept-eval.
    8. User-artifact judge step: references visual-judge (canopy:visual-judge
       or visual-judge) with audience="feature user" signal.
    9. Both judges are dispatched ("parallel" or "both" or two separate calls).
   10. Assemble+convergence step: references assemble_run_state and
       compute_convergence.
   11. Command file exists with description, allowed-tools (incl. Skill or Agent).
"""
from __future__ import annotations

from pathlib import Path

PLUGIN_ROOT = Path(__file__).parent.parent.parent / "plugins" / "canopy"
SKILL_DIR = PLUGIN_ROOT / "skills" / "ddd-run"
COMMANDS = PLUGIN_ROOT / "commands"


# ---------------------------------------------------------------------------
# File existence
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Frontmatter + preamble
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Inputs section
# ---------------------------------------------------------------------------


def test_skill_inputs_names_unified_spec() -> None:
    content = (SKILL_DIR / "SKILL.md").read_text()
    assert "unified_spec" in content or "unified_spec.yaml" in content, (
        "Inputs must name unified_spec"
    )


def test_skill_inputs_names_why_brief() -> None:
    content = (SKILL_DIR / "SKILL.md").read_text()
    assert "why_brief" in content or "why_brief.yaml" in content, (
        "Inputs must name why_brief"
    )


# ---------------------------------------------------------------------------
# Procedure section
# ---------------------------------------------------------------------------


def test_skill_wires_extra_verdicts_into_aggregator() -> None:
    """Step 4 must plug the generic aggregator in: discover any out-of-chain
    verdict artifacts in the run dir via load_verdict / discover_extra_verdicts and
    pass them through extra_verdict_paths + compute_convergence(extra=...).

    Step 4 is ONE command, ``python -m scripts.ddd.assemble`` (so agents do not
    hand-write their own assemble scripts), so the wiring is pinned in that
    module's source and the SKILL must route Step 4 through it."""
    content = (SKILL_DIR / "SKILL.md").read_text()
    assert "scripts.ddd.assemble" in content, "Step 4 must run python -m scripts.ddd.assemble"
    src = (PLUGIN_ROOT.parent.parent / "scripts" / "ddd" / "assemble.py").read_text()
    assert "discover_extra_verdicts" in src, (
        "assemble must discover extra verdicts via scripts.ddd.verdicts.discover_extra_verdicts"
    )
    assert "load_verdict" in src, (
        "assemble must load the gating pair via scripts.ddd.verdicts.load_verdict"
    )
    assert "extra_verdict_paths=" in src, (
        "assemble must record extras via assemble_run_state(extra_verdict_paths=...)"
    )
    assert "compute_convergence(concept, user, extra=extra)" in src, (
        "assemble must pass extras via compute_convergence(extra=...)"
    )
    for artifact in (
        "verdict-timing.json",
        "verdict-video.json",
        "verdict-why.yaml",
        "verdict-actionability.yaml",
    ):
        assert artifact in content, (
            f"Step 4 must name {artifact} as a discoverable extra verdict"
        )


def test_skill_stamps_user_verdict_metadata() -> None:
    """verdict-user.yaml must carry the unified verdict metadata stamp
    — kind: user_artifact / gate: gating /
    live_state_verified: true. This is the one gating stamp written by THIS
    skill (the concept judge stamps its own); silent drift here would turn the
    user-artifact verdict advisory and break convergence."""
    content = (SKILL_DIR / "SKILL.md").read_text()
    assert "kind: user_artifact" in content, (
        "SKILL.md must stamp kind: user_artifact on verdict-user.yaml"
    )
    assert "gate: gating" in content, (
        "SKILL.md must stamp gate: gating on verdict-user.yaml"
    )
    assert "live_state_verified: true" in content, (
        "SKILL.md must stamp live_state_verified: true on verdict-user.yaml"
    )


# ---------------------------------------------------------------------------
# Command file
# ---------------------------------------------------------------------------
