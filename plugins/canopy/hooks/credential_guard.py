#!/usr/bin/env python3
"""A tool failing on credentials ends the turn — canopy's error, never the counterpart's news.

A credential failure can arrive as a SUCCESSFUL tool result (an MCP server puts the error in
its text, e.g. "Error: Method doesn't allow unregistered callers"). Left alone, the agent
tells the outside person who asked that "this runner has no logins", marks the thread read,
and the turn finishes `done` with nothing alarmed. Instead canopy raises a clear error that
keeps the turn from finishing and creates an alarm to resolve.

Two modes, one file:

* **after a tool** (PostToolUse / PostToolUseFailure): if the result is a credential failure
  and this session is running a canopy turn, run `canopy turn abort` (the turn ends FAILED on
  canopy-web, which opens the failure investigation, raises its alert and starts the
  debugger's turn — canopy-web apps/harness/turn_abort.py) and stop Claude on the spot
  (`continue: false`). If canopy-web cannot be reached, the turn is still LOCKED here and
  Claude is told to stop and say so.
* **before a tool** (`--pre`, PreToolUse): once this turn is locked, every tool call is
  refused except `canopy turn abort` itself — nothing goes out and nothing is marked read, so
  the thread comes back to the agent and is answered once the credential works. This is the rail; it is keyed on the failure,
  not on what an email says (a body classifier was the first design, and dropped: ACE tells
  reviewers to log in legitimately, and wording walks around a pattern).

**A turn whose job is to test logins** says so first, with `canopy turn login-check`. There a failed
login is the answer, not the end: only the tool (or Bash command) that failed is refused from then on, so
nothing retries a dead login, and the turn goes on to the next item and reports them all. It counts only
when the person asking may hear about logins: canopy's envelope names them owner or admin, or the turn is
canopy's own (`login_check`). In every other turn the declaration changes nothing.

**A login the agent's work can do without** is named in its repo's `config/agent.json`:
`"optional_logins": ["mcp__plugin_canopy_canopy-web__salesforce_*", "bin/triage-salesforce", "gog calendar"]`,
each a tool (a trailing `*` for a group of them) or the first words of a command. When one is refused the turn
goes on without it, does not try it again, and is told to name what is missing in its report. Options between a command's
words do not count (`gog --account a@b calendar list` is `gog calendar`). An entry that is too broad (`_too_broad`: a whole
server, all of `gog`, or canopy's own login, which every turn needs) counts for nothing, and the abort names it.

**A login printed by a command** is hidden after a tool, too: when a Bash call that SUCCEEDED printed a
Playwright call log, its cookie and authorization values are replaced (`hide_printed_logins`), in what
Claude sees, in the transcript and in the file Claude Code saves long output to. So are a private key and
the secrets in this session's own environment, whatever command printed them (`hide_secrets`). Claude Code cannot
replace the output of a FAILED call; `hide_call_log_values.cjs` keeps the value from being printed there.

What counts as a credential failure is deliberately narrow (CREDENTIAL_FAILURE): the agent's
OWN login is missing, expired or refused — no credentials, an OAuth grant gone, a 401, a
bad API key, a key file that is not there. A 403 / "permission denied" is NOT one (that is
sharing on one resource, and asking for access is a fine thing to tell a person). And it
looks only where an error can be the answer, not content that merely quotes one:

* an MCP tool — the failed result, or a successful one that is SHORT (`SHORT_RESULT`) with the
  match near its start (a 48 KB transcript read that quotes an old error is not a failure). A
  successful result that is JSON is judged only on its error fields (`ERROR_FIELDS`): a record
  can quote a failure in any other field (a debug turn reading the investigation of an abort, which
  quotes the error, would otherwise be aborted itself);
* Bash — only a call to the agent's credentialed commands (`canopy`, `gog`, `bin/<agent>-…`):
  a failed one's error, or a short output (exit 0 through a pipe) on a line reading as an error.
  A line made of text the agent itself typed — in this command or an earlier tool call of the
  session (`_own_words`) — is the agent's own note printed back, not an error.

The turn is the one in `~/.canopy/caller/presence/<claude_session_id>.json` (caller_context
writes it on every canopy-delivered prompt). No canopy turn — a person's own session, or the
owner typing at the keyboard — and this does nothing. Any error → exit 0 silently.
"""
from __future__ import annotations  # hooks run under macOS's system python 3.9

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time

CALLER_ROOT = os.path.expanduser("~/.canopy/caller")
LOCK_ROOT = os.path.expanduser("~/.canopy/turn-abort")  # orchestrator/turn_cli.py LOCK_DIR
LOCK_MAX_AGE = 24 * 3600
_SID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")
_TURN = re.compile(r"^[0-9a-fA-F-]{8,64}$")

SHORT_RESULT = 2000
NEAR_START = 400
ABORT_TIMEOUT = 30

