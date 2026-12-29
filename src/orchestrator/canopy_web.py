"""Shared canopy-web transport + auth — the one place PAT/base-url resolution
and HTTP live. stdlib urllib only (the canopy plugin has no `requests` dep)."""
from __future__ import annotations

import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Optional

# Every request says what made it and which turn/session it came from (see
# provenance.py). Imported by name so tests can monkeypatch it here.
from orchestrator.provenance import artifact_project_fields, provenance_headers  # noqa: F401

DEFAULT_API = "https://canopy.dimagi.com"
TOKEN_FILE = Path.home() / ".claude" / "canopy" / "workbench-token"

Transport = Callable[[str, str, dict, Optional[bytes]], "tuple[int, str]"]


class CanopyError(RuntimeError):
    """A non-2xx response from canopy-web."""


def said(text: str) -> str:
    """What a refusal shows of canopy-web's answer: all of its own words, which say what to do next, but only the start of
    anything else (a proxy's page)."""
    return text[:3000 if text.lstrip().startswith("{") else 400]


class CanopyNetworkError(urllib.error.URLError):
    """No response from canopy-web at all: refused, reset or timed out. A URLError (so an
    OSError), which is what every existing caller already catches for "unreachable"."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message

    def __str__(self) -> str:
        return self.message


def resolve_base_url(base_url: Optional[str]) -> str:
    if base_url:
        return base_url.rstrip("/")
    from_env = os.environ.get("CANOPY_WEB_API_URL", "").strip()
    if from_env:
        return from_env.rstrip("/")
    return DEFAULT_API


# Product apps that canopy-web scopes to a workspace. A path like
# ``/api/walkthroughs/…`` is rewritten to ``/api/w/<ws>/walkthroughs/…`` when a
# workspace is active; unscoped apps (sessions, system, me, …) are
# left alone. Mirrors WS_SCOPED_API_PREFIXES on the canopy-web frontend.
#
# Deliberately NOT every app: a pinned path reaches exactly one workspace, so
# pinning e.g. /api/agents/<slug>/ to dimagi would 404 an agent that lives in
# connect. Lists canopy-web refuses unpinned are handled where
# the refusal arrives — see "Lists a multi-organisation identity must pin" below
# (`pinned_api_path`, `_read_within_home_tree`).
SCOPED_APPS = ("projects", "walkthroughs", "reviews", "shareouts", "ddd", "timeline")


def resolve_workspace(workspace: Optional[str]) -> Optional[str]:
    """The active canopy-web workspace slug, or None (→ flat routes → the org
    default). Precedence: explicit arg → env ``CANOPY_WEB_WORKSPACE`` → None.
    The DDD layer adds a per-repo config source on top of this (see
    ``scripts/ddd/auth.resolve_ddd_workspace``)."""
    if workspace:
        return workspace.strip() or None
    from_env = os.environ.get("CANOPY_WEB_WORKSPACE", "").strip()
    return from_env or None


def scoped_api_path(path: str, workspace: Optional[str] = None) -> str:
    """Rewrite a flat ``/api/<app>/…`` path to the tenant path
    ``/api/w/<ws>/<app>/…`` when a workspace is active and ``<app>`` is scoped.
    A no-op when there is no workspace, the path isn't under ``/api/``, or the
    app isn't workspace-scoped."""
    ws = resolve_workspace(workspace)
    if not ws or not path.startswith("/api/"):
        return path
    rest = path[len("/api"):]  # "/walkthroughs/…"
    app = rest.lstrip("/").split("/", 1)[0]
    if app not in SCOPED_APPS:
        return path
    return f"/api/w/{ws}{rest}"


def scoped_app_path(path: str, workspace: Optional[str] = None) -> str:
    """Rewrite a flat browser route (e.g. ``/ddd/<slug>/<run>``) to its tenant
    form ``/w/<ws>/ddd/<slug>/<run>`` when a workspace is active — so package /
    landing links a human clicks open in the right workspace. No-op when there
    is no workspace."""
    ws = resolve_workspace(workspace)
    if not ws or not path.startswith("/"):
        return path
    return f"/w/{ws}{path}"


# Artifact pages canopy-web serves ONLY under /w/<workspace>/: the flat forms are a
# plain 404, never redirected. A link the CLI prints or stores is always built by
# app_url / scope_link, never by gluing a flat path onto the base URL — a flat
# /review/<id> copied out of `narrative post` would reach an external reviewer as a 404.
# ddd-release before ddd: a regex alternation takes the first that fits.
ARTIFACT_ROUTES = ("walkthrough", "review", "share", "ddd-release", "ddd",
                   "storyboard", "narrative")

#: An absolute link whose path STARTS with a flat artifact route — the page, its
#: ``/content`` byte stream (scoped too) — or with the
#: pre-tenancy ``/w/<uuid>`` walkthrough form. canopy-web answers every one with
#: a 404. The ratchet in tests/test_scoped_artifact_urls.py runs every
#: link-printing path through this, and ``canopy email send`` refuses a body
#: that carries one (:func:`flat_canopy_links`).
FLAT_ARTIFACT_URL_RE = re.compile(
    r"https?://(?P<host>[^/\s\"'<>]+)(?:/canopy)?"
    r"/(?:(?:%s)/|w/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}(?![\w-]))"
    r"[^\s\"'<>)\]]*" % "|".join(ARTIFACT_ROUTES)
)

#: Hosts that serve canopy-web, for checks on free text (an email body) where a
#: third party's ``https://other.site/share/…`` is not ours to judge.
CANOPY_HOSTS = ("canopy.dimagi.com", "labs.connect.dimagi.com")


def flat_canopy_links(text: str, base_url: Optional[str] = None) -> list:
    """Every flat canopy-web artifact link in ``text`` — on a canopy host
    (:data:`CANOPY_HOSTS` plus the resolved base URL's), so a stranger's
    ``/share/`` link in a quoted thread is not flagged."""
    from urllib.parse import urlsplit

    hosts = set(CANOPY_HOSTS)
    hosts.add((urlsplit(resolve_base_url(base_url)).hostname or "").lower())
    out = []
    for m in FLAT_ARTIFACT_URL_RE.finditer(text or ""):
        host = m.group("host").split(":", 1)[0].lower()
        if host in hosts:
            out.append(m.group(0))
    return out

_ARTIFACT_PATH_RE = re.compile(
    # prefix: the deployment mount (/canopy on labs, CANOPY_PUBLIC_BASE_URL) —
    # nothing else, so a third-party URL with /review/ deeper in it is left alone.
    r"^(?P<prefix>(?:/canopy)?)(?:/w/(?P<ws>[^/?#]+))?/(?P<kind>%s)(?P<rest>/.*)?$"
    % "|".join(ARTIFACT_ROUTES)
)


