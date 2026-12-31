"""`canopy cred` — may this session act as agent X, and if so, give it X's env.

The contract is docs/architecture/session-identity.md. In short:

* **A runner turn** (a turn id is known: ``$CANOPY_TURN_ID``, the caller
  envelope, or the laptop's by-task record) may act only as the agent it was
  dispatched for (``$CANOPY_AGENT_SLUG`` / ``$CANOPY_AGENT`` / the envelope's
  ``agent``). Any other ``--agent`` is refused.
* **A human session** may act as X when canopy-web says so (the Canopy vault is where every
  agent's secrets live): ``GET /api/agents/X/credentials/access`` says ``may_resolve``.
* Anything else acts as the human, and the refusal says what access to get.

Commands::

    canopy cred check  [--agent X] [--json]   exit 0 allowed, 3 refused
    canopy cred env    [--agent X] [--refresh] prints ~/.X/.env (resolved if missing)
    canopy cred env    --slug X [--runner] --out PATH    X's env, resolved in memory, to PATH (0600)
    canopy cred env    --slug X --runner --print-json    X's env as JSON on stdout (a runner's cache)
    canopy cred refresh [--agent X]           re-resolve ~/.X/.env
    canopy cred sync   [--agent X] [--ttl S]  re-inject ~/.X/.env iff its vault changed
    canopy cred exec   [--agent X] -- <cmd>   run <cmd> with X's env in the CHILD only (no file)
    canopy cred google-token [--agent X]      X's Google access token -> a 0600 file; prints its path
    canopy cred google-token --delegated A [--agent X]   the access token for Google account A a
                                              person delegated to X, as staged by the runner; its path
    canopy cred google-token --runner --delegated A --agent X   (the runner) stage that file
    canopy cred connection-token P [--refresh]  the person's own access token for their canopy-web
                                              connection to provider P (e.g. salesforce) ->
                                              ~/.canopy/connections/P.json; its path (--refresh: a new
                                              token, e.g. after the provider answered 401)
    canopy cred connection-token P --workspace W  the same, for the connection P held in workspace W (needed
                                              when you hold P in several workspaces); cached as P@W.json
    canopy cred connection-token P --agent X  in a turn: the path of the P token the runner staged for X
    canopy cred connection-token P --runner --agent X --runner-id R --turn T [--min-life S] [--refresh]
                                              (the runner) stage ~/.canopy/connections/X/P.json; exit 3
                                              when X has no P connection
    canopy cred connection-token P --agent X --mcp-headers --expect-account L   (a harness's MCP headers helper) the staged
                                              token as {"Authorization": "Bearer …"}; refused on a terminal
    canopy cred mcp-config --runner --agent X --runner-id R --turn T --staged P …
                                              (the runner) write Claude Code's --mcp-config for the turn's
                                              connection MCP servers; prints {config, disallowed, servers}
    canopy cred salesforce-token …            = connection-token salesforce …
    canopy cred whoami [--json]               who this session is, and why
    canopy cred revoke-current                end the canopy token this session holds (it leaked), and only that one

Exit codes (stable — agent-identity MCP servers shell out to `check`):
    0 allowed · 1 error (resolve failed) · 2 usage (no agent named or detectable)
    3 refused (stderr: one actionable paragraph) · 4 undetermined (could not decide)
connection-token: `--runner` exits 3 when there is nothing for this box (not connected, being
disconnected), 4 while a copy has yet to reach this box (`waiting`: try again this turn), both silent to
the turn, and 1 otherwise; a person's refusal (not enrolled, Use on my computers off, not connected) exits 2 with what to do.

No command ever prints a secret value (google-token / connection-token print a path, not the token) — except
`cred env --print-json`, whose caller is a runner process keeping the values in memory, and
`connection-token P --agent X --mcp-headers`, a harness's MCP headers helper (refused on a terminal).
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote

import click

from orchestrator import canopy_web

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_REFUSED = 3
EXIT_UNDETERMINED = 4
#: `connection-token --runner` only: allowed, but no copy has reached this box yet. A keeper seals
#: to it within about 120 s, so the runner keeps trying during the turn. Same number as
#: EXIT_UNDETERMINED, which is `check`'s.
EXIT_WAITING = 4

#: How long a canopy-web /access answer is trusted. An MCP server checks before every
#: action; asking canopy-web each time would be slow.
CACHE_TTL = 600
CACHE_DIR = Path.home() / ".canopy"
CACHE_FILE = CACHE_DIR / "cred-cache.json"

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$", re.I)
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

Runner = Callable[..., subprocess.CompletedProcess]


class CredError(click.ClickException):
    """A failure with an exit code of its own."""

    def __init__(self, message: str, code: int = EXIT_ERROR):
        super().__init__(message)
        self.exit_code = code


# ──────────────────────────────────────────────────────────────────────────────
# who is this session
# ──────────────────────────────────────────────────────────────────────────────

@dataclass
class Session:
    kind: str                 # "agent-turn" | "human"
    agent: str = ""           # the turn's agent, or the human session's agent context
    turn_id: str = ""
    why: str = ""

    def as_dict(self) -> dict:
        return asdict(self)


def _turn_id() -> tuple[str, str]:
    """(turn id, where it came from), or ("", "")."""
    env = os.environ.get("CANOPY_TURN_ID", "").strip()
    if env:
        return env, "$CANOPY_TURN_ID"
    try:
        from orchestrator import provenance
        turn = provenance.resolve_parent().get("turn_id") or ""
    except Exception:  # noqa: BLE001 — identity lookup must never crash
        turn = ""
    return (turn, "the turn's caller envelope / by-task record") if turn else ("", "")


def _turn_agent() -> tuple[str, str]:
    """(the agent a runner turn belongs to, where that came from)."""
    for var in ("CANOPY_AGENT_SLUG", "CANOPY_AGENT"):
        slug = os.environ.get(var, "").strip()
        if slug and _SLUG_RE.match(slug):
            return slug, f"${var}"
    slug = canopy_web._dispatched_agent_slug()
    return (slug, "the turn's caller envelope") if slug else ("", "")


def session_identity() -> Session:
    turn, turn_src = _turn_id()
    if turn:
        agent, agent_src = _turn_agent()
        if agent:
            why = (f"runner turn {turn} (from {turn_src}) dispatched for agent "
                   f"'{agent}' (from {agent_src}); it may act only as '{agent}'")
        else:
            why = (f"runner turn {turn} (from {turn_src}) names no agent — it may not act "
                   f"as any agent")
        return Session("agent-turn", agent, turn, why)
    agent = canopy_web.agent_context_slug()
    why = "no turn id ($CANOPY_TURN_ID unset, no dispatched-turn record), so this is a person's session"
    if agent:
        why += (f"; it is working in agent '{agent}'s context — whether it may act as "
                f"'{agent}' is `canopy cred check`'s call")
    return Session("human", agent, "", why)


def default_agent() -> str:
    """The session's agent, for a command run without --agent."""
    return canopy_web.agent_context_slug()


def _require_agent(agent: Optional[str]) -> str:
    slug = (agent or "").strip() or default_agent()
    if not slug:
        raise CredError(
            "this session is not an agent — no $CANOPY_AGENT_SLUG / $CANOPY_AGENT, no "
            "dispatched turn, and the cwd is not an agent repo. Pass --agent <slug>.",
            EXIT_USAGE)
    if not _SLUG_RE.match(slug):
        raise CredError(f"not an agent slug: {slug!r}", EXIT_USAGE)
    return slug


# ──────────────────────────────────────────────────────────────────────────────
# cache (~/.canopy/cred-cache.json) — verdicts and backend, never values
# ──────────────────────────────────────────────────────────────────────────────

def _cache_load() -> dict:
    try:
        data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _cache_get(key: str, now: Optional[float] = None) -> Optional[dict]:
    entry = _cache_load().get(key)
    if not isinstance(entry, dict):
        return None
    if (now or time.time()) - float(entry.get("at") or 0) > CACHE_TTL:
        return None
    return entry.get("value")


def _cache_put(key: str, value: dict) -> None:
    data = _cache_load()
    data[key] = {"at": time.time(), "value": value}
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        _write_private(CACHE_FILE, json.dumps(data, indent=1, sort_keys=True))
    except OSError:
        pass  # a cache that can't be written only costs a re-probe


def _cache_drop(slug: str) -> None:
    data = _cache_load()
    keep = {k: v for k, v in data.items() if k.rsplit("|", 1)[-1] != slug}
    if keep != data:
        try:
            _write_private(CACHE_FILE, json.dumps(keep, indent=1, sort_keys=True))
        except OSError:
            pass


