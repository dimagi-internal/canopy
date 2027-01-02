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
_BEFORE = {"if", "then", "do", "else", "!", "{", "nohup", "exec", "command", "while", "until"}
_RUNNERS = {"pytest", "py.test", "unittest", "vitest", "jest", "tox", "nox", "mocha"}
_SCRIPT = re.compile(r"(?:.*[_-])?(?:tests?|guards|checks?|ci_local)(?:[_-].*)?\.(?:py|sh)")
_TARGET = re.compile(r"(?:test|check)s?(?:[:._-].*)?")
_PYTHON = re.compile(r"python[\d.]*")
_SHELL = {"bash", "sh", "zsh", "dash"}
#: They start the command that follows `run`, or follows at once.
_STARTERS = {"uv", "poetry", "pdm", "pipenv", "hatch", "rye", "coverage", "uvx", "npx", "bunx"}
#: The options of all these that take the next word.
_VALUES = {"--with", "-w", "--with-editable", "--with-requirements", "--extra", "--no-extra", "--group", "--no-group", "--only-group",
           "--package", "--python", "-p", "--env-file", "--directory", "--project", "--index", "--default-index", "--index-url", "-i",
           "--extra-index-url", "--find-links", "-f", "--cache-dir", "--config-file", "--color", "--from", "-C", "--prefix", "--workspace",
           "--filter", "-F", "--cwd", "--source", "--rcfile", "--data-file", "--omit", "--include", "--file", "-P", "-e", "-W", "-X"}
_PLAIN = re.compile(r"[\w@%+=:,./*?~\[\]-]+")
_READS_ONLY = {"--collect-only", "--co", "--version", "--help"}
#: After one of these the tests may need what the call set up, which a command of its own would not have.
_SETS_UP = {"export", "source", ".", "eval", "declare", "typeset", "unset", "alias", "pushd", "popd", "conda", "nvm", "pyenv", "ulimit", "umask"}


def _after_options(words):
    words = list(words)
    while words and words[0].startswith("-") and words[0] not in ("-m", "--module", "-c"):
        option = words.pop(0)
        del words[:option in _VALUES]
    return words


def _shell_text(words):
    """What `bash -c` is given, or ""."""
    if os.path.basename(words[0]) in _SHELL:
        for k, w in enumerate(words[1:], 1):
            if re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", w):
                return " ".join(words[k + 1:k + 2])
            if not w.startswith("-") and words[k - 1] != "-o":
                break
    return ""


def _is_test(words):
    if not words or _READS_ONLY & set(words):
        return False
    prog, rest = os.path.basename(words[0]), words[1:]
    if prog in _RUNNERS or _SCRIPT.fullmatch(prog):
        return True
    if prog == "manage.py":
        return rest[:1] == ["test"]
    if prog in ("npm", "yarn", "pnpm", "bun"):
        rest = _after_options(rest)
        if rest[:1] == ["workspace"]:
            rest = rest[2:]
        if rest[:1] in (["exec"], ["dlx"], ["x"]):
            return _is_test(_after_options(rest[1:]))
        rest = _after_options(rest[1:]) if rest[:1] in (["run"], ["run-script"]) else rest
        return bool(rest) and (rest[0] in ("t", "tst") or bool(_TARGET.fullmatch(rest[0])) or prog != "npm" and rest[0] in _RUNNERS)
    if prog in ("make", "just", "mvn", "gradle", "gradlew", "cargo", "go"):
        named = []
        while rest := _after_options(rest):
            if rest[0].startswith("-"):     # `-c`, `-m`
                break
            named.append(rest.pop(0))
        return any(_TARGET.fullmatch(w) for w in (named[:1] if prog in ("cargo", "go") else named))
    if prog in _STARTERS:
        rest = _after_options(rest)
        if prog not in ("uvx", "npx", "bunx"):
            if rest[:1] != ["run"]:
                return False
            rest = _after_options(rest[1:])
        return _is_test(rest[1:] if rest[:1] in (["-m"], ["--module"]) else rest)
    if _PYTHON.fullmatch(prog):
        rest = _after_options(rest)
        return rest[:1] != ["-c"] and _is_test(rest[1:] if rest[:1] == ["-m"] else rest)
    if prog in _SHELL:
        text = _shell_text(words)
        return bool(runs(text, "/")) if text else _is_test(_after_options(rest))
    return False