CREDENTIAL_FAILURE = [re.compile(p, re.IGNORECASE) for p in (
    r"unregistered callers",                                   # Google: no credentials at all
    r"\binvalid_grant\b",                                      # OAuth refresh token dead
    r"token has been expired or revoked",
    r"invalid authentication credentials",
    r"could not load the default credentials",
    r"\binvalid_client\b",
    r"\b401\b[^\n]{0,40}unauthori[sz]ed|unauthori[sz]ed[^\n]{0,40}\b401\b",
    r"\b(?:http|status|status code|error)[ :]*401\b",
    r"\binvalid api[ _-]?key\b|\bapi key not valid\b|\bincorrect api key\b",
    r"\b(?:missing|no) (?:api key|credentials|access token)\b",
    r"\bauthentication (?:required|failed)\b|\bnot authenticated\b",
    r"\b(?:ENOENT|no such file)[^\n]{0,160}(?:key|credential|token)[\w.-]*\.json",
)] + [re.compile(r"\bUNAUTHENTICATED\b")]                     # gRPC status, upper case only

#: canopy-web's 401s from a route whose credential is a machine's signature (a host site's
#: key, a box's device key or instance role). No agent can make that signature, so the 401 says
#: nothing about the agent's login, and the agent can simply carry on. A host-site tool such as
#: `get_site_agents` must not abort the turn. canopy-web does not offer these as tools,
#: but a long-running session may still have them.
MACHINE_SIGNED_ROUTE = re.compile(
    r"\bno_assertion\b|\bdevice proof refused\b|\bpairing refused\b"
    r"|\bno valid instance-role proof\b", re.IGNORECASE)

#: canopy-web refusing the SESSION's caller token (`apps/tokens/middleware.py`): the
#: conversation token canopy minted for this turn, not the agent's own login. It lapses when
#: canopy-web says the turn is over, and nothing the agent fixes or tells anyone changes that.
#: Aborting on it would lock a session out of everything else it is doing, so it comes back
#: as an ordinary error: the agent says the canopy write did not land and carries on.
CANOPY_CALLER_TOKEN = re.compile(r"\bcaller token does not reach REST\b", re.IGNORECASE)

#: The fields of a successful JSON result that can be the tool's own answer rather than its data.
ERROR_FIELDS = ("error", "errors", "error_description", "detail", "message")

#: A failed Bash call is judged only when it ran one of these (the agent's own logins).
CREDENTIALED_COMMAND = re.compile(r"^\s*(?:\S+/)?(?:canopy|gog|bin/[\w.-]+)\b")
#: A `…/bin/<x>` that is a toolchain's, not an agent repo's: an interpreter, or a bin dir of a
#: virtualenv, Homebrew, the system or a package manager. Otherwise `<venv>/bin/python bench.py`
#: matches `bin/[\w.-]+` and garbled text in its output is read as a credential error. Only `canopy`, `gog` and an agent's own `bin/<agent>-…` hold a login.
_TOOLCHAIN_BIN = re.compile(
    r"^\s*(?:\S*/)?bin/(?:python[\d.]*|pip[\d.]*|node|npm|npx|uv|uvx|ruby|perl|bash|sh|zsh"
    r"|pytest|ipython|jupyter|mlx_[\w.-]+)\b"
    r"|(?:^|/)(?:\.?venv[\w.-]*|env|\.local|\.cargo|\.pyenv|\.nvm|node_modules|homebrew|usr"
    r"|opt|[\w.-]*conda[\w.-]*)/(?:\S+/)?bin/")
_SEGMENTS = re.compile(r"&&|\|\||[;|\n]")
#: Or the empty input agent-core/gating_guard.py `with_empty_input` puts in front.
_CD = re.compile(r"^\s*(?:cd(?:\s|$)|exec\s*<\s*/dev/null\s*$)")
_ERROR_LINE = re.compile(r"error|fail|refus|denied|exception|traceback", re.IGNORECASE)
#: A line of quoted content, never a tool's own error: a git commit body (`git log`/`git show`
#: indent it 4 spaces), a diff line, an email-style quote. Otherwise a failed Bash line that also ran
#: `bin/ada-…` and printed `git log` would abort the turn on a commit subject such as
#: "Salesforce 'Not authenticated' = …".
_QUOTED_LINE = re.compile(r"^(?:    |\t|[+-](?![+-])|>)")
#: A line that is one field of a JSON record (`  "subject": "…",`): data the command printed,
#: such as an email's subject quoting "Error: Not authenticated", unless its key is one of the
#: record's own error fields (ERROR_FIELDS).
_JSON_FIELD = re.compile(r'^\s*[{\[,]?\s*"([^"\\]{1,80})"\s*:')
#: A row of a mail listing (`gog gmail search` prints `<hex id>  <YYYY-MM-DD HH:MM>  <from>
#: <subject> …`): an email the command found, never the command's own error. Canopy's own alert
#: mails carry the failure they report in their subject, so an inbox listing quotes it.
_LISTING_ROW = re.compile(r"^\s*[0-9a-fA-F]{12,}\s+\d{4}-\d{2}-\d{2}\b")
#: A line shorter than this is not judged as the agent's own words even when the command carries
#: it: a bare error such as "Error: not authenticated" can be both a grep pattern and the answer.
OWN_WORDS_MIN = 40
#: A line counts as the agent's own words when it is pieced together from runs of at least this
#: many characters of its own text: a note read back can join two writes (an `--append-notes`
#: from an earlier call, a `sed` edit in this one), or start mid-sentence (`.notes[-400:]`).
OWN_PIECE_MIN = 20
#: How much of the session transcript's end is read for the agent's earlier tool calls.
TRANSCRIPT_TAIL = 4 * 1024 * 1024
_ABORT_COMMAND = re.compile(r"^\s*(?:\S+/)?canopy\s+turn\s+abort\b")
#: What may read the abort's own output: `… 2>&1 | tail -3`. A pure output filter, no file.
_OUTPUT_FILTER = re.compile(r"^\s*(?:tail|head)(?:\s+-n)?(?:\s+-?\d+)?\s*$|^\s*cat\s*$")
#: Tools whose whole job is to report "you need to sign in".
_AUTH_TOOL = re.compile(r"__(?:complete_)?authenticat", re.IGNORECASE)