def _write_private(path: Path, data: str) -> None:
    """Write `data` to `path` via a 0600 temp file in the same dir + atomic rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=path.suffix)
    try:
        if hasattr(os, "fchmod") and os.name != "nt":  # no file modes on Windows
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ──────────────────────────────────────────────────────────────────────────────
# canopy-web: GET /api/agents/{slug}/credentials/access
# ──────────────────────────────────────────────────────────────────────────────

def _human_token() -> str:
    """The person's own canopy-web PAT (the same operator rule `agent bootstrap` uses:
    explicit env, else the workbench-token)."""
    from orchestrator.agent_bootstrap import _operator_token
    return _operator_token()


def fetch_access(slug: str, *, refresh: bool = False,
                 transport: Optional[canopy_web.Transport] = None) -> dict:
    """canopy-web's verdict for this caller on agent ``slug`` — cached CACHE_TTL.

    Returns the /access body plus ``error`` ("" on success). On any failure
    ``may_resolve`` is False, so an unreachable canopy-web never grants anything by itself.

    Names the current turn (``X-Canopy-Turn-Id``) when there is one: a licence holder
    may resolve only during their own local turn, and canopy-web can say so only when
    it knows which turn is asking."""
    from orchestrator.cred_resolve import TURN_HEADER, current_turn_id
    turn = current_turn_id()
    key = (f"access|{canopy_web.resolve_base_url(None)}|" + (f"{turn}|" if turn else "") + slug)
    if not refresh:
        hit = _cache_get(key)
        if hit is not None:
            return hit
    try:
        body = canopy_web.call("GET", f"/api/agents/{slug}/credentials/access",
                               token=_human_token(), transport=transport,
                               headers={TURN_HEADER: turn} if turn else None) or {}
    except Exception as e:  # noqa: BLE001 — degrade, don't traceback
        return {"agent": slug, "may_resolve": False, "via": None, "reason": "",
                "error": str(e).splitlines()[0][:200] if str(e) else type(e).__name__}
    out = {"agent": slug,
           "may_resolve": bool(body.get("may_resolve")),
           "via": body.get("via"), "reason": str(body.get("reason") or ""), "error": "",
           # Credentials people delegated to the agent: never given to you; bring your own.
           "delegated_withheld": [w for w in body.get("delegated_withheld") or [] if isinstance(w, dict)]}
    _cache_put(key, out)
    return out


#: How this machine runs an agent (`machine_mode`): a runner box that serves it, an admin's
#: own laptop, a person's licence to use it locally — or not known (offline, an error).
MODES = ("runner", "admin", "license", "unknown")
#: The mode lookup sits on failure paths (a preflight's fix line): never wait long for it.
MODE_TIMEOUT = 5.0
_MODES: dict = {}


def _timeout_transport(timeout: float) -> "canopy_web.Transport":
    import http.client
    import urllib.error
    import urllib.request

    def send(method: str, url: str, headers: dict, body: Optional[bytes]):
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                    return resp.status, resp.read().decode("utf-8")
            except urllib.error.HTTPError as e:
                return e.code, e.read().decode("utf-8", "replace")  # an error's body can break off too
        except http.client.HTTPException as e:
            # A broken answer, as an OSError like any other lost connection. By name only:
            # IncompleteRead's text holds what had arrived.
            raise ConnectionError(f"canopy-web's answer broke off ({type(e).__name__})") from None
    return send


def machine_mode(slug: str, *, transport: Optional["canopy_web.Transport"] = None) -> str:
    """How THIS machine runs agent ``slug``: "runner" | "admin" | "license" | "unknown".

    canopy-web's `/credentials/access` answer (`fetch_access`, cached CACHE_TTL) says as whom
    this caller reads the agent's secrets. Outside a turn a licence holder reads nothing, so
    `via` is None for them; then an ACTIVE licence of yours in `/licenses` still says
    "license". Any failure is "unknown" — this only picks a fix line, so it never raises
    and asks with a short timeout. Cached per process.

    A licence holder repairs the agent's Google login with `canopy agent use` /
    `canopy agent google-login`, never with `canopy agent bootstrap` or a mailbox
    re-connect (ace on a licensee's laptop)."""
    if slug in _MODES:
        return _MODES[slug]
    mode = "unknown"
    try:
        tr = transport or _timeout_transport(MODE_TIMEOUT)
        access = fetch_access(slug, transport=tr)
        via = access.get("via")
        if via in ("runner", "admin", "license"):
            mode = via
        elif not access.get("error") and _holds_active_licence(slug, tr):
            mode = "license"
    except Exception:  # noqa: BLE001 — a fix line must never cost the preflight
        mode = "unknown"
    _MODES[slug] = mode
    return mode


def _holds_active_licence(slug: str, transport) -> bool:
    token = _human_token()
    me = canopy_web.call("GET", "/api/me/", token=token, transport=transport) or {}
    my_id = str(me.get("id") or me.get("user_id") or "")
    my_email = str(me.get("email") or "").lower()
    rows = canopy_web.call("GET", f"/api/agents/{slug}/licenses", token=token,
                           transport=transport) or []
    if isinstance(rows, dict):
        rows = rows.get("items") or rows.get("results") or []
    return any(isinstance(r, dict) and r.get("status") == "active" and (
        (my_id and str(r.get("user_id")) == my_id)
        or (my_email and str(r.get("email") or "").lower() == my_email)) for r in rows)


# ──────────────────────────────────────────────────────────────────────────────
# the decision
# ──────────────────────────────────────────────────────────────────────────────

@dataclass
class Verdict:
    agent: str
    allowed: bool
    identity: str               # "agent-turn" | "human"
    via: Optional[str] = None   # "runner" | "admin" | "license" | "local-env" | "turn" | None
    reason: str = ""            # short machine-ish reason
    message: str = ""           # the one-paragraph human message (refusals)
    exit_code: int = EXIT_OK
    notes: list = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


def _refusal_canopy_web(slug: str, access: dict) -> str:
    err = access.get("error") or ""
    if " 404" in err or "-> 404" in err:
        # canopy-web answers /access with 404 to a non-member of the agent's workspace.
        return (f"Acting as agent '{slug}' needs canopy-web to hand this session its "
                f"credentials, and canopy-web does not show you agent '{slug}' (not a member "
                f"of its workspace) — ask a workspace admin to invite you first, then run "
                f"`canopy agent use {slug}`. Until then this session acts as you, not as "
                f"'{slug}'.")
    if err:
        return (f"Acting as agent '{slug}' needs canopy-web to hand this session its "
                f"credentials from canopy vault, and canopy-web could not be asked "
                f"({access['error']}). Check your connection and sign-in (`canopy agent use "
                f"{slug}` checks both), then run `canopy cred refresh --agent {slug}`. Until "
                f"then this session acts as you, not as '{slug}'.")
    why = access.get("reason") or "you are neither a runner operator for it nor its owner/admin"
    return (f"Acting as agent '{slug}' needs canopy-web to hand this session its credentials "
            f"(agent '{slug}' keeps them in canopy vault), and canopy-web says you may not: "
            f"{why}. To use '{slug}' yourself, run `canopy agent use {slug}` (it says what is "
            f"missing: your licence, this device's grant) and work inside a Claude Code "
            f"session of '{slug}'; to act as it from anywhere, ask {slug}'s owner to make you "
            f"an admin of '{slug}' (/agents/{slug} → Settings), then run `canopy cred refresh "
            f"--agent {slug}`. Until then this session acts as you, not as '{slug}'.")


def decide(slug: str, *, refresh: bool = False, local_env_counts: bool = True) -> Verdict:
    sess = session_identity()
    if sess.kind == "agent-turn":
        if sess.agent and sess.agent == slug:
            return Verdict(slug, True, "agent-turn", via="turn",
                           reason=f"runner turn {sess.turn_id} is agent '{slug}'s own")
        who = f"agent '{sess.agent}'s" if sess.agent else "a"
        msg = (f"This is {who} runner turn ({sess.turn_id}), so it may act only as "
               f"{repr(sess.agent) if sess.agent else 'no agent'} — not as '{slug}'. To get "
               f"work done as '{slug}', dispatch it or ask it (`canopy agent dispatch --slug "
               f"{slug} …`, or `/{slug}:answer-caller`); never resolve another agent's credentials.")
        return Verdict(slug, False, "agent-turn", via=None, reason="turn-is-another-agent",
                       message=msg, exit_code=EXIT_REFUSED)

    # A human who already resolved X's env on this machine (`canopy cred env`) keeps acting
    # as X without asking canopy-web again on every server start. Only a private file
    # counts; --refresh always re-proves access. Runner turns never reach this branch: they
    # stay limited to their own agent above.
    if local_env_counts and not refresh and _private_env(env_path(slug)):
        return Verdict(slug, True, "human", via="local-env",
                       reason=f"{env_path(slug)} already resolved on this machine")

    access = fetch_access(slug, refresh=refresh)
    notes = []
    if access.get("error"):
        notes.append(f"canopy-web /access unavailable ({access['error']})")
    if access.get("may_resolve"):
        return Verdict(slug, True, "human", via=access.get("via"),
                       reason=access.get("reason") or "canopy-web: may_resolve", notes=notes)
    return Verdict(slug, False, "human", via=None,
                   reason=access.get("reason") or "canopy-web: may not resolve",
                   message=_refusal_canopy_web(slug, access), exit_code=EXIT_REFUSED,
                   notes=notes)


# ──────────────────────────────────────────────────────────────────────────────
# resolving ~/.<slug>/.env
# ──────────────────────────────────────────────────────────────────────────────

def env_path(slug: str) -> Path:
    """The agent's env file to read: this turn's ``$CANOPY_AGENT_ENV_FILE`` when the turn is
    ``slug``'s and the file exists, else ``~/.<slug>/.env`` (`orchestrator.agent_env_file`)."""
    from orchestrator.agent_env_file import agent_env_path
    return agent_env_path(slug)


def legacy_env_path(slug: str) -> Path:
    """``~/.<slug>/.env`` — the only file the writers here ever write. A per-turn file
    (``$CANOPY_AGENT_ENV_FILE``) is the runner's to write and remove, never canopy's."""
    from orchestrator.agent_env_file import legacy_env_path as _legacy
    return _legacy(slug)


def turn_env_file(slug: str) -> Optional[Path]:
    from orchestrator.agent_env_file import turn_env_file as _turn
    return _turn(slug)


def _private_env(path: Path) -> bool:
    """A non-empty env file this user owns that nobody else can read (mode 0600-ish)."""
    try:
        st = path.stat()
    except OSError:
        return False
    return (path.is_file() and st.st_size > 0 and st.st_uid == os.getuid()
            and not st.st_mode & 0o077)


def _fresh(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _env_line(name: str, value: str) -> str:
    """``NAME=value``, quoted only when a shell would not read the bare value back.

    These files are both sourced by shells and parsed by small readers that take one
    matching outer quote pair off and keep the rest (every agent's ``bin/_env.py``,
    `agent_env_file.read_env_value`, npm dotenv). So only one plain pair is ever written,
    never `shlex.quote`'s ``'"'"'`` form. A value that no plain pair can hold for both
    (an apostrophe together with ``"``, ``$``, a backtick, ``\\`` or ``!``; a trailing
    backslash, which dotenv takes as escaping the quote) is written bare: parsers read it.
    A value with line breaks becomes one comment line (`agent_env_file.multiline_line`).
    """
    from orchestrator import agent_env_file
    if agent_env_file.is_multiline(value):
        return agent_env_file.multiline_line(name, value)
    if not value or (shlex.quote(value) == value and not value.startswith("=")):
        return f"{name}={value}"
    if "'" in value and value[0] in "{[":
        try:
            json.loads(value)
        except ValueError:
            pass
        else:
            value = value.replace("'", "\\u0027")  # the same JSON, with no apostrophe in it
    if "'" not in value:
        return f"{name}={value}" if value.endswith("\\") else f"{name}='{value}'"
    if not any(c in value for c in '"$`\\!'):
        return f'{name}="{value}"'
    return f"{name}={value}"


def fetch_canopy_web_values(slug: str, refs: Optional[list] = None) -> dict:
    """canopy-web's values for ``slug`` (only ``refs`` when given), through the one
    resolve client: it adds the turn id and this machine's device proof when known."""
    from orchestrator import cred_resolve
    try:
        body = cred_resolve.resolve(slug, token=_human_token(), refs=refs)
    except Exception as e:  # noqa: BLE001 — report, don't traceback (never the body)
        raise CredError(f"could not resolve '{slug}'s credentials from canopy-web: "
                        f"{str(e).splitlines()[0][:300] if str(e) else type(e).__name__}")
    values = body.get("values") or {}
    if not isinstance(values, dict):
        raise CredError(f"canopy-web returned no credential values for '{slug}'")
    _SHUT_NOTE[slug] = cred_resolve.shut_vaults_note(body)
    _SEALED_SKIPPED[slug] = [s for s in body.get("sealed_skipped") or [] if isinstance(s, dict)]
    return values


#: Per agent, the last resolve's note on vaults this device could not open
#: (`cred_resolve.shut_vaults_note`), so a "has no X" error says why and who fixes it.
_SHUT_NOTE: dict = {}
#: Per agent, the last resolve's sealed values left out on this device
#: (`cred_resolve.open_zk`'s ``sealed_skipped``: ``[{name, why}]``).
_SEALED_SKIPPED: dict = {}


def sealed_skipped(slug: str) -> list:
    """The sealed (zks1) values the last resolve of ``slug`` left out on this device,
    ``[{name, why}]`` — sealed to other devices before this one, never a value."""
    return list(_SEALED_SKIPPED.get(slug) or [])


def _one_line_json(val: str) -> str:
    """A JSON object or array pasted as a pretty-printed file (a Google service-account key)
    re-serialised on one line, so it fits an env var and a one-line env file; the same data
    to any JSON reader. Anything else comes back unchanged (a PEM key stays multi-line)."""
    import json
    try:
        parsed = json.loads(val)
    except ValueError:
        return val
    if not isinstance(parsed, (dict, list)):
        return val
    return json.dumps(parsed, ensure_ascii=False)


#: Linux refuses to start a process with one `NAME=value` longer than this (MAX_ARG_STRLEN).
_MAX_ENV_BYTES = 128 * 1024
#: Entries canopy itself reads by name (a Google login, its OAuth clients, a canopy login):
#: never meant for a turn's environment, so never reported as missing from it.
_CANOPY_ITEM_RE = re.compile(r"(gog|canopy|google)-")


def _why_not_env(name: str, val: str) -> str:
    """Why ``name`` cannot be an environment variable holding ``val``; "" when it can."""
    if not _ENV_NAME_RE.match(name):
        return ("its name cannot be an environment variable: store it under a name of letters, "
                "digits and underscores")
    if "\0" in val:
        return "it holds a NUL byte, which no environment variable can: store it base64-encoded"
    if len(name.encode()) + len(val.encode("utf-8", "surrogatepass")) + 2 > _MAX_ENV_BYTES:
        return "it is longer than an environment variable may be (128 KB): split it into smaller values"
    return ""


def not_handed(values: dict) -> list:
    """``[{name, why}]`` for the values a turn cannot be handed, with what to do about each.
    Names and reasons, never a value; canopy's own entries (`_CANOPY_ITEM_RE`) are not listed."""
    out = []
    for name in sorted(map(str, values)):
        why = _why_not_env(name, "" if values[name] is None else str(values[name]))
        if why and not _CANOPY_ITEM_RE.match(name):
            out.append({"name": name, "why": why})
    return out


def env_values(values: dict) -> tuple[dict, list]:
    """({NAME: value} usable as environment variables, [names that are not]).

    A value with line breaks (a PEM key) is usable: a process environment holds it as is and
    `_env_line` writes it to an env file on one line."""
    usable, skipped = {}, []
    for name in sorted(values):
        val = values[name]
        val = "" if val is None else str(val)
        if _ENV_NAME_RE.match(str(name)) and "\n" in val:
            val = _one_line_json(val)
        if _why_not_env(str(name), val):
            skipped.append(str(name))  # not an env var (gog-token: follow_google_token)
            continue
        usable[str(name)] = val
    return usable, skipped


def _for_a_session(values: dict) -> dict:
    """``values`` without those only one command reads, when it runs (`READ_ON_USE`)."""
    from orchestrator.agent_env_file import READ_ON_USE
    return {n: v for n, v in values.items() if str(n) not in READ_ON_USE}


def write_env_from_values(slug: str, out: Path, values: dict) -> tuple[int, list]:
    """Write canopy-web's ``values`` to ``out`` (0600) as an env file: (vars written,
    names that are not env vars and were left out). A `READ_ON_USE` value is not written."""
    usable, skipped = env_values(_for_a_session(values))
    lines = [_env_line(n, v) for n, v in usable.items()]
    header = (f"# {slug} credentials, resolved from canopy-web by canopy "
              f"— do not commit.\n")
    out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _write_private(out, header + "\n".join(lines) + ("\n" if lines else ""))
    return len(lines), skipped


def values_fingerprint(values: dict) -> str:
    """A hash over names and value hashes — says whether anything changed, reveals nothing."""
    import hashlib
    values = _for_a_session(values)   # so a file written with one of the others is written again
    h = hashlib.sha256()
    for name in sorted(values):
        h.update(name.encode() + b"\0" + hashlib.sha256(str(values[name]).encode()).digest())
    return "canopy-web:" + h.hexdigest()


def resolve_canopy_web(slug: str, out: Path) -> str:
    n, skipped = write_env_from_values(slug, out, fetch_canopy_web_values(slug))
    note = f"canopy-web ({n} vars"
    if skipped:
        note += f"; {len(skipped)} non-env credential(s) not written: {', '.join(skipped)}"
    return note + ")"


def ensure_env(slug: str, *, refresh: bool = False) -> tuple[Path, str]:
    """(path, what happened). Raises CredError(EXIT_REFUSED) when the session may not
    act as ``slug``."""
    verdict = decide(slug, refresh=refresh)
    if not verdict.allowed:
        raise CredError(verdict.message, EXIT_REFUSED)
    turn_file = turn_env_file(slug)
    if turn_file is not None:
        # The runner wrote this turn's env and removes it when the turn ends; canopy never
        # writes it, and never writes a second, persistent copy beside it.
        return turn_file, "present ($CANOPY_AGENT_ENV_FILE, this turn's env)"
    out = legacy_env_path(slug)
    if _fresh(out) and not refresh:
        try:
            os.chmod(out, 0o600)
        except OSError:
            pass
        return out, "present"
    how = resolve_canopy_web(slug, out)
    return out, f"resolved from {how}"


# ──────────────────────────────────────────────────────────────────────────────
# env --out / --print-json: resolve in memory, hand over once (secrets off disk)
# ──────────────────────────────────────────────────────────────────────────────

#: The runner's tmpfs root for per-turn env files; `--out` must land inside it when set.
TURN_ENV_ROOT_VAR = "CANOPY_TURN_ENV_ROOT"


def confine_out(out: Path) -> Path:
    """``out`` made absolute, refused (EXIT_USAGE) when ``$CANOPY_TURN_ENV_ROOT`` is set and
    ``out`` (symlinks resolved) is not inside it — so a turn cannot aim the runner's write
    at a persistent path."""
    out = Path(out).expanduser()
    out = out if out.is_absolute() else Path.cwd() / out
    root = os.environ.get(TURN_ENV_ROOT_VAR, "").strip()
    if not root:
        return out
    root_real = os.path.realpath(root)
    out_real = os.path.realpath(out)
    if out_real == root_real or os.path.commonpath([root_real, out_real]) != root_real:
        raise CredError(f"refusing to write outside ${TURN_ENV_ROOT_VAR} ({root}): {out}",
                        EXIT_USAGE)
    return Path(out_real)


def mkdirs_private(path: Path) -> None:
    """Create ``path`` and every MISSING parent at 0700 (umask notwithstanding); existing
    directories are left as they are."""
    path = Path(path)
    missing = []
    while not path.exists():
        missing.append(path)
        if path.parent == path:
            break
        path = path.parent
    for d in reversed(missing):
        try:
            d.mkdir(mode=0o700)
        except FileExistsError:
            continue
        os.chmod(d, 0o700)


def write_env_out(out: Path, values: dict, slug: str = "") -> int:
    """Write ``values`` (env-var-shaped ones) to ``out``: parents 0700, the file 0600 via an
    atomic rename. Returns how many variables it wrote."""
    usable, _ = env_values(_for_a_session(values))
    out = confine_out(out)
    mkdirs_private(out.parent)
    header = f"# {slug} credentials for one turn, written by canopy — removed when it ends.\n"
    _write_private(out, header + "".join(f"{_env_line(n, v)}\n" for n, v in usable.items()))
    os.chmod(out, 0o600)
    return len(usable)


def runner_env_values(slug: str, *, agent_root: Path, base_url: str = "", token: str = "",
                      runner: Runner = subprocess.run) -> tuple[dict, str]:
    """({NAME: value}, backend) — `runner_env_bundle` without the extras."""
    values, how, _ = runner_env_bundle(slug, agent_root=agent_root, base_url=base_url,
                                       token=token, runner=runner)
    return values, how


def runner_env_bundle(slug: str, *, agent_root: Path, base_url: str = "", token: str = "",
                      runner: Runner = subprocess.run) -> tuple[dict, str, dict]:
    """({NAME: value}, backend) as a RUNNER resolves them for one turn — the same
    credentials `canopy agent prepare --runner` uses (canopy-web `/credentials/resolve` with
    the runner's token), held in memory — plus the resolve's top-level `delegated` and its
    `vault_layers` / `sealed_skipped` diagnostics, each when it returned one
    (`agent_prepare.RESOLVE_EXTRAS`), from
    the same resolve call (device proof and zero-knowledge unwrap included)."""
    from orchestrator.agent_prepare import RunnerPreparer
    base = base_url or os.environ.get("CANOPY_BASE_URL", "").strip() or \
        canopy_web.resolve_base_url(None)
    tok = token or os.environ.get("CANOPY_TOKEN", "").strip() or canopy_web.resolve_token(None)
    prep = RunnerPreparer(base_url=base, token=tok, agent_root=Path(agent_root), runner=runner,
                          no_secret_files=True, echo=lambda _m: None,
                          in_turn=bool(os.environ.get("CANOPY_TURN_ID", "").strip()))
    prep._slug = slug
    try:
        values, how = prep.env_values(slug, Path(agent_root) / slug)
    except RuntimeError as e:
        raise CredError(f"could not resolve '{slug}'s env: {e}")
    return values, how, dict(prep.creds(slug).extras)


# ──────────────────────────────────────────────────────────────────────────────
# exec: the agent's env in ONE child process — no file, no session env
# ──────────────────────────────────────────────────────────────────────────────

def exec_env(slug: str, *, refs: Optional[list] = None) -> tuple[dict, str]:
    """({NAME: value} for the child, which backend). The same rules as `cred check`
    decide — a runner turn only for its own agent — except that an already-resolved
    ~/.<slug>/.env is NOT a reason to allow: exec never touches that file."""
    verdict = decide(slug, local_env_counts=False)
    if not verdict.allowed:
        raise CredError(verdict.message, EXIT_REFUSED)
    from orchestrator import agent_env_file, cred_resolve

    own = agent_env_file.turn_env_values(slug) if cred_resolve.keyless_turn() else None
    if own is not None:
        # The runner already resolved these for the turn, which cannot ask for them itself.
        values, stuck, how = own, [], "this turn's own environment"
        for name in refs or []:   # named, so meant: the values only a named read gets
            if handed := agent_env_file.on_use_value(name):
                values[name] = handed
    else:
        fetched = fetch_canopy_web_values(slug, refs=refs)
        stuck = not_handed(fetched)
        values, _ = env_values(fetched)
        how = "canopy-web"
    if refs:
        blocked = [s for s in stuck if s["name"] in refs]
        if blocked:
            raise CredError(f"'{slug}' has a value in {how} that it cannot be handed: "
                            + "; ".join(f"{s['name']}: {s['why']}" for s in blocked))
        missing = [r for r in refs if r not in values]
        if missing:
            gaps = os.environ.get(agent_env_file.GAPS_VAR, "").strip() if own is not None else ""
            note = (f" — what its vaults hold that did not reach this turn: {gaps}" if gaps
                    else _SHUT_NOTE.get(slug, ""))
            raise CredError(f"'{slug}' has no {', '.join(missing)} in {how}{note}")
        return {k: values[k] for k in refs}, how
    return _for_a_session(values), how


# ──────────────────────────────────────────────────────────────────────────────
# keeping ~/.<slug>/.env current with the vault, cheaply
# ──────────────────────────────────────────────────────────────────────────────

#: Re-checked at most this often per agent. Shared across processes through the stamp,
#: because the caller is a SessionStart hook: a new process every session.
SYNC_TTL = 300


def stamp_path(slug: str) -> Path:
    """Beside the env file: the fingerprint last written. The cloud runner writes the
    same file in the same format (`cloud_runner._refresh_agent_env`)."""
    return legacy_env_path(slug).with_name(".env.stamp")


def sync_env(slug: str, *, ttl: float = SYNC_TTL, now: Optional[float] = None) -> str:
    """Bring ~/.<slug>/.env up to date with the agent's Canopy vault, without waste.
    Returns what happened: "skipped: …", "unchanged", or "re-injected from canopy-web".

    Throttled to once per `ttl` per agent via the stamp; when due, the values are fetched
    and the file re-written only when their fingerprint moved. A failure keeps the existing
    file and raises CredError with the reason.

    A turn whose runner handed it ``$CANOPY_AGENT_ENV_FILE`` is skipped: that file is the
    turn's env, written fresh at claim, and there is no persistent copy to keep current."""
    if turn_env_file(slug) is not None:
        return "skipped: this turn's env is $CANOPY_AGENT_ENV_FILE (the runner's)"
    out, stamp = legacy_env_path(slug), stamp_path(slug)
    now = time.time() if now is None else now
    try:
        prior = json.loads(stamp.read_text(encoding="utf-8"))
        prior = prior if isinstance(prior, dict) else {}
    except (OSError, ValueError):
        prior = {}
    if out.is_file() and now - float(prior.get("checked_at") or 0) < ttl:
        return "skipped: checked recently"
    access = fetch_access(slug)
    sess = session_identity()
    if sess.kind == "agent-turn" and sess.agent != slug:
        return f"skipped: {sess.why}"
    if not access.get("may_resolve"):
        return "skipped: canopy-web will not resolve this agent for this session"

    def record(**fields) -> None:
        try:
            out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            _write_private(stamp, json.dumps({**prior, **fields, "checked_at": now}))
        except OSError:
            pass  # an unwritable stamp only costs a re-check

    try:
        values = fetch_canopy_web_values(slug)
    except CredError:
        record()
        raise
    fingerprint = values_fingerprint(values)
    left_out = sealed_skipped(slug)
    note = (f"; left out {len(left_out)} value(s) sealed to other devices: "
            + ", ".join(str(s.get("name")) for s in left_out)) if left_out else ""
    google = follow_google_token(slug, values.get("gog-token"), prior.get("gog_token_at"))
    note += google.get("note", "")
    seen = {"gog_token_at": google["gog_token_at"]} if google.get("gog_token_at") else {}
    if out.is_file() and fingerprint == prior.get("fingerprint"):
        record(**seen)
        return "unchanged" + note
    write_env_from_values(slug, out, values)
    record(fingerprint=fingerprint, injected_at=now, **seen)
    return "re-injected from canopy-web" + note


def follow_google_token(slug: str, raw, seen_at) -> dict:
    """Put the vault's `gog-token` into THIS machine's gog when it is not the one gog last
    took from here, so reconnecting an agent's Google mailbox once reaches every machine
    that runs it at its next session start.

    gog's keyring is a per-machine copy of the vault's token, and every gog call reads that
    copy, so without this a machine keeps a revoked token after the vault has a new one.
    The import is canopy's one Google-login step (`Bootstrapper.google_login`): it imports
    the token, maps the account to its client, checks it with one Gmail call and deletes a
    token under the other fleet client that Google refuses. Runs only when the vault
    token's `created_at` differs from `seen_at`, the one this machine last staged; nothing
    is recorded on failure, so the next session tries again.
    Returns {"gog_token_at": <created_at staged>} and/or {"note": "; …"}."""
    if not raw:
        return {}
    try:
        created = str((json.loads(raw) or {}).get("created_at") or "")
    except (ValueError, TypeError, AttributeError):
        return {}
    if not created or created == seen_at:
        return {}
    try:
        ok, line = stage_google_login(slug, raw)
    except Exception as e:  # noqa: BLE001 — the env sync must not fail on this step
        ok, line = False, f"{type(e).__name__}: {str(e).splitlines()[0][:200] if str(e) else ''}"
    if ok:
        return {"gog_token_at": created, "note": f"; Google login updated from the vault ({line})"}
    return {"note": f"; the vault has a new Google login that is not in gog here yet: {line}"}


def stage_google_login(slug: str, raw: str) -> tuple[bool, str]:
    """(ok, one line): `slug`'s Google login on this machine from the vault token `raw`."""
    from orchestrator.agent_bootstrap import Bootstrapper, hosted_identity
    from orchestrator.agent_email import find_agent_repo

    repo = find_agent_repo(slug)
    if hosted_identity(repo) is not None:
        return True, "mail is canopy-hosted"
    boot = Bootstrapper(web_token=lambda _slug: (raw, ""), echo=lambda _line: None)
    rep = boot.google_login(slug, repo, verify=True)
    return rep.ok, f"token {rep.token}, gmail {rep.gmail}"


# ──────────────────────────────────────────────────────────────────────────────
# google-token: a short-lived access token for the agent's OWN Google login
# ──────────────────────────────────────────────────────────────────────────────

GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
#: A token with less life left than this is minted again, so a caller that reads the
#: file never holds one that expires mid-call.
GOOGLE_TOKEN_MIN_LIFE = 300


def google_token_path(slug: str) -> Path:
    return CACHE_DIR / "google-token" / f"{slug}.json"


def _mint_google_token(account: str, client: str, *, runner: Runner) -> dict:
    """Exchange the agent's stored gog refresh token for an access token. The refresh
    token passes through a 0600 temp file that is deleted before this returns."""
    import urllib.error
    import urllib.parse
    import urllib.request

    from orchestrator.agent_email import GOG_CONFIG_DIR, gog_client_credentials

    creds_path = gog_client_credentials(GOG_CONFIG_DIR, client)
    if not creds_path:
        raise CredError(f"gog holds no OAuth client '{client}' on this machine — "
                        f"`canopy email preflight --account {account}` says how to set it up")
    tmpdir = tempfile.mkdtemp(prefix="canopy-gtok-")
    exported = os.path.join(tmpdir, "token.json")
    try:
        try:
            r = runner(["gog", "auth", "tokens", "export", account, "--client", client,
                        "--out", exported, "--overwrite", "--no-input"],
                       capture_output=True, text=True, timeout=45)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise CredError(f"could not run gog to read {account}'s Google login: {e}")
        if r.returncode != 0 or not os.path.isfile(exported):
            err = " ".join((r.stderr or r.stdout or "").split())[:300]
            raise CredError(f"{account} has no Google login under client '{client}' on this "
                            f"machine ({err or f'gog exited {r.returncode}'}) — "
                            f"sign it in: `gog login {account} --client {client}`")
        with open(exported, encoding="utf-8") as fh:
            refresh = (json.load(fh).get("refresh_token") or "").strip()
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    if not refresh:
        raise CredError(f"gog's stored login for {account} has no refresh token")
    with open(creds_path, encoding="utf-8") as fh:
        c = json.load(fh)
    c = c.get("installed") or c.get("web") or c
    body = urllib.parse.urlencode({
        "client_id": c.get("client_id", ""), "client_secret": c.get("client_secret", ""),
        "refresh_token": refresh, "grant_type": "refresh_token",
    }).encode()
    try:
        with urllib.request.urlopen(GOOGLE_TOKEN_URL, body, timeout=30) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as e:
        try:
            reason = json.load(e).get("error_description") or ""
        except Exception:  # noqa: BLE001
            reason = ""
        raise CredError(f"Google refused {account}'s login ({e.code} {reason}) — sign it in "
                        f"again: `gog login {account} --client {client}`")
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise CredError(f"could not reach Google to refresh {account}'s login: {e}")
    if not data.get("access_token"):
        raise CredError(f"Google returned no access token for {account}")
    return data


def google_token(slug: str, *, runner: Optional[Runner] = None,
                 now: Optional[float] = None) -> Path:
    """Write a fresh access token for agent ``slug``'s own Google login to
    ~/.canopy/google-token/<slug>.json (0600) and return the path.

    For a tool that should act on Google AS the agent rather than as a shared service
    account (chrome-sales' Drive tools). The login is the one the runner
    already keeps for the agent's mailbox — `gog`, under the client `canopy email client`
    picks — so there is no second credential to provision. A runner turn may only ask for
    its own agent's token (an agent with no Google account gets the one lent to it,
    `lent_google_token`); a person's session may ask for any agent whose login this
    machine holds, as it could already run gog as that agent. The token is reused while
    it has more than GOOGLE_TOKEN_MIN_LIFE seconds left."""
    from orchestrator.agent_email import (AgentEmailError, find_agent_repo,
                                          hosted_only, reconcile_client, resolve_email_identity)

    runner = runner or subprocess.run
    now = time.time() if now is None else now
    session = session_identity()
    if session.kind == "agent-turn" and session.agent != slug:
        raise CredError(f"refused: {session.why}", EXIT_REFUSED)
    out = google_token_path(slug)
    try:
        cached = json.loads(out.read_text(encoding="utf-8"))
        if float(cached.get("expires_at") or 0) - now > GOOGLE_TOKEN_MIN_LIFE:
            return out
    except (OSError, ValueError, AttributeError):
        pass
    try:
        ident = resolve_email_identity(find_agent_repo(slug))
    except AgentEmailError as e:
        raise CredError(f"no Google login known for agent '{slug}': {e}")
    if hosted_only(ident):
        return lent_google_token(slug)[1]
    rec = reconcile_client(ident, runner=runner, apply=False)
    data = _mint_google_token(ident.account, rec.client, runner=runner)
    out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _write_private(out, json.dumps({
        "agent": slug, "account": ident.account,
        "access_token": data["access_token"],
        "expires_at": now + float(data.get("expires_in") or 3600),
        "scope": data.get("scope", ""),
    }))
    return out


# ──────────────────────────────────────────────────────────────────────────────
# google-token --delegated: a Google account a PERSON delegated to the agent
# ──────────────────────────────────────────────────────────────────────────────
#
# canopy-web's `/agents/<slug>/connect/google`: a person lends the agent their own Google
# account. It is a delegated vault entry, `google-delegated-<account>` (a gog token with a
# refresh token), sealed only to the machines that run the agent — a cloud runner, never
# another person's laptop. The RUNNER opens it with its own key and stages only a
# short-lived ACCESS token for the turn (`--runner`); the turn reads that file. The
# refresh token never reaches a file a turn can read.

DELEGATED_GOOGLE_PREFIX = "google-delegated-"
#: The shared vault item holding the OAuth client a delegated token was minted for.
DELEGATED_GOOGLE_CLIENT_ITEM = "gog-oauth-client-web"
#: A staged token with less life than this is not handed to a turn.
DELEGATED_GOOGLE_MIN_LIFE = 60


def delegated_google_token_path(slug: str, account: str) -> Path:
    """~/.canopy/delegated/<slug>/google/<account>.json — the cloud runner's staging path."""
    return CACHE_DIR / "delegated" / slug / "google" / f"{account.strip().lower()}.json"


def _client_pair(raw) -> tuple[str, str]:
    """(client_id, client_secret) out of a client file: Google's download or gog's flat one."""
    try:
        data = json.loads(raw or "")
    except ValueError:
        data = None
    if isinstance(data, dict):
        data = data.get("web") or data.get("installed") or data
    if not isinstance(data, dict) or not data.get("client_id") or not data.get("client_secret"):
        raise CredError(f"this machine cannot read the Google OAuth client ({DELEGATED_GOOGLE_CLIENT_ITEM}) "
                        "from the agent's vault — give it a key to the workspace's shared vault")
    return str(data["client_id"]), str(data["client_secret"])


def _refresh_google(client_id: str, secret: str, refresh: str, account: str, *, post=None) -> dict:
    import urllib.error
    import urllib.parse
    import urllib.request

    form = {"client_id": client_id, "client_secret": secret, "refresh_token": refresh,
            "grant_type": "refresh_token"}
    if post is not None:
        return post(GOOGLE_TOKEN_URL, form)
    try:
        with urllib.request.urlopen(GOOGLE_TOKEN_URL, urllib.parse.urlencode(form).encode(),
                                    timeout=30) as resp:  # noqa: S310 - fixed https endpoint
            return json.load(resp)
    except urllib.error.HTTPError as e:
        try:
            reason = json.load(e).get("error_description") or ""
        except Exception:  # noqa: BLE001
            reason = ""
        raise CredError(f"Google refused {account}'s delegated login ({e.code} {reason}) — its "
                        "person connects it again at the agent's connect/google page")
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise CredError(f"could not reach Google to refresh {account}'s delegated login: {e}")


def stage_delegated_google_token(slug: str, account: str, *, token: Optional[str] = None,
                                 base_url: Optional[str] = None, transport=None, ecdh=None,
                                 post=None, now: Optional[float] = None) -> Path:
    """The RUNNER's half: open the Google account `account` a person delegated to `slug`
    (this machine's own resolve, device proof included), refresh it at Google, and write
    only the access token to `delegated_google_token_path` (0600). A credential that is not
    delegated (withdrawn, its person not an admin) REMOVES the staged file."""
    from orchestrator import cred_resolve
    from orchestrator import vault_zk as zk

    account = account.strip().lower()
    now = time.time() if now is None else now
    out = delegated_google_token_path(slug, account)
    tok = token or os.environ.get("CANOPY_TOKEN", "").strip() or canopy_web.resolve_token(None)
    try:
        body = cred_resolve.resolve(slug, token=tok, refs=[DELEGATED_GOOGLE_CLIENT_ITEM], base_url=base_url,
                                    transport=transport, raw=True, fallback=False,
                                    purpose=cred_resolve.RUNNER_REFRESH) or {}
    except canopy_web.CanopyError as e:
        raise CredError(f"could not resolve '{slug}' as this runner: {str(e)[:300]}")
    agent_id = str(body.get("agent_id") or "")
    name = DELEGATED_GOOGLE_PREFIX + account
    opened, errors = cred_resolve.open_delegated(
        {k: v for k, v in (body.get("delegated") or {}).items() if k == name}, agent_id=agent_id, ecdh=ecdh)
    if name not in opened:
        out.unlink(missing_ok=True)
        why = errors.get(name) or "none is delegated to it that this machine may open"
        raise CredError(f"no Google account {account} delegated to '{slug}' on this machine ({why})", EXIT_REFUSED)
    try:
        gog = json.loads(opened.pop(name))
    except ValueError:
        raise CredError(f"the delegated Google account {account} is not a gog token")
    if isinstance(gog, dict) and gog.get("session"):
        # Lent for a session: the sealed value IS the access token, with Google's own end.
        # Nothing to refresh; past its end it is dead everywhere, so stage nothing.
        expires_at = float(gog.get("expires_at") or 0)
        if str(gog.get("email") or "").strip().lower() != account or not gog.get("access_token"):
            raise CredError(f"the delegated Google session for {account} is not for that account")
        if expires_at - now < DELEGATED_GOOGLE_MIN_LIFE:
            out.unlink(missing_ok=True)
            raise CredError(f"{account}'s Google session for '{slug}' has ended — its person starts a new "
                            "one from the page that asked for it", EXIT_REFUSED)
        out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        _write_private(out, json.dumps({
            "agent": slug, "account": account, "delegated": True, "session": True,
            "access_token": gog["access_token"], "expires_at": expires_at,
            "scope": " ".join(gog.get("scopes") or []),
        }))
        gog = ""  # noqa: F841
        return out
    refresh = str(gog.get("refresh_token") or "")
    if not refresh or str(gog.get("email") or "").strip().lower() != account:
        raise CredError(f"the delegated Google credential for {account} has no refresh token for that account")
    try:
        layered = cred_resolve.merge_vault_layers(slug, body, ecdh=ecdh)
    except cred_resolve.ZkUnlockError as e:
        raise CredError(f"could not open '{slug}'s vault for the Google OAuth client: {e}")
    raw = (layered.get("values") or {}).get(DELEGATED_GOOGLE_CLIENT_ITEM)
    if zk.is_zk_value(raw) or zk.is_sealed_value(raw):
        try:
            own = cred_resolve.open_zk(slug, {**body, "vaults": [], "delegated": None}, agent_id=agent_id,
                                       ecdh=ecdh)
            cred_resolve.require_opened(own, DELEGATED_GOOGLE_CLIENT_ITEM)
            raw = (own.get("values") or {}).get(DELEGATED_GOOGLE_CLIENT_ITEM)
        except cred_resolve.ZkUnlockError as e:
            raise CredError(f"could not open the Google OAuth client in '{slug}'s vault: {e}")
    client_id, secret = _client_pair(raw)
    data = _refresh_google(client_id, secret, refresh, account, post=post)
    refresh = gog = ""  # noqa: F841 — drop our references
    if not data.get("access_token"):
        raise CredError(f"Google returned no access token for {account}")
    out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    staged = {
        "agent": slug, "account": account, "delegated": True,
        "access_token": data["access_token"],
        "expires_at": now + float(data.get("expires_in") or 3600),
        "scope": data.get("scope", ""),
    }
    if data.get("id_token"):
        # Google's signed identity for the account (the `openid` scope), as short-lived as the
        # access token. canopy-web signs in with one ONLY an adopted test account (its Google
        # ID-token sign-in, `/accounts/google/login/token/`): how an agent signs in as its test
        # account with Google. For anyone else canopy-web refuses it.
        staged["id_token"] = data["id_token"]
    _write_private(out, json.dumps(staged))
    return out


def lent_google_token(slug: str) -> tuple[str, Path]:
    """`(account, path of its access token)` for an agent with no Google account of its own: the one
    account lent to it for this turn. Refused when there is none, and when there are several, which
    are named rather than guessed between."""
    given = [a.strip().lower() for a in os.environ.get("CANOPY_DELEGATED_GOOGLE", "").split(",") if a.strip()]
    if len(given) != 1:
        raise CredError(
            (f"'{slug}' has no Google account of its own, and several are lent to it ({', '.join(given)}): say which "
             "with --delegated <account>") if given else
            (f"'{slug}' has no Google account of its own and none is lent to it for this turn. Its person can lend "
             f"one, theirs or another agent's they own, at /w/<workspace>/agents/{slug}/connect/google"),
            EXIT_REFUSED)
    return given[0], delegated_google_token(slug, given[0])


def delegated_google_token(slug: str, account: str, *, now: Optional[float] = None) -> Path:
    """The TURN's half: the path of the access token the runner staged for `account`,
    refused when there is none or it is about to lapse (the runner keeps it fresh while a
    turn runs). A runner turn may ask only for its own agent."""
    now = time.time() if now is None else now
    session = session_identity()
    if session.kind == "agent-turn" and session.agent != slug:
        raise CredError(f"refused: {session.why}", EXIT_REFUSED)
    out = delegated_google_token_path(slug, account)
    try:
        staged = json.loads(out.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        staged = None
    given = [a.strip().lower() for a in os.environ.get("CANOPY_DELEGATED_GOOGLE", "").split(",")
             if a.strip()]
    if (not isinstance(staged, dict) or not staged.get("access_token")) \
            and account.strip().lower() not in given:
        # An account nobody delegated is the person's choice, not a broken login: the agent
        # tells the person how to connect it (or works from what is shared with its own
        # account), so this wording stays clear of credential_guard's CREDENTIAL_FAILURE,
        # which ends the turn. A delegated account the runner failed to stage (below) does.
        raise CredError(
            f"the Google account {account.strip().lower()} is not delegated to '{slug}' for this "
            f"turn (delegated: {', '.join(given) or 'none'}). Tell its person they can connect it "
            f"at /w/<workspace>/agents/{slug}/connect/google, or ask them to share the file with "
            f"'{slug}' itself.",
            EXIT_REFUSED)
    if not isinstance(staged, dict) or not staged.get("access_token"):
        raise CredError(
            f"no access token for the Google account {account.strip().lower()} delegated to '{slug}' is "
            "staged on this machine. Only a cloud runner that runs the agent (or its person's own runner) "
            f"holds it, and stages it for each turn of '{slug}' ($CANOPY_DELEGATED_GOOGLE lists the "
            "accounts). Its person connects one at /w/<workspace>/agents/<slug>/connect/google.",
            EXIT_REFUSED)
    if float(staged.get("expires_at") or 0) - now < DELEGATED_GOOGLE_MIN_LIFE:
        raise CredError(f"the staged token for {account} has expired and the runner has not refreshed "
                        "it — retry in a minute; if it persists the runner says why in its log")
    return out


# ──────────────────────────────────────────────────────────────────────────────
# connection-token: a short-lived access token from one of canopy-web's connections
# (any provider canopy-web lists). `salesforce-token` is its alias.
# ──────────────────────────────────────────────────────────────────────────────

#: A staged/cached connection token is not handed out inside this many seconds of expiry.
CONNECTION_MIN_LIFE = 300
#: One call to canopy-web while opening a connection; well inside the 60 s refresh lease.
CONNECTION_CALL_TIMEOUT = 15
#: A provider key as canopy-web names it (`salesforce`): it becomes a file name and a URL segment.
_PROVIDER_KEY = re.compile(r"[a-z][a-z0-9_-]{0,39}")


#: A workspace slug: it becomes part of a file name and a query value.
_WORKSPACE_SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


def _workspace_slug(workspace: str) -> str:
    if not _WORKSPACE_SLUG.fullmatch(workspace or ""):
        raise CredError(f"{workspace!r} is not a workspace slug", EXIT_USAGE)
    return workspace


def _provider_key(provider: str) -> str:
    if not _PROVIDER_KEY.fullmatch(provider or ""):
        raise CredError(f"{provider!r} is not a provider key (e.g. salesforce)", EXIT_USAGE)
    return provider


def connection_token_path(provider: str, slug: str = "", workspace: str = "") -> Path:
    """~/.canopy/connections/<provider>.json (a person's; <provider>@<workspace>.json when a workspace
    is named), or .../<slug>/<provider>.json (a turn's)."""
    base = CACHE_DIR / "connections"
    name = f"{_provider_key(provider)}{'@' + _workspace_slug(workspace) if workspace else ''}.json"
    return (base / slug / name) if slug else (base / name)


def _epoch(value) -> float:
    """`expires_at` as epoch seconds: canopy-web sends ISO 8601; a number passes through."""
    if isinstance(value, (int, float)):
        return float(value)
    from datetime import UTC, datetime
    dt = datetime.fromisoformat(str(value).strip())
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def _problem(e: Exception) -> dict:
    """The problem+json body inside a CanopyError ("POST /p -> 409: {...}"), or {}."""
    text = str(e)
    _, _, tail = text.partition(": ")
    try:
        body = json.loads(tail.strip())
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _status_of(e: Exception) -> int:
    m = re.search(r"-> (\d{3})", str(e))
    return int(m.group(1)) if m else 0


def _usable(path: Path, now: float) -> bool:
    try:
        staged = json.loads(path.read_text(encoding="utf-8"))
        return bool(staged.get("access_token")) and _epoch(staged["expires_at"]) - now >= CONNECTION_MIN_LIFE
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def _write_connection_token(path: Path, body: dict) -> Path:
    try:
        staged = {"access_token": body["access_token"], "instance_url": body.get("instance_url") or "",
                  "expires_at": _epoch(body["expires_at"]), "account_label": body.get("account_label", "")}
    except (KeyError, ValueError, TypeError):
        raise CredError("canopy-web answered with a token this CLI cannot read") from None
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(path.parent, 0o700)
    _write_private(path, json.dumps(staged))
    return path


def _error_code(e: Exception) -> str:
    """The problem's `error`, also when CanopyError's 400-character cut broke its JSON."""
    code = _problem(e).get("error")
    if isinstance(code, str):
        return code
    m = re.search(r'"error"\s*:\s*"([a-z_]+)"', str(e))
    return m.group(1) if m else ""


#: This connection is not for this box: the runner stays silent.
_RUNNER_SILENT = ("not_connected", "revoking")
#: A person is told what to do about it (contract §0.7: exit 2, the sentence and the command).
_PERSON_REFUSED = ("not_connected", "waiting", "revoking", "needs_reconnect", "not_on_my_computers",
                   "machine_not_enrolled", "device_proof_required")
ENROLL_COMMAND = "canopy vault device --enroll"


def _refusal(e: Exception, *, runner: bool, provider: str = "<provider>") -> CredError:
    """A canopy-web refusal as a CredError: its detail, then where to connect when it says.
    Never a token. In runner mode `not_connected` and `revoking` are exit 3 (the runner stays
    silent) and `waiting` exit 4 (silent too, and it tries again during the turn)."""
    body = _problem(e)
    code = _error_code(e)
    detail = str(body.get("detail") or body.get("title") or str(e)[:300])
    if runner and _status_of(e) == 409 and code in _RUNNER_SILENT:
        return CredError(detail, EXIT_REFUSED)
    if runner and _status_of(e) == 409 and code == "waiting":
        return CredError(detail, EXIT_WAITING)
    if _status_of(e) == 409 and code == "ambiguous" and body.get("workspaces"):
        spaces = [str(w) for w in body["workspaces"]]
        detail += (f"\nYou hold this connection in several workspaces: {', '.join(spaces)}."
                   f"\nRe-run with --workspace, e.g. `canopy cred connection-token {provider} "
                   f"--workspace {spaces[0]}`.")
    if body.get("connect_url"):
        detail += f"\nConnect it in canopy-web: {body['connect_url']}"
    if not runner and code in _PERSON_REFUSED:
        if code in ("machine_not_enrolled", "device_proof_required") and ENROLL_COMMAND not in detail:
            detail += f"\nEnroll this computer: {ENROLL_COMMAND}"
        return CredError(detail, EXIT_USAGE)
    return CredError(detail)


def _machine_ecdh(*, person: bool):
    """This machine's ECDH key: what the envelopes are sealed to. Never creates one."""
    from orchestrator import device_key
    try:
        ecdh = device_key.load_ecdh()
    except device_key.DeviceKeyError as e:
        raise CredError(f"this machine's key could not be opened: {e}") from None
    if ecdh is None and person:
        raise CredError(f"This computer holds no device key, so it cannot open a connection. Enroll it: "
                        f"{ENROLL_COMMAND}", EXIT_USAGE)
    if ecdh is None:
        raise CredError("this box holds no device key, so it cannot open a connection")
    return ecdh


def _machine_call(token: str):
    """canopy-web as this machine: `token`, a fresh device proof per request (each is
    single-use and names its method and URL), and a timeout, because a hung call must not
    outlive a refresh lease."""
    from orchestrator import device_key
    transport = _timeout_transport(CONNECTION_CALL_TIMEOUT)

    def call(method: str, path: str, body=None) -> dict:
        url = canopy_web.resolve_base_url(None) + path
        return canopy_web.call(method, path, body, token=token, transport=transport,
                               headers=device_key.proof_headers(method, url))
    return call


def _machine_token(paths, provider: str, call, *, runner: bool, min_life: int, refresh: bool,
                   agent_slug: Optional[str] = None) -> dict:
    """`connections.access.access_token` for this machine, its refusals as CredErrors. Only
    the cloud runner stages with `--runner`, so `runner` is a box that re-seals for machines
    still waiting; a person's computer never does."""
    from orchestrator import vault_zk_cli
    from orchestrator.connections import access, trust

    ecdh = _machine_ecdh(person=not runner)
    try:
        pins = vault_zk_cli.load_pins(trust.PINS_FILE)
    except vault_zk_cli.ZkCliError as e:
        raise CredError(str(e)) from None
    try:
        return access.access_token(paths, provider=provider, min_life=min_life, call=call, ecdh=ecdh, pins=pins,
                                   agent_slug=agent_slug, reseals_for_others=runner, refresh=refresh)
    except canopy_web.CanopyError as e:
        raise _refusal(e, runner=runner, provider=provider) from None
    except (OSError, ValueError) as e:
        raise CredError(f"could not reach canopy-web ({type(e).__name__})") from None


def connection_token(provider: str, *, now: Optional[float] = None, refresh: bool = False,
                     workspace: str = "") -> Path:
    """A PERSON's own token, opened on this enrolled computer with their PAT and its device proof
    (`connections.access`), written 0600 to ~/.canopy/connections/<provider>.json and reused until
    5 minutes before it lapses. `refresh` skips the file and asks for a new token. `workspace` picks
    the connection held in that workspace (`?workspace=`) and caches to <provider>@<workspace>.json."""
    from orchestrator.connections import access

    provider = _provider_key(provider)
    workspace = _workspace_slug(workspace) if workspace else ""
    now = time.time() if now is None else now
    session = session_identity()
    if session.kind == "agent-turn":
        raise CredError(f"refused: this is an agent turn, which never holds a person's {provider} token. "
                        f"Ask for the agent's own with `canopy cred connection-token {provider} --agent "
                        f"{session.agent or '<slug>'}`.", EXIT_REFUSED)
    out = connection_token_path(provider, workspace=workspace)
    if not refresh and _usable(out, now):
        return out
    query = f"?workspace={quote(workspace, safe='')}" if workspace else ""
    paths = access.Paths(material=f"/api/me/connections/{provider}/material{query}",
                         lease="/api/me/connections/{id}/refresh-lease",
                         sealed="/api/me/connections/{id}/sealed",
                         reconnect="/api/me/connections/{id}/reconnect-required")
    body = _machine_token(paths, provider, _machine_call(_human_token()), runner=False,
                          min_life=CONNECTION_MIN_LIFE, refresh=refresh)
    return _write_connection_token(out, body)


def _runner_bearer(token: Optional[str]) -> str:
    tok = token or os.environ.get("CANOPY_TOKEN", "").strip()
    if tok:
        return tok
    from orchestrator import runner_session
    return runner_session.token(canopy_web.resolve_base_url(None))


def stage_connection_token(provider: str, slug: str, runner_id: str, turn_id: str, *,
                           token: Optional[str] = None, min_life: Optional[int] = None,
                           refresh: bool = False) -> Path:
    """The RUNNER's half: with its bearer (CANOPY_TOKEN, else this box's runner token) and its device
    proof, open the `provider` connection `slug` uses (`connections.access`) and write the access
    token 0600 to ~/.canopy/connections/<slug>/<provider>.json. `min_life` (seconds): a token that
    lapses sooner, before the runner's next re-stage, is refreshed here; `refresh` forces a new one.
    Exit 3 when the agent has no such connection (the runner treats that as silent), exit 4 while
    no copy has reached this box yet (`waiting`: the runner tries again during the turn)."""
    from orchestrator.connections import access

    provider = _provider_key(provider)
    tok = _runner_bearer(token)
    if not tok:
        raise CredError("--runner needs the runner's bearer in $CANOPY_TOKEN", EXIT_USAGE)
    if not runner_id or not turn_id:
        raise CredError("--runner needs --runner-id and --turn", EXIT_USAGE)
    box = f"/api/harness/runners/{runner_id}"
    paths = access.Paths(material=f"{box}/turns/{turn_id}/connections/{provider}",
                         lease=box + "/connections/{id}/refresh-lease",
                         sealed=box + "/connections/{id}/sealed",
                         reconnect=box + "/connections/{id}/reconnect-required")
    body = _machine_token(paths, provider, _machine_call(tok), runner=True, refresh=refresh, agent_slug=slug,
                          min_life=CONNECTION_MIN_LIFE if min_life is None else min_life)
    return _write_connection_token(connection_token_path(provider, slug), body)


def staged_connection_token(provider: str, slug: str, *, now: Optional[float] = None) -> Path:
    """The TURN's half: the path of the `provider` token the runner staged for `slug`. No network."""
    provider = _provider_key(provider)
    now = time.time() if now is None else now
    session = session_identity()
    if session.kind == "agent-turn" and session.agent != slug:
        raise CredError(f"refused: {session.why}", EXIT_REFUSED)
    out = connection_token_path(provider, slug)
    if not _usable(out, now):
        raise CredError(f"no {provider} token staged for {slug}: this agent has no {provider} connection, "
                        "or this runner does not stage one")
    return out


def _staged_for_mcp(provider: str, slug: str, *, now: Optional[float] = None) -> dict:
    """The staged token file as an MCP server may use it: never a turn's temporary token (the runner marks it;
    MCP servers are offered only for an agent's own or lent connection, whose tool classes were decided for it)."""
    path = staged_connection_token(provider, slug, now=now)
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
        body["access_token"]
    except (OSError, ValueError, KeyError, TypeError):
        raise CredError(f"the staged {provider} token for {slug} cannot be read") from None
    if body.get("temporary"):
        raise CredError(f"the staged {provider} token for {slug} is a turn's temporary one, not for MCP servers")
    return body


def mcp_headers(provider: str, slug: str, expect_account: str, *, now: Optional[float] = None) -> dict:
    """The TURN's harness asking for its bearer (`--mcp-headers`, a Claude Code `headersHelper`): the staged
    token as `{"Authorization": "Bearer …"}`, only while it is still `expect_account`'s (the account the turn's
    tool classes were decided for; another turn of the agent may have staged another). No network; the runner
    keeps the file fresh, and Claude Code runs the helper again after a 401."""
    body = _staged_for_mcp(provider, slug, now=now)
    if (body.get("account_label") or "") != expect_account:
        raise CredError(f"the staged {provider} token for {slug} is no longer the account this server was given")
    return {"Authorization": f"Bearer {body['access_token']}"}


MCP_LIST_TIMEOUT = 10


def _live_tool_names(url: str) -> Optional[list]:
    """The tool names an MCP server answers `tools/list` with now (no credential needed), else None."""
    import urllib.request
    req = urllib.request.Request(url, method="POST", data=json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).encode(),
        headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
    try:
        with urllib.request.urlopen(req, timeout=MCP_LIST_TIMEOUT) as resp:  # noqa: S310 — https only (mcp_config)
            text = resp.read().decode("utf-8", "replace")
            if (resp.headers.get("Content-Type") or "").startswith("text/event-stream"):
                text = next((ln[5:].strip() for ln in text.splitlines() if ln.startswith("data:")), "{}")
        tools = (json.loads(text).get("result") or {}).get("tools")
        if not isinstance(tools, list):
            return None
        return [t.get("name") if isinstance(t, dict) else None for t in tools]
    except Exception:  # noqa: BLE001 — any failure leaves the server out
        return None


def mcp_config_path(slug: str, turn_id: str) -> Path:
    return CACHE_DIR / "mcp" / slug / f"{turn_id}.json"


def stage_mcp_config(slug: str, runner_id: str, turn_id: str, staged: list, *, token: Optional[str] = None,
                     transport=None, live_tools=None) -> dict:
    """The RUNNER's half: read the turn's connection MCP manifest from canopy-web (generated there from its one
    model) and render Claude Code's config for the providers whose token is `staged` on this box
    (`connections.mcp_config.render_claude`). Writes the config 0600 to ~/.canopy/mcp/<slug>/<turn>.json and
    answers `{"config": path or "", "disallowed": [...], "servers": [...]}`; no server, no file. A canopy-web
    without the route (404) is no server."""
    from orchestrator.connections import mcp_config

    tok = _runner_bearer(token)
    if not tok:
        raise CredError("--runner needs the runner's bearer in $CANOPY_TOKEN", EXIT_USAGE)
    if not runner_id or not turn_id:
        raise CredError("--runner needs --runner-id and --turn", EXIT_USAGE)
    try:
        manifest = canopy_web.call("GET", f"/api/harness/runners/{runner_id}/turns/{turn_id}/connections/mcp",
                                   token=tok, transport=transport or _timeout_transport(CONNECTION_CALL_TIMEOUT))
    except canopy_web.CanopyError as e:
        if _status_of(e) == 404:
            return {"config": "", "disallowed": [], "servers": []}
        raise CredError(f"could not read this turn's MCP servers: {e}") from None
    accounts = {}
    for provider in staged:
        try:
            accounts[provider] = _staged_for_mcp(provider, slug).get("account_label") or ""
        except CredError:
            continue
    config, disallowed = mcp_config.render_claude(manifest, slug, accounts, live_tools=live_tools or _live_tool_names)
    if not config["mcpServers"]:
        return {"config": "", "disallowed": [], "servers": []}
    out = mcp_config_path(slug, turn_id)
    out.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(out.parent, 0o700)
    _write_private(out, json.dumps(config))
    return {"config": str(out), "disallowed": disallowed, "servers": sorted(config["mcpServers"])}


# ──────────────────────────────────────────────────────────────────────────────
# CLI
# ──────────────────────────────────────────────────────────────────────────────

AGENT_OPT = click.option("--agent", "agent", default=None,
                         help="Agent slug. Default: this session's agent "
                              "($CANOPY_AGENT_SLUG / $CANOPY_AGENT, the dispatched turn, "
                              "or the cwd's agent repo).")


@click.group("cred")
def cred_group():
    """Session identity: may this session act as an agent, and its credentials if so.

    Exit codes: 0 allowed · 1 error · 2 no agent named/detectable · 3 refused ·
    4 undetermined. See docs/architecture/session-identity.md."""


@cred_group.command("check")
@AGENT_OPT
@click.option("--refresh", is_flag=True, help="Ignore the 10-minute verdict cache.")
@click.option("--json", "as_json", is_flag=True, help="Print the verdict as JSON on stdout.")
def check_cmd(agent, refresh, as_json):
    """Exit 0 if this session may act as the agent; else exit 3 with what access to get."""
    slug = _require_agent(agent)
    try:
        v = decide(slug, refresh=refresh)
    except CredError:
        raise
    except Exception as e:  # noqa: BLE001 — "can't tell" is never "yes"
        msg = f"could not decide whether this session may act as '{slug}': {e}"
        if as_json:
            click.echo(json.dumps({"agent": slug, "allowed": False, "exit_code": EXIT_UNDETERMINED,
                                   "message": msg}))
        raise CredError(msg, EXIT_UNDETERMINED)
    if as_json:
        click.echo(json.dumps(v.as_dict(), sort_keys=True))
    for n in v.notes:
        click.echo(f"[canopy cred] note: {n}", err=True)
    if not v.allowed:
        click.echo(v.message, err=True)
        sys.exit(EXIT_REFUSED)
    if not as_json:
        click.echo(f"ok: this session may act as '{slug}' — {v.reason}")


@cred_group.command("env")
@AGENT_OPT
@click.option("--slug", "slug_opt", default=None, help="Same as --agent.")
@click.option("--refresh", is_flag=True, help="Re-resolve even if ~/.<agent>/.env exists.")
@click.option("--out", "out", default=None, type=click.Path(dir_okay=False),
              help="Resolve in memory and write the env to THIS file (0600) instead of "
                   "~/.<agent>/.env; refused outside $CANOPY_TURN_ENV_ROOT when that is set. "
                   "Prints the path.")
@click.option("--print-json", "print_json", is_flag=True,
              help="With --runner: resolve in memory and print {agent, source, values} — plus "
                   "delegated when the resolve returned it, and not_handed (names and reasons) — "
                   "as JSON on stdout (on_use: the names a turn's environment must not hold), for a runner's in-memory cache. Writes nothing.")
@click.option("--runner", "runner_mode", is_flag=True,
              help="Resolve as a RUNNER (its token, CANOPY_TOKEN; the clone under "
                   "--agent-root), as `canopy agent prepare --runner` does.")
@click.option("--agent-root", default=lambda: os.environ.get("AGENT_ROOT", "/opt/agents"),
              show_default="$AGENT_ROOT or /opt/agents",
              help="Where agents are cloned (--runner).")
def env_cmd(agent, slug_opt, refresh, out, print_json, runner_mode, agent_root):
    """Ensure ~/.<agent>/.env exists (resolving it only when missing or --refresh) and
    print its path. Never prints a value.

    With --out or --print-json nothing persistent is written: the values are resolved in
    memory (a runner's per-turn env, `--runner`) and handed over once."""
    if agent and slug_opt and agent != slug_opt:
        raise CredError("--agent and --slug disagree", EXIT_USAGE)
    slug = _require_agent(agent or slug_opt)
    if out and print_json:
        raise CredError("pass --out or --print-json, not both", EXIT_USAGE)
    if not (out or print_json):
        if runner_mode:
            raise CredError("--runner needs --out or --print-json (a runner writes no "
                            "~/.<agent>/.env)", EXIT_USAGE)
        path, how = ensure_env(slug, refresh=refresh)
        click.echo(f"[canopy cred] {slug}: {how}", err=True)
        click.echo(str(path))
        return
    if print_json and not runner_mode:
        raise CredError("--print-json is for a runner's in-memory cache: it needs --runner "
                        "(a session runs commands with its env through `canopy cred exec`)",
                        EXIT_USAGE)
    if out:
        confine_out(Path(out))   # refuse before resolving anything
    if print_json:   # --runner is required above
        values, how, extras = runner_env_bundle(slug, agent_root=Path(agent_root))
        usable, _ = env_values(values)
        # `on_use`: the runner hands these to a turn in a file of their own, not its environment.
        on_use = sorted(set(usable) - set(_for_a_session(usable)))
        click.echo(json.dumps({**extras, "agent": slug, "source": how, "values": usable,
                               **({"on_use": on_use} if on_use else {})}, sort_keys=True))
        return
    if runner_mode:
        values, how = runner_env_values(slug, agent_root=Path(agent_root))
    else:
        values, how = exec_env(slug)
    n = write_env_out(Path(out), values, slug)
    click.echo(f"[canopy cred] {slug}: {n} var(s) from {how} → {out} (0600)", err=True)
    click.echo(str(confine_out(Path(out))))


@cred_group.command("refresh")
@AGENT_OPT
def refresh_cmd(agent):
    """Re-resolve ~/.<agent>/.env (after rotation, or when a caller hit an auth failure)."""
    slug = _require_agent(agent)
    _cache_drop(slug)
    path, how = ensure_env(slug, refresh=True)
    click.echo(f"[canopy cred] {slug}: {how}", err=True)
    click.echo(str(path))


@cred_group.command("sync")
@AGENT_OPT
@click.option("--ttl", type=float, default=SYNC_TTL, show_default=True,
              help="Seconds between checks for this agent.")
def sync_cmd(agent, ttl):
    """Re-write ~/.<agent>/.env from its Canopy vault IF the values changed.

    Cheap enough for every session start: throttled per agent; re-written from canopy-web
    when the values' fingerprint moved. Never prints a value; a failure keeps the existing file and exits 1 with the reason."""
    slug = _require_agent(agent)
    try:
        click.echo(f"[canopy cred] {slug}: {sync_env(slug, ttl=ttl)}", err=True)
    except CredError as e:
        # The reason on stderr and a non-zero exit, so a caller (a runner's claim) can say
        # why its turns run on the last good file.
        click.echo(f"[canopy cred] {slug}: {e}", err=True)
        raise SystemExit(1)


#: What a held token is called, by how canopy-web labels the ones it issues for something.
_ISSUED_FOR = (("(turn-scoped)", "this turn's own login (turn-scoped)"),
               ("(session-scoped)", "this session's own login (session-scoped)"),
               ("(signed by its device key)", "this machine's login for the agent (12 hours)"))
#: Tokens that are not on anyone's list of tokens, and what ends each.
_NOT_LISTED = {"cct_": "this conversation's caller token: it ends with the conversation",
               "cact_": "permission to act as a person: `canopy act-as stop` ends it",
               "crt_": "this runner's own token: it ends within the hour"}


@cred_group.command("revoke-current")
def revoke_current_cmd():
    """Your canopy token leaked: end it now, whichever kind it is. No other token is touched.

    It ends the token in this session's $CANOPY_WEB_PAT, else the one its canopy commands act with, checks that
    it is dead, and says which kind it was. It makes no new one: a turn or session whose own login
    this was has no canopy access after it, so do it last if you still have something to save there."""
    import uuid

    kept = "nothing was revoked"
    held = os.environ.get("CANOPY_WEB_PAT", "").strip()
    try:
        acting = canopy_web.resolve_token(None)
    except RuntimeError as e:
        if not held or held == canopy_web._operator_token():
            raise CredError(f"{kept}: {e}") from None
        acting = held
    from orchestrator import private_runner_session

    if not held or private_runner_session.in_local_turn():      # a local turn acts as its person, whatever the env holds
        held = acting
    for prefix, what in _NOT_LISTED.items():
        if held.startswith(prefix):
            raise CredError(f"{kept}: what this session holds is {what}")
    base = canopy_web.resolve_base_url(None)
    # canopy-web lists each token with the client that last used it. A name used once, on this request alone, is how the
    # list says which of them this one is: a label or a time could be another token's too.
    once = f"canopy-revoke-current/{uuid.uuid4().hex}"

    def ask(method: str, path: str):
        return canopy_web.urllib_transport(method, base + path, {
            **canopy_web.provenance_headers(), "User-Agent": once, "Authorization": f"Bearer {held}"}, None)

    try:
        status, text = ask("GET", "/api/tokens/")
        if status == 401:
            click.echo("canopy-web already refuses this token (401): there is nothing to revoke")
            return
        rows = json.loads(text) if status == 200 else []
        mine = [row for row in rows if row.get("last_used_client") == once]
        if len(mine) != 1:
            raise CredError(f"{kept}: canopy-web did not say which token this is (HTTP {status}{': ' + text[:200] if status != 200 else ''})")
        [row] = mine
        kind = next((words for ending, words in _ISSUED_FOR if str(row["label"]).endswith(ending)),
                    "a stored, long-lived login (a PAT), so everything else that uses it is cut off too")
        status, text = ask("DELETE", f"/api/tokens/{row['id']}/")
        after, _ = ask("GET", canopy_web.ME_PATH)
    except (OSError, ValueError) as e:
        raise CredError(f"could not finish, so take the token as still working and run this again: {e}") from None
    if after != 401:
        raise CredError(f"the token still works (HTTP {after}): canopy-web answered the revocation with {status} {text[:200]}")
    click.echo(f"revoked: token {row['id']}, \"{row['label']}\". It was {kind}.\ncanopy-web now refuses it (401).")
    if acting != held:
        click.echo("This session's canopy commands act with another login, which was not touched. If that one leaked as "
                   "well: env -u CANOPY_WEB_PAT canopy cred revoke-current")


@cred_group.command("exec", context_settings={"ignore_unknown_options": True,
                                               "allow_interspersed_args": False})
@AGENT_OPT
@click.option("--ref", "refs", multiple=True,
              help="Only this variable (repeatable). Default: all of the agent's.")
@click.argument("cmd", nargs=-1, required=True, type=click.UNPROCESSED)
def exec_cmd(agent, refs, cmd):
    """Run CMD with the agent's credentials in ITS environment only.

    `canopy cred exec [--agent X] [--ref NAME …] -- <cmd> [args…]`. Resolves from the
    Canopy vault (canopy-web) under the same rules as `cred check` — a runner turn only as
    its own agent — and writes nothing:
    no ~/.X/.env, nothing into this session's environment. A value with line breaks
    (a PEM key) arrives as stored, on every runner. Exits with CMD's status."""
    slug = _require_agent(agent)
    values, how = exec_env(slug, refs=list(refs) or None)
    click.echo(f"[canopy cred] {slug}: {len(values)} var(s) from {how} → child only", err=True)
    try:
        rc = subprocess.call(list(cmd), env={**os.environ, **values})
    except FileNotFoundError:
        raise CredError(f"no such command: {cmd[0]}", 127)
    finally:
        values = {}  # noqa: F841 — drop our only reference
    sys.exit(rc)


@cred_group.command("google-token")
@AGENT_OPT
@click.option("--delegated", "delegated", default="", metavar="ACCOUNT",
              help="A Google account a PERSON delegated to the agent (you@gmail.com), instead of "
                   "the agent's own login: the path of the access token the runner staged for it.")
@click.option("--runner", "runner_mode", is_flag=True,
              help="With --delegated: as the RUNNER (its token, CANOPY_TOKEN, and device proof), "
                   "open the delegated account, refresh it at Google and stage the access token.")
def google_token_cmd(agent, delegated, runner_mode):
    """Write a short-lived access token for the agent's OWN Google login and print the
    file's path (never the token): ~/.canopy/google-token/<agent>.json, mode 0600, with
    `access_token`, `expires_at` (epoch seconds) and `account`.

    For tools that should act on Google as the agent instead of a shared service account.
    Reuses the file while it has 5+ minutes left. A runner turn may only ask for its own
    agent. An agent with no Google account of its own gets the one account lent to it.

    `--delegated ACCOUNT`: a Google account a person lent the agent (canopy-web's
    connect/google page). In a turn on a runner that holds it, prints the path of the
    access token the runner staged — ~/.canopy/delegated/<agent>/google/<account>.json —
    for `gog --access-token "$(jq -r .access_token "$(canopy cred google-token --delegated
    ACCOUNT)")" …`. The refresh token stays with the runner."""
    slug = _require_agent(agent)
    if runner_mode and not delegated:
        raise CredError("--runner stages a delegated account: pass --delegated ACCOUNT", EXIT_USAGE)
    if delegated and runner_mode:
        click.echo(str(stage_delegated_google_token(slug, delegated)))
    elif delegated:
        click.echo(str(delegated_google_token(slug, delegated)))
    else:
        click.echo(str(google_token(slug)))


def _connection_token_options(f):
    for opt in reversed((
        click.option("--agent", "agent", default=None, help="Agent slug: read the token the runner staged for it."),
        click.option("--runner", "runner_mode", is_flag=True,
                     help="As the RUNNER (bearer in $CANOPY_TOKEN): stage the agent's token for one turn."),
        click.option("--runner-id", "runner_id", default="", help="With --runner: this runner's id."),
        click.option("--turn", "turn", default="", help="With --runner: the turn's id."),
        click.option("--min-life", "min_life", type=click.IntRange(0, 3600), default=None,
                     help="With --runner: seconds the token must still live, else this box refreshes it."),
        click.option("--refresh", "refresh", is_flag=True,
                     help="Ignore any stored token and refresh on this machine (after the provider answered 401)."),
        click.option("--workspace", "workspace", default=None,
                     help="Your connection held in this workspace (slug); needed when you hold the provider "
                          "in several. Your own token only: not with --agent / --runner."),
    )):
        f = opt(f)
    return f


def _connection_token_cmd(provider, agent, runner_mode, runner_id, turn, min_life, refresh,
                          workspace=None) -> None:
    if workspace is not None and (runner_mode or agent):
        raise CredError("--workspace picks YOUR connection: it does not apply with --agent or --runner "
                        "(an agent's connection is its own)", EXIT_USAGE)
    if runner_mode:
        click.echo(str(stage_connection_token(provider, _require_agent(agent), runner_id, turn,
                                              min_life=min_life, refresh=refresh)))
        return
    if min_life is not None:
        raise CredError("--min-life applies only with --runner", EXIT_USAGE)
    if agent:
        if refresh:
            raise CredError("--refresh does not apply with --agent: the runner re-stages that token", EXIT_USAGE)
        click.echo(str(staged_connection_token(provider, _require_agent(agent))))
    else:
        click.echo(str(connection_token(provider, refresh=refresh, workspace=workspace or "")))


@cred_group.command("connection-token")
@click.argument("provider")
@_connection_token_options
@click.option("--mcp-headers", "mcp_headers_mode", is_flag=True,
              help="With --agent and --expect-account, for a harness's MCP headers helper only: print the staged "
                   'token as {"Authorization": "Bearer …"} JSON. Refused on a terminal.')
@click.option("--expect-account", "expect_account", default=None,
              help="With --mcp-headers: the account the server was given; refused if the staged token is another's.")
def connection_token_cmd(provider, agent, runner_mode, runner_id, turn, min_life, refresh, workspace,
                         mcp_headers_mode, expect_account):
    """Print the path of a short-lived access token file for a canopy-web connection (never the
    token): {access_token, instance_url, expires_at, account_label}, mode 0600. PROVIDER is the
    connection's key, e.g. `salesforce`.

    No flags: YOUR connection (connect it in canopy-web Settings) ->
    ~/.canopy/connections/PROVIDER.json, reused until 5 minutes before it lapses (`--refresh` skips
    the file). `--workspace W` picks the connection you hold in workspace W (needed when you hold
    PROVIDER in several; cached as PROVIDER@W.json; refused with --agent / --runner). `--agent X` in a turn: the file the runner staged for X,
    ~/.canopy/connections/X/PROVIDER.json (no network). `--runner --agent X --runner-id R --turn T`:
    the runner stages it (`--min-life S`: the life it must have left, else this box refreshes it;
    `--refresh` forces a new token); exit 3 when X has no PROVIDER connection, exit 4 while no copy
    has reached this box yet (try again this turn). The token is opened
    and refreshed on this machine; canopy-web holds only sealed envelopes, so a person's computer
    must be enrolled (`canopy vault device --enroll`) with Use on my computers turned on.

    `--agent X --mcp-headers`: the one form that prints the token, as the MCP headers helper the runner
    configures for the turn's provider MCP servers (`cred mcp-config`); refused when stdout is a terminal."""
    if mcp_headers_mode:
        if (runner_mode or refresh or workspace is not None or min_life is not None or not agent
                or expect_account is None):
            raise CredError("--mcp-headers goes with --agent and --expect-account only", EXIT_USAGE)
        if sys.stdout.isatty():
            raise CredError("--mcp-headers prints a token for a harness, never to a terminal", EXIT_USAGE)
        click.echo(json.dumps(mcp_headers(provider, _require_agent(agent), expect_account)))
        return
    if expect_account is not None:
        raise CredError("--expect-account goes with --mcp-headers", EXIT_USAGE)
    _connection_token_cmd(provider, agent, runner_mode, runner_id, turn, min_life, refresh, workspace)


@cred_group.command("mcp-config")
@click.option("--runner", "runner_mode", is_flag=True, required=True,
              help="As the RUNNER (bearer in $CANOPY_TOKEN): render the turn's connection MCP servers.")
@click.option("--agent", "agent", required=True, help="The turn's agent slug.")
@click.option("--runner-id", "runner_id", required=True)
@click.option("--turn", "turn", required=True)
@click.option("--staged", "staged", multiple=True,
              help="A provider whose token this box staged for the turn (repeat). Others get no server.")
def mcp_config_cmd(runner_mode, agent, runner_id, turn, staged):
    """Write Claude Code's --mcp-config for the provider MCP servers canopy-web gives this turn's agent (from
    its one model: docs/design/connection-mcp.md in canopy-web) and print
    {"config": path, "disallowed": [...], "servers": [...]} as JSON. No server: config "" and no file."""
    click.echo(json.dumps(stage_mcp_config(_require_agent(agent), runner_id, turn, list(staged))))


@cred_group.command("salesforce-token")
@_connection_token_options
def salesforce_token_cmd(agent, runner_mode, runner_id, turn, min_life, refresh, workspace):
    """`connection-token salesforce`: the same command, by the name it first shipped under."""
    _connection_token_cmd("salesforce", agent, runner_mode, runner_id, turn, min_life, refresh, workspace)


@cred_group.command("whoami")
@click.option("--json", "as_json", is_flag=True)
def whoami_cmd(as_json):
    """Who this session is — a runner turn acting as its agent, or a person — and why."""
    s = session_identity()
    if as_json:
        click.echo(json.dumps(s.as_dict(), sort_keys=True))
        return
    if s.kind == "agent-turn":
        click.echo(f"identity: agent '{s.agent}'" if s.agent else "identity: runner turn (no agent)")
    else:
        click.echo("identity: human (you)")
    click.echo(f"why: {s.why}")