def app_url(path: str, workspace: Optional[str], base_url: Optional[str] = None) -> str:
    """The absolute link a human opens for an artifact page:
    ``https://<host>/w/<workspace><path>``.

    ``workspace`` is the workspace the artifact was written into (a write's
    resolved target, or the slug the server echoed back). There is no flat
    fallback: with none, this raises :class:`WorkspaceRequiredError` rather than
    print a link that 404s."""
    ws = (workspace or "").strip()
    if not ws:
        raise WorkspaceRequiredError(
            f"cannot build a canopy-web link for {path!r} without its workspace — "
            "artifact pages exist only under /w/<workspace>/."
        )
    if not path.startswith("/"):
        path = "/" + path
    return f"{resolve_base_url(base_url)}/w/{ws}{path}"


def scope_link(url: str, workspace: Optional[str], base_url: Optional[str] = None) -> str:
    """Normalize an artifact link canopy-web returned (relative or absolute,
    flat or scoped) to its absolute ``/w/<workspace>/…`` form, keeping the
    query (``?t=``) and fragment.

    A link already under ``/w/<ws>/`` keeps the server's workspace. A relative
    link, or one minted on ``localhost`` (an MCP-in-process server),
    is rebased onto ``base_url``. A non-artifact URL (an external embed, a
    Drive link) is returned unchanged. A flat artifact link with no workspace
    to put it under raises :class:`WorkspaceRequiredError`."""
    raw = (url or "").strip()
    if not raw:
        return raw
    from urllib.parse import urlsplit

    parts = urlsplit(raw)
    if parts.scheme and parts.scheme not in ("http", "https"):
        return raw
    m = _ARTIFACT_PATH_RE.match(parts.path or "")
    if not m:
        return raw
    host = (parts.hostname or "").lower()
    if parts.netloc and host not in ("localhost", "127.0.0.1"):
        origin = f"{parts.scheme}://{parts.netloc}{m.group('prefix')}"
    else:
        origin = resolve_base_url(base_url)
    ws = m.group("ws") or (workspace or "").strip()
    path = f"/{m.group('kind')}{m.group('rest') or ''}"
    scoped = app_url(path, ws, origin)
    if parts.query:
        scoped += f"?{parts.query}"
    if parts.fragment:
        scoped += f"#{parts.fragment}"
    return scoped


# Plugins that carry a `.claude-plugin/plugin.json` but are NOT fleet agents. The
# canopy runtime (where every `python -m scripts.ddd.*` runs) sits inside the
# canopy plugin's own install dir, so without this every DDD call claimed to be
# "in the 'canopy' agent repo" and warned about a borrowed identity that is
# simply the operator's.
_NON_AGENT_SLUGS = frozenset({"canopy"})


def _agent_slug_for_cwd(start: Optional[Path] = None) -> str:
    """The agent slug of the repo we're standing in, or "" if this isn't one.

    An agent turn runs INSIDE the agent's repo, so the repo is the identity: walk
    up for `.claude-plugin/plugin.json` and take its `name`.
    """
    here = (start or Path.cwd()).resolve()
    for d in (here, *here.parents):
        manifest = d / ".claude-plugin" / "plugin.json"
        if not manifest.is_file():
            continue
        try:
            slug = (json.loads(manifest.read_text(encoding="utf-8")) or {}).get("name") or ""
        except (OSError, ValueError):
            return ""
        return "" if slug in _NON_AGENT_SLUGS else slug
    return ""


# One warning per process: a single command makes many calls, and warning on each
# would train people to scroll past it.
_WARNED_BORROWED_IDENTITY = False


def _reset_identity_warning() -> None:
    """Test seam — clear the once-per-process latch."""
    global _WARNED_BORROWED_IDENTITY
    _WARNED_BORROWED_IDENTITY = False


def _warn_borrowed_identity(slug: str) -> None:
    """Say out loud that an agent is about to act as the operator.

    This fallback is legitimate (a human working in an agent repo must not be
    blocked), so this warns rather than refuses. What it must not be is SILENT:
    ACE ran for a full day attributed to a human because `~/.ace/.env` was never
    materialized, and nothing anywhere said so.
    """
    global _WARNED_BORROWED_IDENTITY
    if _WARNED_BORROWED_IDENTITY:
        return
    _WARNED_BORROWED_IDENTITY = True
    print(
        f"[canopy] WARNING: this is agent '{slug}''s session, but ~/.{slug}/.env has no "
        f"CANOPY_WEB_PAT — falling back to the operator's workbench-token.\n"
        f"[canopy] Calls will be attributed to the OPERATOR, not to '{slug}', and "
        f"will see the operator's workspaces.\n"
        f"[canopy] If you are {slug}: materialize its env "
        f"(`canopy cred env --agent {slug}`, from its canopy vault) or set CANOPY_WEB_PAT.",
        file=sys.stderr,
    )


def _slug_env_pat(slug: str) -> str:
    """CANOPY_WEB_PAT out of agent ``slug``'s env file — this turn's
    ``$CANOPY_AGENT_ENV_FILE`` when it is that agent's, else ``~/.<slug>/.env`` — or ""."""
    return _slug_env_value(slug, "CANOPY_WEB_PAT")


def _agent_env_pat(start: Optional[Path] = None) -> str:
    """This agent's OWN PAT from `~/.<slug>/.env`, or "" if there isn't one.

    An agent turn runs INSIDE the agent's repo, so the repo is the identity: walk
    up from cwd for `.claude-plugin/plugin.json`, take its `name` as the slug, and
    read CANOPY_WEB_PAT out of that agent's provisioned env file.

    Without this, per-agent PATs only work where a runner happens to inject the
    env. The cloud runner does; the laptop runner drives emdash's UI over CDP and
    never builds an env at all — so on a laptop every agent silently fell through
    to the operator's own workbench-token and acted as the HUMAN, with nothing
    failing to reveal it. Resolving from the repo makes identity follow the agent
    on every host instead of depending on how it happened to be launched.
    """
    return _slug_env_pat(_agent_slug_for_cwd(start))


# Env vars that name the agent whose session this is. `CANOPY_AGENT` is set by
# every agent repo's settings.json and by the cloud runner for every agent turn;
# `CANOPY_AGENT_SLUG` is the harness's name for the same thing (run_store, shareout).
_AGENT_ENV_VARS = ("CANOPY_AGENT", "CANOPY_AGENT_SLUG")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$", re.I)


