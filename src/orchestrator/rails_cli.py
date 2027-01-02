"""`canopy rails try` — one tool call, judged by the rails of a chosen canopy, without running it.

Whoever merges a rail wants to see it work, and cannot: this machine's installed canopy is older, and a session keeps
the hooks it started with. Written by hand, the stand-in for Claude Code left out the permission mode, and a rail that
acts only in that mode looked broken. So this sends what Claude Code sends: the PreToolUse hooks of that canopy's own
`hooks.json` whose matcher fits the tool, each given the payload of the session that asks.

    canopy rails try 'gh pr merge 12'                       the rails on main, not installed here yet
    canopy rails try --at 1640 'gh pr merge 12'             a pull request (merged: what it merged as)
    canopy rails try --at installed --file case.sh          the ones this machine runs, a command kept in a file
    canopy rails try --agent echo 'gog gmail send'          as another agent's call, by that agent's rules
    canopy rails try --after 200 'sleep 200' 'sleep 200'    a rail that counts what the session did before

The rails running now read the text of this command too: a case they refuse goes in a file (`--file`).

The rails run HERE, as you, so only canopy's own branches and commits are fetched. A fork's code is not run: check it out
and read it, then name the folder (`./canopy`).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import click

from orchestrator.doctor import _installed_plugin_dir
from orchestrator.secret_cli import SESSION_ENV

REPO = "dimagi-internal/canopy"
REMOTE = f"https://github.com/{REPO}"
#: `scripts`: a rail runs a check that is kept there, and without it lets everything through.
NEEDED = ("plugins/canopy", "scripts")
#: How runner sessions run. Several rails act only in it.
MODE = "bypassPermissions"
SHELLS = ("Bash", "PowerShell")
#: Claude Code's limit for a hook that names none.
HOOK_TIMEOUT_S = 60
#: These judge by where the session's transcript lies and never read the calls in it, so the calls of `--after`, which are
#: kept elsewhere, are not for them.
BY_PLACE = ("gating_guard.py", "profile_guard.py")
#: This one stops refusing after so many times in a session. A try counts under a session of its own.
COUNTS_ITSELF = ("first_use_gate.py",)
REFUSED = 2


# ── which canopy ──────────────────────────────────────────────────────────────

def _gh(path: str) -> dict:
    try:
        got = subprocess.run(["gh", "api", path], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        raise click.ClickException(f"could not ask GitHub: {exc}") from exc
    if got.returncode:
        raise click.ClickException(f"GitHub did not answer for {path}: {(got.stderr or got.stdout).strip()[:300]}")
    return json.loads(got.stdout)


def commit_of(at: str) -> str:
    """What to fetch from canopy's repo for `at`: a commit, or a branch as `refs/heads/…`."""
    if number := re.fullmatch(r"#?(\d{1,6})", at):
        pull = _gh(f"repos/{REPO}/pulls/{number[1]}")
        if pull["merged"]:
            return pull["merge_commit_sha"]
        if ((pull["head"].get("repo") or {}).get("full_name") or "").lower() != REPO:
            raise click.ClickException(f"pull request #{number[1]} is from a fork, whose code is not run here unread. "
                                       "Check it out, read it, and give its folder with --at")
        return pull["head"]["sha"]
    if re.fullmatch(r"[0-9a-f]{7,40}", at):
        sha = _gh(f"repos/{REPO}/commits/{at}")["sha"]
        # A fork's commit is served from this repo's address as well.
        if _gh(f"repos/{REPO}/compare/main...{sha}?per_page=1")["status"] not in ("behind", "identical"):
            raise click.ClickException(f"{at} is not on main. Give its pull request, its branch, or a checkout's folder")
        return sha
    if not re.fullmatch(r"(?!refs/)[A-Za-z0-9][\w./-]*", at) or ".." in at:
        raise click.ClickException(f"{at!r} is not a branch, commit, pull request or folder of canopy")
    return f"refs/heads/{at}"


