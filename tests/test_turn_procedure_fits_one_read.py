"""The turn procedure arrives whole: a longer file is cut to a preview, and the turn runs from its headings."""
import re
from pathlib import Path

import pytest

CORE = Path(__file__).resolve().parents[1] / "plugins" / "canopy" / "agent-core"
#: Claude Code returns at most 30,000 characters of a command's output; some room is left for what is read beside it.
ONE_READ = 28_000


@pytest.mark.parametrize("path", sorted(CORE.glob("turn*.md")), ids=lambda p: p.name)
def test_each_file_of_the_turn_procedure_fits_one_read(path):
    size = len(path.read_text(encoding="utf-8"))
    assert size <= ONE_READ, (f"{path.name} is {size} characters, over the {ONE_READ} one read returns. Move the detail "
                              "of a step to the file turn.md names for it, or to a new one named at that step.")


def test_the_core_names_every_file_of_the_procedure_and_no_missing_one():
    named = set(re.findall(r"\]\((turn-[\w-]+\.md)\)", (CORE / "turn.md").read_text(encoding="utf-8")))
    assert named == {p.name for p in CORE.glob("turn-*.md")}