PRE_REASON = (
    "canopy credential_guard: this turn was aborted — {reason} It cannot do its work, so it "
    "takes no more actions: nothing is sent and nothing is marked read, so the thread comes "
    "back to the agent and is answered once the credential works. {filed} End your reply now with one line saying the turn "
    "was aborted and why. Do not tell any counterpart about logins or runner setup."
)


def _text(value) -> str:
    """Every text in a tool result, however it is shaped."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        if isinstance(value.get("text"), str):
            return value["text"]
        parts = [_text(value[k]) for k in ("content", "error", "stderr", "stdout", "output",
                                           "result") if k in value]
        return "\n".join(p for p in parts if p) or json.dumps(value)[:SHORT_RESULT * 2]
    if isinstance(value, list):
        return "\n".join(t for t in (_text(v) for v in value) if t)
    return str(value)


def _segments(command: str) -> list[str]:
    """The simple commands in a shell line, quote-aware (a `;` inside --reason is not one)."""
    try:
        lex = shlex.shlex(command or "", posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        segs, cur = [], []
        for tok in lex:
            if tok and set(tok) <= set("&|;"):
                segs.append(" ".join(cur))
                cur = []
            else:
                cur.append(tok)
        segs.append(" ".join(cur))
    except ValueError:  # unbalanced quotes: fall back to a plain split
        segs = _SEGMENTS.split(command or "")
    return [seg for seg in segs if seg.strip()]


def runs_credentialed(command: str) -> bool:
    return any(_credentialed_segment(seg) for seg in _segments(command))


#: What `canopy long` runs is judged, not that canopy runs it: a failing test often prints such an error.
_LONG = re.compile(r"(?:\S*/)?canopy\s+long(?:\s+--(?:limit|seconds)[= ]\d+|\s+--)*(?:\s+|$)")


def _credentialed_segment(seg: str) -> bool:
    seg = _LONG.sub("", seg, count=1) if _LONG.match(seg) else seg
    if not CREDENTIALED_COMMAND.match(seg):
        return False
    exe = seg.split(None, 1)[0]
    return os.path.basename(exe) in ("canopy", "gog") or not _TOOLCHAIN_BIN.match(exe)


def is_abort(command: str) -> bool:
    """`canopy turn abort …`, optionally after a `cd` and piped into `tail`/`head`/`cat` —
    and nothing else. The pipe matters: the agent habitually trims output, and refusing
    `canopy turn abort … | tail -3` meant the one call the guard asks for could never run."""
    segs = _segments(command)
    return (any(_ABORT_COMMAND.match(seg) for seg in segs)
            and all(_ABORT_COMMAND.match(seg) or _CD.match(seg) or _OUTPUT_FILTER.match(seg)
                    for seg in segs))


def match(text: str):
    for pattern in CREDENTIAL_FAILURE:
        m = pattern.search(text)
        if m:
            return m
    return None


def _answer_text(text: str) -> str:
    """What a successful result says for itself: all of it, unless it is JSON."""
    try:
        value = json.loads(text)
    except ValueError:
        return text
    if isinstance(value, dict):
        return "\n".join(_text(value[k]) for k in ERROR_FIELDS if k in value)
    return text if isinstance(value, str) else ""


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def _data_field(line: str) -> bool:
    """A JSON field line whose key is not an error field: content, never the tool's error."""
    m = _JSON_FIELD.match(line)
    return bool(m) and m.group(1).lower() not in ERROR_FIELDS


def _flat(text: str) -> str:
    return " ".join(text.split())


