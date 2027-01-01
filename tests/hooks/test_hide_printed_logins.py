"""A command that prints Playwright's call log must not print the login in it.

Why: an uncaught Playwright request error lists every header sent. A one-off script run with an
agent's saved login put the live session cookie into the conversation, and the login had to be
ended. Every value here is invented, and every request goes to this machine.

Claude Code lets a hook replace the output of a command that succeeded but not of one that failed,
so there are two halves: `hide_call_log_values.cjs` (in Node, before it is printed) and
`credential_guard.py` (after a call that succeeded).
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[2] / "plugins/canopy/hooks"
_SPEC = importlib.util.spec_from_file_location("credential_guard_logins", HOOKS / "credential_guard.py")
guard = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(guard)

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(not NODE or os.name == "nt", reason="needs node and a POSIX shell")

SECRET = "INVENTED"
LOG = """apiRequestContext.get: socket hang up
Call log:
  - → GET https://labs.example.org/labs/workflow/1/run/
    - user-agent: Playwright/1.59.1
    - accept: */*
    - authorization: Bearer INVENTED.bearer
    - cookie: sessionid=INVENTEDsession; csrftoken=INVENTED"csrf"; theme=INVENTED=dark
  - ← 302 Found
    - set-cookie: sessionid=INVENTEDnext; Path=/; expires=Tue, 29 Dec 2026 17:08:55 GMT; HttpOnly
    - location: /login
"""
HIDDEN = """apiRequestContext.get: socket hang up
Call log:
  - → GET https://labs.example.org/labs/workflow/1/run/
    - user-agent: Playwright/1.59.1
    - accept: */*
    - authorization: Bearer [hidden]
    - cookie: sessionid=[hidden]; csrftoken=[hidden]; theme=[hidden]
  - ← 302 Found
    - set-cookie: sessionid=[hidden]; Path=/; expires=Tue, 29 Dec 2026 17:08:55 GMT; HttpOnly
    - location: /login
"""


def _dim(text):
    """As Playwright prints it to a colour terminal, and as console.log colours a list of lines."""
    return "".join(f"\x1b[2m{ln}\x1b[22m\n" for ln in text.splitlines())


# ── before it is printed: the session's Node processes ──────────────────────

@pytest.fixture()
def shell(tmp_path):
    """Run a command the way Claude Code does: the session env file first, then the command."""
    home = tmp_path / "a home"          # a space in the path must not break NODE_OPTIONS
    home.mkdir()
    env_file = tmp_path / "session.env"
    env = {"HOME": str(home), "PATH": os.path.dirname(NODE or "") + ":/usr/bin:/bin"}
    subprocess.run([sys.executable, str(HOOKS / "agent_session_start.py")], input="{}", text=True, check=True,
                   env={**env, "CANOPY_AGENT": "eva", "CANOPY_TURN_ID": "t-1", "PATH": "/nonexistent",
                        "CLAUDE_ENV_FILE": str(env_file)}, capture_output=True, timeout=30)

    def run(command, **extra):
        return subprocess.run(["bash", "-c", f". '{env_file}' && {command}"], cwd=tmp_path, text=True,
                              env={**env, **extra}, capture_output=True, timeout=60)
    run.home = home
    return run


def _without_the_preload():
    """This environment as it is where nothing hides logins: an agent's own session preloads the hiding."""
    return {k: v for k, v in os.environ.items() if k != "NODE_OPTIONS"}


def _script(tmp_path, body, name="probe.cjs"):
    (tmp_path / name).write_text(f"const LOG = {json.dumps(LOG)};\n{body}\n", encoding="utf-8")
    return f"node {name}"


@needs_node
def test_an_uncaught_error_keeps_its_text_and_exit_code_but_not_the_login(shell, tmp_path):
    cmd = _script(tmp_path, "throw new Error(LOG);")
    plain = subprocess.run(["bash", "-c", cmd], cwd=tmp_path, capture_output=True, text=True, timeout=60,
                           env=_without_the_preload())
    assert SECRET in plain.stderr, "without the fix the login is printed"
    r = shell(cmd)
    assert r.returncode == plain.returncode == 1
    assert HIDDEN in r.stderr and SECRET not in r.stdout + r.stderr


