"""Structural invariants for the ddd-spec-qa skill (SP2.2)."""
from __future__ import annotations

from pathlib import Path

PLUGIN_ROOT = Path(__file__).parent.parent.parent / "plugins" / "canopy"
SKILL_DIR = PLUGIN_ROOT / "skills" / "ddd-spec-qa"
COMMANDS = PLUGIN_ROOT / "commands"
SCRIPTS_DDD = Path(__file__).parent.parent.parent / "scripts" / "ddd"


def test_spec_qa_delegates_to_validate() -> None:
    """spec_qa.py must import from scripts.ddd.validate — proves delegation."""
    content = (SCRIPTS_DDD / "spec_qa.py").read_text()
    assert "from scripts.ddd.validate import validate" in content


def test_spec_qa_returns_verdict() -> None:
    """spec_qa.py must import and return Verdict."""
    content = (SCRIPTS_DDD / "spec_qa.py").read_text()
    assert "Verdict" in content
    assert "verdict" in content


def test_spec_qa_cli_exit_codes(tmp_path) -> None:
    """spec_qa's CLI exits 0 on pass, 1 on fail, 2 on a usage error."""
    import pytest

    from scripts.ddd.spec_qa import _main

    assert _main([str(tmp_path / "missing.yaml"), "--objective", "product"]) == 1
    with pytest.raises(SystemExit) as exc:
        _main([])
    assert exc.value.code == 2
    good = tmp_path / "spec.yaml"
    good.write_text(
        "name: Demo\nnarrative: n\nbase_url: http://localhost:8000\n"
        "personas: {alice: {name: Alice, role: PM, color: '#3B82F6', intro: Alice.}}\n"
        "scenes:\n- id: s1\n  persona: alice\n  title: Submits\n  show: click Submit\n"
        "  concept_claim: Users can submit a form and see confirmation within 2 seconds\n"
        "  narrative: Alice submits.\n  provenance: S1\n  design_intent: immediate feedback\n"
        "  features: [{id: F1, description: Submit posts, verify: 'pytest: POST /form returns 200'}]\n"
    )
    assert _main([str(good), "--objective", "product"]) == 0
