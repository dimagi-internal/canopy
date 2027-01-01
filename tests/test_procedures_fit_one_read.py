"""The procedures a turn reads arrive whole: a longer file is cut to a preview, and the turn runs from its headings."""
import re
from pathlib import Path

import pytest

CORE = Path(__file__).resolve().parents[1] / "plugins" / "canopy" / "agent-core"
#: Claude Code returns at most 30,000 characters of a command's output; some room is left for what is read beside it.
ONE_READ = 28_000


@pytest.mark.parametrize("path", sorted(CORE.glob("**/*.md")), ids=lambda p: p.name)
def test_each_file_of_the_procedures_fits_one_read(path):
    size = len(path.read_text(encoding="utf-8"))
    assert size <= ONE_READ, (f"{path.name} is {size} characters, over the {ONE_READ} one read returns. Move the detail "
                              "of a step to a file named at that step.")


@pytest.mark.parametrize("core", ["turn", "shipping"])
def test_the_core_names_every_file_of_its_procedure_and_no_missing_one(core):
    named = set(re.findall(rf"\]\(({core}-[\w-]+\.md)\)", (CORE / f"{core}.md").read_text(encoding="utf-8")))
    assert named == {p.name for p in CORE.glob(f"{core}-*.md")}


def test_turn_and_shipping_fit_one_read_together():
    """A turn that ships reads both, often in one command."""
    sizes = {name: len((CORE / name).read_text(encoding="utf-8")) for name in ("turn.md", "shipping.md")}
    assert sum(sizes.values()) <= ONE_READ, (f"{sizes} is {sum(sizes.values())} characters together, over the {ONE_READ} one "
                                             "read returns. Move the detail of a step to a file named at that step.")


@pytest.mark.parametrize("name, words", [
    ("turn.md", "what yes and no each do"),                  # a question asked mid-turn never reaches turn-close.md
    ("turn.md", "the whole command, one you know works today"),
    ("turn.md", "one file per command"),                     # two side files together may be cut
    ("turn.md", "prints 25 KB at most"),                     # half of the sessions printed more in one command
    ("shipping.md", "finish the rest, say in your reply what is left"),
    ("shipping.md", "a helper agent leaves this to the main session"),
    ("shipping.md", 'gh pr create --head "$(git branch --show-current)"'),   # without it gh refuses a pushed branch
    ("shipping.md", "a fresh agent reviews the diff before the merge"),      # after the deploy the faults are live
    ("shipping.md", "migration is run over real records first"),
    ("shipping.md", "a PR is built on another open one"),    # the restack is in shipping-cases.md
])
def test_what_applies_before_a_side_file_is_read_stays_in_the_core(name, words):
    assert words in " ".join((CORE / name).read_text(encoding="utf-8").split())