def _strings(value):
    """Every string inside a tool call's input."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)


def _earlier_inputs(transcript_path: str) -> list[str]:
    """What the agent typed into its earlier tool calls this session (never their results, which
    hold the errors this guard exists to catch), from the end of the Claude Code transcript."""
    if not transcript_path:
        return []
    try:
        with open(transcript_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - TRANSCRIPT_TAIL))
            raw = fh.read().decode("utf-8", "replace")
    except OSError:
        return []
    texts = []
    for row in raw.splitlines():
        if '"tool_use"' not in row:
            continue
        try:
            rec = json.loads(row)
        except ValueError:
            continue  # the first row, cut by the seek
        message = rec.get("message") if isinstance(rec, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        for part in content if isinstance(content, list) else ():
            if isinstance(part, dict) and part.get("type") == "tool_use":
                texts.extend(_strings(part.get("input")))
    return texts


def _own_words(line: str, own: str) -> bool:
    """True when the line is the agent's own text printed back: every part of it is a run of at
    least OWN_PIECE_MIN characters of `own` (what the agent typed), and the line is at least
    OWN_WORDS_MIN long. An agent writing a note about a credential problem it has seen, then
    reading it back, prints content, never the tool's error."""
    words = _flat(line)
    if len(words) < OWN_WORDS_MIN:
        return False
    i = 0
    while i < len(words):
        lo, hi = 0, len(words) - i  # longest run from i that the agent typed (monotone in length)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if words[i:i + mid] in own:
                lo = mid
            else:
                hi = mid - 1
        if lo < OWN_PIECE_MIN:
            return not any(ch.isalnum() for ch in words[i:])  # only punctuation is left
        i += lo
        while i < len(words) and words[i] == " ":
            i += 1
    return True


def _content_line(line: str) -> bool:
    """A line of data the command printed — quoted text, a JSON data field, a mail listing row."""
    return bool(_QUOTED_LINE.match(line) or _data_field(line) or _LISTING_ROW.match(line))


def credential_failure(data: dict) -> str:
    """The error text when this tool call failed on the agent's credentials, else ""."""
    tool = str(data.get("tool_name") or "")
    failed = data.get("hook_event_name") == "PostToolUseFailure" or "error" in data
    text = _text(data.get("error") if "error" in data else data.get("tool_response")).strip()
    if not text or CANOPY_CALLER_TOKEN.search(text[-SHORT_RESULT * 4:]):
        return ""
    if tool.startswith("mcp__"):
        if _AUTH_TOOL.search(tool) or MACHINE_SIGNED_ROUTE.search(text[:SHORT_RESULT]):
            return ""
        if failed:
            m = match(text[:SHORT_RESULT * 4])
        else:
            if len(text) > SHORT_RESULT:
                return ""
            m = match(_answer_text(text))
            if m and m.start() > NEAR_START:
                m = None
        return text if m else ""
    if tool == "Bash":
        command = str((data.get("tool_input") or {}).get("command") or "")
        if not runs_credentialed(command) or is_abort(command):
            return ""
        tail = text[-SHORT_RESULT:]
        if not failed:
            # Exit 0 can still be a failure (`canopy email send … 2>&1 | tail -2`): judged only
            # when short, and only on a line that itself reads as an error.
            if len(text) > SHORT_RESULT:
                return ""
            if _is_json(text):  # a whole JSON record (`gog … --json`) answers in its error fields
                return tail if match(_answer_text(text)) else ""
        hits = [line for line in tail.splitlines()
                if not _content_line(line) and match(line)
                and (failed or _ERROR_LINE.search(line))]
        if not hits:
            return ""
        own = "\n".join(_flat(t) for t in [command, *_earlier_inputs(
            str(data.get("transcript_path") or ""))])
        return tail if any(not _own_words(line, own) for line in hits) else ""
    return ""


# ── A login printed in a Playwright call log ─────────────────────────────────

#: A shell or git could not change folder: what lost_folder.py is loaded for.
_NO_FOLDER = re.compile(r"(?:cd|pushd): .{1,300}: No such file|can't cd to |:(?:cd|pushd):|cannot change to '|cd: no such file")
#: The command sends a change on its way: what same_work.py is loaded for.
_SENDS_CHANGE = re.compile(r"\bgit\b(?:[^;&|\n]|\\\n)*\b(?:commit|push|cherry-pick|am|revert|rebase)\b"
                           r"|\bgh\b(?:[^;&|\n]|\\\n)*\bpr\b(?:[^;&|\n]|\\\n)*\b(?:create|new)\b")
HIDDEN = "[hidden]"
_CALL_LOG = "Call log:"
_ANSI = r"\x1b\[[\d;]*m"
#: `    - cookie: a=b; c=d`: at the start of a line, or of a string when the log was printed as
#: JSON or by console.log. The value runs to the end of the line, or of that string.
_LOG_HEADER = re.compile(
    rf"((?:^|(?<=\\n)|(?<=[\"'`]))(?:[ \t]|{_ANSI})*- )(cookie|set-cookie|authorization|proxy-authorization)(: )"
    r"((?:\\(?!n)[^\r\n]|[^\\\r\n\x1b])*?)"
    rf"(?=\\n|[\"'`]?\x1b|[\"'`]\s*[,\]}}]|[\"'`]?,?(?: \+)?[ \t]*\r?$)", re.IGNORECASE | re.MULTILINE)
_COOKIE_ATTRIBUTE = re.compile(
    r"\s*(?:path|domain|expires|max-age|samesite|secure|httponly|partitioned|priority)\s*(?:=[^=]*)?\Z",
    re.IGNORECASE)