@needs_node
def test_rejections_causes_and_the_log_list_are_covered(shell, tmp_path):
    r = shell(_script(tmp_path, """
        const inner = Object.assign(new Error(LOG), { log: LOG.split('\\n') });
        Promise.reject(new Error('outer', { cause: inner }));"""))
    assert r.returncode == 1 and "outer" in r.stderr and "[hidden]" in r.stderr
    assert SECRET not in r.stderr


@needs_node
def test_playwrights_own_log_is_clean_however_a_script_prints_it(shell, tmp_path):
    """Both shapes Playwright has used to log a header. A caught error, printed as JSON, no longer
    has the value in it at all."""
    pkg = tmp_path / "node_modules/playwright-core"
    pkg.mkdir(parents=True)
    pkg.joinpath("index.js").write_text("""
        exports.get = (headers) => { const lines = []; const progress = { log: (l) => lines.push(l) };
          const fetchLog = (l) => lines.push(l);
          for (const [name, value] of headers) progress.log(`  ${name}: ${value}`);
          for (const [name, value2] of headers) fetchLog(`  ${name}: ${value2}`);
          throw new Error('Call log:\\n' + lines.join('\\n')); };""", encoding="utf-8")
    r = shell(_script(tmp_path, """
        try { require('playwright-core').get([['Cookie', 'a=INVENTED; b=INVENTED'], ['accept', '*/*']]); }
        catch (e) { console.log(JSON.stringify({ e: e.message })); process.exit(3); }"""))
    assert r.returncode == 3, r.stderr
    assert json.loads(r.stdout)["e"] == "Call log:\n" + "\n".join(
        ["  Cookie: a=[hidden]; b=[hidden]", "  accept: */*"] * 2)


def _real_playwright():
    try:
        import playwright
    except ImportError:
        return None
    pkg = Path(playwright.__file__).parent / "driver/package"
    return pkg if (pkg / "package.json").is_file() else None


@needs_node
@pytest.mark.skipif(_real_playwright() is None, reason="needs the browser extra")
@pytest.mark.parametrize("ending", ["throw e;", "console.error(e); process.exit(1);",
                                    "console.log(JSON.stringify([e.message, e.log]));"])
def test_the_real_playwright_does_not_print_the_login(shell, tmp_path, ending):
    """The canary: when Playwright rewords its call log so that the preload misses it, this fails."""
    cmd = _script(tmp_path, f"""
        const {{ request }} = require({json.dumps(str(_real_playwright()))});
        const server = require('http').createServer((q) => q.socket.destroy());
        server.listen(0, '127.0.0.1', async () => {{
          const ctx = await request.newContext({{ extraHTTPHeaders: {{
            cookie: 'sessionid=INVENTED; csrftoken=INVENTED', authorization: 'Bearer INVENTED' }} }});
          try {{ await ctx.get('http://127.0.0.1:' + server.address().port + '/'); }}
          catch (e) {{ server.close(); await ctx.dispose(); {ending} }}
        }});""")
    plain = subprocess.run(["bash", "-c", cmd], cwd=tmp_path, capture_output=True, text=True, timeout=60,
                           env=_without_the_preload())
    assert SECRET in plain.stdout + plain.stderr, "the probe no longer reproduces the leak"
    r = shell(cmd)
    out = r.stdout + r.stderr
    assert r.returncode == plain.returncode
    assert "sessionid=[hidden]; csrftoken=[hidden]" in out and SECRET not in out


@needs_node
def test_other_programs_run_and_print_as_before(shell, tmp_path):
    cmd = _script(tmp_path, "process.stdout.write(LOG); console.error('x'); process.exitCode = 7;")
    r = shell(cmd)
    assert (r.returncode, r.stdout, r.stderr) == (7, LOG, "x\n")
    r = shell(_script(tmp_path, "process.on('uncaughtException', (e) => console.log('kept', e.message)); throw new Error('m');"))
    assert (r.returncode, r.stdout, r.stderr) == (0, "kept m\n", "")


@needs_node
def test_a_node_options_already_set_is_kept(shell):
    r = shell("node -p 'process.execArgv.length + process.env.NODE_OPTIONS'",
              NODE_OPTIONS="--max-old-space-size=300")
    assert r.returncode == 0, r.stderr
    assert "--max-old-space-size=300 --require=" in r.stdout


@needs_node
def test_a_missing_copy_never_stops_a_command(shell):
    shutil.rmtree(shell.home / ".canopy/node")
    r = shell("node -p 1")
    assert (r.returncode, r.stdout, r.stderr) == (0, "1\n", "")


