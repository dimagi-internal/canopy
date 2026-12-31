"""CANOPY_TRIAL: a write is printed and not sent, and the command stops there."""
import json
import os
import re
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
# A name no resolver answers: were a hold to fail, nothing would be reached.
LIVE = "https://canopy.invalid"


def run(code, *, env=None, cwd=None, trial="1"):
    base = {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/"), "CANOPY_WEB_PAT": "pat-of-the-test",
            "PYTHONPATH": str(ROOT / "src")}
    if trial is not None:
        base["CANOPY_TRIAL"] = trial
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=cwd, env={**base, **(env or {})})


@pytest.fixture
def server():
    seen = []

    class H(BaseHTTPRequestHandler):
        def _any(self):
            seen.append((self.command, self.path))
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok": true}')
        do_GET = do_POST = _any

        def log_message(self, *a):
            pass

    s = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_port}", seen
    s.shutdown()


@pytest.fixture
def fake_real_gh(tmp_path):
    """Stands for this machine's own gh: it writes down what reaches it."""
    d = tmp_path / "usrbin"
    d.mkdir()
    log = tmp_path / "gh.log"
    gh = d / "gh"
    gh.write_text(f'#!/bin/sh\necho "$@" >> {log}\necho answered\n')
    gh.chmod(0o755)
    return {"PATH": f"{d}:/usr/bin:/bin", "CANOPY_TRIAL_GH": ""}, lambda: log.read_text() if log.exists() else ""


CALL = f"from orchestrator import canopy_web as w; print(w.call('POST', '/api/x/', %s, base_url='{LIVE}', token='t'))"


def test_a_write_is_printed_with_secrets_hidden_and_stops_the_command():
    r = run(CALL % "{'title': 'hello', 'api_token': 'hush-1', 'note': 'use ghp_abcdefghijklmnop1234 or pat-of-the-test'}"
            + "\nprint('went on')")
    assert r.returncode == 97 and r.stdout == ""
    assert f"POST {LIVE}/api/x/" in r.stderr and "hello" in r.stderr and "CANOPY_TRIAL=0" in r.stderr
    for secret in ("hush-1", "ghp_abcdef", "pat-of-the-test"):
        assert secret not in r.stderr


def test_code_that_swallows_errors_does_not_swallow_the_stop():
    r = run("import orchestrator, urllib.request as u\n"
            f"try: u.build_opener().open(u.Request('{LIVE}/x', data=b'a', method='PURGE'))\n"
            "except Exception: print('swallowed')")
    assert r.returncode == 97 and r.stdout == "" and "1 bytes" in r.stderr


def test_a_stop_lost_inside_a_command_still_ends_it_non_zero():
    r = run("import click, urllib.request as u\nfrom orchestrator.cli import main\n"
            "@main.command('lossy')\ndef lossy():\n"
            f"  try: u.urlopen(u.Request('{LIVE}/x', data=b'a'))\n  except BaseException: print('lost')\n"
            "main(['lossy'])")
    assert r.returncode == 97


def test_a_read_and_a_write_to_this_machine_are_sent(server):
    url, seen = server
    r = run(f"from orchestrator import canopy_web as w\nfor m in ('GET', 'POST'): print(w.call(m, '/api/x/', base_url='{url}', token='t'))")
    assert r.returncode == 0, r.stderr
    assert seen == [("GET", "/api/x/"), ("POST", "/api/x/")]


def test_without_the_variable_nothing_changes(server):
    r = run("import orchestrator, subprocess, urllib.request as u; print(u.OpenerDirector.open.__module__)", trial="0")
    assert r.stdout.strip() == "urllib.request"


@pytest.mark.parametrize("value,mode", [("", ""), ("0", ""), ("off", ""), ("1", "on"), ("yes", "on"), ("tru", "on"),
                                        ("offline", "offline")])
def test_a_value_it_does_not_know_means_on(value, mode):
    from orchestrator import trial
    assert trial.mode({"CANOPY_TRIAL": value}) == mode


def test_signing_in_is_a_read(monkeypatch):
    from orchestrator import trial
    ok = trial.is_sign_in
    assert ok("POST", LIVE + "/api/harness/runners/r/turns/t/agent-token?scope=session", None, {})
    assert ok("POST", LIVE + "/api/agents/ada/machine-login", None, {})
    assert ok("POST", "https://kms.us-east-1.amazonaws.com/", b"{}", {"X-amz-target": "TrentService.DescribeKey"})
    assert not ok("POST", "https://kms.us-east-1.amazonaws.com/", b"{}", {"X-amz-target": "TrentService.CreateKey"})
    assert not ok("POST", LIVE + "/api/harness/turns/", None, {})
    assert not ok("DELETE", LIVE + "/api/agents/ada/machine-login", None, {})


def test_offline_holds_reads_too():
    r = run(f"import orchestrator, urllib.request as u\ntry: u.urlopen('{LIVE}/x')\nexcept u.URLError as e: print(e)", trial="offline")
    assert "offline" in r.stdout


# --- GitHub ---

