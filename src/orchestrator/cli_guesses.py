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
    "agent definition pull": "agent definition clone",
    "aws status": "aws requests",
    "aws roles": "aws requests",
    "email list": "email inbox",
    "sessions export": "runner export",
}
#: Aliases typed with no agent named: in an agent's session they are about that agent.
OWN_AGENT = {"agent list"}
#: Flags that mean the same thing, on every command that takes one of them and not the other.
SAME_FLAG = (("--slug", "--agent"), ("--task-id", "--ext-id"), ("--append-link", "--append-links", "--add-link"),
             ("--append-quote", "--quote"))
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
    for names in SAME_FLAG:
        have = [p for p in options if set(p.opts) & set(names)]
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


_HOLDS_A_KEY = re.compile(r"credential|secret|token|vault|sealed|mint|pat\b", re.I)
#: One act-as request (not the list of them): reading it can hand out its one-time token.
_ACT_AS_REQUEST = re.compile(r"/act-as-requests/+[^/]", re.I)


@click.command("api")
@click.argument("path")
@click.option("--workspace", default=None, help="Read within ONE workspace.")
def api_cmd(path, workspace):
    """Read one canopy-web API address and print its JSON: `canopy api /api/agents/ada/`.

    It signs in as this session does, and it only reads (GET). The routes are in /api/openapi.json. An address that
    answers with a credential is refused: its value would land in the transcript."""
    import json

    from orchestrator import canopy_web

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
    try:
        got = canopy_web.call("GET", path, workspace=workspace)
    except (canopy_web.CanopyError, RuntimeError, OSError, ValueError) as err:
        raise click.ClickException(str(err)) from err
    click.echo(json.dumps(got, indent=2, ensure_ascii=False))
