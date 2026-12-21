"""Request provenance — every call canopy makes to canopy-web says WHAT made it and,
from inside a runner-launched Claude session, WHICH turn/session it came from.

Why: a scratch script in one Claude session posted chat messages to agent hal, and
nothing on canopy-web could say what had created those sessions. The bearer token
names an identity (hal), not a caller — every turn hal runs uses the same PAT. So the
client now attaches, beside the bearer:

  X-Canopy-Client          <tool>/<version>          e.g. canopy-cli/0.2.590
  X-Canopy-Parent-Turn     canopy-web turn uuid       the turn this session is running
  X-Canopy-Parent-Session  canopy-web session uuid    that turn's chat session
  X-Canopy-Claude-Session  Claude Code session id
  User-Agent               canopy-cli/<version> (python/<x.y>; <platform>)

canopy-web persists and logs them; it tolerates any of them missing, so a header
that cannot be computed is simply left off.

THE PARENT TURN IS THE WHOLE CONTRACT. A canopy-web turn already records which
runner claimed it (and so the runner's type and host), its chat session, its
origin and its initiator — the server derives all of that from the id. Nothing
runner-specific goes on the wire, so a new kind of runner only has to export
`CANOPY_TURN_ID` (and `CANOPY_SESSION_ID` when it has one).

WHERE THE PARENT COMES FROM — first source with a value wins, per field:
  1. env `CANOPY_TURN_ID` / `CANOPY_SESSION_ID` — the cloud runner exports these
     into every session it launches.
  2. the caller envelope `CANOPY_CALLER` names (`turn_id`, `conversation.session_id`)
     — the cloud runner's older contract, still set beside the above.
  3. `~/.canopy/caller/by-task/<task>.json` — the laptop path. emdash launches laptop
     sessions, so the runner cannot set env vars; the plugin's UserPromptSubmit hook
     (`plugins/canopy/hooks/caller_context.py`) claims the runner's one-shot caller
     pointer and leaves this durable record keyed by emdash task. The task is read off
     the worktree path (`…/worktrees/<repo>/emdash-<task>-<suffix>/…`). The task name
     is only this machine's way of FINDING the turn id — it is never sent.
  4. `~/.canopy/caller/pending/<task>.json` — the runner's pointer itself, read and
     LEFT for the hook, only while fresh. The by-task record does not exist until the
     first prompt is submitted, and SessionStart runs before that: its `canopy cred
     sync` read the agent's vault with no turn, and canopy-web emailed the owner
     "read outside a turn" for the turn's own start.
The Claude session id is `CLAUDE_CODE_SESSION_ID` (what Claude Code exports to its
tools), `CLAUDE_SESSION_ID`, then the by-task record's `claude_session_id` (the hook
input's `session_id`).

NEVER FAILS A REQUEST. Every lookup is best-effort; `provenance_headers()` swallows
everything and at worst returns only the client headers. Stdlib only — the canopy
plugin has no third-party HTTP deps, and this runs on every call.
"""
from __future__ import annotations

import json
import os
import platform
import re
import sys
import time
from functools import lru_cache
from pathlib import Path
from typing import Optional

CALLER_ROOT = Path.home() / ".canopy" / "caller"
DEFAULT_CLIENT = "canopy-cli"

_UUID = re.compile(r"^[0-9a-fA-F-]{8,64}$")
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")
# Header values must be one printable line; anything else is dropped, not escaped.
_HEADER_SAFE = re.compile(r"^[\x20-\x7e]{1,256}$")

HEADER_CLIENT = "X-Canopy-Client"
HEADER_ACTS_AS = "X-Canopy-Acts-As"
HEADER_TURN = "X-Canopy-Parent-Turn"
HEADER_SESSION = "X-Canopy-Parent-Session"
HEADER_CLAUDE = "X-Canopy-Claude-Session"
#: Why this process acts with its agent's STORED canopy login instead of the login
#: canopy-web issues for its turn or session: canopy-web records every use of the stored
#: login, with this reason, while that fallback is under review.
HEADER_LOGIN_FALLBACK = "X-Canopy-Login-Fallback"
#: The cloud runner's reason for a turn it gave no turn login (`cloud_runner._agent_token_env`).
LOGIN_FALLBACK_ENV = "CANOPY_LOGIN_FALLBACK"
_LOGIN_FALLBACK_CODE = re.compile(r"^[a-z0-9._:-]{1,64}$")
#: Set by `canopy_web.resolve_token` when it resolved the agent's stored login itself.
_login_fallback = ""


def caller_root() -> Path:
    """Read at call time so a test that monkeypatches `CALLER_ROOT` moves this too."""
    return CALLER_ROOT


