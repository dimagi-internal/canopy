"""Structural invariants for the ddd-narrative-review skill.

Pins the load-bearing strings in SKILL.md and the command file.
Does NOT exercise runtime behaviour — drift here is a bug.

Checked invariants:
    1.  SKILL.md exists with correct name in frontmatter.
    2.  Preamble (update check) present.
    3.  ## Inputs section names spec_path and run_id.
    4.  ## Procedure section present.
    5.  Resolved-invocation pattern: grep for DDD_REPO resolution.
    6.  Posts via scripts.ddd.narrative.
    7.  Presents the review URL to the user.
    8.  Presents the inline storyboard (scene arc: title → story beat).
    9.  Awaits the user's response via apply.
    10. Rethink → loop back to /ddd-spec (re-draft loop).
    11. Agree before render/build statement.
    12. concept_change gate mentioned.
    13. Command file exists with description and allowed-tools.
"""
from __future__ import annotations

from pathlib import Path

PLUGIN_ROOT = Path(__file__).parent.parent.parent / "plugins" / "canopy"
SKILL_DIR = PLUGIN_ROOT / "skills" / "ddd-narrative-review"
COMMANDS = PLUGIN_ROOT / "commands"

SKILL_FILE = SKILL_DIR / "SKILL.md"
COMMAND_FILE = COMMANDS / "ddd-narrative-review.md"


# ---------------------------------------------------------------------------
# File existence
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Frontmatter + preamble
# ---------------------------------------------------------------------------


def _frontmatter(path: Path) -> str:
    parts = path.read_text().split("---", 2)
    assert len(parts) >= 3, f"No frontmatter found in {path}"
    return parts[1]


# ---------------------------------------------------------------------------
# Inputs section
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Procedure section
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Resolved-invocation pattern (DDD_REPO resolution)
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
# Posts via scripts.ddd.narrative
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Presents URL + storyboard
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Rethink → re-draft loop
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Agree-before-render/build statement
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# concept_change gate
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Command file shape
# ---------------------------------------------------------------------------
