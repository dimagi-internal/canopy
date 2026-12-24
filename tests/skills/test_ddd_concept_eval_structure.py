"""Structural invariants for the ddd-concept-eval skill (SP3).

These tests pin the load-bearing strings and shape of the rubric, SKILL.md,
and command file.  They do NOT exercise behavior.  Drift here is a bug.
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

PLUGIN_ROOT = Path(__file__).parent.parent.parent / "plugins" / "canopy"
SKILL_DIR = PLUGIN_ROOT / "skills" / "ddd-concept-eval"
COMMANDS = PLUGIN_ROOT / "commands"
RUBRIC_PATH = SKILL_DIR / "rubric.yaml"

EXPECTED_DIMS = {
    "concept_clarity",
    "use_case_soundness",     # added in 11729cd — catch trivial use cases, even post-acceptance
    "design_soundness",
    "visual_polish",          # carved out of design_soundness in v0.2.153
    "why_groundedness",
    "claim_reality_coherence",
    "motion_friction",
}

EXPECTED_ROUTES = {"PRODUCT", "CONCEPT", "RESEARCH", "DEFER"}


# ---------------------------------------------------------------------------
# File existence
# ---------------------------------------------------------------------------


def test_rubric_yaml_exists() -> None:
    assert RUBRIC_PATH.exists(), "rubric.yaml missing for ddd-concept-eval"


# ---------------------------------------------------------------------------
# Rubric shape
# ---------------------------------------------------------------------------


def test_rubric_has_expected_dimensions() -> None:
    rubric = yaml.safe_load(RUBRIC_PATH.read_text())
    dims = {d["id"] for d in rubric["dimensions"]}
    assert dims == EXPECTED_DIMS, f"Expected dims {EXPECTED_DIMS}, got {dims}"


def test_rubric_weights_sum_to_one() -> None:
    rubric = yaml.safe_load(RUBRIC_PATH.read_text())
    total = sum(d["weight"] for d in rubric["dimensions"])
    assert total == pytest.approx(1.0), f"Weights sum to {total}, expected 1.0"


def test_rubric_claim_reality_coherence_is_non_blocking() -> None:
    rubric = yaml.safe_load(RUBRIC_PATH.read_text())
    crc = next(d for d in rubric["dimensions"] if d["id"] == "claim_reality_coherence")
    assert crc.get("blocking") is False, (
        "claim_reality_coherence must have blocking: false"
    )


def test_rubric_has_overall_rule_lowest() -> None:
    rubric = yaml.safe_load(RUBRIC_PATH.read_text())
    assert rubric.get("overall_rule") == "lowest", (
        f"overall_rule should be 'lowest', got {rubric.get('overall_rule')}"
    )


def test_rubric_each_dim_has_anchor() -> None:
    rubric = yaml.safe_load(RUBRIC_PATH.read_text())
    for dim in rubric["dimensions"]:
        assert "anchor" in dim, f"Dimension '{dim['id']}' missing 'anchor'"
        assert dim["anchor"], f"Dimension '{dim['id']}' has empty anchor"


def test_rubric_each_dim_has_default_score_3() -> None:
    rubric = yaml.safe_load(RUBRIC_PATH.read_text())
    for dim in rubric["dimensions"]:
        assert "default_score" in dim, f"Dimension '{dim['id']}' missing 'default_score'"
        assert dim["default_score"] == 3, (
            f"Dimension '{dim['id']}' default_score should be 3, got {dim['default_score']}"
        )


def test_rubric_declares_design_findings_output() -> None:
    """Rubric must declare the design_findings output schema with all 4 route values."""
    rubric = yaml.safe_load(RUBRIC_PATH.read_text())
    df = rubric.get("design_findings_output")
    assert df is not None, "rubric missing 'design_findings_output' top-level key"
    routes = set(df.get("route_values", []))
    assert routes == EXPECTED_ROUTES, (
        f"design_findings_output.route_values should be {EXPECTED_ROUTES}, got {routes}"
    )


# ---------------------------------------------------------------------------
# Calibration status (SP3.3)
# ---------------------------------------------------------------------------


def test_calibration_note_present() -> None:
    """rubric.yaml or SKILL.md must contain the calibration status note."""
    rubric_text = RUBRIC_PATH.read_text()
    skill_text = (SKILL_DIR / "SKILL.md").read_text()
    combined = rubric_text + skill_text
    assert "Provisional rubric" in combined, (
        "Calibration status note ('Provisional rubric') missing from rubric.yaml or SKILL.md"
    )
    assert "calibrate" in combined.lower(), (
        "Calibration status note must mention 'calibrate'"
    )
    assert "Not yet calibrated" in combined, (
        "Calibration status note must say 'Not yet calibrated'"
    )


# ---------------------------------------------------------------------------
# SKILL.md content
# ---------------------------------------------------------------------------


def test_skill_inputs_names_unified_spec() -> None:
    content = (SKILL_DIR / "SKILL.md").read_text()
    assert "unified_spec" in content or "unified-spec" in content or "unified_spec.yaml" in content


def test_skill_emits_verdict_concept_yaml() -> None:
    content = (SKILL_DIR / "SKILL.md").read_text()
    assert "verdict-concept.yaml" in content, (
        "SKILL.md must state it writes verdict-concept.yaml to the run dir"
    )


def test_skill_emits_design_findings_json() -> None:
    content = (SKILL_DIR / "SKILL.md").read_text()
    assert "design_findings.json" in content, (
        "SKILL.md must state it writes design_findings.json to the run dir"
    )


# ---------------------------------------------------------------------------
# Fix 4 — SP3 review additions
# ---------------------------------------------------------------------------


def test_rubric_each_dim_has_deduction_rules() -> None:
    """Every dimension must declare a non-empty deduction_rules list."""
    rubric = yaml.safe_load(RUBRIC_PATH.read_text())
    for dim in rubric["dimensions"]:
        rules = dim.get("deduction_rules")
        assert rules is not None, f"Dimension '{dim['id']}' missing 'deduction_rules'"
        assert len(rules) > 0, f"Dimension '{dim['id']}' has empty 'deduction_rules'"


def test_rubric_claim_reality_coherence_is_advisory() -> None:
    """claim_reality_coherence must carry advisory: true to signal exclusion from overall_score."""
    rubric = yaml.safe_load(RUBRIC_PATH.read_text())
    crc = next(d for d in rubric["dimensions"] if d["id"] == "claim_reality_coherence")
    assert crc.get("advisory") is True, (
        "claim_reality_coherence must have advisory: true in the rubric"
    )


# ---------------------------------------------------------------------------
# Command file
# ---------------------------------------------------------------------------
