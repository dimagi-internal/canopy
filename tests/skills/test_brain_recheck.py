"""The brain-recheck skill keeps the words canopy-web's re-check hangs on (`apps/brain/recheck.py`, `findings.match`)."""
from __future__ import annotations

from pathlib import Path

import yaml

SKILL = Path(__file__).parent.parent.parent / "plugins" / "canopy" / "skills" / "brain-recheck" / "SKILL.md"


def test_it_reads_the_due_list_and_closes_so_that_a_repeat_comes_back() -> None:
    front, _, body = SKILL.read_text(encoding="utf-8")[4:].partition("\n---\n")
    meta = yaml.safe_load(front)
    assert meta["name"] == "brain-recheck"
    assert len(meta["description"]) <= 1024
    assert "status=recheck" in body
    for tool in ("list_outputs", "get_output", "set_output_status", "restate_output"):
        assert tool in body, tool
    assert "Close with `done`, not `dismissed`" in body
    assert "No link, no close" in body
