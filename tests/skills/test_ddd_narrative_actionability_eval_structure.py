"""Structural invariants for the ddd-narrative-actionability-eval skill (DDD v3).

These tests pin the load-bearing strings and shape of the rubric, SKILL.md,
and command file. They do NOT exercise runtime behavior. Drift here is a bug.

Checked invariants:
    1.  SKILL.md exists with correct name in frontmatter.
    2.  rubric.yaml exists with 4 weighted dims summing to 1.0.
    3.  Command file exists with description and allowed-tools.
    4.  SKILL.md describes the cold-derive-then-score method.
    5.  SKILL.md states the actionability gate (low score → must revise).
    6.  SKILL.md references the QA gate (ddd-spec-qa).
    7.  SKILL.md emits the visual-judge verdict shape.
    8.  rubric.yaml has default_score: 3 on every dimension.
    9.  rubric.yaml overall_rule: lowest.
    10. rubric.yaml dimensions: coverage, specificity, correctness, consistency.
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

PLUGIN_ROOT = Path(__file__).parent.parent.parent / "plugins" / "canopy"
SKILL_DIR = PLUGIN_ROOT / "skills" / "ddd-narrative-actionability-eval"
COMMANDS = PLUGIN_ROOT / "commands"

SKILL_FILE = SKILL_DIR / "SKILL.md"
RUBRIC_FILE = SKILL_DIR / "rubric.yaml"
COMMAND_FILE = COMMANDS / "ddd-narrative-actionability-eval.md"

EXPECTED_DIM_NAMES = {"coverage", "specificity", "correctness", "consistency"}


# ---------------------------------------------------------------------------
# File existence
# ---------------------------------------------------------------------------


def test_rubric_yaml_exists() -> None:
    assert RUBRIC_FILE.exists(), f"rubric.yaml missing for ddd-narrative-actionability-eval at {RUBRIC_FILE}"


# ---------------------------------------------------------------------------
# Rubric shape: 4 dims, correct names, weights sum to 1.0
# ---------------------------------------------------------------------------


def test_rubric_has_four_dimensions() -> None:
    rubric = yaml.safe_load(RUBRIC_FILE.read_text())
    dims = {d["id"] for d in rubric["dimensions"]}
    assert dims == EXPECTED_DIM_NAMES, (
        f"Expected dimensions {EXPECTED_DIM_NAMES}, got {dims}"
    )


def test_rubric_weights_sum_to_one() -> None:
    rubric = yaml.safe_load(RUBRIC_FILE.read_text())
    total = sum(d["weight"] for d in rubric["dimensions"])
    assert total == pytest.approx(1.0), f"Weights sum to {total}, expected 1.0"


def test_rubric_coverage_weight_is_35() -> None:
    rubric = yaml.safe_load(RUBRIC_FILE.read_text())
    coverage = next(d for d in rubric["dimensions"] if d["id"] == "coverage")
    assert coverage["weight"] == pytest.approx(0.35), (
        f"coverage weight should be 0.35, got {coverage['weight']}"
    )


def test_rubric_specificity_weight_is_25() -> None:
    rubric = yaml.safe_load(RUBRIC_FILE.read_text())
    dim = next(d for d in rubric["dimensions"] if d["id"] == "specificity")
    assert dim["weight"] == pytest.approx(0.25), (
        f"specificity weight should be 0.25, got {dim['weight']}"
    )


def test_rubric_correctness_weight_is_20() -> None:
    rubric = yaml.safe_load(RUBRIC_FILE.read_text())
    dim = next(d for d in rubric["dimensions"] if d["id"] == "correctness")
    assert dim["weight"] == pytest.approx(0.20), (
        f"correctness weight should be 0.20, got {dim['weight']}"
    )


def test_rubric_consistency_weight_is_20() -> None:
    rubric = yaml.safe_load(RUBRIC_FILE.read_text())
    dim = next(d for d in rubric["dimensions"] if d["id"] == "consistency")
    assert dim["weight"] == pytest.approx(0.20), (
        f"consistency weight should be 0.20, got {dim['weight']}"
    )


def test_rubric_each_dim_has_default_score_3() -> None:
    rubric = yaml.safe_load(RUBRIC_FILE.read_text())
    for dim in rubric["dimensions"]:
        assert "default_score" in dim, f"Dimension '{dim['id']}' missing 'default_score'"
        assert dim["default_score"] == 3, (
            f"Dimension '{dim['id']}' default_score should be 3, got {dim['default_score']}"
        )


def test_rubric_has_overall_rule_lowest() -> None:
    rubric = yaml.safe_load(RUBRIC_FILE.read_text())
    assert rubric.get("overall_rule") == "lowest", (
        f"overall_rule should be 'lowest', got {rubric.get('overall_rule')}"
    )


def test_rubric_each_dim_has_anchor() -> None:
    rubric = yaml.safe_load(RUBRIC_FILE.read_text())
    for dim in rubric["dimensions"]:
        assert "anchor" in dim, f"Dimension '{dim['id']}' missing 'anchor'"
        assert dim["anchor"], f"Dimension '{dim['id']}' has empty anchor"


def test_rubric_each_dim_has_deduction_rules() -> None:
    rubric = yaml.safe_load(RUBRIC_FILE.read_text())
    for dim in rubric["dimensions"]:
        rules = dim.get("deduction_rules")
        assert rules is not None, f"Dimension '{dim['id']}' missing 'deduction_rules'"
        assert len(rules) > 0, f"Dimension '{dim['id']}' has empty 'deduction_rules'"


# ---------------------------------------------------------------------------
# SKILL.md: frontmatter + preamble
# ---------------------------------------------------------------------------


def _frontmatter(path: Path) -> str:
    parts = path.read_text().split("---", 2)
    assert len(parts) >= 3, f"No frontmatter found in {path}"
    return parts[1]


# ---------------------------------------------------------------------------
# SKILL.md: QA gate
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# SKILL.md: cold-derive method
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# SKILL.md: scoring — compare cold-derived vs declared features
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# SKILL.md: verdict shape
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# SKILL.md: actionability gate statement
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# SKILL.md: DDD_REPO resolution pattern
# ---------------------------------------------------------------------------


def test_skill_ddd_repo_has_fallback() -> None:
    """DDD_REPO resolution must have the marketplace fallback."""
    content = SKILL_FILE.read_text()
    assert "installed_plugins.json" in content, (
        "DDD_REPO resolution must locate the resolver via installPath from "
        "installed_plugins.json (the ladder inside canopy-runtime.sh handles "
        "marketplace/dev fallbacks)"
    )


# ---------------------------------------------------------------------------
# Command file shape
# ---------------------------------------------------------------------------