def by_task_dir() -> Path:
    return caller_root() / "by-task"


def pending_dir() -> Path:
    return caller_root() / "pending"


#: The runner's own freshness window for a pointer (canopy-web
#: `runner/canopy_runner/canopy_runner/caller.py` PENDING_FRESH_SECONDS): a pointer
#: the send never followed must not lend its turn to a later session.
PENDING_FRESH_SECONDS = 120


@lru_cache(maxsize=1)
def _version() -> str:
    try:
        from orchestrator import version as _v

        return _v.resolve()
    except Exception:  # noqa: BLE001 — a version probe must never break a request
        return "unknown"


def client_id(client: str = DEFAULT_CLIENT) -> str:
    """`<tool>/<version>`, e.g. `canopy-cli/0.2.590`."""
    return f"{client}/{_version()}"


def user_agent(client: str = DEFAULT_CLIENT) -> str:
    py = f"{sys.version_info.major}.{sys.version_info.minor}"
    return f"{client_id(client)} (python/{py}; {platform.system().lower() or 'unknown'})"


def task_candidates(cwd: Optional[str] = None) -> list:
    """emdash task names this cwd could belong to, most specific first.

    emdash starts a session in `…/worktrees/<repo>-<hash>/emdash-<task>-<suffix>`; the
    random `-<suffix>` makes the bare stem the likelier task name, so both are tried
    (the same rule `caller_context.task_candidates` applies to the transcript path).
    """
    out: list = []
    # emdash exports the task name into the session; it reaches a process whose cwd
    # is not the worktree (the MCP headersHelper runs from
    # the plugin root). It is already the bare task name, so it is used as given.
    # Ignored when the caller names a cwd explicitly.
    named = "" if cwd else os.environ.get("EMDASH_TASK_NAME", "").strip()
    if named and _NAME.match(named):
        out.append(named)
    try:
        parts = Path(cwd or os.getcwd()).resolve().parts
    except Exception:  # noqa: BLE001
        return out
    for i, part in enumerate(parts):
        if part != "worktrees":
            continue
        for leaf_part in parts[i + 1:i + 3]:
            if not leaf_part.startswith("emdash-"):
                continue
            leaf = leaf_part[len("emdash-"):]
            stem = leaf.rpartition("-")[0]
            for name in (stem, leaf):
                if name and _NAME.match(name) and name not in out:
                    out.append(name)
    return out


def _read_json(path: Path) -> dict:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    return doc if isinstance(doc, dict) else {}


def _from_caller_env() -> dict:
    """turn/session ids from the envelope `CANOPY_CALLER` names, or {}."""
    path = os.environ.get("CANOPY_CALLER", "").strip()
    if not path:
        return {}
    env = _read_json(Path(path))
    conv = env.get("conversation") if isinstance(env.get("conversation"), dict) else {}
    return {"turn_id": env.get("turn_id"), "session_id": (conv or {}).get("session_id")}


def _from_by_task(names: list) -> "tuple[str, dict]":
    """(task, record) for the first candidate with a by-task record, or ("", {})."""
    root = by_task_dir()
    for name in names:
        if not name or not _NAME.match(name):
            continue
        rec = _read_json(root / f"{name}.json")
        if rec:
            return name, rec
    return "", {}


def _from_pending(names: list, now: Optional[float] = None) -> dict:
    """{turn_id} from a fresh runner pointer for the first candidate task, or {}.
    Never consumes it: the UserPromptSubmit hook still claims it."""
    root = pending_dir()
    for name in names:
        if not name or not _NAME.match(name):
            continue
        rec = _read_json(root / f"{name}.json")
        try:
            age = (now if now is not None else time.time()) - float(rec.get("written_at") or 0)
        except (TypeError, ValueError):
            continue
        if rec and rec.get("task") == name and 0 <= age <= PENDING_FRESH_SECONDS:
            return {"turn_id": rec.get("turn_id")}
    return {}


def _clean(value, pattern=None) -> str:
    s = str(value or "").strip()
    if not s or not _HEADER_SAFE.match(s):
        return ""
    if pattern is not None and not pattern.match(s):
        return ""
    return s


