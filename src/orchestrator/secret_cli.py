"""`canopy secret` — use a secret a person shared with THIS chat, without reading it.

A person adds a secret from the chat's "Secrets…" menu in canopy-web (the
`SessionSecret` model). Nothing is posted into the chat; they just mention it by
name. The session running that chat then:

    canopy secret list                                   # what this chat holds
    canopy secret exec --stdin GH_TOKEN -- \\
        gh secret set GH_TOKEN --repo dimagi-internal/canopy          # on stdin
    canopy secret exec GH_TOKEN -- \\
        sh -c 'curl -H "Authorization: Bearer $GH_TOKEN" https://api.github.com/user'  # as $GH_TOKEN

The env-var form needs the `sh -c '…'` with SINGLE quotes: `"$GH_TOKEN"` typed
straight into the calling shell is expanded there, where it is unset, before
this command ever runs.

**Only this chat.** The session proves which chat it is driving with the chat
KEY canopy issued when its runner claimed the chat's turn (`ChatKey` in
canopy-web): `$CANOPY_CHAT_KEY` on a cloud box, or the file the laptop runner
left under this session's id or its emdash worktree. The key reaches that
chat's secrets and no other's. There is deliberately no flag to name another
session or chat, and no fallback: a session holding no key is not driving a
chat, and has no chat secrets to reach.

**canopy-web cannot read it.** The person's browser seals the value (``zks1``)
to the device keys of the machine running the chat; this command fetches it
sealed and opens it with this machine's own ECDH key (the one `canopy vault`
uses). A secret sealed to another machine — the chat moved runners after it
was shared — cannot be opened here; the person shares it again. A turn that runs as
its agent's own user cannot reach the machine's key: there the machine's broker
(canopy-web `runner/ec2/aws_broker.py`, `open_chat_secret`) opens this chat's
secrets for it, and no other's.

The value goes to exactly one child process and never to this process's output:
the child's stdout and stderr are relayed with every occurrence of the value
replaced by `***`. That is the point — the model driving the terminal reads the
command's output, so an unmasked `echo` or an error that quotes its input would
put the secret straight into its context. There is no verb that prints a value.
"""
from __future__ import annotations

import os
import pathlib
import re
import subprocess
import sys
import threading
from typing import IO, Optional

import click

from orchestrator import canopy_web

NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
MASK = "***"
SESSION_ENV = "CLAUDE_CODE_SESSION_ID"
KEY_ENV = "CANOPY_CHAT_KEY"
KEY_HEADER = "X-Canopy-Chat-Key"
BROKER_SOCKET = "/run/canopy-aws/sock"
SHARE_AGAIN = ("The chat has probably moved to another runner since it was shared. Ask the person to share it "
               "again from the chat's Secrets menu.")
KEY_ROOT = pathlib.Path.home() / ".canopy" / "chat"
_SUFFIX = re.compile(r"-[0-9a-z]+$")
_SAFE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,200}$")


def _read_key(path: pathlib.Path) -> str:
    try:
        key = path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return key if key.startswith("chk_") else ""


def _task_candidates(cwd: str) -> list[str]:
    """Names the laptop runner may have left this session's key under, from its
    emdash worktree path: each component below ~/emdash/worktrees, with and
    without emdash's `emdash-` prefix and random `-<suffix>`. Over-generating is
    safe — only a task the runner actually wrote a key for has a file."""
    root = pathlib.Path.home() / "emdash" / "worktrees"
    try:
        rel = pathlib.Path(cwd).resolve().relative_to(root.resolve())
    except (ValueError, OSError):
        return []
    out: list[str] = []
    for part in rel.parts:
        for name in (part, part[len("emdash-"):] if part.startswith("emdash-") else ""):
            for cand in (name, _SUFFIX.sub("", name)):
                if cand and _SAFE.match(cand) and cand not in out:
                    out.append(cand)
    return out


