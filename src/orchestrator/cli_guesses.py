"""The names agents type for a command that is called something else, made to work.

Telling an agent the right name after a wrong guess did not stop the guessing: each new session guesses again. So a
guess with one plain meaning runs. Every entry here was typed in several sessions. An alias is hidden (help shows the
real name) and never leads to a command that changes something under a name that does not say so.
"""
from __future__ import annotations

import copy
import re

import click

#: What is typed -> the command it means, both as words after `canopy`.
COMMANDS = {
    "task": "agent task",
    "tasks": "agent tasks",
    "schedule": "agent schedule",
    "schedules": "agent schedule",
    "whoami": "cred whoami",
    "runners": "runner list",
    "session": "sessions",
    "agent list": "agent landscape",
    "agent whoami": "cred whoami",
    "agent task-add": "agent add",
    "agent schedules": "agent schedule list",
    "agent schedule create": "agent schedule add",
    "agent definition list": "agent definition files",
    "agent definition ls": "agent definition files",
    "agent definition pull": "agent definition clone",
    "aws status": "aws requests",
    "aws roles": "aws requests",
    "email list": "email inbox",
    "sessions export": "runner export",
    "wait checks": "wait pr",
}
#: Aliases typed with no agent named: in an agent's session they are about that agent.
OWN_AGENT = {"agent list"}
#: Flags that mean the same thing, on every command that takes one of them and not the other.
SAME_FLAG = (("--slug", "--agent"), ("--task-id", "--ext-id"), ("--append-link", "--append-links", "--add-link"),
             ("--append-quote", "--quote"))
#: On/off switches that mean the same thing. Kept apart: `--json` also names a file or a body on a few commands.
SAME_SWITCH = (("--json", "--json-output"),)
#: Flags put before the one thing a command takes without a flag.
FLAG_OF_ARGUMENT = {"email read": ("--thread", "--thread-id"), "email thread": ("--thread", "--thread-id")}


def find(root: click.Group, path: str) -> click.Command:
    cmd = root
    for word in path.split():
        cmd = cmd.commands[word]
    return cmd


def _more_flags(cmd: click.Command) -> None:
    """Accept the other names of ``cmd``'s flags. Its help and its errors keep the real one."""
    options = [p for p in cmd.params if isinstance(p, click.Option)]
    taken = {o for p in options for o in p.opts + p.secondary_opts}
    extra = []
    for names in SAME_FLAG + SAME_SWITCH:
        have = [p for p in options if set(p.opts) & set(names) and (p.is_flag or names not in SAME_SWITCH)]
        new = [n for n in names if n not in taken]
        if len(have) == 1 and new:
            shadow = copy.copy(have[0])
            shadow.opts = new
            extra.append(shadow)
    if not extra:
        return
    plain = cmd.make_parser

    def make_parser(ctx):
        parser = plain(ctx)
        for shadow in extra:
            shadow.add_to_parser(parser, ctx)
        return parser
    cmd.make_parser = make_parser


def _drop_flags(cmd: click.Command, flags: tuple) -> None:
    plain = cmd.parse_args
    cmd.parse_args = lambda ctx, args: plain(ctx, [a for a in args if a not in flags])


def _every(group: click.Group, seen: set):
    for cmd in group.commands.values():
        if id(cmd) in seen:
            continue
        seen.add(id(cmd))
        yield cmd
        if isinstance(cmd, click.Group):
            yield from _every(cmd, seen)


def accept(root: click.Group) -> None:
    """Make the guesses above work on ``root``. Called once, when every command is registered."""
    for cmd in _every(root, set()):
        _more_flags(cmd)
    for path, flags in FLAG_OF_ARGUMENT.items():
        _drop_flags(find(root, path), flags)
    for typed, real in COMMANDS.items():
        parent, _, name = typed.rpartition(" ")
        alias = copy.copy(find(root, real))
        alias.hidden = True
        if typed in OWN_AGENT:
            alias.params = [copy.copy(p) for p in alias.params]
            for p in alias.params:
                if p.name == "slug":
                    p.envvar = "CANOPY_AGENT"
        find(root, parent).commands.setdefault(name, alias)
    _drop_flags(find(root, "agent schedules"), ("list",))    # `agent schedules list` is the same list
    root.add_command(update_cmd)
    find(root, "sessions").add_command(session_show_cmd)


