"""One stop, with the quick way in it, for two searches that ran a whole command limit and found nothing.

  * `git log -S` / `-G` over the whole history of a partial clone (`--filter=blob:none`): such a clone holds no
    file contents, so the search downloads every version of every file, commit by commit;
  * `aws logs filter-log-events` over more than a day: it reads the log group from the start of the window, line
    by line. The same with no start at all, and `aws logs tail --since` more than a day.

Used by sleep_cap_guard.py, which runs on every Bash call; this file is only loaded for a command that names one of
the two. It stops a search ONCE: the same kind of search passes when this session was stopped for one in the last hour. All
that cannot be read from the command (a folder or a time held in something other than a plain variable or a `date`)
passes. Stdlib only, Python 3.9.
"""
import glob
import os
import re
import shlex
import subprocess
import time
from datetime import datetime, timezone

DAY_MS = 86_400_000
#: A window up to this passes: "24 hours ago" to now, and a day with its edges, are a day.
A_DAY = 26 / 24
#: The days in a window with no start.
ALL = float("inf")
#: `--max-items 20` or less says a few hits are enough.
FEW = 20
#: A search under `timeout N` this short cannot cost much.
SHORT_TIMEOUT_S = 60

_HEREDOC = re.compile(r"<<-?[ \t]*(['\"]?)(\w+)\1")
_ASSIGNED = re.compile(r"([A-Za-z_]\w*)=(.*)", re.S)
_VARIABLE = re.compile(r"\$(?:(\w+)|\{(\w+)\})")
_KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "{", "time", "export", "command"}


def _closing(text, i):
    """The index after the `)` that closes a bracket whose inside starts at `i`."""
    depth = 1
    while i < len(text):
        c = text[i]
        if c == "\\":
            i += 1
        elif c == "'":
            i = text.find("'", i + 1)
            if i < 0:
                break
        elif c == '"':
            i = _quote_end(text, i) - 1
        elif c in "()":
            depth += 1 if c == "(" else -1
            if not depth:
                return i + 1
        i += 1
    return len(text)


def _quote_end(text, i):
    """The index after the `"` that closes the one at `i`."""
    i += 1
    while i < len(text) and text[i] != '"':
        i = i + 2 if text[i] == "\\" else _closing(text, i + 2) if text.startswith("$(", i) else i + 1
    return i + 1


def commands(text, group=()):
    """Every simple command in `text`: (its words as written, quotes kept, and the `(…)` and `$(…)` it is in).
    Heredoc bodies and comments are left out."""
    words, word, heredocs, i, n = [], "", [], 0, len(text)
    group, inner, count = list(group), [], 0

    def end_word():
        nonlocal word
        if word:
            words.append(word)
        word = ""

    while i <= n:
        c = text[i] if i < n else "\n"
        if c == "\\" and i < n:
            word += "" if text[i + 1:i + 2] == "\n" else text[i:i + 2]
            i += 2
        elif c in "'\"" or text.startswith("$(", i) or c == "`":
            if c == "'" or c == "`":
                j = text.find(c, i + 1) + 1 or n
            else:
                j = _quote_end(text, i) if c == '"' else _closing(text, i + 2)
            part = text[i:j]
            word += part
            if c == "`":
                inner.append(part[1:-1])
            at = part.find("$(") if c != "'" else -1
            while at >= 0:
                end = _closing(part, at + 2)
                inner.append(part[at + 2:end - 1])
                at = part.find("$(", end)
            i = j
        elif c == "#" and not word:
            i = text.find("\n", i)
            i = n if i < 0 else i
        elif text.startswith("<<", i) and not text.startswith("<<<", i) and _HEREDOC.match(text, i):
            m = _HEREDOC.match(text, i)
            heredocs.append(m[2])
            end_word()
            i = m.end()
        elif c in "<>" or c == "&" and (text[i + 1:i + 2] == ">" or text[i - 1:i] in ("<", ">") and i):
            word += c
            i += 1
        elif c in " \t":
            end_word()
            i += 1
        elif c in ";|&()\n":
            end_word()
            if words:
                yield words, tuple(group)
            words = []
            for body in inner:
                count += 1
                yield from commands(body, (*group, f"${count}"))
            inner = []
            if c == "(":
                count += 1
                group.append(count)
            elif c == ")" and group:
                group.pop()
            i += 1
            if c == "\n":
                for delim in heredocs:
                    end = re.compile(r"^[ \t]*" + delim + r"[ \t]*$", re.M).search(text, min(i, n))
                    i = end.end() if end else n + 1
                heredocs = []
        else:
            word += c
            i += 1