def _unwrapped(words):
    """(what the command was given before it, the command): `X=1` and `env -u Y` stay, and `timeout 250` goes: it would cut
    the run again."""
    given = []
    while words:
        if _SET.fullmatch(words[0]):
            given.append(words.pop(0))
        elif words[0] in _BEFORE:
            del words[0]
        elif words[0] == "env":
            given.append(words.pop(0))
            while words and words[0].startswith("-"):
                given += words[:2 if words[0] in ("-u", "-C") else 1]
                del words[:2 if words[0] in ("-u", "-C") else 1]
        elif os.path.basename(words[0]) in ("timeout", "nice", "time"):
            timed = words.pop(0).endswith("timeout")
            while words and words[0].startswith("-"):
                del words[:2 if words[0] in ("-k", "-s", "-n", "-f", "-o") else 1]
            del words[:timed]
        else:
            break
    return given, words


def runs(command, cwd):
    """(its folder, None when that or what it needs is not known, its words) of each test run in `command`."""
    text = _REDIRECT.sub("", _COMMENT.sub("", _HEREDOC.sub(r"< here \3", command).replace("\\\n", " ")))
    lex = shlex.shlex(text, posix=True, punctuation_chars=";|&()<>\n")
    lex.whitespace, lex.whitespace_split, lex.commenters = " \t\r", True, ""
    found, words, known, folder, outer, set_up = [], [], {}, cwd, [], False
    fed = False     # it reads what another command prints, or `$(…)` stands in it

    def ended():
        nonlocal words, folder, set_up
        given, rest = _unwrapped(words)
        words = []
        if not rest:
            known.update(g.split("=", 1) for g in given)
        elif rest[0] == "cd":
            to = rest[1] if len(rest) == 2 else ""
            folder = os.path.normpath(os.path.join(folder, os.path.expanduser(to))) if to and folder and not re.search(r"[$`]|^-", to) else None
        elif rest[0] in _SETS_UP:
            set_up = True
        elif _is_test(rest) or [os.path.basename(rest[0]), *rest[1:2]] == ["canopy", "long"]:
            found.append((None if set_up or fed else folder, given + rest))
    try:
        for word in lex:
            if set(word) <= set(";|&()\n"):
                within = bool(words) and words[-1].endswith("$") and word.startswith("(")
                ended()
                for mark in re.findall(r"\|\||\|&?|.", word, re.S):
                    if mark == "(":
                        outer.append((folder, fed or within))
                    elif mark == ")":
                        folder, fed = outer.pop() if outer else (folder, False)
                    else:
                        fed = mark in ("|", "|&")
            else:
                words.append(re.sub(r"\$(?:(\w+)|\{(\w+)\})", lambda m: known.get(m[1] or m[2], m[0]), word))
        ended()
    except ValueError:      # a quote left open
        pass
    return found


def note(command, cwd):
    """What to tell the agent of its `command` that was cut, or ""."""
    found = runs(command, cwd)
    found += [run for _, words in found for run in runs(_shell_text(_unwrapped(list(words))[1]), cwd) if "long" in run[1][1:2]]
    goes_on = ("What `canopy long` started goes on: run the same `canopy long` command again for its result (exit 3: still running)."
               if any("long" in words[1:2] for _, words in found) else "")
    found = [(folder, words) for folder, words in found if "long" not in words[1:2] and not any(
        "long" in inner[1:2] for _, inner in runs(_shell_text(_unwrapped(list(words))[1]), cwd))]
    if goes_on and not found:
        return f"canopy: only the wait was cut. {goes_on}"
    if not found:
        return ""
    exact = []
    for folder, words in found:
        if folder and not any(re.search(r"[$`<>{}]", w) for w in [folder, *words]):
            line = " ".join(w if _PLAIN.fullmatch(w) else shlex.quote(w) for w in words)
            exact.append(f"`cd {shlex.quote(folder)} && canopy long -- {line}`")
    exact = list(dict.fromkeys(exact))
    how = " ; ".join(exact[:NAMED]) if exact and len(exact) <= NAMED else "`canopy long -- <the test command>`, in its folder and with what this call set up for it,"
    return (f"canopy: this call was cut at its time limit, and a test run it held was cut with it. Don't run that again in a plain "
            f"call: {how} runs it apart from the call, so none can cut it. Exit 3 means still running: run the same again." + f" {goes_on}" * bool(goes_on))