def _git(folder: Path, *args: str) -> str:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        got = subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True, timeout=120,
                             stdin=subprocess.DEVNULL, env=env)
    except (OSError, subprocess.SubprocessError) as exc:
        raise click.ClickException(f"could not fetch canopy: {exc}") from exc
    if got.returncode:
        raise click.ClickException(f"could not fetch canopy: {got.stderr.strip()[-300:]}")
    return got.stdout.strip()


def _plugin_in(folder: Path) -> Path | None:
    return next((p for p in (folder / "plugins" / "canopy", folder) if (p / "hooks" / "hooks.json").is_file()), None)


def _version(plugin: Path) -> str:
    try:
        return json.loads((plugin / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))["version"]
    except (OSError, ValueError, KeyError):
        return "of no version"


@contextmanager
def plugin_at(at: str):
    """(the plugin's folder, what to call it) for `at`. One that is fetched is gone afterwards."""
    if at == "installed":
        plugin = _installed_plugin_dir(Path.home())
        if plugin is None or _plugin_in(plugin) is None:
            raise click.ClickException("the canopy plugin is not installed here")
        yield plugin, f"{_version(plugin)}, installed here"
        return
    # Only one written as a path: a folder that happens to be called `main` holds code nobody chose to run.
    if at.startswith(("/", ".", "~")) or os.path.isabs(at):
        plugin = _plugin_in(Path(at).expanduser().resolve())
        if plugin is None:
            raise click.ClickException(f"no canopy plugin in {at} (no hooks/hooks.json)")
        yield plugin, f"{_version(plugin)}, the folder {plugin}"
        return
    wanted = commit_of(at)
    with tempfile.TemporaryDirectory(prefix="canopy-rails-") as tmp:
        root = Path(tmp)
        _git(root, "init", "-q")
        _git(root, "remote", "add", "origin", REMOTE)
        # Whole, some 2 s: `--filter=blob:none` then fetches the plugin's files a few at a time, over 20 s.
        _git(root, "fetch", "-q", "--depth", "1", "origin", wanted)
        _git(root, "checkout", "-q", "FETCH_HEAD", "--", *NEEDED)
        yield root / "plugins" / "canopy", f"{_version(root / 'plugins' / 'canopy')}, {at} at {_git(root, 'rev-parse', '--short=9', 'FETCH_HEAD')}"


# ── the call ──────────────────────────────────────────────────────────────────

def _object(text: str, what: str) -> dict:
    try:
        value = json.loads(text)
    except ValueError:
        value = None
    if not isinstance(value, dict):
        raise click.ClickException(f"{what} must be a JSON object")
    return value


def as_if_installed(given: dict, plugin: Path) -> tuple[dict, dict]:
    """(the call with the installed canopy's folder named as `plugin`, how to say it back). A rail trusts the scripts of the
    plugin it ships in, and in a session of that version those are the installed ones."""
    here = _installed_plugin_dir(Path.home())
    if here is None or here == plugin:
        return given, {}
    text, home = json.dumps(given), str(Path.home())
    spelled = [str(here)] + [f"{short}{str(here)[len(home):]}" for short in ("~", "$HOME", "${HOME}", '"$HOME"', '"${HOME}"') if str(here).startswith(home + "/")]
    for one in spelled:
        text = text.replace(json.dumps(one)[1:-1], json.dumps(str(plugin))[1:-1])
    return json.loads(text), {str(plugin): str(here)}


def transcript_of(session_id: str) -> str:
    """Where Claude Code keeps this session, "" when it is not on this machine."""
    if not re.fullmatch(r"[\w-]+", session_id):
        return ""
    return next((str(p) for p in Path.home().glob(f".claude/projects/*/{session_id}.jsonl")), "")


