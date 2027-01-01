"""After a relative `cd` that failed: where that folder is, as an absolute path.

A session's shell keeps its folder from one command to the next. An agent that starts a command with the same `cd <clone>`
as the one before is then already inside it, the `cd` fails, and what follows runs elsewhere or not at all.

Used by credential_guard.py, which runs after every Bash call; this file is only loaded when the output holds such an
error. It speaks only when the command itself holds that `cd`, `pushd` or `git -C` and the error is the first line printed,
and not when the command named the folder before that (a clone that was to make it, and failed). It looks for the folder at
a fixed set of places, never down a tree: the folders above the shell's own, and the session's folder, its clones and its
scratch folder, each with the folders right inside it. Never beside or above the session's own folder, and not through a
whole home folder. Stdlib only, Python 3.9.
"""
import os
import re
import shlex

from helper_folder import scratch_folder

_SHELL = r"(?:\S*/)?(?:ba|da|k|z)?sh: "
_ERROR = re.compile(
    rf"(?:{_SHELL})?(?:line \d+: |\d+: )?(?:cd|pushd): (?P<bash>.{{1,300}}): No such file or directory"
    rf"|(?:{_SHELL})?(?:\d+: )?cd: can't cd to (?P<dash>.{{1,300}})"
    r"|(?:\(eval\):|zsh: |zsh:)(?:cd|pushd):(?:\d+:)? no such file or directory: (?P<zsh>.{1,300})"
    r"|fatal: cannot change to '(?P<git>.{1,300})': No such file or directory")
#: Lines Claude Code adds to what a command printed.
_ADDED = re.compile(r"Exit code \d+|Shell cwd was reset to .*|\s*")
#: A command that looks for such an error, or prints one, may well have found it in a file.
_QUOTES_ONE = re.compile(r"\b(?:cd|pushd): |no such file|cannot change to", re.I)
_SET = re.compile(r"([A-Za-z_]\w*)=(.*)", re.S)
#: Folders looked at inside one place.
INSIDE = 400
#: Folders named when there are several.
NAMED = 3


def _commands(command):
    """[words, what ends it] of each simple command, its variables filled in where the command itself set them."""
    lex = shlex.shlex(command.strip(), posix=True, punctuation_chars=";|&()<>\n")
    lex.whitespace, lex.whitespace_split, lex.commenters = " \t\r", True, ""
    out, words, known = [], [], {}
    try:
        for word in lex:
            if set(word) <= set(";|&()\n"):
                out.append((words, word))
                words = []
                continue
            word = re.sub(r"\$(?:(\w+)|\{(\w+)\})", lambda m: known.get(m[1] or m[2], m[0]), word)
            given = not words and _SET.fullmatch(word)
            if given:
                known[given[1]] = given[2]
            elif words or word not in ("{", "if", "then", "do", "else", "!"):
                words.append(word)
    except ValueError:  # a quote left open, as in the text of a heredoc: what came before it counts
        return [*out, (words, "\n")]
    return [*out, (words, "")]


def _changes_to(words):
    """The folders a simple command changes to."""
    if words[:1] in (["cd"], ["pushd"]):
        return [w for w in words[1:] if not w.startswith("-")][:1]
    return [b for a, b in zip(words, words[1:]) if a == "-C"] if words[:1] == ["git"] else []


def failed_folder(command, text):
    """The relative folder this command itself could not change to, or ""."""
    lines = [line for line in text.splitlines() if not _ADDED.fullmatch(line)]
    # Only as the first line printed: further down it is more often a log's, or follows a clone that failed.
    error = lines and _ERROR.fullmatch(lines[0])
    if not error or _QUOTES_ONE.search(command):
        return ""
    missing, named = next(g for g in error.groups() if g), set()
    commands = _commands(command)
    for i, (words, end) in enumerate(commands):
        for folder in _changes_to(words):
            by_pwd = re.sub(r"^\$(?:PWD|\{PWD\})/", "", folder)
            if missing != folder and not (by_pwd != folder and missing.endswith("/" + by_pwd)):
                continue
            if by_pwd.startswith(("/", "~", "-")) or named & set(by_pwd.split("/")):
                return ""  # absolute; or named earlier in this command, which was to make it
            if end == "&&" and all(e in ("&&", "|", "|&", "") for _, e in commands[i:]):
                # Nothing after it ran: the command failed, and printed no more than this.
                if len(lines) > 1 or not re.search(r"^Exit code [1-9]", text, re.M):
                    return ""
            return by_pwd
        named |= {re.sub(r"\.git$", "", os.path.basename(w.rstrip("/"))) for w in words[1:]}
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
    """The folders `folder` can stand for, those above or around the shell's own first."""
    parts = [p for p in folder.split("/") if p not in ("", ".")]
    while parts and parts[0] == "..":
        parts.pop(0)
    if not parts or ".." in parts:
        return []
    tail = os.path.join(*parts)
    home = os.path.realpath(os.path.expanduser("~"))
    # Not a home folder or one above it: that is the whole machine, not the session's place.
    places = [p for p in (project, scratch) if p and os.path.isabs(p) and not _contains(os.path.realpath(p), home)]
    real, found = [os.path.realpath(p) for p in places], {}
    for up in _above(os.path.normpath(cwd)) if os.path.isabs(cwd) else ():
        at = os.path.realpath(up)
        if at == os.sep or _contains(at, home) or any(at != p and _contains(at, p) for p in real):
            break
        path = os.path.join(up, tail)
        if os.path.isdir(path):
            found.setdefault(os.path.realpath(path), path)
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
    if not folder or os.path.isdir(os.path.join(cwd, folder)):  # it is there: the error is another's
        return ""
    found = find(folder, cwd, project, scratch_folder(session_id) if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id) else None)
    if not found:
        return ""
    here = [cwd and os.path.realpath(cwd) == os.path.realpath(path) for path in found]
    said = f"canopy: `{folder}` was not found from the folder the shell was in. The shell keeps its folder from one command to the next"
    if len(found) > 1:
        names = [path + " (the shell is in it now)" * bool(at) for path, at in zip(found, here)]
        said += ". Folders of that name: " + ", ".join(names[:NAMED]) + (f" and {len(names) - NAMED} more" if len(names) > NAMED else "")
        return said + ". Change folder by absolute path, in every command."
    if here[0]:
        said += ", and it is already in that one"
    return said + f". Use `cd {shlex.quote(found[0])}`: an absolute path, in every command, works from anywhere."
