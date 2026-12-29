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

from tests._speed import limit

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
        assert time.process_time() - start < limit(3), rule["pattern"][:120]


@pytest.mark.parametrize("pat, whole", [
    ("(?s)(?=.*a)(?=.*b)", True), (r"(?s)(?=.*(?:a|b[)\]]))(?=.*\))", True), ("(?s)(?=.*[]a)|])", True),
    ("(?=.*a)(?=.*b)", False), ("(?s)(?=.*a)b", False), ("(?s)(?=.*a)|(?=.*b)", False), ("(?s)(?=.*a|b)", False),
    ("(?s)(?=.*a)(?!.*b)", False), ("(?s)(?=.*a)?(?=.*b)", False), ("(?s)(?=a)(?=.*b)", False), ("ab", False)])
def test_only_a_pattern_of_words_anywhere_is_tried_once(pat, whole):
    assert (guard._search(pat).__name__ == "match") is whole
    for text in ("", "a", "b", "xb a", "b\na", "a\nb", "x\nab)]"):
        assert bool(guard._search(pat)(text)) is bool(re.search(pat, text)), text


@pytest.mark.parametrize("text", [
    LINE * 300, "grep -r x " + "a " * 20_000, "grep -r " + "-A 3 " * 8_000, "rg " + "-e x " * 8_000, "tar c " + "~/.claude/canopy" * 2_500,
    "cp -r " + "~/.claude/canopyx " * 2_200, "echo " + "p.sh " * 8_000 + "| xargs -n1 bash", 'eval "$(cat x)"\n' * 2_000,
    'bash "$(dirname "$0")/x.sh"\n' * 1_400, '$(cd "$(dirname "$0")' + "/.." * 13_000, "find . -exec bash {} \\;\n" * 1_600,
], ids=range(11))
def test_what_a_long_call_runs_is_found_in_time(tmp_path, text):
    [folder_rail] = [r for r in RULES if "rsync|scp) (?=" in r["pattern"]]
    start = time.process_time()
    guard._scripts_run(text, str(tmp_path), "/a/b.sh")
    guard.matches(folder_rail, "Bash", text)
    assert time.process_time() - start < limit(3)