# ── after a call that succeeded: Claude Code's own result ───────────────────

def _hook(response, event="PostToolUse", tool="Bash"):
    r = subprocess.run([sys.executable, str(HOOKS / "credential_guard.py")], capture_output=True, text=True, timeout=30,
                       input=json.dumps({"hook_event_name": event, "tool_name": tool, "session_id": "s",
                                         "tool_input": {"command": "cat err.log"}, "tool_response": response}))
    assert r.returncode == 0 and r.stderr == ""
    return json.loads(r.stdout)["hookSpecificOutput"] if r.stdout else None


@pytest.mark.parametrize("wrap", [lambda t: t, _dim, lambda t: t.replace("\n", "\r\n")],
                         ids=["plain", "colour", "crlf"])
def test_a_printed_call_log_is_replaced_in_the_result(wrap):
    before = {"stdout": wrap(LOG) + "tail\n", "stderr": "x", "interrupted": False, "isImage": False}
    out = _hook(before)
    assert out == {"hookEventName": "PostToolUse",
                   "updatedToolOutput": {**before, "stdout": wrap(HIDDEN) + "tail\n"}}
    assert _hook(out["updatedToolOutput"]) is None, "already hidden: nothing to replace"


def test_a_log_printed_as_json_or_as_a_list_is_covered():
    as_json = json.dumps({"error": LOG, "next": "kept"}, ensure_ascii=False)
    assert json.loads(guard.hide_call_log(as_json)) == {"error": HIDDEN, "next": "kept"}
    as_list = json.dumps(LOG.replace('"csrf"', "").splitlines(), ensure_ascii=False)
    assert json.loads(guard.hide_call_log(as_list)) == HIDDEN.splitlines()
    inspected = "Call log:\n    \x1b[32m'    - cookie: a=INVENTED; b=INVENTED'\x1b[39m,\n    '    - cookie: c=INVENTED\\n' +\n"
    assert guard.hide_call_log(inspected) == (
        "Call log:\n    \x1b[32m'    - cookie: a=[hidden]; b=[hidden]'\x1b[39m,\n    '    - cookie: c=[hidden]\\n' +\n")


@pytest.mark.parametrize("text", ["ordinary\n" * 5000, "  - cookie: chocolate\n", "Call log:\n  - waiting for cookie: x\n",
                                  "Cookie: a=b\r\n", ""])
def test_ordinary_output_is_left_alone(text):
    assert guard.hide_call_log(text) == text
    assert _hook({"stdout": text, "stderr": "", "interrupted": False, "isImage": False}) is None


def test_a_long_output_is_cleaned_in_the_file_it_was_saved_to(tmp_path):
    saved = tmp_path / "tool-results" / "b1.txt"
    saved.parent.mkdir()
    filler = b"line \xff\r\n" * 9000
    saved.write_bytes(filler + LOG.encode() + filler)
    out = _hook({"stdout": "line\n" * 6000, "stderr": "", "interrupted": False, "isImage": False,
                 "persistedOutputPath": str(saved), "persistedOutputSize": saved.stat().st_size})
    assert "updatedToolOutput" not in out, "the part Claude sees had nothing to hide"
    assert saved.read_bytes() == filler + HIDDEN.encode() + filler


def test_a_file_that_is_not_claude_codes_is_never_written(tmp_path):
    mine = tmp_path / "err.log"
    mine.write_text(LOG, encoding="utf-8")
    _hook({"stdout": LOG, "stderr": "", "persistedOutputPath": str(mine)})
    assert mine.read_text(encoding="utf-8") == LOG


def test_odd_results_do_not_break_the_hook():
    for response in (None, "text", ["x"], {"stdout": None}, {"stdout": LOG, "persistedOutputPath": 5}):
        _hook(response)
    assert _hook({"stdout": LOG}, tool="mcp__x__y") is None


def test_a_credential_failure_in_the_same_result_still_answers(monkeypatch, capsys):
    """Both answers go out in one: the note about the login, and the replaced output."""
    import io
    monkeypatch.setattr(guard, "after_tool", lambda data: {"hookSpecificOutput": {
        "hookEventName": "PostToolUse", "additionalContext": data["tool_response"]["stdout"]}})
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(
        {"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_response": {"stdout": LOG}})))
    guard.main([])
    out = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert out["additionalContext"] == HIDDEN and out["updatedToolOutput"] == {"stdout": HIDDEN}