def _dispatched_agent_slug() -> str:
    """The agent a canopy-web turn was dispatched AT, or "" when this isn't one.

    canopy writes a caller envelope for every turn it delivers; its `agent` names
    the agent the turn belongs to (null for a turn aimed at a repo). Found the same
    way provenance finds the parent turn — `CANOPY_CALLER`, else the turn id (env, or
    the laptop's by-task record) → `<caller_root>/<turn_id>.json` — so a dispatched
    turn whose cwd is not the agent's repo is still recognised as the agent's.
    """
    from orchestrator import provenance  # local: provenance is only needed here

    paths = []
    caller = os.environ.get("CANOPY_CALLER", "").strip()
    if caller:
        paths.append(Path(caller))
    try:
        turn = provenance.resolve_parent().get("turn_id") or ""
    except Exception:  # noqa: BLE001 — identity lookup must never crash a call
        turn = ""
    if turn:
        paths.append(provenance.caller_root() / f"{turn}.json")
    for path in paths:
        try:
            env = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        slug = env.get("agent") if isinstance(env, dict) else None
        if isinstance(slug, str) and _SLUG_RE.match(slug.strip()):
            slug = slug.strip()
            return "" if slug in _NON_AGENT_SLUGS else slug
    return ""


def agent_context_slug(start: Optional[Path] = None) -> str:
    """The agent this process is working FOR, or "" when it is a human's own.

    Three signals, strongest first: `$CANOPY_AGENT` / `$CANOPY_AGENT_SLUG` (set by
    every agent repo's settings.json and the cloud runner), the turn canopy-web
    dispatched (its caller envelope's `agent`), then the cwd's agent repo.

    The env wins over the cwd walk-up because the cwd lies in exactly the case that
    matters: every `python -m scripts.ddd.*` runs with cwd = the canopy runtime
    (inside the canopy plugin, a non-agent), so an ACE session posting a narrative
    looked like nobody's — and fell through to the operator's token.
    """
    for var in _AGENT_ENV_VARS:
        slug = os.environ.get(var, "").strip()
        if slug and slug not in _NON_AGENT_SLUGS and _SLUG_RE.match(slug):
            return slug
    return _dispatched_agent_slug() or _agent_slug_for_cwd(start)


class AgentIdentityError(RuntimeError):
    """An agent's session has no PAT of its own, and strict mode refused to borrow
    the operator's workbench-token."""


# The one deliberate way for a HUMAN working inside an agent's repo to act as
# themselves through the fallback. Never set by a runner; DDD writes ignore it.
ALLOW_OPERATOR_ENV = "CANOPY_ALLOW_OPERATOR_IDENTITY"


def _operator_token() -> str:
    """The operator's workbench-token, or "" — read only to compare or fall back."""
    try:
        return TOKEN_FILE.read_text(encoding="utf-8").strip() if TOKEN_FILE.exists() else ""
    except OSError:
        return ""


def _agent_identity_error(slug: str, why: str) -> "AgentIdentityError":
    return AgentIdentityError(
        f"this is agent '{slug}'s session, but {why}. Refusing to act as the operator "
        f"(workbench-token {TOKEN_FILE}): canopy-web would attribute every call to the "
        f"human with the human's rights, and a write would land in the human's "
        f"workspaces. Set CANOPY_WEB_PAT to {slug}'s own PAT, or "
        f"materialize its env from its canopy vault (`canopy cred env --agent {slug}`). A human "
        f"deliberately working as themselves in this repo: {ALLOW_OPERATOR_ENV}=1."
    )


def scoped_root() -> Path:
    """Where a runner leaves a scoped session's caller token (canopy-web access.md →
    "A colleague's FULL turn reads as the colleague"; "Projects run as the person
    who asked"). Read the same way `scripts/canopy-web-mcp-headers.js` reads it."""
    return Path.home() / ".canopy" / "scoped"


_SCOPED_TURN_RE = re.compile(r"^[0-9a-fA-F-]{8,64}$")
_SCOPED_TASK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,200}$")


class ScopedSessionError(RuntimeError):
    """A scoped session whose caller token cannot be read. Never answered with a PAT."""


def _read_scoped(path: Path) -> str:
    try:
        tok = path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return tok if tok.startswith("cct_") else ""


def scoped_caller_token(cwd: Optional[Path] = None) -> tuple[bool, str]:
    """``(scoped, token)`` for this session's conversation caller token.

    Cloud: ``$CANOPY_SCOPED_TURN`` names the turn, and the variable alone makes the
    session scoped — a missing file is ``(True, "")``, never a reason to use a PAT.
    Laptop: ``~/.canopy/scoped/task/<emdash task>.token``, the task read off the
    session's ``~/emdash/worktrees/…`` path. Mirrors ``scopedSession()`` in
    ``canopy-web-mcp-headers.js`` so the CLI and the MCP agree on who a session is."""
    turn = os.environ.get("CANOPY_SCOPED_TURN", "").strip()
    if turn:
        if not _SCOPED_TURN_RE.match(turn):
            return True, ""
        return True, _read_scoped(scoped_root() / "turn" / f"{turn}.token")
    worktrees = Path.home() / "emdash" / "worktrees"
    here = Path(cwd) if cwd is not None else Path.cwd()
    try:
        parts = here.relative_to(worktrees).parts
    except ValueError:
        return False, ""
    for part in parts:
        names = [part, part[len("emdash-"):] if part.startswith("emdash-") else ""]
        for name in names:
            for cand in (name, re.sub(r"-[0-9a-z]+$", "", name)):
                if cand and _SCOPED_TASK_RE.match(cand):
                    tok = _read_scoped(scoped_root() / "task" / f"{cand}.token")
                    if tok:
                        return True, tok
    return False, ""


def _local_turn_token(slug: str) -> str:
    """In a person's local turn, their own token: their PAT, else their linked private
    runner's token. "" outside a local turn. A license holder's box may still hold the
    agent's login in ``~/.<slug>/.env`` and acting as the agent is exactly what a local turn replaces —
    so it is never used here."""
    from orchestrator import private_runner_session

    if not private_runner_session.in_local_turn():
        return ""
    import click

    from orchestrator import local_cli

    try:
        return local_cli.person_token(slug)
    except click.ClickException as e:
        runner_tok = private_runner_session.token()
        if runner_tok:
            return runner_tok
        raise RuntimeError(f"this is a local turn, which acts as you, but {e.message}") from None


def _signed_for(slug: str, stored: str) -> str:
    """Agent ``slug``'s stored login traded for one this machine signed for, or ""
    (`orchestrator.machine_login`)."""
    from orchestrator import machine_login, provenance

    token = machine_login.resolve(slug, stored)
    if token:
        provenance.note_login_fallback("")
        _SIGNED_FOR[token] = slug
    return token


#: Logins this process got from `_signed_for`, by agent: a 401 on one drops its cache.
_SIGNED_FOR: "dict[str, str]" = {}


