#!/usr/bin/env python3
"""Confine a CALLER's session to its profile — the enforcement half of read mode and host sites.

canopy-web decides, per turn, whether the person who asked is the agent's owner
or an admin (full access) or a caller — anyone else — who reaches only what the
agent's read mode or one of its host sites may do (held on canopy-web). The
runner opens every caller turn in its OWN emdash session, named `cx-…`, and writes
that profile to
`~/.canopy/profiles/<task>.json` BEFORE the session starts. This hook, registered
by the canopy plugin for every session on the box, is what makes the profile
binding: in a `cx-` session, a tool call that the profile does not list is
refused.

**Allowlist, fail closed.** Everything not listed is denied. A `cx-` session
whose profile is missing, unreadable or malformed denies EVERYTHING — a caller's
session must never fall back to the full profile because a file was absent.

**Found from the transcript path, not the cwd.** Claude Code keys a session's
transcript directory on the directory the session STARTED in, and never moves
it; `cwd` follows `cd`. So the task name is read from the transcript directory
(`…-worktrees-<repo>[-<hex>]-emdash-<task>-<suffix>`), anchored at the FIRST
`-emdash-` after `-worktrees-` so an email subject slugged into a name cannot
move the anchor. Any `-emdash-cx-` anywhere that does not anchor cleanly is
treated as restricted-and-unresolvable: deny. The inverse cannot happen — a
restricted session always has `-emdash-cx-` right at the anchor.

**Cheap for everyone else.** A session that is not `cx-` is decided from the
transcript path STRING alone: no file is opened, so the hook costs every
ordinary tool call on the box one JSON parse and one substring test.

Profile shape (written by the runner from canopy-web's envelope):
    {"version": 1, "capability": {"name", "tools", "bash", "read_paths", …},
     "thread_id": "…", "turn_id": "…"}

  (`capability` is the wire name of the profile's key, `PROFILE_FILE_KEY`; its `name`
  is read mode's stored name `ask`, or a host site's.)

  tools       fnmatch patterns over the TOOL NAME (`Read`, `mcp__canopy-web__who_is_asking`)
  bash        patterns over the command's ARGUMENTS, token for token: `*` is one
              argument, and never a flag; a command with an operator, $(),
              backticks or an UNQUOTED brace/glob/tilde (`{ } * ? [ ~`) is refused
  read_paths  fnmatch patterns a path-taking tool's target (resolved) must match;
              `{cwd}` is the session's working directory. Empty → no path allowed.
  write_paths the same, for tools that CHANGE a file (Write/Edit/MultiEdit/
              NotebookEdit). Checked INSTEAD of read_paths. Empty or absent →
              no writes at all. Separate: with one list, a
              caller who could read the worktree could overwrite the script its
              `bash` allowlist runs (bin/ace-email) and then run it.

`{thread_id}` in a pattern is the conversation's thread, so a caller's session
can read and answer THEIR thread and no other.

**The session's own tool output is always readable.** Claude Code does not show a
large tool result inline: it saves it to `<project-dir>/<session-id>/tool-results/`
and shows the first 2 KB. That directory is outside the worktree, so without this
rule an allowed command whose output is large (`canopy email read` on a 15-message
thread) returns a preview and a path the session may not open, and the caller's
newest message, which comes last, is never seen. Only a read tool may open it, only the
session's OWN directory (derived from its transcript path), resolved like any
other path so `..` and symlinks cannot leave it.
"""
import fnmatch
import json
import os
import re
import shlex
import sys

#: The runner reads this to decide whether it may report `profiles` to canopy-web.
#: Bump only when the profile contract changes.
#: 2 = also honours CANOPY_PROFILE (the cloud runner, which spawns claude itself).
#: 3 = writes are checked against `write_paths` (absent → none), not read_paths.
#: 4 = honours `attachment_dirs`: the files a person sent with a private conversation's
#:     turn, put in that turn's own directory, readable by Read and nothing else.
#:     A read-mode chat's files use the same field.
#: 5 = reads a command to its end, as bash does (`argv`): canopy-web gives new shell lines only to this one.
PROFILE_ENFORCEMENT_VERSION = 5