#: Saved output larger than this is left alone: reading it would hold up the call.
SAVED_OUTPUT_MAX = 64 * 1024 * 1024


def _hide_value(name: str, value: str) -> str:
    """The header with its names kept and its values hidden (`hide` in hide_call_log_values.cjs)."""
    if name.lower().endswith("authorization"):
        scheme = re.match(r"\s*[A-Za-z][\w-]*\s+", value)
        return (scheme.group() if scheme else "") + HIDDEN
    parts = value.split(";")
    for i, part in enumerate(parts):
        if not part.strip() or (i and name.lower() == "set-cookie" and _COOKIE_ATTRIBUTE.match(part)):
            continue
        key, eq, _ = part.partition("=")
        parts[i] = key + eq + HIDDEN if eq else part[:len(part) - len(part.lstrip())] + HIDDEN
    return ";".join(parts)


def hide_call_log(text: str) -> str:
    if _CALL_LOG not in text:
        return text
    return _LOG_HEADER.sub(lambda m: m[1] + m[2] + m[3] + _hide_value(m[2], m[4]), text)


# ── A private key, or one of this session's own secrets, printed by a command ──

_KEY_BEGIN = r"-----BEGIN (?:[A-Z0-9]+ ){0,3}PRIVATE KEY(?: BLOCK)?-----"
#: From one mark to the other, however the lines between are numbered, quoted or escaped.
_WHOLE_KEY = re.compile(
    rf"({_KEY_BEGIN})((?:(?!-----BEGIN )[\s\S]){{16,20000}}?)(-----END (?:[A-Z0-9]+ ){{0,3}}PRIVATE KEY(?: BLOCK)?-----)")
_KEY_TEXT = re.compile(r"[A-Za-z0-9+/=]{40}")
#: Cut short by the command that printed it: the full-width lines right after the mark (a git hash is 40 long).
_CUT_KEY = re.compile(rf"({_KEY_BEGIN})(?:(?:\s|\\[nr]){{1,8}}[A-Za-z0-9+/=]{{60,}})+")
#: Environment names that hold a secret. A bare `_KEY` is often no secret (a thread's, a cache's).
_SECRET_NAME = re.compile(r"(?:^|_)(?:TOKEN|SECRET|PASSWORD|PASSWD|PAT|(?:API|SECRET|PRIVATE|ACCESS)_?KEY)$", re.IGNORECASE)
_SECRET_MIN = 20


def _own_secrets() -> list[str]:
    """The secret values this session was given. Longest first, so that none hides half of another."""
    return sorted({v for k, v in os.environ.items()
                   if _SECRET_NAME.search(k) and len(v) >= _SECRET_MIN and not re.search(r"\s|^[/~.]|://", v)
                   and re.search(r"\d", v) and re.search(r"[A-Za-z]", v)}, key=len, reverse=True)


def _hide_key(m) -> str:
    # Code and docs that only name the two marks have no key text between them.
    return m[1] + HIDDEN + m[3] if _KEY_TEXT.search(m[2]) else m[0]


def hide_secrets(text: str) -> str:
    text = hide_call_log(text)
    if "PRIVATE KEY" in text:
        text = _WHOLE_KEY.sub(_hide_key, text)
        text = _CUT_KEY.sub(lambda m: m[1] + HIDDEN, text)
    for value in _own_secrets():
        text = text.replace(value, HIDDEN)
    return text


def _clean_saved_output(path) -> None:
    """The same, in the file Claude Code saved a long output to."""
    if not isinstance(path, str) or os.path.basename(os.path.dirname(path)) != "tool-results":
        return
    try:
        if os.path.getsize(path) > SAVED_OUTPUT_MAX:
            return
        with open(path, encoding="utf-8", errors="surrogateescape", newline="") as fh:
            text = fh.read()
        cleaned = hide_secrets(text)
        if cleaned != text:
            with open(path, "w", encoding="utf-8", errors="surrogateescape", newline="") as fh:
                fh.write(cleaned)
    except OSError:
        pass


def hide_printed_logins(data: dict) -> dict | None:
    """The hook answer that replaces a Bash result showing a login, or None to leave it be."""
    result = data.get("tool_response")
    if (data.get("tool_name") != "Bash" or data.get("hook_event_name") != "PostToolUse"
            or not isinstance(result, dict)):
        return None
    _clean_saved_output(result.get("persistedOutputPath"))
    cleaned = {k: hide_secrets(v) if k in ("stdout", "stderr") and isinstance(v, str) else v
               for k, v in result.items()}
    if cleaned == result:
        return None
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "updatedToolOutput": cleaned}}