def _note_stored_login_fallback(slug: str) -> None:
    """Why this process acts with agent ``slug``'s stored login (`provenance.login_fallback`)."""
    from orchestrator import provenance

    reason = ""
    if slug:
        from orchestrator import turn_agent_token

        reason = turn_agent_token.miss_code(slug)
    provenance.note_login_fallback(reason or "no-turn")


def resolve_token(token: Optional[str], *, agent_strict: bool = False) -> str:
    """The canopy-web PAT this process acts with.

    A session with no agent identity that a runner SCOPED to its asker (a project
    turn or project chat) acts with that conversation's caller
    token, ahead of every PAT, and never falls back to one
    (:func:`scoped_caller_token`). An agent's own session keeps acting as the agent.

    A person's LOCAL turn (``CANOPY_LOCAL_TURN=1``) acts as that person
    (:func:`_local_turn_token`), never as the agent, whatever agent login the box holds.

    Precedence otherwise: explicit arg → env ``CANOPY_WEB_PAT`` (a cloud runner's turn login) →
    in a runner turn, the login canopy-web issues for that turn
    (:mod:`orchestrator.turn_agent_token`) → the agent's own stored PAT
    (``~/.<slug>/.env``, slug from :func:`agent_context_slug`), traded for a login this
    machine signed for when it can (:mod:`orchestrator.machine_login`) → the operator's
    ``TOKEN_FILE``.

    In an agent's session (:func:`agent_context_slug` is non-empty) that last tier
    is never used, and neither is a ``CANOPY_WEB_PAT`` that is just the operator's
    token copied into the env: the agent acts as itself or raises
    :class:`AgentIdentityError` (a board drain or dispatch must not act as
    the machine's owner). ``CANOPY_ALLOW_OPERATOR_IDENTITY=1`` lets a human working
    in an agent repo opt back into the warned fallback; ``agent_strict=True`` (DDD
    and walkthrough-share writes, which publish under a name) ignores even that.
    """
    if token:
        return token
    slug = agent_context_slug()
    local = _local_turn_token(slug)
    if local:
        return local
    if not slug:
        scoped, caller = scoped_caller_token()
        if scoped:
            if not caller:
                raise ScopedSessionError(
                    "this session is scoped to the person who asked, but its caller token "
                    f"is missing under {scoped_root()}. Refusing to fall back to a PAT, which "
                    "would act as this box's owner instead.")
            return caller
    allow_operator = bool(slug) and not agent_strict and \
        os.environ.get(ALLOW_OPERATOR_ENV, "").strip() == "1"
    # Explicit env wins: it is how a runner pins the identity for a turn.
    from_env = os.environ.get("CANOPY_WEB_PAT", "").strip()
    if from_env:
        if slug and not allow_operator and from_env == _operator_token():
            raise _agent_identity_error(
                slug, "CANOPY_WEB_PAT holds the operator's workbench-token, not its own PAT")
        # The env may hold the turn's own login, or just the stored one (a script that loaded
        # ~/.<slug>/.env, or a runner that says it fell back): only that is signed for.
        if slug and (from_env == _slug_env_pat(slug) or os.environ.get("CANOPY_LOGIN_FALLBACK", "").strip()):
            return _signed_for(slug, from_env) or from_env
        return from_env
    # Then, in a runner turn, the login canopy-web issued for THAT turn, asked with
    # this box's runner token — preferred over the agent's stored, never-expiring
    # canopy-pat below, which stays the fallback (turn_agent_token, phase 1).
    if slug:
        from orchestrator import turn_agent_token

        turn_tok = turn_agent_token.resolve(slug)
        if turn_tok:
            from orchestrator import provenance

            provenance.note_login_fallback("")
            return turn_tok
    # Then the agent's own PAT, so an agent acts as ITSELF rather than as whoever
    # owns TOKEN_FILE. This must come BEFORE the global file — that file exists on
    # every operator laptop, so checking it first is exactly what masked the bug.
    agent_pat = _slug_env_pat(slug) or _agent_env_pat()
    if agent_pat:
        signed = _signed_for(slug, agent_pat)
        if signed:
            return signed
        # The agent's STORED login, not its turn's or session's own: canopy-web records
        # every use of it, and each request says why in `X-Canopy-Login-Fallback`.
        _note_stored_login_fallback(slug)
        return agent_pat
    if slug and not allow_operator:
        from orchestrator import turn_agent_token

        why = turn_agent_token.refusal(slug)
        if why:
            # canopy-web refused THIS turn the agent's login on purpose (a confined or
            # direct turn): it is meant to run without it, so a PAT is not the fix.
            raise AgentIdentityError(
                f"this is agent '{slug}'s session, but canopy-web gives this turn no "
                f"canopy login of {slug}'s: {why}. That is by design — do not set "
                f"CANOPY_WEB_PAT or borrow another login. Do only what this turn's "
                f"profile allows without writing to canopy-web as {slug}, and say in "
                f"the reply what needs a full turn.")
        reason, refused = turn_agent_token.miss(slug)
        if refused:
            # This turn should act with its own login; a stored PAT would only hide that.
            raise AgentIdentityError(
                f"this is agent '{slug}'s session, but {reason}. Refusing to act as the "
                f"operator instead. A missing key is not the cause, so do not add, change or "
                f"delete one in the vault: a finished turn gets this answer, and if this one "
                f"is still running, report the turn id and status as a canopy-web fault.")
        raise _agent_identity_error(
            slug, f"no PAT of its own resolved (CANOPY_WEB_PAT is unset and "
                  f"~/.{slug}/.env has no CANOPY_WEB_PAT)"
                  + (f", and it has no login for this turn: {reason}" if reason else ""))
    stored = _operator_token()
    if stored:
        # Only reached in an agent's session through the explicit opt-in. Still
        # an identity swap, so it must not happen quietly.
        if slug:
            _warn_borrowed_identity(slug)
        return stored
    raise RuntimeError(
        f"no canopy-web PAT — run /canopy:canopy-web-pat-mint to mint one, "
        f"or set CANOPY_WEB_PAT. Expected token at {TOKEN_FILE}."
    )


# --- Say who a write acts as -------------------------------------------------
#
# Nothing on the write path says WHOSE identity it carries, so a board drain could
# run as the owner unnoticed. Before the
# first write with a resolved token, read `/api/me/` back and print it — once per
# (server, token) per process, on stderr so stdout stays machine-readable.

ME_PATH = "/api/me/"
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_ANNOUNCED: dict = {}


def _reset_identity_announcements() -> None:
    """Test seam — forget which identities this process has announced."""
    _ANNOUNCED.clear()


