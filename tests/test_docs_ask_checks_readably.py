"""An agent's lent GitHub token is refused `gh pr checks`, so no agent-facing doc may give it as a
command to run. Prose may still name it to say why."""
import re
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1] / "plugins" / "canopy"
DOCS = sorted([*PLUGIN.glob("agent-core/*.md"), *PLUGIN.glob("skills/**/*.md")])
FENCE = re.compile(r"^```[^\n]*\n(.*?)^```", re.M | re.S)


@pytest.mark.parametrize("doc", DOCS, ids=lambda p: str(p.relative_to(PLUGIN)))
def test_no_doc_tells_an_agent_to_run_gh_pr_checks(doc):
    commands = [line for block in FENCE.findall(doc.read_text()) for line in block.splitlines()
                if re.match(r"\s*gh pr checks\b", line)]
    assert not commands, "use `gh run list --commit` to ask, `canopy wait pr` to wait"