@pytest.mark.parametrize("args", [
    "pr list", "-R o/r pr view 1", "pr -R o/r checks 1", "run watch 3", "api rate_limit", "api -X GET search -f q=x",
    "api graphql -f query={viewer{login}}", "auth token", "--version", "pr create --help", "search prs x"])
def test_gh_reads(args):
    from orchestrator import trial
    assert trial.gh_reads(args.split())


@pytest.mark.parametrize("args", [
    "pr create --title list", "pr merge 1", "issue close 2", "workflow run d.yml", "api -X POST a", "api -XPATCH a",
    "api --method=DELETE a", "api a -f b=c", "api a --input f", "api graphql -f query=mutation{x}", "api graphql -F query=@f",
    "api graphql --input f", "api graphql -f query={a} -f query=mutation{x}", "some-extension list", "pr newverb",
    "--unknown pr list", "secret set A", "repo delete o/r", "auth login", "api -iXPOST a", "api a -Hx:y -XPUT"])
def test_gh_everything_else_is_held(args):
    from orchestrator import trial
    assert not trial.gh_reads(args.split())


def test_gog_sends_are_held_and_reads_are_not():
    from orchestrator import trial
    env = {"CANOPY_TRIAL": "1"}
    assert trial._judge("gog", ["gmail", "search", "is:unread"], env) == ""
    for args in (["gmail", "send", "--subject", "list"], ["gmail", "labels", "create", "x"], ["--account", "a", "gmail", "search"], []):
        assert trial._judge("gog", args, env) == "write"


def test_gh_write_stops_the_command_and_a_read_goes_out(fake_real_gh):
    env, log = fake_real_gh
    r = run("import orchestrator, subprocess as s\nprint(s.run(['gh','pr','list'],capture_output=True,text=True).stdout)\n"
            "s.run(['gh','pr','merge','1']); print('went on')", env=env)
    assert r.returncode == 97 and "answered" in r.stdout and "went on" not in r.stdout
    assert "gh pr merge 1" in r.stderr and log() == "pr list\n"


def test_a_script_the_command_runs_is_in_trial_too_whatever_env_it_is_given(fake_real_gh):
    env, log = fake_real_gh
    r = run("import orchestrator, subprocess as s\n"
            f"r = s.run(['sh','-c','gh pr merge 1 && echo next; echo $CANOPY_TRIAL'],env={{'PATH':{env['PATH']!r}}},capture_output=True,text=True)\n"
            "print(r.stdout, r.stderr)", env=env)
    assert "next" not in r.stdout and "gh pr merge 1" in r.stdout and "\n1" in "\n" + r.stdout and log() == ""


def test_a_stand_in_for_gh_put_first_on_path_is_used(fake_real_gh, tmp_path):
    env, log = fake_real_gh
    d = tmp_path / "mine"
    d.mkdir()
    (d / "gh").write_text("#!/bin/sh\necho stand-in\n")
    (d / "gh").chmod(0o755)
    r = run("import orchestrator, os, subprocess as s\n"
            f"os.environ['PATH'] = {str(d)!r} + ':' + os.environ['PATH']\n"
            "print(s.run(['gh','pr','merge','1'],capture_output=True,text=True).stdout)", env=env)
    assert "stand-in" in r.stdout and log() == ""


def test_git_push_off_this_machine_is_held_and_a_local_one_works(tmp_path):
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
    bare, repo = tmp_path / "b.git", tmp_path / "r"
    subprocess.run(["git", "init", "-q", "--bare", bare], check=True)
    subprocess.run(["git", "init", "-q", repo], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], cwd=repo, check=True)
    push = "import orchestrator, subprocess as s, sys; sys.exit(s.run(['git','push',%r,'HEAD:refs/heads/x']).returncode)"
    ok = run(push % str(bare), cwd=repo)
    assert ok.returncode == 0, ok.stderr
    for url in ("https://u:hush-2@github.invalid/o/r", "git@github.invalid:o/r"):
        r = run(push % url, cwd=repo)
        assert r.returncode and "not sent: git push" in r.stderr and "hush-2" not in r.stderr


# --- on by default from a clone, in an agent's session ---

@pytest.fixture
def clone(tmp_path):
    return make_clone(tmp_path / "clone")


def make_clone(root):
    """What the resolver takes for a runtime, in a git checkout."""
    for d in (".git", "src/orchestrator", "scripts/ddd", "plugins/canopy/scripts"):
        (root / d).mkdir(parents=True)
    (root / "pyproject.toml").write_text("")
    (root / "plugins/canopy/scripts/canopy-runtime.sh").write_text(RESOLVER.read_text())
    return root


RESOLVER = ROOT / "plugins/canopy/scripts/canopy-runtime.sh"


def by_default(env, root, prefix, cwd="/", argv0="-c"):
    from orchestrator.trial import trial_by_default
    return trial_by_default(env, root, str(prefix), str(cwd), argv0)