_UPDATE_SAYS = {
    "UP_TO_DATE": "Nothing to do: this is the newest canopy.",
    "UPGRADE_AVAILABLE": "This only looks. To install it, follow the canopy:update skill.",
    "ERROR read_only": "A newer canopy is out. This machine installs it by itself: there is nothing to do here.",
}


@click.command("update", hidden=True)
@click.option("--check", is_flag=True, hidden=True, expose_value=False)     # looking is all it does
def update_cmd():
    """Is a newer canopy plugin out? It looks and installs nothing: installing is the canopy:update skill's work."""
    import json
    import subprocess
    from pathlib import Path

    registry = Path.home() / ".claude" / "plugins" / "installed_plugins.json"
    try:
        entry = json.loads(registry.read_text(encoding="utf-8"))["plugins"]["canopy@canopy"][0]
        script = Path(entry["installPath"]) / "scripts" / "canopy-update-check.sh"
        said = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=60).stdout.strip()
    except (OSError, ValueError, LookupError, TypeError, subprocess.TimeoutExpired) as err:
        raise click.ClickException(f"the installed canopy plugin could not be checked: {err}") from err
    if not said:
        raise click.ClickException("the installed canopy plugin's update check said nothing")
    click.echo(said)
    hint = next((text for start, text in _UPDATE_SAYS.items() if said.startswith(start)), "")
    if hint:
        click.echo(hint)
    elif said.startswith("ERROR"):
        raise SystemExit(1)


@click.command("show", hidden=True)
@click.argument("session_id", type=click.UUID)
@click.option("--workspace", default=None, help="Read within ONE workspace.")
def session_show_cmd(session_id, workspace):
    """One canopy session's state (who, where, running or not) as JSON. Its messages are not in it."""
    import json

    from orchestrator import canopy_web

    try:
        got = canopy_web.call("GET", f"/api/canopy-sessions/{session_id}/info", workspace=workspace)
    except (canopy_web.CanopyError, RuntimeError, OSError, ValueError) as err:
        raise click.ClickException(str(err)) from err
    click.echo(json.dumps(got["session"], indent=2, ensure_ascii=False))


_HOLDS_A_KEY = re.compile(r"credential|secret|token|vault|sealed|mint|pat\b", re.I)
#: One act-as request (not the list of them): reading it can hand out its one-time token.
_ACT_AS_REQUEST = re.compile(r"/act-as-requests/+[^/]", re.I)


@click.command("api")
@click.argument("paths", nargs=-1, required=True, metavar="PATH...")
@click.option("--workspace", default=None, help="Read within ONE workspace.")
def api_cmd(paths, workspace):
    """Read canopy-web API addresses and print their JSON: `canopy api /api/agents/ada/`. Several are one object, each
    address with its answer.

    It signs in as this session does, and it only reads (GET). The routes are in /api/openapi.json. An address that
    answers with a credential is refused: its value would land in the transcript."""
    import json

    asked = [_readable(path) for path in paths]
    got = {path: _read(path, workspace) for path in asked}
    click.echo(json.dumps(got if len(paths) > 1 else got[asked[0]], indent=2, ensure_ascii=False))


def _readable(path: str) -> str:
    """The address as it is asked for; refuses one this command does not read."""
    if path.upper() in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        raise click.ClickException("pass only the address: this command always reads (GET)")
    path = "/" + path.lstrip("/")
    if not path.startswith("/api/") or ".." in path or "%" in path.split("?", 1)[0]:
        raise click.ClickException("PATH is an address on canopy-web that starts with /api/")
    if _ACT_AS_REQUEST.search(path.split("?", 1)[0]):
        raise click.ClickException("this address can answer with the request's one-time credential, so it is not "
                                   "printed here; `canopy act-as status` shows it and stores the credential")
    if _HOLDS_A_KEY.search(path.split("?", 1)[0]):
        raise click.ClickException("this address can answer with a credential, so it is not printed here; "
                                   "`canopy vault` and `canopy agent cred` show what is stored without its value")
    return path


def _read(path: str, workspace):
    from orchestrator import canopy_web

    try:
        return canopy_web.call("GET", path, workspace=workspace)
    except (canopy_web.CanopyError, RuntimeError, OSError, ValueError) as err:
        raise click.ClickException(f"{path}: {err}") from err