PROFILE_ROOT = os.path.expanduser("~/.canopy/profiles")
# Wire names: the runner writes the profile file in these words, so they are read here
# and nowhere else; messages say "read mode" and "host site".
#: The key in a profile file that holds what the turn may do.
PROFILE_FILE_KEY = "capability"
#: The stored name of read mode.
READ_MODE_STAMP = "ask"
_ANCHOR = re.compile(r"-worktrees-.+?-emdash-(?P<leaf>.+)$")
_RESTRICTED = "cx-"
#: Refused anywhere in a caller's command, quoted or not: the shell still expands
#: `$(…)` and backticks inside double quotes, and a caller's command is ONE
#: invocation of an allowed program. Bodies travel by --body-file, never inline.
_NEVER = re.compile(r"[`$\n\r\\]")
_OPERATOR = set(";&|<>()")
#: Characters bash EXPANDS when they stand unquoted in a word: braces (`{a,b}` → two
#: arguments), globs (`*`, `?`, `[` → any number of paths) and tilde (`~` → a home
#: directory). Each turns the ONE argument the matcher judged into something else by
#: the time the program runs — `--body-file {/proc/self/environ,--repo=x}` is one
#: token to shlex and two to bash, the second a flag nobody allowed. Refused when
#: UNQUOTED; inside quotes they are text (a `--caught "a promise?"`).
_EXPANDS = set("{}*?[~")
#: A pattern slot that is a wildcard, not a literal.
_WILD = re.compile(r"[*?\[]")
#: Tools that act on a path, and the input keys that carry it.
_PATH_KEYS = {
    "Read": ("file_path",), "Write": ("file_path",), "Edit": ("file_path",),
    "MultiEdit": ("file_path",), "NotebookRead": ("notebook_path",),
    "NotebookEdit": ("notebook_path",), "Glob": ("path",), "Grep": ("path",), "LS": ("path",),
}
#: Tools that CHANGE the file at their path: checked against write_paths.
_WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}


def restricted_task(transcript_path: str):
    """(is_restricted, task_candidates) from the transcript path alone.

    EVERY path component is examined, not just the parent directory: a
    subagent's transcript lives deeper (`<project-dir>/<session>/subagents/…`),
    and reading only the parent there would call a caller's session
    unrestricted.
    """
    parts = [p for p in (transcript_path or "").split("/") if p]
    marked = [p for p in parts if "-emdash-cx-" in p]
    if not marked:
        return False, []
    m = _ANCHOR.search(marked[0])
    leaf = m.group("leaf") if m else ""
    if not leaf.startswith(_RESTRICTED):
        return True, []                     # looks restricted, cannot resolve: deny
    # emdash appends a random `-<suffix>` to the task name; older layouts did not.
    base, _, _ = leaf.rpartition("-")
    return True, [leaf] + ([base] if base.startswith(_RESTRICTED) else [])


def own_results_dir(transcript_path: str):
    """`<project-dir>/<session-id>/tool-results`, where Claude Code saves THIS
    session's oversized tool output — or None if the path has no recognisable shape.

    A top-level transcript is `<project-dir>/<session-id>.jsonl`; a subagent's is
    `<project-dir>/<session-id>/subagents/agent-….jsonl` and shares its parent's
    directory. Either way the session directory is the transcript's own sibling,
    so one session can never name another's.
    """
    parts = (transcript_path or "").split("/")
    if "subagents" in parts:
        session_dir = "/".join(parts[:parts.index("subagents")])
    elif transcript_path.endswith(".jsonl"):
        session_dir = transcript_path[: -len(".jsonl")]
    else:
        return None
    if not os.path.basename(session_dir):
        return None
    return os.path.join(session_dir, "tool-results")


def _in_dir(path: str, directory, cwd: str) -> bool:
    if not (path and directory):
        return False
    real = os.path.realpath(os.path.join(os.path.realpath(cwd) if cwd else "/",
                                         os.path.expanduser(path)))
    root = os.path.realpath(directory)
    return real == root or real.startswith(root + "/")


def load_profile(candidates, root=None):
    root = root or PROFILE_ROOT
    for name in candidates:
        if not re.fullmatch(r"cx-[a-z0-9-]{1,200}", name):
            continue
        try:
            with open(os.path.join(root, f"{name}.json"), encoding="utf-8") as fh:
                prof = json.load(fh)
        except (OSError, ValueError):
            continue
        allowed = prof.get(PROFILE_FILE_KEY) if isinstance(prof, dict) else None
        if isinstance(allowed, dict):
            return prof
    return None


def load_profile_file(path: str):
    """A profile named by CANOPY_PROFILE. Missing or malformed → None → deny all."""
    try:
        with open(path, encoding="utf-8") as fh:
            prof = json.load(fh)
    except (OSError, ValueError):
        return None
    return prof if isinstance(prof, dict) and isinstance(prof.get(PROFILE_FILE_KEY), dict) else None


