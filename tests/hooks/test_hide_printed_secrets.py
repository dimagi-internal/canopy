"""A command that prints a private key, or one of the session's own secrets, must not leave it in the conversation.

Why: a helper looking for a database address listed the environment with a filter that also matched letters
inside a Google service account's key, and the whole key went into the transcript. Every value here is invented.
"""
import importlib.util
import json
import subprocess
import sys
import time
from pathlib import Path

from tests._speed import limit

HOOK = Path(__file__).resolve().parents[2] / "plugins/canopy/hooks/credential_guard.py"
_SPEC = importlib.util.spec_from_file_location("credential_guard_secrets", HOOK)
guard = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(guard)

BEGIN, END = "-----BEGIN " + "PRIVATE KEY-----", "-----END " + "PRIVATE KEY-----"
BODY = ["INVENTED" * 8, "Ab3+/x9Z" * 8, "shorttail+/Q=="]
TOKEN = "inventedtoken0123456789abcdef"


def _run(stdout, env=None, **result):
    data = {"hook_event_name": "PostToolUse", "tool_name": "Bash", "session_id": "s-none",
            "tool_input": {"command": "env | grep -i PG"}, "tool_response": {"stdout": stdout, "stderr": "", **result}}
    out = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(data), text=True, capture_output=True,
                         env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", **(env or {})}, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)["hookSpecificOutput"]["updatedToolOutput"]["stdout"] if out.stdout.strip() else None


def test_a_service_account_key_listed_from_the_environment_is_hidden():
    line = json.dumps({"type": "service_account", "private_key": "\n".join([BEGIN, *BODY, END, ""]), "client_email": "a@b"})
    shown = _run(f"DATABASE_URL=postgres://x\nSOME_KEY={line}\nok\n")
    assert not any(part in shown for part in BODY)
    assert "DATABASE_URL=postgres://x" in shown and '"client_email": "a@b"' in shown and shown.endswith("\nok\n")


def test_a_key_file_is_hidden_whole_or_cut_short_and_the_text_after_it_stays():
    whole = _run("\n".join(["before", BEGIN.replace("PRIVATE", "RSA PRIVATE"), *BODY, END.replace("PRIVATE", "RSA PRIVATE"), "after"]))
    assert not any(part in whole for part in BODY) and whole.startswith("before\n") and whole.endswith("\nafter")
    cut = _run("\n".join([BEGIN, *BODY[:2], "echo ok"]))
    assert not any(part in cut for part in BODY) and cut.endswith("\necho ok")


def test_a_key_is_hidden_however_its_lines_are_printed():
    lines = [BEGIN, *BODY, END]
    numbered = "\n".join(f"{i}:{ln}" for i, ln in enumerate(lines))
    quoted = "\n".join("> " + ln for ln in lines)
    removed = "\n".join("-" + ln for ln in lines)
    deep = "\n".join(" " * 12 + ln for ln in lines)
    strings = ",\n".join(json.dumps(ln) for ln in lines)
    twice = json.dumps(json.dumps({"k": "\n".join(lines)}))
    headers = "\n".join([BEGIN, "Proc-Type: 4,ENCRYPTED", "DEK-Info: AES-256-CBC,00AA", "", *BODY, END])
    block = "\n".join(lines).replace("PRIVATE KEY", "PGP PRIVATE KEY BLOCK")
    for text in (numbered, quoted, removed, deep, strings, twice, headers, block):
        shown = _run(f"before\n{text}\nafter\n")
        assert not any(part in shown for part in BODY), text
        assert shown.startswith("before\n") and shown.endswith("\nafter\n")


def test_what_follows_a_lone_mark_stays():
    hashes = "\n".join("0123456789abcdef0123456789abcdef01234567" for _ in range(5))
    assert _run(f"{BEGIN}\n{hashes}\n/usr/local/lib/python3/site/internationalizationConfiguration\n") is None


def test_a_secret_of_this_session_is_hidden_wherever_it_is_printed():
    for name in ("SERVICE_TOKEN", "SOME_API_KEY", "DB_PASSWORD", "CANOPY_WEB_PAT"):
        assert _run(f"{name}={TOKEN}\nAuthorization: Bearer {TOKEN}\n", {name: TOKEN}) == \
            f"{name}=[hidden]\nAuthorization: Bearer [hidden]\n"


def test_what_is_no_secret_is_left_alone():
    env = {"THREAD_KEY": TOKEN, "TOKEN_FILE": TOKEN, "KEY_TOKEN": "/home/a/very/long/path/1", "A_TOKEN": "short1",
           "B_TOKEN": "https://example.org/some/page/1", "TOKENIZERS": TOKEN, "C_PASSWORD": "justaverylongordinaryword"}
    assert _run("\n".join(env.values()) + "\n", env) is None
    assert _run(f'if "{BEGIN}" in text and "{END}" in text: pass\n') is None
    assert _run("-----BEGIN PUBLIC KEY-----\n" + BODY[0] + "\n-----END PUBLIC KEY-----\n") is None


def test_the_saved_copy_of_a_long_output_is_cleaned_too(tmp_path):
    saved = tmp_path / "tool-results" / "x.txt"
    saved.parent.mkdir()
    text = "\n".join([BEGIN, *BODY, END, "after"])
    saved.write_text(text)
    _run(text, persistedOutputPath=str(saved))
    assert saved.read_text() == f"{BEGIN}[hidden]{END}\nafter"


def test_a_large_output_costs_little():
    for text in ("A" * 5_000_000, (BEGIN + "\n") * 100_000, BEGIN + "\n" + ("A" * 64 + "\n") * 60_000 + "!"):
        start = time.process_time()
        guard.hide_secrets(text)
        assert time.process_time() - start < limit(2)