def resolve_parent(cwd: Optional[str] = None) -> dict:
    """The originating turn/session/claude-session, as far as it is knowable.

    Keys: turn_id, session_id, claude_session_id — each "" when unknown.
    """
    env = os.environ
    turn = _clean(env.get("CANOPY_TURN_ID"), _UUID)
    session = _clean(env.get("CANOPY_SESSION_ID"), _UUID)
    claude = _clean(env.get("CLAUDE_CODE_SESSION_ID") or env.get("CLAUDE_SESSION_ID"), _UUID)

    if not (turn and session):
        caller = _from_caller_env()
        turn = turn or _clean(caller.get("turn_id"), _UUID)
        session = session or _clean(caller.get("session_id"), _UUID)

    if not (turn and session and claude):
        _, rec = _from_by_task(task_candidates(cwd))
        turn = turn or _clean(rec.get("turn_id"), _UUID)
        session = session or _clean(rec.get("session_id"), _UUID)
        claude = claude or _clean(rec.get("claude_session_id"), _UUID)

    if not turn:
        turn = _clean(_from_pending(task_candidates(cwd)).get("turn_id"), _UUID)
    return {"turn_id": turn, "session_id": session, "claude_session_id": claude}


def provenance_parent(cwd: Optional[str] = None) -> dict:
    """The optional `parent` payload object canopy-web accepts (`ParentIn`: `turn`,
    `session`, `claude_session`) — only known fields."""
    try:
        p = resolve_parent(cwd)
        return {k: p[src] for k, src in (("turn", "turn_id"), ("session", "session_id"),
                                         ("claude_session", "claude_session_id")) if p.get(src)}
    except Exception:  # noqa: BLE001
        return {}


#: The header an agent names the person it acts for with (canopy-web
#: apps/harness/turn_asker.py; access.md → "Acting on behalf of the person who asked").
ON_BEHALF_HEADER = "X-Canopy-On-Behalf-Of"


def turn_asker_email(cwd: Optional[str] = None) -> str:
    """The verified person who started the turn this session runs for, from its caller
    envelope — or "" (no turn, no envelope, canopy or an agent asked, or unverified)."""
    turn = resolve_parent(cwd).get("turn_id") or ""
    env = _read_json(caller_root() / f"{turn}.json") if turn else {}
    if not env:
        path = os.environ.get("CANOPY_CALLER", "").strip()
        env = _read_json(Path(path)) if path else {}
    who = env.get("who") if isinstance(env.get("who"), dict) else {}
    user = who.get("user") if isinstance(who.get("user"), dict) else {}
    if not env.get("verified") or who.get("kind") != "user" or not user.get("email"):
        return ""
    return str(user["email"])


def on_behalf_headers(who: str, *, cwd: Optional[str] = None) -> dict:
    """`{X-Canopy-On-Behalf-Of: email}` for an agent acting for `who` — an email, or
    "caller" for this turn's verified asker. {} for none. canopy-web checks the claim
    against the turn the request's login serves and refuses a wrong one (403)."""
    who = (who or "").strip()
    if not who:
        return {}
    if who == "caller":
        who = turn_asker_email(cwd)
        if not who:
            raise RuntimeError("--on-behalf-of caller: this session's turn has no verified person "
                               "asking (no caller envelope, or canopy or an agent started it)")
    return {ON_BEHALF_HEADER: who}


def provenance_headers(client: str = DEFAULT_CLIENT, *, cwd: Optional[str] = None) -> dict:
    """Headers identifying this client and, when knowable, its originating session.

    Always returns at least `X-Canopy-Client` and `User-Agent`; never raises. Adds
    `X-Canopy-Acts-As` when `CANOPY_ACTS_AS` puts this client in a lower mode.
    """
    headers: dict = {}
    try:
        headers[HEADER_CLIENT] = client_id(client)
        headers["User-Agent"] = user_agent(client)
    except Exception:  # noqa: BLE001
        headers = {HEADER_CLIENT: f"{client}/unknown", "User-Agent": f"{client}/unknown"}
    try:
        p = resolve_parent(cwd)
    except Exception:  # noqa: BLE001 — provenance is best-effort, the request is not
        return _with_login_fallback(_with_acts_as(headers))
    for key, header in (("turn_id", HEADER_TURN), ("session_id", HEADER_SESSION),
                        ("claude_session_id", HEADER_CLAUDE)):
        if p.get(key):
            headers[header] = p[key]
    return _with_login_fallback(_with_acts_as(headers))


def note_login_fallback(reason: str) -> None:
    """Remember why this process uses its agent's stored login ("" when it does not):
    every later request says so in `X-Canopy-Login-Fallback`."""
    global _login_fallback
    _login_fallback = (reason or "").strip().lower()


def login_fallback() -> str:
    """The reason this process acts with its agent's stored login, or "": its own
    (`note_login_fallback`), else the runner's (`CANOPY_LOGIN_FALLBACK`)."""
    reason = _login_fallback or os.environ.get(LOGIN_FALLBACK_ENV, "").strip().lower()
    return reason if _LOGIN_FALLBACK_CODE.match(reason) else ""