def _subst(pattern: str, prof: dict, cwd: str) -> str:
    return (pattern.replace("{thread_id}", str(prof.get("thread_id") or "\0no-thread\0"))
                   .replace("{cwd}", cwd or "\0no-cwd\0"))


def _unquoted_expansion(cmd: str) -> bool:
    """True if `cmd` holds a brace, glob or tilde character outside quotes.

    Quoting here is simple because `_NEVER` has already refused backslashes, `$`
    and backticks: nothing can escape a quote or end one early, so a `'…'` or
    `"…"` span is literal text to bash exactly as it is to this scan."""
    quote = ""
    for ch in cmd:
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        elif ch in _EXPANDS:
            return True
    return False


def argv(cmd: str):
    """The command's arguments, or None if it is anything but one plain invocation.

    Parsed with shlex in punctuation mode, so an UNQUOTED operator (`;`, `&&`, `|`,
    `>`, `(`) comes out as its own token and is refused, while the same character
    inside quotes — a subject like "Re: payments (Q3)" — is just text.
    """
    if _NEVER.search(cmd) or _unquoted_expansion(cmd):
        return None
    lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    # Every character is judged: to shlex a `#` starts a comment anywhere, to bash only at the start of a word.
    lex.commenters = ""
    try:
        toks = list(lex)
    except ValueError:                        # unbalanced quotes
        return None
    if not toks or any(t and set(t) <= _OPERATOR for t in toks):
        return None
    return toks


def _argv_matches(toks, pattern: str, prof, cwd) -> bool:
    """Token for token: `*` stands for exactly ONE argument, never several — so
    `--body-file *` cannot absorb a trailing `--to attacker@example.com`. Nor can
    a wildcard slot hold a FLAG: `--caught *` takes `--caught none`, never
    `--caught --repo=…`, which the program would read as an option nobody allowed.
    A token matched against a `{cwd}/…` pattern must also RESOLVE inside the
    worktree, which is what stops `{cwd}/../../.ssh/id_rsa`."""
    rcwd = os.path.realpath(cwd) if cwd else ""
    try:
        want = shlex.split(_subst(pattern, prof, rcwd))
    except ValueError:
        return False
    if len(want) != len(toks):
        return False
    for tok, pat in zip(toks, want):
        if not fnmatch.fnmatchcase(tok, pat):
            return False
        if tok.startswith("-") and not pat.startswith("-") and _WILD.search(pat):
            return False
        if rcwd and pat.startswith(rcwd + "/"):
            real = os.path.realpath(os.path.join(rcwd, tok))
            if not real.startswith(rcwd + "/"):
                return False
    return True


def _path_ok(path: str, patterns, prof, cwd) -> bool:
    """The resolved target must match a pattern. Resolving (realpath) is what
    defeats `..` and symlinks; `{cwd}` is resolved the same way so the two
    sides compare like for like (macOS alone maps /var → /private/var)."""
    if not path:
        return False
    rcwd = os.path.realpath(cwd) if cwd else ""
    real = os.path.realpath(os.path.join(rcwd or "/", os.path.expanduser(path)))
    # A directory is inside `{cwd}/**` when its contents are: test it with the
    # trailing slash too, or a bare Grep at the worktree root is refused.
    targets = (real, real + "/") if os.path.isdir(real) else (real,)
    return any(fnmatch.fnmatchcase(t, os.path.expanduser(_subst(p, prof, rcwd)))
               for p in patterns for t in targets)


def _is_own_envelope(tool: str, tool_input: dict, prof: dict) -> bool:
    """The session's caller envelope — the one file outside the worktree it is TOLD
    to read (`--caller <path>`). Exactly that path, resolved, by Read only."""
    own = prof.get("caller_path")
    if tool != "Read" or not own:
        return False
    target = str((tool_input or {}).get("file_path") or "")
    return bool(target) and os.path.realpath(os.path.expanduser(target)) == os.path.realpath(own)


def _is_own_attachment(tool: str, tool_input: dict, prof: dict) -> bool:
    """A file a person sent with THIS turn (a private conversation's, canopy-web
    `private_attachments`; a read-mode chat's, canopy-web `chat_files`): the runner puts it
    in the turn's own directory and names that directory in `attachment_dirs`. Read only, a
    file inside one of them, resolved — the one exception beside the envelope, and no wider:
    the profile's own read_paths and tools are unchanged. The directory is named for the
    turn, so one named for another turn is refused even if a profile lists it."""
    dirs = prof.get("attachment_dirs") or []
    turn = str(prof.get("turn_id") or "")
    if tool != "Read" or not isinstance(dirs, list):
        return False
    target = str((tool_input or {}).get("file_path") or "")
    if not target or not os.path.isabs(os.path.expanduser(target)):
        return False
    return any(isinstance(d, str) and os.path.isabs(d) and turn and os.path.basename(d) == turn
               and _in_dir(target, d, "/") for d in dirs)