def _with_long_output(data: dict, out: dict | None) -> dict | None:
    """`out`, with what Claude sees of an output too long for one answer (long_output.py). Here, not in a hook of its
    own: of two hooks that replace one result, either may win, and the other could show the secret again."""
    if data.get("tool_name") != "Bash" or data.get("hook_event_name") != "PostToolUse" or (out or {}).get("continue") is False:
        return out
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import long_output
        add = long_output.fit(data.get("tool_response"), hide_secrets)
    except Exception:  # noqa: BLE001 — a convenience: never at the cost of the answer above
        return out
    if not add:
        return out
    said = (out or {}).get("hookSpecificOutput", {})
    if said.get("additionalContext") and add.get("additionalContext"):
        add["additionalContext"] = f"{said['additionalContext']}\n{add['additionalContext']}"
    return {**(out or {}), "hookSpecificOutput": {"hookEventName": "PostToolUse", **said, **add}}


def current_turn(session_id: str, *, root=None) -> str:
    if not session_id or not _SID.match(session_id):
        return ""
    try:
        with open(os.path.join(root or CALLER_ROOT, "presence", f"{session_id}.json"),
                  encoding="utf-8") as fh:
            rec = json.load(fh)
    except (OSError, ValueError):
        return ""
    tid = str(rec.get("turn_id") or "") if isinstance(rec, dict) else ""
    return tid if _TURN.match(tid) else ""


def read_lock(turn_id: str, *, root=None, now=time.time):
    try:
        with open(os.path.join(root or LOCK_ROOT, f"{turn_id}.json"), encoding="utf-8") as fh:
            rec = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(rec, dict) or now() - float(rec.get("at") or 0) > LOCK_MAX_AGE:
        return None
    return rec


def _login_check_path(turn_id: str) -> str:
    return os.path.join(LOCK_ROOT, f"{turn_id}.login-check.json")   # turn_cli.py login_check_path


def login_check(turn_id: str, *, now=time.time):
    """The declaration that this turn tests logins, or None. Only canopy's envelope can make it count."""
    try:
        with open(_login_check_path(turn_id), encoding="utf-8") as fh:
            rec = json.load(fh)
        with open(os.path.join(CALLER_ROOT, f"{turn_id}.json"), encoding="utf-8") as fh:
            env = json.load(fh)
        fresh = now() - float(rec.get("at") or 0) <= LOCK_MAX_AGE
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    ours = (isinstance(env, dict) and env.get("turn_id") == turn_id and env.get("verified") is True
            and env.get("relationship") in ("owner", "admin", "system"))
    return rec if fresh and ours else None


def _what_failed(tool: str, command: str) -> str:
    """What to refuse from now on: the tool, or the program and subcommand of a Bash call."""
    if tool != "Bash":
        return tool
    words = _credentialed_command(command).split()
    return " ".join([os.path.basename(words[0]), *[w for w in words[1:2] if not w.startswith("-")]]) if words else tool


def _failed_before(rec: dict, tool: str, command: str) -> str:
    """The failure this call would repeat, or ""."""
    failed = rec.get("failed") if isinstance(rec.get("failed"), dict) else {}
    tried = ([_what_failed("Bash", seg) for seg in _segments(command) if _credentialed_segment(seg)]
             if tool == "Bash" else [tool])
    return next((str(failed[t]) for t in tried if t in failed), "")


def _optional_path(turn_id: str) -> str:
    return os.path.join(LOCK_ROOT, f"{turn_id}.optional.json")


#: Tools canopy-web serves with somebody else's login. Every other tool there is canopy itself.
_OUTSIDE_LOGINS_IN_CANOPY = ("salesforce_",)
#: `gog`'s options that take the next word as their value (`gog --help`, Flags).
_GOG_VALUE_OPTIONS = {"-a", "--account", "--home", "--color", "--client", "--access-token", "--quota-project",
                      "--enable-commands", "--enable-commands-exact", "--disable-commands", "--select"}


def _declared_optional() -> list[str]:
    try:
        with open(os.path.join(os.environ["CLAUDE_PROJECT_DIR"], "config", "agent.json"), encoding="utf-8") as fh:
            named = json.load(fh).get("optional_logins")
    except (KeyError, OSError, ValueError, AttributeError):
        return []
    return [e.strip() for e in named if isinstance(e, str) and e.strip()] if isinstance(named, list) else []


def _command_words(command: str) -> list[str]:
    """The program and the words after it, without options or a trailing `...`."""
    words: list[str] = []
    rest = iter(command.split())
    for word in rest:
        if words and word.startswith("-"):
            if words[0] == "gog" and word in _GOG_VALUE_OPTIONS:
                next(rest, None)
        elif re.search(r"\w", word):
            words.append(word if words else os.path.basename(word))
    return words


def _too_broad(entry: str) -> bool:
    """Would this entry let a turn go on without a login the agent's work always needs?"""
    if entry.startswith("mcp__"):
        _, server, tool = (entry.split("__", 2) + ["", ""])[:3]
        if not re.fullmatch(r"[A-Za-z0-9][\w-]*|[A-Za-z0-9]{3}[\w-]*\*", tool):     # a `*` needs a group's name before it
            return True
        return "canopy" in server and not tool.startswith(_OUTSIDE_LOGINS_IN_CANOPY)
    words = _command_words(entry)
    return "*" in entry or not words or words[0] == "canopy" or words == ["gog"]


