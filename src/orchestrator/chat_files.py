"""`canopy files search --text WORDS`: the one search a read-mode session may run.

A read-mode ("confined") session has `Read` and no search: Claude Code on a cloud runner has no Grep or
Glob, and a shell `grep`/`rg` allowed by pattern takes flags that run programs (`--pre`), read any file
(`-f`) and follow links. This command has one option and takes no path, no pattern language and no flag that
reaches anywhere, so the profile's rule (`canopy files search --text *`, matched argument for argument by
`plugins/canopy/hooks/profile_guard.py`, where `*` is one argument and never a flag) fixes its whole shape.

It does not trust that match. By itself it:

- runs only in a confined session: no readable profile, or no guard to ask, refuses (never a wider search);
- looks in two places it works out for itself, the working directory and the turn's own attachment folder
  (the profile's `attachment_dirs`), and nowhere else;
- opens a file only if the guard, asked about THAT file, would let this session `Read` it
  (`profile_guard.decide`, the installed one), so it can never read more than `Read` does;
- never follows a link, opens only regular files, and leaves out version-control data and files whose names
  say they hold secrets, which is narrower than `Read`;
- searches literal words, any case, line by line: no regular expression, so nothing to make it run long;
- stops at a time, a file count, a match count and an output size, and says which one stopped it;
- starts no program, opens no connection and writes nothing.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import stat
import sys
import time
from pathlib import Path

import click

MAX_TEXT = 200
MAX_SECONDS = 20.0
MAX_FILES = 20_000
MAX_FILE_BYTES = 12 * 1024 * 1024
MAX_MATCHES = 100
MAX_LINE = 300
MAX_OUTPUT = 24_000

#: Folders never walked: version control (its config can hold a remote's credentials), installed
#: dependencies, and other turns' files on a box that keeps them inside the working directory.
SKIP_DIRS = frozenset({".git", ".hg", ".svn", "node_modules", ".venv", "venv", "__pycache__",
                       ".canopy-attachments", ".ssh", ".aws", ".gnupg"})
#: Files in the working directory whose name says they hold a secret.
_SECRET_NAME = re.compile(
    r"(?i)^(?:\.env(?:rc|[-._].*)?|.*\.env|\.netrc|_netrc|\.git-credentials|\.gitconfig|\.npmrc|\.pypirc|\.pgpass"
    r"|id_(?:rsa|dsa|ecdsa|ed25519).*|.*\.(?:pem|key|p12|pfx|jks|keystore|kdbx)"
    r"|.*\.tfvars(?:\.json)?|\.dockerconfigjson|\.dockercfg|tokens?\.json"
    r"|\.?credentials(?:\..*)?|.*client_secret.*\.json|.*service[-_]account.*\.json|secrets?\.(?:json|ya?ml|toml|env))$")


class Refused(click.ClickException):
    """This session may not search, and nothing was read."""


def _guard():
    """The installed plugin's `profile_guard`, the very file that judges this session's `Read`."""
    from orchestrator.agent_doctor import _canopy_plugin_dir  # noqa: PLC0415 — only this command needs it

    sys.dont_write_bytecode = True      # nothing is written, not even a compiled copy of the guard
    try:
        path = Path(_canopy_plugin_dir()) / "hooks" / "profile_guard.py"
        spec = importlib.util.spec_from_file_location("canopy_profile_guard", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.decide, mod.PROFILE_FILE_KEY  # noqa: B018 — what is used below, asked for now
        return mod
    except Exception as exc:  # noqa: BLE001 — no guard to ask is a refusal, whatever the reason
        raise Refused("the search cannot tell what this session may read, so it reads nothing") from exc


def _own_attachment_dirs(prof: dict) -> list[str]:
    """The turn's own attachment folders, real paths. A folder not named for this turn is another's."""
    turn = str(prof.get("turn_id") or "")
    dirs = prof.get("attachment_dirs")
    out = []
    for d in dirs if isinstance(dirs, list) else []:
        if (isinstance(d, str) and os.path.isabs(d) and turn and os.path.basename(d) == turn
                and not os.path.islink(d) and os.path.isdir(d)):
            out.append(os.path.realpath(d))
    return out


def _refuses_here(rule, root: str, home: str) -> bool:
    """Could this Claude Code deny rule refuse `Read` something under `root`? Only a rule that names an
    absolute place (`~/…`, `//…`) elsewhere is a no: the runner writes many of those itself."""
    rule = str(rule).strip()
    if not rule.startswith("Read"):
        return False
    inner = rule[len("Read("):-1] if rule.startswith("Read(") and rule.endswith(")") else ""
    if inner.startswith("~/"):
        path = home + inner[1:]
    elif inner.startswith("//"):
        path = inner[1:]
    else:
        return True
    fixed = re.split(r"[*?\[{]", path, maxsplit=1)[0].lower()
    here = root.lower() + os.sep
    return ".." in path or here.startswith(fixed) or fixed.startswith(here)


def _worktree(cwd: str) -> tuple[str | None, str]:
    """(the working directory to search, "") or (None, why not)."""
    root, home = os.path.realpath(cwd), os.path.realpath(os.path.expanduser("~"))
    if root == os.sep or home == root or home.startswith(root + os.sep):
        return None, "the working directory is not a project folder"
    for name in ("settings.json", "settings.local.json"):
        path = Path(root) / ".claude" / name
        if not os.path.lexists(path):
            continue
        # Claude Code applies a repository's own Read refusals to `Read`; this command does not know
        # that rule language, so such a repository is not searched at all.
        try:
            deny = ((json.loads(path.read_text(encoding="utf-8")) or {}).get("permissions") or {}).get("deny") or []
            blocked = any(_refuses_here(rule, root, home) for rule in deny)
        except (OSError, ValueError, AttributeError, TypeError):
            blocked = True
        if blocked:
            return None, "this repository refuses some of its files to Read, so it is not searched"
    return root, ""


def _read(path: str) -> bytes | None:
    """A regular file's bytes, or None. Never through a link, never waiting on a pipe."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                 | getattr(os, "O_BINARY", 0))
    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE_BYTES:
            return None
        body = fh.read(MAX_FILE_BYTES + 1)
    return None if len(body) > MAX_FILE_BYTES else body


