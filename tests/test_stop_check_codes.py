"""Every check that can send a finished reply back says which check it is.

canopy-web marks a reply that was sent back, and drops the check's words: they can quote the reply. Without a code in
front of them nobody can tell from a session which check it was, nor whether a repaired check got better.
"""
import ast
import json
import re
from pathlib import Path

import pytest

from orchestrator import decide_guard_prompt

ROOT = Path(__file__).resolve().parents[1] / "plugins" / "canopy"
HOOKS = ROOT / "hooks"
#: What canopy-web reads (`packages/canopy_transcript/canopy_transcript/noise.py` there): a change here needs one there first.
CODE = re.compile(r"(?=.{1,32}$)[a-z][a-z0-9]*(?:-[a-z0-9]+)*")
TAG = re.compile(r"\[canopy-check: ([^\]\n]*)\](?=\s)")
MOST = 12


def stop_scripts() -> list[str]:
    entries = json.loads((HOOKS / "hooks.json").read_text(encoding="utf-8"))["hooks"]["Stop"]
    return sorted({name for e in entries for h in e["hooks"] for name in re.findall(r"/hooks/(\w+\.py)", h["command"])})


def _names_it(tree: ast.AST) -> list[ast.Call]:
    return [n for n in ast.walk(tree) if isinstance(n, ast.Call)
            and (getattr(n.func, "id", "") == "send_back" or getattr(n.func, "attr", "") == "send_back")]


def _blocks_by_hand(tree: ast.AST) -> bool:
    """A "block" answer written out, or exit code 2: the two ways Claude Code knows to refuse a stop."""
    for n in ast.walk(tree):
        if isinstance(n, ast.Dict) and any(isinstance(k, ast.Constant) and k.value == "decision" for k in n.keys):
            return True
        if isinstance(n, ast.Return) and isinstance(n.value, ast.Constant) and n.value.value == 2:
            return True
        if isinstance(n, ast.Call) and getattr(n.func, "attr", "") in ("exit", "_exit") \
                and any(isinstance(a, ast.Constant) and a.value == 2 for a in n.args):
            return True
    return False


@pytest.mark.parametrize("script", stop_scripts())
def test_a_check_that_sends_a_reply_back_gives_its_code(script):
    tree = ast.parse((HOOKS / script).read_text(encoding="utf-8"))
    assert not _blocks_by_hand(tree), f"{script}: answer with send_back.send_back(reason, code)"
    for call in _names_it(tree):
        assert len(call.args) == 2, f"{script}: send_back(reason, code)"
        if isinstance(call.args[1], ast.Constant):
            assert CODE.fullmatch(call.args[1].value)


def test_no_two_checks_share_a_code_and_the_list_of_them_is_not_empty():
    codes = [c.args[1].value for s in stop_scripts() for c in _names_it(ast.parse((HOOKS / s).read_text(encoding="utf-8")))
             if isinstance(c.args[1], ast.Constant)]
    assert len(codes) >= 7 and len(set(codes)) == len(codes)


def test_each_thing_the_reply_check_looks_for_has_its_own_code():
    import importlib.util

    spec = importlib.util.spec_from_file_location("reply_check_codes", HOOKS / "reply_check.py")
    check = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check)
    said = check.sent_back_for({k: "x" for k in check.SAY})["reason"]
    codes = TAG.match(said).group(1).split(" ")
    assert len(set(codes)) == len(check.SAY) <= MOST
    assert all(CODE.fullmatch(c) and c.startswith("reply-") for c in codes)


def test_the_opt_in_judge_opens_with_its_code():
    """Claude Code puts a prompt hook's whole prompt before the judge's words, so the prompt's start is what can be read."""
    prompt = decide_guard_prompt.render_prompt(decide_guard_prompt.load_examples())
    assert TAG.match(prompt).group(1) == "decide"


def test_the_google_doc_gate_opens_with_its_code(tmp_path):
    """An agent's own loader runs it and it answers with exit code 2, so it writes the code itself."""
    import os
    import subprocess
    import sys

    doc = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
    (tmp_path / "gdoc-gate" / "published").mkdir(parents=True)
    (tmp_path / "gdoc-gate" / "published" / doc).write_text("")
    said = tmp_path / "t.jsonl"
    said.write_text(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "text", "text": f"https://docs.google.com/document/d/{doc}/edit"}]}}) + "\n")
    r = subprocess.run([sys.executable, str(ROOT / "agent-core" / "gdoc_gate.py"), "check"], text=True, capture_output=True,
                       input=json.dumps({"transcript_path": str(said)}), env={**os.environ, "CANOPY_AGENT_HOME": str(tmp_path)})
    assert r.returncode == 2 and TAG.match(r.stderr).group(1) == "gdoc"
