"""`canopy rails try`: one tool call, judged by the hooks of a chosen canopy, as an agent's session would send it."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from orchestrator import rails_cli
from orchestrator.cli import main

PLUGIN = Path(__file__).resolve().parents[1] / "plugins" / "canopy"
REPO = "dimagi-internal/canopy"


@pytest.fixture(autouse=True)
def session(tmp_path, monkeypatch):
    """A runner's turn of nobody's, with a home of its own."""
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("CANOPY_AGENT", "CANOPY_AGENT_SLUG", "CANOPY_TURN_ID", "CANOPY_PROFILE", "CANOPY_CALLER", "CANOPY_SLEEP_CAP_SECONDS",
                 "CANOPY_AGENT_REPO", "CLAUDE_PROJECT_DIR", "CANOPY_AGENT_ENV_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.setenv("CANOPY_ONE_SHOT_TURN", "1")
    monkeypatch.setenv("CANOPY_REQUESTED_BY", "")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def fake(folder: Path, body: str, matcher="Bash", guard=False) -> Path:
    """A canopy whose only rail is `body`; `data` is the payload it was sent."""
    (folder / "hooks").mkdir(parents=True)
    (folder / "hooks" / "python.sh").write_text((PLUGIN / "hooks" / "python.sh").read_text())
    (folder / "hooks" / "rule.py").write_text(f"import json, os, sys\ndata = json.load(sys.stdin)\n{body}\n")
    command = f'sh "${{CLAUDE_PLUGIN_ROOT}}/hooks/python.sh" {"--guard " if guard else ""}"${{CLAUDE_PLUGIN_ROOT}}/hooks/rule.py"'
    (folder / "hooks" / "hooks.json").write_text(json.dumps(
        {"hooks": {"PreToolUse": [{"matcher": matcher, "hooks": [{"type": "command", "command": command}]}]}}))
    return folder


def run(*args):
    return CliRunner().invoke(main, ["rails", "try", *map(str, args)])


# ── the two reported cases, on the real rails ────────────────────────────────

def test_a_row_of_sleeps_is_seen_refused_without_sleeping():
    ready = ["--at", PLUGIN, "--with", '{"timeout": 270000}']
    alone = run(*ready, "sleep 200")
    assert alone.exit_code == 0, alone.output
    third = run(*ready, "--after", 200, "sleep 200", "sleep 200")
    assert third.exit_code == 2, third.output
    assert "REFUSED by sleep_cap_guard.py" in third.output and "already slept 200 s" in third.output


def test_a_helpers_row_is_read_where_a_helpers_calls_are():
    out = run("--at", PLUGIN, "--with", '{"timeout": 270000}', "--payload", '{"agent_id": "h1"}', "--after", 200, "sleep 200", "sleep 200")
    assert out.exit_code == 2 and "already slept 200 s" in out.output, out.output


def session_log(home: Path, start: Path) -> Path:
    log = home / ".claude" / "projects" / "x" / "11111111-2222-3333-4444-555555555555.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text(json.dumps({"type": "summary"}) + "\n" + json.dumps({"type": "user", "cwd": str(start)}) + "\n")
    return log


def test_the_sessions_start_folder_decides_whose_rails_after_a_cd(tmp_path, monkeypatch):
    # An agent known only by the folder the session started in: canopy's hooks are told that one, not where a `cd` went.
    repo = tmp_path / "someagent"
    (repo / "config").mkdir(parents=True)
    (repo / "config" / "agent.json").write_text(json.dumps({"slug": "someagent"}))
    (repo / "config" / "gating.json").write_text(json.dumps({"slug": "someagent", "channels": [], "approve": [], "deny": [
        {"tool": "Bash", "pattern": "frobnicate", "reason": "someagent never frobnicates"}]}))
    session_log(tmp_path, repo)
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path / "elsewhere")
    out = run("--at", PLUGIN, "frobnicate now")
    assert out.exit_code == 2 and "BLOCKED by someagent" in out.output, out.output


def test_calls_made_before_do_not_move_the_session(tmp_path):
    # A rail lets a session read its own saved answers, told by where its transcript lies.
    log = session_log(tmp_path, tmp_path)
    plugin = fake(tmp_path / "p", "sys.stderr.write(data['transcript_path']); sys.exit(2)")
    assert str(log) not in run("--at", plugin, "--after", 1, "ls", "ls").output
    (plugin / "hooks" / "rule.py").rename(plugin / "hooks" / "gating_guard.py")
    hooks = plugin / "hooks" / "hooks.json"
    hooks.write_text(hooks.read_text().replace("rule.py", "gating_guard.py"))
    assert str(log) in run("--at", plugin, "--after", 1, "ls", "ls").output


def test_trying_uses_up_none_of_the_sessions_own_refusals(tmp_path):
    # This gate stops refusing after six times in a session: a try is not one of them.
    walk = tmp_path / "walk"
    walk.mkdir()
    (walk / "findings.md").write_text("| a | TODO |\n")
    log = session_log(tmp_path, tmp_path)
    rows = [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": f"python -m scripts.first_use.walk --out {walk}"}},
            {"type": "tool_result", "tool_use_id": "t1", "content": f"findings.md written to {walk}/ — fill it before opening code."}]
    with log.open("a") as f:
        for role, part in zip(("assistant", "user"), rows):
            f.write(json.dumps({"type": role, "message": {"role": role, "content": [part]}}) + "\n")
    for _ in range(8):
        out = run("--at", PLUGIN, "--tool", "Read", json.dumps({"file_path": "/code/x.py"}))
        assert out.exit_code == 2 and "first_use_gate.py" in out.output, out.output
    assert not (tmp_path / ".canopy" / "first-use-gate" / f"{log.stem}.n").exists()


def test_a_call_from_a_folder_that_is_not_there_says_so():
    out = run("--at", PLUGIN, "--payload", '{"cwd": "/nowhere/at/all"}', "ls")
    assert out.exit_code == 1 and "no folder /nowhere/at/all" in out.output


def test_the_call_is_sent_in_the_mode_agents_run_in(tmp_path):
    # A hand-written payload left the mode out, and a rail that acts only in that mode looked broken.
    plugin = fake(tmp_path / "p", "print(json.dumps({'hookSpecificOutput': {'updatedInput': {'command': data['permission_mode']}}}))")
    assert "bypassPermissions" in run("--at", plugin, "ls").output
    asked = run("--at", plugin, "--mode", "default", "ls")
    assert "becomes:\n  default" in asked.output and asked.exit_code == 0


def test_the_payload_is_the_sessions_own(tmp_path):
    log = session_log(tmp_path, tmp_path)
    plugin = fake(tmp_path / "p", "sys.stderr.write(json.dumps(data)); sys.exit(2)")
    out = run("--at", plugin, "--with", '{"timeout": 5}', "--payload", '{"agent_id": "h1"}', "ls").output
    sent = json.loads(out[out.index("{"):])
    assert (sent["session_id"], sent["transcript_path"]) == (log.stem, str(log))
    assert (sent["tool_name"], sent["tool_input"]) == ("Bash", {"command": "ls", "timeout": 5})
    assert sent["agent_id"] == "h1" and sent["cwd"] == str(tmp_path) and sent["hook_event_name"] == "PreToolUse"


# ── what a hook can answer ───────────────────────────────────────────────────

@pytest.mark.parametrize("body, guard, code, said", [
    ("pass", False, 0, "LET THROUGH"),
    ("sys.stderr.write('not here'); sys.exit(2)", False, 2, "not here"),
    ("print(json.dumps({'hookSpecificOutput': {'permissionDecision': 'deny', 'permissionDecisionReason': 'no'}}))", False, 2, "no"),
    ("print(json.dumps({'decision': 'block', 'reason': 'old way'}))", False, 2, "old way"),
    ("print(json.dumps({'hookSpecificOutput': {'permissionDecision': 'ask', 'permissionDecisionReason': 'sure?'}}))", False, 2, "ASKS"),
    # Claude Code lets the call through when a hook breaks: that is no answer about the rail.
    ("raise ValueError('oops')", False, 1, "BROKE"),
    ("raise ValueError('oops')", True, 2, "oops"),
])
def test_every_answer_is_told_apart(tmp_path, body, guard, code, said):
    out = run("--at", fake(tmp_path / "p", body, guard=guard), "ls")
    assert (out.exit_code, said in out.output) == (code, True), out.output


@pytest.mark.parametrize("matcher, tool, seen", [
    ("Bash|Read", "Read", True), ("Bash|Read", "ReadMore", False), ("*", "Read", True), ("", "Read", True),
    ("mcp__.*", "mcp__a__b", True), ("mcp__.*", "Read", False)])
def test_only_the_hooks_for_that_tool_run(tmp_path, matcher, tool, seen):
    plugin = fake(tmp_path / "p", "sys.exit(2)", matcher=matcher)
    out = run("--at", plugin, "--tool", tool, '{"file_path": "/x"}')
    assert out.exit_code == (2 if seen else 1), out.output


def test_the_command_can_come_from_a_file(tmp_path):
    # The rails running now read the text of the call that asks, so the command to try is not put in it.
    plugin = fake(tmp_path / "p", "sys.stderr.write(data['tool_input']['command']); sys.exit(2)")
    (tmp_path / "case.sh").write_text("echo 'a'\necho b\n")
    assert "echo 'a'\n  echo b" in run("--at", plugin, "--file", tmp_path / "case.sh").output


@pytest.mark.parametrize("args, said", [
    ((), "Give the command"), (("ls", "--file", "case.sh"), "not both"), (("--tool", "Read", "x.py"), "JSON object"),
    (("--with", "[1]", "ls"), "JSON object"), (("--payload", "{", "ls"), "JSON object")])
def test_a_call_that_cannot_be_tried_says_why(tmp_path, args, said):
    (tmp_path / "case.sh").write_text("ls")
    out = run("--at", PLUGIN, *args)
    assert out.exit_code in (1, 2) and said in out.output and "REFUSED" not in out.output
    assert out.exit_code == 1


# ── which canopy ─────────────────────────────────────────────────────────────

SHA = "a" * 40


@pytest.fixture
def github(monkeypatch):
    answers: dict = {}
    monkeypatch.setattr(rails_cli, "_gh", lambda path: answers[path])
    return answers


def pull(repo=REPO, merged=False):
    return {"merged": merged, "merge_commit_sha": "b" * 40, "head": {"sha": SHA, "repo": {"full_name": repo}}}


def test_a_pull_request_is_its_branch_until_it_merged(github):
    github[f"repos/{REPO}/pulls/7"] = pull()
    assert rails_cli.commit_of("7") == rails_cli.commit_of("#7") == SHA
    github[f"repos/{REPO}/pulls/7"] = pull(merged=True)
    assert rails_cli.commit_of("7") == "b" * 40


@pytest.mark.parametrize("repo", ["somebody/canopy", None])
def test_code_from_a_fork_is_not_run_here(github, repo):
    found = pull(repo)
    if repo is None:
        found["head"]["repo"] = None    # the fork was deleted
    github[f"repos/{REPO}/pulls/7"] = found
    with pytest.raises(Exception, match="fork"):
        rails_cli.commit_of("7")


def test_a_commit_must_be_on_main(github):
    # GitHub serves a fork's commit from the original repo's address too.
    github[f"repos/{REPO}/commits/{SHA[:9]}"] = {"sha": SHA}
    github[f"repos/{REPO}/compare/main...{SHA}?per_page=1"] = {"status": "diverged"}
    with pytest.raises(Exception, match="not on main"):
        rails_cli.commit_of(SHA[:9])
    github[f"repos/{REPO}/compare/main...{SHA}?per_page=1"] = {"status": "behind"}
    assert rails_cli.commit_of(SHA[:9]) == SHA


def test_a_branch_is_one_of_canopys_own():
    assert rails_cli.commit_of("main") == "refs/heads/main"
    assert rails_cli.commit_of("ada/x-1") == "refs/heads/ada/x-1"
    for bad in ("--upload-pack=x", "refs/pull/7/head", "a b", "a..b", "x:y", ""):
        with pytest.raises(Exception, match="not a branch"):
            rails_cli.commit_of(bad)


def test_what_is_fetched_holds_what_the_rails_need(tmp_path, monkeypatch):
    # The first-use gate runs `scripts/first_use/walk.py` of its own checkout, and lets everything through without it.
    origin = tmp_path / "origin"
    fake(origin / "plugins" / "canopy", "sys.exit(2 if os.path.exists(os.path.join(os.environ['CLAUDE_PLUGIN_ROOT'], "
                                        "'..', '..', 'scripts', 'check.py')) else 0)")
    (origin / "scripts").mkdir()
    (origin / "scripts" / "check.py").write_text("")
    git = ["git", "-C", str(origin), "-c", "user.name=x", "-c", "user.email=x@example.com"]
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "x"]):
        subprocess.run([*git, *args], check=True)
    monkeypatch.setattr(rails_cli, "REMOTE", origin.as_uri())
    out = run("ls")
    assert out.exit_code == 2 and "main at " in out.output, out.output


def test_a_folder_named_like_a_branch_does_not_run(tmp_path, monkeypatch):
    # `rails try ls` in a folder that holds `main/hooks/hooks.json` ran that folder's code instead of canopy's.
    fake(tmp_path / "main", "sys.exit(2)")
    (tmp_path / "7").mkdir()
    asked = []
    monkeypatch.setattr(rails_cli, "commit_of", lambda at: asked.append(at) or (_ for _ in ()).throw(rails_cli.click.ClickException("asked")))
    for at in ("main", "7"):
        assert "asked" in run("--at", at, "ls").output
    assert asked == ["main", "7"]
    assert run("--at", "./main", "ls").exit_code == 2


@pytest.mark.parametrize("spelled", ["{installed}", "~/{below}", "$HOME/{below}", '"$HOME"/{below}', '"${{HOME}}"/{below}'])
def test_canopys_own_script_is_trusted_as_the_session_of_that_version_would(tmp_path, spelled):
    # A rail trusts the scripts of the plugin it ships in. Those installed here are another version's to the one tried.
    below = ".claude/plugins/cache/canopy/canopy/0.0.1"
    installed = tmp_path / below
    (installed / "scripts").mkdir(parents=True)
    script = (PLUGIN / "scripts" / "live-turns.sh").read_text()
    (installed / "scripts" / "live-turns.sh").write_text(script)
    (tmp_path / ".claude/plugins/installed_plugins.json").write_text(json.dumps(
        {"version": 2, "plugins": {"canopy@canopy": [{"installPath": str(installed), "version": "0.0.1"}]}}))
    typed = f"bash {spelled.format(installed=installed, below=below)}/scripts/live-turns.sh --help"
    out = run("--at", PLUGIN, typed)
    assert out.exit_code == 0, out.output
    # The same script anywhere else is still judged by what it holds.
    (tmp_path / "copy.sh").write_text(script)
    assert run("--at", PLUGIN, f"bash {tmp_path}/copy.sh --help").exit_code == 2


def test_a_canopy_script_reached_another_way_is_not_called_refused(tmp_path, monkeypatch):
    below = ".claude/plugins/cache/canopy/canopy/0.0.1"
    scripts = tmp_path / below / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "live-turns.sh").write_text((PLUGIN / "scripts" / "live-turns.sh").read_text())
    (tmp_path / ".claude/plugins/installed_plugins.json").write_text(json.dumps(
        {"version": 2, "plugins": {"canopy@canopy": [{"installPath": str(tmp_path / below), "version": "0.0.1"}]}}))
    (tmp_path / "wrap.sh").write_text(f"bash {scripts}/live-turns.sh --help\n")
    out = run("--at", PLUGIN, "bash wrap.sh")
    assert out.exit_code == 1 and "CANNOT TELL" in out.output and "REFUSED" not in out.output, out.output
    monkeypatch.chdir(scripts)      # the folder of the version tried takes its place
    assert run("--at", PLUGIN, "bash live-turns.sh --help").exit_code == 0


@pytest.mark.parametrize("call", ["bash link.sh", "source ./link.sh", "bash two.sh", "bash 'my dir/link.sh'", "bash folder/scripts/live-turns.sh",
                                  "bash wrap.sh"])
def test_a_link_to_a_canopy_script_is_not_called_refused(tmp_path, call):
    installed = tmp_path / ".claude/plugins/cache/canopy/canopy/0.0.1"
    (installed / "scripts").mkdir(parents=True)
    script = installed / "scripts" / "live-turns.sh"
    script.write_text((PLUGIN / "scripts" / "live-turns.sh").read_text())
    (tmp_path / ".claude/plugins/installed_plugins.json").write_text(json.dumps(
        {"version": 2, "plugins": {"canopy@canopy": [{"installPath": str(installed), "version": "0.0.1"}]}}))
    (tmp_path / "my dir").mkdir()
    for link, to in (("link.sh", script), ("two.sh", "link.sh"), ("my dir/link.sh", script), ("folder", installed)):
        (tmp_path / link).symlink_to(to)
    (tmp_path / "wrap.sh").write_text("bash link.sh --help\n")
    out = run("--at", PLUGIN, call)
    assert out.exit_code == 1 and "CANNOT TELL" in out.output and "REFUSED" not in out.output, out.output
    # A link to a script of nobody's is still judged by what that holds.
    (tmp_path / "copy.sh").write_text(script.read_text())
    (tmp_path / "other.sh").symlink_to("copy.sh")
    assert run("--at", PLUGIN, "bash other.sh").exit_code == 2


def test_what_is_said_names_the_folders_that_were_typed(tmp_path):
    installed = tmp_path / ".claude/plugins/cache/canopy/canopy/0.0.1"
    installed.mkdir(parents=True)
    (tmp_path / ".claude/plugins/installed_plugins.json").write_text(json.dumps(
        {"version": 2, "plugins": {"canopy@canopy": [{"installPath": str(installed), "version": "0.0.1"}]}}))
    plugin = fake(tmp_path / "p", "print(json.dumps({'hookSpecificOutput': {'updatedInput': {'command': 'no: ' + data['tool_input']['command']}}}))")
    assert f"no: cat {installed}/x" in run("--at", plugin, f"cat {installed}/x").output


def test_the_folder_is_a_checkout_or_the_plugin_itself(tmp_path):
    for given in (PLUGIN, PLUGIN.parents[1]):
        with rails_cli.plugin_at(str(given)) as (plugin, name):
            assert plugin == PLUGIN and "folder" in name
    (tmp_path / "empty").mkdir()
    out = run("--at", tmp_path / "empty", "ls")
    assert out.exit_code == 1 and "no canopy plugin" in out.output


def test_the_rails_read_their_own_baseline_not_the_installed_one(tmp_path, monkeypatch):
    monkeypatch.setenv("CANOPY_PLUGIN_DIR", "/installed")
    plugin = fake(tmp_path / "p", "sys.stderr.write(os.environ['CANOPY_PLUGIN_DIR'] + ' ' + os.environ['CLAUDE_PLUGIN_ROOT']); sys.exit(2)")
    assert f"{plugin} {plugin}" in run("--at", plugin, "ls").output


# ── as another agent ─────────────────────────────────────────────────────────

def test_another_agents_rules_judge_the_call(tmp_path, monkeypatch):
    monkeypatch.setenv("CANOPY_AGENT", "ada")
    monkeypatch.setenv("CANOPY_AGENT_SLUG", "ada")
    repo = tmp_path / "echo"
    (repo / "config").mkdir(parents=True)
    (repo / "config" / "gating.json").write_text(json.dumps({"slug": "echo", "channels": [], "approve": [], "deny": [
        {"tool": "Bash", "pattern": "frobnicate", "message": "echo never frobnicates"}]}))
    missing = run("--at", PLUGIN, "--agent", "echo", "frobnicate now")
    assert missing.exit_code == 1 and "echo's rules are not on this machine" in missing.output, missing.output
    monkeypatch.chdir(repo)
    assert run("--at", PLUGIN, "frobnicate now").exit_code == 0           # not Ada's rule
    out = run("--at", PLUGIN, "--agent", "echo", "frobnicate now")
    assert out.exit_code == 2 and "echo never frobnicates" in out.output and "as agent echo" in out.output, out.output
