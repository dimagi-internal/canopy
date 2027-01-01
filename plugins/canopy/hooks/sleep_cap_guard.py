#!/usr/bin/env python3
"""Rail: no foreground shell wait sleeps past the prompt-cache window.

A wait that is too long is RUN AND STOPPED AT THE LIMIT, not refused (`bounded`): its sleeps get a
deadline, and the first one that does not fit ends the call with exit 3 and a line saying to run it
again, the way `canopy wait` does. Only a wait that cannot be stopped that way is refused.

The prompt cache expires 5 minutes after it was last used. A foreground Bash call that
sleeps longer than that wakes into a COLD cache: the next model call re-writes the whole
context (450-720k tokens on a long ACE phase agent) and is slower for it. The pattern
this catches: phase agents waiting on children with `sleep 300`..`sleep 595` and
`perl -e 'select(undef,undef,undef,590)'` — the second spelling used because the harness
refuses a bare long `sleep` — waking many times per wait, each wake a full re-cache.

So the cap is 270 s (5 min minus headroom for the call itself), counted the way the
wait actually runs:

  * every sleep the command line can reach is summed: `sleep N` (with s/m/h/d suffixes
    and several operands), `perl -e 'select(undef,undef,undef,N)'` / `sleep N`,
    `python -c 'time.sleep(N)'`, PowerShell `Start-Sleep`, and anything inside
    `bash|sh|zsh -c '...'`;
  * a `for` loop multiplies its body by its iteration count (`$(seq ...)`, `{a..b}`,
    a literal word list, C-style `for ((i=0;i<N;i++))`) — `for i in $(seq 1 115); do
    sleep 5; done` is 575 s, not 5;
  * a `while`/`until` loop that sleeps is unbounded;
  * what runs side by side counts once, by the longest: the commands of a pipeline, and jobs
    put in the background with `&` and collected by `wait` (a job nothing waits for is free);
  * `timeout D cmd` caps what `cmd` can wait;
  * and nothing can outlast the Bash tool's own `timeout` (default 120 s), so a wait is
    judged on min(estimate, tool timeout) — an unbounded poll loop under the default
    timeout is fine; the same loop under `timeout: 600000` is not.

Only waits are judged. A 10-minute test suite has no sleep in it and is never touched;
`run_in_background: true` commands are allowed (they don't hold the session).

Stopping at the limit (`bounded`) puts shell functions named `sleep` and `canopy` in front of the
command, so only the waiting is cut short: a command that is running is never killed. It is done only
  * in `bypassPermissions` mode (every runner session): the changed command is judged by the same
    permission rules, but elsewhere its new first line could miss an allow rule and prompt somebody;
  * for sleeps this shell runs itself. `bash -c`, `timeout`, perl or python, a pipeline, `(...)` and a
    `&` job run theirs out of reach of the functions, or would end without ending the call. A
    `canopy wait` may run in any of the last three, and after `timeout 200`: it is told the seconds left,
    down to one reading, and says itself when it is not settled (but an endless loop round one would never pause);
  * when each single sleep fits, or only looking follows the one that does not (`sleep 600; gh pr view
    3`): that one is shortened and the look happens early. Before anything that acts, it is refused.

A refusal stops the whole call, so when the wait is one statement of many it also names the
statements that did not run, before and after the wait, and says to split the call
(`rest_of_call`).

The right patterns, named in the refusal: `canopy wait pr|run` for GitHub; run the work in the
background and wait on its completion notification; poll in steps of <= 270 s.

In a ONE-SHOT runner turn (see one_shot_turn_guard.py) background is not available, and
every layer has to agree on ONE wait shape (`ONE_SHOT_POLL`): a single foreground call of
at most 270 s that loops a check with short sleeps inside, its Bash `timeout` set to cover
the loop. Two things there are refused that are allowed elsewhere:
  * a wait that would outlive the call's own Bash `timeout` — Claude Code does not kill such a
    command, it MOVES IT TO THE BACKGROUND, the very state one_shot_turn_guard exists to
    prevent (the result then needs a completion notice the ended session never gets);
  * so the min(estimate, tool timeout) leniency above does not apply.
Claude Code's own advice ("use Monitor / run_in_background", and its refusal of a leading
`sleep N; check`) does not fit a one-shot turn; the loop shape passes both it and these guards.

Many short looks are a wait too (`repeated_check`): the same pull request or run read
`REPEAT_LIMIT` times in `REPEAT_WINDOW_S`, each in a call of its own, uses up the hourly GitHub allowance
every session on the account shares. The next such call is refused and pointed at `canopy wait`. Counted
from the session transcript, only for a call that does nothing but look, and from the last `canopy wait` on.
A wait written by hand (`hand_poll`: a loop that sleeps between looks, or a long sleep and a look) gets one
round, also when the loop is in a script file the call runs or in Python (`_kept_poll`). A helper agent is judged on its own transcript (`_own_transcript`).

Several sleeps in a row are a wait too (`slept_again`): calls that only wait and look, `ROW_FROM_S` or more each, add up
over `ROW_WINDOW_S` by the time they took, and in a runner's turn the one that takes them past the cap is refused, naming
`canopy wait time`. A loop that checks something counts only when what it checks is another conversation or a learning run.

Override: CANOPY_SLEEP_CAP_SECONDS (a number; 0 or "off" disables the rail).
Fails OPEN on any unexpected input — a rail that wedges sessions is worse than the gap.
Stdlib only (system python3, like every canopy hook).

Besides waits, this hook stops a search that is bound to take minutes, once (`slow_search`).
"""
import json
import math
import os
import re
import shlex
import sys
from datetime import datetime, timedelta, timezone

DEFAULT_CAP_S = 270
#: Claude Code's Bash default when the call names no `timeout` (ms).
DEFAULT_TOOL_TIMEOUT_MS = 120_000
SHELL_TOOLS = {"Bash", "PowerShell"}

#: The one wait shape a one-shot runner turn may use — the same words as one_shot_turn_guard.py,
#: background_wait_guard.py and agent-core/turn.md (tests/test_one_shot_wait_shape.py pins it).
ONE_SHOT_POLL = (
    "`canopy wait pr <n>` (its checks; `--merged` for its merge) or `canopy wait run <id>`, with the "
    "Bash call's `timeout: 270000`: it waits at most 240 s, prints the states, and exits 0 good, "
    "1 not good, 3 not yet (run it again). A merge or a deploy that will take long: `canopy wait pr <n> "
    "--merged --wake` (or `canopy wait deploy <n> --wake`), then end the turn; canopy starts this "
    "conversation again when it is over. Anything else that takes over five minutes (a learning run, a timed "
    "job): `canopy wait time <minutes>`, then end the turn. For a shorter wait, "
    "a single foreground Bash call of at most 270 s that loops a check with short sleeps inside, "
    "with the call's `timeout` set to cover the loop: "
    "`for i in $(seq 1 8); do <check> && break; sleep 30; done` with timeout: 270000 — then "
    "decide, and make another such call if it is still not done. Not a leading `sleep N; <check>` "
    "(Claude Code refuses it), and not Monitor or a background command (a one-shot turn refuses "
    "them, whatever Claude Code's hints say)"
)

_UNIT = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}
_SEPARATORS = {";", "&&", "||", "|", "&", ";;", "|&"}
_TRANSPARENT = {")", "}", "!", "then", "else", "fi", "elif", "if", "in", "esac", "time"}
_SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}

INF = math.inf


# ---------------------------------------------------------------------------------------
# Pre-processing
# ---------------------------------------------------------------------------------------

def _arith(m: "re.Match") -> str:
    expr = m.group(1)
    # Digits and + - * / only, never `**`: `$((9**9**9**9))` would hang this hook computing a
    # number with billions of digits. A short cap keeps plain multiplication cheap too.
    if len(expr) <= 64 and "**" not in expr and re.fullmatch(r"[\d\s+\-*/()]+", expr):
        try:
            return str(int(eval(expr, {"__builtins__": {}}, {})))  # digits + operators only
        except Exception:
            return m.group(0)
    return m.group(0)


def _newlines_to_semicolons(cmd: str) -> str:
    """Unquoted newlines end a statement; shlex would otherwise treat them as spaces and
    glue `sleep 5` onto the `done` on the next line."""
    out, quote, esc = [], None, False
    for ch in cmd:
        if esc:
            out.append(ch)
            esc = False
            continue
        if ch == "\\" and quote != "'":
            esc = True
            out.append(ch)
            continue
        if quote:
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "\n":
            out.append(" ; ")
            continue
        out.append(ch)
    return "".join(out)


_HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n.*?\n[ \t]*\2[ \t]*(?=\n|$)", re.S)


_OPERATOR = re.compile(r"&&|\|\||;;|\|&|[;&|()]")


def _tokens(cmd: str):
    # A heredoc body is DATA (a doc being written, a commit message), not commands —
    # "sleep 600" in a README must not be read as a wait.
    cmd = _HEREDOC.sub(" ", cmd)
    cmd = re.sub(r"\$\(\((.*?)\)\)", _arith, cmd)
    # Redirections (`2>&1`, `&>file`, `>&2`) are not a background `&`.
    cmd = re.sub(r"\d*>&\d*-?|&>>?", " > ", cmd)
    cmd = _newlines_to_semicolons(cmd)
    lex = shlex.shlex(cmd, posix=True, punctuation_chars=";&|()")
    lex.whitespace_split = True
    lex.commenters = "#"
    # shlex returns a run of punctuation as one token: `)&` is `)` then `&`.
    return [part for tok in lex
            for part in (_OPERATOR.findall(tok) if re.fullmatch(r"[;&|()]+", tok) else [tok])]


# ---------------------------------------------------------------------------------------
# Durations
# ---------------------------------------------------------------------------------------

def _duration(word: str):
    """`5`, `1.5m`, `2h` → seconds; `infinity` → inf; anything else (a $VAR) → None."""
    if word.lower() in ("inf", "infinity"):
        return INF
    m = re.fullmatch(r"(\d+(?:\.\d+)?|\.\d+)([smhd]?)", word)
    if not m:
        return None
    return float(m.group(1)) * _UNIT[m.group(2)]


def _sleep_operands(args) -> float:
    total = 0.0
    for a in args:
        d = _duration(a)
        if d is not None:
            total += d
    return total


def _perl_seconds(code: str) -> float:
    total = 0.0
    for m in re.finditer(r"select\s*\(\s*undef\s*,\s*undef\s*,\s*undef\s*,\s*([\d.]+)\s*\)", code):
        total += float(m.group(1))
    for m in re.finditer(r"\b(?:usleep|sleep)\s*\(?\s*([\d.]+)", code):
        n = float(m.group(1))
        total += n / 1e6 if code[m.start():m.start() + 6] == "usleep" else n
    return total


def _python_seconds(code: str) -> float:
    return sum(float(m.group(1)) for m in re.finditer(r"\bsleep\s*\(\s*([\d.]+)\s*\)", code))


def _powershell_seconds(cmd: str) -> float:
    total = 0.0
    for m in re.finditer(r"(?i)\b(?:Start-Sleep|sleep)\b([^;|\n]*)", cmd):
        rest = m.group(1)
        ms = re.search(r"(?i)-(?:m|milliseconds)\s+([\d.]+)", rest)
        if ms:
            total += float(ms.group(1)) / 1000
            continue
        s = re.search(r"(?i)(?:-(?:s|seconds)\s+)?([\d.]+)", rest)
        if s:
            total += float(s.group(1))
    return total