def optional_logins() -> list[str]:
    """The logins this session's agent says its work can do without (`config/agent.json`)."""
    return [e for e in _declared_optional() if not _too_broad(e)]


def _is_named(entry: str, tool: str, seg: str) -> bool:
    if tool != "Bash":
        return tool.startswith(entry[:-1]) if entry.endswith("*") else tool == entry
    want = _command_words(entry)
    return bool(want) and want == _command_words(seg)[:len(want)]


def _refused_entry(tool: str, command: str) -> str:
    """What to say of an entry meant for this login that was too broad to count, or ""."""
    uses = [seg for seg in _segments(command) if _credentialed_segment(seg)] if tool == "Bash" else [""]
    entry = next((e for e in _declared_optional() if _too_broad(e) and any(_is_named(e, tool, seg) for seg in uses)), "")
    return (f" (`{entry}` under optional_logins in config/agent.json is too broad to count: name one outside service's tools "
            "or commands, like `gog calendar`; canopy's own login is never optional)") if entry else ""


def _optional(tool: str, command: str) -> list[str]:
    """Per login this call uses, the entry that makes it optional, or "" for one the work needs."""
    named = optional_logins()
    uses = [seg for seg in _segments(command) if _credentialed_segment(seg)] if tool == "Bash" else [""]
    return [next((e for e in named if _is_named(e, tool, seg)), "") for seg in uses]


def _failed_optional(turn_id: str) -> dict:
    try:
        with open(_optional_path(turn_id), encoding="utf-8") as fh:
            rec = json.load(fh)
    except (OSError, ValueError):
        rec = {}
    return rec if isinstance(rec, dict) else {}


def _record_failed_login(path: str, rec: dict, what: str, reason: str) -> None:
    rec["failed"] = {**(rec.get("failed") if isinstance(rec.get("failed"), dict) else {}), what: reason}
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(rec, fh)
    os.replace(tmp, path)


def _matched_line(error: str) -> str:
    """The line the failure was judged on, else the start of the output.

    The abort reason is the only record of WHY a turn was aborted (a laptop runner's transcript
    never reaches canopy-web), so it quotes the line that matched, not whatever the output
    happens to start with."""
    for line in error.splitlines():
        if not _content_line(line) and match(line):
            return " ".join(line.split())
    return " ".join(error.split())


def _credentialed_command(command: str) -> str:
    """The first credentialed simple command in a Bash line (what ran the agent's login)."""
    for seg in _segments(command):
        if _credentialed_segment(seg):
            return " ".join(seg.split())
    return ""


def summary(tool: str, error: str, command: str = "") -> str:
    line = _matched_line(error)[:300]
    m = match(line)
    pattern = f" [matched {m.group(0)!r}]" if m else ""
    ran = _credentialed_command(command)[:160]
    where = f" (command: {ran})" if ran else ""
    return f"{tool} failed on the agent's credentials: {line}{pattern}{where}"


def run_abort(turn_id: str, tool: str, reason: str) -> bool:
    """`canopy turn abort` — it files the abort AND writes the lock. True when filed."""
    exe = shutil.which("canopy")
    if not exe:
        return False
    try:
        done = subprocess.run([exe, "turn", "abort", "--turn", turn_id, "--tool", tool,
                               "--reason", reason], stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=ABORT_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def write_lock(turn_id: str, tool: str, reason: str, *, root=None) -> None:
    """The lock without the CLI (none on PATH, or it timed out): the turn still stops."""
    d = root or LOCK_ROOT
    path = os.path.join(d, f"{turn_id}.json")
    if os.path.exists(path):
        return
    try:
        os.makedirs(d, mode=0o700, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"turn_id": turn_id, "reason": reason, "tool": tool, "filed": False,
                       "at": time.time()}, fh)
    except OSError:
        pass


def after_tool(data: dict) -> dict | None:
    error = credential_failure(data)
    if not error:
        return None
    turn_id = current_turn(str(data.get("session_id") or ""))
    if not turn_id or read_lock(turn_id):
        return None
    tool = str(data.get("tool_name") or "")
    command = str((data.get("tool_input") or {}).get("command") or "") if tool == "Bash" else ""
    reason = summary(tool, error, command)
    check = login_check(turn_id)
    if check is not None:
        what = _what_failed(tool, command)
        _record_failed_login(_login_check_path(turn_id), check, what, reason)
        return {"hookSpecificOutput": {
            "hookEventName": data.get("hook_event_name") or "PostToolUse",
            "additionalContext": f"canopy credential_guard: {reason} This turn tests logins, so it goes on: put this "
                                 f"error in your report and test the next item. Do not try `{what}` again."}}
    entries = _optional(tool, command)
    if entries and all(entries):
        for entry in entries:
            _record_failed_login(_optional_path(turn_id), _failed_optional(turn_id), entry, reason)
        return {"hookSpecificOutput": {
            "hookEventName": data.get("hook_event_name") or "PostToolUse",
            "additionalContext": f"canopy credential_guard: {reason} This agent's config/agent.json calls that login "
                                 "optional, so the turn goes on: do not try it again, finish the work without it, and name in "
                                 "your report what is missing because of it. To anyone but your owner say only that the lookup "
                                 "was not available."}}
    reason += _refused_entry(tool, command)
    filed = run_abort(turn_id, tool, reason)
    write_lock(turn_id, tool, reason)
    if filed:
        return {"continue": False,
                "stopReason": f"Canopy aborted this turn: {reason} The turn is marked failed "
                              "and raised with the agent's owner; it takes no further actions."}
    return {"decision": "block",
            "reason": PRE_REASON.format(
                reason=reason,
                filed=("canopy-web could not be told, so run `canopy turn abort --turn "
                       f"{turn_id} --tool {tool} --reason \"<that error>\"` once; if it fails "
                       "again, end on: \"turn aborted, NOT filed on canopy-web\".")) }


