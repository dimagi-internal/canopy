"""Merge and deploy are ONE decision, and every layer an agent reads says so.

A deploy ships main's tip, so merged work goes live with anyone's next deploy: an agent cannot
keep "merged, but it waits for your yes to deploy". And the decision is the agent's own; the few
changes that need the owner's yes get it once, before the merge.
"""
import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CORE = ROOT / "plugins/canopy/agent-core"

_spec = importlib.util.spec_from_file_location("caller_context", ROOT / "plugins/canopy/hooks/caller_context.py")
cc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cc)


def _flat(name):
    return re.sub(r"\s+", " ", (CORE / name).read_text(encoding="utf-8"))


def _section():
    text = (CORE / "shipping.md").read_text(encoding="utf-8")
    m = re.search(r"^### Merge and deploy are one decision.*?(?=^##+ )", text, re.M | re.S)
    assert m, "shipping.md has no 'Merge and deploy are one decision' section"
    return re.sub(r"\s+", " ", m.group(0))


def test_shipping_makes_it_one_decision_and_the_agents():
    s = _section()
    assert "Never ask for a deploy separately" in s
    assert "goes live with anyone's next deploy" in s


def test_shipping_takes_the_rare_yes_before_the_merge():
    s = _section()
    assert "before the merge" in s and "covers both" in s
    assert "off by default" in s  # how merged work can wait


@pytest.mark.parametrize("doc", ["shipping.md", *sorted(p.name for p in CORE.glob("turn*.md"))])
def test_no_guide_puts_a_yes_between_merge_and_deploy(doc):
    text = _flat(doc)
    for split in ("yes before deploying", "before merge or deploy", "a public write, a deploy)",
                  "public writes, deploys)", "public writes and deploys need"):
        assert split not in text, f"{doc} still asks for a deploy on its own: {split!r}"


@pytest.mark.parametrize("rel,perms", [("owner", None), ("system", None), ("member", ["read", "write"])])
def test_a_manual_turn_is_not_told_to_ask_for_the_deploy_of_its_own_merge(tmp_path, rel, perms):
    env = {"relationship": rel, "verified": True, "profile": "full", "permissions": perms,
           "who": {"kind": "user", "assurance": "session"}, "turn_mode": {"mode": "manual"}}
    line = next(x for x in cc.summarize(env, str(tmp_path / "e"), "t").splitlines()
                if x.startswith("- turn mode:"))
    gated, _, free = line.partition("Push / PR / merge need none")
    assert "deploy" not in gated
    assert "deploy that ships" in free