def announce_identity(base: str, tok: str, transport: "Transport") -> str:
    """Print (once) the identity ``tok`` acts as on ``base``; return its email, or ""
    if the read failed. A failed read warns and never blocks the write."""
    key = (base, tok)
    if key in _ANNOUNCED:
        return _ANNOUNCED[key]
    slug = agent_context_slug()
    who = name = ""
    try:
        status, text = transport("GET", base + ME_PATH,
                                 {**provenance_headers(), "Authorization": f"Bearer {tok}"}, None)
        me = json.loads(text) if 200 <= status < 300 and text.strip() else {}
        if isinstance(me, dict):
            who = str(me.get("email") or me.get("username") or "").strip()
            name = str(me.get("name") or "").strip()
    except Exception:  # noqa: BLE001 — never fail the write over the read-back
        who = name = ""
    _ANNOUNCED[key] = who
    ctx = f" for agent '{slug}'" if slug else ""
    if who:
        label = f"{who} ({name})" if name and name != who else who
        print(f"[canopy] writing as {label}{ctx} — per {ME_PATH}", file=sys.stderr)
    else:
        print(f"[canopy] WARNING: could not read {ME_PATH} — writing{ctx} with an "
              f"identity canopy did not confirm", file=sys.stderr)
    return who


# The real implementation, kept addressable so a test can restore it after the
# suite-wide fixture swaps `announce_identity` out.
_announce_identity_impl = announce_identity


# Every request is bounded: an unanswered socket otherwise hangs the CLI, the hook or the turn
# that called it forever. 60 s plus a second per 100 KB of body, so a big upload still fits.
# CANOPY_WEB_TIMEOUT (seconds) overrides the base.
DEFAULT_TIMEOUT = 60.0
_IDEMPOTENT = frozenset({"GET", "HEAD", "OPTIONS"})
_NETWORK_ERRORS = (urllib.error.URLError, http.client.HTTPException, OSError)


def request_timeout(body: Optional[bytes]) -> float:
    try:
        base = float(os.environ.get("CANOPY_WEB_TIMEOUT", "") or DEFAULT_TIMEOUT)
    except ValueError:
        base = DEFAULT_TIMEOUT
    return base + len(body or b"") / 100_000


def urllib_transport(method: str, url: str, headers: dict, body: Optional[bytes]) -> "tuple[int, str]":
    """Send one request. Returns (status, text) for any HTTP answer; raises
    CanopyNetworkError (a URLError) when there is none — refused, reset, timed out. A read
    is retried once, since repeating it is harmless; a write never is."""
    attempts = 2 if method.upper() in _IDEMPOTENT else 1
    for attempt in range(attempts):
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=request_timeout(body)) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")
        except _NETWORK_ERRORS as e:
            if attempt + 1 < attempts:
                time.sleep(1)
                continue
            raise CanopyNetworkError(f"{method} {url} -> no answer: {type(e).__name__}: {e}") from e
    raise AssertionError("unreachable")


def timed_transport(seconds: float) -> Transport:
    """A transport with a fixed timeout and no retry, for a best-effort call (an analytics
    fact, a state backup) that must never hold up the work it rides along with. Same
    contract as :func:`urllib_transport`: (status, text) for any HTTP answer,
    CanopyNetworkError when there is none."""
    def send(method: str, url: str, headers: dict, body: Optional[bytes]) -> "tuple[int, str]":
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=seconds) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")
        except _NETWORK_ERRORS as e:
            raise CanopyNetworkError(f"{method} {url} -> no answer: {type(e).__name__}: {e}") from e
    return send


def call(method: str, path: str, body=None, *,
         base_url: Optional[str] = None, token: Optional[str] = None,
         workspace: Optional[str] = None,
         transport: Optional[Transport] = None,
         headers: Optional[dict] = None) -> dict:
    base = resolve_base_url(base_url)
    transport = transport or urllib_transport
    try:
        tok = resolve_token(token)
    except RuntimeError:
        # No PAT at all — on a runner, a credential read goes out as the box.
        tok = _runner_token_for(method, path, base, transport)
        if not tok:
            raise
    path = scoped_api_path(path, workspace)  # → /api/w/<ws>/… when a workspace is active
    # A token the caller handed in is its own statement of identity; one canopy
    # RESOLVED is what goes unexamined, so that is the one a write reads back.
    if not token and method.upper() in _WRITE_METHODS:
        announce_identity(base, tok, transport)
    # Provenance first, so a caller's own header (or the bearer) always wins.
    headers = {**provenance_headers(), **(headers or {}), "Authorization": f"Bearer {tok}",
               "Content-Type": "application/json"}
    data = json.dumps(body).encode("utf-8") if body is not None else None

    def send(p: str) -> "tuple[int, str]":
        return transport(method, base + p, headers, data)

    status, text = send(path)
    if status == 401 and tok in _SIGNED_FOR:
        from orchestrator import machine_login

        machine_login.forget(_SIGNED_FOR[tok])  # the next call signs for a new one
    if status == 401 and not token:
        fresh = _login_in_place_of(tok)
        if fresh:
            tok = fresh
            headers = {**headers, "Authorization": f"Bearer {tok}"}
            status, text = send(path)
    if status in (401, 403) and not _proof_problem(text):
        # Refused as whoever the token is (a revoked PAT, or an agent's own PAT, which
        # /credentials/resolve never serves): a runner retries a credential read as
        # itself, with a fresh proof — the first was single-use.
        rtok = _runner_token_for(method, path, base, transport)
        if rtok and rtok != tok:
            headers = _with_fresh_proof({**headers, "Authorization": f"Bearer {rtok}"},
                                        method, base + path)
            status, text = send(path)
            if status == 401:
                from orchestrator import runner_session

                runner_session.forget()
    if is_workspace_required(status, text) and not path.startswith(PINNED_PREFIX):
        return _read_within_home_tree(method, path, text, send, base=base, token=tok,
                                      workspace=workspace, transport=transport,
                                      parse=lambda t: json.loads(t) if t.strip() else {})
    if not (200 <= status < 300):
        raise CanopyError(f"{method} {path} -> {status}: {said(text)}")
    return json.loads(text) if text.strip() else {}


def _login_in_place_of(refused: str) -> str:
    """After a 401: another login, when `refused` was the one kept for this turn or session
    (`turn_agent_token`), else "". A 401 is refused before anything runs, so the call may be
    repeated, a write too."""
    from orchestrator import turn_agent_token

    if not turn_agent_token.forget(refused):
        return ""
    try:
        fresh = resolve_token(None)
    except RuntimeError:
        return ""
    return fresh if fresh != refused else ""