def before_tool(data: dict) -> dict | None:
    turn_id = current_turn(str(data.get("session_id") or ""))
    lock = read_lock(turn_id) if turn_id else None
    if not lock:
        check = login_check(turn_id) if turn_id else None
        tool, command = str(data.get("tool_name") or ""), str((data.get("tool_input") or {}).get("command") or "")
        again = _failed_before(check, tool, command) if check else ""
        dead = _failed_optional(turn_id).get("failed") if turn_id and not again else None
        gone = next((str(dead[e]) for e in _optional(tool, command) if e in dead), "") if dead else ""
        if gone:
            return {"hookSpecificOutput": {
                "hookEventName": "PreToolUse", "permissionDecision": "deny",
                "permissionDecisionReason": f"canopy credential_guard: this optional login was already refused in this turn: {gone} "
                                            "Trying it again cannot help. Go on without it and name in your report what is missing."}}
        if again:
            return {"hookSpecificOutput": {
                "hookEventName": "PreToolUse", "permissionDecision": "deny",
                "permissionDecisionReason": f"canopy credential_guard: this login already failed in this turn: {again} "
                                            "Trying it again cannot help. Report it and test the next item."}}
        return None
    if data.get("tool_name") == "Bash" and is_abort(
            str((data.get("tool_input") or {}).get("command") or "")):
        return None
    filed = ("Canopy has marked it failed and raised it with the owner." if lock.get("filed")
             else f"It is NOT yet filed on canopy-web: run `canopy turn abort --turn {turn_id} "
                  "--reason \"…\"` (the one call allowed).")
    return {"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny",
        "permissionDecisionReason": PRE_REASON.format(reason=lock.get("reason") or "", filed=filed)}}


def _helper(name: str):
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    return __import__(name)


def add_notes(data: dict, out: dict | None) -> dict | None:
    """`out` with what helps after this call: where a folder is that a relative `cd` of it did not find (lost_folder.py),
    how to run tests that its time limit cut (cut_tests.py), and, after a commit, a push or `gh pr create`, whose pull request
    looks like the same change (same_work.py). Each is loaded only then."""
    if data.get("tool_name") != "Bash" or (out and ("continue" in out or "decision" in out)):
        return out
    try:
        text = _text(data.get("error") if "error" in data else data.get("tool_response"))
        command, cwd, note = str((data.get("tool_input") or {}).get("command") or ""), str(data.get("cwd") or ""), ""
        if _NO_FOLDER.search(text):
            note = _helper("lost_folder").note(command, text, cwd, str(data.get("session_id") or ""),
                                               os.environ.get("CLAUDE_PROJECT_DIR") or "")
        if not note and "Command timed out after" in text[:80]:
            cut = _helper("cut_tests")
            note = cut.note(command, cwd) if cut.CUT.match(text) else ""
        # A call that failed may still have opened one.
        if not note and _SENDS_CHANGE.search(command) and ("error" not in data or "/pull/" in text):
            note = _helper("same_work").note(command, text, cwd, str(data.get("session_id") or ""), str(data.get("transcript_path") or ""))
    except Exception:  # noqa: BLE001 — a help, never a reason to lose what the guard has to say
        return out
    if not note:
        return out
    said = (out or {}).get("hookSpecificOutput", {})
    return {**(out or {}), "hookSpecificOutput": {
        "hookEventName": data.get("hook_event_name") or "PostToolUse", **said,
        "additionalContext": f"{said['additionalContext']} {note}" if said.get("additionalContext") else note}}


def main(argv) -> int:
    try:
        data = json.load(sys.stdin)
        if "--pre" in argv:
            out = before_tool(data)
        else:
            hidden = hide_printed_logins(data)
            if hidden:  # so that an abort does not quote it either
                data["tool_response"] = hidden["hookSpecificOutput"]["updatedToolOutput"]
            out = add_notes(data, after_tool(data))
            if hidden:
                out = {**(out or {}), "hookSpecificOutput": {**(out or {}).get("hookSpecificOutput", {}),
                                                             **hidden["hookSpecificOutput"]}}
            out = _with_long_output(data, out)
        if out:
            print(json.dumps(out))
    except Exception:  # noqa: BLE001 — never wedge a session on a broken guard
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