def start_folder(transcript: str) -> str:
    """The folder the session started in, "" when not known. Claude Code tells its hooks this one (`CLAUDE_PROJECT_DIR`),
    wherever a `cd` went since, and an agent may be known by it alone."""
    try:
        with open(transcript, encoding="utf-8", errors="replace") as rows:
            for _, row in zip(range(200), rows):
                if '"cwd"' in row and (cwd := json.loads(row).get("cwd")):
                    return cwd
    except (OSError, ValueError, AttributeError):
        pass
    return ""


def write_history(path: Path, calls, now: datetime) -> None:
    """A transcript in which each (seconds, command) ran one after the other, the last one ending now."""
    at = now - timedelta(seconds=sum(seconds for seconds, _ in calls))
    rows = []
    for seconds, command in calls:
        name = f"toolu_{uuid.uuid4().hex[:24]}"
        for kind, role, part in (
            ("assistant", "assistant", {"type": "tool_use", "id": name, "name": "Bash",
                                        "input": {"command": command, "timeout": 600_000}}),
            ("user", "user", {"type": "tool_result", "tool_use_id": name, "content": ""})):
            rows.append(json.dumps({"type": kind, "timestamp": at.isoformat().replace("+00:00", "Z"),
                                    "message": {"role": role, "content": [part]}}))
            at += timedelta(seconds=seconds if kind == "assistant" else 0)
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")


# ── the answer ────────────────────────────────────────────────────────────────

