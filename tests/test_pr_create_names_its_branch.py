"""Every `gh pr create` a skill tells an agent to run names its branch with --head.

In a shallow or single-branch clone, gh cannot match the pushed branch to a remote-tracking ref
and aborts with "you must first push the current branch to a remote, or use the --head flag".
"""
import re
from pathlib import Path

SKILLS = Path(__file__).parent.parent / "plugins" / "canopy" / "skills"
_CREATE = re.compile(r"gh pr create[^`\n]*")


def test_every_taught_pr_create_has_head():
    found = [(p.relative_to(SKILLS), m) for p in SKILLS.rglob("*.md")
             for m in _CREATE.findall(p.read_text(encoding="utf-8"))]
    assert found, "no skill teaches `gh pr create`: this test checks nothing"
    assert not [f for f in found if "--head" not in f[1]]