def chat_key(cwd: Optional[str] = None) -> str:
    """This session's chat key, or "" when it has none."""
    key = os.environ.get(KEY_ENV, "").strip()
    if key.startswith("chk_"):
        return key
    sid = os.environ.get(SESSION_ENV, "").strip()
    if sid and _SAFE.match(sid):
        key = _read_key(KEY_ROOT / "session" / f"{sid}.key")
        if key:
            return key
    for task in _task_candidates(cwd or os.getcwd()):
        key = _read_key(KEY_ROOT / "task" / f"{task}.key")
        if key:
            return key
    return ""


def this_chat() -> str:
    """This session's chat key, or a clear refusal when it holds none."""
    key = chat_key()
    if not key:
        raise click.ClickException(
            "this session holds no chat key — `canopy secret` only works inside the Claude "
            "Code session driving a canopy chat, where the runner leaves that chat's key "
            f"(${KEY_ENV}, or ~/.canopy/chat/…)."
        )
    return key


def _get(path: str, *, call=None, key: str):
    call = call or canopy_web.call
    try:
        return call("GET", path, headers={KEY_HEADER: key})
    except canopy_web.CanopyError as exc:
        raise click.ClickException(
            f"{exc}. A 404 means this session's chat key is not valid for any chat (it "
            f"expired, or the chat's next turn was claimed on another box), or the secret "
            f"does not exist or has expired (secrets live 30 minutes)."
        ) from None


def list_secrets(key: str, *, call=None) -> list[dict]:
    return _get("/api/session-secrets/key", call=call, key=key) or []


def fetch_value(key: str, name: str, *, call=None, ecdh=None) -> str:
    """The plaintext, opened HERE. Errors name the secret and never carry a value.

    canopy-web holds the secret only sealed (``zks1``) to the device keys of the
    machine running the chat, so it comes back sealed (``?sealed=true``) and this
    machine opens it with its own ECDH key. A canopy-web from before sealing
    ignores the flag and hands the value itself; that is accepted, so this CLI
    can ship first."""
    body = _get(f"/api/session-secrets/key/{name}?sealed=true", call=call, key=key) or {}
    sealed = body.get("value_zk") or ""
    if not sealed:
        value = body.get("value") or ""
        if not value:
            raise click.ClickException(f"{name} came back empty")
        return value
    return open_sealed(sealed, name=name, binding=str(body.get("binding_id") or ""), ecdh=ecdh)


def _open_by_broker(sealed: str, name: str, why: object) -> str:
    """The value from the machine's broker, for a session that cannot use the machine's key (`why`)."""
    from orchestrator import aws_sealed, device_key

    refused = ""
    if device_key.ecdh_broker_path():
        out = aws_sealed.ask_broker({"op": "open_chat_secret", "name": name, "value_zk": sealed}, BROKER_SOCKET)
        if isinstance(out.get("value"), str) and out["value"]:
            return out["value"]
        if "not sealed to this machine" in str(out.get("error")):
            raise click.ClickException(f"{name} was sealed to another machine, not this one. {SHARE_AGAIN}")
        refused = f". The machine's broker did not open it either: {out.get('error') or 'an empty answer'}"
    raise click.ClickException(
        f"{name} is sealed to the machine running this chat, and this session cannot open it: {why}{refused}. "
        "Sharing it again on this machine will not help.")


