"""After a relative `cd` that failed: where that folder is, as an absolute path.

A session's shell keeps its folder from one command to the next. An agent that starts a command with the same `cd <clone>`
as the one before is then already inside it, the `cd` fails, and what follows runs elsewhere or not at all.

Used by credential_guard.py, which runs after every Bash call; this file is only loaded when the output holds such an
error. It looks for the folder at a fixed set of places, never down a tree: the folders above the shell's own, and the
session's folder, its clones and its scratch folder, each with the folders right inside it. Never beside or above the
session's own folder, and not through a whole home folder. Stdlib only, Python 3.9.
"""
import os
import re
import shlex

from helper_folder import scratch_folder

_ERROR = re.compile(
    r"^(?:\S+: )?(?:line \d+: |\d+: )?(?:cd|pushd): (?P<bash>.{1,300}): No such file or directory$"
    r"|^(?:\S+: )?(?:\d+: )?cd: can't cd to (?P<dash>.{1,300})$"
    r"|^(?:\(eval\):|zsh: |zsh:)(?:cd|pushd):(?:\d+:)? no such file or directory: (?P<zsh>.{1,300})$"
    r"|^fatal: cannot change to '(?P<git>.{1,300})': No such file or directory$", re.M)
_CHANGES_FOLDER = re.compile(r"\b(?:cd|pushd)\b|\s-C")
#: Of the output's start and end; the error of a `cd` is at one of them.
READ = 20_000
#: Folders looked at inside one place.
INSIDE = 400
#: Folders named when there are several.
NAMED = 3


def failed_folder(command, text):
    """The relative folder a command of this call could not change to, or ""."""
    if not _CHANGES_FOLDER.search(command):
        return ""
    if len(text) > 2 * READ:
        text = text[:READ] + "\n" + text[-READ:]
    for m in _ERROR.finditer(text):
        folder = next(g for g in m.groups() if g)
        # Not in the command: a script's own `cd`, or a log the command printed. `$D` counts when D was set in it.
        if not folder.startswith(("/", "~", "-")) and folder in command.replace("\\ ", " "):
            return folder
    return ""


def _above(folder):
    while True:
        yield folder
        up = os.path.dirname(folder)
        if up == folder:
            return
        folder = up


def _contains(outer, inner):
    return inner == outer or inner.startswith(outer.rstrip(os.sep) + os.sep)


def _inside(folder):
    try:
        with os.scandir(folder) as entries:
            return sorted(e.path for _, e in zip(range(INSIDE), entries) if e.is_dir())
    except OSError:
        return []


def find(folder, cwd, project, scratch):
    """The folders `folder` can stand for, the likeliest only when one of them is above or around the shell's own."""
    parts = [p for p in folder.split("/") if p not in ("", ".")]
    while parts and parts[0] == "..":
        parts.pop(0)
    if not parts or ".." in parts:
        return []
    tail = os.path.join(*parts)
    home = os.path.realpath(os.path.expanduser("~"))
    # Not a home folder or one above it: that is the whole machine, not the session's place.
    places = [p for p in (project, scratch) if p and os.path.isabs(p) and not _contains(os.path.realpath(p), home)]
    real = [os.path.realpath(p) for p in places]
    for up in _above(os.path.normpath(cwd)) if os.path.isabs(cwd) else ():
        at = os.path.realpath(up)
        if at == os.sep or _contains(at, home) or any(at != p and _contains(at, p) for p in real):
            break
        if os.path.isdir(os.path.join(up, tail)):
            return [os.path.join(up, tail)]
    found = {}
    for place in places:
        clones, notes = os.path.join(place, ".canopy-clones"), os.path.join(place, ".canopy-scratch")
        for base in (place, clones, notes, *_inside(place)):
            path = os.path.join(base, tail)
            if os.path.isdir(path):
                found.setdefault(os.path.realpath(path), path)
    return list(found.values())


def note(command, text, cwd, session_id, project):
    """What to tell the agent, or ""."""
    folder = failed_folder(command, text)
    if not folder:
        return ""
    found = find(folder, cwd, project, scratch_folder(session_id) if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id) else None)
    if not found:
        return ""
    said = f"canopy: `{folder}` was not found from the folder the shell was in. The shell keeps its folder from one command to the next"
    if len(found) > 1:
        said += ". Folders of that name: " + ", ".join(found[:NAMED]) + (f" and {len(found) - NAMED} more" if len(found) > NAMED else "")
        return said + ". Change folder by absolute path, in every command."
    if cwd and os.path.realpath(cwd) == os.path.realpath(found[0]):
        said += ", and it is already in that one"
    return said + f". Use `cd {shlex.quote(found[0])}`: an absolute path, in every command, works from anywhere."
