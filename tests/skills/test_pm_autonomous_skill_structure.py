"""Structural invariants for the autonomous PM mode.

These tests don't exercise behavior — they pin down that the artifacts
(templates, commands, scripts) exist and contain the load-bearing strings
the cycle relies on. Drift here is a bug.
"""
from __future__ import annotations

from pathlib import Path

PLUGIN_ROOT = Path(__file__).parent.parent.parent / "plugins" / "canopy"
SKILL_DIR = PLUGIN_ROOT / "skills" / "product-management"
TEMPLATES = SKILL_DIR / "templates" / "autonomous"
SCRIPTS = SKILL_DIR / "scripts"
COMMANDS = PLUGIN_ROOT / "commands"


def test_templates_exist() -> None:
    expected = {"cycle.md", "config-schema.md", "convince-self-gate.md", "email-format.md"}
    actual = {p.name for p in TEMPLATES.glob("*.md")}
    assert expected <= actual, f"missing templates: {expected - actual}"


def test_cycle_template_auto_bootstraps_config() -> None:
    """Phase 0 must auto-create autonomous.yaml when missing, never prompt the user.

    The skill's design rule: once invoked, it doesn't ask permission for setup
    decisions the user has already implicitly authorized by running the command.
    """
    content = (TEMPLATES / "cycle.md").read_text()
    assert "MISSING" in content and "bootstrap" in content.lower(), (
        "cycle.md Phase 0 must explicitly handle missing autonomous.yaml by bootstrapping"
    )
    assert "do NOT ask the user" in content or "do NOT prompt" in content.lower(), (
        "cycle.md Phase 0 must explicitly forbid prompting on autonomous.yaml bootstrap"
    )
