"""A command that prints more than one answer shows gives its first part and where the rest is, not a 2 KB stub.

Why: Claude Code answers a Bash call of over 30,000 characters with the first 2 KB and the name of a file. Three in four
of the calls up to twice that size were asked again, in part or whole.
"""
import json
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests._speed import limit

HOOKS = Path(__file__).resolve().parents[2] / "plugins/canopy/hooks"
HOOK = HOOKS / "credential_guard.py"
sys.path.insert(0, str(HOOKS))
import long_output  # noqa: E402

#: Claude Code's own limit on a Bash answer, in characters.
LIMIT = 30_000
LINE = "x" * 39


def _hook(tmp_path, text, folder="tool-results", env=None, **more):
    """What the registered hook answers to a command that printed `text`, as Claude Code 2.1 calls it."""
    saved = tmp_path / folder / "b1.txt"
    saved.parent.mkdir(exist_ok=True)
    saved.write_bytes(text.encode("utf-8", "surrogateescape"))
    response = {"stdout": text[:LIMIT].encode("utf-8", "replace").decode(), "stderr": "", "interrupted": False, "isImage": False,
                "persistedOutputPath": str(saved), "persistedOutputSize": saved.stat().st_size, **more}
    data = {"hook_event_name": "PostToolUse", "tool_name": "Bash", "session_id": "s-none",
            "tool_input": {"command": "cat a b"}, "tool_response": response}
    out = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(data), text=True, capture_output=True,
                         env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", **(env or {})}, timeout=30)
    assert out.returncode == 0, out.stderr
    return (json.loads(out.stdout)["hookSpecificOutput"] if out.stdout.strip() else {}), saved


def _lines(n):
    return "".join(f"{i} {LINE}\n" for i in range(1, n + 1))


def _run_the_reads_named(note):
    return [subprocess.run(["sh", "-c", c], text=True, capture_output=True, check=True).stdout
            for c in re.findall(r"sed -n '[^']+' \S+?(?=[;\]])", note)]


def test_the_first_part_is_shown_and_the_named_read_brings_the_rest(tmp_path):
    text = _lines(1000)
    answer, _ = _hook(tmp_path, text)
    new = answer["updatedToolOutput"]
    assert "persistedOutputPath" not in new and "persistedOutputSize" not in new, "Claude Code would answer with its stub"
    assert new["interrupted"] is False and new["stderr"] == "", "its other fields stay"
    shown, note = new["stdout"].split("[canopy:")
    rest = _run_the_reads_named(note)
    assert len(new["stdout"]) < LIMIT and len(shown) > 20_000
    assert shown + "".join(rest) == text and all(len(r) < LIMIT for r in rest)


@pytest.mark.parametrize("text", [_lines(1000).rstrip("\n"), _lines(1000).replace("\n", "\r\n"),
                                  "é" * 30 + "\n" + _lines(900), ("y" * 20_000 + "\n") * 2,
                                  "\f\x0b\u2028 one line for sed\n" * 1500])
def test_no_line_is_lost_between_the_parts(tmp_path, text):
    answer, _ = _hook(tmp_path, text)
    shown, note = answer["updatedToolOutput"]["stdout"].split("[canopy:")
    rest = "".join(_run_the_reads_named(note))
    squeeze = lambda s: s.replace("\r\n", "\n").rstrip("\n")  # noqa: E731
    assert squeeze(shown + rest) == squeeze(text)


def test_a_character_claude_code_counts_as_two_is_counted_as_two(tmp_path):
    answer, _ = _hook(tmp_path, ("\U0001F600" * 20 + "\n") * 1000)
    assert len(answer["updatedToolOutput"]["stdout"].encode("utf-16-le")) // 2 < LIMIT


def test_a_much_longer_output_keeps_the_preview_and_says_which_lines_fit(tmp_path):
    answer, saved = _hook(tmp_path, _lines(10_000))
    assert "updatedToolOutput" not in answer
    note = answer["additionalContext"]
    assert "10000 lines" in note and str(saved) in note and len(note) < 1000
    first, last = map(int, re.search(r"(\d+)-(\d+)", note).groups())
    assert first == 1 and 20_000 < len(_lines(last)) < LIMIT


