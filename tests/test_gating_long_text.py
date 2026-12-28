"""A rail answers in time on a long call.

The hook has a time limit, and one that runs out refuses nothing. Rails that ask for several words anywhere in a call
started over from every character: four of ACE's scripts (10 to 40 KB) held the hook for minutes."""
import importlib.machinery
import importlib.util
import json
import re
import time
from pathlib import Path

import pytest

PLUGIN = Path(__file__).parent.parent / "plugins" / "canopy"
loader = importlib.machinery.SourceFileLoader("gating_guard_long", str(PLUGIN / "agent-core" / "gating_guard.py"))
guard = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(guard)

RULES = [r for part in json.loads((PLUGIN / "agent-core" / "gating-baseline.json").read_text()).values()
         if isinstance(part, list) for r in part if isinstance(r, dict) and r.get("pattern")]
LINE = 'if [ -f "$HOME/.canopy/env" ]; then value="$(grep -v x "$1" | cut -d= -f2)"; echo "slack_sdk ready: $value" >&2; fi\n'


def test_every_rail_reads_a_long_script_in_time():
    text = LINE * 300                                       # about 35 KB
    for rule in RULES:
        start = time.process_time()
        guard.matches(rule, "Bash", text)
        assert time.process_time() - start < 3, rule["pattern"][:120]


@pytest.mark.parametrize("pat, whole", [
    ("(?s)(?=.*a)(?=.*b)", True), (r"(?s)(?=.*(?:a|b[)\]]))(?=.*\))", True), ("(?s)(?=.*[]a)|])", True),
    ("(?=.*a)(?=.*b)", False), ("(?s)(?=.*a)b", False), ("(?s)(?=.*a)|(?=.*b)", False), ("(?s)(?=.*a|b)", False),
    ("(?s)(?=.*a)(?!.*b)", False), ("(?s)(?=.*a)?(?=.*b)", False), ("(?s)(?=a)(?=.*b)", False), ("ab", False)])
def test_only_a_pattern_of_words_anywhere_is_tried_once(pat, whole):
    assert (guard._search(pat).__name__ == "match") is whole
    for text in ("", "a", "b", "xb a", "b\na", "a\nb", "x\nab)]"):
        assert bool(guard._search(pat)(text)) is bool(re.search(pat, text)), text