def open_sealed(sealed: str, *, name: str, binding: str, ecdh=None) -> str:
    """Open a chat secret sealed to this machine's ECDH key, or say plainly why not."""
    from orchestrator import cred_resolve
    from orchestrator import vault_zk as zk

    if not binding:
        raise click.ClickException(f"{name} came back sealed but without what it is bound to")
    try:
        ecdh, rsa = cred_resolve._reader_keys(ecdh)
    except cred_resolve.ZkUnlockError as exc:
        return _open_by_broker(sealed, name, exc)
    kids = [zk.reader_kid(k) for k in (ecdh, rsa) if k is not None]
    try:
        # zks1 or zk-v3's zks3: an entry for one of this machine's keys (ECDH or RSA).
        body = zk.parse_any_sealed(sealed, name)
        if not any(isinstance(e, dict) and e.get("kind") == "device" and str(e.get("target")) in kids
                   for e in body["r"]):
            raise zk.ZkError(f"{name}: not sealed to this machine")
    except zk.ZkError:
        raise click.ClickException(
            f"{name} was sealed to another machine, not this one. {SHARE_AGAIN}") from None
    try:
        return cred_resolve.open_sealed_for_device(sealed, agent_id=binding, name=name, ecdh=ecdh, rsa=rsa)
    except cred_resolve.ZkUnlockError:
        raise click.ClickException(
            f"this machine could not open {name}: it does not authenticate under this "
            "machine's key. Ask the person to share it again.") from None


def _relay(src: IO[bytes], dst: IO[bytes], secret: bytes) -> None:
    """Copy line by line, masking the secret. Per line, not per chunk, so a
    value can never straddle two reads and slip through half-masked."""
    for line in iter(src.readline, b""):
        dst.write(line.replace(secret, MASK.encode()))
        dst.flush()
    src.close()


def run_masked(argv: list[str], value: str, *, env_name: Optional[str], stdin: bool) -> int:
    env = dict(os.environ)
    if env_name:
        env[env_name] = value
    proc = subprocess.Popen(
        argv,
        env=env,
        stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    secret = value.encode()
    threads = [
        threading.Thread(target=_relay, args=(proc.stdout, sys.stdout.buffer, secret), daemon=True),
        threading.Thread(target=_relay, args=(proc.stderr, sys.stderr.buffer, secret), daemon=True),
    ]
    for t in threads:
        t.start()
    if stdin:
        try:
            proc.stdin.write(secret)
            proc.stdin.close()
        except BrokenPipeError:
            pass
    code = proc.wait()
    for t in threads:
        t.join()
    return code


@click.group("secret")
def secret_group() -> None:
    """Use secrets shared with this chat, without reading them."""


@secret_group.command("list")
def list_cmd() -> None:
    """The secrets shared with the chat this session is bound to (names only)."""
    rows = list_secrets(this_chat())
    if not rows:
        click.echo("No secrets shared with this chat.")
        return
    for r in rows:
        used = "fetched" if r.get("last_used_at") else "not used yet"
        click.echo(f"{r['name']}\t{used}\texpires {r.get('expires_at', '?')}")


@secret_group.command(
    "exec",
    context_settings={"ignore_unknown_options": True, "allow_interspersed_args": False},
)
@click.option("--env", "env_name", default=None,
              help="Env var to set in the command (default: the secret's NAME).")
@click.option("--stdin", "use_stdin", is_flag=True,
              help="Pipe the value to the command's stdin instead of setting an env var.")
@click.argument("name")
@click.argument("command", nargs=-1, required=True, type=click.UNPROCESSED)
def exec_cmd(env_name: Optional[str], use_stdin: bool, name: str, command: tuple[str, ...]) -> None:
    """Run COMMAND with the secret NAME from this chat, masking it out of the output.

    Put `--` before COMMAND. Reference the value as "$NAME" inside a
    `sh -c '…'` if the command needs it as an argument — single quotes, so YOUR
    shell does not expand it.
    """
    if not NAME_RE.match(name):
        raise click.BadParameter("a secret name like GH_TOKEN (see `canopy secret list`)",
                                 param_hint="NAME")
    # With interspersed args off, click stops option parsing at NAME and hands
    # the `--` through as the first word of COMMAND.
    argv = list(command[1:] if command and command[0] == "--" else command)
    if not argv:
        raise click.UsageError("no command after --")
    value = fetch_value(this_chat(), name)
    target = None if use_stdin else (env_name or name)
    sys.exit(run_masked(argv, value, env_name=target, stdin=use_stdin))