@pytest.mark.parametrize("text", ["[" + '{"a": 1}, ' * 4000 + "]", "[" + '{"a": 1}, ' * 40_000 + "]\n"])
def test_one_endless_line_is_not_cut_in_ranges_of_lines(tmp_path, text):
    answer, _ = _hook(tmp_path, text)
    assert "updatedToolOutput" not in answer and "jq" in answer["additionalContext"]
    assert "sed" not in answer["additionalContext"]
    assert "again" not in answer["additionalContext"], "a command that changed something must not be run twice"


@pytest.mark.parametrize("text", ["\n" * 16_000_000, "\n" * 999_999, "\U0001F600\n" * 199_999, "1\t\r\n" * 249_999, "x" * 999_999])
def test_the_hiding_never_waits_for_this(tmp_path, text):
    """16 MB of blank lines took 30 s: Claude Code gave the hook up, and with it the secret it had hidden."""
    saved = tmp_path / "tool-results/b1.txt"
    saved.parent.mkdir()
    saved.write_bytes(text.encode())
    start = time.process_time()
    long_output.fit({"persistedOutputPath": str(saved)})
    assert time.process_time() - start < limit(1)


def test_an_output_too_large_to_read_is_still_hidden_and_keeps_its_preview(tmp_path):
    token = "inventedtoken0123456789abcdef"
    answer, saved = _hook(tmp_path, f"{token}\n" + "\n" * 2_000_000, env={"SOME_TOKEN": token})
    assert token not in json.dumps(answer) and token not in saved.read_text()
    assert "persistedOutputPath" in answer["updatedToolOutput"] and "additionalContext" not in answer


@pytest.mark.parametrize("data", [b"\x7fELF\0" + b"text \n" * 7000, bytes(range(1, 256)) * 180, b"text \n" * 20_000 + b"\0"])
def test_a_binary_file_keeps_its_short_preview(tmp_path, data):
    assert _hook(tmp_path, data.decode("utf-8", "surrogateescape"))[0] == {}


def test_text_in_an_older_encoding_is_no_binary_file(tmp_path):
    answer, _ = _hook(tmp_path, "Le café était fermé, nous avons marché.\n".encode("latin-1").decode("utf-8", "surrogateescape") * 800)
    assert "updatedToolOutput" in answer


def test_a_secret_is_hidden_in_the_part_shown(tmp_path):
    token = "inventedtoken0123456789abcdef"
    answer, saved = _hook(tmp_path, f"{token}\n" + _lines(1000), env={"SOME_TOKEN": token})
    assert token not in json.dumps(answer) and "[hidden]" in answer["updatedToolOutput"]["stdout"]
    assert token not in saved.read_text()


def test_a_private_key_across_the_cut_shows_no_part_of_itself(tmp_path):
    key = ["-----BEGIN " + "PRIVATE KEY-----", *["12\tINVENTED" + "Ab3+/x9Z" * 7] * 40, "-----END " + "PRIVATE KEY-----"]
    answer, _ = _hook(tmp_path, _lines(600) + "\n".join(key) + "\n" + _lines(200))
    assert "INVENTED" not in json.dumps(answer)


@pytest.mark.parametrize("more, folder", [({"persistedOutputPath": None}, "tool-results"), ({"persistedOutputPath": 5}, "tool-results"),
                                          ({"persistedOutputPath": "/nonexistent/tool-results/x.txt"}, "tool-results"),
                                          ({"isImage": True}, "tool-results"), ({}, "elsewhere")])
def test_what_is_not_a_saved_long_output_is_left_alone(tmp_path, more, folder):
    assert _hook(tmp_path, _lines(1000), folder=folder, **more)[0] == {}


def test_a_failure_here_never_stops_the_credential_check(monkeypatch, capsys):
    import importlib.util
    import io
    spec = importlib.util.spec_from_file_location("credential_guard_long", HOOK)
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    monkeypatch.setattr(long_output, "fit", lambda *a: 1 / 0)
    monkeypatch.setattr(guard, "after_tool", lambda data: {"hookSpecificOutput": {"additionalContext": "said"}})
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_response": {}})))
    guard.main([])
    assert "said" in capsys.readouterr().out
