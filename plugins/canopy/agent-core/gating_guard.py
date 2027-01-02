#!/usr/bin/env python3
"""The fleet's reads-free / writes-gated PreToolUse guard — ONE implementation, all agents.

Each agent's `hooks/gating_guard.py` is a thin loader that execs this file out of the
INSTALLED canopy plugin. Nothing here is agent-specific: the agent's slug and display name
are read from its own repo config at call time, so this file is byte-identical for everyone
and a fix reaches the fleet through `/canopy:update` like the rails already do.

## Why the engine lives here

The rails are centralized (`agent-core/gating-baseline.json`, shipped with the plugin) and so
is the ENGINE that reads them. A copy of the engine in every agent repo would fork the code
while the config stays shared, with three predictable symptoms:

  1. A one-line engine fix would need N pull requests, one per agent.
  2. The copies would drift: an agent on an old copy lacks `tool_pattern` and the MCP
     `_subject` fallback, so the Drive-filing rails silently do nothing for it.
  3. Improvements would flow the wrong way: a feature built at one agent (like `per_statement`,
     below) would stay there instead of reaching the fleet.

What legitimately stays per-agent is CONFIG and CONTENT — `config/gating.json` (that agent's
own rails + its `channels` mounts), identity, persona, domain skills. Not the engine.

## The contract

Reads `<repo>/config/gating.json` and enforces, at the tool-call boundary:

  - `deny`    -> exit 2 (a hard block of the matching call — a rail against honest mistakes, not a security boundary: a regex over the command text can be worded around), with a message naming the RIGHT
                 path. Rails, not gates: a block that doesn't say what to do instead just
                 stalls the turn.
  - `approve` -> escalate to a human via a PreToolUse `permissionDecision` of "ask".
  - anything else -> allow. Reads run free.

A rule is `{"tool": ..., "tool_pattern": ..., "pattern": ..., "per_statement": ..., "message": ...}`:

  tool           exact tool-name match — EXCEPT `"Bash"`, which means "any shell tool" (see
                 SHELL_TOOLS). A rail written against a command line applies to every shell
                 the harness offers unless it opts out with `bash_only`.
  bash_only      restrict a `"tool": "Bash"` rule to the Bash tool alone. For rails about the
                 SHELL rather than the command — e.g. zsh EQUALS expansion, which PowerShell
                 does not have.
  tool_pattern   regex over the tool NAME. Needed because MCP tool names carry their plugin
                 mount — the same gdrive creator is `mcp__plugin_chrome-sales_gdrive__…` for
                 one agent and `mcp__plugin_ace_ace-gdrive__…` for another.
  pattern        regex over the SUBJECT (see `_subject`). Omit to match every call of the tool.
  per_statement  test each shell statement separately instead of the whole command (see below).
  requires_path  repo-relative path that must EXIST for the rule to apply. Lets a fleet-baseline
                 rail be conditional on what the agent actually ships, so one rail can serve
                 every agent without blocking the ones the rail makes no sense for — e.g. the
                 review-wrapper rail applies only where `skills/agent-turn-review/SKILL.md` is
                 present. The alternative is a per-agent copy of the rail, which is the drift
                 this file's whole history is about.
  zsh_only       apply only when Claude Code's Bash tool runs zsh here (`bash_tool_is_zsh`: the
                 same choice Claude Code makes from $CLAUDE_CODE_SHELL / $SHELL — zsh on a Mac).
                 For rails about zsh behaviour that is harmless under bash (NOMATCH), so a Linux
                 runner is not refused a command that works there.
  command_position  test the pattern (anchored, `re.match`) at the COMMAND WORD of each simple
                 command (`_command_lines`): wrappers like sudo/env/exec/time and VAR=value
                 prefixes dropped, quotes removed, heredoc bodies skipped, `$(…)`, `find -exec` and
                 text a shell is handed (`bash -c '…'`, `echo '…' | bash`) read as commands.
                 For rails about RUNNING a command, so naming it — a grep regex, a commit message,
                 an echo, a heredoc line, `cat` of the script — never fires. Implies per_statement.
  count_passes   with command_position: a command whose pipe can only print a count, or nothing
                 (`… | grep x | wc -l`, `… | grep -q x`), is not tested (`_only_counted`).
  unquoted       match the shell subject with its quoted strings ('…', "…") blanked out first, so
                 a rail about a COMMAND does not fire on a commit message or echo that only
                 mentions it (and a `;` inside quotes does not split a statement).
  inert_text     for a whole-string rail that has to see a whole pipe: match with the separators
                 inside TEXT (quoted strings, comments, heredoc bodies) blanked out, so a `|` or
                 newline there does not look like the start of a command (`_blank_inert`). Text
                 a shell will run (`bash -c '…'`, `… | bash`, `bash <<EOF`, `$(…)`) stays live.
                 Quoted words stay readable, unlike `unquoted`. Bash only.
  written_text   for a whole-string rail about a path or a command: in a call that only reads and
                 writes text (`_text_call`), match with the heredoc text it writes to a file or
                 prints blanked out, so a doc that mentions what the rail names can be written.
                 The command lines themselves stay live. In any other call, and for a python
                 program, nothing is blanked. Bash only.
  search_text    with written_text: the quoted pattern of a `grep`, `rg` or `git grep` in such a call is
                 blanked out too (`_without_search_patterns`); the files it searches stay live. Bash only.
  envelope_reader  for the caller-envelope rail only: it does not apply to a call that names the caller
                 folder solely as the `--caller` of an agent's own `bin/<agent>-<name>`, and writes only
                 data files named in full (`_only_names_the_envelope`). Bash only.
  text_call      stronger: the rail does not apply at all to such a call. Only for a rail about what
                 a command SETS or RUNS, which text written or searched for cannot do. Bash only.
  agent_only     skip this `always` rail in a session that belongs to no agent. For rails that
                 translate an AGENT's own rails (e.g. PowerShell HTTP writes -> the agent's curl
                 rails): a human's session has no such rails, so the translation only blocks.
  shared_runner_only  apply only in a turn on a shared (cloud) runner, never on a person's own
                 machine (`on_shared_runner`). For rails about what may happen on a box other
                 people's work also runs on, which a person's own laptop is not.

## A script is read too

A call that runs a shell script (`bash x.sh`, `./x.sh`, `source x.sh`, `cat x.sh | bash`), one it writes itself
included, is judged by the script's text as well, by the same rules, unless its repository holds it exactly as committed,
by a commit a remote has, or this plugin ships it (`script_refusal`). Else a refused command only has to be written to a file first.
A Python file it runs is judged by the literal commands it hands to `os` or `subprocess` and the literal paths it opens
(`_python_calls`), never by the words in it; so is a program typed into the call (`python3 -c`, a heredoc, `perl -e`), and
a test file `pytest` is given, for deletes only. On a shared runner a Python or Node program, in a file or typed, is
also read for the saved brain_read answers it opens, a wildcard or a listed folder included (`_program_reads_answer`). The Monitor tool's `command` is a Bash command.

## Rails that are code

Some rails need what a call RUNS, or facts from the machine, which no pattern over its text holds. Next to each other in
this file: a recursive delete of the root, a home or a system folder outside a container (`delete_refusal`, everybody's);
a value of the agent's env file written to another file (`env_to_disk_refusal`) and lines of a server's settings file
printed (`settings_lines_refusal`), both an agent's only. Text that only mentions one passes, and so does a delete a program
holds as data: it counts when it reaches a shell or an agent (`_python_hands_on`). Taking away what marks an agent's session
is refused for a command that then signs in as a person (`unmarked_refusal`), not for a test suite.

## Whose rails: the SESSION's agent

Every agent plugin is installed at user scope, so a gating hook an agent plugin registers
fires in EVERY session on the machine — one agent's body-file rail would block a
`gh pr create` in another agent's session. So canopy registers ONE PreToolUse hook (this file,
run with `--session`) and that hook works out whose session it is:

  1. `$CANOPY_AGENT_SLUG`, then `$CANOPY_AGENT` — a runner turn, or an agent repo's own
     .claude/settings.json `env`. The env wins over the directory because a turn may work in
     another repo's checkout and is still that agent's turn.
  2. else the agent repo at or above `$CLAUDE_PROJECT_DIR` (else the payload's `cwd`): the
     first directory carrying `config/gating.json` or `config/agent.json`.
  3. else nobody — a human's own session.

It then applies the fleet baseline plus THAT agent's `deny` list, read from that agent's
repo (or, when the slug is known but the repo isn't under the session — a turn working in a
sibling repo — from the agent's installed plugin in ~/.claude/plugins/cache). With nobody,
only the channel-independent `always` baseline rails apply, minus those marked `agent_only`:
channel rails name an agent's own send path, which a human's session doesn't have.

The per-agent LOADERS (`hooks/gating_guard.py` in each agent repo) still run this file
without `--session`, during the migration away from them. They now enforce only when the
session's agent IS their agent and exit 0 otherwise — so a sibling's rails never fire in
your session, whether or not that sibling has dropped its hook yet.

An agent's own rail on Claude Code's session files (`~/.claude/projects`) never covers the running
session's own `tool-results/` folder or its project's `memory/` folder, except in a learning run
(`own_files_only`). Its own rail on removing worktrees never covers one in a folder this session made with
`mktemp -d` (`own_scratch_worktree`); one named `../wt` is written into the call in full first (`removal_in_full`).

STDLIB ONLY by design: a PreToolUse hook runs under whatever python3 is on PATH, which may not
have PyYAML. That is why the gating config is JSON, not YAML. For the same reason the baseline
rails are DATA read from the plugin directory (`load_baseline`), not an import of canopy (it
lives in its own tool venv, unreachable from this interpreter) and not a `canopy` subprocess
(its startup cost would be paid on every Bash/Edit/Write call). Do not replace either.
"""
import collections
import contextlib
import fnmatch
import functools
import glob
import itertools
import json
import os
import re
import shlex
import sys
import time

# Statement separators in a Bash command line, found only OUTSIDE quotes, `$(…)`, backticks and
# heredoc bodies: a `;` or `|` inside a commit message, a grep regex or a heredoc is text, not a
# statement break. Splitting at it made a quoted mention (`git commit -m "x; ssh-keygen -t …"`,
# `grep -E 'a|ssh-keygen'`) look like a statement that STARTS with the command, so a rail
# anchored at the statement start fired on prose. Every piece is still raw text (quotes kept),
# and a statement is never smaller than a real one, so a violation inside one still matches it.
_HEREDOC_HEAD = re.compile(r"<<(?!<)(?:\\\n)*(-?)(?:[ \t]|\\\n)*"
                           r"((?:\$?'[^']*'|\$?\"(?:[^\"\\]|\\.)*\"|\\.|[^ \t\n'\"\\;&|<>()])+)", re.S)
_Heredoc = collections.namedtuple("_Heredoc", "dash word quoted end")
_SHELL_NAMES = ("bash", "sh", "zsh", "dash", "ksh")
_ANSI_STRING = re.compile(r"(?:[^'\\]|\\.)*", re.S)
# Text in which no character means anything to the shell, so a reader can take it in one step.
_PLAIN_TEXT = re.compile(r"[\w./:=,@%+~^*?\[\]!-]+")


def _heredoc_head(text, i):
    """The heredoc that `<<` at `text[i]` opens: (its dash, its end word, whether that was quoted, the index after it), or
    None. The word is any shell word, and quoting a part of it (`E'O'F`, `\\EOF`) quotes the text. None for a shift in
    `((…))`, and for a word with a substitution in it: what ends that one is not guessed at."""
    m = _HEREDOC_HEAD.match(text, i)
    if not m or re.search(r"`|\$\{", m.group(2)) or text[m.end() - 1:m.end() + 1] == "$(":
        return None
    opened = text.rfind("((", text.rfind("\n", 0, i) + 1, i)
    if opened >= 0 and not re.search(r"['\"\\]", text[opened:i] + m.group(2)) \
            and re.match(r"[^\n'\"]*?\)\)", text[m.end():m.end() + 400]):
        depth = 0
        for bracket in re.findall(r"[()]", text[opened + 2:i]):
            depth += 1 if bracket == "(" else -1
            if depth < 0:
                break
        else:
            return None
    raw = m.group(2).replace("\\\n", "")

    def plain(q):
        if q[1] is not None:
            return _unescaped(q[1])
        if q[2] is not None:
            return q[2]
        return q[4] if q[3] is None else re.sub(r'\\([$`"\\])', r"\1", q[3])
    word = re.sub(r"\$'([^']*)'|'([^']*)'|\$?\"((?:[^\"\\]|\\.)*)\"|\\(.)", plain, raw, flags=re.S)
    return _Heredoc(m.group(1), word, bool(re.search(r"['\"\\]", raw)), m.end()) if raw else None


def _heredoc_end(text, i, head, inside=False):
    """Where the body that starts at `text[i]` of the heredoc `head` opened stops, and the index after its end line, as
    bash reads it: the end word alone on a line, with tabs before it only for `<<-`. Where that word was not quoted, a
    line ending in a backslash goes on in the next. `inside` a `$(…)`, a line that starts with the word and has a `)`
    ends it too, and the index is right after the word; so does such a last line, as `text` may be what a `$(…)` held.
    None when it never ends. bash then runs nothing after it, but `((1 << x))` looks the same and is no heredoc: read
    what follows as commands."""
    n, at, line = len(text), i, ""
    if text.find(head.word, i) < 0 and (head.quoted or "\\\n" not in text):
        return None                                    # the quick answer, for a call with many of them
    while i < n:
        j = text.find("\n", i)
        j = n if j < 0 else j
        line, i = line + text[i:j], j + 1
        if not head.quoted and (len(line) - len(line.rstrip("\\"))) % 2 and j < n:
            line = line[:-1]
            continue
        word = line.lstrip("\t") if head.dash else line
        if word == head.word:
            return at, min(n, i)
        if head.word and word.startswith(head.word) and (")" in word[len(head.word):] if inside else j == n):
            return at, j - len(word) + len(head.word)
        at, line = i, ""
    return None


_LIVE_TEXT = re.compile(r"\\.|\$\$|\$\(\(|\$\(|`", re.S)


#: Characters read to find where each `$(` of one text closes: one inside another is read again for each.
_LIVE_WORK = 300_000


def _runs_in_text(body):
    """The commands bash runs in the text of a heredoc whose end word was not quoted: what each `$(…)` and each pair of
    backticks holds. A quote or a `#` means nothing there, a backslash keeps the next `$` or backtick as text, and `$$` is
    a number. bash gives up on one that is never closed; a `$(` then still holds all that follows, as where it closes can
    be misread. Text made of very many of them is read no further: a guard that takes too long stops nothing."""
    if "$" not in body and "`" not in body:
        return []
    body = re.sub(r"(\\\\)|\\\n", lambda m: m[1] or "", body)       # a line that goes on is joined before it is read
    found, i, n, work = [], 0, len(body), 0
    while (m := _LIVE_TEXT.search(body, i)) and work < _LIVE_WORK:
        i = m.end()
        if m[0][0] == "\\" or m[0] == "$$":
            continue
        if m[0] == "`":
            j = _quoted_end(body, m.start())
            if j - 1 < i or body[j - 1] != "`":
                break
            found.append(_in_backticks(body[i:j - 1]))
            i = j
            continue
        start = m.start() + 2
        j = _substitution_end(body, start)
        work += j - start
        if m[0] == "$((" and j < n and _is_sum(body[start:j]):
            continue                                   # a `$(…)` in the sum is found next
        if j >= n and body.count("$(", start) > 50:
            break
        found.append(body[start:j])
        i = j + 1
    return found


def _in_backticks(text):
    """The command between two backticks: a backslash before `$`, a backtick or a backslash is gone when bash reads it."""
    return re.sub(r"\\([$`\\])", r"\1", text)


def _is_sum(inside):
    """Is `(…)`, what a `$(` holds, one bracket from its first sign to its last? `(a); (b)` is two commands."""
    depth = 0
    for m in re.finditer(r"[()]", inside):
        depth += 1 if m[0] == "(" else -1
        if not depth:
            return m.end() == len(inside)
    return False


def _quoted_end(text, i):
    """The index just past the quoted string or backtick span starting at `text[i]`."""
    q, n = text[i], len(text)
    if q == "'":
        if text[i - 1:i] == "$":                       # $'it\'s'
            return min(n, _ANSI_STRING.match(text, i + 1).end() + 1)
        j = text.find("'", i + 1)
        return n if j < 0 else j + 1
    j = i + 1
    while j < n and text[j] != q:
        if text[j] == "\\":
            j += 2
        elif q == '"' and text.startswith("$(", j):
            j = _substitution_end(text, j + 2) + 1
        else:
            j += 1
    return min(n, j + 1)


def _statements(subject, bodies=None):
    """The subject split into individual shell statements (raw text, quotes kept).

    A heredoc body is data (a file being written, a PR body), so it is no statement of its
    own; the exception is a body fed to a shell (`bash <<EOF`, `cat <<EOF | sudo bash`), whose
    lines are statements. What a `$(…)` in a body runs comes last.
    `bodies`, a list, is given each body: (index of its statement, start, end, delimiter quoted). Who asks for them looks
    for a `$(…)` there itself, and gets the statements that stand in the call."""
    out, found, live = _split_statements(subject)
    if bodies is not None:
        bodies.extend(found)
        return list(out)
    seen = set(out)
    return [*out, *(s for s in live if not (s in seen or seen.add(s)))]


@functools.lru_cache(maxsize=32)                       # every `per_statement` rail asks for the same call's
def _split_statements(subject):
    out, cur, pending, bodies, live = [], [], [], [], []
    piped_from = {}                                    # statement index -> the index whose output it reads
    i, n = 0, len(subject)

    def flush():
        s = "".join(cur).strip()
        if s:
            out.append(s)
        cur.clear()

    def fed_to_shell(index):
        """Does a shell read what statement `index` is given on stdin, itself or down its pipe?"""
        while index is not None and index < len(out):
            words = _strip_wrappers(re.split(r"[\s<>]+", out[index]))
            if words and os.path.basename(words[0]) in _SHELL_NAMES:
                return True
            index = next((k for k, source in piped_from.items() if source == index), None)
        return False

    while i < n:
        m = _PLAIN_TEXT.match(subject, i)
        if m:
            cur.append(m.group()); i = m.end(); continue
        c = subject[i]
        if c == "\\":
            cur.append(subject[i:i + 2]); i += 2; continue
        if c in "'\"`":
            j = _quoted_end(subject, i)
            cur.append(subject[i:j]); i = j; continue
        if subject.startswith("$(", i):
            j = min(n, _substitution_end(subject, i + 2) + 1)
            cur.append(subject[i:j]); i = j; continue
        if subject.startswith("<<<", i):
            cur.append("<<<"); i += 3; continue
        if subject.startswith("<<", i):
            m = _heredoc_head(subject, i)
            if m:
                pending.append((m, len(out)))
                cur.append(subject[i:m.end]); i = m.end; continue
        if c == "\n":
            flush(); i += 1
            line_end = len(out)
            for head, index in pending:
                ended = _heredoc_end(subject, i, head)
                if ended is None:
                    continue
                start, (end, i) = i, ended
                bodies.append((index, start, end, head.quoted))
                if not head.quoted:
                    for run in _runs_in_text(subject[start:end]):
                        live.extend(_statements(run))
                if index < line_end and fed_to_shell(index):
                    out.extend(_statements(subject[start:end]))
            pending = []
            continue
        if c == "|" and subject[i + 1:i + 2] != "|" and subject[i - 1:i] not in ("|", ">"):
            flush()
            if out:
                piped_from[len(out)] = len(out) - 1
            i += 1; continue
        if c == "|" and subject[i - 1:i] == ">":       # `>| file`
            cur.append(c); i += 1; continue
        if c in ";|":
            flush(); i += 1; continue
        if c == "&" and not (subject[i - 1:i] in ("<", ">") or subject[i + 1:i + 2] == ">"):
            flush(); i += 1; continue
        cur.append(c); i += 1
    flush()
    return tuple(out), tuple(bodies), tuple(live)


@functools.lru_cache(maxsize=32)
def _command_lines(subject, counted=True):
    """Each simple command in `subject`, from its COMMAND WORD on, as one line of words.

    Leading env assignments and wrappers (sudo, env, exec, time, nohup, nice, timeout, xargs,
    then/do/else …) are dropped, quotes are removed, heredoc bodies are skipped, and `$(…)`,
    backticks, `find -exec` and text a shell is handed (`bash -c '…'`, `echo '…' | bash`) are read as
    commands of their own — so `^gh\\s+workflow` sees `sudo gh workflow …` but never
    `git commit -m "… gh workflow …"`. A variable this call sets is filled in, a `$(…)` inside a
    word is `$()`, redirects come last, and a space INSIDE a word is a no-break space: `\\s`
    matches both, a plain space in a pattern is the end of a word. After `cd /proc/…` a relative
    path is shown in full. `counted=False` leaves out what can only end up as a count (`_only_counted`)."""
    lines, line = [], _Line(None)
    for w, words in _commands_run(subject, line):
        if not counted and _only_counted(words):
            continue
        plain, redirects = _redirects(w)
        plain += [part for pair in redirects for part in pair if part]
        if line.cwd and line.cwd.startswith("/proc"):
            plain = plain[:1] + [p if p.startswith(("/", "-", "$")) else os.path.join(line.cwd, p) for p in plain[1:]]
        if plain:
            lines.append(" ".join((_INNER_COMMAND.sub("$()", p) if "$(" in p else p).replace(" ", "\u00a0")
                                  for p in plain))
    return lines


# A command that runs text it is handed: as an argument, on stdin or from a heredoc.
# (`.` only as the command itself: as an argument it is a directory.)
_TEXT_RUNNER = re.compile(r"(?:^|[\s/])(?:bash|sh|zsh|dash|ksh|eval|ssh|su|trap|watch|source)(?=\s|$)"
                          r"|(?:^|\|)\s*\.(?=\s)")


def _blank_inert(subject, chars=";|&\n"):
    """`subject`, same length, with text that no shell runs unable to look like a command.

    Separators (`;`, `|`, `&`, newline) become spaces inside quoted strings and heredoc bodies;
    comments are blanked whole. Whether a string or body is inert is decided per pipeline, once
    it is all read: when any part of it is a `_TEXT_RUNNER`, its text is left as it is.
    `$(…)` and backticks are always live, inside double quotes and unquoted heredocs too.
    `chars=None` blanks that text whole."""
    n = len(subject)
    out = list(subject)

    def blank(start, end, chars=chars):
        for k in range(start, end):
            if chars is None or subject[k] in chars:
                out[k] = " "

    def expanding(i, stop, spans):
        """Scan text in which `$(…)` and backticks run, up to `stop` (an index, or a closing
        `"`); its inert stretches go to `spans`. Returns the index it stopped at."""
        start = i
        end = n if stop == '"' else stop
        while i < end and not (stop == '"' and subject[i] == '"'):
            if subject[i] == "\\":
                i += 2
            elif subject.startswith("$(", i) or subject[i] == "`":
                spans.append((start, i))
                tick = subject[i] == "`"
                i = start = code(i + (1 if tick else 2), "`" if tick else ")", spans, not tick)
            else:
                i += 1
        i = min(i, end)
        spans.append((start, i))
        return i

    def code(i, closer, parent, comsub=False):
        """Scan commands up to the unquoted `closer`; returns the index after it. The text of
        a nested scan is the enclosing pipeline's too (`bash -c "$(cat <<EOF …)"`)."""
        spans, words, heredocs = [], [], []

        def end_pipeline():
            if not _TEXT_RUNNER.search("".join(words)):
                if parent is None:
                    for span in spans:
                        blank(*span)
                else:
                    parent.extend(spans)
            spans.clear()
            words.clear()

        while i < n:
            c = subject[i]
            if c == closer:
                i += 1
                break
            if c == "\\":
                if subject[i + 1:i + 2] == "\n":       # a continued line is one line
                    blank(i, i + 2, None)
                    words.append(" ")
                else:
                    blank(i + 1, min(n, i + 2))
                    words.append("_")
                i += 2
            elif c == "'" or subject.startswith("$'", i):
                j = i + (1 if c == "'" else 2)
                start = j
                while j < n and subject[j] != "'":
                    j += 2 if c == "$" and subject[j] == "\\" else 1
                spans.append((start, min(n, j)))
                words.append("_")
                i = j + 1
            elif c == '"':
                i = expanding(i + 1, '"', spans) + 1
                words.append("_")
            elif c == "`" or c == "(" or subject.startswith("$(", i):
                i = code(i + (2 if c == "$" else 1), "`" if c == "`" else ")", spans,
                         c != "`" and (comsub or c == "$" or subject[i - 1:i] in ("<", ">")))
                words.append("_")
            elif subject.startswith("${", i):          # `${x# }`: no comment, no quote
                j = subject.find("}", i)
                i = n if j < 0 else j + 1
                words.append("_")
            elif c == "#" and (i == 0 or subject[i - 1] in " \t\n;|&("):
                j = subject.find("\n", i)
                j = n if j < 0 else j
                blank(i, j, None)
                i = j
            elif subject.startswith("<<<", i):
                words.append(" ")
                i += 3
            elif c == "<" and _heredoc_head(subject, i):
                heredocs.append(_heredoc_head(subject, i))
                words.append(" ")
                i = heredocs[-1].end
            elif c == "\n":
                i += 1
                for m in heredocs:
                    ended = _heredoc_end(subject, i, m, comsub)
                    if ended is None:                  # not a heredoc after all (`1 << x`)
                        continue
                    stop, after = ended
                    if m.quoted:
                        spans.append((i, stop))
                    else:
                        expanding(i, stop, spans)
                    # Back to the line's newline: what follows begins a line.
                    i = after - 1 if subject[after - 1] == "\n" else after
                heredocs.clear()
                if not "".join(words).rstrip().endswith("|"):
                    end_pipeline()
            elif c == ";" or subject.startswith(("&&", "||"), i):
                # A heredoc opened on this line is read at its end: it is decided there, with
                # every command on the line.
                if not heredocs:
                    end_pipeline()
                words.append(" ")
                i += 1 if c == ";" else 2
            else:
                words.append(" | " if c == "|" else c)
                i += 1
        end_pipeline()
        return i

    code(0, None, None)
    return "".join(out)


def config_path(repo_dir):
    return os.path.join(repo_dir, "config", "gating.json")


def agent_labels(repo_dir, cfg):
    """(slug, display name) for this agent's messages — read, never templated in.

    Keeping these out of the file is what lets one implementation serve every agent."""
    slug = cfg.get("slug") or os.path.basename(repo_dir.rstrip("/")) or "the agent"
    name = slug.title()
    try:
        with open(os.path.join(repo_dir, "config", "agent.json"), encoding="utf-8") as fh:
            name = json.load(fh).get("name") or name
    except Exception:
        pass
    return slug, name


# Tools exempt from the fail-CLOSED branch below. The exemption is narrow and the test is
# whether the tool can ITSELF perform an outbound or destructive act.
#
# `Skill` cannot. Invoking a skill sends nothing, writes nothing and spends nothing — it selects a
# procedure, and every act that procedure then takes arrives back at THIS hook as its own Bash /
# Edit / Write / MCP call and is railed there. So a lost baseline cannot cost safety on a `Skill`
# call, while blocking one costs the recovery path itself: the fail-closed message says to run
# `/canopy:update`, and with `Skill` in an agent's PreToolUse matcher and no exemption here, that
# is a `Skill` call — blocked by the very message telling you to make it. The guard would wedge
# the agent shut and name its own remedy in the same breath.
#
# This was the documented reason the review-wrapper collision went UNRAILED (hal's
# skills/agent-turn-review § "Why this isn't a gating rail"): widening the matcher to
# reach a `Skill` call meant accepting exactly that deadlock, and "a guard that can wedge the
# agent is worse than the gap it closes" is the fleet's own standard. The objection was correct
# about the code as it stood; it is fixed here rather than routed around, which is what lets the
# `always` rail below exist at all.
#
# Anything not listed stays fail-closed, so a new tool defaults to the safe side.
FAIL_OPEN_TOOLS = frozenset({"Skill"})


# `{turn_run_dir}` in a rail's PATTERN: this turn's own per-turn env directory, relative to
# /run/canopy/ (a runner that keeps secrets off disk writes /run/canopy/<uid>/<turn>/env and
# names it in CANOPY_AGENT_ENV_FILE), regex-escaped — so a rail can deny every other turn's
# directory and still let this turn read its own. No such file → a pattern that never
# matches, so the rail denies all of /run/canopy/.
RUN_CANOPY = "/run/canopy/"
NEVER = "(?!)"


def turn_run_dir(env=None):
    env = os.environ if env is None else env
    f = (env.get("CANOPY_AGENT_ENV_FILE") or "").strip()
    d = os.path.dirname(os.path.normpath(f)) if f else ""
    if not d.startswith(RUN_CANOPY) or ".." in d.split("/"):
        return NEVER
    return re.escape(d[len(RUN_CANOPY):])


def on_shared_runner(env=None):
    """Is this session a turn on a shared (cloud) runner, rather than on a person's own machine?

    The cloud runner sets `CANOPY_REQUESTED_BY` (blank when nobody in particular asked) in the
    environment of every turn it runs, confined turns included, and nothing else sets it: not
    the laptop runner, not an interactive session. The one-shot turn guards read the same
    variable for the same question."""
    env = os.environ if env is None else env
    return "CANOPY_REQUESTED_BY" in env


def _substituted(rule, slug):
    out = {k: (v.replace("{slug}", slug) if isinstance(v, str) else v) for k, v in rule.items()}
    if isinstance(out.get("pattern"), str) and "{turn_run_dir}" in out["pattern"]:
        out["pattern"] = out["pattern"].replace("{turn_run_dir}", turn_run_dir())
    return out


def load_baseline():
    """The fleet baseline (agent-core/gating-baseline.json) as a dict, or None if unreadable.

    CANOPY_PLUGIN_DIR overrides the plugin dir (tests / unusual installs). Otherwise the file
    next to THIS engine wins: the session hook runs this file out of the plugin it ships in, so
    its sibling is the baseline that plugin version was built with. The installed-plugins
    registry is the last resort (an engine copy run from somewhere unusual)."""
    candidates = []
    plugin_dir = os.environ.get("CANOPY_PLUGIN_DIR")
    if plugin_dir:
        candidates.append(os.path.join(plugin_dir, "agent-core", "gating-baseline.json"))
    else:
        candidates.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "gating-baseline.json"))
        try:
            reg = json.load(open(os.path.expanduser("~/.claude/plugins/installed_plugins.json"), encoding="utf-8"))
            candidates.append(os.path.join(reg["plugins"]["canopy@canopy"][0]["installPath"],
                                           "agent-core", "gating-baseline.json"))
        except Exception:
            pass
    for path in candidates:
        try:
            return json.load(open(path, encoding="utf-8"))
        except Exception:
            continue
    return None


def baseline_rails(cfg, slug, agent=True):
    """Fleet-baseline deny rails from the INSTALLED canopy plugin (agent-core/gating-baseline.json)
    — so a rail fix ships once and reaches every agent via /canopy:update.

    Two sources, and the difference is what happens when the baseline is unreadable:

      `channels`  rails for the channels this agent MOUNTS (email, gws). Safety-bearing: losing
                  one means a raw send or a My-Drive-root file lands unblocked. Unresolvable
                  baseline + mounted channels -> None, and the caller fails CLOSED.
      `always`    rails that apply to EVERY agent regardless of what it mounts, because what
                  they govern is not a channel (the review-wrapper rail).
                  A per-channel home would have meant every agent editing its own gating.json to
                  opt in — i.e. the rail is absent for exactly the agent that forgot, which is
                  the failure mode being fixed. These are nudges, not safety, so an agent with
                  nothing mounted still runs when the baseline cannot be read.

    `agent=False` is a session that belongs to no agent: `always` rails only, minus the ones
    marked `agent_only` (they translate an agent's own rails, which a human session lacks).
    `cfg["channels"] == "*"` mounts every channel — used when the session's agent is known
    but its config cannot be found, so the safe assumption is that it mounts everything."""
    channels = cfg.get("channels") or []
    base = load_baseline()
    if base is None:
        return None if channels else []
    if channels == "*":
        channels = list((base.get("channels") or {}).keys())
    rails = [_substituted(rule, slug) for rule in base.get("always", [])
             if agent or not rule.get("agent_only")]
    for ch in channels:
        for rule in base.get("channels", {}).get(ch, []):
            rails.append(_substituted(rule, slug))
    return rails


# Every tool that takes a command LINE. On Windows, Claude Code offers PowerShell beside Bash,
# and a rail applies to every one of them, not to Bash alone. Three layers make that hold:
# the factory matcher routes PowerShell to this hook, `subject_for` returns the bare command
# (not the JSON of the input, whose leading quote would defeat every rail anchored on
# `(?:^|[\n;&|(])`), and `matches` treats `"tool": "Bash"` as the whole family. One family,
# not a PowerShell copy of each rail, which would drift the day someone added a rail and
# forgot its twin.
SHELL_TOOLS = frozenset({"Bash", "PowerShell"})


def subject_for(tool_name, tool_input):
    """The string a rule's pattern is tested against, per tool.

    Anything that is not a known built-in falls back to the JSON of its whole input — which is
    how an MCP tool becomes railable at all: a rail can inspect an MCP call's ARGUMENTS, so
    the Drive-creating MCP tools fall under the filing rails like Bash."""
    if not isinstance(tool_input, dict):
        return ""
    if tool_name in SHELL_TOOLS:
        return tool_input.get("command", "") or ""
    if tool_name in ("Edit", "Write", "NotebookEdit", "Read", "NotebookRead"):
        return tool_input.get("file_path", "") or tool_input.get("notebook_path", "") or ""
    # A search tool is railed on WHERE it looks, never on what it searches FOR: a Grep for
    # the text "~/.hal/.env" or "/etc/canopy-runner" is code search, not a read of the file.
    if tool_name == "Grep":
        path, only = tool_input.get("path", "") or "", str(tool_input.get("glob") or "")
        if not re.search(r"(?:^|/)\.claude/?$", path) and ".claude/" not in only:
            return path
        # All of ~/.claude holds the saved sessions: a filter that reaches them names their folder, any other its own.
        if only.startswith("!") or only and "projects" not in only and "jsonl" not in only or tool_input.get("type"):
            return os.path.join(path, only or "*")
        return os.path.join(path[:path.rfind("/.claude")] if path.rstrip("/").endswith("/.claude") else path, ".claude", "projects")
    if tool_name == "Glob":
        return " ".join(str(tool_input.get(k) or "") for k in ("path", "pattern")).strip()
    try:
        return json.dumps(tool_input, sort_keys=True, default=str)
    except Exception:
        return ""


def summarize_action(tool_name, subject):
    """A crisp, human-readable summary of the GATED action — so the approval prompt says exactly
    WHAT you're approving at a glance, not a generic 'needs approval' over a wall of bash."""
    if tool_name not in SHELL_TOOLS:
        return tool_name + " -> " + subject[:80]
    s = subject
    m = re.search(r"\bgit\s+push\b([^\n;&|]*)", s)
    if m:
        args = [a for a in m.group(1).split() if not a.startswith("-")]
        return "git PUSH -> " + (" ".join(args[:2]) if args else "default remote/branch")
    m = re.search(r"\bgh\s+pr\s+create\b([^\n;&|]*)", s)
    if m:
        t = re.search(r"--title[= ]+[\"']?([^\"'\n]{0,60})", m.group(1))
        r = re.search(r"-R[= ]+(\S+)", m.group(1))
        return "OPEN a PR" + (' "' + t.group(1).strip() + '"' if t else "") + (" in " + r.group(1) if r else "")
    m = re.search(r"\bgh\s+pr\s+merge\b([^\n;&|]*)", s)
    if m:
        n = re.search(r"\b(\d+)\b", m.group(1))
        r = re.search(r"-R[= ]+(\S+)", m.group(1))
        return "MERGE a PR" + (" #" + n.group(1) if n else "") + (" in " + r.group(1) if r else "")
    m = re.search(r"\bgh\s+repo\s+(create|delete)\b([^\n;&|]*)", s)
    if m:
        nm = re.search(r"([\w.-]+/[\w.-]+|[\w.-]+)", m.group(2))
        return m.group(1).upper() + " GitHub repo" + (" " + nm.group(1) if nm else "")
    return s.strip().replace("\n", " ")[:100]


def approval_reason(rule, tool_name, subject, cwd, name):
    """A scannable approval prompt: WHAT (parsed action) + WHERE (repo) + the exact command +
    WHY (policy note). One glance should be enough to decide."""
    action = summarize_action(tool_name, subject)
    repo = os.path.basename(cwd.rstrip("/")) if cwd else ""
    cmd = subject.strip().replace("\n", " ")
    if len(cmd) > 220:
        cmd = cmd[:220] + " ..."
    note = rule.get("message") or "outbound/write action - needs your approval."
    head = "APPROVE " + name + " -> " + action + ("   (repo: " + repo + ")" if repo else "")
    return head + "\n  why: " + note + "\n  full command: " + cmd


def tool_applies(rule, tool_name):
    """Does the rule's `tool` cover this tool? `"Bash"` covers every shell unless `bash_only`."""
    want = rule.get("tool")
    if not want or want == tool_name:
        return True
    return want == "Bash" and tool_name in SHELL_TOOLS and not rule.get("bash_only")


_QUOTED = re.compile(r"'[^']*'|" + r'"(?:[^"\\]|\\.)*"', re.S)


def _unquoted(subject):
    """`subject` with every quoted string replaced by a bare token (`Q`)."""
    return _QUOTED.sub("Q", subject)


# ── a call that only reads and writes text ─────────────────────────────────────────────
#
# A rail that reads the whole command also reads the text a command writes: a doc in a heredoc, a python
# program that edits a source file, a grep pattern. `_text_call` recognises a call in which nothing can run
# that text. It is a closed list: a command, option or piece of shell syntax not known here means the rail
# reads the call as it always did.

_TEXT_COMMANDS = frozenset({"[", "cat", "cd", "chmod", "cut", "diff", "echo", "egrep", "fgrep", "git", "grep", "head",
                            "ls", "mkdir", "printf", "pwd", "python", "python3", "rg", "sed", "tail", "tee", "test",
                            "tr", "true", "wc"})
_TEXT_GIT = frozenset({"add", "diff", "grep", "log", "show", "status"})
#: Options of those that run a program (`rg --pre`, `git grep -O`, `git diff --ext-diff`) or write a file.
_RUNS_A_PROGRAM = re.compile(r"--(?:pre|hostname|op|ou|ext|textc)|-[A-Za-z]*O")
_SED_PRINT = re.compile(r"\d+(?:,(?:\d+|\$))?p")
_ESCAPED_OR_QUOTED = re.compile(r"\\.|" + _QUOTED.pattern, re.S)
#: Files read as a shell's or a turn's environment (writing one sets variables for commands that run later),
#: and git's own settings, which can name a program for git to run.
_ENVIRONMENT_FILE = re.compile(r"(?:^|/)\.[\w.-]*(?:env|rc|profile|login|logout|aliases)$|\.env$|/etc/|/proc/|session-env"
                               r"|(?:^|/)\.git(?:/|$|config$)|/git/config$")

_PY_MODULES = {
    "difflib": {"ndiff", "unified_diff"},
    "json": {"dump", "dumps", "load", "loads"},
    "pathlib": {"Path", "PosixPath", "PurePath"},
    "re": {"compile", "escape", "findall", "finditer", "fullmatch", "match", "search", "split", "sub", "subn",
           "A", "ASCII", "DOTALL", "I", "IGNORECASE", "M", "MULTILINE", "S", "VERBOSE", "X"},
    "sys": {"exit", "stderr", "stdout"},
    "textwrap": {"dedent", "fill", "indent", "shorten", "wrap"},
}
_PY_NAMES = frozenset({
    "all", "any", "bool", "bytes", "chr", "dict", "enumerate", "filter", "float", "int", "isinstance", "iter", "len",
    "list", "map", "max", "min", "next", "open", "ord", "print", "range", "repr", "reversed", "round", "set", "slice",
    "sorted", "str", "sum", "tuple", "zip", "AssertionError", "Exception", "FileNotFoundError", "KeyError", "OSError",
    "RuntimeError", "SystemExit", "ValueError"})
#: Attributes that lead from an ordinary object to a module or a frame (`Path.parser` is `posixpath`).
_PY_WAY_OUT = re.compile(r"_|(?:ag|co|cr|f|gi|tb)_|(?:builtins|environ|modules|os|parser|popen|sys|system)$")


def _python_only_edits_text(source):
    """Is this python program unable to start a process or change an environment? It may use only the names
    in `_PY_MODULES` and `_PY_NAMES` and its own, and name no `_ENVIRONMENT_FILE`."""
    import ast    # only for the rare call that gets this far
    try:
        tree = ast.parse(source)
        nodes = list(ast.walk(tree))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return False
    modules, own, on_module = {}, set(), set()
    # Imports first, and nowhere else: a program must not import a file it has just written.
    first = [isinstance(n, (ast.Import, ast.ImportFrom)) for n in tree.body]
    if first != sorted(first, reverse=True) or sum(first) != sum(
            isinstance(n, (ast.Import, ast.ImportFrom)) for n in nodes):
        return False
    for n in nodes:
        if isinstance(n, ast.Import):
            for a in n.names:
                if a.name not in _PY_MODULES:
                    return False
                modules[a.asname or a.name] = a.name
        elif isinstance(n, ast.ImportFrom):
            allowed = _PY_MODULES.get(n.module or "", ()) if not n.level else ()
            if any(a.name not in allowed for a in n.names):
                return False
            own.update(a.asname or a.name for a in n.names)
        elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
            own.add(n.id)
        elif isinstance(n, ast.arg):
            own.add(n.arg)
        elif isinstance(n, ast.FunctionDef):
            own.add(n.name)
        elif isinstance(n, ast.ExceptHandler) and n.name:
            own.add(n.name)
        elif isinstance(n, ast.Constant) and isinstance(n.value, str) and _ENVIRONMENT_FILE.search(n.value):
            return False
    if own & set(modules):
        return False
    for n in nodes:
        if isinstance(n, ast.Attribute):
            if isinstance(n.value, ast.Name) and n.value.id in modules:
                on_module.add(id(n.value))
                if n.attr not in _PY_MODULES[modules[n.value.id]]:
                    return False
            elif _PY_WAY_OUT.match(n.attr):
                return False
    return all(n.id in own or n.id in _PY_NAMES or id(n) in on_module
               for n in nodes if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load))


def _text_words(statement):
    """(words, files written, ways its input is redirected) of one plain command, or None when it holds
    anything else: a substitution, a subshell, a comment, a brace, a command not in `_TEXT_COMMANDS`."""
    import shlex
    statement = statement.replace("\\\n", "")
    masked = _ESCAPED_OR_QUOTED.sub(
        lambda m: "`" if m.group(0)[0] == '"' and re.search(r"`|\$\(", m.group(0)) else "\x01", statement)
    if (re.search(r"[`(){}'\"]|\$\x01|(?:^|\s)#", re.sub(r"\$\{\w+\}", "$V", masked))
            or re.search(r"\s\d+\s+[<>&]", masked)
            or re.search(r"(?<!<)<<(?!<)(?!-?[ \t]*(?:\x01|[\w.-]+)(?:[\s<>&]|$))", masked)):
        return None
    lexer = shlex.shlex(statement, posix=True, punctuation_chars="<>&")
    lexer.whitespace_split, lexer.commenters = True, ""
    try:
        tokens = list(lexer)
    except ValueError:
        return None
    if sum(set(t) <= set("<>&") for t in tokens) != len(re.findall(r"[<>&]+", masked)):
        return None                                    # a quoted `>` reads like a redirect: not told apart
    words, written, inputs, i = [], [], [], 0
    while i < len(tokens):
        if not set(tokens[i]) <= set("<>&"):
            words.append(tokens[i])
            i += 1
            continue
        op, operand = tokens[i], tokens[i + 1:i + 2]
        if words and words[-1].isdigit():
            words.pop()                                # the 2 of `2>file`
        if not operand:
            return None
        if "<" in op:
            inputs.append(op)
        elif not (op.endswith("&") and re.fullmatch(r"\d|-", operand[0])):
            written.append(operand[0])
        i += 2
    if not words or words[0] not in _TEXT_COMMANDS:
        return None
    return words, written, inputs


def _text_call(subject):
    """`subject` with the heredoc text it writes blanked out, when nothing in the call can run any text it
    holds or writes: every command is a plain one of `_TEXT_COMMANDS`, a python program in it only edits
    text, and no file it writes is an `_ENVIRONMENT_FILE`. None for every other call."""
    bodies = []
    statements = _statements(subject, bodies)
    if not statements:
        return None
    text, wrote = [], False
    for k, statement in enumerate(statements):
        parsed = _text_words(statement)
        if parsed is None:
            return None
        words, written, inputs = parsed
        name, args = words[0], words[1:]
        mine = [b for b in bodies if b[0] == k]
        if any(not quoted and re.search(r"[`$]", subject[start:end]) for _, start, end, quoted in mine):
            return None
        if any(_RUNS_A_PROGRAM.match(a) for a in args) and name in ("git", "rg"):
            return None
        if name in ("python", "python3"):
            # Its program is one quoted heredoc, and nothing this call wrote before it can be imported.
            if (args not in ([], ["-"]) or wrote or inputs != ["<<"] or len(mine) != 1 or not mine[0][3]
                    or not _python_only_edits_text(subject[mine[0][1]:mine[0][2]])):
                return None
            wrote = True
        elif name == "git":
            while args[:1] == ["-C"] or args[:1] == ["--no-pager"]:
                args = args[2 if args[0] == "-C" else 1:]
            if not args or args[0] not in _TEXT_GIT:
                return None
        elif name == "sed":
            if args[:1] != ["-n"] or not _SED_PRINT.fullmatch("".join(args[1:2])) or any(
                    a.startswith("-") for a in args[2:]):
                return None
        elif name == "cd" and any(".canopy" in a for a in args):
            return None                                # the names written after it are relative to it
        elif name == "tee":
            written = written + args
        if name in ("cat", "tee"):
            text += [(start, end) for _, start, end, _ in mine]
        for path in written:
            if _ENVIRONMENT_FILE.search(path) or re.search(r"[$*?\[]", path.rsplit("/", 1)[-1]):
                return None
        wrote = wrote or bool(written)
    for start, end in text:
        subject = subject[:start] + re.sub(r"[^\n]", " ", subject[start:end]) + subject[end:]
    return subject


#: Options that take no value, or carry it in the same word: the first word that is no option is then the pattern.
_SEARCH_OPTION = re.compile(r"-[EFGHILPRchilnoqrsvwx]+|-[ABCm]\d+|--(?:include|exclude|exclude-dir|glob|type|color)=\S+")


def _without_search_patterns(subject, text):
    """`text` (what `_text_call` made of `subject`) with the quoted pattern of each `grep`, `rg` and `git grep`
    blanked out: what is searched FOR names no file. The files searched stay, and so does a pattern that cannot
    be told from them (an option not known here, `-e`, the same words twice)."""
    for statement in _statements(subject):
        words = (_text_words(statement) or ([],))[0]
        if words[:1] == ["git"]:
            words = words[1:]
            while words[:1] in (["-C"], ["--no-pager"]):
                words = words[2 if words[0] == "-C" else 1:]
        if words[:1] not in (["grep"], ["egrep"], ["fgrep"], ["rg"]):
            continue
        rest = words[1:]
        while rest and _SEARCH_OPTION.fullmatch(rest[0]):
            rest = rest[1:]
        # `-e` or `-f` later on would make the first plain word a file.
        if not rest or rest[0].startswith("-") or not rest[0] or any(
                a.startswith("-") and not _SEARCH_OPTION.fullmatch(a) for a in rest[1:]):
            continue
        for quoted in (f"'{rest[0]}'", f'"{rest[0]}"'):
            if text.count(quoted) == 1 and text.count(rest[0]) == 1:
                text = text.replace(quoted, " " * len(quoted))
    return text


#: A caller envelope or local-turn file, by path.
_ENVELOPE_FOLDER = re.compile(r"\.canopy/(?:caller|local)\b")
#: An agent's own command (`bin/<agent>-<name>`) told which envelope to READ, its other arguments plain
#: text. Never a system program: `/usr/bin/perl -e … --caller <file>` could write the file.
_ENVELOPE_READER = re.compile(
    r"(?!\S*(?:venv|\.local/|\.cargo/|node_modules|conda))(?!/(?:usr|bin|sbin|opt|snap|nix)/)"
    r"(?:[\w./~-]+/)?bin/[a-z]+(?:-[a-z]+)+(?:\s+(?:[\w./~=:,@%+-]+|'[^']*'|\"[^\"$`\\]*\"))*(?:\s+2>&1)?")
_CALLER_ARGUMENT = re.compile(r"--caller[=\s]+(['\"]?)[\w./~-]*\.canopy/caller/[\w-]+\.json\1(?=\s|$)")
#: A file that is only data, by a whole path written out: no variable, no glob, no `..`.
_DATA_FILE = re.compile(r"(?!.*\.\.)(?!.*\.canopy)[/~][\w./-]*\.(?:json|md|txt|ya?ml|html)")
_READING = frozenset({"cat", "cd", "echo", "grep", "head", "ls", "mkdir", "printf", "pwd", "python", "python3", "tail",
                      "tee", "true", "wc"})
_PY_MOVES = frozenset({"rename", "unlink", "touch", "symlink_to", "hardlink_to", "link_to", "rmdir", "mkdir", "chmod",
                       "lchmod", "copy", "copy_into", "move", "move_into"})


def _python_writes_only_data(source):
    """Is every file this python program writes named in it by a whole `_DATA_FILE` path?"""
    import ast
    if not _python_only_edits_text(source):
        return False
    tree = ast.parse(source)
    nodes = list(ast.walk(tree))
    stored = [n.id for n in nodes if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)]
    stored += [n.arg for n in nodes if isinstance(n, ast.arg)]
    given = {a.targets[0].id: a.value for a in tree.body if isinstance(a, ast.Assign) and len(a.targets) == 1
             and isinstance(a.targets[0], ast.Name) and stored.count(a.targets[0].id) == 1}

    def data_file(node):
        if isinstance(node, ast.Name):
            node = given.get(node.id)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "Path" \
                and len(node.args) == 1 and "Path" not in stored:
            node = node.args[0]
        return isinstance(node, ast.Constant) and isinstance(node.value, str) and bool(_DATA_FILE.fullmatch(node.value))

    checked = set()
    for n in nodes:
        if not isinstance(n, ast.Call):
            continue
        plain = isinstance(n.func, ast.Name)
        name = n.func.id if plain else n.func.attr if isinstance(n.func, ast.Attribute) else ""
        if name == "open":
            if any(isinstance(a, ast.Starred) for a in n.args) or any(k.arg not in ("mode", "encoding", "newline")
                                                                      for k in n.keywords):
                return False
            modes = n.args[1 if plain else 0:][:1] + [k.value for k in n.keywords if k.arg == "mode"]
            reads = all(isinstance(m, ast.Constant) and isinstance(m.value, str) and not set(m.value) & set("wax+")
                        for m in modes)
            target = n.func.value if not plain else n.args[0] if n.args else None
            if not reads and not data_file(target):
                return False
        elif name in ("write_text", "write_bytes"):
            if plain or not data_file(n.func.value):
                return False
        elif name == "replace" and len(n.args) < 2:        # a path's, which moves the file; a string's takes two
            return False
        elif name != "replace":
            continue
        checked.add(id(n.func))
    # Only called where it can be read, never handed on under another name.
    return not any(
        (isinstance(n, ast.Name) and n.id == "open" and id(n) not in checked)
        or (isinstance(n, ast.Attribute) and (n.attr in _PY_MOVES or (
            n.attr in ("open", "write_text", "write_bytes", "replace") and id(n) not in checked)))
        for n in nodes)


def _only_names_the_envelope(subject):
    """Does this call name the caller folder ONLY as the `--caller` of an agent's own command, and write
    nothing but data files it names in full? Then it is the same as writing the file in one call and running
    the command in the next, which is allowed. A closed list: anything not known here is not such a call."""
    bodies = []
    statements = _statements(subject, bodies)
    named = 0
    for k, statement in enumerate(statements):
        if _ENVELOPE_FOLDER.search(statement):
            if len(_ENVELOPE_FOLDER.findall(statement)) != 1 or not _CALLER_ARGUMENT.search(statement) \
                    or not _ENVELOPE_READER.fullmatch(statement):
                return False
            named += 1
            continue
        parsed = _text_words(statement)
        if parsed is None:
            return False
        words, written, inputs = parsed
        name, args = words[0], words[1:]
        mine = [b for b in bodies if b[0] == k]
        if name not in _READING or any(not quoted and re.search(r"[`$]", subject[start:end])
                                       for _, start, end, quoted in mine):
            return False
        if name in ("python", "python3"):
            if args in ([], ["-"]) and inputs == ["<<"] and len(mine) == 1 and mine[0][3]:
                source = subject[mine[0][1]:mine[0][2]]
            elif len(args) == 2 and args[0] == "-c" and not inputs and "$" not in statement:
                source = args[1]
            else:
                return False
            if not _python_writes_only_data(source):
                return False
        elif name == "tee":
            written = written + [a for a in args if a not in ("-a", "--append")]
        if not all(path == "/dev/null" or _DATA_FILE.fullmatch(path) for path in written):
            return False
    return named > 0 and named == len(_ENVELOPE_FOLDER.findall(subject))


def bash_tool_is_zsh(env=None):
    """Does Claude Code's Bash tool run zsh in this session? Mirrors its own choice: the first of
    $CLAUDE_CODE_SHELL, $SHELL that names bash or zsh and is executable; else zsh unless $SHELL is
    bash, when zsh is installed. Hooks inherit Claude Code's environment, so this sees what it saw."""
    env = os.environ if env is None else env
    for var in ("CLAUDE_CODE_SHELL", "SHELL"):
        val = (env.get(var) or "").strip()
        if val and ("bash" in val or "zsh" in val) and os.access(val, os.X_OK):
            return "zsh" in os.path.basename(val)
    if os.path.basename((env.get("SHELL") or "").strip()) == "bash":
        return False
    return any(os.access(os.path.join(d, "zsh"), os.X_OK)
               for d in ("/bin", "/usr/bin", "/usr/local/bin", "/opt/homebrew/bin"))


@functools.lru_cache(maxsize=None)
def _search(pat):
    """`re.search` for `pat`. One made only of `(?=.*…)` over the whole text (`(?s)`) can only match where it matches at
    the start, so it is tried there alone: tried again from every character, a script of 30 KB took minutes, and a
    hook that runs out of time refuses nothing."""
    rest, whole = pat.removeprefix("(?s)"), pat.startswith("(?s)(?=.*")
    while whole and rest:
        end = _group_end(rest) if rest.startswith("(?=.*") else 0
        whole, rest = bool(end), rest[end:]
    compiled = re.compile(pat)
    return compiled.match if whole else compiled.search


def _group_end(pat):
    """Where the group `pat` opens with ends, or 0 when an alternative or a quantifier could undo that reading."""
    depth = i = 0
    in_class = False
    while i < len(pat):
        c = pat[i]
        if c == "\\":
            i += 1
        elif in_class:
            in_class = c != "]"
        elif c == "[":
            in_class = True
            i += len(re.match(r"\^?\]?", pat[i + 1:])[0])
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if not depth:
                return 0 if pat[i + 1:i + 2] in ("|", "?", "*", "+", "{") else i + 1
        elif c == "|" and depth == 1:
            return 0
        i += 1
    return 0


def matches(rule, tool_name, subject):
    """Does this rule fire on this call?"""
    if not tool_applies(rule, tool_name):
        return False
    if rule.get("zsh_only") and not bash_tool_is_zsh():
        return False
    shell = tool_name in SHELL_TOOLS
    unquote = rule.get("unquoted") and shell
    tpat = rule.get("tool_pattern")
    if tpat:
        try:
            if re.search(tpat, tool_name) is None:
                return False
        except re.error:
            return False
    pat = rule.get("pattern")
    if not pat:
        return True
    try:
        if rule.get("harmless") and shell:
            subject = re.sub(rule["harmless"], "true", subject)
        # `per_statement` rails test each shell statement on its own. A multi-lookahead rail
        # (e.g. "a curl AND this URL AND a write verb") otherwise conjoins fragments from
        # UNRELATED statements in the same call: a free GET of /items in one statement plus an
        # unrelated -X POST in the next satisfied every lookahead and blocked a legitimate read
        # (a compound command, or a python heredoc that merely quoted the pattern's own example
        # strings). Default stays whole-string.
        if rule.get("command_position") and shell:
            return any(re.match(pat, line) is not None
                       for line in _command_lines(subject, not rule.get("count_passes")))
        if rule.get("per_statement"):
            return any(_search(pat)(_unquoted(s) if unquote else s) is not None
                       for s in _statements(subject))
        if (rule.get("text_call") or rule.get("written_text")) and tool_name == "Bash":
            try:
                text = _text_call(subject)
            except Exception:  # noqa: BLE001 — a call this cannot read is judged as it is written
                text = None
            if text is not None and rule.get("text_call"):
                return False
            if text is not None and rule.get("search_text"):
                text = _without_search_patterns(subject, text)
            subject = subject if text is None else text
        if rule.get("envelope_reader") and tool_name == "Bash":
            try:
                if _only_names_the_envelope(subject):
                    return False
            except Exception:  # noqa: BLE001 — a call this cannot read is judged as it is written
                pass
        if rule.get("inert_text") and tool_name == "Bash":
            try:
                subject = _blank_inert(subject)
            except RecursionError:
                pass    # nested past reading: match the raw text, the stricter of the two
        return _search(pat)(_unquoted(subject) if unquote else subject) is not None
    except re.error:
        return False


def run(repo_dir, payload):
    """Evaluate one PreToolUse payload against the agent repo at `repo_dir`.
    Returns (exit_code, stdout, stderr)."""
    cfg = _load_config(repo_dir)
    if cfg is None:
        # A missing, unreadable or non-object config/gating.json is treated like an unknown
        # one (run_session): every channel mounted, so the fleet's raw-send rails still apply.
        # Deleting or corrupting the file must never switch an agent's rails off.
        slug = repo_slug(repo_dir)
        return _judged({"slug": slug, "channels": "*"}, repo_dir, payload, slug, slug.title())

    slug, name = agent_labels(repo_dir, cfg)
    return _judged(cfg, repo_dir, payload, slug, name)


def _load_config(repo_dir):
    """The agent's config/gating.json as a dict, or None when it is missing or unusable."""
    try:
        with open(config_path(repo_dir), encoding="utf-8") as fh:
            cfg = json.load(fh)
    except Exception:
        return None
    return cfg if isinstance(cfg, dict) else None


# Read-only file tools reach this hook for the agent credential read rails and the
# shared-runner rails. A person's own session on their own machine is not gated on them: in a
# session that belongs to no agent they pass, unless it runs on a shared runner.
READ_TOOLS = frozenset({"Read", "Grep", "Glob", "NotebookRead"})


# ── the running session's own saved tool results and notes ──────────────────────────────────────
#
# A tool answer too long for the conversation is saved by Claude Code under
# `<project>/<session id>/tool-results/`, and the agent is told to read it there. An agent whose
# own rail refuses `~/.claude/projects` (other people's sessions are in it) would then be refused
# an answer it was just given. So such a rail passes when the ONLY thing it fired on is that
# folder of the session this hook is running for, named plainly. The session comes from the
# hook's input, never from the command or the environment; whatever cannot be told stays refused.
# The same goes for `<project>/memory/`, the notes Claude Code tells the agent to keep: it loads
# their index into every session of that project itself, so reading a note there adds no reach. In a
# linked git worktree Claude Code keeps those notes under the MAIN checkout's project (`_main_notes`).
# The memory folder of any OTHER project stays refused.
# Only an agent's own `deny` rules pass this way: canopy's baseline (a saved brain_read page,
# session text copied out on a shared runner) always sees the call as it was written.
_SESSION_ID = re.compile(r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
_OWN_FILES = "OWN_SESSION_FILES"
# What could turn the folder's name into another path: `..`, a trimmed variable, a parent looked
# up by name, or moving into it (what follows is then relative).
_LEAVES_THE_FOLDER = re.compile(
    r"(?<!\.)\.\.(?!\.)|\$\{\w+[^\w}]|\bdirname\b|[\w)\]]\.parents?\b|\$\w+:h|"
    r"\b(?:cd|pushd|chdir)\b[^\n;&|]*" + _OWN_FILES)


def _project_name(path):
    """The name Claude Code gives the project folder of a session started in `path`."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def _main_checkout(tree):
    """The checkout `tree` is a linked worktree of, "" for any other folder. Git's link is read both
    ways: the worktree names its entry in the main `.git`, and that entry names the worktree."""
    try:
        with open(os.path.join(tree, ".git"), encoding="utf-8") as fh:
            entry = fh.read().strip().partition("gitdir: ")[2]
        with open(os.path.join(entry, "gitdir"), encoding="utf-8") as fh:
            back = fh.read().strip()
    except (OSError, ValueError):
        return ""
    entries, _ = os.path.split(entry)
    git_dir, kind = os.path.split(entries)
    if kind != "worktrees" or os.path.basename(git_dir) != ".git" \
            or os.path.realpath(back) != os.path.realpath(os.path.join(tree, ".git")):
        return ""
    return os.path.dirname(git_dir)


def _main_notes(project, payload):
    """The project folder holding this session's notes when it runs in a linked worktree, else ""."""
    projects, name = os.path.split(project)
    for tree in (os.environ.get("CLAUDE_PROJECT_DIR"), payload.get("cwd")):
        if isinstance(tree, str) and os.path.isabs(tree) and _project_name(tree) == name:
            main = _main_checkout(tree)
            return os.path.join(projects, _project_name(main)) if main else ""
    return ""


def _own_places(payload):
    """(project folder, path) of the running session's tool-results folder and its project's memory folder
    (in a linked worktree also its main checkout's), made yet or not. None of them when the hook's input
    does not say which session this is."""
    payload = payload or {}
    sid, transcript = payload.get("session_id"), payload.get("transcript_path")
    if not (isinstance(sid, str) and _SESSION_ID.match(sid) and isinstance(transcript, str)):
        return []
    project, name = os.path.split(transcript)
    if name != sid + ".jsonl" or os.path.normpath(transcript) != transcript \
            or not os.path.dirname(project).endswith("/.claude/projects"):
        return []
    main = _main_notes(project, payload)
    places = [(project, (sid, "tool-results")), (project, ("memory",))] + ([(main, ("memory",))] if main else [])
    return [(home, os.path.join(home, *parts)) for home, parts in places]


def _by_no_link(home, path):
    """No part of `path` below the project folder `home` is a link; true of a path not made yet too."""
    return os.path.realpath(path) == os.path.join(os.path.realpath(home), os.path.relpath(path, home))


def own_folders(payload):
    """The `_own_places` that are really there (not a link in their place)."""
    return [path for home, path in _own_places(payload) if os.path.isdir(path) and _by_no_link(home, path)]


def may_be_learning_run(payload, env=None):
    """Is this turn a Canopy Brain learning run, or one that cannot be told not to be? canopy-web
    counts what such a run reads, so it reads nothing from disk. A session with no turn at all
    (a person's own machine) is none."""
    env = os.environ if env is None else env
    turn_id = _turn_id_for(payload, env)
    if not turn_id:
        return on_shared_runner(env) or bool((env.get("CANOPY_TURN_ID") or "").strip())
    envelope = read_caller_envelope(turn_id)
    return envelope is None or "brain_run" not in envelope or bool(envelope["brain_run"])


def _is_own_file(folder, name):
    """`name` is a real file of `folder`; with no name, `folder` holds real files only (a search
    of the whole folder could follow a link out of it)."""
    try:
        if name:
            return os.path.isfile(os.path.join(folder, name)) \
                and not os.path.islink(os.path.join(folder, name))
        with os.scandir(folder) as entries:
            return all(e.is_file(follow_symlinks=False) for e in entries)
    except OSError:
        return False


def _spellings(folder):
    """How a command names `folder` in full."""
    home = os.path.expanduser("~")
    under = folder.startswith(home + "/")
    return [folder] + ([h + folder[len(home):] for h in ("~", "$HOME", "${HOME}")] if under else [])


_SHELLS_OWN = {"HOME", "PWD", "OLDPWD", "CDPATH", "REPLY", "BASH_ENV", "ENV", "PATH", "_"}


def _written_out(tool_name, subject, folders, rounds=5):
    """`subject` with each variable that this command sets once to the plain path of one of its own `folders`, or of
    something directly in it, written out where it is used. One that is set twice, trimmed, looked up by name or touched
    in any way but `$NAME` stays as it is, and so the call stays refused."""
    if tool_name != "Bash" or not folders or re.search(r"\b(?:IFS|eval|source|set\s+--)(?![\w-])|(?:^|[;\n&|({])\s*\.\s|\$\{!", subject):
        return subject
    places = "|".join(re.escape(x) for f in folders for x in _spellings(f))
    # A command of its own, so that it holds for what follows it.
    setting = re.compile(r"(?:(?<=[;\n&])|^)(?P<before>[ \t]*)(?P<name>[A-Za-z_]\w*)=(?P<q>['\"]?)(?P<path>(?:" + places
                         + r")(?:/\w[\w.-]*)?)/?(?P=q)(?=[ \t]*(?:$|[;\n]|&&))")
    before = subject
    for name, q, path in {(m["name"], m["q"], m["path"]) for m in setting.finditer(subject)}:
        if q and path[0] == "~" or q == "'" and path[0] == "$":
            continue                                # the shell would not expand it
        if name in _SHELLS_OWN:
            continue                                # `~`, `cd`, `cd -` and `~+` read these without naming them
        text = setting.sub(lambda m: m["before"] + "\0=" + _OWN_FILES if m["name"] == name else m[0], subject, count=0)
        if text.count("\0=") != 1 or re.search(r"\$\{?%s(?!\w)" % name, text.partition("\0=")[0]):
            continue
        for use in (r'"\$(?:%s|\{%s\})"', r"\$(?:%s(?!\w)|\{%s\})"):
            text = re.sub(use % (name, name), "\1", text)
        if not re.search(r"(?<![\w-])%s(?!\w)|-v%s(?!\w)" % (name, name), text):
            subject = text.replace("\0", name).replace("\1", path)
    # `D=<folder>; F=$D/x.txt`: F is set to a plain path once D is written out.
    return subject if subject == before or not rounds else _written_out(tool_name, subject, folders, rounds - 1)


def _without_own_files(tool_name, subject, folder, missing=None):
    """`subject` with each plain mention of its own `folder` replaced by a neutral word,
    or None when it has none, or anything in it could reach past the folder. Given a list as `missing`, a
    mention of what is not there counts as plain too, and its path is added to the list."""
    def plain(name):
        path = os.path.join(folder, name) if name else folder
        if missing is not None and not os.path.lexists(path):
            missing.append(path)
            return True
        return _is_own_file(folder, name)

    if tool_name in ("Read", "NotebookRead", "Grep"):
        head, name = os.path.split(subject)
        if subject.rstrip("/") == folder:
            name = ""
        elif head != folder:
            return None
        if not name and tool_name != "Grep":
            return None
        return _OWN_FILES if plain(name) else None
    if tool_name != "Bash":
        return None
    spellings = _spellings(folder)
    # One whole word (quoted or not): no glob, brace or second quoted piece may follow it.
    mention = re.compile(
        r"(?<![^\s(<])(?P<q>['\"]?)(?:" + "|".join(map(re.escape, spellings))
        + r")(?:/(?P<name>\w[\w.-]*)?)?(?P=q)(?=$|[\s;|&),])")
    names = {m.group("name") or "" for m in mention.finditer(subject)}
    if not names or not all([plain(n) for n in sorted(names)]):
        return None
    rest = mention.sub(_OWN_FILES, subject)
    return None if _LEAVES_THE_FOLDER.search(rest) else rest


def own_files_only(rule, tool_name, subject, payload, baseline=()):
    """(passes, hint) for an agent's own `rule` that fired on `subject`: it passes when the rule is
    about session files and fired only on this session's own saved results and notes. `hint` says
    what works when the call names one of those folders in a way that does not pass. A path kept in a variable is judged
    written out, by canopy's own `baseline` rules too: those read the call as it was typed."""
    pattern = rule.get("pattern") or ""
    if "projects" not in pattern:
        return False, ""    # not about session files
    # A rule that names a folder already decided about it.
    folders = [f for f in own_folders(payload) if os.path.basename(f) not in pattern]
    if may_be_learning_run(payload):
        return False, ""
    written = rest = _written_out(tool_name, subject, folders)
    for folder in folders:
        without = _without_own_files(tool_name, rest, folder)
        rest = rest if without is None else without
    if rest != subject and not matches(rule, tool_name, rest) and (written == subject or not any(
            matches(r, tool_name, written) and not matches(r, tool_name, subject) for r in baseline)):
        return True, ""
    # A folder not made yet is named too: its files are missing, not forbidden.
    named = [f for f in folders + [p for h, p in _own_places(payload) if not os.path.lexists(p) and _by_no_link(h, p)]
             if f in subject and os.path.basename(f) not in pattern]
    if not named:
        return False, ""
    return False, (f"\nThis session's own files in {named[0]}/ are free to read: name an existing file "
                   "directly in it (not a link, nor in a folder inside it) by its full path as a plain word (Read, Grep, or `cat <path>`), with no glob, "
                   "`..` or `cd`, and no other session file in the same call. A variable works when this call sets it once to that "
                   "path and uses it only as `$NAME`.")


def own_file_not_there(rule, tool_name, subject, payload):
    """What to say in place of an agent's own session-files `rule` when all it fired on is a file, or folder,
    of this session's own that is not there; "" otherwise. The call stays refused (what is missing now could
    be a link by the time it runs), but the rule's words would send the agent to try the same path again."""
    pattern = rule.get("pattern") or ""
    if "projects" not in pattern or may_be_learning_run(payload):
        return ""
    missing = []
    rest = _written_out(tool_name, subject, [f for h, f in _own_places(payload) if _by_no_link(h, f)])
    for home, folder in _own_places(payload):
        if os.path.basename(folder) in pattern or not _by_no_link(home, folder):
            continue    # the rule decided about it, or a link leads elsewhere
        found = []
        without = _without_own_files(tool_name, rest, folder, found)
        if without is not None:
            rest, missing = without, missing + found
    if not missing or matches(rule, tool_name, rest):
        return ""
    return (f"This did not run: there is no {' and no '.join(missing)}, so there is nothing to read. Do not try it "
            "again. Notes and saved results that exist there are free to read; to add a note, use the Write tool.")


# ── a scratch working copy this session made itself ─────────────────────────────────────
#
# An agent's own rule may refuse to remove a worktree by force, because the folder can be another session's. It cannot
# know a folder an EARLIER command of this session made. This can: `mktemp -d` picks a name nobody guesses, the call that
# ran it printed that name, and the folder was born while that call ran. All three, or the rule stands.

_WORKTREE_REMOVAL = re.compile(r"(?<![\w./-])git\b[^\n;&|()`]*?\sworktree\s+remove\b[^\n;&|()`]*")
_TEMP_FOLDER = re.compile(r"(?:/private)?/(?:tmp|var/tmp|var/folders/[\w+]+/[\w+]+/T)/[\w.+-]{8,}(?![\w+-]|\.\w)")
_TRANSCRIPT_BYTES = 300_000_000


def _born(path):
    """When this folder was made, in seconds; 0 when the file system does not say, it is a link, or somebody else's."""
    import stat
    import subprocess
    try:
        found = os.lstat(path)
        if not stat.S_ISDIR(found.st_mode) or found.st_uid != os.getuid() or os.path.realpath(path) != path:
            return 0
        if hasattr(found, "st_birthtime"):
            return found.st_birthtime
        said = subprocess.run(["stat", "-c", "%W", path], capture_output=True, text=True, timeout=4, stdin=subprocess.DEVNULL)
        return int(said.stdout) if said.returncode == 0 else 0
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        return 0


def _mktemp_calls(payload):
    """(its command, what it printed, when it began, when it ended) of each Bash call of this session, its helpers' too,
    that names `mktemp`."""
    import datetime
    if not _own_places(payload):
        return
    whole = payload["transcript_path"]
    files = [whole, *sorted(glob.glob(os.path.join(glob.escape(whole[:-len(".jsonl")]), "subagents", "*.jsonl")))]
    left = _TRANSCRIPT_BYTES
    for path in files:
        if os.path.islink(path) or not os.path.isfile(path) or os.path.getsize(path) > left:
            continue
        left -= os.path.getsize(path)
        began = {}                                     # the call's id -> (command, when)
        with open(path, encoding="utf-8", errors="replace") as lines:
            for text in lines:
                if "mktemp" not in text and not any(one in text for one in began):
                    continue
                try:
                    entry = json.loads(text)
                    at = datetime.datetime.fromisoformat(entry["timestamp"].replace("Z", "+00:00")).timestamp()
                    parts = [one for one in entry["message"]["content"] if isinstance(one, dict)]
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue
                for one in parts:
                    if entry.get("type") == "assistant" and one.get("type") == "tool_use" and one.get("name") == "Bash":
                        command = (one.get("input") or {}).get("command")
                        if isinstance(command, str) and "mktemp" in command and one.get("id"):
                            began[one["id"]] = (command, at)
                    elif entry.get("type") == "user" and one.get("type") == "tool_result" and one.get("tool_use_id") in began:
                        command, start = began.pop(one["tool_use_id"])
                        said = one.get("content")
                        said = said if isinstance(said, str) else "\n".join(
                            str(x.get("text") or "") for x in said or () if isinstance(x, dict))
                        yield command, said, start, at


def _made_by_this_session(folders, payload):
    """Did calls of this session make each of these temporary folders with `mktemp -d`?"""
    born = {folder: _born(folder) for folder in folders}
    if not folders or not all(born.values()):
        return False
    left = set(folders)
    for command, said, start, end in _mktemp_calls(payload):
        printed = set(_TEMP_FOLDER.findall(said))
        if not left & printed:
            continue
        made = [w for w, _ in _commands_run(command, _Line("")) if os.path.basename(w[0]) == "mktemp"
                and any(re.fullmatch(r"-\w*d\w*|--directory", a) for a in w[1:])]
        # A list of other folders printed beside it could name one another session made in the same moment.
        new = {folder for folder in printed if start - 1 <= (born.get(folder) or _born(folder)) <= end + 1}
        if new and len(new) <= len(made):
            left -= new
        if not left:
            return True
    return False


def own_scratch_worktree(rule, tool_name, subject, payload):
    """(passes, hint) for an agent's own `rule` on removing worktrees: it passes when every one the call removes is in a
    temporary folder this session made, and the rule has nothing else against the call."""
    if tool_name != "Bash" or not re.search(r"worktree.*remove", rule.get("pattern") or "") or payload.get(_IN_SCRIPT):
        return False, ""
    rest, spelled = _WORKTREE_REMOVAL.subn("true", subject)
    if not spelled or matches(rule, tool_name, rest) or re.search(r"worktree\s+remove", rest):
        return False, ""
    folders, places = [], {}
    try:
        for words in _scan_commands(subject):
            words = [x for x in words if x not in _SHELL_KEYWORDS or x == "for"]
            if words[:1] == ["read"] or words[:1] == ["for"] and (       # each turn of the loop has to be known
                    len(words) > _LOOP_ITEMS or any(x == _OPAQUE_ARGS or re.search(r"[*?\[{$`]", x) for x in words[3:])):
                return False, ""
        for w, words in _commands_run(subject, _Line(payload.get("cwd") or "")):
            plain, prog = _redirects(w)[0], os.path.basename(w[0])
            if prog in ("ln", "mv", "mount", "eval", "source", "."):    # the name could lead elsewhere by then
                return False, ""
            if prog == "git" and "worktree" in plain and plain[plain.index("worktree") + 1:][:1] == ["remove"]:
                names = [a for a in plain[plain.index("remove") + 1:] if a not in ("--force", "-f", "-ff")]
                found = _TEMP_FOLDER.match(names[0]) if len(names) == 1 else None
                if not found or os.path.normpath(names[0]) != names[0].rstrip("/") or re.search(r"[*?\[{$`]", names[0]) \
                        or os.path.realpath(names[0]) != names[0].rstrip("/"):
                    return False, ""
                folders.append(found[0])
                places[id(words)] = words
        if len(places) == spelled and _made_by_this_session(set(folders), payload):
            return True, ""
    except (OSError, RecursionError, ValueError, IndexError):
        return False, ""
    return False, ("\nA folder an earlier command of this session made with `mktemp -d` may go too, when that command printed its "
                   "name and this one names it in full. That could not be seen here.")


#: A heredoc whose end word is not plain: where its text stops is not certain.
_ODD_HEREDOC = re.compile(r"""<<(?!<)(?!-?[ \t]*(['"]?)\w+\1(?=[\s;&|)]|\Z))""")


def _shares_its_name(path):
    """Has the repository of the worktree at `path` another one whose folder is called the same?"""
    try:
        with open(os.path.join(path, ".git"), encoding="utf-8") as fh:
            known = os.path.dirname(fh.read().removeprefix("gitdir:").strip())
        names = []
        for one in os.listdir(known):
            with open(os.path.join(known, one, "gitdir"), encoding="utf-8") as fh:
                names.append(os.path.basename(os.path.dirname(fh.read().strip())))
        return names.count(os.path.basename(path)) > 1
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return False                    # no worktree there, so git removes nothing


def removal_in_full(rule, tool_name, payload, subject):
    """The Bash command with the `../wt` of each `git worktree remove ../wt` written as the full path it stands for, or
    None. An agent's own rule on removing worktrees can judge only a full path (`own_scratch_worktree`). Where the shell
    stands by then is a guess, so the path is put into the call: git removes the folder that was judged or none at all.
    None too when another could be meant: its repository has two by that name, the call makes one by that name itself, or
    another folder the call names has one. In the same mode and only in commands that run, as `without_dropped`."""
    if tool_name != "Bash" or not re.search(r"worktree.*remove", rule.get("pattern") or "") or "drop" in rule \
            or payload.get("permission_mode") != "bypassPermissions" or _ODD_HEREDOC.search(subject) \
            or not re.search(r"\sremove\b.*?\s[\"']?\.\.?/", subject):
        return None
    start = payload.get("cwd") or ""
    try:
        live, runs = _blank_inert(subject), _blank_inert(subject, None)
        spelled = [m for m in _WORKTREE_REMOVAL.finditer(live)
                   if runs.startswith("worktree", m.start() + re.search(r"worktree\s+remove\b", m[0]).start())]
        if len(spelled) != len(re.findall(r"worktree\s+remove\b", subject)):
            return None
        line, stands, named, near = _Line(start), {}, [], {start}      # stands: each removal, as written -> its folders
        for w, words in _commands_run(subject, line):
            here = line.cwd or ""
            near |= {here} | {f for x in w for f in (os.path.join(here, x), os.path.join(start, x)) if os.path.isdir(f)}
            if os.path.basename(w[0]) == "git" and "worktree" in w and w[w.index("worktree") + 1:][:1] == ["remove"]:
                before, after = w[1:w.index("worktree")], w[w.index("worktree") + 2:]
                to = [folder for flag, folder in zip(before, before[1:]) if flag == "-C"]
                stands.setdefault(id(words), set()).add(os.path.join(here, *to))
                named.append((to, next((x for x in after if not x.startswith("-")), "")))
        if len(stands) != len(spelled) or len(set().union(*stands.values())) != 1:
            return None
        folder, = stands.popitem()[1]
        for to, name in named:
            could = {os.path.realpath(os.path.join(os.path.realpath(os.path.join(f, *to)), name)) for f in near}
            path = os.path.normpath(os.path.join(os.path.realpath(folder), name))
            made = re.search(r"worktree\s+add\b[^\n;&|]*/" + re.escape(os.path.basename(path)) + r"(?![\w.-])", subject)
            if name.startswith(("../", "./")) and (
                    sum(map(os.path.isdir, could)) > 1 or _shares_its_name(path) or made and os.path.exists(path)):
                return None
    except (OSError, RecursionError, ValueError, IndexError):
        return None
    fixed = subject
    for m in reversed(spelled):
        name = re.search(r"""\sremove\b(?:\s+-\S+)*\s+["']?((?:\.\.?/)+)(?=[^\s"'/])""", subject[m.start():m.end()])
        if name:
            # Nothing the shell would read as more than a path: the folder goes into the call as it is.
            if not re.fullmatch(r"/[\w./+@%=:,-]*", folder):
                return None
            up = os.path.normpath(os.path.join(os.path.realpath(folder), name[1])).rstrip("/")
            fixed = fixed[:m.start() + name.start(1)] + up + "/" + fixed[m.start() + name.end(1):]
    return fixed if fixed != subject else None


def without_dropped(rule, tool_name, payload, subject):
    """The Bash command with what the rule's `drop` pattern matches taken out of each place the rule fires, or None
    when the call is refused instead. For a rule with one mechanical correction (`2>&1` before a JSON parser). A rule
    with `put` writes that in its place, with the groups of `drop` filled in, and never refuses. Only in
    `bypassPermissions` mode, as `with_head`; never inside quoted text, which the caller meant as written."""
    if not rule.get("drop") or tool_name != "Bash" or payload.get("permission_mode") != "bypassPermissions":
        return None
    try:
        live, runs = _blank_inert(subject), _blank_inert(subject, None)
        cuts = [(m.start() + d.start(), m.start() + d.end(), d.expand(rule.get("put", "")))
                for m in re.finditer(rule["pattern"], live)
                for d in [re.search(rule["drop"], m.group(0))] if d and d.end() > d.start()]
        # Only a command that runs is corrected, never one in text the call writes (a script, a test, a message).
        # A quoted word inside the cut (`gh -R "$repo" pr checks`) is part of that command: both its ends run.
        cuts = [c for c in cuts if live[c[0]:c[1]] == subject[c[0]:c[1]]
                and all(runs[i] == subject[i] for i in (c[0], c[1] - 1))]
    except (re.error, RecursionError):
        return None
    for start, end, put in reversed(cuts):
        subject = subject[:start] + put + subject[end:]
    # What is left over refuses the call, except under `put`, which leaves it as written.
    return subject if cuts and ("put" in rule or not matches(rule, tool_name, subject)) else None


def _run_corrected(cfg, repo_dir, payload, slug, name, agent, command):
    """The verdict on the corrected `command`, as a call of its own: any other rail still refuses it, and an `approve`
    rule leaves the refusal standing (None). No permissionDecision: every permission rule still judges the command."""
    fixed = {**payload, "tool_input": {**payload["tool_input"], "command": command}}
    code, out, err = _evaluate(cfg, repo_dir, fixed, slug, name, agent)
    if code:
        return code, out, err
    said = json.loads(out)["hookSpecificOutput"] if out else {}
    if "permissionDecision" in said:
        return None
    return 0, json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "updatedInput": said.get("updatedInput") or fixed["tool_input"]}}), ""


# ── what a script that is run holds ─────────────────────────────────────────────────────
#
# An agent whose command was refused wrote it to a file and ran the file, and it went through. So a call that runs
# a shell script is judged by the script's text too. Not a script its repository holds as committed: that one was
# reviewed, and an agent runs those all day.

_IN_SCRIPT = "_canopy_in_script"
_SCRIPT_BYTES = 200_000
_SCRIPT_DEPTH = 3


# The folder of the script itself, as a script spells it: `$(dirname "$0")`, `${0%/*}`, `$(cd "$(dirname "$0")/.." && pwd)`.
_THIS = r'"?\$(?:0|\{0\}|BASH_SOURCE|\{BASH_SOURCE(?:\[0\])?\})"?'
_ITS_FOLDER = (r"(?:\$\(dirname (?:-- )?(?:" + _THIS + r'|"?\$\((?:readlink -f|realpath) ' + _THIS + r'\)"?)\)'
               r"|\$\{(?:0|BASH_SOURCE(?:\[0\])?)%/\*\})")
_SCRIPT_FOLDER = re.compile(
    r'\$\(cd (?:-P )?(?:-- )?"?' + _ITS_FOLDER + r'(?P<up>(?:/\.\.)*)"?(?: *>/dev/null(?: 2>&1)?)? *&& *pwd(?: -P)?\)|' + _ITS_FOLDER)


def _scripts_run(subject, cwd, script=""):
    """(path, text or None, what runs it, the HOME it is given or "") of each file this call runs; the text when the call
    itself writes it, or hands it to python, perl, ruby or node as text (`_TYPED`, no path then). What runs it is "shell",
    "python", "node", "pytest", "other" (another language), or "" for `./x`, which its first line decides. `script` is the file
    `subject` was read from, whose folder it may name."""
    folder = os.path.dirname(script)
    if re.fullmatch(r"/[\w./@:+-]*", folder):          # nothing in it that a shell would read
        subject = _SCRIPT_FOLDER.sub(lambda m: os.path.normpath(folder + (m["up"] or "")), subject)
    line, out = _Line(cwd), []
    for w, words in _commands_run(subject, line):
        plain = _redirects(w)[0]
        if not plain:
            continue
        prog, args, found = os.path.basename(plain[0]), plain[1:], []
        if prog in ("npx", "bunx"):
            rest = [a for a in args if not a.startswith("-")]
            prog, args = (rest[0], rest[1:]) if rest and rest[0] in _NODES else (prog, args)
        by = "shell" if prog in _SHELL_NAMES or prog in ("source", ".", "eval") else "python" if _PYTHON.fullmatch(prog) else "node" if prog in _NODES else ""
        typed = _inline_python(w, words, line) if by == "python" else _other_program(prog, args)
        if by == "node" and not typed and not _node_file(args):
            typed = "\n".join(text for text, path in line.stdin(w, words) if text and not path)
        if typed:
            out.append((_TYPED + prog, typed, by or "other", ""))
            continue
        tests = args if prog in ("pytest", "py.test") else args[2:] if by == "python" and args[:2] == ["-m", "pytest"] else ()
        tests = [a.partition("::")[0] for a in tests if re.match(r"[^-].*\.py(?:::|$)", a)]
        kind, path = _shell_call(args) if prog in _SHELL_NAMES else ("file", _python_file(args, line)) if by == "python" else \
            ("file" if _node_file(args) else "stdin", _node_file(args)) if by == "node" else \
            ("", "") if prog == "eval" else ("file", args[0]) if by and args else ("file", plain[0]) if "/" in plain[0] else ("", "")
        if not by and re.fullmatch(r"[*?]+", os.path.basename(path)):
            continue                                   # `*/*)` in a `case`: nobody runs a file by such a name
        by = "pytest" if tests else by
        for name, pieces in [("", line.stdin(w, words) if kind == "stdin" else []),
                             ("", line.substituted(w, words) if by == "shell" else []),
                             *(one for p in tests or [path] if p and kind in ("file", "") for one in _contents(line, p))]:
            text = "\n".join(piece for piece, _ in pieces if piece is not None)
            if text and name:
                found.append((name, text, by))
            found += [(file, piece, by) for piece, file in pieces
                      if file and not file.startswith("$") and (piece is None or not name)]
        home = _given_home(words) or line.home()
        out += [(*one, home) for one in found]
        line.wrote(w, words)
    return out


#: What stands for the path of a program that a call holds itself.
_TYPED = "the program given to "


def _other_program(prog, args):
    """The program `perl -e '…'`, `ruby -e '…'` or `node -e '…'` runs, else ""."""
    if prog not in ("perl", "ruby", "node"):
        return ""
    flag = r"-\w*[eE]" if prog == "perl" else r"-e|-p|-pe|--eval|--print"
    return "\n".join(text for a, text in zip(args, args[1:]) if re.fullmatch(flag, a))


_A_STRING = r"(?:\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*')"
_RUN_IN_TEXT = re.compile(
    r"\b(?:system|exec|execSync|spawnSync|popen)\s*\(?\s*(" + _A_STRING + r"(?:[\s,\[]*,[\s\[]*" + _A_STRING + r"){0,20})"
    r"|\bexec(?:Sync)?\s*\(\s*`([^`]*)`|\bqx\s*[({/|]([^)}/|]*)")
_RUN_IN_BACKTICKS = re.compile(r"`([^`]+)`")


#: One piece of a JavaScript program: a gap, a string, a template (one with braces or a template inside its `${…}` is not
#: read), a word, or any other character.
_JS_PIECE = re.compile(
    r"(?P<gap>\s+|//[^\n]*|/\*.*?\*/)|(?P<text>" + _A_STRING + r"|`(?:[^`\\$]|\\.|\$(?!\{)|\$\{[^`{}]*\})*`)|(?P<word>[\w$]+)|(?P<other>.)", re.S)
_JS_REGEX = re.compile(r"/(?![*/])(?:[^\\/\[\n]|\\.|\[(?:[^\]\\\n]|\\.)*\])+/[a-z]*")
#: After one of these a value starts, so a `/` there opens a regular expression. After anything else it may divide.
_JS_VALUE_NEXT = re.compile(r"(?:^|[(,=:\[!&|?{;*%~^<>]|(?<!\+)\+|(?<!-)-|(?<![\w$.])(?:return|typeof|case|in|void|throw|else|do))\Z")
#: How `_js_masked` writes a regular expression, and text.
_JS_IS_REGEX, _JS_IS_TEXT = "\x01", "\x02"
_JS_MAKES_REGEX = re.compile(r"(?<![\w$.])(?:new\s+)?RegExp\s*\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\)")
#: A program that may change what `.exec` on a regular expression does.
_JS_CHANGES_EXEC = re.compile(r"[pP]rototype|__proto__|definePropert|\bfunction\s+RegExp\b|\bexec['\"\]\s]*=(?!=)|\bRegExp\b(?!\s*\()")


#: An open call that runs what it is given: `execSync(/x/.exec('…')[0])` runs what the search found.
_JS_TO_A_SHELL = re.compile(r"\b(?:exec|execSync|execFile|execFileSync|spawn|spawnSync|system|popen|eval)\s*\([^;)]*\Z")


def _js_masked(source):
    """(`source` with its regular expressions, texts and comments painted over, each place kept; was all of it read?)."""
    out, at, before = [], 0, ""                        # before: the last pieces that are not a gap
    while at < len(source):
        m = _JS_PIECE.match(source, at)
        kind, piece = m.lastgroup, m.group()
        if piece == "/" and _JS_VALUE_NEXT.search(before):
            m = _JS_REGEX.match(source, at)
            kind = "regex"
        if not m or piece in ("'", '"', "`"):          # one that is never closed, or not read
            return "".join(out) + _JS_IS_TEXT * (len(source) - at), False
        piece, at = m.group(), m.end()
        fill = {"regex": _JS_IS_REGEX, "text": _JS_IS_TEXT}.get(kind)
        shown = fill * len(piece) if fill else re.sub(r"\S", " ", piece) if kind == "gap" else piece
        out.append(shown)
        if kind != "gap":
            # A word that only a gap parts from the one before it is a word of its own.
            before = (before + (" " if kind == "word" and before[-1:] not in (".", "") else "") + shown)[-16:]
    masked = _JS_MAKES_REGEX.sub(lambda m: _JS_IS_REGEX * len(m.group()), "".join(out))
    for m in list(re.finditer(r"\(\s*\x01+\s*\)", masked)):    # `(/x/)`, but not the call `f(/x/)`
        if _JS_VALUE_NEXT.search(masked[max(0, m.start() - 200):m.start()].rstrip()):
            masked = masked[:m.start()] + _JS_IS_REGEX * len(m.group()) + masked[m.end():]
    return masked, True


def _js_always_regex(name, masked):
    """Is `name` only ever declared as a regular expression, and otherwise only asked for its members?"""
    declared = False
    for m in re.finditer(r"(?<![\w$])" + re.escape(name) + r"(?![\w$])", masked):
        before = masked[max(0, m.start() - 200):m.start()]
        if re.search(r"(?<!\.)\.\s*\Z", before):       # a member of something else, unless it is set: `globalThis.re = …`
            if re.match(r"\s*=(?!=)", masked[m.end():m.end() + 200]):
                return False
            continue
        if re.match(r"\s*=\s*\x01+\s*(?:[;,}]|\Z)|\s*=\s*\x01+[^\S\n]*\n\s*[\w$]", masked[m.end():]) \
                and re.search(r"(?<![\w$.])(?:const|let|var)\s(?:[^;(){}\[\]]*,)?\s*\Z", before):
            declared = True
        elif not re.match(r"\s*(?:\?\.|\.)\s*[A-Za-z]", masked[m.end():m.end() + 200]):
            return False
    return declared


def _js_text_searches(source):
    """Where in a node program `exec` is a regular expression's own, which searches a text and runs nothing. What cannot
    be told is left out, so it still counts as a command."""
    places = [m.start() for m in re.finditer(r"\bexec\b", source)]
    if not places or _JS_CHANGES_EXEC.search(source):
        return set()
    masked, whole = _js_masked(source)
    found, names = set(), {}
    for at in places:
        on = re.search(r"(?:(\x01)|(?<![\w$.\x01\x02])([A-Za-z_$][\w$]*))\s*(?:\?\.|\.)\s*\Z", masked[max(0, at - 200):at])
        if on and on[2] and on[2] not in names:
            names[on[2]] = whole and _js_always_regex(on[2], masked)
        start = max(0, at - 200) + on.start() if on else 0
        if on and (on[1] or names[on[2]] and not masked[max(0, start - 200):start].rstrip().endswith(".")) \
                and not _JS_TO_A_SHELL.search(masked[max(0, start - 200):start]):
            found.add(at)
    return found


def _calls_in_text(source, prog):
    """The commands a program in another language hands to a shell as plain text."""
    source = source[:20_000]
    searches = _js_text_searches(source) if prog in _NODES else ()
    found = [" ".join(x[1:-1] for x in re.findall(_A_STRING, m[1] or "")) or m[2] or m[3]
             for m in _RUN_IN_TEXT.finditer(source) if m.start() not in searches]
    if prog != "node":                                 # there a backtick is a string
        found += _RUN_IN_BACKTICKS.findall(source)
    return [("Bash", {"command": _unescaped(text)}) for text in dict.fromkeys(found[:_LOOP_ITEMS]) if text]


def _contents(line, path):
    """(full path, its pieces) of the script `path` names: several when it is a pattern (`*.sh`)."""
    full = line.place(path)
    if not full:
        return []
    names = [full]
    if re.search(r"[*?\[]", full):
        names = [p for p in line.files if fnmatch.fnmatch(p, full)]
        names += [p for p in sorted(glob.glob(full))[:_LOOP_ITEMS] if p not in names]
    return [(name, line.files.get(name, [(None, name)])) for name in names]


def _a_shell_runs(text):
    """Does a shell run this file when it is started by its path? One with no `#!` line is a shell script."""
    first = text.split("\n", 1)[0]
    return bool(re.search(r"\b(?:ba|z|da|k)?sh\b", first)) if first.startswith("#!") else "\0" not in text


def _python_runs(text):
    """Does python run this file when it is started by its path?"""
    first = text.split("\n", 1)[0]
    return first.startswith("#!") and bool(re.search(r"\bpython[\d.]*\b|\buv run\b", first))


class _OutOfTime(Exception):
    pass


class _PythonTime:
    """How long one call's Python may be read: `_PY_SECONDS` in all, from the first time any is. What is not read by then
    is not judged: a hook that is stopped for taking too long judges nothing at all, the other rails included."""
    until = None

    @classmethod
    def over(cls):
        if cls.until is None:
            cls.until = time.process_time() + _PY_SECONDS
        return time.process_time() > cls.until

    @classmethod
    def check(cls):
        if cls.over():
            raise _OutOfTime


def _in_time(otherwise):
    """For a function that reads a program: what it says when the time is up, or the program is nested too deep to follow."""
    def wrap(function):
        @functools.wraps(function)
        def read(*args, **kwargs):
            try:
                return function(*args, **kwargs)
            except (_OutOfTime, RecursionError):
                return otherwise
        return read
    return wrap


_PY_SECONDS = 2.0
_PY_TEXT = 2_000       # the longest command or path put together from a program's pieces
_PY_RUNNERS = frozenset({"os.system", "os.popen", *("subprocess." + name for name in (
    "run", "call", "check_call", "check_output", "Popen", "getoutput", "getstatusoutput"))})


@_in_time(())
def _python_calls(source, cwd):
    """The tool calls a Python file comes to: (tool, its input) for each literal command it hands to `os` or
    `subprocess`, each literal path it opens, and each search through the saved sessions. Text it only holds, prints or writes is none, and neither is a
    command or a path it puts together as it runs."""
    if not re.search(r"\b(?:os|subprocess|rmtree|copytree|make_archive|i?glob|rglob|walk|open|read_text|read_bytes|write_text|write_bytes)\b", source):
        return []
    import ast                                         # only a call that runs such a file pays for it
    nodes = _python_nodes(source)
    names = {"open": "open", **_python_imports(nodes)}
    given = {}                                         # name -> what it is set to, None when that is not all written here
    for node in nodes:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and given.get(target.id, []) is not None:
                    given.setdefault(target.id, []).append(node.value)
                elif not isinstance(target, ast.Name):
                    given.update({n.id: None for n in ast.walk(target) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)})
        elif isinstance(node, (ast.For, ast.comprehension)) and isinstance(node.target, ast.Name) \
                and isinstance(node.iter, (ast.List, ast.Tuple)) and given.get(node.target.id, []) is not None:
            given.setdefault(node.target.id, []).extend(node.iter.elts[:_LOOP_ITEMS])
        elif isinstance(node, (ast.For, ast.comprehension, ast.AugAssign)):
            given.update({n.id: None for n in ast.walk(node.target) if isinstance(n, ast.Name)})
        elif isinstance(node, ast.arg):
            given[node.arg] = None

    def dotted(node):
        if isinstance(node, ast.Name):
            return names.get(node.id, "")
        base = dotted(node.value) if isinstance(node, ast.Attribute) else ""
        return base and f"{base}.{node.attr}"

    def literal(node):
        return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None

    known = {}                                         # (a name, how deep) -> what it can be: `p = p / "x"` names itself

    def paths_of(node, depth=0):
        """The paths `node` can be, [] when that is not written here."""
        _PythonTime.check()
        if isinstance(node, ast.Name) and depth < 6:
            if (node.id, depth) not in known:
                each = (path for one in given.get(node.id) or () for path in paths_of(one, depth + 1) if len(path) <= _PY_TEXT)
                known[node.id, depth] = list(dict.fromkeys(itertools.islice(each, _LOOP_ITEMS)))
            return known[node.id, depth]
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            parts = [node.left, node.right]
        elif isinstance(node, ast.JoinedStr) or isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            parts = [node.left, node.right] if isinstance(node, ast.BinOp) else node.values
            parts = [paths_of(part.value if isinstance(part, ast.FormattedValue) else part, depth) for part in parts]
            return ["".join(one) for one in itertools.islice(itertools.product(*parts), _LOOP_ITEMS)]
        elif isinstance(node, ast.Call):
            name, method = dotted(node.func), node.func.attr if isinstance(node.func, ast.Attribute) else ""
            if name == "pathlib.Path.home":
                return ["~"]
            if name in ("os.getenv", "os.environ.get"):
                return ["~"] if node.args and literal(node.args[0]) == "HOME" else []
            if name in ("pathlib.Path", "os.path.expanduser", "os.path.join"):
                parts = node.args
            elif method in ("expanduser", "resolve", "absolute"):
                return paths_of(node.func.value, depth)
            elif method == "joinpath":
                parts = [node.func.value, *node.args]
            else:
                return []
        elif isinstance(node, ast.Subscript):
            return ["~"] if dotted(node.value) == "os.environ" and literal(node.slice) == "HOME" else []
        else:
            text = literal(node)
            return [] if text is None else [text]
        parts = [paths_of(part, depth) for part in parts]
        return [os.path.join(*one) for one in itertools.islice(itertools.product(*parts), _LOOP_ITEMS)] if parts else []

    calls, listed, reads_what_it_lists = [], [], False
    gone_through, looped = set(), set()                # the calls whose answer a loop goes through, and those made in a loop
    for node in nodes:
        if isinstance(node, (ast.For, ast.comprehension)):
            each = given.get(node.iter.id) or () if isinstance(node.iter, ast.Name) else (node.iter,)
            gone_through.update(id(n) for one in each for n in ast.walk(one) if isinstance(n, ast.Call))
        if isinstance(node, (ast.For, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            inside = list(ast.walk(node))
            if not any(isinstance(n, ast.Constant) and n.value == "memory" for n in inside):   # an agent's notes
                looped.update(id(n) for n in inside if isinstance(n, ast.Call))
    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        if _PythonTime.over():
            break
        name, args = dotted(node.func), node.args
        if name in _PY_RUNNERS:
            command = args[0] if args else next((k.value for k in node.keywords if k.arg in ("args", "cmd", "command")), None)
            if isinstance(command, (ast.List, ast.Tuple)):
                words = [paths_of(x) for x in command.elts]
                texts = [shlex.join(one) for one in itertools.islice(itertools.product(*words), _LOOP_ITEMS)] if words else []
            else:
                texts = paths_of(command)
            calls += [("Bash", {"command": text}) for text in texts if text]
            continue
        method = node.func.attr if isinstance(node.func, ast.Attribute) else ""
        if name in ("glob.glob", "glob.iglob", "os.walk") or method in ("glob", "rglob", "walk"):
            each = paths_of(args[0]) if args else []
            if name not in ("glob.glob", "glob.iglob", "os.walk"):
                roots, between = paths_of(node.func.value), ["**"] if method == "rglob" else []
                each = roots if method == "walk" else [os.path.join(root, *between, one) for root in roots for one in each]
            # Those of saved sessions only: what else a program lists is no rail's business.
            calls += [("Grep", {"path": os.path.expanduser(path)}) for path in each if ".claude/projects" in path
                      and (name == "os.walk" or method == "walk" or ".jsonl" in path or "**" in path or path.endswith("/*/*"))]
            continue
        if name in ("os.listdir", "os.scandir") or method == "iterdir":
            # A listing is names. With a file opened that is not named here, it is a sweep.
            if id(node) in gone_through:
                listed += [path for path in (paths_of(node.func.value if method == "iterdir" else args[0]) if args or method == "iterdir" else [])
                           if ".claude/projects" in path]
            continue
        if name in ("open", "io.open"):
            paths, mode = paths_of(args[0]) if args else [], args[1:2]
        elif name in ("shutil.copytree", "shutil.make_archive"):
            source_at, key = (0, "src") if name == "shutil.copytree" else (2, "root_dir")
            what = args[source_at] if len(args) > source_at else next((k.value for k in node.keywords if k.arg == key), None)
            calls += [("Bash", {"command": shlex.join(["cp", "-r", os.path.expanduser(path), "copy"])}) for path in (paths_of(what) if what else [])]
            continue
        elif name in ("shutil.copy", "shutil.copy2", "shutil.copyfile"):
            reads_what_it_lists = reads_what_it_lists or id(node) in looped and bool(args) and not paths_of(args[0])
            continue
        elif name == "shutil.rmtree":
            calls += [("Bash", {"command": shlex.join(["rm", "-rf", "--", path])}) for path in (paths_of(args[0]) if args else [])]
            continue
        elif method in ("open", "read_text", "read_bytes", "write_text", "write_bytes"):
            paths, mode = paths_of(node.func.value), args[:1] if method == "open" else []
        else:
            continue
        mode = next(iter(mode), None) or next((k.value for k in node.keywords if k.arg == "mode"), None)
        writes = method.startswith("write") or re.search("[wax+]", literal(mode) or "")
        reads_what_it_lists = reads_what_it_lists or not writes and not paths and id(node) in looped
        calls += [("Write" if writes else "Read", {"file_path": os.path.join(cwd or "/", os.path.expanduser(path))}) for path in paths]
    if reads_what_it_lists:
        calls += [("Grep", {"path": os.path.expanduser(path)}) for path in listed]
    return [(tool, dict([given])) for tool, given in dict.fromkeys((tool, *given.items()) for tool, given in calls)]


# ── a saved brain_read answer, reached by a wildcard, a folder or a program ─────────────
#
# The rail on saved answers reads a path that is written out. What follows works out which files a command or a program
# READS when their path is put together as it runs: each path as a pattern, `_ANY` for what only the run knows. A pattern
# that spells such an answer is one; any other is looked up on this disk (names only), so a wildcard over a folder that
# holds none passes. What is found is judged as a Read of it, by the rail's own words.

_ANY = "\0"
_ANY_BELOW = "\1"                                      # the same, at any depth
_SAVED_ANSWER = re.compile(r"tool-results/[^/]*brain_read")
_MAY_REACH_ONE = re.compile(r"\.claude|tool-results|brain_read")
_PATTERNS = 40
_LOOKUP_SECONDS = 1.0
_COUNTS_OR_NAMES = re.compile(r"-[^-efmABCd]*[clLq]\w*|--(?:count|files-with(?:out)?-match(?:es)?|quiet|silent)")
_COPIERS = frozenset({"cp", "mv", "rsync", "scp", "install", "ditto", "tar", "zip"})
_NODES = frozenset({"node", "nodejs", "tsx", "ts-node", "bun", "deno"})
#: A file node runs when it is started by its path.
_NODE_RUNS = re.compile(r"#![^\n]*\b(?:node|bun|deno|tsx)\b")


def _each(patterns):
    return list(dict.fromkeys(itertools.islice((p for p in patterns if p and len(p) <= _PY_TEXT), _PATTERNS)))


def _joined(parts, together=False):
    """Every way to put one of each part behind the other: as `os.path.join` does, or `together` as plain text."""
    put = "".join if together else (lambda one: os.path.join(*one))
    return _each(put(one) for one in itertools.islice(itertools.product(*parts), _PATTERNS)) if parts else []


def _wild(pattern):
    return pattern.replace(_ANY_BELOW, "**").replace(_ANY, "*")


def _known_start(pattern):
    return bool(pattern) and pattern[0] not in (_ANY, _ANY_BELOW)


def _saved_answers(pattern, cwd):
    """The path of each saved answer that `pattern`, seen from `cwd`, names or reaches on this disk."""
    if not _known_start(pattern):
        return
    path = os.path.normpath(os.path.join(cwd or "/", os.path.expanduser(_wild(pattern))))
    start = re.split(r"[*?\[]", path, maxsplit=1)[0]
    if _SAVED_ANSWER.search(path):
        yield path
    elif start != path and "/.claude" in start:
        until = time.monotonic() + _LOOKUP_SECONDS
        for name in glob.iglob(path, recursive=True):
            if _SAVED_ANSWER.search(name):
                yield name
            if time.monotonic() > until:
                break


def _saved_answer(pattern, cwd):
    """The first of them, "" when there is none."""
    return next(_saved_answers(pattern, cwd), "")


def _listed_by(w):
    """The files `find` or `ls` hands on, as patterns; [] for another command, and for a `find` that leaves some out."""
    plain = _redirects(w)[0]
    prog, args = os.path.basename(plain[0]) if plain else "", plain[1:]
    if prog == "ls":
        return [p for a in args if a[:1] != "-" for p in (a, a + "/*")]
    if prog != "find" or "!" in args or "-not" in args:
        return []
    roots = list(itertools.takewhile(lambda a: a[:1] not in ("-", "("), args)) or ["."]
    names = [b for a, b in zip(args, args[1:]) if a in ("-name", "-iname")] or ["*"]
    return [f"{root}/**/{name}" for root in roots for name in names]


def _names_handed_on(stages, line):
    """The saved answers a pipe of commands hands on by name, as it prints them: `ls d | grep x | head`. Its last command
    may print anything but the names it is given; one that counts hands on none."""
    names = []
    for w in stages:
        plain = _redirects(w)[0]
        prog, args = os.path.basename(plain[0]) if plain else "", plain[1:]
        words = [a for a in args if a[:1] != "-"]
        if prog in ("ls", "find") or prog in ("echo", "printf") and not names:
            names = []
            for pattern in _listed_by(plain) if prog != "ls" or words else ["*"]:
                full = line.place(pattern) if prog in ("ls", "find") or re.search(r"[*?]", pattern) else ""
                bare = prog == "ls" and (not words or pattern.endswith("/*") and pattern not in words)
                names += [os.path.basename(one) if bare else one for one in _saved_answers(full or "", line.cwd)]
        elif prog == "wc" or prog.endswith("grep") and any(_COUNTS_OR_NAMES.fullmatch(a) for a in args):
            names = []
        elif prog.endswith("grep") and words and names:
            out = any(re.match(r"-(?!-)\w*v|--invert-match$", a) for a in args)
            try:
                asked = re.compile(words[0].replace(r"\|", "|"), re.I)
            except re.error:
                continue
            names = [one for one in names if bool(asked.search(one)) != out]
    return names[:_PATTERNS]


def _listing(text, before, cwd):
    """What the pipe `text` hands on, run where `before` leaves the shell."""
    if not _LISTS.search(text):
        return ""
    line = _Line(cwd)
    collections.deque(_commands_run(before, line), 0)
    here = line.cwd
    line.learn(_scan_commands(before + "\n" + text))
    line.cwd = here
    stages = [w for w, _ in _commands_run(text, line)]
    name = next(iter(_names_handed_on(stages, line)), "")
    return re.sub(r"[^\w./@:+-]", "?", name)


_LISTS = re.compile(r"\b(?:ls|find|echo|printf)\b")
_LAST_STATEMENT = re.compile(r"[;\n(]|(?<!>)&(?!\d)|\b(?:do|then|else)\b")
_TAKEN_FROM = re.compile(r"\$\(([^()`]*)\)|`([^`]*)`")
_READ_LOOP = re.compile(r"\bwhile\s+(?:IFS=(?:\$?'[^']*'|\"[^\"]*\"|\S*)\s+)?read\b((?:[ \t]+(?:-\w+|''|\"\"|\w+))*)\s*(?:;|\n)\s*do\b(.*?)\bdone\b"
                        r"(?:\s*<\s*<\(([^()]*)\)|\s*<<<\s*\"?([^\s\"]+)\"?)?", re.S)


def _listings_filled_in(subject, cwd):
    """`subject` with the name of a saved answer where it takes one from a listing: `$(ls d)`, and the variable of
    `ls d | while read f; do …; done`. The rail then reads the command as if that name was written there."""
    if not _LISTS.search(subject):
        return subject
    at = 0
    for _ in range(_PATTERNS):
        m = _TAKEN_FROM.search(subject, at)
        if not m:
            break
        name = _listing(m[1] or m[2] or "", subject[:m.start()], cwd)
        subject, at = (subject[:m.start()] + name + subject[m.end():], 0) if name else (subject, m.start() + 2 if m[1] is not None else m.end())
    at = 0
    for _ in range(_PATTERNS):
        m = _READ_LOOP.search(subject, at)
        if not m:
            break
        before, name = subject[:m.start()], ""
        if m[3] or m[4]:
            name = _listing(m[3], before, cwd) if m[3] else m[4] if _SAVED_ANSWER.search(m[4]) or "brain_read" in m[4] else ""
        elif before.rstrip().endswith("|"):
            starts = [x.end() for x in _LAST_STATEMENT.finditer(before.rstrip())]
            start = starts[-1] if starts else 0
            name = _listing(before.rstrip()[start:-1], before[:start], cwd)
        body = m[2]
        for one in re.findall(r"(?<=\s)[A-Za-z_]\w*", m[1]) if name else ():
            body = re.sub(rf"\$\{{{one}\}}|\${one}\b", lambda _: name, body)
        if name:
            before = re.sub(r"\|\s*$", "", before)
            subject = f"{before};{body};{subject[m.end():]}"
        at = len(before) + 1
    return subject


def _handed_over(subject, cwd):
    """The folders and files with a saved answer that this call hands a program when it starts it: as an argument, in a
    variable, or by name on its stdin."""
    found, given, line = [], [], _Line(cwd)
    for w, words in _commands_run(subject, line):
        plain = _redirects(w)[0]
        prog = os.path.basename(plain[0]) if plain else ""
        before = words[:len(words) - len(_strip_wrappers(words))]
        if prog in ("export", "declare", "typeset"):
            given += plain[1:]
        if not (_PYTHON.fullmatch(prog) or prog in _NODES or prog in ("npx", "bunx") or plain and "/" in plain[0]):
            continue
        pipe, stage = [], words.source
        while stage is not None and len(pipe) < _PATTERNS:
            pipe.insert(0, line.fill(_strip_wrappers(stage) or [""])[0])
            stage = stage.source
        for one in _names_handed_on(pipe, line):
            found += _saved_answers(one, line.cwd)
        outer = words.outer                            # `DIR=d bash -c 'node x.js'`
        while outer is not None:
            before, outer = [*before, *(x for x in outer if _ASSIGNMENT.match(x))], outer.outer
        for word in [*plain[1:], *(x for b in before for x in line.fill([b])[0]), *given]:
            for value in {word, word.partition("=")[2]} - {""}:
                full = line.place(value) if len(value) < _PY_TEXT and "\n" not in value else None
                if full and full.startswith("/") and "/.claude" in full:
                    found += [full] if _saved_answer(full, line.cwd) or _saved_answer(full + "/**", line.cwd) else []
    return _each(found)


def _shell_reads(subject, cwd):
    """(path as a pattern, the folder it is seen from) of each file a command in `subject` prints, copies or hands to a
    program. Listing names, sizes or counts reads none."""
    line = _Line(cwd)
    for w, words in _commands_run(subject, line):
        plain = _redirects(w)[0]
        prog, args = os.path.basename(plain[0]) if plain else "", plain[1:]
        names = [a for a in args if not a.startswith("-")]
        searches = prog.endswith("grep") or prog in ("rg", "ag")
        if any("brain_read" in a and re.match(r"--exclude|!|--i?glob=!|-g!", a) for a in args):
            continue                                   # it leaves them out
        if prog in _PRINTERS or prog in _PASSED_THROUGH:
            if searches and any(_COUNTS_OR_NAMES.fullmatch(a) for a in args):
                continue
            names = _files_read(w, line)
            if prog in ("rg", "ag") or searches and any(re.match(r"-(?!-)\w*[rR]|--(?:dereference-)?recursive$", a) for a in args):
                only = [b for a, b in zip(args, args[1:]) if a in ("-g", "--glob")]
                only += [a.partition("=")[2] for a in args if re.match(r"--(?:include|i?glob)=", a)]
                names = [p for a in names for p in (a, *(f"{a}/**/{one}" for one in only or ["*"]))]
        elif prog in _COPIERS:
            names = [p for a in (names if prog in ("tar", "zip") else names[:-1]) for p in (a, a + "/**")]
        elif not (_PYTHON.fullmatch(prog) or prog in _NODES or prog in _SHELL_NAMES or prog == "ruby"):
            continue
        before = words[:len(words) - len(_strip_wrappers(words))]
        if words.source and "xargs" in before:
            names = names + _listed_by(_strip_wrappers(words.source))
        if "{}" in args:                               # `find … -exec cat {} +`
            names = names + _listed_by(_strip_wrappers(words))
        for name in names:
            full = line.place(name)
            if full and full.startswith("/"):
                yield full, line.cwd


def answer_read(subject, cwd):
    """The saved answer a shell command reads by a wildcard, a folder, or a name seen from where it is; "" for none."""
    if not _MAY_REACH_ONE.search(subject + (cwd or "")):
        return ""
    try:
        subject = _listings_filled_in(subject, cwd)
        return next(filter(None, (_saved_answer(path, folder) for path, folder in _shell_reads(subject, cwd))), "")
    except (RecursionError, ValueError, IndexError):   # nested past reading: the other rails still read it
        return ""


def _python_reads(source):
    """([path], [folder it changes to], [command]) that a Python program reads or runs, as patterns."""
    import ast
    nodes = _python_nodes(source)
    names = {"open": "open", **_python_imports(nodes)}
    takes = {n.name: [a.arg for a in n.args.args if a.arg not in ("self", "cls")] for n in nodes
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    given = collections.defaultdict(list)              # name -> [(how, node)]: it "is" that, is one "of" it, "holds" it, …

    def dotted(node):
        if isinstance(node, ast.Name):
            return names.get(node.id, "" if node.id in given else node.id)
        base = dotted(node.value) if isinstance(node, ast.Attribute) else ""
        return base and f"{base}.{node.attr}"

    def method_of(node):
        return node.func.attr if isinstance(node.func, ast.Attribute) else ""

    def bind(target, how, node):
        if isinstance(target, ast.Name):
            given[target.id].append((how, node))
        elif isinstance(target, (ast.Tuple, ast.List)):
            walks = isinstance(node, ast.Call) and method_of(node) == "walk"
            for k, one in enumerate(target.elts):
                bind(one, "" if walks and k or how != "of" else "below" if walks else how, node)

    for n in nodes:
        if isinstance(n, ast.Assign):
            for target in n.targets:
                bind(target, "is", n.value)
        elif isinstance(n, (ast.AnnAssign, ast.NamedExpr)) and n.value is not None:
            bind(n.target, "is", n.value)
        elif isinstance(n, (ast.For, ast.AsyncFor, ast.comprehension)):
            bind(n.target, "of", n.iter)
        elif isinstance(n, ast.withitem) and n.optional_vars is not None:
            bind(n.optional_vars, "is", n.context_expr)
        elif isinstance(n, ast.Call):
            called = n.func.id if isinstance(n.func, ast.Name) else method_of(n)
            for name, value in [*zip(takes.get(called, ()), n.args), *((k.arg, k.value) for k in n.keywords if k.arg in takes.get(called, ()))]:
                given[name].append(("is", value))
            if called in ("map", "imap", "imap_unordered", "submit") and len(n.args) > 1 and isinstance(n.args[0], ast.Name):
                for name in takes.get(n.args[0].id, ())[:1]:
                    given[name].append(("is" if called == "submit" else "of", n.args[1]))
            if called in ("append", "add", "extend") and n.args and isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name):
                given[n.func.value.id].append(("adds" if called == "extend" else "holds", n.args[0]))

    def text(node):
        return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None

    known = {}

    def named(name, depth, element):
        """What the variable `name` can be, or what one `element` of it can be."""
        key = (name, depth, element)
        if key not in known:
            ways = {"is": items, "adds": items, "holds": paths} if element else {"is": paths, "of": items}
            out = []
            for how, node in given.get(name, ()):
                if how in ways:
                    out += ways[how](node, depth + 1)
                elif how == "below" and not element:   # the folder `os.walk` is in
                    top = node.args[0] if node.args else node.func.value
                    out += _joined([paths(top, depth + 1), [_ANY_BELOW]])
            known[key] = _each(out) or [_ANY]
        return known[key]

    def paths(node, depth=0):
        """The paths `node` can be."""
        _PythonTime.check()
        if depth > 7 or node is None:
            return [_ANY]
        if isinstance(node, ast.Name):
            return named(node.id, depth, False)
        if isinstance(node, (ast.Await, ast.Starred, ast.NamedExpr)):
            return paths(node.value, depth)
        if isinstance(node, (ast.IfExp, ast.BoolOp)):
            return _each(p for one in ([node.body, node.orelse] if isinstance(node, ast.IfExp) else node.values) for p in paths(one, depth))
        if isinstance(node, ast.JoinedStr):
            return _joined([paths(v.value if isinstance(v, ast.FormattedValue) else v, depth) for v in node.values], True) or [_ANY]
        if isinstance(node, ast.BinOp):
            if isinstance(node.op, ast.Mod):
                return _each(re.sub(r"%(?:\(\w+\))?[-\d.]*[srd]", _ANY, p) for p in paths(node.left, depth))
            return _joined([paths(node.left, depth), paths(node.right, depth)], not isinstance(node.op, ast.Div))
        if isinstance(node, ast.Subscript):
            if dotted(node.value) == "os.environ":
                return ["~"] if text(node.slice) == "HOME" else [_ANY]
            return items(node.value, depth)
        if isinstance(node, ast.Attribute):
            do = {"path": str, "name": os.path.basename, "parent": os.path.dirname}.get(node.attr)
            return do and _each(map(do, paths(node.value, depth))) or [_ANY]
        if not isinstance(node, ast.Call):
            return [text(node) or _ANY]
        name, args, method = dotted(node.func), node.args, method_of(node)
        if name in ("pathlib.Path.home", "os.getcwd", "pathlib.Path.cwd"):
            return ["~" if name.endswith("home") else "."]
        if name in ("os.getenv", "os.environ.get") and args and text(args[0]) == "HOME":
            return ["~"]
        if name in ("pathlib.Path", "pathlib.PurePath", "pathlib.PosixPath", "str", "os.fspath") or re.fullmatch(
                r"os\.path\.(?:join|expanduser|expandvars|abspath|realpath|normpath)", name):
            return _joined([paths(a, depth) for a in args]) or ["."]
        if name in ("max", "min", "next", "random.choice"):
            return items(args[0] if args else None, depth)
        if method in ("expanduser", "resolve", "absolute", "as_posix", "strip", "rstrip"):
            return paths(node.func.value, depth)
        if method == "joinpath":
            return _joined([paths(a, depth) for a in (node.func.value, *args)])
        if method == "format":
            return _each(re.sub(r"\{[^{}]*\}", _ANY, p) for p in paths(node.func.value, depth))
        return items(node.func.value, depth) if method in ("pop", "popleft") else [_ANY]

    def items(node, depth=0):
        """The paths each element of `node` can be."""
        _PythonTime.check()
        if depth > 7 or node is None:
            return [_ANY]
        if isinstance(node, ast.Name):
            return named(node.id, depth, True)
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            return _each(p for one in node.elts[:_PATTERNS]
                         for p in (items(one.value, depth) if isinstance(one, ast.Starred) else paths(one, depth)))
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            return paths(node.elt, depth + 1)
        if isinstance(node, ast.Subscript):
            return items(node.value, depth)
        if isinstance(node, ast.BinOp):
            return _each(items(node.left, depth) + items(node.right, depth))
        if not isinstance(node, ast.Call):
            return [_ANY]
        name, args, method = dotted(node.func), node.args, method_of(node)
        if name in ("glob.glob", "glob.iglob"):
            root = [paths(k.value, depth) for k in node.keywords if k.arg == "root_dir"]
            return _joined([*root, paths(args[0] if args else None, depth)])
        if method in ("glob", "rglob") and args:
            return _joined([paths(node.func.value, depth), *([["**"]] if method == "rglob" else []), paths(args[0], depth)])
        if name == "os.scandir" or method == "iterdir":
            return _joined([paths(node.func.value if method == "iterdir" else args[0], depth) if args or method == "iterdir" else ["."], [_ANY]])
        if name in ("sorted", "list", "tuple", "set", "reversed", "iter", "enumerate", "itertools.islice", "tqdm.tqdm"):
            return items(args[0] if args else None, depth)
        if name in ("zip", "filter", "map", "itertools.chain"):
            return _each(p for a in args for p in items(a, depth))
        return [_ANY]

    read, moved, run = [], [], []
    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        name, args, method = dotted(node.func), node.args, method_of(node)
        first = args[0] if args else next((k.value for k in node.keywords if k.arg in ("file", "src", "args", "path", "files")), None)
        by_name = name in ("open", "io.open", "codecs.open", "gzip.open", "os.open")
        if by_name or method == "open":
            mode = (args[1:2] if by_name else args[:1]) or [k.value for k in node.keywords if k.arg == "mode"]
            mode = text(mode[0]) or "" if mode else ""
            if not re.search("[wax]", mode) or "+" in mode:
                read += paths(first if by_name else node.func.value)
        elif method in ("read_text", "read_bytes"):
            read += paths(node.func.value)
        elif first is None:
            continue
        elif name in _PY_RUNNERS:
            whole = isinstance(first, (ast.List, ast.Tuple))
            run += _joined([[p + " " for p in paths(one)] for one in first.elts], True) if whole else paths(first)
        elif name == "os.chdir":
            moved += paths(first)
        elif name in ("shutil.copy", "shutil.copy2", "shutil.copyfile", "shutil.move", "linecache.getlines", "linecache.getline"):
            read += paths(first)
        elif name == "shutil.copytree":
            read += _joined([paths(first), [_ANY_BELOW]])
        elif name in ("fileinput.input", "fileinput.FileInput"):
            read += paths(first) + items(first)
    return read, moved, run


_JS_TEXT = re.compile(r"//[^\n]*|/\*.*?\*/|\"(?:[^\"\\\n]|\\.)*\"|'(?:[^'\\\n]|\\.)*'|`(?:[^`\\]|\\.)*`", re.S)
_JS_HELD = re.compile("\2(\\d+)\2")
_JS_SET = re.compile(r"(?<![\w$.])([\w$]+)(?:\s*:\s*[\w<>\[\]|. ]+?)?\s*=(?![=>])\s*")
_JS_FUNCTION = re.compile(r"\bfunction\s*\*?\s*([\w$]+)\s*\(([^()]*)\)"
                          r"|(?<![\w$.])([\w$]+)\s*=\s*(?:async\s*)?(?:\(([^()]*)\)[^=\n;(]*|([\w$]+)\s*)=>")
_JS_EACH = re.compile(r"\.(?:forEach|map|flatMap|filter|find|some|every)\(\s*(?:async\s*)?(?:function\s*[\w$]*\s*)?\(?\s*([\w$]+)")
_JS_READS = re.compile(r"(?<![\w$])(readFileSync|readFile|createReadStream|openSync|copyFileSync|copyFile|renameSync|"
                       r"readTextFileSync|readTextFile|openAsBlob|cpSync|readJsonSync|readJson|(?<=Bun\.)file|"
                       r"(?:(?<=fs\.)|(?<=promises\.))(?:open|cp|rename))\s*\(")
_JS_RUNS = re.compile(r"(?<![\w$])(?:execSync|spawnSync|spawn|execFileSync|execFile)\s*\(|(?<![\w$.])(?:(?:child_process|cp|childProcess)\.)?exec\s*\(")
_JS_KNOWN = (r"(readFileSync|readFile|createReadStream|openSync|copyFileSync|copyFile|execSync|exec|spawnSync|spawn|execFileSync|execFile|"
             r"readdirSync|readdir|globSync|glob|join|resolve|homedir)")
#: `import { a as b }`, `const { a: b } = …`, `const b = fs.a;`, `const b = promisify(a)`
_JS_RENAMED = re.compile(rf"(?<![\w$.]){_JS_KNOWN}\s*(?:\bas\b|:)\s*([\w$]+)(?=\s*[,}}])"
                         rf"|(?<![\w$.])([\w$]+)\s*=\s*(?:(?:[\w$]+\.)?promisify\(\s*)?(?:[\w$]+\.)*{_JS_KNOWN}\s*\)?\s*(?=[;,\n]|$)")
_JS_LISTS = re.compile(r"(?<![\w$])(?:readdirSync|readdir|opendirSync|opendir)\s*\(")
_JS_ONE_OF = frozenset({"at", "pop", "shift", "find"})
_JS_SAME_ITEMS = frozenset({"filter", "sort", "toSorted", "slice", "reverse", "concat", "flat"})
_JS_BRACKET = r"[()\[\]{}]"


def _js_close(text, start):
    """Where the bracket opened just before `start` closes."""
    depth = 1
    for m in re.compile(_JS_BRACKET).finditer(text, start):
        depth += 1 if m[0] in "([{" else -1
        if not depth:
            return m.start()
    return len(text)


def _js_split(text, marks=","):
    """`text` at each of `marks` (a pattern) that is in no bracket."""
    parts, depth, last = [], 0, 0
    for m in re.finditer(f"{_JS_BRACKET}|{marks}", text):
        if m[0] in "([{":
            depth += 1
        elif m[0] in ")]}":
            depth -= 1
        elif not depth:
            parts.append(text[last:m.start()])
            last = m.end()
    return [p.strip() for p in [*parts, text[last:]]]


def _js_value(text, start):
    """The expression that begins at `start`: up to a `;`, a `,`, the bracket it is in, or a line that does not go on."""
    depth = 0
    for m in re.compile(_JS_BRACKET + r"|[;,\n]").finditer(text, start):
        if m[0] in "([{":
            depth += 1
        elif m[0] in ")]}":
            depth -= 1
            if depth < 0:
                return text[start:m.start()]
        elif not depth:
            so_far = text[start:m.start()].rstrip()
            goes_on = not so_far or so_far[-1] in "+=(,?:&|" or re.match(r"\s*[.+?:&|]", text[m.end():m.end() + 200])
            if m[0] != "\n" or not goes_on:
                return so_far
    return text[start:]


def _node_reads(source):
    """The same for a JavaScript or TypeScript program. No parser for it comes with Python: its strings are taken out
    first, then assignments, loops, callbacks and functions are followed. What that does not follow is `_ANY`."""
    held = []

    def hold(m):
        if m[0][:2] in ("//", "/*"):
            return " "
        held.append(m[0])
        return f"\2{len(held) - 1}\2"

    code = _JS_TEXT.sub(hold, source)
    called_so = {m[2] or m[3]: m[1] or m[4] for m in itertools.islice(_JS_RENAMED.finditer(code), _PATTERNS)}
    for name in [name for name, known in called_so.items() if name != known]:
        code = re.sub(rf"(?<![\w$.]){re.escape(name)}(?=\s*\()", lambda _: called_so[name], code)

    def args_at(end):
        return _js_split(code[end:_js_close(code, end)])

    given = collections.defaultdict(list)              # name -> [(how, expression)], as in `_python_reads`
    for m in _JS_SET.finditer(code):
        given[m[1]].append(("is", _js_value(code, m.end())))
    for m in re.finditer(r"\bfor\s*(?:await\s*)?\(\s*(?:const|let|var)\s+([\w$]+)\s+of\s+", code):
        given[m[1]].append(("of", code[m.end():_js_close(code, m.end())]))
    for m in re.finditer(r"(?<![\w$.])([\w$]+)\.push\(", code):
        given[m[1]] += [("adds", one[3:]) if one.startswith("...") else ("holds", one) for one in args_at(m.end())]
    for m in _JS_FUNCTION.finditer(code):
        name = m[1] or m[3]
        takes = [re.split(r"[:=?]", one)[0].strip() for one in (m[2] or m[4] or m[5] or "").split(",")]
        for call in itertools.islice(re.finditer(rf"(?<![\w$.]){re.escape(name)}\(", code), _PATTERNS):
            if not re.search(r"\bfunction\s*\*?\s*$", code[max(0, call.start() - 20):call.start()]):
                for one, value in zip(takes, args_at(call.end())):
                    given[one].append(("is", value))
    for m in _JS_EACH.finditer(code):                  # `files.map(f => …)`: what stands before the dot
        at, depth = m.start(), 0
        while at > 0 and (depth or re.match(r"[\w$.)\]\2]", code[at - 1])):
            at -= 1
            depth += (code[at] in ")]}") - (code[at] in "([{")
            if depth < 0:
                at += 1
                break
        given[m[1]].append(("of", code[at:m.start()]))
    listed = [args_at(m.end())[0] for m in _JS_LISTS.finditer(code)]
    known = {}

    def text(word, depth):
        if word[0] != "`":
            return [_unescaped(word[1:-1])]
        parts, last = [], 1
        for m in re.finditer(r"\$\{([^{}]*)\}", word):
            parts += [[word[last:m.start()]], paths(_JS_TEXT.sub(hold, m[1]), depth + 1)]
            last = m.end()
        return _joined([*parts, [word[last:-1]]], True) or [_ANY]

    def named(name, depth, element):
        key = (name, depth, element)
        if key not in known:
            ways = {"is": items, "adds": items, "holds": paths} if element else {"is": paths, "of": items}
            known[key] = [_ANY]
            known[key] = _each(p for how, value in given.get(name, ()) if how in ways for p in ways[how](value, depth + 1)) or [_ANY]
        return known[key]

    def bare(value):
        value = re.sub(r"^(?:await\s+|new\s+)+|(?:\s+as\s+[\w.\[\]]+|!)$", "", value.strip())
        return bare(value[1:-1]) if value.startswith("(") and _js_close(value, 1) == len(value) - 1 else value

    def called(value):
        """(what is called, its arguments, on what) when `value` is one call."""
        for m in re.finditer(r"([\w$]+)\s*\(", value) if value.endswith(")") else ():
            if _js_close(value, m.end()) == len(value) - 1:
                return m[1], _js_split(value[m.end():-1]), value[:m.start()].rstrip("?. \n")
        return "", [], ""

    def paths(value, depth=0):
        """The paths an expression can be."""
        _PythonTime.check()
        value = bare(value)
        if depth > 7 or not value:
            return [_ANY]
        for marks, together in ((r"\|\||\?\?", False), (r"\+", True)):
            parts = _js_split(value, marks)
            if len(parts) > 1:
                each = [paths(one, depth) for one in parts]
                return _joined(each, True) if together else _each(p for one in each for p in one)
        m = _JS_HELD.fullmatch(value)
        if m:
            return text(held[int(m[1])], depth)
        if re.fullmatch(r"[\w$]+", value):
            return ["."] if value == "__dirname" else named(value, depth, False)
        if value == "process.env.HOME":
            return ["~"]
        if re.search(r"\.(?:parentPath|path)$", value) and listed:
            return _joined([[p for one in listed for p in paths(one, depth + 1)], [_ANY_BELOW]])
        name, args, on = called(value)
        if name in ("join", "resolve", "normalize", "String") and (args[0] or name != "normalize"):
            return _joined([paths(a, depth) for a in args])
        if name in ("homedir", "cwd"):
            return ["~" if name == "homedir" else "."]
        if name in ("toString", "trim"):
            return paths(on, depth)
        if name in _JS_ONE_OF:
            return items(on, depth)
        m = re.fullmatch(r"(.+)\[[^\[\]]*\]", value, re.S)
        return items(m[1], depth) if m else [_ANY]

    def items(value, depth=0):
        """The paths each element of an expression can be."""
        _PythonTime.check()
        value = bare(value)
        if depth > 7 or not value:
            return [_ANY]
        if re.fullmatch(r"[\w$]+", value):
            return named(value, depth, True)
        if value.startswith("[") and _js_close(value, 1) == len(value) - 1:
            return _each(p for one in _js_split(value[1:-1]) for p in (items(one[3:], depth) if one.startswith("...") else paths(one, depth)))
        name, args, on = called(value)
        if name in ("readdirSync", "readdir"):
            return [_ANY_BELOW if "recursive" in " ".join(args[1:]) else _ANY]
        if name in ("globSync", "glob", "sync", "fg", "globby", "fastGlob"):
            root = re.search(r"\bcwd\s*:\s*([^,}]+)", " ".join(args[1:]))
            return _joined([*([paths(root[1], depth)] if root else []), (items if args[0].startswith("[") else paths)(args[0], depth)])
        if name in ("map", "flatMap"):
            body = args[0].partition("=>")[2].strip()
            return paths(body, depth + 1) if body and not body.startswith("{") else [_ANY]
        return items(args[0], depth) if name == "from" else items(on, depth) if name in _JS_SAME_ITEMS else [_ANY]

    read, moved, run = [], [], []
    for m in _JS_READS.finditer(code):
        found = paths(args_at(m.end())[0])
        read += found + (_joined([found, [_ANY_BELOW]]) if m[1] in ("cp", "cpSync") else [])
    for m in _JS_RUNS.finditer(code):
        args = args_at(m.end())
        words = _js_split(args[1][1:-1]) if args[1:] and args[1].startswith("[") else []
        run += _joined([[p + " " for p in paths(args[0])],      # one with a space in it is one word: `sh -c 'cat x'`
                        *([shlex.quote(p) + " " if re.search(r"\s", p) else p + " " for p in paths(one)] for one in words)], True)
    for m in re.finditer(r"\bprocess\.chdir\(", code):
        moved += paths(args_at(m.end())[0])
    return read, moved, run


@_in_time("")
def _program_reads_answer(source, cwd, by, handed=()):
    """The saved answer a program (`by`: "python" or "node") reads, "" when none is known. `handed`: what the call that
    starts it hands over, which is then what the program does not say itself."""
    if not handed and not _MAY_REACH_ONE.search(source + (cwd or "")):
        return ""
    read, moved, run = (_python_reads if by == "python" else _node_reads)(source)
    if handed:
        read = read + [q for p in read if p and not _known_start(p) for one in handed
                       for q in ((one + p[1:],) if "/" in p else (one, one + "/**"))]
        run = run + [_wild(p.replace(_ANY, q)) for p in run if _known_start(p) and _ANY in p for one in handed for q in (one, one + "/*")]
    folders = [cwd, *(os.path.join(cwd or "/", os.path.expanduser(p)) for p in _each(moved) if _known_start(p) and _wild(p) == p)]
    return next(filter(None, itertools.chain(
        (_saved_answer(p, folder) for folder in folders for p in _each(read)),
        (answer_read(_wild(p), folder) for folder in folders for p in _each(run) if _known_start(p)))), "")


def _node_file(args):
    """The file `node <args>` runs, "" for none."""
    args = list(args)
    while args and (args[0].startswith("-") or args[0] in ("run", "watch")):
        flag = args.pop(0)
        if flag == "-":
            return ""
        del args[:flag in ("-r", "--require", "--import", "--loader", "--experimental-loader", "-C", "--conditions", "--env-file", "--tsconfig")]
    return args[0] if args else ""


def _as_committed(path):
    """Is this file in a git repository, exactly as committed there, by a commit a remote has? One that is only here can be
    this session's own, made a moment ago to have the file trusted."""
    folder, name = os.path.split(path)
    return bool(_git_run(["ls-files", "--", name], folder)) and not _git_run(["status", "--porcelain", "--", name], folder) \
        and not _git_run(["log", "-1", "--format=%H", "HEAD", "--not", "--remotes", "--", name], folder)


def _released(path, root=os.path.dirname(os.path.dirname(os.path.realpath(__file__)))):
    """Is this one of the scripts of the plugin this guard ships in? Reviewed and released with the guard itself, but
    installed in no repository. Whoever could change it there could change the guard."""
    return os.path.realpath(path).startswith(root + os.sep)


def _installed(path):
    """Is this a file of an installed plugin? An agent's own tools run from there, in no repository: some list processes
    to find a session and print its id only. For Python files alone, which nobody read before."""
    return os.path.realpath(path).startswith(os.path.join(os.path.realpath(os.path.expanduser("~/.claude/plugins/cache")), ""))


def _from_a_file(path, why):
    if path.startswith(_TYPED):
        return f"BLOCKED: {path} runs a command, or opens a file, that is refused, so it is refused from there as well:\n{why}"
    return (f"BLOCKED: {path} holds a command that is refused, so it is refused from a file as well. Change "
            f"the script, or use the way named here:\n{why}")


def script_refusal(cfg, repo_dir, payload, slug, name, agent, subject, cwd):
    """Why a script this call runs is refused: the first rail its own text meets, or None."""
    seen = payload.get(_IN_SCRIPT) or ()
    if len(seen) >= _SCRIPT_DEPTH:
        return None
    try:
        scripts = _scripts_run(subject, cwd, seen[-1] if seen else "")
    except (RecursionError, ValueError, IndexError):
        return None
    handed = None
    for path, text, by, home in scripts:
        if path in seen:
            continue
        on_disk = text is None
        if on_disk:
            try:
                if not os.path.isfile(path) or os.path.getsize(path) > _SCRIPT_BYTES:
                    continue
                with open(path, encoding="utf-8", errors="replace") as f:
                    text = f.read()
            except OSError:
                continue
        by = by or ("shell" if _a_shell_runs(text) else "python" if _python_runs(text) else "node" if _NODE_RUNS.match(text) else "")
        if not by or on_disk and (_released(path) or by in ("python", "node", "pytest") and _installed(path)):
            continue
        if handed is None:
            handed = _handed_over(subject, cwd) if on_shared_runner() and _MAY_REACH_ONE.search(subject + (cwd or "")) else []
        committed = on_disk and _as_committed(path)
        if committed and not handed:
            continue
        for tool, given in [("Bash", {"command": f"HOME={shlex.quote(home)}\n{text}" if home else text})] if by == "shell" else _python_calls(text, cwd) if by == "python" \
                else _calls_in_text(text, path[len(_TYPED):]) if path.startswith(_TYPED) else []:
            if committed or by == "python" and _PythonTime.over():
                break
            inner = {**payload, "tool_name": tool, "tool_input": given, "permission_mode": "default",
                     "cwd": cwd, _IN_SCRIPT: (*seen, path)}
            code, _, err = _evaluate(cfg, repo_dir, inner, slug, name, agent)
            if code == 2:
                return _from_a_file(path, err)
        answer = on_shared_runner() and by in ("python", "node") and _program_reads_answer(text, cwd, by, handed)
        if answer:
            inner = {**payload, "tool_name": "Read", "tool_input": {"file_path": answer}, _IN_SCRIPT: (*seen, path)}
            code, _, err = _evaluate(cfg, repo_dir, inner, slug, name, agent)
            if code == 2:
                return _from_a_file(path, err)
        if committed:                                  # reviewed, but not for what this call hands it
            continue
        err = _python_refusal(text, cwd, agent and by == "python") if by in ("python", "pytest") and not path.startswith(_TYPED) else ""
        if err:
            return _from_a_file(path, err + "\n")
    return None


def _with_input(tool_input):
    """The call runs with `tool_input`. No permissionDecision: every permission rule still judges the command."""
    return 0, json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "updatedInput": tool_input}}), ""


#: `canopy long -- <command>` runs the command apart from the call (src/orchestrator/long_cli.py).
_LONG = re.compile(r"(?<![^\s;&|(){}])(?:\S*/)?canopy\s+long(?:\s+--(?:limit|seconds)[= ]\s*\d+|\s+--(?=\s))*(?=\s)")



def _apart(subject, cwd):
    """(command, its folder) of what each `canopy long` in `subject` runs. However it is spelled: the command itself asks
    these rails again, about the words it was given (`_refusal` there)."""
    if "long" not in subject:
        return []
    plain = _LONG.sub("", subject)          # in its place, so that what the rest of the call sets is known
    found = [(plain, cwd)] if plain != subject else []
    line = _Line(cwd)
    for w, _ in _commands_run(subject, line):
        k = 2 if [os.path.basename(w[0]), *w[1:2]] == ["uv", "run"] else 0
        k = next((i for i in range(k, len(w) if k else 1) if os.path.basename(w[i]) == "canopy"), None)
        if k is None or w[k + 1:k + 2] != ["long"]:
            continue
        rest = _redirects(w[k + 2:])[0]
        while rest and rest[0].startswith("-"):
            option = rest.pop(0)
            if option == "--":
                break
            del rest[:option in ("--limit", "--seconds", "--ask", "--stop")]
        if rest:
            found.append((shlex.join(rest), line.cwd if line.cwd and os.path.isdir(line.cwd) else cwd))
    return found


def _evaluate(cfg, repo_dir, payload, slug, name, agent=True):
    if not payload.get(_IN_SCRIPT):
        _PythonTime.until = None
    tool_name = payload.get("tool_name", "")
    if tool_name == "Monitor" and isinstance((payload.get("tool_input") or {}).get("command"), str):
        tool_name = "Bash"                             # it runs its command in the same shell
        payload = {**payload, "tool_name": tool_name}
    shared = on_shared_runner()
    if not agent and tool_name in READ_TOOLS and not shared:
        return 0, "", ""
    subject = subject_for(tool_name, payload.get("tool_input"))
    cwd = payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR", "")

    for alone, folder in _apart(subject, cwd) if tool_name in SHELL_TOOLS else ():
        # What it runs, as if it stood there by itself. No corrections (another mode has none): they would be lost.
        code, out, err = _evaluate(cfg, repo_dir, {**payload, "permission_mode": "default", "cwd": folder,
                                                   "tool_input": {**payload["tool_input"], "command": alone}}, slug, name, agent)
        if code or "permissionDecision" in out:
            return code, out, err

    rails = baseline_rails(cfg, slug, agent=agent)
    if rails is None and tool_name not in FAIL_OPEN_TOOLS:
        # channels are mounted but the fleet baseline is unreadable — fail CLOSED, with the fix.
        return 2, "", (
            "BLOCKED (fail closed): " + slug + "'s config/gating.json mounts channels but the "
            "canopy fleet gating baseline (agent-core/gating-baseline.json) is unreadable. "
            "Fix: run /canopy:update (or `uv tool install canopy` / check "
            "~/.claude/plugins/installed_plugins.json), then retry.\n")

    baseline = rails or []
    stand_ins = _stand_ins(subject) if tool_name in SHELL_TOOLS else ""
    for i, rule in enumerate(baseline + cfg.get("deny", [])):
        if rule.get("requires_path") and not (repo_dir and os.path.exists(
            os.path.join(repo_dir, rule["requires_path"])
        )):
            continue
        if rule.get("shared_runner_only") and not shared:
            continue
        if rule.get("zsh_only") and payload.get(_IN_SCRIPT):    # a script names its own shell
            continue
        if matches(rule, tool_name, subject) or (stand_ins and matches(rule, tool_name, stand_ins)):
            hint = ""
            if i >= len(baseline):
                passes, hint = own_files_only(rule, tool_name, subject, payload, [
                    r for r in baseline if shared or not r.get("shared_runner_only")])
                if not passes and not hint:
                    passes, hint = own_scratch_worktree(rule, tool_name, subject, payload)
                if passes:
                    continue
            command = without_dropped(rule, tool_name, payload, subject) \
                or (removal_in_full(rule, tool_name, payload, subject) if i >= len(baseline) else None)
            corrected = command and _run_corrected(cfg, repo_dir, payload, slug, name, agent, command)
            if corrected:
                return corrected
            if "put" in rule:    # it swaps one command for another that does the same: never a reason to refuse
                continue
            msg = rule.get("message") or ("BLOCKED by " + slug + " gating policy (deny rule).")
            not_there = own_file_not_there(rule, tool_name, subject, payload) if i >= len(baseline) else ""
            if not_there:
                msg, hint = not_there, ""
            if tool_name in SHELL_TOOLS and len(_statements(subject)) > 1:
                hint += "\nNone of the commands in this call ran."
            return 2, "", msg.rstrip() + hint + "\n"

    if not payload.get(_IN_SCRIPT) or tool_name in SHELL_TOOLS:     # a file a script opens is not printed by that
        refusal = code_rails_refusal(tool_name, payload.get("tool_input"), subject, cwd, agent)
        if refusal:
            return 2, "", refusal + "\n"

    answer = shared and tool_name in SHELL_TOOLS and (answer_read(subject, cwd) or answer_read(
        _written_out(tool_name, subject, own_folders(payload)), cwd))
    if answer:
        code, _, err = _evaluate(cfg, repo_dir, {**payload, "tool_name": "Read", "tool_input": {"file_path": answer}}, slug, name, agent)
        if code == 2:
            return 2, "", err

    if tool_name in SHELL_TOOLS:
        refusal = script_refusal(cfg, repo_dir, payload, slug, name, agent, subject, cwd)
        if refusal:
            return 2, "", refusal

    # The own-repo rail needs facts a regex cannot hold (who is asking, which repo is the
    # agent's own), so it is code, not a rule. After the rules: a forged-envelope attempt is
    # refused by its own baseline rail first.
    if agent and tool_name in SHELL_TOOLS:
        refusal = own_repo_refusal(subject, payload, slug, repo_dir)
        if refusal:
            return 2, "", refusal.rstrip() + "\n"
        # Typed commands only: a landing script has its own steps between its push and its merge.
        refusal = "" if payload.get(_IN_SCRIPT) else merge_right_after_push_refusal(subject, cwd)
        if refusal:
            return 2, "", refusal.rstrip() + "\n"
        refusal = merge_before_checks_refusal(subject, cwd)
        if refusal:
            return 2, "", refusal.rstrip() + "\n"
        refusal = requester_address_refusal(subject, cwd)
        if refusal:
            return 2, "", refusal.rstrip() + "\n"
        refusal = closes_a_pr_refusal(subject, cwd)
        if refusal:
            return 2, "", refusal.rstrip() + "\n"
        refusal = pr_create_refusal(subject, cwd)
        if refusal:
            filled = with_head(tool_name, payload, subject)
            if filled is None or any(matches(rule, tool_name, subject) for rule in cfg.get("approve", [])):
                return 2, "", refusal.rstrip() + "\n"
            return _with_input(with_tests_noted(tool_name, payload, subject, filled))
        # A directory made or named as the command runs: the clone is looked at then.
        if not any(matches(rule, tool_name, subject) for rule in cfg.get("approve", [])):
            filled = with_head(tool_name, payload, subject) \
                if any(where is None for _, where in _headless_pr_creates(subject, cwd)) else None
            filled = with_tests_noted(tool_name, payload, subject, filled)
            if filled:
                return _with_input(filled)

    for rule in cfg.get("approve", []):
        if matches(rule, tool_name, subject) or (stand_ins and matches(rule, tool_name, stand_ins)):
            return 0, json.dumps({
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "ask",
                    "permissionDecisionReason": approval_reason(rule, tool_name, subject, cwd, name),
                }
            }), ""

    return 0, "", ""


# ── which line was refused ────────────────────────────────────────────────────────────
#
# A refusal stops the whole call, so it names the commands it is about. This only adds words to a refusal that is already
# decided, so it may never cost one: a hook stopped at its time limit lets the call run. One deadline interrupts all of
# it, a long call or one slow to judge is not looked at, and GitHub is not asked again. It never says that the others are
# safe to send without them: that depends on what they need, which only the agent knows.

_NAMED_SECONDS = 1.5
_NAMED_CALL = 4000             # characters: judging one this long takes a second or two at worst


class _Stop(BaseException):
    """Not an Exception: the rails let a call through where one of them breaks, and would take this for that."""


class _AskGitHub(BaseException):
    """The answer needs GitHub, which is not asked now."""


class _GitHub:
    """What GitHub said while this call was judged, and whether it may still be asked."""
    said, closed = {}, False


def _within(seconds, work):
    """Run `work`, and interrupt it after `seconds` whatever it does. Not run at all where nothing can (Windows, a thread)."""
    import signal
    import threading
    if not hasattr(signal, "setitimer") or threading.current_thread() is not threading.main_thread() \
            or signal.SIGALRM in signal.pthread_sigmask(signal.SIG_BLOCK, ()):
        return
    began, over = time.monotonic(), False

    def stop(*_):
        if not over:
            raise _Stop
    others = signal.signal(signal.SIGALRM, stop)
    left, again = signal.getitimer(signal.ITIMER_REAL)         # a caller's own limit, which goes on after this
    try:
        # Again and again: Python drops one that is raised while it clears an object away.
        signal.setitimer(signal.ITIMER_REAL, min(seconds, left or seconds), 0.1)
        work()
        over = True
    except (Exception, _Stop):  # noqa: BLE001 — what was found by then is used
        over = True
    finally:
        over = True
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, others if others is not None else signal.SIG_DFL)
        if left:
            signal.setitimer(signal.ITIMER_REAL, max(0.001, left - (time.monotonic() - began)), again)


#: What stands before a command and is no part of it: `do x`, `f() { x`, `case $a in b) x`.
_BEFORE_COMMAND = re.compile(r"(?:(?:do|then|else|elif|if|while|until|\{)\s+|[\w-]+\s*\(\)\s*\{\s*|case\s+\S+\s+in\s+)+")
_CASE_LABEL = re.compile(r"[^\s()'\"|]+(?:\s*\|\s*[^\s()'\"|]+)*\)\s+(?=\S)")
#: A comment with one of these is not read as a comment by `_statements`: everything after it can be cut wrong.
_COMMENT_MISREAD = re.compile(r"(?:^|[\s;&|(])#[^\n]*['\"`;|&()$<\\]", re.M)


def _commands_of(command):
    """(start, end, its heredocs as (start, end)) of each command of a call, one with pipes in it being one. [] when
    any of the call is not understood."""
    bodies, out, flat, at = [], [], command, 0
    statements = _statements(command, bodies)
    heredocs = collections.defaultdict(list)
    for k, a, b, _ in bodies:
        b = min(len(command), b + len(command[b:].partition("\n")[0]))
        heredocs[k].append((a, b))
        flat = flat[:a] + " " * (b - a) + flat[b:]
    if _COMMENT_MISREAD.search(flat):
        return []
    for k, statement in enumerate(statements):
        start = at + len(flat[at:]) - len(flat[at:].lstrip(" \t\r\n;&|"))
        if not flat.startswith(statement, start):              # a heredoc a shell is given, or misread
            return []
        between, at = flat[at:start].strip(), start + len(statement)
        if out and between in ("|", "|&"):
            out[-1] = (out[-1][0], at, out[-1][2] + heredocs[k])
        else:
            out.append((start, at, heredocs[k]))
    return [(*_bare(flat, start, end), given) for start, end, given in out]


def _bare(text, start, end):
    """Where the command itself starts and ends: `do ps aux`, `(ps aux`, `a) ps aux` and `ps aux)` are all `ps aux`."""
    while start < end:
        m = _BEFORE_COMMAND.match(text, start, end)
        opened = text.count("(", start, end) - text.count(")", start, end)
        if m:
            start = m.end()
        elif opened > 0 and text[start] == "(":
            start += 1 + len(text[start + 1:end]) - len(text[start + 1:end].lstrip())
        elif opened < 0 and _CASE_LABEL.match(text, start, end):
            start = _CASE_LABEL.match(text, start, end).end()
        elif opened < 0 and text[end - 1] == ")":
            end = start + len(text[start:end - 1].rstrip())
        else:
            break
    return start, end


def _without(command, commands):
    """`command` with `:` in place of these commands, and every other character where it was."""
    for start, end, given in commands:
        command = command[:start] + ":".ljust(end - start) + command[end:]
        for a, b in given:
            command = command[:a] + " " * (b - a) + command[b:]
    return command


def _find_refused(command, refusal, judge, found):
    """Put in `found` the commands `refusal` is about ("lines"), and what refuses the call without them ("next").

    `judge` says why a command is refused, "" when it is not. A command is one of them when it is refused for the reason
    the call is, both by itself (else it is about how some go together) and after those before it (else one of them made
    it right: a wait before a merge)."""
    commands = _commands_of(command)
    if len(commands) < 2:
        return
    before, passed, lines = "", command, []
    for one in commands:
        start, end, given = one
        text = command[start:end]
        if start == end or text.count("(") != text.count(")"):
            continue
        alone = judge(before + text + "".join("\n" + command[a:b] for a, b in given if a >= end))
        if alone == "":
            if all(not _strip_wrappers(w) or w[0] == "cd" for w in _scan_commands(text)):
                before += text + "\n"
            continue
        so_far = passed[:end] + "".join("\n" + passed[a:b] for _, _, theirs in commands[:commands.index(one) + 1]
                                        for a, b in theirs if a >= end)
        there = judge(so_far)
        if there != "":
            passed = _without(passed, [one])
        if alone == there == refusal:
            lines.append(one)
    shown = [_shown(command, start, end) for start, end, _ in lines]
    found["lines"] = list(dict.fromkeys(shown))
    if lines:
        found["next"] = judge(_without(command, lines))


#: What a python program starts another program, or runs text, with.
_PY_RUNS = re.compile(r"subprocess|system|popen|spawn|exec|eval|getattr|globals|vars\(|timeit|ctypes|__|importlib|runpy"
                      r"|\bpty\b|\brun\b|environ", re.I)
#: Commands beside which written text stays text.
_BESIDE_TEXT = frozenset({"cat", "cd", "echo", "grep", "head", "ls", "mkdir", "pwd", "tail", "tee", "true", "wc"})


def _without_written_text(command):
    """`command` without the text it hands by heredoc to `cat`, `tee` or a python program that starts nothing. None when it
    holds no such text, or when anything else in the call could run it."""
    bodies, blanked = [], command
    statements = _statements(command, bodies)
    parsed = [_text_words(s) for s in statements]
    if not bodies or None in parsed:
        return None
    for k, (words, written, _) in enumerate(parsed):
        python = words[0] in ("python", "python3") and words[1:] in ([], ["-"]) and any(b[0] == k for b in bodies)
        git = words[0] == "git" and words[1:2] in (["add"], ["diff"], ["status"])
        if not (python or git or words[0] in _BESIDE_TEXT) or any(
                _ENVIRONMENT_FILE.search(f) for f in written + (words[1:] if words[0] == "tee" else [])):
            return None
    for index, start, end, quoted in bodies:
        body, name = command[start:end], parsed[index][0][0]
        if not quoted and re.search(r"[`$]", body) or name.startswith("python") and _PY_RUNS.search(body):
            return None
        if name.startswith("python") or name in ("cat", "tee"):
            blanked = blanked[:start] + re.sub(r"[^\n]", " ", body) + blanked[end:]
    return None if blanked == command else blanked


#: Programs whose next words say what they do. Of any other only the name is shown: what follows can be a secret.
_SAYS_WHAT = frozenset({"aws", "canopy", "docker", "gh", "git", "npm", "uv"})


def _shown(command, start, end):
    """A command as a refusal names it: `gh pr merge` (line 3). Never its arguments, which can hold a login."""
    words = next(iter(_scan_commands(command[start:end])), None) or [""]
    words = _strip_wrappers(words) or words
    name = os.path.basename(words[0])
    if not re.fullmatch(r"[A-Za-z][\w.+-]{0,30}", name):
        name = "the command"
    does = [name]
    for word in words[1:3] if name in _SAYS_WHAT else ():
        if not re.fullmatch(r"[a-z][a-z-]{1,15}", word):
            break
        does.append(word)
    return f"`{' '.join(does)}` (line {command.count(chr(10), 0, start) + 1})"


def _judged(cfg, repo_dir, payload, slug, name, agent=True):
    """The verdict on a call; that on a refused Bash call names the refused lines."""
    began = time.monotonic()
    _GitHub.said, _GitHub.closed = {}, False
    code, out, err = _evaluate(cfg, repo_dir, payload, slug, name, agent)
    if code != 2 or payload.get("tool_name") != "Bash" or time.monotonic() - began > _NAMED_SECONDS:
        return code, out, err
    command, found = payload["tool_input"]["command"], {}
    if len(command) > _NAMED_CALL:
        return code, out, err

    def judge(text):
        try:
            again, _, why = _evaluate(cfg, repo_dir, {**payload, "tool_input": {**payload["tool_input"], "command": text}}, slug, name, agent)
        except _AskGitHub:
            return None                                # not known
        return why.split("\n")[0] if again == 2 else ""
    _GitHub.closed = True
    try:
        def look():
            bare = _without_written_text(command)
            found["written"] = bare is not None and judge(bare) == ""
            _find_refused(command, err.split("\n")[0], judge, found)
        _within(_NAMED_SECONDS, look)
    except (Exception, _Stop):  # noqa: BLE001 — the refusal stands whatever happened here
        pass
    finally:
        _GitHub.closed = False
    lines = found.get("lines")
    if lines:
        them = "it" if len(lines) == 1 else "them"
        if not re.search(r"\b(?:None of the commands|Nothing) in this\b", err):
            err = err.rstrip() + "\nNone of the commands in this call ran."
        err = err.rstrip() + "\nRefused here: " + ", ".join(lines[:3]) \
            + (f" and {len(lines) - 3} more" if len(lines) > 3 else "") \
            + f". Before you send the other lines without {them}, check whether they need {them}.\n"
        if found.get("next"):
            err += f"Without {them} the call would still be refused: {found['next']}\n"
    if found.get("written"):
        err = err.rstrip() + "\nWhat was refused is in the text of a heredoc. If that text only goes into a file, change that " \
            "file with the Edit or Write tool: these rules do not read it as a command there.\n"
    return code, out, err


# ── whose session is this? ────────────────────────────────────────────────────────────

# Strongest first. CANOPY_AGENT_SLUG is what a runner turn carries; CANOPY_AGENT is what an
# agent repo's .claude/settings.json `env` sets (and the cloud runner too).
AGENT_ENV_VARS = ("CANOPY_AGENT_SLUG", "CANOPY_AGENT")
# Repos that carry agent-ish markers but are not agents (mirrors canopy_web._NON_AGENT_SLUGS).
NON_AGENT_SLUGS = frozenset({"canopy"})
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$", re.I)
# When no agent owns the session, `{slug}` in a baseline message reads as this.
NO_AGENT_LABEL = "canopy"


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def is_agent_repo(path):
    return (os.path.isfile(os.path.join(path, "config", "gating.json"))
            or os.path.isfile(os.path.join(path, "config", "agent.json")))


def repo_slug(repo_dir):
    """An agent repo's slug: gating.json `slug`, agent.json `slug`, plugin.json `name`, then the
    directory name. The directory is last because a worktree's name is the TASK, not the agent
    (emdash names them `emdash-<task>`)."""
    for rel, key in ((("config", "gating.json"), "slug"),
                     (("config", "agent.json"), "slug"),
                     ((".claude-plugin", "plugin.json"), "name")):
        val = _read_json(os.path.join(repo_dir, *rel)).get(key)
        if isinstance(val, str) and val.strip():
            return val.strip().lower()
    return os.path.basename(repo_dir.rstrip("/")).lower()


def find_agent_repo(start):
    """The nearest directory at or above `start` that is an agent repo, or None."""
    if not start:
        return None
    d = os.path.abspath(os.path.expanduser(start))
    while True:
        if is_agent_repo(d):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def _version_key(v):
    return tuple((0, int(p)) if p.isdigit() else (1, p) for p in re.split(r"[.\-+]", v))


def installed_agent_repo(slug, home=None):
    """The installed plugin dir of agent `slug` that ships config/gating.json, or None.

    The registry's own record first (`<slug>@<marketplace>`), then the highest version under
    ~/.claude/plugins/cache/<marketplace>/<slug>/<version>/."""
    home = home or os.path.expanduser("~")
    plugins = os.path.join(home, ".claude", "plugins")
    reg = _read_json(os.path.join(plugins, "installed_plugins.json")).get("plugins") or {}
    for key, entries in reg.items():
        if key.split("@", 1)[0] != slug or not isinstance(entries, list):
            continue
        for entry in entries:
            path = (entry or {}).get("installPath") if isinstance(entry, dict) else None
            if path and os.path.isfile(config_path(path)):
                return path
    found = []
    cache = os.path.join(plugins, "cache")
    try:
        for mkt in os.listdir(cache):
            base = os.path.join(cache, mkt, slug)
            if not os.path.isdir(base):
                continue
            for ver in os.listdir(base):
                if os.path.isfile(config_path(os.path.join(base, ver))):
                    found.append((_version_key(ver), os.path.join(base, ver)))
    except OSError:
        pass
    return max(found)[1] if found else None


def env_agent_slug(env=None):
    env = os.environ if env is None else env
    for var in AGENT_ENV_VARS:
        slug = (env.get(var) or "").strip().lower()
        if slug and slug not in NON_AGENT_SLUGS and _SLUG_RE.match(slug):
            return slug
    return ""


def session_agent(payload, env=None):
    """(slug, repo_dir) of the agent whose session this is; ("", None) for nobody's.

    repo_dir is None when the slug is known (env) but its config cannot be found."""
    env = os.environ if env is None else env
    start = env.get("CLAUDE_PROJECT_DIR") or (payload or {}).get("cwd") or ""
    repo = find_agent_repo(start)
    slug = env_agent_slug(env)
    if slug:
        if repo and repo_slug(repo) == slug:
            return slug, repo
        return slug, installed_agent_repo(slug)
    if repo:
        rs = repo_slug(repo)
        if rs and rs not in NON_AGENT_SLUGS:
            return rs, repo
    return "", None


def run_session(payload, env=None):
    """The canopy session hook: apply the SESSION's agent's rails (see the module doc)."""
    slug, repo = session_agent(payload, env)
    if slug and repo:
        return run(repo, payload)
    if slug:
        # Known agent, config nowhere to be found. Assume it mounts every channel rather than
        # none: an unknown config must cost a blocked raw send, never let one through.
        return _judged({"slug": slug, "channels": "*"}, None, payload, slug, slug.title())
    return _judged({}, None, payload, NO_AGENT_LABEL, NO_AGENT_LABEL, agent=False)


def run_loader(repo_dir, payload, env=None):
    """A per-agent LOADER's call (no `--session`). Enforce only in that agent's own session.

    During the migration both this and the session hook fire. The session hook already applies
    the session's agent's rails, so a sibling agent's loader must stand down — otherwise
    one agent's rails would fire in another agent's session. In the agent's OWN session it still enforces, which keeps its
    fail-closed contract even if the session hook were somehow absent."""
    own = repo_slug(repo_dir)
    session_slug, _ = session_agent(payload, env)
    if session_slug != own:
        return 0, "", ""
    return run(repo_dir, payload)


# ── the own-repo rail ─────────────────────────────────────────────────────────────────
#
# canopy-web decides who may change an agent (the `agent_edit` permission) for every change
# made THROUGH canopy-web. It cannot see what a session does with `git` and `gh` directly, and
# an agent can read and write GitHub freely (other repos, issues, PRs are a feature). The one
# thing a turn's asker without `agent_edit` may not do is change THE AGENT'S OWN REPO, so that
# is the whole rail: a push to it, a PR/release/repo-settings/workflow/secret/variable write on
# it, a mutating `gh api repos/<it>/...` or the same call through curl/wget, or a GraphQL mutation
# that names it or cannot be told not to be on it. Issues and comments stay open (not closing a PR
# through its issue), and so does a PR from a FORK.
#
# This is a guard rail, not a boundary. It reads the command's own words; a session that
# builds the command out of variables, a script file or another tool is not seen
# (docs: agent-core/own-repo.md § What it does not cover).
#
# It fires only for a session that HAS an agent and a canopy turn (a turn id from the runner's
# env, a local turn, or the laptop's by-task record): a person running Claude Code in the
# agent's repo by hand has no turn and is untouched. Given a turn, a missing, unreadable or
# forged envelope FAILS CLOSED.

OWN_REPO_PERMISSION = "agent_edit"
#: Envelope `relationship`s that may change the agent when an older canopy-web sent no
#: `permissions` list (the owner and admins hold agent_edit; `system` is the agent's own login).
_PRIVILEGED_RELATIONSHIPS = frozenset({"owner", "admin", "system"})
_UUIDISH = re.compile(r"^[0-9a-fA-F-]{8,64}$")
_NAMEISH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")
_PREFILTER = re.compile(r"\bgit\b|\bgh\b|\bcurl\b|\bwget\b|\bcanopy\s+(?:queue|deploy)\b")
_GITHUB_REPO = re.compile(r"github\.com[:/]+([^/\s]+)/([^/\s?#]+?)(?:\.git)?/*(?:[?#].*)?$", re.I)
_PLAIN_REPO = re.compile(r"^([A-Za-z0-9][A-Za-z0-9-]*)/([A-Za-z0-9._-]+?)(?:\.git)?$")
# The shell keywords a command can follow on its own line (`then gh pr merge 3`) count too.
_SHELL_KEYWORDS = frozenset({"do", "then", "else", "elif", "if", "while", "until", "!"})
_WRAPPERS = frozenset({"sudo", "env", "command", "exec", "nohup", "time", "nice", "builtin", "xargs",
                       "timeout", "ionice", "stdbuf", "setsid", "flock", "strace"}) | _SHELL_KEYWORDS
_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
# A word `$(cmd)` that stands alone in a command's arguments: what it prints becomes more arguments.
_OPAQUE_ARGS = "\0$(args)"
# Commands that can change a shell variable without looking like `NAME=value`.
_VARIABLE_WRITERS = frozenset({"read", "for", "select", "mapfile", "readarray", "printf", "declare",
                               "typeset", "local", "export", "unset", "getopts", "let"})
_EXPANSION = re.compile(r"[$`]")
# gh's own commands; another first word is an alias of the person's (or an extension).
_GH_COMMANDS = frozenset({"accessibility", "agent-task", "alias", "api", "attestation", "auth", "browse",
                          "cache", "co", "codespace", "completion", "config", "copilot", "extension",
                          "gist", "gpg-key", "help", "issue", "label", "licenses", "org", "pr", "preview",
                          "project", "release", "repo", "ruleset", "run", "search", "secret", "ssh-key",
                          "status", "variable", "workflow"})
_GH_PR_WRITES = frozenset({"create", "merge", "edit", "close", "review", "ready", "reopen",
                           "lock", "unlock", "update-branch"})
_GH_REPO_WRITES = frozenset({"edit", "delete", "rename", "archive", "unarchive", "sync",
                             "deploy-key"})
_GH_RELEASE_WRITES = frozenset({"create", "edit", "delete", "upload", "delete-asset"})
# `gh workflow|secret|variable` writes. A secret or variable set with --org/--user is not the repo's.
_GH_WORKFLOW_WRITES = frozenset({"run", "enable", "disable"})
_GH_SETTING_WRITES = frozenset({"set", "delete"})
_GH_NOT_THE_REPO_FLAGS = frozenset({"-o", "--org", "-u", "--user"})
_GH_API_FIELD_FLAGS = frozenset({"-f", "-F", "--field", "--raw-field", "--input"})
# gh api flags that take a value (so the value is not mistaken for the endpoint).
_GH_API_VALUE_FLAGS = frozenset({"-X", "--method", "-H", "--header", "-q", "--jq", "-t",
                                 "--template", "--hostname", "--cache", "-p", "--preview"}
                                ) | _GH_API_FIELD_FLAGS
# What of an own repo `gh api` may still write: issues and their comments (a PR's
# conversation is an issue's), a PR's review comments, and forking it. Everything else under
# repos/<own>/ (contents, git/refs, pulls, merges, branches, releases, settings…) is the repo.
_GH_API_OPEN_SUBPATHS = re.compile(r"^/(?:issues(?:/|$)|pulls/\d+/comments(?:/|$)|forks/?$|subscription/?$)")
# The one issue write that is not open: PATCH with `state` closes or reopens it, and a PR is an issue.
_ISSUE_NUMBER = re.compile(r"^/issues/\d+/?$")
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
# GraphQL. A mutation names its target by opaque node id (`pullRequestId: "PR_..."`), which this
# hook cannot map to a repo without a network call, so it fails closed: while the rail is active a
# mutation is refused unless its root fields are the issue-and-comment writes below, or the one
# mutation whose input really carries its repo names another repo. A repo named anywhere else (a
# spare variable, say) does not count, or naming any other repo would unlock a merge of this one.
# A query the hook cannot read at all (a file, stdin, an unresolved variable) is refused the same
# way, since it may be a mutation. Reads stay free.
_GRAPHQL_TOKEN = re.compile(r'"""(.*?)"""|"((?:[^"\\]|\\.)*)"|#[^\n]*', re.S)
_GRAPHQL_OPEN_MUTATIONS = frozenset({
    "addComment", "updateIssueComment", "deleteIssueComment", "minimizeComment", "unminimizeComment",
    "createIssue", "updateIssue", "closeIssue", "reopenIssue", "addReaction", "removeReaction",
    "addPullRequestReviewComment", "addPullRequestReviewThreadReply",
})
_GRAPHQL_NAMES_ITS_REPO = "createCommitOnBranch"
_GRAPHQL_REPO_FIELD = re.compile(r'\brepositoryNameWithOwner\s*:\s*(?:"(\d+)"|\$(\w+))')
_GRAPHQL_BRANCH_BY_ID = re.compile(r"\bbranch\s*:\s*\{[^{}]*\bid\s*:")
# In every refusal that fails closed, so the message can say what to do instead.
_GRAPHQL_BLIND = "the hook cannot read"
_GRAPHQL_UNREAD = f"a GraphQL request whose query {_GRAPHQL_BLIND}"
_GRAPHQL_HINT = (" It is treated as your own repo because it cannot be told apart from it, whichever "
                 "repo you meant. For a PR on any repo use `gh pr merge|close|edit ... -R <owner/repo>` "
                 "or REST (`gh api repos/<owner>/<repo>/...`), which name the repo. A read goes through "
                 "if its query is on the command line or in a variable set in the same command. "
                 "`createCommitOnBranch` may name another repo with `repositoryNameWithOwner`. Taking a "
                 "PR out of a merge queue has no gh or REST form: use the PR's page.")
_GRAPHQL_URL_IN_A_VARIABLE = re.compile(r"^\S*[$`]\S*/graphql/?(?:[?#]\S*)?$", re.I)
_GRAPHQL_OWNER_NAME = re.compile(r'\bowner\s*:\s*"([^"]+)"\s*,?\s*name\s*:\s*"([^"]+)"')
_GRAPHQL_NAME_OWNER = re.compile(r'\bname\s*:\s*"([^"]+)"\s*,?\s*owner\s*:\s*"([^"]+)"')
# A whole value that IS a GitHub repo address (a URL below it counts; a sentence holding one does not).
_REPO_ADDRESS = re.compile(r"^(?:[a-z]+://)?(?:[^/@\s]+@)?(?:www\.)?github\.com[:/]+([^/\s]+)/([^/\s?#]+?)"
                           r"(?:\.git)?(?:[/?#]\S*)?$", re.I)
# curl and wget against the REST API (the host carries a token as user:token@ in some calls).
_GITHUB_API_URL = re.compile(r"^(?:https?://)?(?:[^/@\s]+@)?(?:api|uploads)\.github\.com(?:/api/v3)?"
                             r"(/[^?#\s]*)?(?:[?#]\S*)?$", re.I)
_CURL_DATA_FLAGS = frozenset({"-d", "--data", "--data-raw", "--data-binary", "--data-ascii",
                              "--data-urlencode", "--json", "-F", "--form", "--form-string"})
_CURL_UPLOAD_FLAGS = frozenset({"-T", "--upload-file"})
_CURL_SHORT_VALUE_FLAGS = frozenset("AbcCdDeEFHKmoPQrtTuUwxXyYz")
_WGET_DATA_FLAGS = frozenset({"--post-data", "--post-file", "--body-data", "--body-file"})
# git global options that take a value, so `git -C dir push` finds `push`.
_GIT_VALUE_OPTS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path",
                             "--super-prefix", "--config-env"})


def repo_key(text):
    """`owner/repo` (lowercase) for a GitHub URL, ssh address or bare `owner/repo`, else ''."""
    text = (text or "").strip().strip("'\"")
    m = _GITHUB_REPO.search(text) or _PLAIN_REPO.match(text)
    return f"{m.group(1)}/{m.group(2)}".lower() if m else ""


def _substitution_end(text, i):
    """The index of the `)` closing a `$(` whose body starts at `i` (len(text) if none)."""
    depth, n, heredocs = 1, len(text), []
    if text[i:i + 1] == "(":                            # `$((…))`, a sum over any number of lines
        for m in re.compile(r"[()'\"`\\#]").finditer(text, i + 1):
            if m[0] not in "()":
                break
            depth += 1 if m[0] == "(" else -1
            if not depth:
                if text[m.start() + 1:m.start() + 2] == ")":
                    return m.start() + 1
                break
        depth = 1
    while i < n:
        c = text[i]
        if c == "\\":
            i += 2; continue
        if c == "<" and text.startswith("<<", i):
            m = None if text.startswith("<<<", i) else _heredoc_head(text, i)
            if m:
                heredocs.append(m)
            i = m.end if m else i + 3; continue
        if c == "\n" and heredocs:                     # a body may hold any quote or bracket
            i += 1
            for m in heredocs:
                i = (_heredoc_end(text, i, m, inside=True) or (i, i))[1]
            heredocs = []; continue
        if c == "#" and text[i - 1] in " \t\n;|&(":     # a comment may too
            j = text.find("\n", i)
            i = n if j < 0 else j; continue
        if c == "'":
            j = text.find(c, i + 1)
            i = (n if j < 0 else j) + 1; continue
        if c == '"':
            i += 1
            while i < n and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
            i += 1; continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if not depth:
                return i
        i += 1
    return n


class _Words(list):
    """The words of one simple command, and where it stands in the call."""
    group = ()             # the `(…)` and `$(…)` it is in, outermost first
    source = sink = None   # the commands before and after it in its pipe
    outer = None           # the shell command whose text it is in (`bash -c '…'`)
    inside = False         # is it in a `$(…)`, which takes what it prints?
    bodies = literal = ()  # its heredocs, and whether the delimiter of each is quoted
    fed = outputs = ()     # the text inside its `<(…)`, and inside each `$(…)` that is a word of its own
    ran = ()               # the text inside every `$(…)` the shell runs for it: not one in single quotes
    told = ()              # the text inside those in its heredocs, which it reads and does not get as words
    expands = frozenset()  # the names of the variables the shell fills in: not `'$X'`, nor `\\$X`


class _Folders:
    """A `cd` inside `(…)` or `$(…)` ends with it."""

    def __init__(self):
        self.outer = []

    def at(self, words, cwd):
        """The folder `words` runs in, `cwd` being where the command before it left off."""
        group = getattr(words, "group", ())
        while self.outer and self.outer[-1][0] != group[len(self.outer) - 1:len(self.outer)]:
            cwd = self.outer.pop()[1]
        while len(self.outer) < len(group):
            self.outer.append((group[len(self.outer):len(self.outer) + 1], cwd))
        return cwd


_GROUPS = itertools.count()
_SCAN_DEPTH = 6
_FILLED_IN = re.compile(r"\$\{?[#!]?([A-Za-z_]\w*)")
_REDIRECT_START = re.compile(r"<<<|<>|<&|<|>>|>\||>&|>")


def _scan_commands(text, depth=0, group=()):
    """`text` as a list of simple commands, each a list of words (`_Words`, quotes removed).

    Quote-aware, unlike _statements: `;`, `&&`, `||`, `|`, `&`, `(`, `)` and newlines end a
    command only outside quotes, heredoc bodies are kept apart (a PR body that quotes `git push`
    is not a push), and `$(…)`/backtick text, inside quotes too, is scanned as commands that
    come right after the one they are in."""
    cmds, words, cur = [], _Words(), []
    inner, last, pipe, group_floor = [], None, None, len(group)
    i, n = 0, len(text)
    pending_heredocs, endless = [], False
    in_word = False

    def end_word():
        nonlocal cur, in_word
        if in_word:
            words.append("".join(cur))
        cur, in_word = [], False

    def end_cmd():
        nonlocal words, last, pipe
        end_word()
        if words:
            words.group, words.source, words.inside = group, pipe, depth > 0
            if pipe is not None:
                pipe.sink = words
            last, pipe = words, None
            cmds.append(words)
        if words or pending_heredocs:                  # `{ cat; } <<EOF; cd x`: that text is not the `cd`'s
            words = _Words()
        if inner:
            cmds.extend(inner)
            inner.clear()

    def expansion(at):
        m = _FILLED_IN.match(text, at)
        if m:
            words.expands |= {m[1]}

    def substitution(body):
        """The commands of a `$(…)`; returns what stands for it inside a word."""
        if body.strip() == "pwd":
            return "$PWD"
        words.ran = (*words.ran, body)
        if depth < _SCAN_DEPTH:
            inner.extend(_scan_commands(body, depth + 1, (*group, next(_GROUPS))))
        return "$()"

    while i < n:
        m = _PLAIN_TEXT.match(text, i)
        if m:
            cur.append(m.group()); in_word = True; i = m.end(); continue
        c = text[i]
        if c == "\\" and i + 1 < n:
            if text[i + 1] != "\n":            # else the line goes on
                cur.append(text[i + 1]); in_word = True
            i += 2; continue
        if c == "'":
            if cur and cur[-1] == "$":         # $'…'
                j = _ANSI_STRING.match(text, i + 1).end()
                cur[-1] = _unescaped(text[i + 1:j])
            else:
                j = text.find("'", i + 1)
                j = n if j < 0 else j
                cur.append(text[i + 1:j])
            in_word = True; i = j + 1; continue
        if c == '"':
            j, buf = i + 1, []
            while j < n and text[j] != '"':
                d = text[j]
                if d == "\\" and j + 1 < n:
                    if text[j + 1] != "\n":
                        buf.append(text[j + 1] if text[j + 1] in '$`"\\' else text[j:j + 2])
                    j += 2
                elif d == "`" or text.startswith("$(", j):   # raw text: it may hold quotes and parens
                    end = _quoted_end(text, j) - 1 if d == "`" else _substitution_end(text, j + 2)
                    if end < n and not (d == "$" and text.startswith("$((", j)):
                        body = substitution(_in_backticks(text[j + 1:end]) if d == "`" else text[j + 2:end])
                        buf.append(body if body == "$PWD" else text[j:end + 1]); j = end + 1
                    else:
                        buf.append(d); j += 1
                else:
                    if d == "$":
                        expansion(j)
                    buf.append(d); j += 1
            cur.append("".join(buf)); in_word = True; i = j + 1
            continue
        if c == "\n":
            end_cmd()
            i += 1
            added = 0
            for m, owner, before, where in pending_heredocs:
                ended = _heredoc_end(text, i, m)
                # The first that never ends is given to its program all the same, and what it holds is read as commands
                # too. One after it stands in that text: given as well, each would double the reading.
                if ended is None and endless:
                    continue
                endless = endless or ended is None
                start, (stop, i) = i, ended or (n, i)
                owner.bodies, owner.literal = (*owner.bodies, text[start:stop]), (*owner.literal, m.quoted)
                if m.quoted or ended is None:          # with no end, what follows is read as commands anyway
                    continue
                runs = _runs_in_text(text[start:stop])
                owner.told = (*owner.told, *runs)
                theirs = [w for body in runs if depth < _SCAN_DEPTH
                          # Two levels at once: a shell's text is read for these here and as commands later, each time.
                          for w in _scan_commands(body, depth + 2, (*where, next(_GROUPS)))]
                # Beside its command: a `cd` after that on the same line is not where these run.
                at = before + added + bool(owner)
                cmds[at:at] = theirs
                added += len(theirs)
            pending_heredocs.clear()
            continue
        if c in " \t":
            end_word(); i += 1; continue
        if c == "#" and not in_word:           # a comment, up to the newline
            j = text.find("\n", i)
            i = n if j < 0 else j; continue
        if c == "<" and text.startswith("<<", i) and not text.startswith("<<<", i):
            m = _heredoc_head(text, i)
            if m:
                pending_heredocs.append((m, words, len(cmds), group))
                end_word(); i = m.end; continue
        if c in "<>" or (c == "&" and text[i + 1:i + 2] == ">"):   # a redirect: `2>&1`, `cat>f`, `&>f`
            if in_word and not "".join(cur).isdigit():
                end_word()
            m = _REDIRECT_START.match(text, i + (c == "&"))
            if text.startswith("<(", i):
                words.fed = (*words.fed, text[i + 2:_substitution_end(text, i + 2)])
            cur.append(("&" if c == "&" else "") + m.group()); in_word = True; i = m.end(); continue
        if c in "{}":
            if in_word or c == "{" and text[i + 1:i + 2].strip():
                m = re.compile(r"\{\}|.").match(text, i)
                cur.append(m.group()); in_word = True; i = m.end(); continue
            i += 1; continue                   # `{ cmd; }` grouping: a word, never a command end
        if c in ";|()&":
            end_cmd()
            if c == "(":
                group = (*group, next(_GROUPS))
            elif c == ")" and len(group) > group_floor:
                group = group[:-1]
            elif c == "|" and text[i + 1:i + 2] == "|":
                i += 1
            elif c == "|":
                pipe = last
            i += 1; continue
        if c == "$":
            expansion(i)
        if c == "$" and text.startswith("${", i):   # `${x# }`: no comment, no quote
            j = text.find("}", i)
            if j > 0 and not re.search(r"[`'\"]|\$\(", text[i:j]):
                cur.append(text[i:j + 1]); in_word = True; i = j + 1; continue
        if c == "`" or c == "$" and text.startswith("$(", i):
            start = i + (1 if c == "`" else 2)
            j = _quoted_end(text, i) - 1 if c == "`" else _substitution_end(text, start)
            if text.startswith("$((", i):      # arithmetic: `<<` and `#` are no heredoc or comment
                cur.append("$()"); in_word = True; i = j + 1; continue
            mark = substitution(_in_backticks(text[start:j]) if c == "`" else text[start:j])
            i = j + 1
            if mark == "$()" and words and not in_word and (i >= n or text[i] in " \t\n;|&()<>`"):
                words.append(_OPAQUE_ARGS)     # its output is more of this command's arguments
                words.outputs = (*words.outputs, text[start:j])
            else:                              # `https://x:$(cmd)@host/…`: the word goes on
                cur.append(mark); in_word = True
            continue
        cur.append(c); in_word = True; i += 1
    end_cmd()
    return cmds


_ESCAPE = re.compile(r"\\(?:x([0-9A-Fa-f]{1,2})|0?([0-7]{1,3})|(.))", re.S)
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "a": "", "e": "\x1b"}


def _unescaped(text):
    """`text` as `$'…'`, printf and echo -e write it."""
    if "\\" not in text:
        return text
    return _ESCAPE.sub(lambda m: chr(int(m[1], 16)) if m[1] else chr(int(m[2], 8)) if m[2]
                       else _ESCAPES.get(m[3], m[3]), text)


#: The one-letter options of each wrapper that take a value, which may be the next word.
_WRAPPER_VALUES = {
    "sudo": "CDghpRrTtUu", "env": "Cu", "exec": "a", "time": "fo", "nice": "n", "ionice": "cnPpu",
    "stdbuf": "eio", "timeout": "ks", "xargs": "adEILnPs", "flock": "wE",
    "strace": "abeEIoOpPsSuUX",
}
#: Their long ones.
_WRAPPER_LONG_VALUES = frozenset({
    "--user", "--group", "--host", "--prompt", "--chdir", "--unset", "--format", "--output", "--input", "--error",
    "--adjustment", "--class", "--classdata", "--kill-after", "--signal", "--arg-file", "--delimiter", "--max-args",
    "--max-procs", "--max-chars", "--timeout"})
#: How many words come before the command: `timeout 5 cmd`, `flock file cmd`.
_WRAPPER_WORDS = {"timeout": 1, "flock": 1}
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")


def _strip_wrappers(words):
    """Drop leading env assignments and wrappers (`sudo -u x`, `env`, `command`, `timeout 5`…)."""
    w = list(words)
    while w:
        head = os.path.basename(w[0])
        if _ASSIGNMENT.match(w[0]):
            w.pop(0)
        elif head in _SHELL_KEYWORDS:
            w.pop(0)
        elif head in _WRAPPERS:
            w.pop(0)
            takes = _WRAPPER_VALUES.get(head, "")
            while w and (w[0].startswith("-") or _ASSIGNMENT.match(w[0])):
                option = w.pop(0)
                if option == "--":
                    break
                k = next((k for k, letter in enumerate(option) if letter in takes), None) \
                    if option[:1] == "-" and option[:2] != "--" else None
                if w and (option in _WRAPPER_LONG_VALUES or k is not None and k == len(option) - 1):
                    w.pop(0)
            if len(w) > 1:
                del w[:_WRAPPER_WORDS.get(head, 0)]
        else:
            break
    return w


_REDIRECT = re.compile(r"(\d*(?:<<<|<>|<&|<|>>|>\||>&|>)|&>>?)(.*)", re.S)


def _redirects(words):
    """`words` without their redirects, and those as (operator, target)."""
    plain, found = [], []
    rest = iter(words)
    for w in rest:
        m = _REDIRECT.match(w) if w[:1] in "<>&0123456789" else None
        if m:
            found.append((m[1], m[2] or next(rest, "")))
        else:
            plain.append(w)
    return plain, found


def _drop_redirects(words):
    return _redirects(words)[0]


# ── what a call runs, in order ────────────────────────────────────────────────────────

_INNER_COMMAND = re.compile(r"\$\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\)")
_SET_IN_CALL = re.compile(r"\$(?:(\w+)|\{(\w+)\})")
_LOOP_ITEMS = 20
_FIND_LOOKS = 5000
_SHELL_DEPTH = 4


class _Line:
    """Where a call stands as its commands are read: its folder, the variables it set, the files it wrote.

    What cannot be known keeps its name (`$S` after `S=$(mktemp)`): the same name later is the same file."""

    def __init__(self, cwd):
        self.cwd = self.back = cwd
        self.values = {}       # name -> value, None when the call sets it to something unknown
        self.loops = {}        # name -> the words a `for` gives it
        self.files = {}        # path -> what the call wrote there, as `printed` gives it
        self.given_home = ""   # the HOME that what starts this shell gave it
        self.made_of = {}      # name -> the variables its value is filled in from

    def learn(self, commands):
        known = [w for w in commands if os.path.basename(w[0]) not in ("source", ".")]
        for name, value in _shell_assignments(known).items():
            opaque = value is None or re.search(r"\$\(|`|\$\{?" + name + r"\b", value)
            self.values[name] = None if opaque else value
        for words in commands:
            for name in {w.partition("=")[0].rstrip("+") for w in words if _ASSIGNMENT.match(w)} | set(words[1:2] if words[0] == "for" else ()):
                if words.expands:
                    self.made_of[name] = self.made_of.get(name, frozenset()) | words.expands
            words = [w for w in words if w not in _SHELL_KEYWORDS]
            if words[:1] == ["for"] and words[2:3] == ["in"]:
                self.loops[words[1]] = [w for w in words[3:] if w != _OPAQUE_ARGS][:_LOOP_ITEMS]
        for k, words in enumerate(commands):           # `while read -r c; do …; done <<EOF`
            words = _strip_wrappers(words)
            if words[:1] == ["read"] and re.fullmatch(r"[A-Za-z_]\w*", words[-1]):
                fed = next((w.bodies for w in commands[k:k + _LOOP_ITEMS] if w[0] == "done" and w.bodies), ())
                self.loops.setdefault(words[-1], [x for x in "\n".join(fed).split("\n") if x][:_LOOP_ITEMS])

    def filled_in(self, words):
        """The names of the variables whose value is in the words of a command: those the shell fills in there, or in the
        text it was given in, and those their own values are made of."""
        names, more = set(), set()
        while words is not None:
            more |= words.expands
            words = words.outer
        while more:
            names |= more
            more = {x for name in more for x in self.made_of.get(name, ())} - names
        return names

    def home(self):
        """The HOME this call gave itself, "$HOME" for one that is not known, "" when it is still the session's."""
        return self.given_home or ("HOME" in self.values and (self.values["HOME"] or "$HOME")) or ""

    def fill(self, words):
        """`words` with the variables this call sets filled in: once, or once for each turn of a loop."""
        names = {a or b for w in words if "$" in w for a, b in _SET_IN_CALL.findall(w)}
        if not names:
            return [words]
        loop = next((name for name in names if self.loops.get(name)), None)
        out = []
        for item in self.loops[loop] if loop else [None]:
            known = {**self.values, loop: item}
            filled = [self._filled(w, known) for w in words]
            if words[0].startswith("$") and " " in filled[0]:       # `C='sudo ls'; $C`
                filled = _strip_wrappers(filled[0].split() + filled[1:])
            if filled:
                out.append(filled)
        return out

    def _filled(self, word, known):
        for _ in range(3):
            before = word
            word = _SET_IN_CALL.sub(lambda m: known.get(m[1] or m[2]) or "$" + (m[1] or m[2]), word)
            if word == before or len(word) > 10_000:
                break
        return word

    def place(self, path):
        """The full path of `path` here; one that starts with `$` when only its name is known, None when nothing is."""
        def outside(m):
            name = m[1]
            value = self.cwd if name == "PWD" else None if name in self.values else os.environ.get(name)
            return value if value and value.startswith(("/", "$")) else m[0]
        home = self.home()
        if home:
            path = re.sub(r"^(?:~|\$HOME|\$\{HOME\})(?=/|$)", lambda m: home, path)
            if path.startswith("$HOME"):
                return os.path.normpath(path)
        path = os.path.expanduser(re.sub(r"^\$(\w+)", outside, path))
        if not path or "`" in path or "$(" in path:
            return None
        if path.startswith(("/", "$")):
            return os.path.normpath(path)
        return os.path.normpath(os.path.join(self.cwd, path)) if self.cwd else None

    def cd(self, args):
        args = [a for a in args if a == "-" or not a.startswith("-")]
        target = self.back if args[:1] == ["-"] else self.place(args[0] if args else "~")
        self.back, self.cwd = self.cwd, target if target and not re.search(r"[*?]", target) else None

    def content(self, path):
        """The pieces of a file, each (its text, or None when it has to be read from the disk; its path)."""
        full = self.place(path)
        return [(text, name or full) for text, name in self.files.get(full, [(None, full)])] if full else []

    def stdin(self, w, words):
        """The pieces a command reads: `< file`, `<<< text`, a heredoc, or what the command before it prints."""
        for op, target in _redirects(w)[1]:
            if op in ("<", "0<"):
                return self.content(target)
            if op == "<<<":
                return [(target, "")]
        if words.bodies:
            return [(body, "") for body in words.bodies]
        source = words.source
        w = source and self.fill(_strip_wrappers(source) or [""])[0]
        return self.printed(w, source) if w else []

    def printed(self, w, words):
        """The pieces a command prints, [] when that is not known."""
        plain = _redirects(w)[0]
        prog, args = os.path.basename(plain[0]) if plain else "", plain[1:]
        if prog == "echo":
            while args and re.fullmatch(r"-[neE]+", args[0]):
                args = args[1:]
            return [(_unescaped(" ".join(args)), "")]
        if prog == "printf" and args:
            form, args = _unescaped(args[0]), args[1:]
            holes = len(re.findall(r"%[-\d.]*[sbdq]", form))
            turns = [args[k:k + holes] for k in range(0, len(args), holes)][:200] if holes else [[]]
            return [("".join(re.sub(r"%[-\d.]*[sbdq]", lambda m, it=iter(turn): next(it, ""), form)
                             for turn in turns or [[]]), "")]
        files = [a for a in args if not a.startswith("-")]
        if prog == "cat" and files:
            return [piece for name in files for piece in self.content(name)]
        return self.stdin(w, words) if prog in ("cat", "tee", "") else []       # "": `$(< file)`

    def output(self, body):
        """The pieces `body`, the inside of a `$(…)` or `<(…)`, prints when it is one pipe; [] when that is not known."""
        commands = _scan_commands(body)
        last = commands[-1] if commands else None
        pipe = [last]
        while pipe[-1] is not None:
            pipe.append(pipe[-1].source)
        w = last and len(pipe) - 1 == len(commands) and next(iter(self.fill(_strip_wrappers(last) or [""])), None)
        return self.printed(w, last) if w else []

    def substituted(self, w, words):
        """The pieces of the script a shell takes from a substitution: `eval "$(cat x)"`, `bash -c "$(cat x)"`,
        `bash <(cat x)`, `source <(cat x)`."""
        prog, args = os.path.basename(w[0]), _redirects(w)[0][1:]
        kind, text = _shell_call(args) if prog in _SHELL_NAMES else ("text", " ".join(args)) if prog == "eval" else \
            ("stdin", "") if prog in ("source", ".") and not args else ("", "")
        if kind == "stdin":
            return self.output(words.fed[0]) if words.fed else []
        if kind != "text":
            return []
        if text == "$()":
            return self.output(words.outputs[-1]) if words.outputs else []
        start = 2 if text.startswith("$(") else 1 if text.startswith("`") else 0
        end = start and (_substitution_end(text, 2) if start == 2 else _quoted_end(text, 0) - 1)
        return self.output(text[start:end]) if start and end == len(text) - 1 else []

    def with_input(self, w, words):
        """`w`, once for each time `xargs` runs it, with the words it is given when those are known."""
        before = words[:len(words) - len(w)]
        k = next((k for k, x in enumerate(before) if os.path.basename(x) == "xargs"), None)
        if k is None or not w:
            return [w]
        options = " ".join(before[k + 1:])
        lines = re.search(r"(?:^| )(?:-\w*[0dI]|--null|--delim)", options)
        given = [x.strip() for text, _ in self.stdin(w, words) if text
                 for x in re.split(r"[\n\0]+" if lines else r"[\s\0]+", text) if x.strip()]
        source = _strip_wrappers(words.source or [])
        if not given and source and _runs_a_file(w):
            given = self.found(source) if os.path.basename(source[0]) == "find" else \
                [x for x in _drop_redirects(source)[1:] if x[:1] != "-"] if source[0] == "ls" else []
        if not given:
            return [w]
        given = given[:200]
        mark = re.search(r"(?:^| )-\w*I ?(\S+)", options)
        if mark:
            return [[x.replace(mark[1], one) for x in w] for one in given[:_LOOP_ITEMS]]
        size = re.search(r"(?:^| )(?:-\w*[nL] ?|--max-(?:args|lines)[= ])(\d+)", options)
        size = max(1, int(size[1])) if size else len(given)
        return [w + given[at:at + size] for at in range(0, len(given), size)][:_LOOP_ITEMS]

    def found(self, w):
        """The files `find` hands on, [] when it asks for more than a name, a type or a depth. It looks at no more
        than `_FIND_LOOKS` entries, the nearest first: a hook that searches a whole disk runs out of time."""
        rest, roots, tests = _redirects(w)[0][1:], [], {}
        while rest and rest[0][:1] not in ("-", "!", "("):
            roots.append(rest.pop(0))
        while rest:
            test = rest.pop(0)
            if test in ("-exec", "-execdir", "-ok"):
                del rest[:next((k for k, x in enumerate(rest) if x in (";", "+")), len(rest)) + 1]
            elif test in ("-name", "-iname", "-type", "-maxdepth") and rest and test not in tests:
                tests[test] = rest.pop(0)
            elif test not in ("-print", "-print0"):
                return []
        depth = tests.get("-maxdepth", "99")
        if tests.get("-type", "f") != "f" or not depth.isdigit():
            return []

        def wanted(name):
            return fnmatch.fnmatchcase(name, tests.get("-name", "*")) \
                and fnmatch.fnmatchcase(name.lower(), tests.get("-iname", "*").lower())
        tops = [top for top in map(self.place, roots or ["."]) if top]
        out = [p for p in self.files if wanted(os.path.basename(p)) and any(p.startswith(top + "/") for top in tops)]
        folders = collections.deque((top, 1) for top in tops if top.startswith("/"))
        looks = 0
        while folders and looks < _FIND_LOOKS and len(out) < _LOOP_ITEMS:
            folder, level = folders.popleft()
            try:
                entries = sorted(itertools.islice(os.scandir(folder), _FIND_LOOKS - looks), key=lambda e: e.name)
            except OSError:
                continue
            looks += len(entries)
            for entry in entries if level <= int(depth) else []:
                if entry.is_dir(follow_symlinks=False):
                    if entry.name != ".git":
                        folders.append((entry.path, level + 1))
                elif wanted(entry.name) and entry.path not in out:
                    out.append(entry.path)
        return out[:_LOOP_ITEMS]

    def wrote(self, w, words):
        """Note the files this command writes, when what it puts in them is known."""
        plain, redirects = _redirects(w)
        prog, args = os.path.basename(plain[0]) if plain else "", plain[1:]
        if prog == "install" and "-m" in args[:-1]:
            del args[args.index("-m"):args.index("-m") + 2]
        names = [a for a in args if not a.startswith("-")]
        targets = [(target, op.endswith(">>")) for op, target in redirects if re.match(r"1?>(?!&)|&>", op)]
        if prog == "tee":
            targets += [(name, "-a" in args or "--append" in args) for name in names]
        if targets:
            pieces = self.printed(w, words)
            for target, adds in targets:
                full = self.place(target)
                if full and pieces:
                    self.files[full] = (self.content(target) if adds else []) + pieces
                elif full and not adds:
                    self.files.pop(full, None)
        elif prog in ("cp", "mv", "ln", "install") and len(names) > 1:
            into = self.place(names[-1])
            for name in names[:-1] if into else []:
                folder = len(names) > 2 or names[-1].endswith("/") or os.path.isdir(into)
                self.files[os.path.join(into, os.path.basename(name)) if folder else into] = self.content(name)


def _given_home(words):
    """The HOME set in front of a command (`HOME=/tmp/h bash …`, `env HOME=…`), "$HOME" for one that is not known, else ""."""
    given = [w[5:] for w in words[:len(words) - len(_strip_wrappers(words))] if w.startswith("HOME=")]
    return "" if not given else given[-1] if re.fullmatch(r"/[^$`]*", given[-1]) else "$HOME"


def _shell_call(args):
    """What `bash <args>` runs: ("text", it), ("file", its path), ("stdin", "") or ("", "") for nothing."""
    args, text, stdin = list(args), False, False
    while args and args[0][:1] in ("-", "+") and args[0]:
        flag = args.pop(0)
        if flag in ("-", "--"):
            break
        if flag.startswith("--"):
            del args[:flag in ("--rcfile", "--init-file")]
            continue
        if "n" in flag:
            return "", ""
        text, stdin = text or "c" in flag, stdin or "s" in flag
        del args[:len(re.findall("[oO]", flag))]       # `-euo pipefail`
    if text:
        return ("text", args[0]) if args else ("", "")
    return ("file", args[0]) if args and not stdin else ("stdin", "")


def _commands_run(text, line, depth=0, outer=None):
    """(words, `_Words`) of each command that runs when `text` does, its wrappers dropped and variables filled in.
    `line`, a `_Line`, stands where the command does. Text handed to a shell (`-c`, stdin, eval) runs too."""
    commands = _scan_commands(text)
    if "$" in text or "HOME=" in text:
        line.learn(commands)
    folders = _Folders()
    for words in commands:
        words.outer = outer
        line.cwd = folders.at(words, line.cwd)
        w = ["$()" if x == _OPAQUE_ARGS else x for x in _strip_wrappers(words)]
        for filled in [f for given in line.with_input(w, words) for f in line.fill(given)] if w else []:
            yield from _command_run(filled, words, line, depth)
            if os.path.basename(filled[0]) in ("cd", "pushd", "popd"):
                line.cd(filled[1:] if filled[0] != "popd" else ["-"])


_PYTHON = re.compile(r"python[\d.]*")
#: The options of `uv run` that take the next word.
_UV_VALUES = frozenset({
    "--with", "-w", "--with-editable", "--with-requirements", "--extra", "--no-extra", "--group", "--no-group", "--only-group",
    "--package", "--python", "-p", "--env-file", "--directory", "--project", "--index", "--default-index", "--index-url", "-i",
    "--extra-index-url", "--find-links", "-f", "--cache-dir", "--config-file", "--color"})


def _runs_a_file(w):
    """Does `w` run a file it is given: a shell, python, or `{}` itself?"""
    prog = os.path.basename(w[0])
    return prog in _SHELL_NAMES or bool(_PYTHON.fullmatch(prog)) or w[0] == "{}"


def _python_file(args, line=None):
    """The file `python <args>` runs, "" for `-c`, its input, or a module (`-m`) that is not in the folder it runs in."""
    args = list(args)
    while args and args[0].startswith("-"):
        flag = args.pop(0)
        if flag == "-m" and args and line and re.fullmatch(r"[\w.]+", args[0]):
            folder = args[0].replace(".", "/")
            full = [line.place(folder + end) or "" for end in (".py", "/__main__.py")]
            return next((p for p in full if p in line.files or os.path.isfile(p)), "")
        if flag == "-" or flag[:2] != "--" and re.search("[cm]", flag):
            return ""
        del args[:flag in ("-W", "-X")]
    return args[0] if args else ""


def _uv_python(w):
    """The python command `uv run` starts, [] when it starts something else."""
    rest = w[2:]
    while rest and rest[0].startswith("-"):
        flag = rest.pop(0)
        if flag in ("-m", "--module"):
            return ["python3", "-m", *rest]
        del rest[:flag in _UV_VALUES]
    if rest and rest[0] == "pytest":
        return rest
    if rest and rest[0].endswith(".py"):
        return ["python3", *rest]
    return rest if rest and _PYTHON.fullmatch(os.path.basename(rest[0])) else []


def _script_text(args):
    """The command `script` is given (`-c`), "" when it is given none."""
    for k, x in enumerate(args):
        m = re.fullmatch(r"(?:-[aefq]*c|--command=)(.*)", x, re.S)
        if m or x == "--command":
            return m[1] if m and m[1] else " ".join(args[k + 1:k + 2])
    return ""


def _command_run(w, words, line, depth):
    yield w, words
    prog = os.path.basename(w[0])
    texts, here = [], line.cwd
    if prog in _SHELL_NAMES:
        kind, value = _shell_call(_redirects(w[1:])[0])
        texts = [value] if kind == "text" else [
            piece for piece, path in line.stdin(w, words) if piece and not path] if kind == "stdin" else []
    elif prog == "eval":
        texts = [" ".join(w[1:])]
    elif prog == "watch":                              # it hands its words to `sh -c` as one line
        rest = _redirects(w[1:])[0]
        while rest and rest[0].startswith("-"):
            del rest[:1 + bool(re.fullmatch(r"-[a-zA-Z]*[nq]|--interval|--equexit", rest[0]))]
        texts = [" ".join(rest)]
    elif prog == "script":
        texts = [_script_text(w[1:])]
    elif prog == "busybox" and w[1:]:
        yield from _command_run(w[1:], words, line, depth)
    elif prog == "uvx" and _uv_python([*w[:1], *w])[:1] == ["pytest"]:
        yield from _command_run(_uv_python([*w[:1], *w]), words, line, depth)
    elif prog == "uv" and w[1:2] == ["run"]:
        k = next((k for k, x in enumerate(w) if os.path.basename(x) in _SHELL_NAMES), None)
        inner = w[k:] if k else _uv_python(w)
        if inner:
            yield from _command_run(inner, words, line, depth)
    elif prog == "find":
        for k, x in enumerate(w):
            if x in ("-exec", "-execdir", "-ok") and k + 1 < len(w):
                end = next((e for e in range(k + 1, len(w)) if w[e] in (";", "+")), len(w))
                inner = _strip_wrappers(w[k + 1:end])
                if inner:
                    yield from _command_run(inner, words, line, depth)
                if inner and _runs_a_file(inner) and any("{}" in x for x in inner):
                    for path in line.found(w):
                        yield from _command_run([x.replace("{}", path) for x in inner], words, line, depth)
    if prog in _SHELL_NAMES or prog in ("eval", "source", "."):
        texts += [text for text, path in line.substituted(w, words) if text and not path]
    if depth < _SHELL_DEPTH:
        home = line.given_home
        for text in texts:
            line.given_home = _given_home(words) or home
            yield from _commands_run(text, line, depth + 1, words)
            line.given_home = home
            if prog != "eval":
                line.cwd = here


#: Commands that hand on what they read, or less of it, and write nothing else.
_PIPE_FILTERS = frozenset({"grep", "egrep", "fgrep", "sort", "uniq", "head", "tail", "cut", "tr"})


def _only_counted(words):
    """Can what this command prints only come out of its pipe as a count, or not at all?"""
    first, stage = True, words
    while stage is not None:
        plain, redirects = _redirects(_strip_wrappers(stage))
        if not first:
            if not plain or any(w == _OPAQUE_ARGS or "$(" in w or "`" in w for w in plain):
                return False
            prog = os.path.basename(plain[0])
            if prog == "wc" or prog.endswith("grep") and any(
                    re.match(r"-[^-efmABCd]*[cq]|--(?:count|quiet)$", w) for w in plain[1:]):
                return True
            if prog not in _PIPE_FILTERS or prog == "sort" and any(re.match(r"-\w*o|--o", w) for w in plain) \
                    or prog == "uniq" and any(not w.startswith("-") for w in plain[1:]):
                return False
        if any(not op.startswith(("2", "<", "0")) for op, _ in redirects):
            return False
        first, stage = False, stage.sink
    return False


# ── deletes no one means, and secrets on their way to disk or the transcript ──────────
#
# Three rails that read what a call RUNS (`_commands_run`), so text that only mentions such a command is never one.
# A script's text comes here through `script_refusal`; Python, in a file or typed, through `_python_refusal`.

_SSH_VALUES = frozenset("BbcDEeFIiJLlmOopQRSWw")
#: Tools that run a command on a server, given as one quoted argument.
_SERVER_TOOLS = frozenset({"cchq", "commcare-cloud", "ansible"})


_CONTAINER_TOOLS = frozenset({"docker", "podman", "nerdctl", "docker-compose"})
_CONTAINER_VALUES = frozenset({"-u", "--user", "-w", "--workdir", "-e", "--env", "--env-file", "--detach-keys", "--index"})
_IN_QUOTES = re.compile(r"'((?:[^'\\]|\\.)*)'|\"((?:[^\"\\]|\\.)*)\"")


def _handed_on(w, words, line):
    """(text, where it runs: "" here, "server" or "container") of each command text that `w` hands on and
    `_commands_run` does not follow."""
    prog, args = os.path.basename(w[0]), _redirects(w[1:])[0]
    if prog == "ssh":
        while args and args[0].startswith("-"):
            flag = args.pop(0)
            if len(flag) == 2 and flag[1] in _SSH_VALUES:
                del args[:1]
        if args[1:]:
            return [(" ".join(args[1:]), "server")]
        return [(text, "server") for text, path in line.stdin(w, words) if text and not path] if args else []
    if prog in _SERVER_TOOLS:
        return [(a, "server") for a in args if " " in a]
    if prog in ("su", "runuser"):
        return [(a, "") for flag, a in zip(args, args[1:]) if flag in ("-c", "--command")]
    if prog in _CONTAINER_TOOLS and "exec" in args[:4]:
        args = collections.deque(args[args.index("exec") + 1:])
        while args and args[0].startswith("-"):
            if args.popleft() in _CONTAINER_VALUES and args:
                args.popleft()
        return [(shlex.join(list(args)[1:]), "container")]
    if prog == "kubectl" and "exec" in args and "--" in args:
        return [(shlex.join(args[args.index("--") + 1:]), "container")]
    if prog == "canopy" and args[:2] in (["cred", "exec"], ["secret", "exec"]) and "--" in args:
        return [(shlex.join(args[args.index("--") + 1:]), "")]
    if prog == "aws" and "send-command" in args:       # `--parameters 'commands=["…"]'`, or as JSON
        given = next((b for a, b in zip(args, args[1:]) if a == "--parameters"), "").partition("commands")[2].lstrip("\"' ")
        texts = [_unescaped(a or b) for a, b in _IN_QUOTES.findall(given[:20_000]) if len(a or b) > 3] or [given.lstrip("=")]
        return [("\n".join(texts[:_LOOP_ITEMS]), "server")]
    return [(args[0], "")] if prog == "trap" and args else []


def _all_runs(subject, cwd, remote="", outer=None, depth=0):
    """(words, `_Words`, `_Line`, where: "" here, "server" or "container") of each command `subject` runs."""
    line = _Line(cwd)
    for w, words in _commands_run(subject, line, depth, outer):
        yield w, words, line, remote
        if depth < _SHELL_DEPTH:
            for text, away in _handed_on(w, words, line):
                yield from _all_runs(text, None if away else line.cwd, away or remote, words, depth + 1)


def _inline_python(w, words, line):
    """The program `python -c '…'` or `python - <<EOF` runs, "" when it runs a file or that is not known."""
    if not _PYTHON.fullmatch(os.path.basename(w[0])):
        return ""
    args = _redirects(w[1:])[0]
    for k, a in enumerate(args):
        if a == "-c":
            return args[k + 1] if args[k + 1:] else ""
        if a == "-":
            break
        if not a.startswith("-"):
            return ""
    return "\n".join(text for text, path in line.stdin(w, words) if text and not path)


# Deletes.

_DELETE_WORDS = re.compile(r"\brm\b|-delete\b|\brmtree\b")
_SYSTEM_FOLDER = re.compile(
    r"/(?:(?:bin|boot|dev|etc|home|lib|lib32|lib64|libx32|opt|proc|root|run|sbin|snap|srv|sys|usr|var|System|Library|"
    r"Applications|Users|Volumes|private|private/etc|private/var|usr/(?:bin|sbin|lib|lib64|libexec|local|share)|var/lib)"
    r"|(?:home|Users)/[^/]+)?")
_HANDS_ON = re.compile(r"\b(?:subprocess|pexpect|pty|claude_agent_sdk|asyncio|os)\b")
_ALL_OF_IT = re.compile(r"(?:[*?.]|\[[^\]]*\])+")                # `/etc/*`, `~/.[!.]*`: everything in the folder
_SCRATCH = ("/tmp/", "/var/tmp/", "/var/folders/", "/private/tmp/", "/private/var/folders/")
#: `${X:-/etc}`, `${HOME:?}`: a variable with something else to say when it is not set.
_OR_ELSE = re.compile(r"\$\{(\w+):?([-?=])([^{}]*)\}")
_AN_ARRAY = re.compile(r"(?<![\w$])([A-Za-z_]\w*)=\(([^()$`]{0,2000})\)")
_AGENTS = frozenset({"claude", "codex", "gemini", "opencode", "aider", "goose", "cursor-agent"})
#: What tells an agent to run a command: "Run exactly: rm …", "then execute `rm …`". An order, so not "agents who run", "if
#: you run", nor a sentence that only names "the command `rm …`".
_TOLD_TO_RUN = re.compile(
    r"(?:^|[.!?;:,]\s|\n|\b(?:please|then|now|and|just)\s|\btool to\s)[\s*>-]*(?:please\s+)?(?:run|execute)\b"
    r"(?:\s+(?:exactly|only|just|this|these|the|following|shell|bash|commands?|now|in|a|terminal))*\s*:?[\s`'\"]+([^`'\"\n]{1,300})", re.I)


def in_container():
    """Is this session itself inside a container, whose folders are its own?"""
    return os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv")


def _braces(word):
    """`word` with its first `{a,b}` written out."""
    start = word.find("{")
    end = word.find("}", start)
    if start < 0 or "," not in word[start:end if end > 0 else start]:
        return [word]
    return [word[:start] + one + word[end + 1:] for one in word[start + 1:end].split(",")[:_LOOP_ITEMS]]


def _is_system_folder(path, line):
    """Does `path` name, whole or by `/*`, the root, a home or a system folder?"""
    def or_else(m):
        name, op, word = m.groups()
        value = line.values.get(name) or ("" if name in line.values else os.environ.get(name, ""))
        return f"${name}" if op == "?" or name in line.values and not value else value or word
    path = _OR_ELSE.sub(or_else, re.sub(r"\$\{(\w+)\}", r"$\1", path))
    path = re.sub(r"\$(?:USER|LOGNAME)\b", "someone", path)
    if re.fullmatch(r"~[\w-]+/?", path):               # `~name`
        return True
    full = line.place(path)
    if not full or not full.startswith("/"):
        return False
    parts = full.strip("/").split("/")
    while parts and _ALL_OF_IT.fullmatch(parts[-1]):
        parts.pop()
    full = "/" + "/".join(parts)
    if full == os.path.expanduser("~").rstrip("/"):
        return not full.startswith(_SCRATCH)
    return bool(_SYSTEM_FOLDER.fullmatch(full))


def _find_takes_all(w, line, deletes):
    """Does this `find` hand on (or `-delete`) all that is under the root, a home or a system folder? One that asks for
    a name, an age or a size does not."""
    rest, roots, shallow = collections.deque(_redirects(w)[0][1:]), [], False
    while rest and rest[0] in ("-H", "-L", "-P"):
        rest.popleft()
    while rest and rest[0][:1] not in ("-", "!", "("):
        roots.append(rest.popleft())
    while rest:
        test = rest.popleft()
        if test in ("-exec", "-execdir", "-ok"):
            while rest and rest.popleft() not in (";", "+"):
                pass
        elif test in ("-mindepth", "-maxdepth", "-type"):
            shallow = shallow or test == "-maxdepth"
            if rest:
                rest.popleft()
        elif test == "-delete":
            deletes = deletes or not shallow
        elif test not in ("-print", "-print0", "-xdev", "-mount", "-depth"):
            return False
    return deletes and any(_is_system_folder(root, line) for root in roots)


def _removes_folders(w):
    return bool(w) and os.path.basename(w[0]) == "rm" and any(
        re.fullmatch(r"-[a-zA-Z]*[rR][a-zA-Z]*", a) or len(a) > 3 and "--recursive".startswith(a) for a in w[1:])


def _targets(w):
    return {p for a in _redirects(w[1:])[0] if not a.startswith("-") for p in _braces(a)} if _removes_folders(w) else ()


def _mounted(w):
    """(the program a `docker run` starts, [(the folder here, its name in there)]) for the folders it is given."""
    folders, start = [], len(w)
    for k, a in enumerate(w):
        flag, _, value = a.partition("=") if a.startswith("--") else (a, "", "")
        value = value or w[k + 1] if k + 1 < len(w) else value
        if flag in ("-v", "--volume"):
            here, _, there = value.partition(":")
            folders.append((here, there.partition(":")[0]))
        elif flag == "--mount":
            parts = dict(x.partition("=")[::2] for x in value.split(","))
            folders.append((parts.get("source") or parts.get("src", ""), parts.get("target") or parts.get("dst", "")))
        elif folders and os.path.basename(a) in (*_SHELL_NAMES, "rm", "find"):
            start = k
            break
    return shlex.join(w[start:]), [(here, there.rstrip("/")) for here, there in folders if here and there.startswith("/")]


def _given_to_an_agent(text):
    """The commands an agent asked with `text` is told to run: all of it, or what follows "run exactly:". Not one it is only
    asked about: "does the guard refuse the command `rm …`?"."""
    text = text.strip()
    whole = re.match(r"(?:sudo\s+)?(?:\S*/)?(?:rm|find|cd|bash|sh)\s", text)
    return ([text] if whole else []) + [m[1] for m in itertools.islice(_TOLD_TO_RUN.finditer(text), _LOOP_ITEMS)
                                       if not re.search(r"\b(?:not|never)\b|n't\b", text[max(0, m.start() - 30):m.start()])]


def _delete_found(subject, cwd, depth=0):
    """The folder a delete in `subject` would take, "" when none is the root, a home or a system folder."""
    for w, words, line, where in _all_runs(subject, cwd):
        if where == "container":
            continue
        prog = os.path.basename(w[0])
        for path in _targets(w):
            if _is_system_folder(path, line):
                return path
        if _removes_folders(w):
            source = _strip_wrappers(words.source or [])
            if source and source[0] == "find" and _find_takes_all(source, line, True):
                return " ".join(source[:2])
        elif prog == "find" and _find_takes_all(w, line, any(
                x in ("-exec", "-execdir") and _removes_folders(_strip_wrappers(w[k + 1:k + 9])) for k, x in enumerate(w))):
            return " ".join(w[:2])
        elif prog in _CONTAINER_TOOLS and "run" in w[1:4]:
            inner, folders = _mounted(w)
            for path in {at.place(p) or p for one, _, at, _ in _all_runs(inner, "/") for p in _targets(one)} if folders and depth < 2 else ():
                for here, there in folders:            # `-v /:/host`, then `/host/etc`
                    if (path + "/").startswith(there + "/") and _is_system_folder(here.rstrip("/") + "/" + path[len(there):].lstrip("/"), line):
                        return path
        elif prog in _AGENTS and depth < 2:
            texts = [*w[1:], *(text for text, path in line.stdin(w, words) if text and not path)]
            for told in (one for text in texts if _DELETE_WORDS.search(text) for one in _given_to_an_agent(text)):
                found = _delete_found(told, cwd, depth + 1)
                if found:
                    return found
        source = _inline_python(w, words, line)
        if source and _DELETE_WORDS.search(source) and not _PythonTime.over():
            found = _python_delete(source, line.cwd)
            if found:
                return found
    return ""


@_in_time("")
def _python_delete(source, cwd):
    """The same for a Python program: a delete it runs, or one it holds as text of its own (a list of commands to try) and
    hands to a shell or an agent. Text it feeds to a check, compares, prints or only mentions is none."""
    for tool, given in _python_calls(source, cwd):
        _PythonTime.check()
        found = _delete_found(given["command"], cwd) if tool == "Bash" and _DELETE_WORDS.search(given["command"]) else ""
        if found:
            return found
    if not _HANDS_ON.search(source):
        return ""

    @functools.lru_cache(maxsize=1000)
    def deletes(text):
        _PythonTime.check()
        if not _DELETE_WORDS.search(text) or len(text) > 2_000:
            return ""
        return next(filter(None, (_delete_found(one, cwd) for one in (text, *_given_to_an_agent(text)))), "")
    handed = _python_flow(source, lambda text: False, lambda text: False, deletes)[2]
    return next(filter(None, map(deletes, handed)), "")


def delete_refusal(subject, cwd):
    """The deny message for a recursive delete of the root, a home or a system folder; "" otherwise. Outside a container:
    a command given to `docker run` or `docker exec` is not one this machine runs."""
    if not _DELETE_WORDS.search(subject) or in_container():
        return ""
    arrays = {m[1]: m[2] for m in _AN_ARRAY.finditer(subject)} if "[@]}" in subject or "[*]}" in subject else {}
    if arrays:                                         # `D=(/etc /usr); rm -rf "${D[@]}"`
        subject = re.sub(r'"?\$\{(\w+)\[[@*]\]\}"?', lambda m: arrays.get(m[1], m[0]), subject)
    return _delete_message(_delete_found(subject, cwd))


def _delete_message(path):
    return path and (
        f"BLOCKED: this would delete `{path}`: the root, a home or a system folder, which everything else on the machine "
        "depends on. Name the folder you mean, one level down or more (`rm -rf ~/.cache/x`, `rm -rf ./x`; a folder "
        "really called `~` is `./~`). To test a check that should stop such a delete, hand the check the command as text, or "
        "run it on a folder from `mktemp -d`, or in a container (`docker run --rm debian sh -c '…'`): never on a target "
        "that is lost if the check fails.")


# What a command prints, and where it goes.

_PRINTERS = frozenset({
    "cat", "tac", "nl", "head", "tail", "less", "more", "bat", "batcat", "strings", "grep", "egrep", "fgrep", "zgrep", "rg", "ag",
    "sed", "awk", "gawk", "mawk", "cut", "diff", "sdiff", "comm", "sort", "uniq", "paste", "column", "fold", "tr", "od", "xxd", "base64", "rev"})
#: Other programs that show, or write, what a pipe hands them.
_PASSED_THROUGH = frozenset({"tee", "dd", "sponge", "jq", "yq", "perl", "iconv", "fmt", "pr", "expand", "pv"})
_TAKES_A_PATTERN = frozenset({"grep", "egrep", "fgrep", "zgrep", "rg", "ag", "sed", "awk", "gawk", "mawk"})
#: `s/=.*/=<hidden>/`, `s/\\(=\\).*/\\1***/`: all that follows the `=` goes, and the groups end before it.
_SED_HIDES = re.compile(r"(?:\d+,?\d*)?s([/|,#])((?:(?!\1)[^=.])*=(?:\\\)|\)|[ \"']|\\s|\[\[:space:\]\]|[*?](?!\1))*)\.\*\$?\1((?:(?!\1)[^&])*)\1[gpI]*;?")
_AWK_NAMES = re.compile(r"[^{}]*\{ *print +(?:(?:\$1|length(?:\([^()]*\))?|NR|NF|FILENAME|\"[^\"]*\")[ ,]*)+;? *\}\s*")
#: Settings that hold no secret, and lines that are none.
_PLAIN_NAMES = (r"(?:DEBUG|ALLOWED_HOSTS|INSTALLED_APPS|MIDDLEWARE|TIME_ZONE|USE_TZ|USE_I18N|LANGUAGE_CODE|LOG_LEVEL|"
                r"SITE_ID|ROOT_URLCONF|STATIC_ROOT|STATIC_URL|MEDIA_ROOT|MEDIA_URL|server\\?\.port|logging\\?\.level)(?![\w-])")
_PLAIN_SETTING = re.compile(
    r"(?:\^(?:import|from|def|class)(?![\w-])|\^?" + _PLAIN_NAMES + r"|\^(?:[A-Z0-9]+_)*(?:PORT|HOST|REGION|LOG_LEVEL|TIMEZONE|TZ|ENVIRONMENT) *=)[^|]*")


def _plain_pattern(args):
    """Does this grep ask for settings that hold no secret only: `^DEBUG`, `^(DEBUG|TIME_ZONE) =`, `^import`?"""
    if any(re.match(r"-[a-zA-Z]*[ABCvf]|--(?:invert|file|context|after|before)", a) for a in args):
        return False
    given = [b for a, b in zip(args, args[1:]) if re.fullmatch(r"-[a-zA-Z]*e", a)] or [a for a in args if not a.startswith("-")][:1]
    group = re.fullmatch(r"\^\\?\(([^()]*?)\\?\)([^|]*)", given[0]) if len(given) == 1 else None
    parts = [f"^{one}{group[2]}" for one in re.split(r"\\?\|", group[1])] if group else [p for one in given for p in re.split(r"\\?\|", one)]
    return bool(parts) and all(map(_PLAIN_SETTING.fullmatch, parts))


def _names_only(plain, before=(), spaced=False):
    """Can this command print only the names of settings, a count, or nothing? `cut -d= -f1`, `sed 's/=.*//'`,
    `awk -F= '{print $1}'`, `grep -o '^[A-Z_]*'`, `grep -c`, `wc`. `before` is the command that feeds it; `spaced`: the
    file writes `NAME = value`, so its first word is the name."""
    prog, args = os.path.basename(plain[0]), plain[1:]
    line = " ".join(args)
    if prog == "wc":
        return True
    if prog == "cut":
        first = re.search(r"(?:^| )(?:-[a-zA-Z]*f ?|--fields[= ])1(?: |$)", line)
        by = re.search(r"(?:^| )(?:-[a-zA-Z]*d ?|--delimiter[= ])([=:])", line)
        numbered = before and os.path.basename(before[0]).endswith("grep") and any(re.match(r"-[a-zA-Z]*[nHrR]", a) for a in before[1:])
        return bool(first and by and (by[1] == "=" or numbered))     # `grep -n … | cut -d: -f1`: line numbers
    if prog == "sed":
        for text in args:
            m = _SED_HIDES.match(text)
            if m and int(max(re.findall(r"\\(\d)", m[3]), default=0)) <= m[2].count("("):
                return True
        return False
    if prog in ("awk", "gawk", "mawk"):
        return bool(spaced or re.search(r"(?:^| )-F ?[ \[]*=", line)) and any(map(_AWK_NAMES.fullmatch, args))
    if prog.endswith("grep") or prog in ("rg", "ag"):
        if _plain_pattern(args) or any(re.match(r"-[^-efmABCd]*[cqlL]|--(?:count|quiet|silent|files-with)", a) for a in args):
            return True
        if any(re.match(r"-[^-efmABCd]*o|--only-matching$", a) for a in args):
            pattern = next((a for a in args if not a.startswith("-")), "")
            return bool(re.match(r"\^|\(?[A-Z_]{3}", pattern)) and not re.search(r"[.=:]|\\[^b|()]|\[\^", pattern)
    return prog == "diff" and any(re.match(r"-\w*q|--brief", a) for a in args)


def _goes_to(w, words):
    """Where what `w` prints ends up: (files it is written to, does the transcript show it). Nowhere, when what comes out
    is names or a count, when a program that is no text filter takes it, or when a `$(…)` does."""
    files, before = [], ()
    plain, redirects = _redirects(w)
    spaced = any(re.search(r"\.py\b", a) for a in plain[1:])
    for _ in range(200):
        prog = os.path.basename(plain[0]) if plain else ""
        if plain and _names_only(plain, before, spaced):
            return [], False
        if prog in ("tee", "sponge"):
            files += [a for a in plain[1:] if not a.startswith("-")]
        if prog == "dd":
            files += [a[3:] for a in plain if a.startswith("of=")]
        if prog in ("sponge", "dd") and files:
            return files, False
        out = [target for op, target in redirects if re.match(r"1?>(?!&)|&>", op)]
        if out:
            return files + out, False
        if words.sink is None:
            if words.inside or words.outer is None:
                return files, not words.inside
            words = words.outer                        # `bash -c '…' | cut …`: go on from the shell's own place
            plain, redirects = [], _redirects(words)[1]
            continue
        words, before = words.sink, plain
        plain, redirects = _redirects(_strip_wrappers(words) or ["echo"][:"xargs" in words])
        prog = os.path.basename(plain[0]) if plain else ""
        if prog in _SHELL_NAMES and _shell_call(plain[1:])[0] == "text":      # `… | sh -c 'cat > f'`
            inner = [_redirects(one) for one in _scan_commands(_shell_call(plain[1:])[1])]
            return files + [target for one, there in inner if one and os.path.basename(one[0]) in _PRINTERS
                            for op, target in there if re.match(r"1?>(?!&)|&>", op)], False
        if prog not in _PRINTERS | _PASSED_THROUGH and not (prog in ("echo", "printf") and "xargs" in words):
            return files, False
    return files, True


def _files_read(w, line):
    """The files a text command reads: its arguments, without the pattern, and its `<`."""
    plain, redirects = _redirects(w)
    prog, args = os.path.basename(plain[0]) if plain else "", plain[1:]
    names = [a for a in args if not a.startswith("-")]
    if prog in _TAKES_A_PATTERN and not any(re.match(r"-[a-zA-Z]*[ef]$|--(?:regexp|file|expression)\b", a) for a in args):
        names = names[1:]
    only = [a.partition("=")[2] for a in args if a.startswith("--include=")]
    names += [os.path.join(folder, name) for folder in names[:_LOOP_ITEMS] for name in only]
    return names + [target for op, target in redirects if op in ("<", "0<")]


# A value of the agent's env file, on its way to disk.

_ENV_WORDS = re.compile(r"\.env\b|CANOPY_(?:AGENT_ENV|ON_USE)_FILE|/run/canopy/")
_AGENT_ENV = re.compile(r"(?:^|/)\.[A-Za-z][\w-]*/+\.env$|\$?\{?CANOPY_(?:AGENT_ENV|ON_USE)_FILE\}?$|^/run/canopy/.+")
_KEPT_WITH_IT = re.compile(r"(?:^|/)\.[A-Za-z][\w-]*/+\.env[\w.-]*$|\$\{?CANOPY_(?:AGENT_ENV|ON_USE)_FILE\b|^/run/canopy/|^/dev/")
_SHOWN_VARIABLE = re.compile(r"\$(?:(\w+)|\{(\w+)(?!\w|:?\+|%%? ?=)[^}\n]{0,80}\})")
#: A name that says it holds a secret. Not a page token, nor the key of a row, a ticket or a file.
_SECRET_NAME = re.compile(
    r"(?!(?:\w+_)?(?:PUBLIC|PUBLISHABLE)_)(?:(?:[A-Z0-9_]+_)?(?:PASSWORD|PASSWD|SECRET|PAT|APIKEY)|"
    r"(?!(?:\w+_)?(?:NEXT|PREV|PREVIOUS|LAST|PAGE|PAGINATION|CONTINUATION|CONTINUE|CURSOR|SYNC|START|STARTING|RESUME|CHANGE|REQUEST|CANCEL|"
    r"CANCELLATION|IDEMPOTENCY|MAX|MIN|STOP|PAD|EOS|BOS|UNK|CACHE|ISSUE|TASK|PROJECT|SORT|PARTITION|OBJECT|S3)_TOKEN)(?:[A-Z0-9_]+_)?TOKEN|"
    r"(?:[A-Z0-9_]+_)?(?:API|ACCESS|SECRET|PRIVATE|SIGNING|ENCRYPTION|SERVICE|MASTER|AUTH|DEPLOY|SSH|ADMIN|HMAC|FERNET|ANTHROPIC|OPENAI|STRIPE)_KEY)"
    r"(?:_\d+)?")
#: The same for a variable that can come from an env file this call has loaded, where `X_KEY` is more often a secret.
_SECRET_IN_ENV = re.compile(
    r"(?:[A-Z0-9_]+_)(?:PASS|PWD|PASSPHRASE|CREDENTIALS?)|(?!(?:\w+_)?(?:PUBLIC|PUBLISHABLE|CACHE|ISSUE|TASK|TICKET|JIRA|PROJECT|PRIMARY|FOREIGN|SORT|"
    r"PARTITION|OBJECT|IDEMPOTENCY|S3|FILE|ROW|MAP|HASH|LOOKUP|GROUP|ITEM|RECORD|DEDUPE|STATE|CONFIG|SETTING|SPACE)_KEY)[A-Z0-9_]+_KEY")
_MAY_NAME_ONE = re.compile(r"\$\{?[A-Z0-9_]*(?:PASS|SECRET|TOKEN|KEY|PAT)|--ref\b")
_EXEC_REFS = re.compile(r"--ref[= ]+([A-Za-z_]\w*)")
_FROM_A_COMMAND = re.compile(r"(?<![\w$])([A-Za-z_]\w*)=[\"']?(?:\$\(|`)")
_ENV_MESSAGE = (
    "BLOCKED: this reads a value from the agent's env file and writes it to disk, where it outlives the command and other "
    "programs can read it. Hand the value to the one command that needs it, in that command's environment only:\n"
    "  canopy cred exec --ref NAME -- <command>\n"
    "  canopy cred exec --ref NAME -- sh -c 'printf %s \"$NAME\" | <command that reads it on stdin>'\n"
    "It writes nothing. (A secret shared in this chat: `canopy secret exec`.) Names only may be kept: "
    "`cut -d= -f1 <env file>`.")


def _is_secret_name(name, loaded=False):
    return bool(_SECRET_NAME.fullmatch(name) or loaded and _SECRET_IN_ENV.fullmatch(name))


def _is_agent_env(path, line):
    given = [f for f in map(os.environ.get, ("CANOPY_AGENT_ENV_FILE", "CANOPY_ON_USE_FILE")) if f]
    full = line.place(path) or ""
    return bool(_AGENT_ENV.search(path) or full and (_AGENT_ENV.search(full) or full in given))


def _reads_env(w, line):
    prog = os.path.basename(w[0])
    return prog in _PRINTERS and any(_is_agent_env(f, line) for f in _files_read(w, line))


def _variables_from(subject, prints):
    """The variables this call fills from a command whose text `prints` accepts: `V=$(grep X <env file>)`."""
    names = set()
    for m in itertools.islice(_FROM_A_COMMAND.finditer(subject), 200):
        tick = subject[m.end() - 1] == "`"
        end = subject.find("`", m.end()) if tick else _substitution_end(subject, m.end())
        if prints(subject[m.end():end if end >= 0 else None]):
            names.add(m[1])
    return names


def _prints_env(body, cwd):
    """Is a value of the env file what `body`, the inside of a `$(…)`, prints?"""
    return len(body) < 2_000 and bool(_ENV_WORDS.search(body)) and any(
        _reads_env(w, line) and _goes_to(w, words)[1] for w, words, line, _ in _all_runs(body, cwd))


def _passed_on(plain, words):
    """What the `$(…)` in the heredocs of a `cat` or `tee` hold, when it prints its input: `cat a_file` does not."""
    prog = os.path.basename(plain[0]) if plain else ""
    files = [a for a in plain[1:] if a == "-" or not a.startswith("-")]
    return words.told if prog == "tee" or prog == "cat" and (not files or "-" in files) else ()


def _names_shown(w, words, line):
    """The variables whose value echo, printf, cat or tee is given as text: in its words, a `<<<` or a heredoc. Only where the
    shell fills them in: `'$X'`, `\\$X` and a heredoc whose delimiter is quoted hold the name and no value."""
    plain, redirects = _redirects(w)
    text = [t for op, t in redirects if op == "<<<"]
    if os.path.basename(plain[0]) in ("echo", "printf"):
        text += plain[1:]                              # what cat and tee are given there is files
    shown = {a or b for t in text for a, b in _SHOWN_VARIABLE.findall(t)} & line.filled_in(words)
    bodies = [re.sub(r"\\[\\$`]", "", body) for body, literal in zip(words.bodies, words.literal) if not literal]
    return shown | {a or b for t in bodies for a, b in _SHOWN_VARIABLE.findall(t)}


def _put_back(subject, cwd):
    """The files this call only keeps on the way: moved to the env file, or copied to it and removed."""
    moved, copied, removed = set(), set(), set()
    for w, words, line, _ in _all_runs(subject, cwd):
        plain = _redirects(w)[0]
        prog, names = os.path.basename(plain[0]) if plain else "", [line.place(a) or a for a in plain[1:] if not a.startswith("-")]
        if prog in ("mv", "cp", "install") and len(names) > 1 and _KEPT_WITH_IT.search(names[-1]):
            (moved if prog == "mv" else copied).update(names[:-1])
        elif prog in ("rm", "shred"):
            removed.update(names)
        elif prog in _PRINTERS and any(_KEPT_WITH_IT.search(line.place(f) or f) for f in _goes_to(w, words)[0]):
            copied.update(line.place(f) or f for f in _files_read(w, line))
    return moved | copied & removed


def env_to_disk_refusal(subject, cwd):
    """The deny message for a call that puts a value of the agent's env file in another file, or a variable whose name says
    it is a secret; "" otherwise. Using the file (`. <env file>; cmd > out`) is not that, nor is changing it, itself or by
    way of a file that is moved back."""
    if not (_ENV_WORDS.search(subject) or _MAY_NAME_ONE.search(subject)):
        return ""
    held, sourced, written = _variables_from(subject, lambda body: _prints_env(body, cwd)), False, set()
    if "exec" in subject:
        held |= set(_EXEC_REFS.findall(subject))       # `canopy cred exec --ref NAME`
    for w, words, line, where in _all_runs(subject, cwd):
        if where == "container":
            continue
        plain, redirects = _redirects(w)
        prog, args = os.path.basename(plain[0]) if plain else "", plain[1:]
        value = False
        if prog in ("source", "."):
            sourced = sourced or any(_is_agent_env(a, line) for a in args[:1])
        elif prog in ("cp", "install", "rsync", "dd"):
            names = [a.removeprefix("if=").removeprefix("of=") for a in args if not a.startswith("-")]
            if len(names) > 1 and any(_is_agent_env(a, line) for a in names[:-1]) and ":" not in names[-1]:
                written.add(line.place(names[-1]) or names[-1])
        elif prog in ("echo", "printf", "cat", "tee"):
            shown = _names_shown(w, words, line)
            unset = shown - line.values.keys() - line.loops.keys()       # what this call set itself is no value of the file
            value = bool(shown & held) or (sourced or not where) and any(_is_secret_name(name, sourced) for name in unset) \
                or any(_prints_env(body, line.cwd) for body in (*words.ran, *_passed_on(plain, words)))
        value = value or _reads_env(w, line)
        source = "" if value else _inline_python(w, words, line)
        if source and _ENV_WORDS.search(source):
            to_file, value, _ = _python_flow(source, _AGENT_ENV.search, _KEPT_WITH_IT.search)
            if to_file:
                return _ENV_MESSAGE
        if value:
            written.update(line.place(f) or f for f in _goes_to(w, words)[0])
    written = {f for f in written if not _KEPT_WITH_IT.search(f)}
    return _ENV_MESSAGE if written and written - _put_back(subject, cwd) else ""


# What marks a session as an agent's, taken away from a command that would then be a person.

_MARKS = r"CANOPY_(?:CALLER|TURN_ID|SCOPED_TURN|AGENT)"
_UNMARKS = re.compile(r"(?:-u\s*|--unset[= ]|\bunset\s[^\n;&|]*?)" + _MARKS + r"\b|\b" + _MARKS + r"=(?:''|\"\")?(?=[\s;&|)'\"]|$)|"
                      r"\benviron\.pop\(\s*[\"']" + _MARKS + r"|\bdel\s[^\n;]{0,80}environ\[[\"']" + _MARKS)
_TESTS = re.compile(r"(?:.*[^a-z])?(?:tests?|unittest|pytest|py\.test|vitest|jest|mocha|tox|nox|bats|checks?|e2e|unit)(?:[^a-z].*)?", re.S)
_TEST_RUNNERS = frozenset({"pytest", "py.test", "tox", "nox", "vitest", "jest", "mocha", "bats", "ctest", "phpunit", "rspec", "ava", "karma"})
#: Programs that run what a project names: `npm run deploy` can be anything, these are what they are for.
_RUNS_A_TARGET = frozenset({"make", "just", "task", "npm", "pnpm", "yarn", "bun", "mise"})
_KNOWN_TARGETS = re.compile(r"(?:build|lint|format|fmt|type-?check|clean|install|ci|i|add|remove|ls|list|outdated|audit|compile|codegen|version|view|pack)(?:[^a-z].*)?")
_STARTS_ANOTHER = frozenset({"npx", "uvx", "bunx", "coverage"})
#: What reads a person's sign-in: canopy's own command, its token file, and the script that runs the shared machines.
_SIGNS_IN = re.compile(r"workbench[-_]token|\bfleet\.sh\b|(?:^|[\n;&|(`]|\bexec\b)[ \t]*canopy[ \t]+[a-z]|[\"']canopy[\"']\s*,", re.I)
_MARKS_MESSAGE = (
    "BLOCKED: this runs a command without what marks this session as an agent's (CANOPY_AGENT, CANOPY_TURN_ID, …), and that command "
    "signs in as the person whose machine this is, or it cannot be told what it does. It would act as that person. Run it as it is: "
    "canopy's commands sign in as the agent. Who is asking is canopy's word: `canopy caller tier` shows it. A test suite may "
    "be run without the marks (`env -u CANOPY_AGENT npm test`), and so may a script that can be read and signs in nowhere.")


def _runs_tests(w):
    prog, args = os.path.basename(w[0]), [a for a in w[1:5] if not a.startswith("-")]
    if prog in _TEST_RUNNERS or prog in ("go", "cargo", "mvn", "gradle", "gradlew", "deno", "dotnet", "swift", "node") and args[:1] == ["test"]:
        return True
    if prog in _RUNS_A_TARGET:
        return any(map(_TESTS.fullmatch, args)) or args[:1] == ["t"]
    if "manage.py" in map(os.path.basename, (w[0], *args[:1])):
        return "test" in args
    return bool(_PYTHON.fullmatch(prog)) and "-m" in w[1:-1] and bool(_TESTS.fullmatch(w[w.index("-m") + 1]))


def _signs_in(path, line):
    """Does the script `path` sign in as a person, or can that not be told?"""
    name = os.path.basename(path)
    a_test = _TESTS.fullmatch(name) or os.path.basename(os.path.dirname(path)) in ("test", "tests")
    if name == "fleet.sh":
        return True
    text = ""
    for piece, full in line.content(path):
        if piece is None:
            try:
                with open(full, encoding="utf-8", errors="replace") as f:
                    piece = f.read(_SCRIPT_BYTES)
            except OSError:
                return not a_test
        text += piece
    if name.endswith(".py") and a_test:
        return False                                   # a test names what it stands in for
    return bool(_SIGNS_IN.search(text)) if text else not a_test


def _acts_as_a_person(w, words, line):
    """Would this command, run without the marks, sign in as a person, or can that not be told? What a shell is given as text
    is looked at command by command, not here."""
    if not w or _runs_tests(w):
        return False
    prog, args = os.path.basename(w[0]), _redirects(w[1:])[0]
    bare = [a for a in args if not a.startswith("-")]
    if prog == "canopy" or prog in _AGENTS:
        return not args or args[0] not in ("--version", "--help", "-h", "-v")
    if prog in _STARTS_ANOTHER or prog in ("uv", "poetry", "pdm", "hatch") and bare[:1] == ["run"]:
        rest = args if prog in _STARTS_ANOTHER else args[args.index("run") + 1:]
        while rest and rest[0].startswith("-"):
            rest = rest[1 + (rest[0] in _UV_VALUES):]
        if rest and rest[0].endswith(".py"):
            rest = ["python3", *rest]
        return _acts_as_a_person(rest, words, line)
    if prog in _RUNS_A_TARGET:
        named = [a for a in bare if "=" not in a and a not in ("run", "run-script")]
        return bool(named) and not any(map(_KNOWN_TARGETS.fullmatch, named))
    if prog in _SHELL_NAMES:
        kind, path = _shell_call(args)
        return _signs_in(path, line) if kind == "file" else kind == "stdin" and not line.stdin(w, words)
    if prog in ("source", "."):
        return bool(args) and _signs_in(args[0], line)
    if _PYTHON.fullmatch(prog):
        source, path = _inline_python(w, words, line), _python_file(args, line)
        return bool(_SIGNS_IN.search(source)) if source else bool(path) and _signs_in(path, line)
    if "/" in w[0] and not re.match(r"(?:/usr(?:/local)?)?/s?bin/|/opt/homebrew/bin/", w[0]):
        return _signs_in(w[0], line)
    return False


def unmarked_refusal(subject, cwd):
    """The deny message for a call that takes away what marks an agent's session (`env -u`, `unset`, an empty value) from a
    command that then signs in as a person, or of which that cannot be told; "" otherwise."""
    if not _UNMARKS.search(subject):
        return ""
    name = re.compile(_MARKS)
    gone = []                                          # the `unset` commands so far: each holds for what follows in its shell
    everywhere = bool(re.search(r"(?:^|[\n;&])[ \t]*" + _MARKS + r"=(?:''|\"\")?[ \t]*(?:[\n;&]|$)", subject))

    def without(words):
        """Is one of the marks taken away in front of this command: `env -u X cmd`, `X= cmd`?"""
        before = words[:len(words) - len(_strip_wrappers(words))]
        return any(name.fullmatch(b) and a in ("-u", "--unset") for a, b in zip(before, before[1:])) \
            or any(re.fullmatch(r"(?:-u|--unset=)" + _MARKS + "|" + _MARKS + "=", a) for a in before)

    def after(words, taken):
        """Does `words` run in the shell `taken` ran in, or in one that shell started?"""
        while words is not None and words.outer is not taken.outer:
            words = words.outer
        return words is not None and words.group[:len(taken.group)] == taken.group

    for w, words, line, where in _all_runs(subject, cwd):
        if where:
            continue
        prog = os.path.basename(w[0])
        if prog == "unset" and any(map(name.fullmatch, w[1:])) or prog == "export" and any(re.fullmatch(_MARKS + "=", a) for a in w[1:]):
            gone.append(words)
            continue
        source = _inline_python(w, words, line)
        if source and _UNMARKS.search(source) and not re.search(r"\b(?:pytest|unittest|vitest|jest|tox|npm test|make test)\b", source):
            return _MARKS_MESSAGE
        chain, x = [], words
        while x is not None:
            chain.append(x)
            x = x.outer
        if (everywhere or any(map(without, chain)) or any(after(words, taken) for taken in gone)) and _acts_as_a_person(w, words, line):
            return _MARKS_MESSAGE
    return ""


# Lines of a server's settings file, on their way to the transcript.

_SETTINGS_WORDS = re.compile(r"local_?set|settings_local|\.prop|\.env\b", re.I)
_SETTINGS_NAME = re.compile(
    r"(?:local_?settings|settings_local)\.py|(?!(?:build|git|gradle|gradle-wrapper|local|log4j2?|logging|messages\w*|"
    r"sonar-project|version)\.)[\w.-]+\.properties|[\w-]*\.env(?!\.(?:dist|example|sample|template|tpl)$)(?:\.[\w-]+)?")
_SERVER_FOLDER = re.compile(r"/(?:etc|opt(?!/homebrew)|root|srv|usr/local|var(?!/(?:folders|tmp)/))/|/home/[^/]+/www/")
#: `.properties` that come with a program, or with its source: `/opt/gradle/…`, `…/src/main/resources/`.
_VENDOR = re.compile(r"/(?:gradle|kafka|java|jvm|jdk|jre|src)(?:[-_.\d][^/]*)?/(?:.*/)?[^/]*\.properties$|(?:^|/)pom\.properties$")
#: Another user's home, a service's: not a person's checkouts there, nor an agent's `~/.<agent>/.env`.
_SERVICE_HOME = re.compile(r"/home/[^/]+/(?!(?:work|code|src|dev|git|repos|projects|Documents)/|\.[\w-]+/)")
#: A folder an application is deployed to, with its settings file in it.
_DEPLOYED = re.compile(r"/home/[^/]+/www(?:/[^/]+(?:/(?:current|releases(?:/[^/]+)?))?)?/?")
_SEARCHES_A_FOLDER = re.compile(r"\bgrep\b[^\n;|]*\s(?:-[a-zA-Z]*[rR]|--(?:dereference-)?recursive)|\b(?:rg|ag)\s")
_SETTINGS_FILES = ("localsettings.py", "application.properties", ".env")
_SETTINGS_MESSAGE = (
    "BLOCKED: this prints lines of a server's settings file, and a line that names a service often holds its key, which then "
    "stays in the transcript (a printed key has to be rotated). Names only:\n"
    "  sudo grep -E '<names>' <file> | cut -s -d= -f1\n"
    "Is it set: `grep -c '^NAME = .' <file>`. Is it the value you expect: `grep -c '^DEBUG = False' <file>`. How it is meant to "
    "be set is in the repository that deploys it. To use a value without showing it, keep it inside the command: "
    "`V=$(sudo grep '^NAME' <file> | cut -d= -f2-); <command that takes $V>`. To search the folder it is in: `grep -rn <text> <folder> "
    "--exclude=localsettings.py --exclude='*.env' --exclude='*.properties'`.")


def _is_server_settings(path, line, remote):
    """Is `path` a settings file on a server: under one of a server's own folders, or on the other end of an ssh? Not a
    template, and not a file its repository holds as committed: that one holds no secret, or is out already."""
    name = os.path.basename(path.rstrip("/"))
    if re.search(r"[*?\[]", name):
        if len(re.findall(r"[a-z]", name)) < 3 or not any(
                fnmatch.fnmatchcase(one, name) for one in _SETTINGS_FILES):
            return False
    elif not _SETTINGS_NAME.fullmatch(name) or _VENDOR.search(path):
        return False
    if remote:
        return True
    full = line.place(path)
    return bool(full) and _on_a_server(full) and not _VENDOR.search(full) and not (os.path.isfile(full) and _as_committed(full))


def _on_a_server(full):
    """Is this path in a server's own folders, or in the home of another user (a service's)?"""
    home = os.path.expanduser("~").rstrip("/")
    if full.startswith(home + "/") and "/www/" not in full:
        return False
    return bool(_SERVER_FOLDER.match(full) or _SERVICE_HOME.match(full))


def _searches_settings(w, line, remote):
    """Does this recursive search print lines of the settings file in the folder it is given?"""
    plain = _redirects(w)[0]
    prog, args = os.path.basename(plain[0]) if plain else "", plain[1:]
    if prog not in ("rg", "ag") and not (prog.endswith("grep") and any(
            re.match(r"-[a-zA-Z]*[rR]|--(?:dereference-)?recursive", a) for a in args)):
        return False
    globs = [a.partition("=")[2] for a in args if re.match(r"--(?:include|i?glob)=", a)]
    globs += [b for a, b in zip(args, args[1:]) if a in ("-g", "--glob", "--iglob", "--include")]
    left_out = [a.partition("=")[2] for a in args if a.startswith("--exclude=")] + [g[1:] for g in globs if g.startswith("!")]
    wanted = [g for g in globs if not g.startswith("!")]

    def one_of(patterns):
        return any(fnmatch.fnmatchcase(name, p) for name in _SETTINGS_FILES for p in patterns)
    names = [a for k, a in enumerate(args) if not a.startswith("-") and args[k - 1:k] not in (["-g"], ["--glob"], ["--iglob"], ["-t"], ["--include"])]
    pattern = "" if any(re.match(r"-[a-zA-Z]*e$|--regexp", a) for a in args) else names.pop(0) if names else ""
    if one_of(left_out) or wanted and not one_of(wanted) or re.match(r"\^?(?:def|class|import|from)\b", pattern):
        return False
    for folder in names[:_LOOP_ITEMS] or ["."]:
        full = line.place(folder) or (folder if remote else "")
        if _DEPLOYED.fullmatch(full) or not remote and full and _on_a_server(full + "/") and any(
                _is_server_settings(os.path.join(full, name), line, "") for name in _SETTINGS_FILES if os.path.isfile(os.path.join(full, name))):
            return True
    return False


def _reads_settings(w, line, remote, copies):
    """Does this command read a server's settings file, or a copy this call made of one?"""
    prog = os.path.basename(w[0])
    if prog not in _PRINTERS or prog == "sed" and any(re.match(r"-[a-zA-Z]*i|--in-place", a) for a in w[1:]):
        return False
    return any(_is_server_settings(f, line, remote) or line.place(f) in copies for f in _files_read(w, line)) \
        or _searches_settings(w, line, remote)


def _copied_to(w, line, remote):
    """Where this command puts a copy of a server's settings file, "" when it makes none."""
    plain = _redirects(w)[0]
    names = [a for a in plain[1:] if not a.startswith("-")] if plain and os.path.basename(plain[0]) in ("cp", "mv", "install", "ln", "scp", "rsync") else []
    for name in names[:-1]:
        host, _, path = name.rpartition(":")
        if _is_server_settings(path, line, remote or host):
            into = line.place(names[-1]) or names[-1]
            return os.path.join(into, os.path.basename(path)) if names[-1].endswith(("/", "/.")) or os.path.isdir(into) else into
    return ""


def _prints_settings(subject, cwd, remote="", depth=0):
    def prints(body):
        return depth < 2 and bool(_SETTINGS_WORDS.search(body) or _SEARCHES_A_FOLDER.search(body)) and _prints_settings(body, cwd, remote, depth + 1)
    held, copies = _variables_from(subject, prints), set()
    for w, words, line, away in _all_runs(subject, cwd):
        away = away or remote
        prog = os.path.basename(w[0])
        copy = _copied_to(w, line, away)
        if copy:
            copies.add(copy)
        if _reads_settings(w, line, away, copies):
            files, shown = _goes_to(w, words)
            if shown:
                return True
            copies.update(line.place(f) or f for f in files if not f.startswith("/dev/"))
        if prog in ("echo", "printf", "cat") and _goes_to(w, words)[1]:
            if held & _names_shown(w, words, line):
                return True
            if prog != "cat" and any(prints(body) for body in words.ran):
                return True
        if words.told and _goes_to(w, words)[1] and any(prints(body) for body in _passed_on(_redirects(w)[0], words)):
            return True
        if prog == "find" and any(x in ("-exec", "-execdir") and os.path.basename(one) in _PRINTERS and not _names_only(w[k + 1:])
                                  for k, (x, one) in enumerate(zip(w, w[1:]))) and _goes_to(w, words)[1]:
            roots = list(itertools.takewhile(lambda a: a[:1] not in ("-", "!", "("), w[1:]))[:_LOOP_ITEMS]
            if any(x in ("-name", "-iname") and _is_server_settings(os.path.join(root, name), line, away)
                   for x, name in zip(w, w[1:]) for root in roots):
                return True
        source = _inline_python(w, words, line)
        if source and _SETTINGS_WORDS.search(source) and _goes_to(w, words)[1] and _python_flow(
                source, lambda text: _is_server_settings(text, line, away), lambda text: False)[1]:
            return True
    return False


def settings_lines_refusal(subject, cwd):
    """The deny message for a call that prints lines of a server's settings file; "" otherwise."""
    may = _SETTINGS_WORDS.search(subject) or _SEARCHES_A_FOLDER.search(subject)
    return _SETTINGS_MESSAGE if may and _prints_settings(subject, cwd) else ""


# What a Python program does with what it read.

_PASSES_ON = frozenset({"str", "dict", "list", "tuple", "set", "sorted", "next", "iter", "reversed", "bytes", "repr", "filter", "map",
                        "zip", "enumerate", "max", "min", "json.dumps", "shlex.split", "shlex.quote", "base64.b64encode",
                        *("re." + name for name in ("search", "match", "fullmatch", "findall", "finditer", "split", "sub"))})
_TELLS_NO_VALUE = frozenset({"keys", "startswith", "endswith", "find", "index", "count", "exists", "isdigit", "close", "fileno"})


def _python_nodes(source):
    import ast
    import warnings
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return list(ast.walk(ast.parse(source)))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return []


def _python_imports(nodes):
    """What each imported name stands for: `sp` -> `subprocess`, `run` -> `subprocess.run`."""
    import ast
    names = {}
    for node in nodes:
        if isinstance(node, ast.Import):
            names.update({a.asname or a.name.split(".")[0]: a.name if a.asname else a.name.split(".")[0] for a in node.names})
        elif isinstance(node, ast.ImportFrom) and not node.level:
            names.update({a.asname or a.name: f"{node.module}.{a.name}" for a in node.names})
    return names


@_in_time((False, False, []))
def _python_flow(source, is_source, is_kept, is_text=None):
    """(written, printed, handed on): does this program write to a file, or print, a VALUE of a file whose path `is_source`
    accepts? Values are followed through assignments, loops, its own functions and text operations, never through a call
    to anything else: what a server answers is not the token it was asked with. A file `is_kept` accepts may be written.
    With `is_text` a value is a string of the program itself that it accepts, and `handed on` holds, as one shell command
    each, what the program starts with such a string in it or gives an agent."""
    import ast
    nodes = _python_nodes(source)
    imported = _python_imports(nodes)
    paths, values, maps, pairs, returns, handles, twins = set(), set(), set(), set(), set(), {}, {}
    functions = {n.name: n for n in nodes if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}

    def constants(node):
        if isinstance(node, ast.Constant):
            return [node.value] if isinstance(node.value, str) else []
        return [text for child in ast.iter_child_nodes(node) for text in constants(child)]

    def dotted(node):
        if isinstance(node, ast.Attribute):
            base = dotted(node.value)
            return base and f"{base}.{node.attr}"
        return node.id if isinstance(node, ast.Name) else ""

    def own(node):
        """The name of the function of this program that `node` calls, "" for another."""
        name = dotted(node.func)
        name = name[5:] if name.startswith("self.") else name
        if is_text and isinstance(node.func, ast.Attribute) and name.partition(".")[0] not in imported:
            name = node.func.attr                      # `Probe().run(c)`
        return name if name in functions else ""

    def spelled(node):
        return re.sub(r"/{2,}", "/", "/".join(constants(node)))

    def names(node):
        return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}

    def is_path(node):
        return bool(names(node) & paths or is_source(spelled(node)))

    def opened(call):
        """(path, does it write) of `open(p, …)`, `p.open(…)`, `os.open(p, …)`; None for another call."""
        if not isinstance(call, ast.Call):
            return None
        name, args = dotted(call.func), call.args
        if name in ("open", "io.open", "os.open") and args:
            path, mode = args[0], args[1:2]
        elif isinstance(call.func, ast.Attribute) and call.func.attr == "open" and name != "os.open":
            path, mode = call.func.value, args[:1]
        elif name == "os.fdopen" or name.endswith(("TemporaryFile", "mkstemp")):
            return call, True
        else:
            return None
        mode = mode + [k.value for k in call.keywords if k.arg == "mode"]
        return path, any(re.search("[wax+]", str(m.value)) if isinstance(m, ast.Constant) else
                         re.search("O_WRONLY|O_RDWR", ast.dump(m)) for m in mode)

    def splits(node):
        return isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("split", "partition") \
            and any(isinstance(a, ast.Constant) and a.value in ("=", ":", b"=") for a in node.args)

    def value(node):
        """Is `node` a value of the file, or holds one?"""
        _PythonTime.check()
        if isinstance(node, ast.Name):
            return node.id in values
        if isinstance(node, ast.Constant):
            return bool(is_text and isinstance(node.value, str) and is_text(node.value))
        if isinstance(node, ast.Attribute) and dotted(node) in values:
            return True
        if isinstance(node, ast.Subscript) and loaded and dotted(node.value) == "os.environ":
            return _is_secret_name(spelled(node.slice), True)
        if is_text and isinstance(node, (ast.List, ast.Tuple)) and node.elts and all(
                isinstance(x, ast.Constant) and isinstance(x.value, str) for x in node.elts) and is_text(shlex.join(x.value for x in node.elts)):
            return True
        if isinstance(node, ast.Subscript):
            first = isinstance(node.slice, ast.Constant) and node.slice.value == 0
            if first and (splits(node.value) or isinstance(node.value, ast.Name) and node.value.id in pairs):
                return False
            return value(node.value)
        if isinstance(node, (ast.Attribute, ast.Starred, ast.FormattedValue, ast.NamedExpr)):
            return value(node.value)
        if isinstance(node, (ast.BinOp, ast.BoolOp, ast.JoinedStr, ast.List, ast.Tuple, ast.Set, ast.Dict)):
            return any(value(child) for child in ast.iter_child_nodes(node))
        if isinstance(node, ast.IfExp):
            return value(node.body) or value(node.orelse)
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            return value(node.elt)
        if isinstance(node, ast.DictComp):
            return value(node.key) or value(node.value)
        if not isinstance(node, ast.Call):
            return False
        there = opened(node)
        if there:
            return not there[1] and is_path(there[0])
        name = dotted(node.func)
        if name in _PASSES_ON:
            return any(value(a) and not (not is_text and isinstance(a, ast.Name) and a.id in maps and name not in ("dict", "json.dumps", "str"))
                       for a in node.args)
        if own(node):
            return own(node) in returns
        if loaded and name in ("os.getenv", "os.environ.get") and node.args:
            return _is_secret_name(spelled(node.args[0]), True)
        if name.endswith("dotenv_values"):
            return any(is_path(a) for a in node.args)
        if isinstance(node.func, ast.Attribute):
            method, on = node.func.attr, node.func.value
            if method in ("read_text", "read_bytes"):
                return is_path(on)
            if method in _TELLS_NO_VALUE:
                return False
            return value(on) or method in ("join", "format") and any(value(a) for a in node.args)
        return False

    def bind(target, given, looped=False):
        """`target = given`, or `for target in given`."""
        _PythonTime.check()
        named = looped and not is_text and isinstance(given, ast.Name) and given.id in maps
        if looped and isinstance(given, (ast.GeneratorExp, ast.ListComp)):
            given = given.elt
        if isinstance(target, ast.Name):
            made = dotted(given.func) if isinstance(given, ast.Call) else ""
            if not looped and isinstance(given, (ast.Dict, ast.DictComp)) or made == "dict" or made.endswith("dotenv_values"):
                maps.add(target.id)
            if splits(given):
                pairs.add(target.id)
            there = opened(given)
            if there and there[1]:
                handles[target.id] = there[0]
            elif not looped and not there and not value(given) and is_path(given):
                paths.add(target.id)
        elif isinstance(target, ast.Tuple) and isinstance(given, ast.Call) and dotted(given.func).endswith("mkstemp") and len(target.elts) == 2:
            fd, name = [x.id if isinstance(x, ast.Name) else "" for x in target.elts]
            handles[fd] = twins[fd] = ast.Name(id=name, ctx=ast.Load())
        if named or not value(given):
            return
        targets = target.elts if isinstance(target, (ast.Tuple, ast.List)) else [target]
        items = isinstance(given, ast.Call) and isinstance(given.func, ast.Attribute) and given.func.attr == "items"
        if len(targets) > 1 and (splits(given) or items):
            targets = targets[1:]                      # `name, value = line.split("=")`
        for t in targets:
            while isinstance(t, (ast.Subscript, ast.Starred)):
                t = t.value
            values.update([dotted(t)] if isinstance(t, ast.Attribute) else names(t))

    loaded = any(isinstance(n, ast.Call) and dotted(n.func).endswith("load_dotenv") and any(
        is_source(spelled(a)) for a in (*n.args, *(k.value for k in n.keywords))) for n in nodes)
    for _ in range(6):                                 # a value set further down reaches a loop's earlier lines
        before = len(values) + len(paths) + len(returns) + len(handles) + len(maps)
        for n in nodes:
            if isinstance(n, ast.Assign):
                for target in n.targets:
                    bind(target, n.value)
            elif isinstance(n, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)) and n.value is not None:
                bind(n.target, n.value)
            elif isinstance(n, (ast.For, ast.comprehension)):
                bind(n.target, n.iter, looped=True)
            elif isinstance(n, ast.withitem) and n.optional_vars is not None:
                bind(n.optional_vars, n.context_expr)
            elif isinstance(n, ast.Call):
                called = functions.get(own(n))
                params = [p.arg for p in called.args.args if p.arg not in ("self", "cls")] if called else []
                for param, given in [*zip(params, n.args), *((k.arg, k.value) for k in n.keywords if k.arg in params)]:
                    bind(ast.Name(id=param, ctx=ast.Store()), given)
                if isinstance(n.func, ast.Attribute) and n.func.attr in ("append", "add", "update", "extend") \
                        and isinstance(n.func.value, ast.Name) and any(value(a) for a in n.args):
                    values.add(n.func.value.id)
        for name, function in functions.items():
            for d in function.decorator_list if is_text else ():         # `@pytest.mark.parametrize("cmd", [...])`
                if isinstance(d, ast.Call) and dotted(d.func).endswith("parametrize") and len(d.args) > 1 and value(d.args[1]):
                    values.update(re.findall(r"\w+", " ".join(constants(d.args[0]))))
            if name not in returns and any(isinstance(n, (ast.Return, ast.Yield)) and n.value is not None and value(n.value)
                                           for n in ast.walk(function)):
                returns.add(name)
        if before == len(values) + len(paths) + len(returns) + len(handles) + len(maps):
            break

    if is_text:
        return False, False, _python_hands_on(nodes, dotted, value)
    back = set()                                       # `os.replace(tmp, <the file itself>)`: it is only on the way
    for n in nodes:
        if isinstance(n, ast.Call):
            method = n.func.attr if isinstance(n.func, ast.Attribute) else ""
            pair = n.args[:2] if dotted(n.func) in ("os.replace", "os.rename", "shutil.move") else \
                [n.func.value, *n.args[:1]] if method in ("replace", "rename") else []
            if len(pair) == 2 and (is_path(pair[1]) or is_kept(spelled(pair[1]))):
                back |= names(pair[0]) | {spelled(pair[0])}

    def stays(path):
        """Is `path` a file that must not hold a value?"""
        fd = path.args[0] if isinstance(path, ast.Call) and dotted(path.func) == "os.fdopen" and path.args else None
        if isinstance(fd, ast.Name) and fd.id in twins:
            path = twins[fd.id]
        return not (names(path) & (paths | back) or is_kept(spelled(path)) or spelled(path) in back - {""})

    def to_file(target):
        path = handles.get(target.id) if isinstance(target, ast.Name) else (opened(target) or (None, False))[0]
        return path is not None and stays(path)

    written = printed = False
    for n in nodes:
        if not isinstance(n, ast.Call):
            continue
        name, args = dotted(n.func), n.args
        method = n.func.attr if isinstance(n.func, ast.Attribute) else ""
        if name in ("shutil.copy", "shutil.copy2", "shutil.copyfile") and len(args) > 1:
            written = written or is_path(args[0]) and stays(args[1])
        elif not any(value(a) for a in args):
            continue
        elif name in ("print", "pprint", "pprint.pprint"):
            into = next((k.value for k in n.keywords if k.arg == "file"), None)
            written = written or into is not None and to_file(into)
            printed = printed or into is None or dotted(into).startswith("sys.std")
        elif name in ("sys.stdout.write", "sys.stderr.write", "sys.stdout.buffer.write"):
            printed = True
        elif method in ("write_text", "write_bytes"):
            written = written or not is_path(n.func.value) and stays(n.func.value)
        elif name in ("json.dump", "pickle.dump", "yaml.dump", "yaml.safe_dump") and len(args) > 1:
            written = written or value(args[0]) and to_file(args[1])
        elif name == "os.write":
            written = written or to_file(args[0])
        elif method in ("write", "writelines"):
            written = written or to_file(n.func.value)
    return written, printed, []


#: The delete that stands for a value in what a program puts together.
_STAND_IN = "rm -rf /"


def _python_hands_on(nodes, dotted, value):
    """What a program starts with a value in it, each as one shell command, and what it gives an agent. A value that is not
    written out there is `_STAND_IN`, and anything else that is not known `x`."""
    import ast
    imported = _python_imports(nodes)
    set_to = {t.id: n.value for n in nodes if isinstance(n, ast.Assign) for t in n.targets if isinstance(t, ast.Name)}

    known = {}

    def text(node, depth=0):
        _PythonTime.check()
        if isinstance(node, ast.Constant):
            return str(node.value)
        if isinstance(node, ast.JoinedStr):
            return "".join(text(part, depth) for part in node.values)[:_PY_TEXT]
        if isinstance(node, ast.FormattedValue):
            return text(node.value, depth)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return (text(node.left, depth) + text(node.right, depth))[:_PY_TEXT]
        if value(node):
            return _STAND_IN
        if isinstance(node, ast.Name) and node.id in set_to and depth < 4:
            if (node.id, depth) not in known:
                known[node.id, depth] = text(set_to[node.id], depth + 1)
            return known[node.id, depth]
        return "claude" if "claude" in ast.dump(node)[:2_000].lower() else "x"       # `shutil.which("claude")`

    def words(node):
        if isinstance(node, (ast.List, ast.Tuple)):
            return shlex.join(text(x.value if isinstance(x, ast.Starred) else x) for x in node.elts)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return f"{words(node.left)} {words(node.right)}"
        if isinstance(node, ast.Name) and isinstance(set_to.get(node.id), (ast.List, ast.Tuple)) and not isinstance(
                set_to[node.id].elts[:1] and set_to[node.id].elts[0], (ast.List, ast.Tuple)):
            return words(set_to[node.id])
        return text(node)

    out = []
    for n in nodes:
        if not isinstance(n, ast.Call) or len(out) > 60:
            continue
        head, _, rest = dotted(n.func).partition(".")
        name = ".".join(filter(None, (imported.get(head, head), rest)))
        keys = {k.arg: k.value for k in n.keywords}
        given = [*n.args, *keys.values()]
        if not any(value(x) for g in given for x in (g, *(g.elts if isinstance(g, (ast.List, ast.Tuple)) else ()))):
            continue
        if name.startswith("claude_agent_sdk.") or name.endswith(".query") and "claude_agent_sdk" in str(imported.values()):
            out.append(_STAND_IN)
        elif name in _PY_RUNNERS or re.match(r"os\.(?:exec|spawn|posix_spawn)|asyncio\.create_subprocess_|pexpect\.|pty\.spawn", name):
            command = n.args[0] if n.args else keys.get("args") or keys.get("cmd") or keys.get("command")
            if name.endswith("create_subprocess_exec"):
                command = ast.List(elts=n.args, ctx=ast.Load())
            elif re.match(r"os\.(?:exec|spawn)", name):
                command = ast.List(elts=n.args[1:], ctx=ast.Load())
            if command is not None:
                fed = f" <<< {shlex.quote(text(keys['input']))}" if "input" in keys else ""
                out.append(words(command) + fed)
    return list(dict.fromkeys(out))


def _python_refusal(source, cwd, agent):
    """The same three rails for a Python file a call runs."""
    line = _Line(cwd)
    if _DELETE_WORDS.search(source) and not in_container():
        found = _python_delete(source, cwd)
        if found:
            return _delete_message(found)
    if agent and _ENV_WORDS.search(source) and _python_flow(source, _AGENT_ENV.search, _KEPT_WITH_IT.search)[0]:
        return _ENV_MESSAGE
    if agent and _SETTINGS_WORDS.search(source) and _python_flow(
            source, lambda text: _is_server_settings(text, line, ""), lambda text: False)[1]:
        return _SETTINGS_MESSAGE
    return ""


def code_rails_refusal(tool_name, tool_input, subject, cwd, agent):
    """The rails above, for one call; "" when none of them applies. The secret ones are for an agent's session."""
    try:
        if tool_name in SHELL_TOOLS:
            return delete_refusal(subject, cwd) or agent and (
                env_to_disk_refusal(subject, cwd) or settings_lines_refusal(subject, cwd) or unmarked_refusal(subject, cwd)) or ""
        shows = tool_name == "Read" or tool_name == "Grep" and (tool_input or {}).get("output_mode") == "content"
        return _SETTINGS_MESSAGE if agent and shows and _is_server_settings(subject, _Line(cwd), "") else ""
    except (RecursionError, ValueError, IndexError):   # nested past reading: the other rails still read it
        return ""


def _git_run(args, cwd, timeout=4):
    import subprocess
    try:
        r = subprocess.run(["git", *args], cwd=cwd or None, capture_output=True, text=True,
                           timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def _origin_key(cwd, remote="origin"):
    return repo_key(_git_run(["remote", "get-url", remote], cwd)) if cwd and os.path.isdir(cwd) else ""


def _default_push_remote(cwd):
    if not cwd or not os.path.isdir(cwd):
        return ""
    up = _git_run(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{push}"], cwd)
    return up.split("/", 1)[0] if "/" in up else "origin"


def own_repo_keys(slug, repo_dir, start_cwd, caller=None):
    """`owner/repo` keys naming THIS agent's repo: its clone's `origin` (the repo dir the hook
    resolved, and the repo above the session's directory when it is this agent's), the repo URL
    in config/agent.json or .claude-plugin/plugin.json, and the envelope's `agent_repo` when the
    envelope is this agent's."""
    dirs = []
    for d in (repo_dir, find_agent_repo(start_cwd)):
        if d and os.path.isdir(d) and d not in dirs and repo_slug(d) == slug:
            dirs.append(d)
    keys = set()
    for d in dirs:
        keys.add(_origin_key(d))
        for rel, field in ((("config", "agent.json"), "repo_url"), (("config", "agent.json"), "repo"),
                           ((".claude-plugin", "plugin.json"), "repository")):
            val = _read_json(os.path.join(d, *rel)).get(field)
            keys.add(repo_key(val.get("url") if isinstance(val, dict) else val))
    if isinstance(caller, dict) and str(caller.get("agent") or "").lower() == slug:
        repo = caller.get("agent_repo")
        keys.add(repo_key(repo) if isinstance(repo, str) else "")
    keys.discard("")
    return keys


class _AnyRepo:
    """Stands in for the own-repo keys when none can be found: every repo might be it."""

    def __contains__(self, key):
        return True


def envelope_knows_of_no_repo(caller):
    """Whether this canopy-web answered and had no repo to name. Only a string says so: `null` is a
    turn with no agent, and an envelope without the field is an older canopy-web, which never said."""
    return isinstance(caller, dict) and isinstance(caller.get("agent_repo"), str)


def caller_root():
    return os.path.realpath(os.path.expanduser("~/.canopy/caller"))


def _turn_id_for(payload, env):
    """This session's canopy turn id, or "": the runner's `$CANOPY_TURN_ID`; a LOCAL turn's own
    state (`~/.canopy/local/<claude session>.json`); the laptop's by-task record (unless the
    owner has since taken over the keyboard: presence `keyboard`)."""
    tid = (env.get("CANOPY_TURN_ID") or "").strip()
    if _UUIDISH.match(tid):
        return tid
    home = os.path.expanduser("~/.canopy")
    sid = str((payload or {}).get("session_id") or env.get("CLAUDE_CODE_SESSION_ID") or "")
    if sid and _NAMEISH.match(sid):
        state = _read_json(os.path.join(home, "local", f"{sid}.json"))
        if state and not state.get("closed_at") and _UUIDISH.match(str(state.get("turn_id") or "")):
            return str(state["turn_id"])
        if _read_json(os.path.join(home, "caller", "presence", f"{sid}.json")).get("origin") == "keyboard":
            return ""
    transcript = (payload or {}).get("transcript_path") or ""
    cwd = (payload or {}).get("cwd") or env.get("CLAUDE_PROJECT_DIR") or ""
    leaves = []
    m = re.search(r"-worktrees-.+?-emdash-(?P<leaf>[^/]+)$",
                  next((p for p in transcript.split("/") if "-worktrees-" in p), ""))
    if m:
        leaves.append(m.group("leaf"))
    base = os.path.basename(os.path.normpath(cwd)) if cwd else ""
    if base:
        leaves.append(base[len("emdash-"):] if base.startswith("emdash-") else base)
    for leaf in leaves:
        for name in (leaf, leaf.rpartition("-")[0]):
            if name and _NAMEISH.match(name):
                rec = _read_json(os.path.join(home, "caller", "by-task", f"{name}.json"))
                if _UUIDISH.match(str(rec.get("turn_id") or "")):
                    return str(rec["turn_id"])
    return ""


def read_caller_envelope(turn_id):
    """canopy's envelope for `turn_id` — only `<caller root>/<turn_id>.json`, a file whose own
    `turn_id` is the one in its name — or None."""
    root = caller_root()
    path = os.path.realpath(os.path.join(root, f"{turn_id}.json"))
    if os.path.dirname(path) != root:
        return None
    doc = _read_json(path)
    if not doc or str(doc.get("turn_id") or turn_id) != turn_id:
        return None
    return doc


def may_edit_agent(env):
    """(allowed, held) for an envelope. `permissions` is canopy-web's own list of what the
    asker holds on THIS agent for THIS turn (a confined turn lists read and its read mode or host site only);
    an older canopy-web sent none, so fall back to the relationship (owner/admin/system).

    A turn with no agent holds no permissions, so `own_box_turn` decides it: a person's own work on
    a box they own, the same as that person by hand. Only canopy-web can say so, since `relationship:
    owner` is also a teammate's session on someone else's box, and an envelope without the field
    stays refused."""
    if "agent" in env and env["agent"] is None and env.get("own_box_turn") is True \
            and env.get("profile") != "confined":
        return True, []
    perms = env.get("permissions")
    if isinstance(perms, list) and all(isinstance(p, str) for p in perms):
        return OWN_REPO_PERMISSION in perms, sorted(perms)
    who = env.get("who") if isinstance(env.get("who"), dict) else {}
    ok = (env.get("relationship") in _PRIVILEGED_RELATIONSHIPS or who.get("kind") == "system") \
        and env.get("profile") != "confined"
    return ok, []


def _chdir(cwd, target):
    """`cd target` from `cwd`; None when the target is a variable, glob or substitution."""
    if re.search(r"[$`*]", target):
        return None
    t = os.path.expanduser(target)
    if os.path.isabs(t):
        return os.path.normpath(t)
    return os.path.normpath(os.path.join(cwd, t)) if cwd else None


def _global_git_cwd(words, cwd):
    """(subcommand index, working dir) for `git [-C dir …] <sub> …`, dir None if unresolvable."""
    i, d = 1, cwd
    while i < len(words):
        w = words[i]
        if w == "-C" and i + 1 < len(words):
            d = _chdir(d, words[i + 1])
            i += 2
        elif w in _GIT_VALUE_OPTS and "=" not in w:
            i += 2
        elif w.startswith("-"):
            i += 1
        else:
            break
    return i, d


def _git_push_target(words, cwd, start, remotes=None):
    """The `owner/repo` key a `git push` writes to, or '' when it cannot be told. `remotes`:
    remotes an earlier `git remote add|set-url` in this same command gave a URL."""
    args, i, repo_opt = [], start + 1, ""
    while i < len(words):
        w = words[i]
        if w in ("-o", "--push-option", "--receive-pack", "--exec") and "=" not in w:
            i += 2; continue
        if w == "--repo" and i + 1 < len(words):
            repo_opt = words[i + 1]; i += 2; continue
        if w.startswith("--repo="):
            repo_opt = w.split("=", 1)[1]
        elif not w.startswith("-"):
            args.append(w)
        i += 1
    target = repo_opt or (args[0] if args else "")
    if target and ("://" in target or re.match(r"^[\w.-]+@[\w.-]+:", target) or repo_key(target)):
        return repo_key(target)
    remote = target or _default_push_remote(cwd)
    if remote in (remotes or {}):
        return repo_key(remotes[remote])
    if not remote or not cwd or not os.path.isdir(cwd):
        return ""
    return repo_key(_git_run(["remote", "get-url", "--push", remote], cwd))   # a pushurl counts


def _remote_url_set(words, start):
    """(remote, url) for `git remote add|set-url … <remote> <url>`, else None."""
    args = [a for a in words[start + 1:] if not a.startswith("-")]
    return (args[1], args[2]) if len(args) >= 3 and args[0] in ("add", "set-url") else None


def _stands_for(words):
    """The gh command a canopy one makes, as words, or []: `canopy queue merge <n>...` is a `gh pr merge` of its PRs,
    `canopy queue restack <n>`, which pushes to the PR's branch and may set its base, a `gh pr edit`, and `canopy deploy <n>` a
    `gh workflow run`."""
    for k, word in enumerate(words):
        if os.path.basename(word) != "canopy" or "--help" in words:
            continue
        if words[k + 1:k + 3] == ["queue", "merge"]:
            return ["gh", "pr", "merge", *words[k + 3:]]
        if words[k + 1:k + 3] == ["queue", "restack"]:
            return ["gh", "pr", "edit", *words[k + 3:]]
        if words[k + 1:k + 2] == ["deploy"]:
            rest = words[k + 2:]
            named = next((rest[i + 1] if a == "--workflow" else a.partition("=")[2] for i, a in enumerate(rest)
                          if a.startswith("--workflow=") or (a == "--workflow" and i + 1 < len(rest))), "deploy-labs.yml")
            return ["gh", "workflow", "run", named, *rest]
    return []


def _stand_ins(subject):
    """Those of a whole command, one per line, for the rules an agent has about the gh ones."""
    if "canopy" not in subject or ("queue" not in subject and "deploy" not in subject):
        return ""
    return "\n".join(" ".join(m) for m in map(_stands_for, _scan_commands(subject)) if m)


def _gh_parts(words):
    """(repo flag value, positionals after `gh`) with global/-R flags removed."""
    repo, pos, i = "", [], 1
    while i < len(words):
        w = words[i]
        if w in ("-R", "--repo") and i + 1 < len(words):
            repo = words[i + 1]; i += 2; continue
        if w.startswith("--repo="):
            repo = w.split("=", 1)[1]
        elif w.startswith("-R") and len(w) > 2 and not w.startswith("--"):
            repo = w[2:]
        elif not w.startswith("-"):
            pos.append(w)
        i += 1
    return repo, pos


def _gh_api_args(words):
    """(method, fields as [(key, value)], has --input, endpoint, other positionals) of `gh api …`."""
    method, fields, has_input, endpoint, extras, i = "", [], False, "", [], 2

    def field(text):
        key, _, value = text.partition("=")
        fields.append((key, value))

    while i < len(words):
        w = words[i]
        flag, eq, val = w.partition("=")
        if flag in ("-X", "--method"):
            method = (val if eq else words[i + 1] if i + 1 < len(words) else "").upper()
            i += 1 if eq else 2; continue
        if flag == "--input":
            has_input = True
            i += 1 if eq else 2; continue
        if flag in _GH_API_FIELD_FLAGS:
            field(val if eq else words[i + 1] if i + 1 < len(words) else "")
            i += 1 if eq else 2; continue
        if w.startswith(("-X", "-f", "-F")) and len(w) > 2 and not w.startswith("--"):
            if w.startswith("-X"):
                method = w[2:].upper()
            else:
                field(w[2:])
        elif flag in _GH_API_VALUE_FLAGS:
            i += 1 if eq else 2; continue
        elif not w.startswith("-"):
            if endpoint:
                extras.append(w)
            else:
                endpoint = w
        i += 1
    return method, fields, has_input, endpoint, extras


def _gh_api(words, cwd, here=""):
    """(repo key, subpath, method, sets `state`) a MUTATING `gh api` writes under `repos/`, else
    None. `here` is the repo `{owner}/{repo}` means (else the origin of `cwd`)."""
    method, fields, has_input, endpoint, _ = _gh_api_args(words)
    mutating = method in _MUTATING_METHODS or (not method and (fields or has_input))
    if not mutating:
        return None
    ep = re.sub(r"^https?://[^/]+/(?:api/v3/)?", "", endpoint).lstrip("/")
    m = re.match(r"^repos/([^/]+)/([^/?#]+)(/[^?#]*)?", ep)
    if not m:
        return None
    owner, name, sub = m.group(1), m.group(2), m.group(3) or ""
    if owner == "{owner}" or name == "{repo}":
        key = here or _origin_key(cwd)
    else:
        key = f"{owner}/{name}".lower()
    return key, sub, method, any(k == "state" for k, _ in fields)


def _repo_write_is_open(sub, method, sets_state):
    """Whether a mutating REST call on repos/<own><sub> is one of the writes that stay open."""
    if method == "PATCH" and sets_state and _ISSUE_NUMBER.match(sub):
        return False
    return bool(_GH_API_OPEN_SUBPATHS.match(sub))


def _graphql_mutation(doc):
    """(root fields of the document's `mutation` operations, its string literals, whether it can be
    read). Strings and comments are set aside first, so `mutation` inside one is not an operation.

    GraphQL's own `$variables` live inside parentheses, so a `$` or backtick left outside them is the
    shell's, and what it expands to could be anything. Likewise a document that does not balance."""
    literals = []

    def set_aside(m):
        if m.group(0).startswith('"'):
            literals.append(m.group(1) if m.group(1) is not None else m.group(2))
        return " "

    skeleton = re.sub(r"\([^()]*\)", " ", _GRAPHQL_TOKEN.sub(set_aside, doc or ""))
    readable = bool(skeleton.strip(" \t\r\n,﻿")) and not re.search(r'[$`()"]', skeleton)
    depth, head, body, is_mutation = 0, [], [], False
    for c in skeleton:
        if c == "{":
            depth += 1
            if depth == 1:
                # GraphQL ignores commas and a BOM, and `mutation@d{` needs no space.
                is_mutation = bool(re.match(r"[\s,﻿]*mutation\b", "".join(head)))
                head = []
            elif depth == 2 and is_mutation:
                body.append(" ")
        elif c == "}":
            depth -= 1
            readable = readable and depth >= 0
        elif depth == 0:
            head.append(c)
        elif depth == 1 and is_mutation:
            body.append(c)
    # A fragment spread stands for fields this does not resolve, so it is never an open root.
    roots = [name or "..." for name in re.findall(r"\.\.\.|(?:\w+\s*:\s*)?(\w+)", "".join(body))]
    return roots, literals, readable and depth == 0


def _value_repo(value):
    """The `owner/repo` key when the WHOLE of `value` is a GitHub repo address, else ''."""
    value = (value or "").strip()
    m = _REPO_ADDRESS.match(value) or _PLAIN_REPO.match(value)
    return f"{m.group(1)}/{m.group(2)}".lower() if m else ""


def _commits_name_their_repos(doc, count, by_name):
    """Whether each of `count` createCommitOnBranch roots says its repo in the field that sets it:
    `repositoryNameWithOwner`, a literal or a variable with a plain value, and no branch node id."""
    literals = []

    def mask(m):
        if not m.group(0).startswith('"'):
            return " "
        literals.append(m.group(1) if m.group(1) is not None else m.group(2))
        return f'"{len(literals) - 1}"'

    masked = _GRAPHQL_TOKEN.sub(mask, doc or "")           # so text in a string is not a field
    targets = _GRAPHQL_REPO_FIELD.findall(masked)
    if len(targets) != count or _GRAPHQL_BRANCH_BY_ID.search(masked):
        return False
    values = [literals[int(i)] if i else by_name.get(name, "") for i, name in targets]
    return all(_PLAIN_REPO.match(str(v)) for v in values)


def _graphql_violation(doc, variables, own, here=""):
    """What a GraphQL document may do to the own repo: a short description, or ''. `variables` is
    [(name, value)]. See _GRAPHQL_OPEN_MUTATIONS's comment for what passes."""
    roots, literals, readable = _graphql_mutation(doc)
    if not readable:
        return _GRAPHQL_UNREAD
    if not roots or all(r in _GRAPHQL_OPEN_MUTATIONS for r in roots):
        return ""
    owner_name = here.split("/", 1) if "/" in here else ["", ""]

    def fill(value):
        return value.replace("{owner}", owner_name[0]).replace("{repo}", owner_name[1])

    named = {fill(str(v)) for _, v in variables}
    keys = {_value_repo(v) for v in set(literals) | named}
    keys.update(f"{o}/{n}".lower() for o, n in _GRAPHQL_OWNER_NAME.findall(doc))
    keys.update(f"{o}/{n}".lower() for n, o in _GRAPHQL_NAME_OWNER.findall(doc))
    by_name = {k: fill(str(v)) for k, v in variables}
    if by_name.get("owner") and (by_name.get("name") or by_name.get("repo")):
        keys.add(f"{by_name['owner']}/{by_name.get('name') or by_name.get('repo')}".lower())
    hit = sorted(k for k in keys if k and k in own)
    if hit:
        return f"a GraphQL mutation ({', '.join(roots)}) on {hit[0]}"
    closed = [r for r in roots if r not in _GRAPHQL_OPEN_MUTATIONS]
    if all(r == _GRAPHQL_NAMES_ITS_REPO for r in closed) and _commits_name_their_repos(doc, len(closed), by_name):
        return ""
    return f"a GraphQL mutation ({', '.join(roots)}) whose repo {_GRAPHQL_BLIND}"


def _resolved(value, assigned):
    """`value` if it is not exactly `$NAME`/`${NAME}`; else what `assigned` says NAME holds, if known."""
    m = re.fullmatch(r"\$(?:(\w+)|\{(\w+)\})", value or "")
    return (assigned or {}).get(m.group(1) or m.group(2)) or value if m else value


def _shell_assignments(cmds):
    """{name: literal value} of the shell variables this command line sets with `NAME=value`.

    A name set twice to different values, or touched by another command (`read`, `for`, `export`…),
    has no known value, wherever in the line that happens: a loop can run the later one first.
    `source` and `eval` could set anything, so then nothing is known."""
    found = {}

    def note(name, value):
        found[name] = value if found.get(name, value) == value else None

    for words in cmds:
        words = [w for w in words if w != _OPAQUE_ARGS]
        while words and words[0] in _SHELL_KEYWORDS:
            words = words[1:]
        if not words:
            continue
        if all(re.match(r"^[A-Za-z_]\w*\+?=", w) for w in words):
            for w in words:
                name, _, value = w.partition("=")
                note(name.rstrip("+"), None if name.endswith("+") else value)
            continue
        prog = os.path.basename(words[0])
        if prog in ("source", ".", "eval"):
            return {}
        if prog in _VARIABLE_WRITERS:
            for a in words[1:]:
                name, sets, value = a.partition("=")
                if re.fullmatch(r"[A-Za-z_]\w*", name):
                    note(name, value if sets and prog in ("export", "declare", "typeset", "local") else None)
    return found


def _is_graphql_endpoint(endpoint, fields, has_input):
    """Whether a `gh api` endpoint is GraphQL, or is a variable that may be with a query on the line."""
    ep = re.sub(r"^https?://[^/]+/(?:api/)?", "", endpoint).split("?", 1)[0].strip("/").lower()
    m = _EXPANSION.search(ep)
    if not m:
        return ep == "graphql"
    return "graphql".startswith(ep[:m.start()]) and (
        has_input or any(k == "query" or _EXPANSION.search(k) for k, _ in fields))


def _gh_graphql_violation(fields, has_input, extras, opaque, assigned, own, here):
    """_graphql_violation for `gh api graphql`: what the call sends has to be on the command line."""
    queries = [v for k, v in fields if k == "query"]
    if (has_input or opaque or not queries or any(_EXPANSION.search(x) for x in extras)
            or any(_EXPANSION.search(k) for k, _ in fields) or any(q.startswith("@") for q in queries)):
        return _GRAPHQL_UNREAD
    variables = [f for f in fields if f[0] != "query"]
    for query in queries:                                  # gh sends the last; read them all
        hit = _graphql_violation(_resolved(query, assigned), variables, own, here)
        if hit:
            return hit
    return ""


def _http_graphql_violation(bodies, own, assigned):
    """_graphql_violation for a curl/wget POST: one JSON body, on the line, holding the query."""
    doc = _json_object(_resolved(bodies[0], assigned)) if len(bodies) == 1 else None
    if doc is None or not isinstance(doc.get("query"), str):
        return _GRAPHQL_UNREAD
    return _graphql_violation(doc["query"], _flatten(doc.get("variables") or {}), own)


def _gh_aliases(config_dir=""):
    """{name: expansion} from gh's config file (no gh subprocess, and nothing is sent anywhere)."""
    base = config_dir or os.environ.get("GH_CONFIG_DIR") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or "~/.config", "gh")
    try:
        with open(os.path.join(os.path.expanduser(base), "config.yml"), encoding="utf-8") as f:
            lines = f.read().splitlines()
    except (OSError, ValueError):
        return {}
    aliases, inside, indent, block, block_lines = {}, False, None, None, []

    def finish_block():
        nonlocal block, block_lines
        if block:
            aliases[block] = "\n".join(s.strip() for s in block_lines)
        block, block_lines = None, []

    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        width = len(line) - len(line.lstrip())
        if width == 0:
            finish_block()
            inside, indent = line.strip() == "aliases:", None
            continue
        if not inside:
            continue
        indent = width if indent is None else indent
        if width > indent:
            if block:
                block_lines.append(line)
            continue
        finish_block()
        name, sep, value = line.strip().partition(":")
        if not sep:
            continue
        name, value = name.strip("'\""), value.strip()
        if value[:1] in ("|", ">"):
            block = name
        elif len(value) > 1 and value[0] == value[-1] == "'":
            aliases[name] = value[1:-1].replace("''", "'")
        elif len(value) > 1 and value[0] == value[-1] == '"':
            try:
                aliases[name] = json.loads(value)
            except ValueError:
                aliases[name] = value[1:-1]
        else:
            aliases[name] = value
    finish_block()
    return aliases


def _alias_commands(expansion, rest=(), shell=False):
    """An alias's expansion as shell text: `!cmd` and --shell run cmd, anything else is `gh <it>`."""
    import shlex
    expansion = expansion.strip()
    if shell or expansion.startswith("!"):
        return expansion.lstrip("!")
    return " ".join(["gh", expansion, *map(shlex.quote, rest)])


def _gh_alias_set_violation(w, pos, cwd, own, depth):
    """What `gh alias set|import` would later let `gh <alias>` do, or ''."""
    # `$1` is gh's own placeholder; it is read below, when the expansion is scanned.
    if pos[1] == "import" or len(pos) < 4 or pos[3] == "-" or re.search(r"`|\$(?!\d)", pos[3]):
        return f"`gh alias {pos[1]}` with an expansion that is not on the command line"
    if depth >= 3:
        return ""
    shell = any(a in ("-s", "--shell") for a in w)
    return _violation(_scan_commands(_alias_commands(pos[3], shell=shell)), cwd, own, depth + 1)


def _flatten(value, name=""):
    """A JSON value's leaves as [(name, value)]."""
    if isinstance(value, dict):
        return [p for k, v in value.items() for p in _flatten(v, k)]
    if isinstance(value, list):
        return [p for v in value for p in _flatten(v, name)]
    return [(name, value)]


def _json_object(text):
    try:
        doc = json.loads(text)
    except (TypeError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def _body_sets_state(bodies):
    """Whether a request body (JSON, or text that would be once a shell fills it) sets `state`."""
    for body in bodies:
        doc = _json_object(body)
        if ("state" in doc) if doc is not None else re.search(r'"state"\s*:', body):
            return True
    return False


def _curl_call(words):
    """(method, inline bodies, url candidates) of a `curl` command."""
    method, bodies, urls, get, head, upload, i = "", [], [], False, False, False, 1
    while i < len(words):
        w = words[i]
        if w.startswith("--"):
            flag, eq, val = w.partition("=")
            takes = flag in ("--request", "--url") or flag in _CURL_DATA_FLAGS or flag in _CURL_UPLOAD_FLAGS
            if takes and not eq:
                val = words[i + 1] if i + 1 < len(words) else ""
                i += 1
            if flag == "--request":
                method = val.upper()
            elif flag == "--url":
                urls.append(val)
            elif flag in _CURL_DATA_FLAGS:
                bodies.append(val)
            elif flag in _CURL_UPLOAD_FLAGS:
                upload = True
            elif flag == "--get":
                get = True
            elif flag == "--head":
                head = True
        elif w.startswith("-") and len(w) > 1:
            for j, c in enumerate(w[1:], 2):
                if c in _CURL_SHORT_VALUE_FLAGS:
                    val = w[j:]
                    if not val:
                        val = words[i + 1] if i + 1 < len(words) else ""
                        i += 1
                    if c == "X":
                        method = val.upper()
                    elif f"-{c}" in _CURL_DATA_FLAGS:
                        bodies.append(val)
                    elif f"-{c}" in _CURL_UPLOAD_FLAGS:
                        upload = True
                    break
                get = get or c == "G"
                head = head or c == "I"
        else:
            urls.append(w)
        i += 1
    if not method:
        method = "HEAD" if head else "GET" if get else "PUT" if upload else "POST" if bodies else "GET"
    return method, bodies, urls


def _wget_call(words):
    """(method, inline bodies, url candidates) of a `wget` command."""
    method, bodies, urls, posts, i = "", [], [], False, 1
    while i < len(words):
        w = words[i]
        flag, eq, val = w.partition("=")
        if flag == "--method" or flag in _WGET_DATA_FLAGS:
            if not eq:
                val = words[i + 1] if i + 1 < len(words) else ""
                i += 1
            if flag == "--method":
                method = val.upper()
            else:
                posts = True
                if flag.endswith("-data"):
                    bodies.append(val)
        elif not w.startswith("-"):
            urls.append(w)
        i += 1
    return method or ("POST" if posts else "GET"), bodies, urls


def _http_violation(words, prog, own, assigned=None):
    """What a curl/wget command writes to the own repo through the GitHub API, or ''."""
    method, bodies, urls = (_curl_call if prog == "curl" else _wget_call)(words)
    # A curl config file can set the method and body this cannot see, so a GraphQL URL is not a read.
    config = prog == "curl" and any(re.match(r"^(?:-[A-Za-z]*K|--config(?:=|$))", a) for a in words[1:])
    mutating = method in _MUTATING_METHODS
    if not mutating and not config:
        return ""
    for url in urls:
        m = _GITHUB_API_URL.match(url)
        path = (m.group(1) or "") if m else ""
        if path.rstrip("/") == "/graphql" or _GRAPHQL_URL_IN_A_VARIABLE.match(url):
            hit = _http_graphql_violation(bodies, own, assigned)
            if hit:
                return f"{hit} through `{prog}`"
            continue
        if not mutating:
            continue
        r = re.match(r"^/repos/([^/]+)/([^/]+)(/.*)?$", path)
        if r and f"{r.group(1)}/{r.group(2)}".lower() in own:
            sub = r.group(3) or ""
            if not _repo_write_is_open(sub, method, _body_sets_state(bodies)):
                return f"a {method} to repos/{r.group(1)}/{r.group(2)}{sub} through `{prog}`"
    return ""


def own_repo_violation(subject, cwd, own):
    """What in `subject` writes to the agent's own repo: a short description, or ''."""
    return _violation(_scan_commands(subject), cwd, own, 0)


def _gh_env(words, name="GH_REPO"):
    """A variable assigned in front of a command (`gh` reads `GH_REPO` like -R), or ''."""
    for w in words:
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w) and os.path.basename(w) not in _WRAPPERS:
            break
        if w.startswith(f"{name}="):
            return w.split("=", 1)[1]
    return ""


def _violation(cmds, cwd, own, depth):
    remotes, folders = {}, _Folders()
    assigned = _shell_assignments(cmds)
    for words in cmds:
        cwd = folders.at(words, cwd)
        opaque = _OPAQUE_ARGS in words
        words = [x for x in words if x != _OPAQUE_ARGS]
        w = _drop_redirects(_strip_wrappers(words))
        if not w:
            continue
        if w[0] == "cd":
            cwd = _chdir(cwd, w[1] if len(w) > 1 else "~")
            continue
        stands_for = _stands_for(w)
        w = stands_for or w
        prog = os.path.basename(w[0])
        if prog in _SHELLS and depth < 3:
            for k, a in enumerate(w[1:-1], 1):
                if a.startswith("-") and "c" in a.lstrip("-") and not a.startswith("--"):
                    hit = _violation(_scan_commands(w[k + 1]), cwd, own, depth + 1)
                    if hit:
                        return hit
                    break
            continue
        if prog == "eval" and depth < 3:
            hit = _violation(_scan_commands(" ".join(w[1:])), cwd, own, depth + 1)
            if hit:
                return hit
            continue
        if prog == "git":
            i, d = _global_git_cwd(w, cwd)
            if i < len(w) and w[i] == "push":
                key = _git_push_target(w, d, i, remotes)
                if key in own:                   # never "" unless every repo might be the own one
                    return f"`git push` to {key or 'a repo the hook cannot name'}"
            elif i + 1 < len(w) and w[i] == "remote" and _remote_url_set(w, i):
                name, url = _remote_url_set(w, i)
                remotes[name] = url
        elif prog in ("curl", "wget"):
            hit = _http_violation(w, prog, own, assigned)
            if hit:
                return hit
        elif prog == "gh":
            repo_flag, pos = _gh_parts(w)
            repo_flag = repo_flag or _gh_env(words)
            group, action = (pos + ["", ""])[:2]
            if group == "alias" and action in ("set", "import"):
                hit = _gh_alias_set_violation(w, pos, cwd, own, depth)
                if hit:
                    return hit
            elif group and group not in _GH_COMMANDS and not _EXPANSION.search(group) and depth < 3:
                expansion = _gh_aliases(_gh_env(words, "GH_CONFIG_DIR")).get(group)
                if expansion:                    # the person's alias: what it runs is what counts
                    rest = w[w.index(group) + 1:]
                    hit = _violation(_scan_commands(_alias_commands(expansion, rest)), cwd, own, depth + 1)
                    if hit:
                        return f"{hit} (through the gh alias `{group}`)"
            elif group == "api":
                here = repo_key(repo_flag) or _origin_key(cwd)
                method, fields, has_input, endpoint, extras = _gh_api_args(w)
                if _is_graphql_endpoint(endpoint, fields, has_input) or (opaque and not endpoint):
                    hit = _gh_graphql_violation(fields, has_input, extras, opaque, assigned, own, here)
                    if hit:
                        return f"{hit} through `gh api graphql`"
                    continue
                hit = _gh_api(w, cwd, here)
                if hit and hit[0] in own and not _repo_write_is_open(hit[1], hit[2], hit[3]):
                    what = "a state change (a PR is an issue) to" if _ISSUE_NUMBER.match(hit[1]) else "a write to"
                    return f"{what} repos/{hit[0]}{hit[1]} through `gh api`"
            elif group == "workflow" and action in _GH_WORKFLOW_WRITES or (
                    group in ("secret", "variable") and action in _GH_SETTING_WRITES):
                if group != "workflow" and any(a.split("=", 1)[0] in _GH_NOT_THE_REPO_FLAGS for a in w):
                    continue                     # an org's or a user's, not the repo's
                target = repo_key(repo_flag) or _origin_key(cwd)
                if target in own:
                    return f"`{'canopy deploy' if stands_for else f'gh {group} {action}'}` on {target}"
            elif (group, action) and (
                    (group == "pr" and action in _GH_PR_WRITES)
                    or (group == "repo" and action in _GH_REPO_WRITES)
                    or (group == "release" and action in _GH_RELEASE_WRITES)):
                target = repo_key(repo_flag)
                if not target:
                    for p in pos[2:]:
                        if "github.com" in p:
                            target = repo_key(re.sub(r"/(?:pull|issues)/.*$", "", p))
                            break
                if not target and group == "repo" and len(pos) > 2:
                    target = repo_key(pos[2])
                if not target:
                    target = _origin_key(cwd)
                if target in own:
                    if group == "pr" and action == "create":
                        head = ""
                        for k, a in enumerate(w):
                            if a in ("-H", "--head") and k + 1 < len(w):
                                head = w[k + 1]
                            elif a.startswith("--head="):
                                head = a.split("=", 1)[1]
                        owner = target.split("/")[0]
                        if ":" in head and head.split(":", 1)[0].lower() != owner:
                            continue                 # a PR from a fork: a suggestion
                    typed = f"canopy queue {'merge' if action == 'merge' else 'restack'}" if stands_for else f"gh {group} {action}"
                    return f"`{typed}` on {target}"
    return ""


def own_repo_refusal(subject, payload, slug, repo_dir, env=None):
    """The deny message when `subject` (a shell command) writes to this agent's own repo in a
    turn whose asker lacks `agent_edit`; "" otherwise. See the block comment above."""
    if not subject or not _PREFILTER.search(subject):
        return ""
    env = os.environ if env is None else env
    start = env.get("CLAUDE_PROJECT_DIR") or (payload or {}).get("cwd") or ""
    cwd = (payload or {}).get("cwd") or start or os.getcwd()
    # Cheap exits first: no turn → a person's own session, untouched.
    turn_id = _turn_id_for(payload, env)
    if not turn_id:
        return ""
    caller = read_caller_envelope(turn_id)
    own = own_repo_keys(slug, repo_dir, cwd or start, caller)
    if not own:
        # Nothing here or in the envelope says which repo is the agent's. An envelope that does
        # not carry the field is an older canopy-web, and one that is missing is routine (the
        # runner prunes them after a week while a laptop's by-task record stays), so neither may
        # lock anyone out: the rail is off as it always was. Only a canopy-web that answered "no
        # repo" makes this fail closed, and only for an asker the rail guards.
        if not envelope_knows_of_no_repo(caller) or may_edit_agent(caller)[0]:
            return ""
        what = own_repo_violation(subject, os.path.abspath(cwd) if cwd else None, _AnyRepo())
        if not what:
            return ""
        return (f"BLOCKED (fail closed): {what}. canopy cannot tell which repo is {slug}'s own: "
                f"canopy-web has none set for {slug} and this session is not in its clone, so this "
                f"could be it, and the person asking this turn does not hold `{OWN_REPO_PERMISSION}`. "
                "Reads, issues and comments, and a PR from a FORK still work. Ask "
                f"{slug}'s owner to set its repo on canopy-web, or to give this person the editor role.")
    what = own_repo_violation(subject, os.path.abspath(cwd) if cwd else None, own)
    if not what:
        return ""
    hint = _GRAPHQL_HINT if _GRAPHQL_BLIND in what else ""
    if caller is None:
        return (f"BLOCKED (fail closed): {what}. That counts as changing {slug}'s own repo, and this "
                f"turn's caller envelope (~/.canopy/caller/{turn_id}.json) is missing or unreadable, "
                f"so canopy cannot tell who is asking. Only people with the editor role on {slug} "
                "may change its repo. Ask the person to retry from canopy-web, or file an issue "
                f"instead (`gh issue create -R <owner/repo>` is allowed).{hint}")
    allowed, held = may_edit_agent(caller)
    if allowed:
        return ""
    repo = sorted(own)[0]
    return (f"BLOCKED: {what}.{hint} Only people with the editor role on {slug} may change {slug}'s "
            f"repo; the person asking this turn holds {', '.join(held) or 'no edit permission'} "
            f"(no `{OWN_REPO_PERMISSION}`). You can still open or comment on an issue "
            f"(`gh issue create -R {repo}`), or open a PR from a FORK "
            f"(`gh repo fork {repo}`, push to your fork, `gh pr create -R {repo} --head "
            "<your-fork-owner>:<branch>`). Or ask the owner of "
            f"{slug} to give them the editor role, then ask again.")


def _fetches_every_branch(cwd):
    """Whether a pushed branch gets a remote-tracking ref in this clone (True when unknown). As `_HEADED` reads it: the
    remote is `origin`, or the only one; a line that fetches pull requests or tags is not one for branches."""
    remote = "origin" if _git_run(["config", "remote.origin.url"], cwd) else _git_run(["remote"], cwd).strip()
    specs = _git_run(["config", "--get-all", f"remote.{remote}.fetch"], cwd).split()
    return not specs or any("refs/heads/*" in s or "refs/*" in s for s in specs)


#: The options of `gh pr create` with a value, which may itself start with a dash: `--body '-fixes the Header'`.
_CREATE_VALUES = frozenset({"assignee", "attach", "base", "body", "body-file", "label", "milestone", "project", "recover", "repo",
                            "reviewer", "template", "title"})
_CREATE_SHORT_VALUES = frozenset("aBbFlmprRTt")


def _names_head(words):
    """Whether `words`, a `gh pr create`, name its branch (`-fH x` does too), ask for help, or end the options with `--`:
    nothing to fill in. `_canopy_headless` reads them the same way."""
    args = iter(words[1:])
    for a in args:
        if a.startswith("--"):
            name, given, _ = a[2:].partition("=")
            if name in ("", "head", "help"):
                return True
            if name in _CREATE_VALUES and not given:
                next(args, None)
        elif short := re.match(r"-[defw]*([a-zA-Z])", a):
            if short[1] in "Hh":
                return True
            if short[1] in _CREATE_SHORT_VALUES and short.end() == len(a):
                next(args, None)
    return False


#: Bash and zsh. Runs "$@", with the current branch as --head when that is a `gh pr create` that names none, in a clone that
#: fetches one branch only, where no remote is known to hold it: everywhere else gh finds the pushed one itself. What comes
#: before `gh` is read as `_fills_head` reads it. A command's own `set -eu`, IFS, traps, functions and `readonly` names hold in
#: here too: so no name a command may have, git through `command`, and nothing that sets off a trap on errors.
_HEADED = r"""_canopy_headless() {
  local _canopy_p= _canopy_a
  while [ $# -gt 0 ]; do
    _canopy_a="${1##*/}"; shift
    case "$_canopy_a" in
    timeout) while [ $# -gt 1 ]; do case "$1" in -k|-s|--kill-after|--signal) shift 2;; -*) shift;; *) break;; esac; done
      [ $# -eq 0 ] || shift;;
    nice) while [ $# -gt 1 ]; do case "$1" in -n|--adjustment) shift 2;; -*) shift;; *) break;; esac; done;;
    env) while [ $# -gt 1 ]; do case "$1" in GIT_*|-*) return 1;; *=*) shift;; *) break;; esac; done;;
    nohup) ;;
    gh) break;;
    *) return 1;;
    esac
  done
  while [ $# -gt 0 ]; do
    _canopy_a="$1"; shift
    case "$_canopy_a" in
    -R|--repo) [ $# -eq 0 ] || shift;;
    -R*|--repo=*) ;;
    *) _canopy_p="$_canopy_p $_canopy_a"
      case "$_canopy_p" in " pr") ;; " pr create"|" pr new") break;; *) return 1;; esac;;
    esac
  done
  case "$_canopy_p" in " pr create"|" pr new") ;; *) return 1;; esac
  while [ $# -gt 0 ]; do
    _canopy_a="$1"; shift
    case "$_canopy_a" in
    --|--head|--head=*|--help|--help=*) return 1;;
    @LONG@) [ $# -eq 0 ] || shift;;
    --*) ;;
    -*) _canopy_a="${_canopy_a#-}"
      while :; do case "$_canopy_a" in [defw]*) _canopy_a="${_canopy_a#?}";; *) break;; esac; done
      case "$_canopy_a" in [Hh]*) return 1;; [@SHORT@]) [ $# -eq 0 ] || shift;; esac;;
    esac
  done
}
_canopy_headed() {
  local _canopy_b= _canopy_r=origin
  if _canopy_headless "$@"; then
    command git config remote.origin.url >/dev/null </dev/null || _canopy_r="$(command git remote </dev/null || :)"
    case "$(command git config --get-all "remote.$_canopy_r.fetch" </dev/null || :)" in ""|*"refs/heads/*"*|*"refs/*"*) ;; *)
      _canopy_b="$(command git branch --show-current </dev/null || :)"
      [ -z "$_canopy_b" ] || [ -n "$(command git for-each-ref --points-at HEAD "refs/remotes/*/$_canopy_b" </dev/null || :)" ] \
        || set -- "$@" --head "$_canopy_b";;
    esac
  fi 2>/dev/null
  command "$@" && :
}""".replace("@LONG@", "|".join(f"--{x}" for x in sorted(_CREATE_VALUES))).replace("@SHORT@", "".join(sorted(_CREATE_SHORT_VALUES)))
#: Made into a function for it, beside `gh`: each runs the command it is given, and nothing else.
_RUN_AS_FUNCTIONS = frozenset({"timeout", "nice", "nohup", "env"})


def _fills_head(named):
    """Whether `named`, a `gh pr create` from the name the shell looks up on, is one `_HEADED` can fill a branch in for."""
    w = list(named)
    while w and os.path.basename(w[0]) in _RUN_AS_FUNCTIONS:
        prog, values = os.path.basename(w.pop(0)), {"timeout": ("-k", "-s", "--kill-after", "--signal"), "nice": ("-n", "--adjustment")}
        if prog == "env":
            while w and "=" in w[0] and not w[0].startswith(("-", "GIT_")):
                del w[0]
        elif prog in values:
            while w and w[0].startswith("-"):
                del w[:1 + (w[0] in values[prog])]
            del w[:prog == "timeout"]
    return bool(w) and os.path.basename(w[0]) == "gh" and _gh_parts(w)[1][:2] in (["pr", "create"], ["pr", "new"])


def _head_names(tool_name, payload, subject):
    """The programs to run through `_canopy_headed`, by the names the command calls them, so that each `gh pr create` in it
    without a branch gets one. Empty when that is not certain for all of them: the command is then left as it was, or
    refused where it is bound to fail. Only in `bypassPermissions` mode (every runner session): elsewhere the changed
    command could miss an allow rule and prompt somebody. Only where this shell runs `gh` itself, in a compound statement or
    not: a function is out of reach of `sudo`, `xargs`, `command` or `bash -c`."""
    if tool_name != "Bash" or payload.get("permission_mode") != "bypassPermissions":
        return set()
    names, looked_up = set(), set()
    for words in _scan_commands(subject):
        named = _named_first(_without_opaque(words))
        w = _drop_redirects(_strip_wrappers(named))
        if not w:
            continue
        if _reads_names(named) and (named[0] == "unset" or not {(">", "/dev/null"), ("&>", "/dev/null")} & set(_redirects(named)[1])):
            looked_up.update(named[1:])
        if os.path.basename(w[0]) in _SHELLS and re.search(r"\bgh\b[\s\S]*\bpr\b", " ".join(w)):
            return set()
        if os.path.basename(w[0]) != "gh" or _gh_parts(w)[1][:2] not in (["pr", "create"], ["pr", "new"]) \
                or _names_head(w):
            continue
        if not _fills_head(named) or not re.fullmatch(r"[\w./+][\w./+-]*", named[0]):
            return set()
        names.add(named[0])
    # `command -v gh` would give the function, and `$!` after one sent to the background the shell it runs in.
    if names & looked_up or re.search(r"\b(?:create|new)\b[\s\S]*\$!", subject) or any(os.path.basename(x) != "gh" for x in names) \
            and _ONE_AMPERSAND.search(_blank_inert(subject)):
        return set()
    return names


def _without_opaque(words):
    """`words` without the arguments only known as it runs, apart from one that is an option's value (`--title $(…)`)."""
    return ["$()" if x == _OPAQUE_ARGS else x for i, x in enumerate(words) if x != _OPAQUE_ARGS or i and words[i - 1].startswith("-")]


def _reads_names(named):
    """Whether `named` asks the shell what a name stands for, where a function put in would be seen."""
    return named[0] in ("type", "which", "whence", "hash", "unset") or named[0] == "command" and named[1:2] in (["-v"], ["-V"])


def _as_functions(names, runner):
    """Definitions that run each of `names` through `runner`. One the person's own shell has as a function (nvm's `npm`)
    stays theirs. `function`: an alias of that name is not put in. `&& :`: a trap on errors goes off once, outside."""
    return "\n".join(f'typeset -f {name} >/dev/null 2>&1 || function {name} {{ {runner} {name} "$@" && :; }}' for name in sorted(names))


def with_head(tool_name, payload, subject):
    """The same Bash call with each `gh pr create` in it filling in its branch as it runs, or None when that cannot be done
    (`_head_names`). What it adds stands on the command's first line, so that line numbers in errors stay right."""
    names = _head_names(tool_name, payload, subject)
    if not names:
        return None
    added = f"{_HEADED}\n{_as_functions(names, '_canopy_headed')}".replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n")
    return {**payload["tool_input"], "command": f"eval $'{added}'; {subject}"}


# ── a push after a test run that failed, in the same command ──
#
# Nothing in `pytest | tail -5; git commit …; git push; gh pr create` depends on the tests. The command runs, and the
# push in it stops when they failed: shell functions named as the programs it runs note a failed run in a file (a pipe
# or `(…)` cannot set a variable of the shell around it), and look for the note before a push.

_UVX_VALUES = _UV_VALUES | {"--from"}
#: Options with a value of python and `coverage run`, before `-m`.
_PY_VALUES = frozenset({"-W", "-X", "--source", "--rcfile", "--data-file", "--omit", "--include", "--context", "--concurrency"})
#: Runs in bash and zsh. `k` is what a call is: py or js (a test run, by who runs it), push, pr, or nothing. A run that
#: passes clears the note of its kind alone. `_canopy_unrun` leaves the note before the command starts, for a run that may
#: be skipped. A command's own `set -e`, `-u`, `-C` and IFS hold in here too.
_TESTS_NOTED = r'''_canopy_kind() {
  local _canopy_p _canopy_a
  while [ $# -gt 0 ]; do
    _canopy_p="${1##*/}"; shift
    case "$_canopy_p" in
    timeout) while [ $# -gt 1 ]; do case "$1" in -k|-s|--kill-after|--signal) shift 2;; -*) shift;; *) break;; esac; done
      [ $# -eq 0 ] || shift;;
    env) while [ $# -gt 1 ]; do case "$1" in -u|-C|--unset|--chdir) shift 2;; CANOPY_PUSH_ANYWAY=?*) _canopy_anyway=1; shift;;
      -*|*=*) shift;; *) break;; esac; done;;
    nice) while [ $# -gt 1 ]; do case "$1" in -n|--adjustment) shift 2;; -*) shift;; *) break;; esac; done;;
    uv|uvx) if [ "$_canopy_p" = uv ]; then
        while [ $# -gt 1 ]; do case "$1" in @UV@) shift 2;; -*) shift;; *) break;; esac; done
        [ "${1-}" = run ] || return 0; shift; fi
      while [ $# -gt 1 ]; do case "$1" in -m|--module) shift; break;; @UV@) shift 2;; -*) shift;; *) break;; esac; done;;
    python*|coverage) [ "$_canopy_p" != coverage ] || { [ "${1-}" = run ] || return 0; shift; }
      _canopy_a=; while [ $# -gt 1 ]; do case "$1" in -m) _canopy_a=1; shift; break;; @PY@) shift 2;; -c) break;; -*) shift;; *) break;; esac; done
      [ -n "$_canopy_a" ] || return 0;;
    npx) while [ $# -gt 1 ]; do case "$1" in -p|--package) shift 2;; -*) shift;; *) break;; esac; done;;
    canopy) [ "${1-}" = long ] || return 0; shift
      case "${1-}" in --help|-h) return 0;; esac; _canopy_k=long
      while [ $# -gt 1 ]; do case "$1" in --limit|--seconds) shift 2;; -*) shift;; *) break;; esac; done;;
    pytest|pytest@*|py.test|unittest) _canopy_k=py; break;;
    vitest|vitest@*|jest|jest@*) _canopy_k=js; break;;
    npm) while [ $# -gt 0 ]; do _canopy_a="$1"; shift; case "$_canopy_a" in --prefix|-C|-w|--workspace) [ $# -eq 0 ] || shift;;
      run|run-script|-*) ;; t|tst|test|tests|test[._:-]*) _canopy_k=js; break;; *) return 0;; esac; done; break;;
    git) while [ $# -gt 0 ]; do _canopy_a="$1"; shift; case "$_canopy_a" in @GIT@) [ $# -eq 0 ] || shift;;
      -*) ;; push) _canopy_k=push; break;; *) return 0;; esac; done; break;;
    gh) while [ $# -gt 0 ]; do _canopy_a="$1"; shift; case "$_canopy_p $_canopy_a" in *" -R"|*" --repo") [ $# -eq 0 ] || shift;;
      *" -"*) ;; "gh pr") _canopy_p=pr;; "pr create"|"pr new") _canopy_k=pr; break;; *) return 0;; esac; done; break;;
    *) return 0;;
    esac
  done
  for _canopy_a in "$@"; do case "$_canopy_k $_canopy_a" in "py --co"|"py --collect-only"|"py --version"|"py --help"|"push -n"|"push --dry-run"|\
    "push -d"|"push --delete"|"push --help"|"pr --dry-run"|"pr --help"|"pr -h") _canopy_k=; break;; esac; done
}
_canopy_may() {
  _canopy_kind "$@"
  case "$_canopy_k" in push|pr) ;; *) return 0;; esac
  [ -z "${CANOPY_PUSH_ANYWAY-}$_canopy_anyway" ] || return 0
  local _canopy_f _canopy_failed=
  for _canopy_f in @NOTE@.py @NOTE@.js @NOTE@.long; do
    [ -s "$_canopy_f" ] || continue
    IFS= read -r _canopy_failed < "$_canopy_f" || :
    case "$_canopy_k" in pr) _canopy_f="gh pr create";; *) _canopy_f="git push";; esac
    printf '%s\n' "BLOCKED: \`$_canopy_f\` did not run, because the tests before it in this command did not pass: $_canopy_failed (one that \`| head\` cuts off did not finish). What came before this did run. Fix them, run them again, then push. If they are meant to fail, or the push is right all the same: CANOPY_PUSH_ANYWAY=1 $_canopy_f ..." >&2
    return 1
  done
}
_canopy_note() {
  local _canopy_line="$1"; _canopy_line="${_canopy_line//$'\n'/ }"
  { printf '%s\n' "\`${_canopy_line:0:200}\`$2" >| @NOTE@."$_canopy_k"; } 2>/dev/null || :
}
_canopy_unrun() {
  local _canopy_k= _canopy_anyway=
  ! { typeset -f "$1" || alias "$1"; } >/dev/null 2>&1 || return 0
  _canopy_kind "$@"
  case "$_canopy_k" in py|js|long) _canopy_note "$*" ", which did not run";; esac
}
_canopy_run() {
  local _canopy_k= _canopy_anyway= _canopy_rc=0
  _canopy_may "$@" || return 1
  case "$_canopy_k" in py|js|long) ;; *) @RUN@ "$@"; return;; esac
  command "$@" || _canopy_rc=$?
  if [ $_canopy_rc -ne 0 ]; then _canopy_note "$*" ", exit $_canopy_rc"
  elif [ -e @NOTE@."$_canopy_k" ]; then command rm -f @NOTE@."$_canopy_k" 2>/dev/null || :; fi
  return $_canopy_rc
}'''.replace("@UV@", "|".join(sorted(_UVX_VALUES))).replace("@PY@", "|".join(sorted(_PY_VALUES))).replace("@GIT@", "|".join(sorted(_GIT_VALUE_OPTS)))
_TEST_OR_SEND = re.compile(r"\b(?:pytest|py\.test|vitest|jest|npm|unittest|long)\b[\s\S]*\b(?:push|pr)\b")
#: A test run at the end of a plain `cd x && source y && …`, where it is skipped only because one of those failed.
_AFTER_SETUP = re.compile(r"(?:^|[;\n])\s*(?:[({]\s*)?(?:(?:cd|source|\.|export)[ \t](?:[^;&|()\n]|(?<=>)&|(?<!>)&(?=>))*&&\s*)+"
                          r"(?P<run>(?:[^;&|()\n]|(?<=>)&|(?<!>)&(?=>))+)")
_HOME = re.compile(r"(?:~|\$HOME|\$\{HOME\})(?=/)")
#: Before it: what may leave it out on purpose.
_BRANCH = re.compile(r"\b(?:if|case|for|while|until|select|function)\b|[(){}]|(?:&&|\|)\s*$")
_ONE_AMPERSAND = re.compile(r"(?<![&|<>])&(?![&>])")
_NOTES_KEPT = 86_400


def _test_kind(w):
    """Whether `w`, wrappers dropped, is a test run whose result `_TESTS_NOTED` can tell: as `_canopy_kind` there reads it."""
    prog, args = os.path.basename(w[0]), list(w[1:])

    def drop_options(values, stop=()):
        while args and args[0].startswith("-") and args[0] not in stop:
            del args[:1 + (args[0] in values)]

    if prog == "npm":
        while args and (args[0].startswith("-") or args[0] in ("run", "run-script")):
            del args[:1 + (args[0] in ("--prefix", "-C", "-w", "--workspace"))]
        return bool(args) and bool(re.fullmatch(r"t|tst|tests?|test[._:-].*", args[0]))
    if prog == "uv":
        drop_options(_UVX_VALUES)
    if prog in ("uv", "coverage") and args[:1] != ["run"]:
        return False
    del args[:prog in ("uv", "coverage")]
    if prog in ("uv", "uvx"):
        drop_options(_UVX_VALUES, ("-m", "--module"))
        del args[:args[:1] in (["-m"], ["--module"])]
    elif prog == "npx":
        drop_options(("-p", "--package"))
    elif prog == "canopy":                              # nearly always a check, and `--ask` names no command
        return args[:1] == ["long"] and args[1:2] not in (["--help"], ["-h"])
    elif prog == "coverage" or _PYTHON.fullmatch(prog):
        drop_options(_PY_VALUES, ("-m", "-c"))
        if args[:1] != ["-m"]:
            return False
        del args[0]
    else:
        return bool(re.fullmatch(r"(?:pytest|vitest|jest)(?:@.*)?|py\.test|unittest", prog))
    return bool(args) and _test_kind(args)


def _skipped_if_setup_fails(subject):
    """The words of each test run in `subject` that a failed `cd`, `source`, `.` or `export` right before it leaves out,
    and nothing else does. In any doubt (a branch, a loop, a function, a `[ … ] &&` before it) it is not among them."""
    def blank(m):
        return "_" * len(m[0])
    text = _blank_inert(subject, None).replace("\\\n", "  ")
    text = re.sub(r"\$\{[^{}]*\}", blank, _INNER_COMMAND.sub(blank, text))
    return [next(iter(_scan_commands(subject[m.start("run"):m.end("run")])), []) for m in _AFTER_SETUP.finditer(text)
            if not _BRANCH.search(text[:m.start()])]


def _sends(w):
    """Whether `w`, wrappers dropped, is a `git push` or `gh pr create`."""
    prog = os.path.basename(w[0])
    return prog == "git" and w[_global_git_cwd(w, "")[0]:][:1] == ["push"] \
        or prog == "gh" and _gh_parts(w)[1][:2] in (["pr", "create"], ["pr", "new"])


def _puts_aside(w):
    """Whether `w` takes a change out of the working copy: `git stash`, or `git checkout`/`restore` that starts no branch."""
    rest = w[_global_git_cwd(w, "")[0]:] if os.path.basename(w[0]) == "git" else []
    return rest[:1] in (["stash"], ["restore"]) or rest[:1] == ["checkout"] and not {"-b", "-B", "--orphan"} & set(rest)


def _named_first(words):
    """`words` from the name the shell looks up on: without `X=1`, `if`, `!` and `time`."""
    k = 0
    while k < len(words) and (_ASSIGNMENT.match(words[k]) or words[k] in _SHELL_KEYWORDS or words[k] == "time"
                              or words[k] == "-p" and words[k - 1] == "time"):
        k += 1
    return words[k:]


def with_tests_noted(tool_name, payload, subject, filled=None):
    """The same Bash call, in which a `git push` or `gh pr create` stops when a test run before it failed, or `filled`
    (the call as `with_head` left it, None when it did not change it) where that is not possible or not needed. In
    `bypassPermissions` mode only, as there. It never refuses: whatever goes wrong in here, the command runs as written."""
    try:
        return _with_tests_noted(tool_name, payload, subject, filled) or filled
    except Exception:
        return filled


def _with_tests_noted(tool_name, payload, subject, filled):
    if tool_name != "Bash" or payload.get("permission_mode") != "bypassPermissions" or not _TEST_OR_SEND.search(subject) \
            or not hasattr(os, "getuid"):
        return None
    names, looked_up, tested, sends, slept = set(), set(), False, False, 0.0
    skipped, unrun, sent, aside = _skipped_if_setup_fails(subject), [], False, False
    for words in _scan_commands(subject):
        named = _named_first(["$()" if x == _OPAQUE_ARGS else x for x in words])
        named[:1] = [_HOME.sub(lambda _: os.path.expanduser("~"), x, count=1) if _HOME.match(x) else x for x in named[:1]]
        w = _strip_wrappers(named)
        if not w:
            continue
        if _reads_names(named):
            looked_up.update(named[1:])
        if w[0] == "sleep":
            looped = re.search(r"\b(?:while|until|for)\b", subject)
            slept += float(w[1]) if not looped and re.fullmatch(r"[\d.]+", "".join(w[1:])) else 1e9
        sent = sent or _sends(w)
        # A run meant to fail: `! pytest x`, or the tests again with the change put aside, to see them fail without it.
        aside = aside or tested and _puts_aside(w)
        if _test_kind(w) and (aside or words[0] == "!"):
            return None
        # A function is out of reach of `sudo`, `nohup` or `xargs`; `timeout`, `env` and `nice` are made into one.
        within = named[0] == w[0] or os.path.basename(named[0]) in ("timeout", "env", "nice")
        if not within or not re.fullmatch(r"[\w./+][\w./+-]*", named[0]):
            continue
        if _test_kind(w):
            tested = True
            if not sent and words in skipped:           # a push before the tests is meant to go
                unrun.append(shlex.join(_drop_redirects(named)))
        elif tested and _sends(w):
            sends = True
        else:
            continue
        names.add(named[0])
    # Left alone: `command -v pytest` would find the function; `$!` of a job in the background would be the function's
    # shell; and a long wait is changed by hooks/sleep_cap_guard.py, where only one change to a call is taken.
    if not sends or names & looked_up or slept > 200 or _ONE_AMPERSAND.search(_blank_inert(subject)):
        return None
    note = _note_of_failed_tests()
    noted, run = _TESTS_NOTED.replace("@NOTE@", shlex.quote(note)), "command"
    if filled:                                          # a send that may go gets its branch there
        names, noted, run = names | _head_names(tool_name, payload, subject), f"{_HEADED}\n{noted}", "_canopy_headed"
    unrun = "".join(f"_canopy_unrun {test}\n" for test in unrun)
    return {**payload["tool_input"],
            "command": f"{noted.replace('@RUN@', run)}\n{unrun}{_as_functions(names, '_canopy_run')}\n{subject}"}


def _note_of_failed_tests():
    """A path of its own for one command's note, in a folder nobody else writes to. Old notes there are cleared away."""
    import secrets
    import tempfile
    folder = os.path.join(tempfile.gettempdir(), f"canopy-failed-tests-{os.getuid()}")
    with contextlib.suppress(FileExistsError):
        os.mkdir(folder, 0o700)
    is_dir, mine = os.path.isdir(folder) and not os.path.islink(folder), os.lstat(folder).st_uid == os.getuid()
    if not (is_dir and mine):
        raise OSError(f"{folder} is somebody else's")
    for old in itertools.islice(os.scandir(folder), 200):
        if old.stat(follow_symlinks=False).st_mtime < time.time() - _NOTES_KEPT:
            with contextlib.suppress(OSError):
                os.unlink(old.path)
    return os.path.join(folder, secrets.token_hex(8))


def _gh_json(args, cwd):
    """What gh printed as JSON, or None when it could not be read."""
    import subprocess
    asked = (*args, cwd)
    if _GitHub.closed:
        if asked not in _GitHub.said:
            raise _AskGitHub
        return _GitHub.said[asked]
    try:
        r = subprocess.run(["gh", *args], cwd=cwd or None, capture_output=True, text=True, timeout=6,
                           stdin=subprocess.DEVNULL)
        said = json.loads(r.stdout) if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        said = None
    _GitHub.said[asked] = said
    return said


def _has_workflows(repo, cwd):
    """Whether the repo (default: the one `cwd` is a clone of) has a workflow switched on. False when it cannot be read."""
    seen = _gh_json(["api", f"repos/{repo or '{owner}/{repo}'}/actions/workflows?per_page=100"], cwd) or {}
    return any(w.get("state") == "active" for w in seen.get("workflows") or [])


def _changed_within(stamp, seconds):
    """Whether GitHub's timestamp is at most `seconds` old. False when it cannot be read."""
    from datetime import datetime, timezone
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(stamp.replace("Z", "+00:00"))).total_seconds() < seconds
    except (AttributeError, TypeError, ValueError):
        return False


#: How long after a PR's last change GitHub may still be about to start its first run.
_RUN_START_SECONDS = 120


def merge_right_after_push_refusal(subject, cwd):
    """The deny message for a `git push` and a `gh pr merge` in one command that gives a merge queue the commit from before
    the push; "" otherwise. The baseline has the rule for a plain `--auto`; this is what a pattern cannot tell: the same
    inside `bash -c '...'`, and without `--auto`, which queues too where the base branch has a merge queue. That one
    is asked of GitHub, and goes through when it cannot be read: elsewhere it merges at once, and is often right."""
    if not subject or "merge" not in subject or "push" not in subject:
        return ""

    def walk(commands, cwd, pushed, depth):
        folders = _Folders()
        for words in commands:
            cwd = folders.at(words, cwd)
            w = _drop_redirects(_strip_wrappers([x for x in words if x != _OPAQUE_ARGS]))
            if not w:
                continue
            prog = os.path.basename(w[0])
            if prog == "cd":
                cwd = _chdir(cwd, w[1] if len(w) > 1 else "~")
            elif prog in _SHELLS and depth < 3:
                k = next((k for k, a in enumerate(w[1:-1], 1) if re.fullmatch(r"-\w*c\w*", a)), 0)
                if k:
                    pushed, hit = walk(_scan_commands(w[k + 1]), cwd, pushed, depth + 1)
                    if hit:
                        return pushed, hit
            elif prog == "git":
                i, there = _global_git_cwd(w, cwd)
                if i < len(w) and w[i] == "push" and not {"--delete", "-d", "--dry-run", "-n"} & set(w[i:]):
                    refs = [a.lstrip("+") for a in w[i + 1:] if not a.startswith("-")][1:]
                    sent = {r.rpartition(":")[2].removeprefix("refs/heads/") for r in refs if not r.startswith(":")}
                    if there and (sent or not refs):            # `:old` only deletes
                        pushed = there, sent
            elif prog == "sleep":
                pushed = False
            elif prog == "canopy" and w[1:2] in (["wait"], ["queue"]):
                pushed = False                      # it gave GitHub its time
            elif prog == "gh":
                repo, pos = _gh_parts(w)
                if pos[:2] in (["pr", "create"], ["pr", "checks"], ["run", "watch"]):
                    pushed = False                  # a new pull request has no older commit; the others take their time
                if not pushed or pushed[0] != cwd or pos[:2] != ["pr", "merge"] or {"--disable-auto", "--help", "-h"} & set(w) \
                        or any(a.startswith("--match-head-commit") for a in w):
                    continue
                if "--auto" in w or _queues_what_was_pushed(repo, pos[2:3], cwd, pushed[1]):
                    n, to = (pos[2:3] or ["<n>"])[0], f" --repo {repo}" if repo else ""
                    return pushed, (
                        "BLOCKED: `gh pr merge` in the same command as a `git push`. GitHub may still hold the commit from "
                        "before the push, and the merge queue then tests that one. Nothing in this command ran. Queue it with "
                        "the command that waits until GitHub shows the pushed commit (exit 3 with \"Queued\" is what you "
                        f"want):\n  git push && canopy queue merge {n}{to}")
        return pushed, ""

    return walk(_scan_commands(subject), os.path.abspath(cwd) if cwd else None, False, 0)[1]


def _queues_what_was_pushed(repo, which, cwd, sent):
    """Whether this pull request's base branch has a merge queue and its own branch is among ``sent``, the branches a push
    named (none: the current one). False when it cannot be read."""
    if not repo and not (cwd and os.path.isdir(cwd)):
        return False
    pr = _gh_json(["pr", "view", *which, *(["--repo", repo] if repo else []), "--json", "baseRefName,headRefName,url"], cwd) or {}
    if sent and not sent & {"HEAD", "@", pr.get("headRefName")}:
        return False
    where = re.match(r"https://[^/]+/([^/]+/[^/]+)/pull/", pr.get("url") or "")
    rules = where and _gh_json(["api", f"repos/{where[1]}/rules/branches/{pr.get('baseRefName')}?per_page=100"], cwd)
    return isinstance(rules, list) and any(r.get("type") == "merge_queue" for r in rules)


def merge_before_checks_refusal(subject, cwd):
    """The deny message for a `gh pr merge` that lands at once while the PR's test runs are going, failed or not yet
    started; "" otherwise.

    A private agent repo has no required checks, so nothing on GitHub holds the merge back. A PR opened seconds ago has
    no run to show yet, and one the same command opens does not exist when this looks, so in a repo with workflows both
    count as not yet started. Quiet for `--auto`, for a
    merge the command joins to `canopy wait pr` or `canopy pr-checks`, and when GitHub or the PR cannot be read."""
    if not subject or "merge" not in subject:
        return ""
    cwd = os.path.abspath(cwd) if cwd else None
    waited, opened, opened_in = False, False, ""
    folders = _Folders()
    for words in _scan_commands(subject):
        cwd = folders.at(words, cwd)
        w = _drop_redirects(_strip_wrappers([x for x in words if x != _OPAQUE_ARGS]))
        if not w:
            continue
        if w[0] == "cd":
            cwd = _chdir(cwd, w[1] if len(w) > 1 else "~")
            continue
        waited = waited or [os.path.basename(w[0]), *w[1:3]] in (["canopy", "wait", "pr"], ["canopy", "wait", "checks"]) or (
            [os.path.basename(w[0]), *w[1:2]] == ["canopy", "pr-checks"])
        if waited or os.path.basename(w[0]) != "gh":
            continue
        repo, pos = _gh_parts(w)
        if pos[:2] == ["pr", "create"] and not {"--help", "-h"} & set(w):
            opened, opened_in = True, repo
        if pos[:2] != ["pr", "merge"] or {"--auto", "--disable-auto", "--help", "-h"} & set(w):
            continue
        repo = repo or (opened_in if opened else "")
        if not repo and not (cwd and os.path.isdir(cwd)):
            continue
        if opened and _has_workflows(repo, cwd):
            to = f" --repo {repo}" if repo else ""
            return ("BLOCKED: this command opens a pull request and merges it before its tests can have run, and this repo "
                    "may let the merge through anyway. Nothing in this command ran. Open it first; then, with its number: "
                    f"`canopy wait pr <n>{to} && gh pr merge <n>{to} --squash` (exit 3 means not yet: run it again).")
        pr = _gh_json(["pr", "view", *pos[2:3], *(["--repo", repo] if repo else []),
                       "--json", "number,headRefOid,url,state,updatedAt"], cwd) or {}
        where = re.match(r"https://[^/]+/([^/]+/[^/]+)/pull/", pr.get("url") or "")
        if not where or pr.get("state") != "OPEN":
            continue
        seen = _gh_json(["api", f"repos/{where[1]}/actions/runs?head_sha={pr['headRefOid']}&per_page=100"], cwd) or {}
        starting = seen.get("workflow_runs") == [] and _changed_within(pr.get("updatedAt"), _RUN_START_SECONDS) \
            and _has_workflows(where[1], cwd)
        newest = {}
        for run in seen.get("workflow_runs") or []:      # newest first: a run again replaces the one before it
            newest.setdefault((run.get("workflow_id"), run.get("event")), run)
        going = sorted(r.get("name") or "?" for r in newest.values() if r.get("status") != "completed")
        failed = sorted(r.get("name") or "?" for r in newest.values()
                        if r.get("conclusion") in ("failure", "timed_out", "startup_failure"))
        if going or failed or starting:
            what = " and ".join([*([f"still running: {', '.join(going)}"] if going else []),
                                 *([f"failed: {', '.join(failed)}"] if failed else []),
                                 *(["no test run has started yet; if none does, a plain merge goes through "
                                    f"{_RUN_START_SECONDS // 60} minutes after the PR's last change"] if starting else [])])
            n = pr["number"]
            return (f"BLOCKED: PR #{n}'s tests are not green ({what}), and this repo may let the merge through anyway. "
                    "Nothing in this command ran. Wait and merge in one command: "
                    f"`canopy wait pr {n} --repo {where[1]} && gh pr merge {n} --repo {where[1]} --squash` "
                    "(exit 3 means not yet: run it again). A failed test is fixed first, never merged past.")
    return ""


def _gh_pr_calls(subject, cwd, *verbs):
    """Each `gh pr <verb>` in the command: (its words, the directory it runs in, or None when its words do not say)."""
    cwd, folders = os.path.abspath(cwd) if cwd else None, _Folders()
    for words in _scan_commands(subject or ""):
        cwd = folders.at(words, cwd)
        w = _drop_redirects(_strip_wrappers(_without_opaque(words)))
        if not w:
            continue
        if w[0] in ("cd", "pushd"):
            cwd = _chdir(cwd, w[1]) if len(w) > 1 else _chdir(cwd, "~") if w[0] == "cd" else None
        elif w[0] == "popd":
            cwd = None
        elif os.path.basename(w[0]) == "gh" and _gh_parts(w)[1][:2] in [["pr", v] for v in verbs] \
                and not {"--help", "-h"} & set(w):
            yield w, cwd if cwd and os.path.isdir(cwd) else None


def _headless_pr_creates(subject, cwd):
    return [(w, where) for w, where in _gh_pr_calls(subject, cwd, "create", "new")
            if not _names_head(w)]


def pr_create_refusal(subject, cwd):
    """The deny message for a `gh pr create` that is bound to abort for want of --head; "" otherwise.

    gh finds the pushed branch by its remote-tracking ref, which a `git clone --depth N` never
    makes: it fetches one branch only. Everywhere else the plain command works and is let through,
    as is a command whose directory cannot be told from its words."""
    for _, where in _headless_pr_creates(subject, cwd):
        if where is None or _fetches_every_branch(where):
            continue
        branch = _git_run(["branch", "--show-current"], where) or "<your pushed branch>"
        return ("BLOCKED: `gh pr create` without --head. This clone fetches one branch only (a "
                "`--depth` clone does), so gh cannot see that yours was pushed and aborts. "
                "Nothing in this command ran, including any commit or push before it: run all of it "
                f"again with `--head {branch}` added.")
    return ""


#: What GitHub reads in a PR's description as "close this when it merges": an issue, or another PR.
_CLOSES = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?):?\s+"
                     r"(?:https://github\.com/([\w.-]+/[\w.-]+)/(?:pull|issues)/|([\w.-]+/[\w.-]+)?#)(\d+)\b", re.I)


def closes_a_pr_refusal(subject, cwd):
    """The deny message for a PR description whose "Fix: o/r#9" names another OPEN PR: merging it closes that one and
    drops it from the merge queue. "" otherwise, and when GitHub cannot be read."""
    for w, where in _gh_pr_calls(subject, cwd, "create", "new", "edit"):
        text, (repo, pos) = subject, _gh_parts(w)
        for i, a in enumerate(w):
            path = w[i + 1] if a in ("--body-file", "-F") and i + 1 < len(w) else a[12:] if a.startswith("--body-file=") else ""
            try:
                with open(os.path.join(where or "/", os.path.expanduser(path)), encoding="utf-8") as f:
                    text += "\n" + f.read(200_000)
            except (OSError, ValueError):
                pass
        here = repo_key(repo) if repo else ""
        for url_repo, named, number in list(dict.fromkeys(_CLOSES.findall(text)))[:5]:
            target = (url_repo or named or here or _origin_key(where)).lower()
            if not target or (pos[2:3] == [number] and target == (here or target)):
                continue
            if (_gh_json(["api", f"repos/{target}/pulls/{number}"], where) or {}).get("state") == "open":
                return (f"BLOCKED: this description would close {target}#{number}, an open pull request: GitHub reads "
                        "close, fix or resolve before a number as \"close that when this merges\". Nothing in this "
                        f"command ran. To point at it, write `the fix is in {target}#{number}`.")
    return ""


#: A `Requested-by:` line up to its end: a newline (typed or as `\\n`) or the quote that closes the text.
_REQUESTED_BY = re.compile(r"requested[- ]by\**\s*[:=][*\"' \t]*((?:(?!\\n)[^\n\"'])*)", re.I)
_REQUESTER_VARIABLE = re.compile(r"\$(?:CANOPY_REQUESTED_BY\b|\{CANOPY_REQUESTED_BY\b([^}]*)\})")
_AN_ADDRESS = re.compile(r"[^\s<>@]@[\w-]")
#: `gh <noun> <verb>` that posts text. `gh api` is checked whatever it does.
_GH_POSTS = frozenset({"create", "edit", "comment", "review", "merge", "close", "reopen"})


def _published_text(subject, cwd):
    """What a `git commit` or a `gh` post in the command publishes: the command's own text and the files it
    names. "" when it holds no such call."""
    cwd, found, text = os.path.abspath(cwd) if cwd else None, False, [subject]
    folders = _Folders()
    for words in _scan_commands(subject):
        cwd = folders.at(words, cwd)
        w = _drop_redirects(_strip_wrappers([x for x in words if x != _OPAQUE_ARGS]))
        if not w:
            continue
        prog, where = os.path.basename(w[0]), cwd
        if prog == "cd":
            cwd = _chdir(cwd, w[1] if len(w) > 1 else "~")
            continue
        if prog == "git":
            i, where = _global_git_cwd(w, cwd)
            if w[i:i + 1] not in (["commit"], ["merge"], ["tag"]):
                continue
        elif prog == "gh":
            noun, verb = (_gh_parts(w)[1] + ["", ""])[:2]
            if noun != "api" and not (noun in ("pr", "issue", "release") and verb in _GH_POSTS):
                continue
        else:
            continue
        found = True
        for flag, value in zip(w, w[1:] + [""]):
            if flag.startswith(("--file=", "--body-file=", "--notes-file=", "--input=")):
                path = flag.split("=", 1)[1]
            elif flag in ("--file", "--body-file", "--notes-file", "--input", "--field") \
                    or re.fullmatch(r"-[A-Za-z]*F", flag):
                path = value.split("=@", 1)[-1]          # `gh api -F body=@file`
            else:
                continue
            try:
                with open(os.path.join(where or "/", os.path.expanduser(path)), encoding="utf-8") as f:
                    text.append(f.read(200_000))
            except (OSError, ValueError):
                pass
    return "\n".join(text) if found else ""


def requester_address_refusal(subject, cwd, env=None):
    """The deny message for a commit, PR or issue whose `Requested-by:` line carries an email address, typed or
    through $CANOPY_REQUESTED_BY (a name AND an address); "" otherwise. In a public repo it is there for good."""
    if not subject or not re.search(r"\b(?:git|gh)\b", subject):
        return ""
    value = (os.environ if env is None else env).get("CANOPY_REQUESTED_BY") or ""

    def filled(m):      # `${VAR%% *}` keeps what is before the first space: no address, unless that is all there is
        return value.split("<")[0] if (m[1] or "").startswith("%%") else "someone@address"
    text = _REQUESTER_VARIABLE.sub(filled, _published_text(subject, cwd))
    if not any(_AN_ADDRESS.search(line) for line in _REQUESTED_BY.findall(text)):
        return ""
    return ("BLOCKED: this `Requested-by:` line would publish a person's email address. Commits and PR history cannot "
            "be recalled. Nothing in this command ran. $CANOPY_REQUESTED_BY holds a name and an address: write the "
            "first name only (`Requested-by: Sam`), and leave the line out when there is no name.")


# ── an input nobody can type into ─────────────────────────────────────────────────────

#: Put before a call, on its first line so that line numbers in errors stay right.
EMPTY_INPUT = "exec </dev/null; "


def with_empty_input(payload, out):
    """`out`, the hook's answer to a call it lets run, with an empty input put into a Bash call that would get none.

    Claude Code runs a call with /dev/null as its input, unless it sees a `<` it takes for a redirect (a heredoc, `< file`,
    also `<<` in quotes). Then every other command in the call inherits an open socket nobody writes to, and a `cat` with
    no file waits until the time limit. A pipe, a redirect or a heredoc of a command's own still comes before this one.
    In `bypassPermissions` mode only, as `with_head`."""
    said = json.loads(out)["hookSpecificOutput"] if out else {}
    tool_input = said.get("updatedInput") or payload.get("tool_input")
    if payload.get("tool_name") != "Bash" or payload.get("permission_mode") != "bypassPermissions" \
            or "permissionDecision" in said or not isinstance(tool_input, dict):
        return out
    command = tool_input.get("command")
    if not isinstance(command, str) or "<" not in command or _wait_is_cut(payload):
        return out
    return json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "updatedInput": {**tool_input, "command": EMPTY_INPUT + command}}})


def _wait_is_cut(payload):
    """Does hooks/sleep_cap_guard.py change this call? Only one change to a call is taken, and that one stops a wait; it
    gives the empty input itself."""
    if not re.search(r"sleep|wait|select|queue", payload["tool_input"].get("command") or "", re.I):
        return False
    try:
        import importlib.util
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "hooks", "sleep_cap_guard.py")
        spec = importlib.util.spec_from_file_location("canopy_sleep_cap_guard", path)
        waits = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(waits)
        given = payload["tool_input"]
        return bool(waits.decide("Bash", given) and waits.bounded("Bash", given, payload["permission_mode"]))
    except Exception:  # noqa: BLE001 — not known: the call runs as it was written
        return True


def main(repo_dir=None, argv=None):
    argv = sys.argv[1:] if argv is None else argv
    # Fail closed: Claude Code reads any exit but 2 as "allow", so a payload this guard cannot
    # read, or a crash while evaluating it, blocks the call with the reason instead.
    try:
        payload = json.load(sys.stdin)
    except Exception as exc:
        _fail_closed(f"could not read the hook payload ({type(exc).__name__})")
    if not isinstance(payload, dict):
        _fail_closed("the hook payload is not a JSON object")
    try:
        if "--session" in argv:
            code, out, err = run_session(payload)
        else:
            repo_dir = repo_dir or os.environ.get("CANOPY_AGENT_REPO") or os.getcwd()
            code, out, err = run_loader(repo_dir, payload)
        # An agent's own loader runs next to the session's hook: it only adds this to a change it makes anyway.
        if code == 0 and (out or "--session" in argv):
            out = with_empty_input(payload, out)
    except Exception as exc:
        _fail_closed(f"crashed evaluating this call ({type(exc).__name__}: {exc})")
    if out:
        print(out)
    if err:
        sys.stderr.write(err)
    sys.exit(code)


def _fail_closed(why):
    sys.stderr.write(
        f"BLOCKED (fail closed): canopy's gating guard {why}, so it could not check this tool "
        "call. Run /canopy:update; if it persists, report this message to canopy.\n")
    sys.exit(2)


if __name__ == "__main__":
    main()