def _profile_words(name) -> str:
    """The profile a refusal names: read mode, or the host site it is."""
    if name == READ_MODE_STAMP:
        return "read mode"
    return f"the host site '{name}'" if name else "its profile"


def decide(tool: str, tool_input: dict, prof: dict, cwd: str, results_dir=None):
    """None to allow, else the reason to refuse. `results_dir` is the session's own
    tool-results directory (see `own_results_dir`), readable by any listed read tool."""
    if _is_own_envelope(tool, tool_input, prof) or _is_own_attachment(tool, tool_input, prof):
        return None
    may = prof[PROFILE_FILE_KEY]
    name = _profile_words(may.get("name"))
    tools = may.get("tools") or []
    if tool == "Bash":
        cmd = str((tool_input or {}).get("command") or "").strip(" \t\n")   # no more than bash itself drops
        toks = argv(cmd)
        if toks is None:
            return (f"this session answers a caller through {name}; a command here is one "
                    "program with its arguments — no chaining, pipes, redirection, $() or backticks, "
                    "and no unquoted {}, *, ?, [ or ~")
        if any(_argv_matches(toks, p, prof, cwd) for p in may.get("bash") or []):
            return None
        return f"this session answers a caller through {name}, which does not allow: {cmd[:160]}"
    if not any(fnmatch.fnmatchcase(tool, p) for p in tools):
        return f"this session answers a caller through {name}, which does not include the {tool} tool"
    if tool == "Glob":
        # The PATTERN can name a path too (`/etc/**`, `../**`), and would list
        # names outside the worktree whatever `path` says.
        pat = str((tool_input or {}).get("pattern") or "")
        if pat.startswith(("/", "~")) or ".." in pat.split("/"):
            return f"this session answers a caller through {name}; that pattern reaches outside what it may touch"
    keys = _PATH_KEYS.get(tool)
    if keys:
        paths = [str((tool_input or {}).get(k) or "") for k in keys]
        if tool in ("Glob", "Grep", "LS") and not any(paths):
            paths = [cwd]
        writes = tool in _WRITE_TOOLS
        allowed = may.get("write_paths") if writes else may.get("read_paths")
        for p in paths:
            if not writes and _in_dir(p, results_dir, cwd):
                continue
            if not _path_ok(p, allowed or [], prof, cwd):
                return f"this session answers a caller through {name}; {p or 'that path'} is outside what it may touch"
    return None


def main() -> int:
    """Fail closed throughout: a payload this hook cannot read, or an error while it
    judges one, refuses the call (exit 2). An unhandled exception would exit 1, which
    Claude Code treats as a non-blocking hook error — the call would run."""
    try:
        return _judge()
    except Exception as exc:  # noqa: BLE001 — never let an error become an allow
        print(f"canopy: profile_guard could not judge this call ({type(exc).__name__}), so it "
              "is refused.", file=sys.stderr)
        return 2


def _judge() -> int:
    try:
        data = json.load(sys.stdin)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        # Claude Code always sends a JSON object: anything else is not a payload this
        # hook can place, and a caller's session must never get through on one.
        print("canopy: profile_guard could not read this tool call's payload, so it is "
              "refused.", file=sys.stderr)
        return 2
    # A runner that spawns claude itself (the cloud runner) names the profile
    # outright; it is inherited by this hook and cannot be unset by the agent.
    explicit = os.environ.get("CANOPY_PROFILE", "")
    if explicit:
        prof = load_profile_file(explicit)
    else:
        restricted, candidates = restricted_task(data.get("transcript_path", ""))
        if not restricted:
            return 0
        prof = load_profile(candidates)
    if prof is None:
        print("canopy: this is a caller's session and its profile could not be found, so "
              "nothing is allowed. The runner writes ~/.canopy/profiles/<task>.json before "
              "the session starts.", file=sys.stderr)
        return 2
    why = decide(data.get("tool_name", ""), data.get("tool_input") or {}, prof,
                 data.get("cwd") or "", own_results_dir(data.get("transcript_path", "")))
    if why:
        print(f"canopy: {why}.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