def call_with_caller_token(method: str, path: str, body=None, *, token: str,
                           base_url: Optional[str] = None,
                           transport: Optional[Transport] = None) -> dict:
    """One request with a confined turn's ``cct_`` caller token, and nothing else.

    For the few REST routes canopy-web lets a confined turn's token reach (its own email
    thread: ``agent_email._own_thread_caller_token``). Unlike :func:`call` it resolves no
    token, never retries as the runner or another login, and pins no workspace: a refusal
    is the answer, raised as `CanopyError` like any other non-2xx."""
    if not str(token or "").startswith("cct_"):
        raise ValueError("call_with_caller_token takes a cct_ caller token")
    base = resolve_base_url(base_url)
    transport = transport or urllib_transport
    headers = {**provenance_headers(), "Authorization": f"Bearer {token}",
               "Content-Type": "application/json"}
    data = json.dumps(body).encode("utf-8") if body is not None else None
    status, text = transport(method, base + path, headers, data)
    if not (200 <= status < 300):
        raise CanopyError(f"{method} {path} -> {status}: {said(text)}")
    return json.loads(text) if text.strip() else {}


# A refusal ABOUT the device proof (none, or not approved; no ZK wrap for this box)
# is the same whoever's token asks — retrying as the runner would only hide it.
_PROOF_REFUSALS = ("device_proof_required", "zk_wrap_missing")
_PROOF_HEADERS = ("DPoP", "X-Canopy-Aws-Proof")


def _proof_problem(text: str) -> bool:
    return any(k in (text or "") for k in _PROOF_REFUSALS)


def _runner_token_for(method: str, path: str, base: str, transport) -> str:
    """This machine's runner token, for a credential read a runner may make; else ""."""
    from orchestrator import runner_session

    if not runner_session.is_credential_read(method, path):
        return ""
    return runner_session.token(base, transport=transport)


def _with_fresh_proof(headers: dict, method: str, url: str) -> dict:
    """``headers`` with any device proof replaced by a new one (proofs are single-use)."""
    if not any(h in headers for h in _PROOF_HEADERS):
        return headers
    from orchestrator import device_key

    kept = {k: v for k, v in headers.items() if k not in _PROOF_HEADERS}
    return {**kept, **device_key.proof_headers(method, url)}


def call_text(method: str, path: str, *,
              base_url: Optional[str] = None, token: Optional[str] = None,
              workspace: Optional[str] = None,
              transport: Optional[Transport] = None) -> str:
    """`call`, for a route whose body is NOT JSON (e.g. a turn's raw JSONL
    transcript at ``/api/harness/turns/<id>/transcript``). Same auth, base-url and
    error contract — a non-2xx raises `CanopyError` — but the body comes back as
    text, undecoded."""
    base = resolve_base_url(base_url)
    tok = resolve_token(token)
    path = scoped_api_path(path, workspace)
    transport = transport or urllib_transport
    headers = {**provenance_headers(), "Authorization": f"Bearer {tok}"}

    def send(p: str) -> "tuple[int, str]":
        return transport(method, base + p, headers, None)

    status, text = send(path)
    if is_workspace_required(status, text) and not path.startswith(PINNED_PREFIX):
        # Text has no shape to merge: read it in the home workspace alone.
        return _read_within_home_tree(method, path, text, send, base=base, token=tok,
                                      workspace=workspace, transport=transport,
                                      parse=None)
    if not (200 <= status < 300):
        raise CanopyError(f"{method} {path} -> {status}: {said(text)}")
    return text


# --- Writes that must land in a NAMED workspace -------------------------------
#
# A write with no workspace goes to the flat route, and canopy-web files it in the
# caller's default workspace — for a human in dimagi + connect that is `dimagi`,
# whatever the content is about: a narrative belonging to Connect could land in
# dimagi, as the operator, with nothing saying so. These helpers make a write name
# its tenant up front and confirm afterwards where it actually landed.

class WorkspaceRequiredError(RuntimeError):
    """A canopy-web write refused because the caller named no workspace."""


class WorkspaceMismatchError(RuntimeError):
    """A write succeeded but the object is not readable in the workspace it was
    meant for — it landed somewhere else."""


def require_write_workspace(workspace: Optional[str], *,
                            how_to_set: str = "set CANOPY_WEB_WORKSPACE=<slug>") -> str:
    """The workspace a write goes INTO — always one the caller named.

    ``workspace`` is the caller's already-resolved choice (arg/env/config). Empty
    raises :class:`WorkspaceRequiredError`: a flat route lets the server pick its
    default, and guessing from memberships is the same guess one step removed.
    """
    ws = (workspace or "").strip()
    if ws:
        return ws
    raise WorkspaceRequiredError(
        f"no canopy-web workspace named for this write. Refusing to let the server "
        f"pick its default (that is how a Connect narrative landed in dimagi) "
        f"— {how_to_set}."
    )


def confirm_landed(app: str, obj_id: str, workspace: str, *, query: Optional[dict] = None,
                   base_url: Optional[str] = None, token: Optional[str] = None,
                   transport: Optional[Transport] = None) -> dict:
    """Read a just-written object back through the TENANT-PINNED list
    (``/api/w/<ws>/<app>/``) and return its row.

    The pinned list holds only that workspace's rows, so finding the id there is
    proof of where it landed (a by-id GET is not: a link-visibility object reads
    from any tenant). Prints the workspace it landed in. Raises
    :class:`WorkspaceMismatchError` when the id is absent; a failed READ (network,
    5xx) only warns — the write already happened and a flaky read must not hide it.
    """
    import urllib.parse

    path = f"/api/w/{workspace}/{app}/"
    if query:
        path += "?" + urllib.parse.urlencode(query)
    try:
        rows = call("GET", path, base_url=base_url, token=token, transport=transport) or []
    except (CanopyError, OSError, ValueError) as exc:
        print(f"[canopy] WARNING: wrote {app} {obj_id} but could not read it back from "
              f"workspace '{workspace}' to confirm where it landed: {exc}", file=sys.stderr)
        return {}
    if isinstance(rows, dict):
        rows = rows.get("items") or rows.get("results") or []
    for row in rows:
        if isinstance(row, dict) and str(row.get("id")) == str(obj_id):
            who = f", owner {row['owner_email']}" if row.get("owner_email") else ""
            print(f"[canopy] landed in workspace '{workspace}' ({app} {obj_id}{who})",
                  file=sys.stderr)
            return row
    raise WorkspaceMismatchError(
        f"wrote {app} {obj_id} but it is NOT in workspace '{workspace}' — it landed in "
        f"another workspace. Check which identity wrote it (CANOPY_WEB_PAT) and move or "
        f"delete it."
    )


