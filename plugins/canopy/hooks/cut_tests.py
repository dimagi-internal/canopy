"""After a Bash call with a test run in it was cut at its time limit: the command that does not lose the run.

Claude Code ends such a call with "Exit code 143 / Command timed out after 4m 30s", and the tests with it: they ran for
nothing. `canopy long -- <command>` (src/orchestrator/long_cli.py) runs them apart from the call. Used by
credential_guard.py, which runs after every Bash call; this file is only loaded for one that was cut. The command is
named in full where it can be read from the call; where it holds something only that shell knew (`$X`, a loop, `xargs`),
the line says how instead. Stdlib only, Python 3.9.
"""
import os
import re
import shlex

CUT = re.compile(r"\s*Exit code \d+\s+Command timed out after \d")
#: Commands named when the call held several.
NAMED = 3

_HEREDOC = re.compile(r"<<-?[ \t]*(['\"]?)(\w+)\1([^\n]*)\n.*?\n[ \t]*\2[ \t]*(?=\n|$)", re.S)
_COMMENT = re.compile(r"(?m)(?:^|(?<=\s))#[^\n]*$")
_REDIRECT = re.compile(r"(?<!\S)(?:\d|&)?>>?[ \t]*(?:&\d|[^\s;|&()]+)")
_SET = re.compile(r"([A-Za-z_]\w*)=(.*)", re.S)
_BEFORE = {"if", "then", "do", "else", "!", "{", "nohup", "env", "exec", "command", "while", "until"}
_RUNNERS = {"pytest", "py.test", "vitest", "jest", "tox", "nox", "mocha"}
#: They start what one of their next words names.
_STARTERS = re.compile(r"uv|uvx|npx|bunx|coverage|bash|sh|python[\d.]*")
_BY_TARGET = {"npm", "yarn", "pnpm", "bun", "make", "just", "cargo", "go", "mvn", "gradle", "gradlew"}
_TARGET = re.compile(r"(?:test|check)s?(?:[:._-].*)?")
_SCRIPT = re.compile(r"(?:.*[_-])?(?:tests?|guards|checks?|ci_local)(?:[_-].*)?\.(?:py|sh)")
_PLAIN = re.compile(r"[\w@%+=:,./*?~\[\]-]+")
_READS_ONLY = {"--collect-only", "--co", "--version", "--help"}


def _is_test(words):
    prog = os.path.basename(words[0])
    if _READS_ONLY & set(words):
        return False
    if prog in _RUNNERS or _SCRIPT.fullmatch(prog):
        return True
    if prog in _BY_TARGET:
        return any(_TARGET.fullmatch(w) for w in words[1:4])
    # A test file counts as what is run, not as what a linter is given.
    return bool(_STARTERS.fullmatch(prog)) and any(
        os.path.basename(w) in _RUNNERS or _SCRIPT.fullmatch(os.path.basename(w)) and (before == "run" or _STARTERS.fullmatch(os.path.basename(before)))
        for before, w in zip(words, words[1:9]))


def _unwrapped(words):
    """`words` without what goes before the command; `X=1` stays, and `timeout 250` goes: it would cut the run again."""
    given = []
    while words:
        if _SET.fullmatch(words[0]):
            given.append(words.pop(0))
        elif words[0] in _BEFORE:
            del words[0]
        elif os.path.basename(words[0]) in ("timeout", "nice", "time"):
            timed = words.pop(0).endswith("timeout")
            while words and words[0].startswith("-"):
                del words[:2 if words[0] in ("-k", "-s", "-n", "-f", "-o") else 1]
            del words[:timed]
        else:
            break
    return given, words


def runs(command, cwd):
    """(its folder or None when that is not known, its words) of each test run in `command`."""
    text = _REDIRECT.sub("", _COMMENT.sub("", _HEREDOC.sub(r"\3", command).replace("\\\n", " ")))
    lex = shlex.shlex(text, posix=True, punctuation_chars=";|&()<>\n")
    lex.whitespace, lex.whitespace_split, lex.commenters = " \t\r", True, ""
    found, words, known, folder, outer = [], [], {}, cwd, []

    def ended():
        nonlocal words, folder
        given, rest = _unwrapped(words)
        words = []
        if not rest:
            known.update(g.split("=", 1) for g in given)
        elif rest[0] == "cd":
            to = rest[1] if len(rest) == 2 else ""
            folder = os.path.normpath(os.path.join(folder, os.path.expanduser(to))) if to and folder and not re.search(r"[$`]|^-", to) else None
        elif _is_test(rest) or [os.path.basename(rest[0]), *rest[1:2]] == ["canopy", "long"]:
            found.append((folder, given + rest))
    try:
        for word in lex:
            if set(word) <= set(";|&()\n"):
                ended()
                for c in word:
                    if c == "(":
                        outer.append(folder)
                    elif c == ")" and outer:
                        folder = outer.pop()
            else:
                words.append(re.sub(r"\$(?:(\w+)|\{(\w+)\})", lambda m: known.get(m[1] or m[2], m[0]), word))
        ended()
    except ValueError:      # a quote left open
        pass
    return found


def note(command, cwd):
    """What to tell the agent of its `command` that was cut, or ""."""
    found = runs(command, cwd)
    if any("long" in words[1:2] for _, words in found):
        return ("canopy: only the wait was cut. What `canopy long` started goes on: run the same `canopy long` command "
                "again for its result (exit 3: still running).")
    if not found:
        return ""
    exact = []
    for folder, words in found:
        if folder and not any(re.search(r"[$`<>]", w) for w in [folder, *words]):
            line = " ".join(w if _PLAIN.fullmatch(w) else shlex.quote(w) for w in words)
            exact.append(f"`cd {shlex.quote(folder)} && canopy long -- {line}`")
    exact = list(dict.fromkeys(exact))
    how = " ; ".join(exact[:NAMED]) if exact and len(exact) <= NAMED else "`canopy long -- <the test command>`, in its folder"
    return (f"canopy: this call was cut at its time limit, and a test run it held was cut with it. Don't run that again in a plain "
            f"call: {how} runs it apart from the call, so none can cut it. Exit 3 means still running: run the same again.")
