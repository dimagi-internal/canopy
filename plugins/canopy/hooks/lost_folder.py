"""After a relative `cd` that failed: where that folder is, as an absolute path.

An agent that starts a command with the same relative `cd <clone>` as the one before may be inside it already: the `cd`
fails, and what follows runs elsewhere or not at all.

Used by credential_guard.py, which runs after every Bash call; this file is only loaded when the output holds such an
error. It speaks only when the command itself holds that `cd`, `pushd` or `git -C` and the error is the first line printed,
and not when the command named the folder before that (a clone that was to make it, and failed), holds a heredoc before it
or hands work to another machine or container. It looks at a fixed set of places, never down a tree: the folders above the
shell's own, and the session's folder, its scratch folder and their clones. A bare name (`tests`) counts only for a clone or
inside the shell's own clone. Never beside or above the session's own folder, and not through a whole home folder. Stdlib
only, Python 3.9.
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
#: The error may come from there, and no folder of this machine answers it.
_ELSEWHERE = re.compile(r"(?<![\w.-])(?:ssh|mosh|aws\s+ssm|docker|podman|nerdctl|kubectl|oc|lxc|nsenter|chroot|devcontainer)[\"'}]?\s", re.I)
#: Folders named when there are several.
NAMED = 3


def _commands(command):
    """[words, what ends it] of each simple command, its variables filled in where the command itself set them."""
    lex = shlex.shlex(command.strip(), posix=True, punctuation_chars=";|&()<>\n")
    lex.whitespace, lex.whitespace_split, lex.commenters = " \t\r", True, ""
    out, words, known = [], [], {}
    try:
        for word in lex:
            if word.startswith("<<"):  # a heredoc's text is for another program, perhaps on another machine
                return [*out, (words, "\n")]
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
    except ValueError:  # a quote left open: what came before it counts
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
    if not error or _QUOTES_ONE.search(command) or _ELSEWHERE.search(command):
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
    above = list(_above(os.path.normpath(cwd))) if os.path.isabs(cwd) else []
    clone = next((up for up in above if os.path.exists(os.path.join(up, ".git"))), None)

    def look(base, near=False):
        path = os.path.join(base, tail)
        # A bare name, as `tests` or `out`, is in many projects: elsewhere only a clone or worktree of that name is meant.
        if os.path.isdir(path) and (near or len(parts) > 1 or os.path.exists(os.path.join(path, ".git"))):
            found.setdefault(os.path.realpath(path), path)

    for up in above:
        at = os.path.realpath(up)
        if at == os.sep or _contains(at, home) or any(at != p and _contains(at, p) for p in real):
            break
        look(up, near=os.path.join(up, tail) == above[0] or bool(clone) and _contains(clone, up))
    for place in places:
        for base in (place, os.path.join(place, ".canopy-clones"), os.path.join(place, ".canopy-scratch")):
            look(base)
    return list(found.values())


def note(command, text, cwd, session_id, project):
    """What to tell the agent, or ""."""
    folder = failed_folder(command, text)
    if not folder or os.path.isdir(os.path.join(cwd, folder)):  # it is there: the error is another's
        return ""
    found = find(folder, cwd, project, scratch_folder(session_id) if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id) else None)
    if not found:
        return ""
    here = [bool(cwd) and os.path.realpath(cwd) == os.path.realpath(path) for path in found]
    if here == [True]:
        return (f"canopy: `{folder}` was not found because the shell was already in a folder of that name, {found[0]}. "
                f"An absolute path works from anywhere: `cd {shlex.quote(found[0])}`.")
    names = [path + " (the shell was in it)" * at for path, at in zip(found, here)]
    more = f" and {len(names) - NAMED} more" if len(names) > NAMED else ""
    return (f"canopy: `{folder}` was not found from the folder the shell was in. "
            + ("There is a folder of that name: " if len(names) == 1 else "Folders of that name: ") + ", ".join(names[:NAMED]) + more
            + ". An absolute path works from anywhere.")