def _text(body: bytes) -> str | None:
    if body[:2] in (b"\xff\xfe", b"\xfe\xff"):          # a spreadsheet's "Unicode text"
        return body.decode("utf-16", errors="replace")
    return None if b"\0" in body[:8192] else body.decode("utf-8-sig", errors="replace")


def _shown(line: str, at: int) -> str:
    start = max(0, at - MAX_LINE // 3)
    cut = line[start:start + MAX_LINE]
    clean = "".join(c if c.isprintable() else " " for c in cut).strip()
    return ("…" if start else "") + clean + ("…" if start + MAX_LINE < len(line) else "")


def search(text: str, prof: dict, cwd: str, guard, *, now=time.monotonic) -> list[str]:
    """The lines to print for `text`. Raises Refused before anything is read."""
    needle = text.strip().lower()
    if not needle or len(text) > MAX_TEXT or not text.isprintable():
        raise Refused(f"--text takes 1 to {MAX_TEXT} ordinary characters to look for, on one line")
    if not isinstance(prof.get(guard.PROFILE_FILE_KEY), dict):
        raise Refused("this session's profile could not be read, so nothing is searched")
    deadline = now() + MAX_SECONDS
    root, why_not = _worktree(cwd)
    places = [(d, True) for d in _own_attachment_dirs(prof)] + ([(root, False)] if root else [])

    out: list[str] = []
    unread: list[str] = []      # the person's own files with no text to search: named, never passed over
    stopped, seen, matches, size = "", 0, 0, 0
    for place, sent in places:
        for folder, dirs, files in os.walk(place, followlinks=False):
            # os.walk lists a link to a folder among `dirs` and does not enter it.
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
            for name in sorted(files):
                if stopped:
                    break
                if seen >= MAX_FILES:
                    stopped = f"{MAX_FILES} files"
                    break
                if now() > deadline:
                    stopped = f"{MAX_SECONDS:.0f} seconds"
                    break
                path = os.path.join(folder, name)
                if os.path.islink(path) or (not sent and _SECRET_NAME.match(name)):
                    continue
                real = os.path.realpath(path)
                if not real.startswith(place + os.sep):
                    continue
                if guard.decide("Read", {"file_path": path}, prof, cwd) is not None:
                    continue
                seen += 1
                try:
                    body = _read(path)
                except OSError:
                    body = None
                found = _text(body) if body is not None else None
                if found is None:
                    if sent:
                        unread.append(path)
                    continue
                shown = path if sent else os.path.relpath(path, place)
                shown = "".join(c if c.isprintable() else "?" for c in shown)
                if needle not in found.lower():
                    continue
                for n, line in enumerate(found.splitlines(), start=1):
                    at = line.lower().find(needle)
                    if at < 0:
                        continue
                    row = f"{shown}:{n}: {_shown(line, at)}"
                    if matches >= MAX_MATCHES or size + len(row) > MAX_OUTPUT:
                        stopped = f"{matches} matches"
                        break
                    out.append(row)
                    matches += 1
                    size += len(row) + 1
            if stopped:
                break
        if stopped:
            break
    if not matches:
        out.append(f"No line has those words, in {seen} file{'' if seen == 1 else 's'} looked at.")
    if stopped:
        out.append(f"Stopped at {stopped}: there may be more. Look for something more particular.")
    if unread:
        out.append("Sent in this chat and not searched, because they are not plain text or are too large "
                   "(Read opens a PDF or a picture): " + ", ".join(unread[:20]))
    if why_not:
        out.append(f"Only the files sent in this chat were searched: {why_not}.")
    return out


@click.group(name="files")
def files_group():
    """Search what a read-mode session may read: its working directory and the files sent in its chat."""


@files_group.command("search")
@click.option("--text", required=True, help="The words to find, exactly as written, in any case. Not a pattern.")
def search_cmd(text):
    """Print the lines holding TEXT, from this directory and the files sent in this chat.

    Works only in a read-mode (confined) session. It reads what `Read` may read there, except files that
    look like secrets, and changes nothing. Anywhere else, use grep."""
    from orchestrator.agent_email import _confined_profile  # noqa: PLC0415 — the one finder of the profile

    prof = _confined_profile()
    if prof is None:
        raise Refused("this works only in a read-mode session, whose profile says what it may read")
    for line in search(text, prof, os.getcwd(), _guard()):
        click.echo(line)
