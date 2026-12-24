"""Structural invariants for the ddd-why-eval skill (SP1.4)."""
from __future__ import annotations

from pathlib import Path

import yaml

PLUGIN_ROOT = Path(__file__).parent.parent.parent / "plugins" / "canopy"
SKILL_DIR = PLUGIN_ROOT / "skills" / "ddd-why-eval"
COMMANDS = PLUGIN_ROOT / "commands"
RUBRIC_PATH = SKILL_DIR / "rubric.yaml"

EXPECTED_DIMS = {
    "problem_clarity",
    "rationale_soundness",
    "evidence_sufficiency",
    "gap_honesty",
    "user_narrative_strength",
}


def test_rubric_yaml_exists() -> None:
    assert RUBRIC_PATH.exists(), "rubric.yaml missing for ddd-why-eval"


def test_rubric_has_five_dimensions() -> None:
    rubric = yaml.safe_load(RUBRIC_PATH.read_text())
    dims = {d["id"] for d in rubric["dimensions"]}
    assert dims == EXPECTED_DIMS, f"Expected dims {EXPECTED_DIMS}, got {dims}"


def test_rubric_weights_sum_to_one() -> None:
    rubric = yaml.safe_load(RUBRIC_PATH.read_text())
    total = sum(d["weight"] for d in rubric["dimensions"])
    assert abs(total - 1.0) < 1e-9, f"Weights sum to {total}, expected 1.0"


def test_rubric_each_dim_has_anchor() -> None:
    rubric = yaml.safe_load(RUBRIC_PATH.read_text())
    for dim in rubric["dimensions"]:
        assert "anchor" in dim, f"Dimension '{dim['id']}' missing 'anchor'"
        assert dim["anchor"], f"Dimension '{dim['id']}' has empty anchor"


def test_rubric_each_dim_has_default_score() -> None:
    rubric = yaml.safe_load(RUBRIC_PATH.read_text())
    for dim in rubric["dimensions"]:
        assert "default_score" in dim, f"Dimension '{dim['id']}' missing 'default_score'"
        assert dim["default_score"] == 3, (
            f"Dimension '{dim['id']}' default_score should be 3, got {dim['default_score']}"
        )


def test_rubric_has_overall_rule_lowest() -> None:
    rubric = yaml.safe_load(RUBRIC_PATH.read_text())
    assert rubric.get("overall_rule") == "lowest", (
        f"overall_rule should be 'lowest', got {rubric.get('overall_rule')}"
    )


# ---------------------------------------------------------------------------
# Unified verdict metadata + out-of-chain anchoring
# ---------------------------------------------------------------------------


def test_skill_writes_verdict_why_yaml() -> None:
    """Filename follows the verdict-<kind>.yaml convention."""
    content = (SKILL_DIR / "SKILL.md").read_text()
    assert "verdict-why.yaml" in content
    assert "why_eval.yaml" not in content, (
        "legacy filename why_eval.yaml still referenced — the artifact is "
        "verdict-why.yaml now"
    )


def test_skill_anchors_evidence_sufficiency_to_inventory() -> None:
    """evidence_sufficiency must count only probe-verified evidence from the
    evidence inventory (evidence.json), not the why-brief's own status field."""
    content = (SKILL_DIR / "SKILL.md").read_text()
    assert "evidence.json" in content


def test_rubric_evidence_sufficiency_requires_inventory() -> None:
    rubric = yaml.safe_load(RUBRIC_PATH.read_text())
    dim = next(d for d in rubric["dimensions"] if d["id"] == "evidence_sufficiency")
    rules = " ".join(dim.get("deduction_rules", []))
    assert "evidence inventory" in rules.lower(), (
        "evidence_sufficiency must carry a deduction rule capping the score "
        "when no probe-verified evidence inventory is provided"
    )