def hooks_for(plugin: Path, tool: str) -> list[dict]:
    """The PreToolUse hooks that canopy registers for `tool`."""
    groups = json.loads((plugin / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"].get("PreToolUse", [])
    return [hook for group in groups if (group.get("matcher") or "*") == "*" or re.fullmatch(group["matcher"], tool)
            for hook in group["hooks"]]


def _environment(plugin: Path, start: str, agent: str = "") -> dict:
    env = {**os.environ, "CLAUDE_PLUGIN_ROOT": str(plugin), "CANOPY_PLUGIN_DIR": str(plugin)}
    if agent:
        env.pop("CANOPY_AGENT_REPO", None)
        env.update(CANOPY_AGENT_SLUG=agent, CANOPY_AGENT=agent, CLAUDE_PROJECT_DIR=start)
    env.setdefault("CLAUDE_PROJECT_DIR", start)
    if env.pop("VIRTUAL_ENV", None) or sys.prefix != sys.base_prefix:     # canopy's own python is not the one hooks get
        env["PATH"] = os.pathsep.join(d for d in env.get("PATH", "").split(os.pathsep) if d != str(Path(sys.prefix) / "bin"))
    return env


def rules_of(agent: str, plugin: Path, start: str) -> str:
    """The folder whose rules the gate of `plugin` holds `agent` to: a checkout of its repo at ``start``, else the one
    installed here. Without it the gate judges by guesses, and a try would say nothing about that agent."""
    guard = plugin / "agent-core" / "gating_guard.py"
    asked = subprocess.run(
        [sys.executable, "-c", "import json, runpy, sys; g = runpy.run_path(sys.argv[1]); "
                               "print(json.dumps(g['session_agent']({}, {'CANOPY_AGENT_SLUG': sys.argv[2], 'CLAUDE_PROJECT_DIR': sys.argv[3]})))",
         str(guard), agent, start], capture_output=True, text=True, timeout=HOOK_TIMEOUT_S)
    try:
        slug, folder = json.loads(asked.stdout)
    except ValueError:
        raise click.ClickException(f"that canopy's gate could not be asked about {agent}: {asked.stderr.strip()[-300:]}") from None
    if slug != agent or not folder:
        raise click.ClickException(f"{agent}'s rules are not on this machine: clone its repo and run this from that folder")
    return folder


def ask(hook: dict, plugin: Path, payload: dict, start: str, agent: str = "") -> tuple[str, str]:
    """What one hook answers, as Claude Code reads it: (let through | refused | asks | changed | broke, its words)."""
    limit = hook.get("timeout") or HOOK_TIMEOUT_S
    try:
        got = subprocess.run(["sh", "-c", hook["command"]], input=json.dumps(payload), capture_output=True, text=True,
                             timeout=limit, cwd=payload["cwd"], env=_environment(plugin, start, agent))
    except subprocess.TimeoutExpired:
        return "broke", f"no answer in {limit} s"
    if got.returncode == 2:
        return "refused", got.stderr.strip()
    if got.returncode:
        return "broke", f"exit {got.returncode}: {got.stderr.strip()[-600:]}"
    try:
        said = json.loads(got.stdout or "{}")
    except ValueError:
        return "let through", ""
    if not isinstance(said, dict):
        return "let through", ""
    own = said.get("hookSpecificOutput") or {}
    if own.get("permissionDecision") in ("deny", "ask"):
        return {"deny": "refused", "ask": "asks"}[own["permissionDecision"]], own.get("permissionDecisionReason") or ""
    if said.get("decision") == "block":
        return "refused", said.get("reason") or ""
    if own.get("updatedInput"):
        changed = own["updatedInput"]
        return "changed", changed["command"] if "command" in changed else json.dumps(changed, indent=1)
    return "let through", ""


def _names_a_file_in(folder: str, words: str) -> bool:
    """Does a refusal name a file of `folder`, by its own path or by a link to it?"""
    if folder + os.sep in words:
        return True
    named = re.findall(r"^BLOCKED: (/.+?) (?:holds|runs) a command", words, re.M) + [w.strip("`'\"(),;:.") for w in re.findall(r"/\S+", words)]
    return any(os.path.realpath(one).startswith(os.path.realpath(folder) + os.sep) for one in named)


def _name(hook: dict) -> str:
    return next(iter(re.findall(r"([\w-]+\.py)\b", hook["command"])), hook["command"])


HEAD = {"unsure": "CANNOT TELL: {} refused a script of the canopy installed here, which a session of the version tried would trust. "
                  "Give that script's path in the call itself, or use --at installed:",
        "refused": "REFUSED by {}:", "asks": "ASKS the person first ({}):", "changed": "CHANGED by {}, the call becomes:",
        "broke": "BROKE: {} gave no answer, and Claude Code then lets the call through:"}


@click.group("rails")
def rails_group():
    """Try canopy's rails: the checks a tool call passes before it runs."""


@rails_group.command("try")
@click.argument("call", required=False)
@click.option("--file", "file", type=click.Path(exists=True, dir_okay=False, path_type=Path),
              help="Read the call from a file: for a command the rails running now would refuse, or a long one.")
@click.option("--at", default="main", show_default=True,
              help="Whose rails: a branch, a commit on main, a pull request's number, a folder written as a path (./canopy), or `installed`.")
@click.option("--tool", default="Bash", show_default=True, help="The tool called. Other than a shell: CALL is its input as JSON.")
@click.option("--with", "extra", metavar="JSON", help='More of the tool\'s input: \'{"timeout": 270000, "run_in_background": true}\'.')
@click.option("--mode", default=MODE, show_default=True, help="The permission mode. This one is how runner sessions run.")
@click.option("--payload", "more", metavar="JSON", help='More of what the hook is told: \'{"agent_id": "x"}\' for a helper agent.')
@click.option("--agent", metavar="SLUG", help="Judge it as this agent's call, by the rules in a checkout of its repo you are in, else the installed "
                                             "ones. The turn and who asked stay this session's.")
@click.option("--after", nargs=2, type=(click.IntRange(min=0), str), multiple=True, metavar="SECONDS COMMAND",
              help="A Bash call this session made just before, and how long it took; repeat for more. The rails then see "
                   "only these, not this session's own calls.")
def try_cmd(call, file, at, tool, extra, mode, more, agent, after):
    """Say what canopy's rails do with CALL, a shell command, without running it.

    It is judged as this session's own call, or with --agent as another agent's. Not covered: the hooks of other plugins, what a hook does after a call,
    and Claude Code's own permission rules.

    Exit 0: it goes through, as written or changed. 2: refused, or a person is asked. 1: it could not be tried, a hook broke, or it cannot tell.
    """
    if call is not None and file is not None:
        raise click.ClickException("Give the command or --file, not both")
    text = file.read_text(encoding="utf-8").rstrip("\n") if file else call
    if not text:
        raise click.ClickException("Give the command to try, or --file")
    given = {"command": text} if tool in SHELLS else _object(text, f"The input of {tool}")
    given.update(_object(extra, "--with") if extra else {})
    session_id = os.environ.get(SESSION_ENV, "").strip()
    payload = {"session_id": session_id, "transcript_path": transcript_of(session_id), "cwd": os.getcwd(),
               "permission_mode": mode, "hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": given,
               "tool_use_id": f"toolu_{uuid.uuid4().hex[:24]}", **(_object(more, "--payload") if more else {})}
    if not os.path.isdir(payload["cwd"]):
        raise click.ClickException(f"no folder {payload['cwd']} to make the call in")
    with plugin_at(at) as (plugin, name), tempfile.TemporaryDirectory(prefix="canopy-rails-") as tmp:
        own = payload["transcript_path"]
        agent = (agent or "").strip().lower()
        start = (not agent and start_folder(own)) or payload["cwd"]
        rules = rules_of(agent, plugin, start) if agent else ""
        if after:
            history = Path(tmp) / f"{session_id or 'session'}.jsonl"
            payload["transcript_path"] = str(history)
            if payload.get("agent_id"):     # a helper's own calls are kept beside the session's
                history.touch()
                history = history.with_suffix("") / "subagents" / f"agent-{payload['agent_id']}.jsonl"
                history.parent.mkdir(parents=True)
            write_history(history, after, datetime.now(timezone.utc))
        tool = payload["tool_name"]
        hooks = hooks_for(plugin, tool)
        if not hooks:
            raise click.ClickException(f"canopy {name} has no rail for {tool}, so nothing was tried")
        payload["tool_input"], back = as_if_installed(payload["tool_input"], plugin)
        for ours, typed in back.items():
            if (payload["cwd"] + os.sep).startswith(typed + os.sep) and os.path.isdir(ours + payload["cwd"][len(typed):]):
                payload["cwd"] = ours + payload["cwd"][len(typed):]
        answers = []
        for hook in hooks:
            rail = _name(hook)
            sent = {**payload, **({"transcript_path": own} if rail in BY_PLACE else {}),
                    **({"session_id": str(uuid.uuid4())} if rail in COUNTS_ITSELF and payload["session_id"] else {})}
            kind, words = ask(hook, plugin, sent, start, agent)
            for ours, typed in back.items():
                # Reached through a file, a link or a variable: a session of the version tried would have its own there, and trust it.
                kind = "unsure" if kind == "refused" and _names_a_file_in(typed, words) else kind
                words = words.replace(ours, typed)
            answers.append((rail, kind, words))
    click.echo(f"canopy {name}: {tool} call in {payload['permission_mode']} mode, "
               + (f"session {session_id}" if session_id else "in no session")
               + (f", as agent {agent} by the rules in {rules}" if agent
                  else f", agent {os.environ['CANOPY_AGENT']}" if os.environ.get("CANOPY_AGENT") else ""))
    kinds = {kind for _, kind, _ in answers}
    for rail, kind, words in answers:
        if kind in HEAD:
            click.echo(HEAD[kind].format(rail) + "\n" + "\n".join(f"  {line}" for line in words.splitlines()))
    if not kinds & {"refused", "asks", "broke", "unsure"}:
        click.echo(f"LET THROUGH by {', '.join(rail for rail, _, _ in answers)}")
    if kinds & {"refused", "asks"}:
        raise SystemExit(REFUSED)
    if kinds & {"broke", "unsure"}:
        raise SystemExit(1)