def _with_login_fallback(headers: dict) -> dict:
    """Sent on every request while the process acts with a stored login; canopy-web
    records it only on a use of an agent's stored login, so other tokens carry it harmlessly."""
    reason = login_fallback()
    if reason:
        headers[HEADER_LOGIN_FALLBACK] = reason
    return headers


def _with_acts_as(headers: dict) -> dict:
    """`CANOPY_ACTS_AS=editor|viewer` puts this client in a lower mode: every request
    carries `X-Canopy-Acts-As`, and canopy-web judges it at that role."""
    cap = os.environ.get("CANOPY_ACTS_AS", "").strip().lower()
    if cap in ("editor", "viewer"):
        headers[HEADER_ACTS_AS] = cap
    return headers


_SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")
_PROJECT_REF = re.compile(r"^(?:[A-Za-z0-9_.-]{1,100}[/:])?[A-Za-z0-9_.-]{1,64}$")


def _repo_from_remote(url: str) -> str:
    """`git@github.com:org/connect-labs.git` / `https://…/connect-labs` → `connect-labs`."""
    tail = (url or "").strip().rstrip("/").replace(":", "/").rsplit("/", 1)[-1]
    return tail[:-4] if tail.endswith(".git") else tail


def artifact_project_fields(cwd: Optional[str] = None) -> dict:
    """The project an uploaded ARTIFACT belongs to, as canopy-web upload fields.

    `project_slug` — the repo the work is in: `$CANOPY_PROJECT_SLUG`, else the name
    of the cwd's `origin` remote. Never the directory name: inside an emdash
    worktree that is `emdash-<task>-<suffix>`, which names nothing (the reason
    supply walkthroughs carried no project).
    `agent_project` — the agent's board project (`hal/P5`), only from
    `$CANOPY_AGENT_PROJECT`; when unset canopy-web infers it from the parent
    turn's board task or the DDD run doc, so most callers need not send it.

    Only known, well-formed values are returned; never raises.
    """
    out: dict = {}
    try:
        slug = os.environ.get("CANOPY_PROJECT_SLUG", "").strip()
        if not slug:
            import subprocess

            res = subprocess.run(
                ["git", "-C", str(cwd or os.getcwd()), "remote", "get-url", "origin"],
                capture_output=True, text=True, timeout=5,
            )
            slug = _repo_from_remote(res.stdout) if res.returncode == 0 else ""
        if slug and _SLUG.match(slug):
            out["project_slug"] = slug
        ref = os.environ.get("CANOPY_AGENT_PROJECT", "").strip()
        if ref and _PROJECT_REF.match(ref):
            out["agent_project"] = ref
    except Exception:  # noqa: BLE001 — a label must never fail an upload
        pass
    return out


def with_provenance(headers: Optional[dict], client: str = DEFAULT_CLIENT) -> dict:
    """`headers` plus provenance; the caller's own keys win (e.g. a custom UA)."""
    return {**provenance_headers(client), **(headers or {})}


# ── a bearer never follows a redirect off its origin ──────────────────────────────────────
#
# Every canopy-web call (and the uploaders beside it) sends `Authorization: Bearer <PAT>` through
# urllib. CPython's redirect handler copies every header except Content-Length/Type onto the
# redirected request, whatever host or scheme it points at, so a 30x to another host (a CDN, a
# misconfigured proxy, http://) would hand that host the token. Same-origin redirects still work;
# anything else loses its credentials. Installed as the process's default opener when this module
# is imported, which every bearer sender does, so plain `urllib.request.urlopen` (and the tests'
# monkeypatches of it) keep working.

import urllib.request as _urlreq  # noqa: E402
from urllib.parse import urlsplit as _urlsplit  # noqa: E402

_CREDENTIAL_HEADERS = ("Authorization", "Proxy-authorization", "Cookie")
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin(url: str) -> tuple:
    p = _urlsplit(url)
    scheme = (p.scheme or "").lower()
    try:
        port = p.port or _DEFAULT_PORTS.get(scheme)
    except ValueError:
        port = None
    return scheme, (p.hostname or "").lower(), port


class AuthSafeRedirectHandler(_urlreq.HTTPRedirectHandler):
    """Follow redirects, but drop credentials on any hop that leaves the request's origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and _origin(req.full_url) != _origin(new.full_url):
            for name in _CREDENTIAL_HEADERS:
                new.remove_header(name)
        return new


def install_auth_safe_redirects() -> None:
    """Make AuthSafeRedirectHandler the default opener, unless something installed its own."""
    if getattr(_urlreq, "_opener", None) is None:
        _urlreq.install_opener(_urlreq.build_opener(AuthSafeRedirectHandler))


install_auth_safe_redirects()