# --- Lists a multi-organisation identity must pin -----------
#
# canopy-web refuses an UNPINNED list or search (422, problem type
# `…/workspace-required`) when the caller's workspaces sit in more than one tenant
# tree — e.g. ada@ in dimagi + connect (one tree) AND the family root `marshellis`.
# A by-id read is never refused, and a pinned list (`/api/w/<ws>/…`) holds exactly
# that ONE workspace. So pinning every call to one slug would both 404 every
# object living in a sibling workspace (Ada, home `dimagi`, reading `echo` in
# `connect`) and drop the siblings from every list.
#
# The client therefore keeps sending flat, and only when the server says a pin is
# required does it read within the HOME workspace's tree — exactly what the flat
# list returned, minus the other organisation. A pinned read covers the caller's
# workspaces below the pin, and the server says so (`pinned_read_covers_descendants` on `GET /api/workspaces/`): then it is ONE
# GET pinned to the tree's root. Against a server that does not say so, the same
# GET pinned to each of the caller's workspaces in the tree, merged. No home named
# → a clear error naming how to set one, never a guess.

PINNED_PREFIX = "/api/w/"
WORKSPACE_REQUIRED_TYPE = "workspace-required"
WORKSPACES_PATH = "/api/workspaces/"

#: Flat-only routes: identity, the workspace switcher/admin, invites (accepted
#: before membership), auth/contact/public surfaces, tokens and the runner plane.
#: canopy-web never refuses these unpinned, and a pin means nothing to them (or
#: 404s an invitee), so :func:`pinned_api_path` leaves them flat.
FLAT_ONLY_PREFIXES = (
    "/api/me/", "/api/workspaces/", "/api/invites/", "/api/auth/", "/api/contact/",
    "/api/a2a/", "/api/oauth/", "/api/embed/", "/api/inbound/", "/api/public/",
    "/api/tokens/", "/api/system/", "/api/harness/runners/",
)


class ReadWorkspaceRequiredError(CanopyError, WorkspaceRequiredError):
    """canopy-web refused an unpinned list (the caller's workspaces span more than
    one organisation) and no home workspace is configured to read it within.

    A :class:`CanopyError`, so a caller that degrades on a failed read keeps doing
    so — but its message says exactly what to set."""


def is_workspace_required(status: int, text: str) -> bool:
    """True for canopy-web's 422 `workspace-required` problem."""
    if status != 422 or not text:
        return False
    try:
        body = json.loads(text)
    except ValueError:
        return WORKSPACE_REQUIRED_TYPE in text
    kind = str(body.get("type") or "") if isinstance(body, dict) else ""
    return kind.rstrip("/").endswith(WORKSPACE_REQUIRED_TYPE)


def pinned_api_path(path: str, workspace: str) -> str:
    """``/api/<rest>`` → ``/api/w/<workspace>/<rest>`` for ANY tenant route.

    canopy-web's tenancy middleware strips ``/w/<ws>`` from every ``/api/`` path,
    so any app can be pinned; :data:`FLAT_ONLY_PREFIXES` (and an already-pinned
    path, or one outside ``/api/``) are returned unchanged. Unlike
    :func:`scoped_api_path` this always pins — use it where a pin is REQUIRED."""
    ws = (workspace or "").strip()
    if not ws or not path.startswith("/api/") or path.startswith(PINNED_PREFIX):
        return path
    bare = path.split("?", 1)[0]
    if any((bare + "/").startswith(p) or bare == p.rstrip("/") for p in FLAT_ONLY_PREFIXES):
        return path
    return f"/api/w/{ws}{path[len('/api'):]}"


def _slug_env_value(slug: str, key: str) -> str:
    """``key`` out of agent ``slug``'s env file, or "": ``$CANOPY_AGENT_ENV_FILE`` (a
    runner's per-turn file, when this is that agent's turn) first, else the provisioned
    ``~/.<slug>/.env`` (`orchestrator.agent_env_file`)."""
    if not slug or slug in _NON_AGENT_SLUGS or not _SLUG_RE.match(slug):
        return ""
    from orchestrator.agent_env_file import read_env_value
    return read_env_value(slug, key)


def resolve_home_workspace(workspace: Optional[str] = None) -> Optional[str]:
    """The workspace whose ORGANISATION (tenant tree) a refused list is read in.

    Precedence: explicit arg → env ``CANOPY_WEB_WORKSPACE`` → the agent's own
    ``~/.<slug>/.env`` ``CANOPY_WEB_WORKSPACE`` (the same file its PAT comes
    from, so an agent's identity and its organisation travel together) → None.
    When this is None in an agent's session, :func:`_read_within_home_tree` falls
    back to the workspace the agent's record lives in."""
    ws = resolve_workspace(workspace)
    if ws:
        return ws
    return _slug_env_value(agent_context_slug(), "CANOPY_WEB_WORKSPACE") or None


def _agent_record_workspace(*, base: str, token: str, transport: "Transport") -> Optional[str]:
    """In an agent's session with no workspace configured, the workspace its
    canopy-web agent record lives in — a by-slug read, which is never refused.
    The record is the one thing that knows where the agent lives (it moves when
    the agent does), so an agent needs no extra provisioning to read its own
    organisation's lists. "" / None outside an agent session or on any failure."""
    slug = agent_context_slug()
    if not slug:
        return None
    try:
        status, text = transport("GET", f"{base}/api/agents/{slug}/",
                                 {**provenance_headers(), "Authorization": f"Bearer {token}"}, None)
        rec = json.loads(text) if 200 <= status < 300 and text.strip() else {}
    except Exception:  # noqa: BLE001 — fall through to the clear error
        return None
    ws = rec.get("workspace") if isinstance(rec, dict) else None
    return (str(ws).strip() or None) if ws else None


_TREES: dict = {}


def _reset_tree_cache() -> None:
    """Test seam — forget the per-process home-tree lookups."""
    _TREES.clear()


def _home_tree_info(home: str, *, base: str, token: str, transport: "Transport") -> dict:
    """``{"tree": [...], "pins": [...], "subtree": bool}`` for ``home``'s tenant tree.

    ``tree``: the caller's workspaces in that tree, ``home`` first. ``subtree``:
    the server advertises that a pinned read covers the workspaces below the pin
    (``pinned_read_covers_descendants`` on every row). ``pins``:
    the fewest of ``tree`` whose pinned reads cover all of it — the tree's ROOT
    alone when the caller is in it, else each workspace with no ancestor among
    the caller's. Read from ``GET /api/workspaces/`` (never refused): a row's
    ``root`` when the server sends it, else its ``parent`` chain. Cached per
    (server, token, home). Raises :class:`ReadWorkspaceRequiredError` when the
    caller is not in ``home``."""
    key = (base, token, home)
    if key in _TREES:
        return _TREES[key]
    rows = _my_workspaces(base=base, token=token, transport=transport)
    info = _TREES[key] = _tree_info(home, rows)
    return info