def _date(body):
    """What `date …` prints, for the forms that only read the clock; None for anything else."""
    try:
        args = shlex.split(body)
    except ValueError:
        return None
    if args[:1] != ["date"]:
        return None
    rest = args[1:]
    while rest:
        a = rest.pop(0)
        if a in ("-d", "--date", "-v"):
            if not rest:
                return None
            rest.pop(0)
        elif not (a in ("-u", "--utc", "-ud") or a.startswith(("--date=", "-d", "-v"))
                  or re.fullmatch(r"\+[%\w:. -]+", a)):
            return None
        if a == "-ud" and rest:
            rest.pop(0)
    try:
        run = subprocess.run(args, capture_output=True, text=True, timeout=2, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    return run.stdout.strip() if run.returncode == 0 else None


def _sum(text):
    if len(text) > 80 or "**" in text or not re.fullmatch(r"[\d\s+\-*/()]+", text):
        return None
    try:
        return str(int(eval(text, {"__builtins__": {}}, {})))  # digits and + - * / ( ) only
    except Exception:
        return None


def value(raw, known):
    """The text the shell makes of the word `raw`, or None when that cannot be told. `known`: the variables set so far."""
    out, i, quoted = "", 0, False
    while i < len(raw):
        c = raw[i]
        if c == '"':
            quoted = not quoted
            i += 1
            continue
        if c == "'" and not quoted:
            end = raw.find("'", i + 1)
            if end < 0:
                return None
            out += raw[i + 1:end]
            i = end + 1
            continue
        if c == "\\":
            out += raw[i + 1:i + 2]
            i += 2
            continue
        if c == "`":
            return None
        if c != "$":
            out += c
            i += 1
            continue
        if raw.startswith("$((", i):
            end = _closing(raw, i + 2)
            inside = value(re.sub(r"(?<![\w$%+{])([A-Za-z_]\w*)(?![\w(])", _dollar(known), raw[i + 3:end - 2]), known)
            piece = _sum(inside) if inside is not None else None
        elif raw.startswith("$(", i):
            end = _closing(raw, i + 2)
            body = _VARIABLE.sub(lambda m: known.get(m[1] or m[2]) or m[0], raw[i + 2:end - 1])
            piece = None if "$" in body or "`" in body else _date(body)
        else:
            m = _VARIABLE.match(raw, i)
            if not m:
                return None
            end, name = m.end(), m[1] or m[2]
            piece = known[name] if name in known else os.environ.get(name)
        if piece is None:
            return None
        out += piece
        i = end
    return out


def _dollar(known):
    """In `$(( … ))` a variable needs no `$`."""
    return lambda m: "$" + m[1] if m[1] in known else m[0]


#: The options, with a value in the next word, of what may stand before a command; only these are read past.
_BEFORE = {"timeout": ("-k", "-s"), "env": ("-u",), "nice": ("-n",), "nohup": (), "stdbuf": ("-i", "-o", "-e")}
_SECONDS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def _program(word):
    return os.path.basename(word.strip("\"'\\"))


def _run(words):
    """The command itself, without `VAR=x`, shell words, `env`, `nice` or `timeout N` before it: (its words, that N
    or None)."""
    limit, i = None, 0
    while i < len(words):
        w = _program(words[i])
        if words[i] in _KEYWORDS or _ASSIGNED.fullmatch(words[i]):
            i += 1
        elif w in _BEFORE:
            i += 1
            while i < len(words) and words[i].startswith("-"):
                if words[i] in ("--help", "--version"):
                    return [], None
                i += 2 if words[i] in _BEFORE[w] else 1
            if w == "timeout":
                m = re.fullmatch(r"(\d+(?:\.\d+)?)([smhd]?)", words[i]) if i < len(words) else None
                limit = float(m[1]) * _SECONDS[m[2]] if m else None
                i += 1
        else:
            break
    return words[i:], limit


def _config(folder, git_dir=""):
    """The text of the git config that `folder` uses (or that `--git-dir` names), and the top of its checkout; found
    without starting git."""
    here = os.path.abspath(folder)
    if git_dir:
        with open(os.path.join(here, os.path.expanduser(git_dir), "config"), encoding="utf-8") as f:
            return f.read(100_000), here
    while True:
        git = os.path.join(here, ".git")
        if os.path.isfile(git):                      # a worktree: a file that names the folder
            with open(git, encoding="utf-8") as f:
                git = os.path.join(here, f.read().split("gitdir:", 1)[1].strip())
            common = os.path.join(git, "commondir")
            if os.path.isfile(common):
                with open(common, encoding="utf-8") as f:
                    git = os.path.join(git, f.read().strip())
        if os.path.isdir(git):
            with open(os.path.join(git, "config"), encoding="utf-8") as f:
                return f.read(100_000), here
        if os.path.dirname(here) == here:
            return "", here
        here = os.path.dirname(here)


#: Options of `git log` whose value is the next word.
_LOG_VALUES = {"-n", "--max-count", "--skip", "--since", "--after", "--until", "--before", "--author", "--grep"}


def _narrow(paths, folder, top):
    """Do these pathspecs, (as written, what the shell makes of it), keep the search to some files or folders? A quoted
    pattern does not: git looks for it in the whole tree. Nor does an exclusion."""
    kept = [(raw, p) for raw, p in paths if p is None or not re.match(r":(?:[!^]|\([^)]*exclude)", p)]
    for raw, p in kept:
        if p is None:
            continue
        filled_in = not re.search(r"[\"'\\]", raw) and glob.glob(os.path.join(folder, p))
        if p.startswith(":") or re.search(r"[*?\[]", p) and not filled_in \
                or os.path.normpath(os.path.join(folder, p)) == top:
            return False
    return bool(kept)


def _whole_history(words, known, folder):
    """Is this `git log -S…` / `-G…` over the whole history of a partial clone? A count (`-n`) or `--since` makes no
    difference: hits are counted, not commits, and a week of commits is as slow."""
    args, git_dir = [(w, value(w, known)) for w in words[1:]], ""
    while args and (args[0][1] or "").startswith("-"):
        flag, eq, given = args.pop(0)[1].partition("=")
        if flag in ("-C", "-c", "--git-dir", "--work-tree") and not eq:
            given = args.pop(0)[1] if args else None
        if flag == "-C":
            folder = os.path.join(folder, os.path.expanduser(given)) if folder and given else None
        elif flag == "--git-dir":
            if not given:
                return False
            git_dir = given
        elif flag not in ("-c", "--work-tree", "--no-pager", "-P"):
            return False
    if not folder or not args or args.pop(0)[1] != "log":
        return False
    pickaxe, paths, i = False, [], 0
    while i < len(args):
        raw, a = args[i]
        if re.match(r"[\"']?-[SG]", raw):           # a search, whatever the `$q` in it is
            pickaxe = True
            i += a is not None and len(a) == 2
        elif a == "--":
            paths += args[i + 1:]
            break
        elif a is None:
            if not raw.startswith("-"):             # it may be a path
                return False
        elif a in _LOG_VALUES:
            i += 1
        elif a.startswith(("-L", "--no-walk")):
            return False
        elif not re.match(r"-|\d*[<>&]", a):
            if re.search(r"\.\.|^\^", a):
                return False
            if os.path.exists(os.path.join(folder, a)):
                paths.append((raw, a))
        i += 1
    if not pickaxe:
        return False
    config, top = _config(folder, git_dir)
    if not re.search(r"^\s*partialclonefilter\s*=\s*\"?(?:blob:none|tree:)", config, re.M | re.I):
        return False
    return not _narrow(paths, folder, top)


def _long_window(words, known, now_ms):
    """How many days of a log this `aws logs filter-log-events` or `aws logs tail` reads, line by line, when that can be
    told and is over one (`ALL` with no start given); else 0."""
    text = " ".join(words)
    few = re.search(r" --max-items[= ]\"?(\d+)", text)
    if few and int(few[1]) <= FEW or re.search(r" (?:--log-stream-name|--no-paginate|--cli-input|--help|help\b)", text):
        return 0
    given, unread = {}, False
    for i, w in enumerate(words):
        m = re.match(r"--(start-time|end-time|since)(?:=(.*))?$", w, re.S)
        if m:
            given[m[1]] = value(m[2] if m[2] is not None else (words[i + 1:i + 2] or ["$"])[0], known)
        elif re.match(r"\"?\$", w) and not re.match(r"--[\w-]+$", words[i - 1]):
            more = value(w, known)                      # a word that may hold the start
            unread = unread or more is None or "--" in more and bool(re.search("start|since|cli-input", more))
    if "tail" in words:
        since = given.get("since") or ""
        m = re.fullmatch(r"(\d+)([smhdw])", since)
        if m:
            days = int(m[1]) * _SECONDS[m[2]] / 86400
        else:
            try:
                at = datetime.fromisoformat(since.replace("Z", "+00:00"))
            except ValueError:
                return 0
            days = (now_ms / 1000 - (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).timestamp()) / 86400
        return days if days > A_DAY else 0
    if "start-time" not in given:
        return 0 if unread else ALL
    start, end = given["start-time"], given.get("end-time", str(now_ms))
    # Milliseconds since 1970: 13 digits. Anything else is not a time this can read.
    if not all(re.fullmatch(r"\d{13}", t or "") for t in (start, end)):
        return 0
    days = (min(int(end), now_ms) - int(start)) / DAY_MS
    return days if days > A_DAY else 0


def find(cmd, cwd, now_ms=None):
    """The slow searches in `cmd`, `git` and `logs`, each with what the message needs."""
    found = {}
    _look(cmd, cwd or None, int(time.time() * 1000) if now_ms is None else now_ms, found, {}, 0)
    return found


def _look(cmd, folder, now_ms, found, known, depth):
    outer = []
    for words, group in commands(cmd):
        while outer and outer[-1][0] != group[:len(outer)]:
            folder = outer.pop()[1]
        while len(outer) < len(group):
            outer.append((group[:len(outer) + 1], folder))
        for w in words:
            m = _ASSIGNED.fullmatch(w)
            if m:
                known[m[1]] = value(m[2], known)
            elif w not in _KEYWORDS:
                break
        first = next((w for w in words if w not in _KEYWORDS), "")
        if first in ("for", "read", "local", "declare"):      # set to something this does not follow
            for name in words[words.index(first) + 1:]:
                known[name.split("=")[0]] = None
            continue
        run, limit = _run(words)
        if not run or limit is not None and limit <= SHORT_TIMEOUT_S:
            continue
        program = _program(run[0])
        if program == "cd":
            to = value(run[1], known) if len(run) > 1 else "~"
            folder = os.path.join(folder or "/", os.path.expanduser(to)) if to and (folder or to[0] in "/~") else None
        elif program in ("bash", "sh", "zsh", "dash") and depth < 3:
            at = next((i for i, w in enumerate(run[1:], 1) if not w.startswith("-") or re.fullmatch(r"-[a-z]*c", w)), 0)
            text = value(run[at + 1], known) if at and run[at].startswith("-") and len(run) > at + 1 else None
            if text:
                _look(text, folder, now_ms, found, dict(known), depth + 1)
        elif program == "git" and "log" in run:
            if _whole_history(run, known, folder):
                found.setdefault("git", True)
        elif program == "aws" and "logs" in run and {"filter-log-events", "tail"} & set(run):
            days = _long_window(run, known, now_ms)
            if days:
                found["logs"] = max(days, found.get("logs", 0))


_SAY = {
    "git": "`git log -S`/`-G` over the whole history of a partial clone (--filter=blob:none). The clone holds no old file "
           "contents, so this downloads every version of every file, and such searches ran to their time limit without an "
           "answer. `-n` and `--since` do not shorten it. Quicker: end it with a file, `-- <path>` (`git grep -n '<text>'` finds which); `git blame <file>` or "
           "`git log -L <line>,<line>:<file>` for one line; `git log --grep='<word>'` for commit messages; "
           "`gh search prs '<text>' --repo <owner/repo>`.",
    "logs": "`aws logs filter-log-events` or `aws logs tail` over {days}. It reads the log line by line from the start, and "
            "long windows ran to their time limit without an answer. Quicker: Logs Insights, `aws logs start-query --log-group-name <group> "
            "--start-time <seconds> --end-time <seconds> --query-string 'fields @timestamp, @message | filter @message "
            "like \"<text>\" | sort @timestamp desc | limit 50'`, then `aws logs get-query-results --query-id <id>` until its "
            "status is Complete (its times are in seconds, not milliseconds); or a window of a day or less.",
}


def refusal(cmd, cwd, earlier, now_ms=None):
    """The one stop for a slow search in `cmd`, or "". `earlier`: gives the commands this session ran lately, each with
    the folder it ran in: a search that passed in a full clone was no warning for a partial one."""
    found = find(cmd, cwd, now_ms)
    if not found:
        return ""
    for past, where in earlier():
        for kind in find(past, where or cwd, now_ms) if "log" in past else ():
            found.pop(kind, None)
    if not found:
        return ""
    days = "everything the group holds" if found.get("logs") == ALL else f"{found.get('logs', 0):.0f} days"
    return ("canopy: stopped once, nothing in this command ran. "
            + " ".join(_SAY[kind].format(days=days) for kind in found)
            + " If this search is what you need, run the same command again: it passes.")