def test_a_clone_run_in_an_agents_session_is_a_trial(clone, tmp_path):
    agent, venv = {"CANOPY_AGENT": "ada", "HOME": str(tmp_path)}, clone / ".venv"
    assert by_default(agent, clone, venv)
    assert not by_default({"HOME": str(tmp_path)}, clone, venv), "a person developing canopy"
    assert not by_default({**agent, "CANOPY_RUNTIME_ROOT": str(clone)}, clone, venv), "named as the runtime on purpose"
    (clone / ".git").rmdir()
    assert not by_default(agent, clone, venv), "the plugin's bundled runtime has no .git"


def test_a_clone_run_out_of_another_environment_is_a_trial_too(clone, tmp_path):
    agent, other = {"CANOPY_AGENT": "ada", "HOME": str(tmp_path)}, tmp_path / "other"
    uv = {**agent, "UV_RUN_RECURSION_DEPTH": "1", "VIRTUAL_ENV": str(other)}
    assert by_default(uv, clone, other, cwd=clone), "uv run --isolated, or UV_PROJECT_ENVIRONMENT, in the clone"
    assert by_default({**agent, "PYTHONPATH": f"/x:{clone}/src"}, clone, "/usr"), "another Python, pointed at the source"


def test_an_installed_canopy_is_never_a_trial(clone, tmp_path):
    """Installed from a clone, editable ones included: its source is the clone's, its use is real."""
    agent, tool = {"CANOPY_AGENT": "ada", "HOME": str(tmp_path)}, tmp_path / "tools/canopy"
    assert not by_default(agent, clone, tool, cwd=clone), "uv tool install --editable, run in the clone"
    under = {**agent, "UV_RUN_RECURSION_DEPTH": "1", "VIRTUAL_ENV": str(tmp_path / "agent/.venv")}
    assert not by_default(under, clone, tool, cwd=clone), "the same, called by a script `uv run` started"
    assert not by_default(under, clone, tmp_path / "agent/.venv", cwd=tmp_path), "an agent's project that depends on the clone"
    assert not by_default(agent, clone, clone / ".venv", argv0=str(tmp_path / "bin/canopy")), "a link on PATH into the clone's .venv"


@pytest.mark.parametrize("where", [".claude/plugins/marketplaces/canopy", "emdash-projects/canopy", "emdash/repositories/canopy",
                                   "config-elsewhere/plugins/marketplaces/canopy"])
def test_the_clones_the_plugin_resolver_names_are_real(tmp_path, where):
    root = make_clone(tmp_path / "home" / where)
    assert not by_default({"CANOPY_AGENT": "ada", "HOME": "/another"}, root, root / ".venv")
    assert len(re.findall(r'^  "\$HOME/', RESOLVER.read_text(), re.M)) == 3, "a new rung: name it in trial._RESOLVER_CLONES"


@pytest.mark.parametrize("worktree", [False, True])
@pytest.mark.parametrize("how", ["its own script", "CANOPY_RUNTIME_ROOT"])
def test_whatever_the_resolver_hands_out_is_real(clone, tmp_path, how, worktree):
    if worktree:
        (clone / ".git").rmdir()
        (tmp_path / "gitdir").mkdir()
        (clone / ".git").write_text("gitdir: ../gitdir\n")
    agent = {"CANOPY_AGENT": "ada", "HOME": str(tmp_path)}
    script, env = clone / "plugins/canopy/scripts/canopy-runtime.sh", {"PATH": os.environ["PATH"], **agent}
    if how == "CANOPY_RUNTIME_ROOT":
        script, env = RESOLVER, {**env, "CANOPY_RUNTIME_ROOT": str(clone)}

    def resolve(trial):
        r = subprocess.run(["bash", str(script)], env={**env, "CANOPY_TRIAL": trial}, capture_output=True, text=True)
        assert r.stdout.strip() == str(clone), r.stderr

    resolve("1")
    assert by_default(agent, clone, clone / ".venv"), "asked for in a trial, it stays one"
    resolve("")
    assert not by_default(agent, clone, clone / ".venv")


# --- the suite itself ---

def test_this_suite_runs_offline_and_so_do_its_children():
    assert os.environ["CANOPY_TRIAL"] == "offline"
    code = f"import orchestrator, urllib.request as u; u.urlopen('{LIVE}/x', b'a')"
    r = subprocess.run([sys.executable, "-c", code], env={"PATH": os.environ["PATH"], "PYTHONPATH": str(ROOT / "src")},
                       capture_output=True, text=True)
    assert r.returncode == 97, r.stderr


def test_no_module_goes_out_by_a_way_trial_mode_does_not_see():
    """Only urllib is held; another HTTP client would send for real."""
    other = re.compile(r"^\s*(?:import|from) (?:requests|httpx|aiohttp|urllib3|websockets?)\b"
                       r"|HTTPS?Connection\(|os\.(?:exec|spawn|posix_spawn|system)", re.M)
    found = [str(p.relative_to(ROOT)) for d in ("src", "scripts") for p in (ROOT / d).rglob("*.py")
             if p.name != "trial.py" and other.search(p.read_text())]
    assert not found