def _my_workspaces(*, base: str, token: str, transport: "Transport") -> dict:
    """The caller's workspaces by slug, from ``GET /api/workspaces/`` (never refused)."""
    status, text = transport("GET", base + WORKSPACES_PATH,
                             {**provenance_headers(), "Authorization": f"Bearer {token}"}, None)
    if not (200 <= status < 300):
        raise CanopyError(f"GET {WORKSPACES_PATH} -> {status}: {said(text)}")
    data = json.loads(text) if text.strip() else []
    if isinstance(data, dict):
        data = data.get("items") or data.get("result") or data.get("results") or []
    return {str(r.get("slug")): r for r in data if isinstance(r, dict) and r.get("slug")}


def organisation_pins() -> list:
    """One list of workspaces to pin per ORGANISATION the caller is in, each list the fewest
    whose pinned reads cover that organisation. For a read that must not stop at the home
    organisation: :func:`call` answers a flat list from the home tree alone."""
    base, transport = resolve_base_url(None), urllib_transport
    rows = _my_workspaces(base=base, token=resolve_token(None), transport=transport)
    out, seen = [], set()
    for slug in sorted(rows):
        if slug not in seen:
            info = _tree_info(slug, rows)
            seen.update(info["tree"])
            out.append(info["pins"])
    return out


def _tree_info(home: str, rows: dict) -> dict:
    """:func:`_home_tree_info` worked out from the caller's workspaces ``rows``."""
    if home not in rows:
        raise ReadWorkspaceRequiredError(
            f"CANOPY_WEB_WORKSPACE={home!r} is not one of your canopy-web workspaces "
            f"({', '.join(sorted(rows)) or 'none'}) — set it to one you belong to.")

    def ancestors(slug: str) -> list:
        out, seen = [], {slug}
        parent = rows.get(slug, {}).get("parent")
        while parent and str(parent) not in seen:
            parent = str(parent)
            out.append(parent)
            seen.add(parent)
            parent = rows.get(parent, {}).get("parent")
        return out

    def root(slug: str) -> str:
        r = rows.get(slug, {})
        if r.get("root"):
            return str(r["root"])
        chain = ancestors(slug)
        return chain[-1] if chain else slug

    home_root = root(home)
    tree = [home] + sorted(s for s in rows if s != home and root(s) == home_root)
    subtree = all(rows[s].get("pinned_read_covers_descendants") is True for s in tree)
    if home_root in rows:
        pins = [home_root]
    else:
        members = set(tree)
        pins = [s for s in tree if not (set(ancestors(s)) & members)]
    return {"tree": tree, "pins": pins if subtree else list(tree), "subtree": subtree}


def home_tree(home: str, *, base: str, token: str, transport: "Transport") -> list:
    """The caller's workspaces in ``home``'s tenant tree, ``home`` first (see
    :func:`_home_tree_info`)."""
    return list(_home_tree_info(home, base=base, token=token, transport=transport)["tree"])


def _merge(results: list):
    """One payload from per-workspace pages: lists concatenate, ``{"items": [...]}``
    envelopes concatenate their items (``total`` summed). Rows with an ``id`` seen
    twice are kept once. Anything else cannot be merged → None."""
    def dedupe(items):
        seen, out = set(), []
        for it in items:
            key = (it.get("id"), it.get("ext_id"), it.get("slug")) if isinstance(it, dict) else None
            if key and any(key) and key in seen:
                continue
            if key and any(key):
                seen.add(key)
            out.append(it)
        return out

    if all(isinstance(r, list) for r in results):
        return dedupe([it for r in results for it in r])
    for env in ("items", "results"):
        if all(isinstance(r, dict) and isinstance(r.get(env), list) for r in results):
            merged = dict(results[0])
            merged[env] = dedupe([it for r in results for it in r[env]])
            if all(isinstance(r.get("total"), int) for r in results):
                merged["total"] = sum(r["total"] for r in results)
            if "count" in merged and all(isinstance(r.get("count"), int) for r in results):
                merged["count"] = sum(r["count"] for r in results)
            return merged
    return None


_ANNOUNCED_TREES: set = set()


def _read_within_home_tree(method: str, path: str, refusal: str, send, *, base: str,
                           token: str, workspace: Optional[str], transport: "Transport",
                           parse):
    """Answer a 422 `workspace-required` by reading within the home tree.

    A ``workspace`` the caller passed for this call is read alone (they named it);
    a home that came from config or the agent record spans its tree.

    GET with a JSON body (``parse`` set) reads the whole tree: ONE read pinned to
    the tree's root when the server advertises that a pinned read covers the
    workspaces below the pin, else fanned out over each of the
    caller's workspaces in the tree and merged. A GET that cannot be merged, a
    text read, or a non-GET goes to the home workspace alone (a narrower answer,
    never a wider one)."""
    home = resolve_home_workspace(workspace) or _agent_record_workspace(
        base=base, token=token, transport=transport)
    if not home:
        detail = ""
        try:
            detail = str((json.loads(refusal) or {}).get("detail") or "")
        except (ValueError, AttributeError):
            pass
        raise ReadWorkspaceRequiredError(
            f"{method} {path} -> 422 workspace-required: your canopy-web workspaces span "
            f"more than one organisation, so a list must name one"
            f"{' (' + detail + ')' if detail else ''}. Set CANOPY_WEB_WORKSPACE=<slug> "
            f"(or pass --workspace) to read within that workspace's organisation; "
            f"`canopy workspace list` shows yours.")
    explicit = (workspace or "").strip()
    if explicit:
        # The caller named this workspace for THIS call: read exactly it, not its tree.
        pinned = pinned_api_path(path, explicit)
        status, text = send(pinned)
        if not (200 <= status < 300):
            raise CanopyError(f"{method} {pinned} -> {status}: {said(text)}")
        return parse(text) if parse is not None else text
    info = _home_tree_info(home, base=base, token=token, transport=transport)
    tree, pins = info["tree"], info["pins"]
    if (base, token, home) not in _ANNOUNCED_TREES:
        _ANNOUNCED_TREES.add((base, token, home))
        how = (f"one read pinned to {', '.join(pins)}" if info["subtree"]
               else "one read per workspace")
        print(f"[canopy] your workspaces span more than one organisation — reading lists "
              f"within {home}'s organisation ({', '.join(tree)}; {how})",
              file=sys.stderr)
    targets = pins if (method.upper() == "GET" and parse is not None) else [home]
    results = []
    for ws in targets:
        pinned = pinned_api_path(path, ws)
        status, text = send(pinned)
        if not (200 <= status < 300):
            raise CanopyError(f"{method} {pinned} -> {status}: {said(text)}")
        results.append(parse(text) if parse is not None else text)
    if len(results) == 1:
        return results[0]
    merged = _merge(results)
    return results[0] if merged is None else merged