def _loop_count(words):
    """Iterations of `for v in WORDS`, or None when it can't be known."""
    text = " ".join(words)
    m = re.search(r"(?:\$\s*\(|`)\s*seq\s+(-?\d+)(?:\s+(-?\d+))?(?:\s+(-?\d+))?\s*(?:\)|`)", text)
    if m:
        nums = [int(x) for x in m.groups() if x is not None]
        if len(nums) == 1:
            first, step, last = 1, 1, nums[0]
        elif len(nums) == 2:
            first, step, last = nums[0], 1, nums[1]
        else:
            first, step, last = nums
        if step == 0:
            return None
        return max(0, (last - first) // step + 1)
    m = re.fullmatch(r"\{(-?\d+)\.\.(-?\d+)(?:\.\.(\d+))?\}", text.strip())
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        step = int(m.group(3) or 1) or 1
        return abs(b - a) // step + 1
    if any(ch in text for ch in "$`*?"):
        return None
    return len(words)


# ---------------------------------------------------------------------------------------
# A small recursive walk over the token stream
# ---------------------------------------------------------------------------------------

class _Walk:
    def __init__(self, toks):
        self.t = toks
        self.i = 0
        #: Seconds the longest background job still has to run.
        self.jobs = 0.0
        #: The longest single wait, and whether some wait runs outside this shell (see `bounded`).
        self.longest = 0.0
        self.out_of_reach = False
        self._sleeps = 0.0  # seconds of `sleep` met so far, and whether a `canopy wait` was
        self._waits = False

    def peek(self):
        return self.t[self.i] if self.i < len(self.t) else None

    def take(self):
        tok = self.peek()
        self.i += 1
        return tok

    def seq(self, stop=()):
        """Seconds of a statement list, up to (not past) a token in `stop`."""
        total = 0.0
        while self.peek() is not None and self.peek() not in stop:
            tok = self.peek()
            if tok in _SEPARATORS:
                self.take()
                continue
            total += self.and_or(stop)
        return total

    def and_or(self, stop):
        """`a | b && c`, which a trailing `&` puts in the background as a whole."""
        jobs, slept = self.jobs, self._sleeps
        secs = self.pipeline(stop)
        while self.peek() in ("&&", "||"):
            self.take()
            secs += self.pipeline(stop)
        if self.peek() != "&":
            return secs
        self.jobs = max(jobs, secs)
        self.out_of_reach = self.out_of_reach or self._sleeps > slept
        return 0.0

    def pipeline(self, stop):
        slept = self._sleeps
        secs = self.statement(stop)
        while self.peek() in ("|", "|&"):
            self.take()
            secs = max(secs, self.statement(stop))
            self.out_of_reach = self.out_of_reach or self._sleeps > slept
        return secs

    def statement(self, stop):
        tok = self.peek()
        if tok == "for":
            return self.for_loop()
        if tok in ("while", "until"):
            return self.cond_loop()
        if tok == "wait":
            self.take()
            secs, self.jobs = self.jobs, 0.0
            return secs
        if tok in ("(", "{"):
            self.take()
            close, slept = ")" if tok == "(" else "}", self._sleeps
            secs = self.seq(stop=(close,))
            if self.peek() == close:
                self.take()
            self.out_of_reach = self.out_of_reach or (tok == "(" and self._sleeps > slept)
            return secs
        if tok in _TRANSPARENT or tok in ("do", "done"):
            self.take()
            return 0.0
        words = []
        while self.peek() is not None and self.peek() not in _SEPARATORS \
                and self.peek() not in stop and self.peek() not in ("(", ")", "do", "done"):
            words.append(self.take())
        secs = _simple(words)
        if secs > 0:
            if _canopy_in_reach(words):
                self._waits = True
                secs_alone = min(secs, _ONE_WAIT_S)     # it is told the seconds left, so it always fits
            else:
                secs_alone = secs
                if words[0] == "sleep":
                    self._sleeps += secs
                else:
                    self.out_of_reach = True
            self.longest = max(self.longest, secs_alone)
        if secs != INF:
            self.jobs = max(0.0, self.jobs - secs)
        return secs

    def for_loop(self):
        self.take()  # for
        words = []
        while self.peek() is not None and self.peek() != "do":
            words.append(self.take())
        if self.peek() == "do":
            self.take()
        body = self.seq(stop=("done",))
        if self.peek() == "done":
            self.take()
        if not body:
            return 0.0
        joined = " ".join(words)
        c = re.search(r"\(\s*\(\s*\w+\s*=\s*(-?\d+)\s*;\s*\w+\s*(<=|<)\s*(-?\d+)", joined)
        if c:
            first, op, last = int(c.group(1)), c.group(2), int(c.group(3))
            count = max(0, last - first + (1 if op == "<=" else 0))
        else:
            items = [w for w in words if w not in (";",)]
            if items and items[0] not in ("(",):
                items = items[1:]  # the loop variable
            if items and items[0] == "in":
                items = items[1:]
            count = _loop_count(items) if items else None
        return INF if count is None else body * count

    def cond_loop(self):
        self.take()  # while / until
        slept, waits, self._waits = self._sleeps, self._waits, False
        cond = self.seq(stop=("do",))
        if self.peek() == "do":
            self.take()
        body = self.seq(stop=("done",))
        if self.peek() == "done":
            self.take()
        self.out_of_reach = self.out_of_reach or (self._waits and self._sleeps == slept)
        self._waits = self._waits or waits
        return INF if (cond or body) else 0.0


#: `canopy wait` never waits longer than this in one call, whatever it is asked (MAX_WAIT in wait_cli.py). True of every
#: version: one from before 29 December 2026 refuses a longer time at once. So no version has to be asked for here.
_CANOPY_WAIT_MAX_S = 270.0
_TIMEOUT_S = re.compile(r"\d+(?:\.\d+)?[smhd]?")


def _canopy_in_reach(words) -> bool:
    """Does the function `canopy` that `bounded` defines get this command: `canopy …`, also after `VAR=value` and `timeout 200`?"""
    while words and re.fullmatch(r"[A-Za-z_]\w*=.*", words[0]):
        words = words[1:]
    if words[:1] == ["timeout"] and len(words) > 2 and _TIMEOUT_S.fullmatch(words[1]):
        words = words[2:]
    return words[:1] == ["canopy"]


def _canopy_wait_seconds(args) -> float:
    """`canopy wait` polls by itself (src/orchestrator/wait_cli.py): `--seconds` or `--timeout`, the last one given, else
    240 (`plugin`: one read). Its help waits for nothing; `--wake` looks twice and leaves, and `time` only asks."""
    if "-h" in args or "--help" in args:
        return 0.0
    if "--wake" in args or args[:2] == ["wait", "time"]:
        return 15.0
    asked = None
    for name, nxt in zip(args, [*args[1:], ""]):
        flag, eq, value = name.partition("=")
        if flag in ("--seconds", "--timeout"):
            seconds = _duration(value if eq else nxt)
            asked = asked if seconds is None else seconds
    if asked is None:
        asked = 0.0 if args[:2] == ["wait", "plugin"] else 240.0
    asked = min(asked, _CANOPY_WAIT_MAX_S)
    return max(asked, 1.0)  # one read is not 0, so a loop of them still counts as a wait


def _simple(words) -> float:
    """Seconds one simple command can wait."""
    while words and re.fullmatch(r"[A-Za-z_]\w*=.*", words[0]):
        words = words[1:]  # VAR=value prefixes
    if not words:
        return 0.0
    cmd = os.path.basename(words[0])
    args = words[1:]
    if cmd in ("sleep", "gsleep"):
        return _sleep_operands(args)
    if cmd == "canopy" and (args[:1] == ["wait"] or args[:2] in (["queue", "jump"], ["queue", "merge"])):
        return _canopy_wait_seconds(args)
    if cmd in ("timeout", "gtimeout"):
        rest = list(args)
        while rest and rest[0].startswith("-"):
            opt = rest.pop(0)
            if opt in ("-s", "-k", "--signal", "--kill-after") and rest:
                rest.pop(0)
        if not rest:
            return 0.0
        cap = _duration(rest[0])
        inner = _simple(rest[1:])
        return inner if cap is None else min(cap, inner)
    if cmd in ("nohup", "exec", "command", "env", "nice", "caffeinate"):
        return _simple([a for a in args if not a.startswith("-")])
    if cmd in _SHELLS and "-c" in args:
        idx = args.index("-c")
        if idx + 1 < len(args):
            return wait_seconds(args[idx + 1])
    if cmd.startswith("perl"):
        return sum(_perl_seconds(args[i + 1]) for i, a in enumerate(args)
                   if a in ("-e", "-E") and i + 1 < len(args))
    if cmd.startswith("python"):
        return sum(_python_seconds(args[i + 1]) for i, a in enumerate(args)
                   if a == "-c" and i + 1 < len(args))
    return 0.0


def wait_seconds(cmd: str) -> float:
    """Upper bound on the seconds a shell command line spends SLEEPING (inf = unbounded)."""
    if not isinstance(cmd, str) or not cmd.strip():
        return 0.0
    w = _Walk(_tokens(cmd))
    total = w.seq()
    return total


# ---------------------------------------------------------------------------------------
# The rest of a refused call
# ---------------------------------------------------------------------------------------
# A refusal stops the WHOLE call, so when the wait is one statement of many (a build, then a
# 300 s wait, then commit + push + PR) the agent has to learn that nothing ran and what to
# re-run.

_OPENERS = {"for", "while", "until", "if", "case", "select", "{", "("}
_CLOSERS = {"done", "fi", "esac", "}", ")"}
_RESTART = {"do", "then", "else", "elif", "{", "(", "!", "time"}


def top_statements(cmd: str):
    """`cmd` split into its top-level statements (raw text). Separators inside quotes, `$(…)`,
    backticks, heredoc bodies and a loop / if / case / group body do not split it."""
    out, cur, word = [], [], []
    depth, at_start, pending = 0, True, []
    i, n = 0, len(cmd)

    def end_word():
        nonlocal depth, at_start
        w = "".join(word)
        word.clear()
        if not w:
            return
        if at_start and w in _OPENERS:
            depth += 1
        elif at_start and w in _CLOSERS:
            depth = max(0, depth - 1)
        at_start = at_start and (w in _RESTART or w in _OPENERS)

    def flush():
        end_word()
        text = "".join(cur).strip()
        if text:
            out.append(text)
        cur.clear()

    while i < n:
        c = cmd[i]
        if c == "\\":
            cur.append(cmd[i:i + 2]); word.append("x"); i += 2; continue
        if c in "'\"`" or cmd.startswith("$(", i):
            j = i + 2 if c == "$" else i + 1
            close = ")" if c == "$" else c
            nest = 1
            while j < n:
                if cmd[j] == "\\" and close != "'":
                    j += 2; continue
                if close == ")" and cmd[j] == "(":
                    nest += 1
                elif cmd[j] == close:
                    nest -= 1
                    if close != ")" or not nest:
                        break
                j += 1
            cur.append(cmd[i:j + 1]); word.append("x"); i = j + 1; continue
        if cmd.startswith("<<", i) and not cmd.startswith("<<<", i):
            m = re.match(r"<<-?[ \t]*(['\"]?)(\w+)\1", cmd[i:])
            if m:
                pending.append(m.group(2))
                cur.append(m.group(0)); i += m.end(); continue
        if c == "\n" and pending:
            j = i + 1
            for delim in pending:
                while j < n:
                    k = cmd.find("\n", j)
                    k = n if k < 0 else k
                    line, j = cmd[j:k], k + 1
                    if line.strip() == delim:
                        break
            cur.append(cmd[i:min(j, n)].rstrip("\n"))
            pending, i = [], j
            if not depth:
                flush()  # the line after the body starts a new statement
            at_start = True
            continue
        if c in " \t":
            end_word(); cur.append(c); i += 1; continue
        sep = 2 if cmd.startswith(("&&", "||"), i) else 1 if c in ";\n|&" else 0
        if sep and c == "&" and (cmd[i - 1:i] in ("<", ">") or cmd[i + 1:i + 2] == ">"):
            sep = 0
        if sep:
            end_word()
            if depth:
                cur.append(cmd[i:i + sep])
            else:
                flush()
            at_start = True
            i += sep
            continue
        cur.append(c); word.append(c); i += 1
    flush()
    return out


def _short(text: str, width: int = 70) -> str:
    one = " ".join(text.split())
    return "`" + (one if len(one) <= width else one[:width - 3] + "...") + "`"


def _listing(stmts, limit=4):
    shown = ", ".join(_short(s) for s in stmts[:limit])
    return shown + (f" and {len(stmts) - limit} more" if len(stmts) > limit else "")


def rest_of_call(cmd: str) -> str:
    """'' when the wait is the whole call; else which statements the refusal also stopped."""
    try:
        stmts = top_statements(cmd)
        waits = [k for k, st in enumerate(stmts) if wait_seconds(st) > 0]
    except Exception:
        return ""
    if not waits or len(stmts) < 2:
        return ""
    before = [st for st in stmts[:waits[0]]]
    after = [st for k, st in enumerate(stmts) if k > waits[0] and k not in waits]
    if not before and not after:
        return ""
    parts = [" NOTHING in this call ran, not only the wait"]
    if before:
        parts.append(f"; before the wait: {_listing(before)}")
    if after:
        parts.append(f"; after it: {_listing(after)}")
    parts.append(". Split the call: run the statements before the wait in a Bash call of their "
                 "own now, wait in a separate call, then run what came after it.")
    return "".join(parts)


# ---------------------------------------------------------------------------------------
# Stopping a wait at the limit
# ---------------------------------------------------------------------------------------

#: The longest single wait that still fits under the default cap (`canopy wait`'s own).
_ONE_WAIT_S = 240
#: What the call's own Bash `timeout` leaves after the limit for the last check to finish.
_GRACE_S = 20

_STOP = ('__canopy_stop() { echo "canopy: stopped waiting at __CAP__ s; nothing after this wait ran. '
         'Not settled yet: __NEXT__" >&2; exit 3; }')
_AGAIN = "run the wait again, and what follows it once it is."
_SLEEP = ('sleep() { local w="${1%%[!0-9]*}"; case "$1" in *m) w=$((w*60));; *h) w=$((w*3600));; esac; '
          'local l=$((__canopy_end-SECONDS)); [ "${w:-0}" -le "$l" ] || { [ "$w" -gt __ONE__ ] || __canopy_stop; '
          'echo "canopy: slept $((l>0?l:0)) s, not $1: a call waits at most __CAP__ s." >&2; '
          '[ "$l" -le 0 ] || command sleep "$l"; return; }; command sleep "$@"; }')
#: `timeout 200 canopy wait …` is out of reach of a function named `canopy`, so there this one hands it over, with its 200.
_TIMEOUT = ('timeout() { [ "$2" = canopy ] || { command timeout "$@"; return; }; local __canopy_by="$1"; shift 2; canopy "$@"; }')
_CANOPY = ('__canopy_run() { if [ -n "${__canopy_by:-}" ]; then command timeout "$__canopy_by" canopy "$@"; else command canopy "$@"; fi; }; '
           'canopy() { [ "$1" = wait ] || [ "$1 $2" = "queue jump" ] || [ "$1 $2" = "queue merge" ] || { __canopy_run "$@"; return; }; '
           'local l=$((__canopy_end-SECONDS)); [ "$l" -ge 0 ] || l=0; '
           'local s=__ONE__ a= p=; case "$1 $2" in "wait plugin"|"wait time") s=0;; esac; for a in "$@"; do '
           'case "$p" in --seconds|--timeout) s=$a;; esac; '
           'case "$a" in --seconds=*|--timeout=*) s=${a#*=};; -h|--help|--wake) s=0; break;; esac; p=$a; done; '
           'case "$s" in ""|*[!0-9]*) s=__ONE__;; esac; '
           'if [ "$l" -ge "$s" ]; then __canopy_run "$@"; else __canopy_run "$@" --seconds "$l"; fi; }')


_LOOK = re.compile(r"(?:gh (?:pr (?:view|checks|list|status)|run (?:view|list))|git (?:log|status|show|diff|fetch)"
                   r"|cat|tail|head|grep|egrep|ls|wc|jq|cut|sort|uniq|tr|date|echo|true|ps|pgrep|stat|du|df)(?=\s|$)")


def _only_looks(stmt: str) -> bool:
    """A statement that reads and prints: nothing it does can come too early."""
    plain = re.sub(r"\d*>&\d|\d*>\s*/dev/null", "", stmt)
    return bool(_LOOK.match(plain)) and not re.search(r">|\$\(|`", plain)


def bounded(tool: str, tool_input: dict, permission_mode: str, env=None):
    """The same Bash call with its waiting stopped at the cap, or None when it cannot be (refuse it then)."""
    env = os.environ if env is None else env
    cap = cap_seconds(env)
    if tool != "Bash" or permission_mode != "bypassPermissions" or cap is None or cap < _ONE_WAIT_S:
        return None
    cmd = tool_input.get("command") or ""
    walk = _Walk(_tokens(cmd))
    walk.seq()
    if walk.out_of_reach or not walk.longest:
        return None
    if walk.longest > _ONE_WAIT_S:
        stmts = top_statements(cmd)
        [first, *more] = [k for k, st in enumerate(stmts) if wait_seconds(st) > 0]
        if more or not re.fullmatch(r"sleep\s+[\d.]+[smh]?", stmts[first]) \
                or not all(_only_looks(st) for st in stmts[first + 1:]):
            return None
    # `ready` holds only digits, flags and an owner/repo (or `<owner/repo>`), so it is safe inside the echo's quotes.
    ready = ready_command(cmd)
    after = (f"what followed the wait is still to do.\ncanopy: next, run this instead of the loop, with timeout: 270000: "
             f"{ready} (exit 3: not yet, run it again)." if ready else _AGAIN)
    prelude = "; ".join((f"__canopy_end=$((SECONDS+{int(cap)}))",
                         _STOP.replace("__CAP__", str(int(cap))).replace("__NEXT__", after),
                         _SLEEP.replace("__ONE__", str(_ONE_WAIT_S)).replace("__CAP__", str(int(cap))), _CANOPY.replace("__ONE__", str(_ONE_WAIT_S)),
                         *([_TIMEOUT] if "timeout" in cmd else [])))
    timeout_ms = max(_tool_timeout_s(tool_input, env), cap + _GRACE_S) * 1000
    # Only one change to a call is taken: agent-core/gating_guard.py `with_empty_input` leaves this call to this one.
    empty = "exec </dev/null; " if "<" in cmd else ""
    return {**tool_input, "command": f"{empty}{prelude}\n{cmd}", "timeout": int(timeout_ms)}


# ---------------------------------------------------------------------------------------
# Hook
# ---------------------------------------------------------------------------------------

def cap_seconds(env=None):
    env = os.environ if env is None else env
    raw = (env.get("CANOPY_SLEEP_CAP_SECONDS") or "").strip().lower()
    if not raw:
        return DEFAULT_CAP_S
    if raw in ("0", "off", "false", "no", "none"):
        return None
    try:
        return float(raw)
    except ValueError:
        return DEFAULT_CAP_S


def _tool_timeout_s(tool_input, env) -> float:
    t = tool_input.get("timeout")
    if isinstance(t, (int, float)) and t > 0:
        return t / 1000
    try:
        return float(env.get("BASH_DEFAULT_TIMEOUT_MS") or DEFAULT_TOOL_TIMEOUT_MS) / 1000
    except ValueError:
        return DEFAULT_TOOL_TIMEOUT_MS / 1000


def _one_shot(env) -> bool:
    flag = (env.get("CANOPY_ONE_SHOT_TURN") or "").strip().lower()
    if flag:
        return flag not in ("0", "false", "no", "off")
    return "CANOPY_REQUESTED_BY" in env


_API_PULL = re.compile(r"\bgh\s+api\s[^|;&\n]*?\brepos/(?P<repo>[^\s\"'/]+/[^\s\"'/]+)/pulls/(?P<n>\d+)(?=[\s\"')]|$)")
_GH_WAITED = re.compile(r"\bgh\s+(?P<kind>pr|run)\s+(?:checks|view|watch)\b(?P<args>[^|;&\n)`]*)")


_REPO_FIRST = re.compile(r"\bgh((?:\s+(?:-R[\s=]*|--repo[\s=]+)[^\s;&|]+)?)\s+(pr|run|api)\b"
                         r"((?:\s+(?:-R[\s=]*|--repo[\s=]+)[^\s;&|]+)?)[ \t]+([^\s;&|]+)")


def _repo_last(cmd: str) -> str:
    """gh takes -R anywhere; put one written before the verb after it, so every pattern here sees one spelling."""
    def swap(m):
        repo = re.sub(r"^\s*(?:-R[\s=]*|--repo[\s=]+)", " -R ", m[1] or m[3])
        return f"gh {m[2]} {m[4]}{repo}" if repo else m[0]
    return _REPO_FIRST.sub(swap, cmd)


def _literal(cmd: str, value: str) -> str:
    """`value`, or for a variable the one literal this command gives it ("" when that cannot be told)."""
    if var := re.fullmatch(r"\$\{?(\w+)\}?", value):
        given = set(re.findall(rf"(?:^|[\s;&|(]){var[1]}=[\"']?([^\s;&|)\"']*)", cmd))
        return given.pop() if len(given) == 1 else ""
    return value


def _repo_named(cmd: str, args: str) -> str:
    """The owner/repo a gh call's -R names, "" when it has none. A variable is read from the literal this
    command gives it; one that cannot be told is `<owner/repo>`, because a hint without it reads another repo."""
    flag = re.search(r"(?:^|\s)(?:-R|--repo)[\s=]+[\"']?([^\s\"']+)", args)
    if not flag:
        return ""
    value = _literal(cmd, flag[1])
    return value if re.fullmatch(r"[\w.-]+/[\w.-]+", value) else "<owner/repo>"


def ready_command(cmd: str) -> str:
    """The `canopy wait` that does what this hand-written GitHub wait is for, or "" when the call does not
    name exactly one pull request or run by number."""
    cmd, found = _repo_last(cmd), set()
    for m in _API_PULL.finditer(cmd):
        found.add(("pr", m["n"], m["repo"] if re.fullmatch(r"[\w.-]+/[\w.-]+", m["repo"]) else "<owner/repo>"))
    for m in _GH_WAITED.finditer(cmd):
        kind, args = m["kind"], m["args"]
        url = re.search(r"github\.com/([\w.-]+/[\w.-]+)/(?:pull|actions/runs)/(\d+)", args)
        number = url[2] if url else next(iter(re.findall(r"(?<![\w=/.-])\d+(?![\w/.-])", args)), "")
        if not number:  # `PR=7; gh pr view $PR`
            given = [_literal(cmd, var) for var in re.findall(r"\$\{?\w+\}?", args)]
            number = next(filter(str.isdigit, given), "")
        if not number:
            return ""
        repo = url[1] if url else _repo_named(cmd, args)
        found.add((kind, number, repo))
    if len(found) != 1:
        return ""
    [(kind, number, repo)] = found
    merged = " --merged" if kind == "pr" and re.search(r"\bMERGED\b|\bmergedAt\b|\.merged\b", cmd) else ""
    return f"canopy wait {kind} {number}{merged}{f' -R {repo}' if repo else ''}"


# ---------------------------------------------------------------------------------------
# The same short check, over and over
# ---------------------------------------------------------------------------------------

#: This many looks at one pull request or run inside the window are allowed; the next one is refused.
#: `canopy wait` makes about 9 reads in one 240 s call; a person's or agent's own looks are far fewer.
REPEAT_LIMIT = 6
REPEAT_WINDOW_S = 600
_TRANSCRIPT_TAIL = 2 * 1024 * 1024
_STATE_WORDS = re.compile(r"\b(?:state|status|conclusion|mergedAt|merged|mergeStateStatus|mergeable|statusCheckRollup"
                          r"|isInMergeQueue|mergeQueueEntry|mergeQueue|autoMergeRequest)\b")
_NUMBER = r"(?:-R\s+[^\s-]\S*\s+|-\S+\s+)*[\"']?#?(?P<n>\d+)\b"
_CHECKS = (
    ("pr", re.compile(r"\bgh\s+pr\s+checks\s+" + _NUMBER), False),
    ("pr", re.compile(r"\bgh\s+pr\s+view\s+" + _NUMBER), True),
    ("run", re.compile(r"\bgh\s+run\s+(?:view|watch)\s+" + _NUMBER + r"(?![^|;&\n]*--log)"), False),
    ("pr", re.compile(r"\bgh\s+api\s[^|;&\n]*\brepos/[^\s\"']+/pulls/(?P<n>\d+)(?=[\s\"']|$)"), False),
    ("run", re.compile(r"\bgh\s+api\s[^|;&\n]*\brepos/[^\s\"']+/actions/runs/(?P<n>\d+)(?:/jobs)?(?=[\s\"'?]|$)"), False),
    ("pr", re.compile(r"\bgh\s+api\s+graphql\b.*?\b(?:pullRequest\s*\(\s*number\s*:\s*|number=)(?P<n>\d+)", re.S), True),
)
#: What a call may also hold and still only look: reading, printing, shaping text, small shell glue.
_LOOKS_ONLY = re.compile(r"(?:gh\s+(?:pr\s+(?:view|checks|list|status)|run\s+(?:view|list|watch)|api)|sleep|echo|printf|date|jq|grep|egrep"
                         r"|head|tail|cat|tr|cut|sort|uniq|wc|sed\s+-n|awk|true|cd|python3?\s+-c)(?=\s|$)")
_GH_WRITES = re.compile(r"\bgh\s+api\b.*(?:-X|--method)(?![\s=\"']*GET)|\bmutation\b", re.S)


def _asked_repo(cmd: str, at: int) -> str:
    """The owner/repo the gh call at `at` names (`-R`, or in a `repos/…` path), "" when it names none that can be read."""
    call = re.match(r"[^|;&\n)`]*", cmd[at:])[0]
    path = re.search(r"\brepos/([\w.-]+/[\w.-]+)/", call) or re.search(r"github\.com/([\w.-]+/[\w.-]+)/(?:pull|actions)/", call)
    named = path[1] if path else _repo_named(cmd, call)
    return "" if named.startswith("<") else named.lower()


def _same(a: tuple, b: tuple) -> bool:
    """Are these two looks, (kind, number, repository or ""), at one pull request or run?"""
    return a[:2] == b[:2] and (a[2] == b[2] or not a[2] or not b[2])


def status_checks(cmd: str) -> set:
    """The pull requests and runs whose state this command reads, or empty when it does anything else too."""
    if "gh" not in cmd or _GH_WRITES.search(cmd):
        return set()
    cmd = _repo_last(cmd)
    found = {(kind, m["n"], _asked_repo(cmd, m.start())) for kind, pattern, only_state in _CHECKS for m in pattern.finditer(cmd)
             if not only_state or _STATE_WORDS.search(cmd)}
    if not found:
        return set()
    return found if all(_LOOKS_ONLY.match(st) for st in top_statements(cmd)) else set()


def _own_transcript(data: dict) -> str:
    """The transcript that holds the caller's own calls. The hook is given the session's, also for a helper agent,
    whose calls are in `<session>/subagents/agent-<agent_id>.jsonl` beside it; "" when that is not there."""
    path, helper = data.get("transcript_path") or "", str(data.get("agent_id") or "")
    if not path or not helper or os.path.basename(path) == f"agent-{helper}.jsonl":
        return path
    own = os.path.join(os.path.splitext(path)[0], "subagents", f"agent-{helper}.jsonl")
    return own if re.fullmatch(r"[\w-]+", helper) and os.path.isfile(own) else ""


def _recent_commands(path: str, since: datetime, skip_id: str) -> list:
    return [cmd for cmd, _ in _recent_calls(path, since, skip_id)]


def _recent_calls(path: str, since: datetime, skip_id: str) -> list:
    """The Bash commands this session ran after `since`, each with the folder it ran in ("" when the transcript does not
    say), oldest first, from the end of its transcript."""
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        fh.seek(max(0, fh.tell() - _TRANSCRIPT_TAIL))
        rows = fh.read().decode("utf-8", "replace").splitlines()
    out = []
    for row in rows:
        if '"tool_use"' not in row or '"Bash"' not in row:
            continue
        try:
            rec = json.loads(row)
            at = datetime.fromisoformat(rec["timestamp"].replace("Z", "+00:00"))
            if at < since:
                continue
            for part in rec["message"]["content"]:
                if part.get("type") == "tool_use" and part.get("name") == "Bash" and part.get("id") != skip_id:
                    out.append((str(part["input"].get("command") or ""), str(rec.get("cwd") or "")))
        except (ValueError, KeyError, TypeError, AttributeError):
            continue  # the first row, cut by the seek, or not a tool call
    return out


_GH_READ = re.compile(r"\bgh\s+(?:(?P<kind>pr)\s+(?P<verb>checks|view|list|status)|(?P<run>run)\s+(?:view|watch)"
                      r"|(?P<api>api))\b(?P<args>[^|;&\n)`]*)")
_PULLS = re.compile(r"\brepos/\S+?/pulls(?:/(?P<n>[^\s/?]+)(?:/merge)?)?(?:\?\S*)?(?=\s|$)")
_API_WRITES = re.compile(r"\s(?:-X|--method)(?![\s=]*GET\b)")
#: The `--json` fields a wait for the merge or the checks reads. Reviews and comments are another wait.
_MERGE_FIELDS = re.compile(rf"{_STATE_WORDS.pattern}|\b(?:closed|closedAt|mergeCommit)\b")
_OPERAND = re.compile(r"(?<!\S)(?:#?\d+|https?://\S+|\S*\$\S+)(?!\S)")
#: What a command can directly follow.
_BEFORE_COMMAND = (_SEPARATORS | _TRANSPARENT | {"(", "{", "do", "while", "until"}) - {"in"}
#: A shorter sleep before one look lets GitHub catch up; it is not a wait.
_WAIT_FROM_S = 30


def _looks(text: str, cmd: str) -> list:
    """Each read of a pull request's or run's state in `text`: (kind, number, repository), and the words that choose it."""
    out = []
    for m in _GH_READ.finditer(text):
        args = m["args"]
        if m["api"]:
            if re.match(r"\s+graphql\b", args):
                query = text[m.start():].split(" ; ")[0]
                if re.search(r"\bpullRequests?\b", query) and _STATE_WORDS.search(query) and "mutation" not in query:
                    number = re.search(r"\bnumber\s*[:=]\s*(\d+)", query)
                    out.append((("pr", number[1] if number else "", ""), query))
            elif (path := _PULLS.search(args)) and not _API_WRITES.search(args):
                out.append((("pr", _literal(cmd, path["n"] or "list") or path["n"], _asked_repo(text, m.start())), path[0]))
            continue
        fields = re.search(r"\s--json[\s=]+(\S+)", args)
        if m["run"] and "--log" in args or m["verb"] == "view" and fields and not _MERGE_FIELDS.search(fields[1]):
            continue
        repo = " ".join(re.findall(r"(?:-R|--repo)[\s=]+\S+", args))
        rest = re.sub(r"\s(?:-R|--repo|--json|-q|--jq|-t|--template)[\s=]+\S+", " ", args)
        named = _OPERAND.search(rest) if m["verb"] not in ("list", "status") else None
        which = named[0] if named else ""
        number = re.search(r"/pull/(\d+)", which)
        number = number[1] if number else _literal(cmd, which.lstrip("#")) or which
        out.append(((m["kind"] or "run", number or (m["verb"] if m["verb"] in ("list", "status") else ""),
                     _asked_repo(f"{cmd}\n{m[0]}", len(cmd) + 1)), f"{which} {repo}"))
    return out


def _loops(toks: list) -> list:
    """The tokens of every loop, `for` to `done`, the inner ones first."""
    out, open_at = [], []
    for i, tok in enumerate(toks):
        if i and toks[i - 1] not in _BEFORE_COMMAND:
            continue
        if tok in ("for", "while", "until"):
            open_at.append(i)
        elif tok == "done" and open_at:
            out.append(toks[open_at.pop():i])
    return out


def _sleeps_in(toks: list) -> bool:
    return any(tok in ("sleep", "gsleep") and before in _BEFORE_COMMAND for before, tok in zip(toks, toks[1:]))


def _code(tok: str) -> str:
    """A token as text to search for commands: of a quoted string only what `$(…)` runs in it is one."""
    if not re.search(r"\s", tok):
        return tok
    at = re.search(r"\$\(|`", tok)
    at = at.start() if at else len(tok)
    return re.sub(r"\bgh\s", "gh_", tok[:at]) + tok[at:]


def _repeated_looks(loop: list, cmd: str) -> set:
    """What this loop looks at again each time round. A look its own variable chooses (`for n in 1 2 3; do gh pr
    view $n`) is one look at each."""
    text = " ".join(map(_code, loop))
    head = re.match(r"for (\w+)\b|for \( \( (\w+)|(?:while|until) (?:\w+=\S* )*read((?: -?\w+)+)", text)
    names = set(re.findall(r"(?<![-\w])[A-Za-z_]\w*", " ".join(filter(None, head.groups())))) if head else set()
    if loop[0] == "for":  # its word list is read once
        text = text.partition(" do ")[2]

    def chosen(words):
        return any(re.search(rf"\$\{{?{n}\b|\[{n}\]", words) for n in names)

    for name, value in re.findall(r"(?<!\S)(\w+)=([^;]*)", text):
        if chosen(value):
            names.add(name)
    if any(map(chosen, re.findall(r"\bcd [^;&]*|\bGH_REPO=\S*", text))):
        return set()
    return {which for which, words in _looks(text, cmd) if not chosen(words)}


_RUNS_A_FILE = re.compile(r"(?:^|[;&|(\n]|\buv run)\s*(?:(?P<by>(?:\S*/)?(?:bash|sh|zsh|python3?))\s+(?:-[a-zA-Z]*\s+)*(?P<file>[^\s;&|()<>'\"$-][^\s;&|()<>'\"$]*)"
                          r"|(?P<path>[\w.~-]*/[^\s;&|()<>'\"$]*))")
_PYTHON_TEXT = re.compile(r"\bpython[\d.]*\s+(?:-c\s+(?:\"(?P<a>(?:[^\"\\]|\\.)*)\"|'(?P<b>[^']*)')|(?:-\s*)?<<-?\s*(['\"]?)(?P<end>\w+)\3[^\n]*\n(?P<c>.*?)\n\s*(?P=end)\b)", re.S)


def _python_poll(code: str) -> set:
    """What a Python program looks at again each time round a loop that sleeps."""
    if "sleep" not in code or not re.search(r"\bgh\b", code):
        return set()
    import ast
    seen = set()
    for loop in ast.walk(ast.parse(code)):
        if not isinstance(loop, (ast.While, ast.For)):
            continue
        calls = [n.func for n in ast.walk(loop) if isinstance(n, ast.Call)]
        if not any(getattr(f, "attr", getattr(f, "id", "")) == "sleep" for f in calls):
            continue
        body = " ; ".join(ast.get_source_segment(code, st) or "" for st in loop.body)
        text = re.sub(r"[\"'\[\],()\s]+", " ", body)
        names = {n.id for n in ast.walk(loop.target) if isinstance(n, ast.Name)} if isinstance(loop, ast.For) else set()
        text = re.sub(rf"\b({'|'.join(names)})\b", r"$\1", text) if names else text
        seen |= {which for which, words in _looks(text, text) if not names & set(re.findall(r"\w+", f"{which[1]} {words}"))}
    return seen


def _given_args(text: str, args: list) -> str:
    """A script's text with the arguments it is given filled in: `$1`, `${1:?usage}`, `$@`."""
    text = re.sub(r"\$(?:([1-9])|\{([1-9])(?::?[-?][^}\n]*)?\})",
                  lambda m: args[int(m[1] or m[2]) - 1] if int(m[1] or m[2]) <= len(args) else m[0], text)
    return re.sub(r"\"?\$[@*]\"?", lambda m: " ".join(args) or m[0], text)


def _kept_poll(cmd: str, cwd: str):
    """`hand_poll` for a loop this command does not show: in a script file it runs, or in Python."""
    for m in _PYTHON_TEXT.finditer(cmd):
        if seen := _python_poll(re.sub(r'\\(["$`\\])', r"\1", m["a"]) if m["a"] else m["b"] or m["c"] or ""):
            return True, seen
    for m in _RUNS_A_FILE.finditer(_HEREDOC.sub(" ", cmd)):
        path = os.path.join(cwd or "", os.path.expanduser(m["file"] or m["path"]))
        if not os.path.isabs(path) or not os.path.isfile(path) or os.path.getsize(path) > 200_000:
            continue
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
        args = re.match(r"[^;&|()<>\n]*", cmd[at:])[0].split() if (at := cmd.find(m[0].strip()) + len(m[0].strip())) else []
        if "python" in (m["by"] or text.split("\n", 1)[0]):
            seen = _python_poll(text)
            found = (True, seen) if seen else None
        else:
            found = hand_poll(_given_args(text, args))
        if found:                                      # what it takes from its arguments is one thing for each of them
            name = " ".join([os.path.basename(path), *args])
            return found[0], {(kind, number if number.isdigit() or number in ("list", "status") else f"{number} of {name}", repo) for kind, number, repo in found[1]}
    return None


def hand_poll(cmd: str, cwd=None):
    """None, or (is it a loop, what it looks at) for a wait on a pull request or run written by hand: a loop that
    sleeps between looks, or a long sleep with a look and nothing else. With `cwd`, the folder the call runs in, a
    loop in a script it runs or in Python is one too."""
    if cwd is not None:
        try:
            return hand_poll(cmd) or _kept_poll(cmd, cwd)
        except Exception:  # noqa: BLE001 — unparseable or unreadable: fail open
            return None
    if not re.search(r"\bgh\s", cmd) or "sleep" not in cmd or re.search(r"\bcanopy\s+wait\b", cmd):
        return None
    try:
        # `_tokens` puts the call on one line, where a comment would hide all that follows it.
        cmd = _repo_last(re.sub(r"(?m)(^|[ \t;])#(?!\d).*$", r"\1", _HEREDOC.sub(" ", cmd)))
        toks = _tokens(cmd)
        for i, tok in enumerate(toks[2:], 2):
            if toks[i - 1] in ("-c", "-lc") and os.path.basename(toks[i - 2]) in _SHELLS and (inner := hand_poll(tok)):
                return inner
        seen = set()
        for loop in _loops(toks):
            if _sleeps_in(loop):
                seen |= _repeated_looks(loop, cmd)
        if seen:
            return True, seen
        stmts = [re.sub(r"^\w+=[\"']?(?:\$\(\s*|`|\S*$)", "", st) or "true" for st in top_statements(cmd)]
        if all(map(_LOOKS_ONLY.match, stmts)) and wait_seconds(cmd) >= _WAIT_FROM_S:
            seen = {which for which, _ in _looks(" ".join(map(_code, toks)), cmd)}
        return (False, seen) if seen else None
    except Exception:  # noqa: BLE001 — unparseable: fail open
        return None


def _waited_for(cmd: str, poll: tuple) -> set:
    """The pull requests and runs a hand-made poll waits for, each (kind, number, repository). A number that cannot be told
    is known by the command that asks, so only the same command asks for it again. A list of them is none: asking for one
    again is a retry, or other work."""
    out = set()
    for kind, number, repo in poll[1]:
        if number in ("list", "status"):
            continue
        var = re.fullmatch(r"\$\{?(\w+)\}?", number)
        listed = var and re.search(rf"\bfor\s+{var[1]}\s+in\s+((?:[\"']?\d+[\"']?\s*)+)(?:;|\n|\bdo\b)", cmd)
        for n in re.findall(r"\d+", listed[1]) if listed else [number]:
            out.add((kind, n if n.isdigit() or " of " in n else f"{n} of {' '.join(cmd.split())}", repo))
    return out


def _polled_again(cmd: str, poll: tuple, earlier: list, cwd: str = "") -> str:
    """The refusal for a second round of a hand-made poll with no `canopy wait` since the first, or "": one that waits
    for a pull request or run the first waited for too."""
    wanted = _waited_for(cmd, poll)
    if not wanted:
        return ""
    for past in reversed(earlier):
        if re.search(r"\bcanopy\s+wait\b", past):
            return ""
        if (before := hand_poll(past, cwd)) and any(_same(a, b) for a in _waited_for(past, before) for b in wanted):
            break
    else:
        return ""
    ready = ready_command(cmd) or "canopy wait pr <n> --merged -R <owner/repo>"
    return (f"canopy: a second round of a hand-made wait on GitHub. It prints a state and nothing else: a pull request "
            f"nobody queued says OPEN exactly like one about to merge, so the rounds can go on for nothing. Run this instead, "
            f"with `timeout: 270000`: `{ready}` (for several, one after the other). It says when nothing will merge it, when a "
            "check failed and when it is settled (exit 3: not yet, run it again).")


def repeated_check(data: dict, now=None):
    """None, or the refusal for one more short look at a pull request or run this session keeps looking at."""
    tool_input = data.get("tool_input") or {}
    cmd = tool_input.get("command") or ""
    path = _own_transcript(data)
    if data.get("tool_name") != "Bash" or not path or cap_seconds() is None:
        return None
    cwd = data.get("cwd") or ""
    looked, by_hand = status_checks(cmd), hand_poll(cmd, cwd)
    if not looked and not by_hand:
        return None
    now = now or datetime.now(timezone.utc)
    earlier = _recent_commands(path, now - timedelta(seconds=REPEAT_WINDOW_S), str(data.get("tool_use_id") or ""))
    if by_hand and (again := _polled_again(cmd, by_hand, earlier, cwd)):
        return again
    if not looked:
        return None
    counts = dict.fromkeys(looked, 0)
    for past in earlier:
        if re.search(r"\bcanopy\s+wait\b", past):
            counts = dict.fromkeys(looked, 0)
            continue
        before = status_checks(past)
        for target in looked:
            counts[target] += any(_same(target, one) for one in before)
    (kind, number, _), seen = max(counts.items(), key=lambda kv: kv[1])
    if seen < REPEAT_LIMIT:
        return None
    ready = ready_command(cmd) or f"canopy wait {kind} {number}"
    what = "pull request #" if kind == "pr" else "run "
    return (f"canopy: this session has read the state of {what}{number} {seen} times in the last "
            f"{REPEAT_WINDOW_S // 60} minutes. Run this instead, with `timeout: 270000`: `{ready}`"
            f"{' (add `--merged` to wait for the merge)' if kind == 'pr' and '--merged' not in ready else ''}. "
            "It waits up to 240 s in one call and says when it is settled (exit 3: not yet, run it again). Checking "
            "more often makes nobody's queue faster, and every session on this GitHub account shares one hourly limit.")


#: Sleeps are added up over this long, those of at least this many seconds each.
ROW_WINDOW_S = 600
ROW_FROM_S = 45
_IDLE = re.compile(r"(?:do\s+)?(?:(?:sleep|date|echo|true|:)(?=\s|$)[^&|$`<>]*|for\s.*|done)", re.S)
#: Reading how another conversation, turn or learning run is doing.
_SESSION_POLL = re.compile(r"\bcanopy\s+(?:sessions|agent\s+(?:turns|turn-status))\b|/api/(?:harness/turns|canopy-sessions)/|/brain/(?:state/)?runs\b")
_LOOK_TOO = re.compile(r"(?:cd|test|sed -n)\s|\[\s|\w+=[^\s$`]*$|canopy\s+(?:api|sessions\s+(?:children|show)|agent\s+(?:turns|turn-status|tasks?))\b"
                       r"|canopy\b.*\s(?:--help|-h)\b")


def row_sleep(tool_input: dict, env, helper: bool = False) -> float:
    """The seconds a Bash call may just wait, 0 when under `ROW_FROM_S` or when it does anything but wait and look. A loop that
    looks at something is a fair wait, except one for another conversation or a learning run (a `helper` cannot end the turn, so there it is fair too). `canopy wait` says by itself what to do next."""
    cmd = str(tool_input.get("command") or "")
    if tool_input.get("run_in_background") or not re.search(r"sleep|select\(", cmd):
        return 0.0
    cmd = re.sub(r"\bcanopy\s+(?:wait|queue)\b(?!.*(?:--help|\s-h)\b)", "date", cmd)
    stmts, slept = top_statements(_HEREDOC.sub(" ", cmd)), 0.0
    for k, stmt in enumerate(stmts):
        try:
            took = wait_seconds(re.sub(r"\bcanopy\s+(?:wait|queue)\b", "date", stmt))
        except ValueError:
            return 0.0      # a quote that is never closed
        if not took:
            if not (_only_looks(stmt) or _LOOK_TOO.match(stmt)):
                return 0.0
        elif re.match(r"(?:for|while|until)\s|(?:\S*timeout\s.*)?(?:ba|z|da)?sh\s+-c\s", stmt):
            bare = stmt.startswith("for") and all(_IDLE.fullmatch(part.strip()) for part in re.split(r";|&&|\n", stmt) if part.strip())
            if not (bare or not helper and _SESSION_POLL.search(stmt)):
                return 0.0
            slept += took
        elif re.match(r"if\s|case\s", stmt) or k and re.search(r"\|\|\s*" + re.escape(stmt), cmd):
            return 0.0      # only when something did not hold
        else:
            slept += took
    slept = min(slept, wait_seconds(cmd), _tool_timeout_s(tool_input, env))   # all of it: a job nobody waits for is free
    return slept if slept >= ROW_FROM_S else 0.0


def _slept_before(path: str, since: datetime, own_id: str, env, helper: bool = False) -> float:
    """The seconds this session's calls just waited from `since` up to its call `own_id`: no longer than each really took, so
    a refused one is none."""
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        fh.seek(max(0, fh.tell() - _TRANSCRIPT_TAIL))
        rows = fh.read().decode("utf-8", "replace").splitlines()
    slept: dict = {}
    begun: dict = {}
    looks: set = set()
    for row in rows:
        if '"tool_use"' not in row and '"tool_result"' not in row:
            continue
        try:
            rec = json.loads(row)
            at = datetime.fromisoformat(rec["timestamp"].replace("Z", "+00:00"))
            if at < since:
                continue
            for part in rec["message"]["content"]:
                if part.get("type") == "tool_result" and part.get("tool_use_id") in slept:
                    name = part["tool_use_id"]
                    took = (at - begun[name]).total_seconds()
                    # a look at another conversation that ended before its time saw what it waited for
                    over = name in looks and took < min(slept[name], _ONE_WAIT_S) - 2
                    slept[name] = 0.0 if over or took < ROW_FROM_S else min(slept[name], took)
                elif part.get("type") == "tool_use" and part.get("name") == "Bash":
                    if part.get("id") == own_id:
                        return sum(slept.values())
                    slept[part["id"]], begun[part["id"]] = row_sleep(part["input"], env, helper), at
                    if re.search(r"\b(?:for|while|until)\b", part["input"]["command"]) and _SESSION_POLL.search(part["input"]["command"]):
                        looks.add(part["id"])
        except (ValueError, KeyError, TypeError, AttributeError):
            continue  # the first row, cut by the seek, or not a tool call
    return sum(slept.values())


def slept_again(data: dict, env=None, now=None):
    """None, or the refusal of the sleep that takes a row of them past the limit one call has. Only in a runner's turn: there
    the turn can end and canopy starts the conversation again."""
    env = os.environ if env is None else env
    tool_input, cap = data.get("tool_input") or {}, cap_seconds(env)
    cmd = tool_input.get("command") or ""
    if data.get("tool_name") != "Bash" or cap is None or not _one_shot(env):
        return None
    helper = bool(data.get("agent_id"))
    mine = min(row_sleep(tool_input, env, helper), cap)     # one over the cap is stopped there (`bounded`)
    path = _own_transcript(data) if mine else ""
    if not path or not os.path.isfile(path):
        return None
    now = now or datetime.now(timezone.utc)
    before = _slept_before(path, now - timedelta(seconds=ROW_WINDOW_S), str(data.get("tool_use_id") or ""), env, helper)
    if not before or before + mine <= cap:
        return None
    ready = ready_command(cmd)
    loop = "`for i in $(seq 1 8); do <check> && break; sleep 30; done` with `timeout: 270000`, which ends when the check passes"
    if helper:
        then = f"Wait in one call that looks: {loop}."
    elif ready:
        then = f"Run this instead, with `timeout: 270000`: `{ready}` (exit 3: not yet, run it again)."
    else:
        then = ("For a learning run, a timed job or another conversation: `canopy wait time <minutes>` (from 5), then end the turn; "
                "canopy starts this conversation again. Work you dispatched with --managed reports back by itself: just end the turn. "
                f"Nearly there? One call that looks: {loop}.")
    return (f"canopy: this turn already slept {int(before)} s in the last {ROW_WINDOW_S // 60} minutes, and this call would add "
            f"{int(mine)}. Several in a row are one long wait that holds the machine. {then}"
            + rest_of_call(cmd))


#: A session was stopped for a search like this one in the last hour: it was told, and it goes through.
SLOW_SEARCH_WINDOW_S = 3600


def slow_search(data: dict):
    """The one stop for a search that is bound to take minutes, or None. slow_search_guard.py says which; it is loaded
    only for a command that names one."""
    tool_input = data.get("tool_input") or {}
    cmd = tool_input.get("command") or ""
    if data.get("tool_name") != "Bash" or tool_input.get("run_in_background") or not (
            "filter-log-events" in cmd or re.search(r"\blogs\s+tail\b", cmd) or re.search(r"\blog\b", cmd) and re.search(r"\s[\"']?-[SG]", cmd)):
        return None
    path = _own_transcript(data)
    if not path or not os.path.isfile(path):
        return None  # it could not be told apart from the second time
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    import slow_search_guard
    since = datetime.now(timezone.utc) - timedelta(seconds=SLOW_SEARCH_WINDOW_S)
    return slow_search_guard.refusal(
        cmd, data.get("cwd") or "", lambda: _recent_calls(path, since, str(data.get("tool_use_id") or "")))


def decide(tool: str, tool_input: dict, env=None):
    """None to allow, else the refusal text (naming the rest of the call it also stopped)."""
    reason = _decide(tool, tool_input, env)
    if reason and tool == "Bash":
        cmd = tool_input.get("command") or ""
        ready = ready_command(cmd)
        if ready:
            reason = f"canopy: run this instead, with `timeout: 270000`: `{ready}` (exit 3: not yet, run it again).\n{reason}"
        reason += rest_of_call(cmd)
    return reason


def _decide(tool: str, tool_input: dict, env=None):
    env = os.environ if env is None else env
    if tool not in SHELL_TOOLS or not isinstance(tool_input, dict):
        return None
    cap = cap_seconds(env)
    if cap is None:
        return None
    bg = tool_input.get("run_in_background")
    if bg is True or (isinstance(bg, str) and bg.strip().lower() in ("true", "1", "yes")):
        return None
    cmd = tool_input.get("command") or ""
    try:
        slept = _powershell_seconds(cmd) if tool == "PowerShell" else wait_seconds(cmd)
    except Exception:
        return None  # unparseable (e.g. an unterminated quote): fail open
    if slept <= 0:
        return None
    tool_timeout = _tool_timeout_s(tool_input, env)
    effective = min(slept, tool_timeout)
    shown = "an unbounded loop" if slept == INF else f"~{int(slept)} s"
    if _one_shot(env):
        if slept <= cap and slept <= tool_timeout:
            return None
        if slept <= cap:
            # Within the cap, but longer than the call's own timeout: Claude Code would move it
            # to the background at the timeout — in a one-shot turn, a result nobody receives.
            return (f"canopy: blocked a foreground wait of {shown} under a Bash timeout of "
                    f"{int(tool_timeout)} s. When a command outlives its timeout Claude Code moves "
                    f"it to the background, and in this one-shot runner turn a background result "
                    f"is never delivered. Set the call's `timeout` to cover the wait (at most "
                    f"{int(cap) * 1000}). The sanctioned wait here is {ONE_SHOT_POLL}.")
        return (f"canopy: blocked a foreground wait of {shown} (over {int(cap)} s). The prompt "
                f"cache expires after 5 minutes idle, and in this one-shot runner turn a call "
                f"that outlives its Bash timeout is moved to the background, where its result is "
                f"lost. The sanctioned wait here is {ONE_SHOT_POLL}.")
    if effective <= cap:
        return None
    fix = ("for a PR or a workflow run, `canopy wait pr <n>` (or `--merged`) or `canopy wait run "
           "<id>`, which waits at most 240 s and says whether it is settled; for other work, "
           "run the work itself with run_in_background: true and wait for its completion "
           "notification (no sleep at all); or, if you must poll, poll in "
           f"steps of at most {int(cap)} s per Bash call")
    return (f"canopy: blocked a foreground wait of {shown} (counted to {int(effective)} s "
            f"against the Bash timeout). The prompt cache expires after 5 minutes idle, so a "
            f"wait over {int(cap)} s wakes into a cold cache and re-writes the whole context "
            f"on the next call — slower and wasteful, and agents were doing it 7-9 times per "
            f"wait. Instead, {fix}.")


def main() -> int:
    try:
        data = json.load(sys.stdin)
        tool, tool_input = data.get("tool_name", ""), data.get("tool_input") or {}
        reason = decide(tool, tool_input)
        changed = bounded(tool, tool_input, data.get("permission_mode", "")) if reason else None
    except Exception:
        return 0  # fail open
    if changed or not reason:  # a wait cut at the limit is a round like any other
        try:
            again = repeated_check(data)
        except Exception:
            again = None  # fail open
        reason, changed = again or reason, None if again else changed
    if not reason or changed:   # a wait cut at the limit is one of the row too
        try:
            again = slept_again(data)
        except Exception:
            again = None  # fail open
        reason, changed = again or reason, None if again else changed
    if not reason:
        try:
            reason = slow_search(data)
        except Exception:
            reason = None  # fail open
    if changed:
        # No permissionDecision: every permission rule still judges the command.
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "updatedInput": changed}}))
        return 0
    if reason:
        print(reason, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
