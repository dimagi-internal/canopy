"""Shared guarded email engine for the agent fleet — backs `canopy email`.

The generalization of echo's `bin/echo_email.py` + `bin/echo_mark_read.py` (adopted by
ACE as `bin/ace-email` / `bin/ace-mark-read`). Implements §3 of
docs/architecture/shared-gog-gdrive.md: the send wrapper, mark-read, and preflight are
ENGINE (fix-once-propagate, lives here); each agent supplies only its MOUNTS — mailbox +
gog client name in its repo's `config/agent.json` (`email`, `gog_client`).

Three subcommands:

- `send` — HTML multipart send via gog. Why HTML: Gmail display-wraps plain text at a
  fixed ~72 columns, which reads as ugly hard line breaks; an HTML body reflows to the
  reader's width. So we build flowing <p> paragraphs + <ul> bullets + linkified URLs,
  with a plain-text alternative, and send both. Body-file contract: paragraphs separated
  by blank lines; bullet lines ("- ", "* ", "1. ") one per line. Line breaks WITHIN a
  paragraph are preserved as <br> — write a timeline or heading block as separate lines
  and it arrives that way; normalize() rejoins only lines that look hard-wrapped (a long
  line continued by a lowercase one).
  Emits a JSON result with `message_id` + `thread_id`; the SEND-SIDE CONTRACT is that
  every caller records `thread_id` into the agent's state layer (ACE: run comms-log;
  echo: contact-memory) so inbound triage can route the reply.
- `mark-read` — remove the UNREAD label via `gog gmail thread modify` (API reads don't
  clear the flag). Auth rides gog's own token bucket — never the macOS Keychain, which
  blocks forever on a GUI prompt in non-interactive shells.
- `archive` — the other half of turn housekeeping: drop INBOX + UNREAD so a handled or
  non-actionable thread leaves the agent's own inbox instead of lingering. Own mailbox
  only, reversible, no approval gate (agent-core/turn.md Step 2).
- `preflight` — gog auth liveness for the agent's client, with the exact `gog login …`
  remediation (and the API-not-enabled self-heal echo's preflight learned the hard way).

Two identities, and only ONE of them is per-agent. The gog *client* (`credentials-<client>.json`)
is the APP identity — client_id + client_secret, "which app asks Google for access" — and it is a
SHARED fleet app (`canopy`), reused by every agent's mailbox. The per-agent, never-shared identity
is the *mailbox* (`--account`): the session/thread identity bleed the fleet was built to avoid is
acting as another agent's MAILBOX, which is governed by --account, not the client.
"""
from __future__ import annotations

import datetime as dt
import html
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import click

from orchestrator import inbox_rules
from orchestrator.agent_web import AgentWebError, resolve_identity
from orchestrator.repo_paths import resolve_repo_path

# The installed `canopy` CLI is a uv tool — it does NOT pick up merges to main until
# someone reruns `uv tool install --reinstall`. That gap can ship a stale-engine
# email (a fix merged and in the plugin cache, but the lagging installed engine still
# sends the old output). Before any send, refuse when the RUNNING
# engine is OLDER than the marketplace clone — merged email fixes exist that this
# process doesn't have. A dev checkout running AHEAD of the clone is fine.
MARKETPLACE_CLONE = Path.home() / ".claude/plugins/marketplaces/canopy"


def _version_tuple(v: str) -> tuple[int, ...]:
    parts = []
    for p in v.split("."):
        m = re.match(r"\d+", p)
        parts.append(int(m.group(0)) if m else 0)
    return tuple(parts)


def engine_staleness_error(clone_dir: Path | None = None) -> str | None:
    """Refusal message when the running engine lags the marketplace clone, else None.

    None also when the check can't resolve (no clone, no dist metadata) or when
    CANOPY_EMAIL_SKIP_ENGINE_CHECK=1 — the guard is best-effort and must never
    brick sending on machines without a plugin install.
    """
    if os.environ.get("CANOPY_EMAIL_SKIP_ENGINE_CHECK") == "1":
        return None
    clone = clone_dir or MARKETPLACE_CLONE
    try:
        clone_text = (clone / "pyproject.toml").read_text(encoding="utf-8")
    except OSError:
        return None
    m = re.search(r'^version\s*=\s*"([^"]+)"', clone_text, re.M)
    if not m:
        return None
    clone_v = m.group(1)
    try:
        from importlib.metadata import version

        running_v = version("canopy")
    except Exception:
        return None
    if _version_tuple(running_v) >= _version_tuple(clone_v):
        return None
    return (
        f"installed canopy engine v{running_v} lags the marketplace clone v{clone_v} — "
        f"merged email fixes may not be in this process. "
        f"Fix: (cd {clone} && git pull) && uv tool install --reinstall {clone} "
        f"(bypass: CANOPY_EMAIL_SKIP_ENGINE_CHECK=1)"
    )


def _default_gog_config_dir() -> str:
    """Mirror gog's own resolution so canopy finds the dir gog writes to:
    $GOG_HOME override, else macOS ~/Library/Application Support/gogcli, else Windows
    %APPDATA%\\gogcli, else XDG ~/.config/gogcli. Hardcoding the macOS path broke
    headless Linux.

    gog >= 0.40 splits $GOG_HOME into config/ data/ state/ cache/ (config.json in
    config/, client credentials in data/); older gog kept everything flat in $GOG_HOME.
    This returns the CONFIG dir either way — see `gog_client_credentials` for data/."""
    home = os.environ.get("GOG_HOME")
    if home:
        home = os.path.expanduser(home)
        split = os.path.join(home, "config")
        return split if os.path.isdir(split) else home
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/gogcli")
    if sys.platform == "win32" and os.environ.get("APPDATA"):
        return os.path.join(os.environ["APPDATA"], "gogcli")
    xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(xdg, "gogcli")


def gog_data_dir(gog_home: str) -> str:
    """The dir gog >= 0.40 keeps client credentials in, for this gog home — where it WRITES
    them and the path its "OAuth client credentials missing (expected at …)" error names.

    `<GOG_HOME>/data` under a $GOG_HOME (flat or split), the sibling `data/` of a split
    `config/` dir, the config dir itself on macOS/Windows defaults, and $XDG_DATA_HOME/gogcli
    only for Linux's DEFAULT home. With $GOG_HOME set gog never reads the box-wide XDG dir —
    so neither may we (a box-wide ~/.local/share/gogcli copy must not satisfy the check
    for an agent's own gog home, or bootstrap skips writing the home's copy and every turn
    fails "OAuth client credentials missing")."""
    home = os.path.normpath(os.path.expanduser(gog_home))
    if os.path.basename(home) == "config":
        return os.path.join(os.path.dirname(home), "data")
    if (os.environ.get("GOG_HOME") or "").strip():
        return os.path.join(home, "data")
    if sys.platform in ("darwin", "win32"):
        return home
    xdg_config = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    if home == os.path.normpath(os.path.join(xdg_config, "gogcli")):
        xdg_data = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
        return os.path.join(xdg_data, "gogcli")
    return os.path.join(home, "data")


def gog_client_credentials_paths(gog_home: str, client: str) -> list[str]:
    """Every path `credentials-<client>.json` is WRITTEN to for this home, the data dir
    first: the data dir (where gog >= 0.40 reads it), the home itself (the legacy/flat copy
    older gog reads — never counted as present, `gog_client_credentials`), and `<home>/data`. Nothing outside the home's own tree."""
    name = f"credentials-{client}.json"
    home = os.path.normpath(os.path.expanduser(gog_home))
    out: list[str] = []
    for d in (gog_data_dir(home), home, os.path.join(home, "data")):
        path = os.path.join(d, name)
        if path not in out:
            out.append(path)
    return out


def gog_client_credentials(gog_home: str, client: str) -> str | None:
    """Where gog's `<client>` OAuth credentials are, or None — only a data-dir copy (the
    path gog's "OAuth client credentials missing (expected at …)" error names,
    `gog_data_dir`, or `<home>/data` for a $GOG_HOME this process was not given).

    The legacy `<home>/credentials-<client>.json` is written for older gog, never counted: a
    legacy copy would satisfy this check while gog reads only `<home>/data/`, so bootstrap
    would never write the data copy and mail would stay dead. Checking only
    `<config>/credentials-<client>.json` would call a working Windows mailbox broken (gog
    0.40 stores it at <GOG_HOME>/data/credentials-canopy.json) — the data dir is where
    that one is."""
    home = os.path.normpath(os.path.expanduser(gog_home))
    legacy = os.path.join(home, f"credentials-{client}.json")
    for path in gog_client_credentials_paths(gog_home, client):
        if path == legacy and os.path.dirname(path) != gog_data_dir(home):
            continue  # written for older gog; gog >= 0.40 never reads it
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            return path
    return None


# A box whose runner names a unit gog secret ($CANOPY_GOG_SECRET_FILE) gives every agent
# its own gog home and keyring password (orchestrator.gog_home, runner isolation units §6).
# Adopted BEFORE the config dir is resolved, so this process — and every gog it starts —
# uses the session agent's own keyring. Unset (a laptop, older runner code): a no-op.
from orchestrator.gog_home import adopt_session_agent_env as _adopt_gog_home  # noqa: E402

_adopt_gog_home()
GOG_CONFIG_DIR = _default_gog_config_dir()
# Every Google surface a turn commonly touches — one login covers them all, so an
# agent doesn't re-consent per service. gmail is the only one THIS engine needs;
# `appscript` is included because some agents drive Google Drive via Apps Script and
# the scope must be granted at login (the doctor's check_auth_services verifies it).
LOGIN_SERVICES = "gmail,drive,docs,sheets,forms,appscript"

FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})\s*([A-Za-z0-9_+-]*)\s*$")
LIST_RE = re.compile(r"^\s*([-*+]|\d+\.)\s+")
ORDERED_START_RE = re.compile(r"^\s*(\d+)\.\s+")
URL_RE = re.compile(r"(https?://[^\s<>()]+)")
# Sentence punctuation that hugs a URL belongs to the prose, not the link.
# "…/edit." linkified whole gives a broken doc link (Google 404s the
# doc id + trailing dot).
TRAILING_PUNCT_RE = re.compile(r"[.,;:!?'\"]+$")
# Markdown-style inline link: [display text](https://url) — lets agents write a
# clean anchor label instead of pasting a raw URL into outbound mail.
MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^\s)]+)\)")
# Inline emphasis. Agents write markdown bodies (every SKILL.md teaches markdown), and
# before this the engine converted ONLY links — so `**bold**` and `code` shipped to the
# recipient as literal asterisks and backticks. Code runs FIRST so asterisks inside a
# code span stay literal. Both are single-line by construction: a `*` or a backtick left
# unpaired in prose stays untouched rather than swallowing the rest of the paragraph.
MD_CODE_RE = re.compile(r"`([^`\n]+)`")
MD_BOLD_RE = re.compile(r"\*\*([^*\n]+)\*\*")
# Spans the bold pass must not enter: a code span (backticks mean "literal", so
# `**x**` inside one stays literal) and a bare URL (an href survives verbatim — a
# stray asterisk pair in a query string would otherwise be rewritten into a tag).
MD_PROTECTED_RE = re.compile(r"`[^`\n]+`|https?://[^\s<>()]+")

# A rendered code span, used by `_autolink` to leave its contents alone. By the
# time autolinking runs, `_inline_md` has already emitted these tags, so this
# matches the OUTPUT form (`<code>…</code>`), not the backtick source.
CODE_SPAN_RE = re.compile(r"<code>.*?</code>", re.DOTALL)


class AgentEmailError(Exception):
    """Raised for identity/config problems or a failed send."""


@dataclass
class EmailIdentity:
    """Who the agent is on email and on Google — two things, kept apart.

    `account` is the GOOGLE account every gog call runs as (Gmail, Drive, Docs): agent.json
    `google_account`, else `email`. `email` is the primary MAIL address, which may be an
    SES address canopy-web hosts (no Google account behind it at all). `addresses` is
    every address that is the agent itself — `email`, `google_account` and agent.json
    `addresses` — so "is this From: us?" holds whichever address a thread arrived at.
    An identity built with only `account` (the older shape) fills the rest from it.
    """
    slug: str        # agent slug, e.g. "hal"
    account: str     # Google account for gog, e.g. hal@dimagi-ai.com
    client: str      # gog client name (credentials-<client>.json): `canopy` or `canopy-web`
    repo: Path | None = None  # agent repo root
    email: str = ""  # primary mail address; "" = `account`
    addresses: frozenset = frozenset()  # every own address, lowercased (filled below)
    google_account: str = ""  # agent.json `google_account` as declared; "" = not declared

    def __post_init__(self):
        self.email = (self.email or self.account or "").strip()
        own = {a.strip().lower() for a in (*self.addresses, self.account, self.email,
                                           self.google_account) if a and a.strip()}
        self.addresses = frozenset(own)


#: The fleet's own Google OAuth clients, in preference order — INTERCHANGEABLE.
#: Both live in one GCP project behind one consent screen, so a mailbox token
#: under either reads and sends the same; they differ only in how a token is
#: MINTED. `canopy` is a Desktop client (gog's loopback login on a laptop);
#: `canopy-web` is a Web client, the only kind Google lets run a browser redirect,
#: so it is what canopy-web's "Connect Google mailbox" button mints under. An
#: agent's turns must work with a token from EITHER sign-in route, so the
#: client follows whichever of these this machine holds for the mailbox.
FLEET_CLIENTS: tuple[str, ...] = ("canopy", "canopy-web")

#: What an agent that declares no `gog_client` uses. Not its slug: a client named
#: after the agent exists for nobody, and the factory already stamps `canopy`.
DEFAULT_CLIENT = FLEET_CLIENTS[0]


def is_fleet_client(client: str) -> bool:
    """Is `client` one of the fleet's interchangeable OAuth clients?"""
    return (client or "").strip() in FLEET_CLIENTS


def login_command(account: str, client: str, services: str = "") -> str:
    """The terminal re-login for a mailbox — always under the DESKTOP fleet client.

    `canopy-web` is a Web client: Google lets it run only the browser redirect that
    canopy-web's "Connect Google mailbox" button drives, not gog's loopback login. So a
    remedy for a mailbox resolved to `canopy-web` must still say `--client canopy` (a token
    under either serves turns); only a non-fleet client is named as itself."""
    login_client = DEFAULT_CLIENT if is_fleet_client(client) else client
    return (f"gog login {account} --client {login_client} "
            f"--services {services or LOGIN_SERVICES}")


def button_remedy(slug: str) -> str:
    """The browser alternative to a terminal `gog login` — an equal path."""
    return (f"or, from a browser: canopy-web /w/<ws>/agents/{slug}/settings/accounts → "
            f"\"Connect Google\" (mints under `canopy-web`; either fleet client serves "
            f"turns), then `canopy agent bootstrap --slug {slug}` on a laptop / Refresh on a "
            f"cloud runner")


GOG_RELEASES = "https://github.com/openclaw/gogcli/releases"


def gog_install_hint(platform: str | None = None) -> str:
    """How to install gog on THIS OS — never brew on Windows. gogcli is in
    homebrew-core (no tap); Windows and Linux take the release archive from GitHub
    (openclaw/gogcli)."""
    plat = platform or sys.platform
    if plat == "darwin":
        return "brew install gogcli"
    if plat == "win32":
        return (f"download gogcli_<version>_windows_amd64.zip (arm64 on ARM) from {GOG_RELEASES}, "
                "unzip it to a permanent folder (e.g. %LOCALAPPDATA%\\gog) and add that "
                "folder to your PATH, then open a new terminal")
    return (f"download gogcli_<version>_linux_amd64.tar.gz (arm64 on ARM) from {GOG_RELEASES} "
            "and put `gog` on your PATH (or `brew install gogcli` where Homebrew is set up)")


def _gog_missing(_platform: str | None = None) -> str:
    return f"gog CLI not found on PATH ({gog_install_hint(_platform)})"


def machine_mode(slug: str) -> str:
    """How this machine runs `slug` — `cred_cli.machine_mode`; "unknown" on any failure."""
    try:
        from orchestrator.cred_cli import machine_mode as _mode
        return _mode(slug)
    except Exception:  # noqa: BLE001 — a fix line never fails the preflight
        return "unknown"


def reimport_command(slug: str, mode: str | None = None) -> str:
    """The one command that (re)writes the agent's gog OAuth client and imports its Google
    login on THIS machine, by how it runs the agent. A licence holder's is `canopy agent
    google-login` (it reads the login only inside their own turn) — never `bootstrap`, which
    is an admin's."""
    mode = mode or machine_mode(slug)
    if mode == "license":
        return f"canopy agent google-login --slug {slug}"
    return f"canopy agent bootstrap --slug {slug}"


def client_file_fix(slug: str, mode: str | None = None) -> str:
    """The `Fix:` line for a missing gog OAuth client file, by `machine_mode`."""
    mode = mode or machine_mode(slug)
    if mode == "license":
        return (f"     Fix: canopy agent google-login --slug {slug}   (in a session of {slug} — "
                f"your licence reads its Google login only during your own turn); or "
                f"`canopy agent use {slug}`, then start a new session.")
    if mode == "admin":
        return (f"     Fix: canopy agent bootstrap --slug {slug}   (writes it from the "
                "workspace's canopy vault).")
    return (f"     Fix: canopy agent bootstrap --slug {slug}   (a laptop) — or Refresh "
            "the runner (a cloud box). Both write it from the workspace's canopy vault.")


@dataclass
class ClientReconciliation:
    """What client this mailbox should actually use on THIS machine, and why.

    `declared` is what the repo pinned; `client` is what to use. `candidates` is None when
    gog could not be introspected at all (no evidence — never guess), [] when the mailbox
    holds no token under any client.
    """
    account: str
    declared: str
    client: str
    changed: bool = False
    candidates: list[str] | None = None
    ambiguous: list[str] | None = None
    note: str = ""


def token_pairs(*, runner=subprocess.run) -> set[tuple[str, str]] | None:
    """Every stored (client, mailbox) pair, from `gog auth tokens list --json`.

    This is the ONLY authoritative per-pair source gog exposes: its keys are literally
    `token:<client>:<mailbox>`, one per credential. `gog auth list` cannot answer this —
    it collapses to one row per ACCOUNT (a box holding both
    `token:canopy:echo@…` and `token:echo:echo@…` lists echo exactly once, as client
    `echo`), and `--client` does not scope the listing either.

    Returns None when the subcommand cannot be run or parsed, so callers can fall back to
    the account listing rather than concluding a mailbox has no tokens.
    """
    try:
        r = runner(["gog", "auth", "tokens", "list", "--json"],
                   capture_output=True, text=True, timeout=30)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    try:
        keys = json.loads(r.stdout or "{}").get("keys", [])
    except (ValueError, TypeError):
        return None
    pairs: set[tuple[str, str]] = set()
    for key in keys:
        # `token:<client>:<mailbox>` — split from the left, exactly twice: a mailbox never
        # contains a colon, so anything after the second one belongs to the mailbox.
        parts = str(key).split(":", 2)
        if len(parts) == 3 and parts[0] == "token" and parts[1] and parts[2]:
            pairs.add((parts[1], parts[2].lower()))
    return pairs


def clients_for_account(account: str, *, runner=subprocess.run) -> list[dict] | None:
    """Every stored (client, services) for a mailbox.

    WHICH clients hold the mailbox comes from `gog auth tokens list` (see `token_pairs`);
    WHAT each was granted comes from `gog auth list`. They are separate calls because gog
    answers only half the question in each: the token store knows every (client, mailbox)
    pair and no scopes, the account listing knows scopes and collapses to ONE row per
    account. Deriving the client set from the account listing alone hides every credential but
    one, which would make `reconcile_client` "self-heal" a correctly-pinned mailbox ONTO a
    stale client while the working token sat beside it (a repo pinning `canopy`, whose
    `token:canopy:echo@…` is valid, would still resolve to `echo`).

    `services` is therefore `set | None`, and **None means UNKNOWN, not empty** — gog
    publishes no per-pair scope data, so a client visible only in the token store has no
    readable grant set. Callers must not treat that as "granted nothing"; doing so would
    manufacture false MISSING-scope findings, which is a worse failure than the silent skip
    this whole area exists to remove.

    Returns None when gog cannot be introspected at all and [] when it can and this mailbox
    simply has no token. Collapsing those two into one falsy value would let the
    doctor SKIP its services check in the one state it exists to catch (the account is
    authed, just under a different client, so the (account, client) lookup misses and the
    check reports "not introspectable").
    """
    want = (account or "").lower()
    pairs = token_pairs(runner=runner)

    rows: list[dict] | None
    try:
        r = runner(["gog", "auth", "list", "--json"],
                   capture_output=True, text=True, timeout=30)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        rows = None
    else:
        if r.returncode != 0:
            rows = None
        else:
            try:
                accounts = json.loads(r.stdout or "{}").get("accounts", [])
            except (ValueError, TypeError):
                rows = None
            else:
                rows = [
                    {"client": a.get("client") or "", "services": set(a.get("services") or [])}
                    for a in accounts
                    if str(a.get("email", "")).lower() == want
                ]

    if rows is None and pairs is None:
        return None          # neither surface answered — genuinely cannot look
    if pairs is None:
        return rows          # older gog without `auth tokens list`: degrade to the old view
    if rows is None:
        # The account listing failed but the token store answered. That is still a LOOK:
        # we know exactly which clients hold this mailbox, just not what they were granted.
        return [{"client": c, "services": None}
                for c in sorted(c for c, m in pairs if m == want)]

    seen = {e["client"] for e in rows}
    extra = sorted(c for c, m in pairs if m == want and c not in seen)
    return rows + [{"client": c, "services": None} for c in extra]


def reconcile_client(
    identity: EmailIdentity,
    *,
    runner=subprocess.run,
    apply: bool = False,
) -> ClientReconciliation:
    """Resolve the gog client this mailbox can actually authenticate with on this machine.

    `gog` keys credentials on the PAIR (mailbox, client), while `gog_client` is a single
    repo-global value and the token store is per-machine. So a fleet migration onto the
    shared `canopy` client — which has to be performed box by box — leaves any un-migrated
    box pinned to a pair that has no token, and every read and send dies with
    `No auth for gmail <mailbox>`. The pin can be wrong for a laptop and
    wrong for the cloud box at once. Pinning
    the other value does not fix it; it only moves which box is broken.

    The agent operating model already says which half is the identity: the MAILBOX is the
    per-agent, never-shared thing, and which OAuth app brokers the token is plumbing. So the
    account is never touched here — borrowing a sibling's token would be identity bleed, the
    fleet's one hard rule — and only the client follows the evidence:

      * a token exists for the declared pair            -> unchanged (the fast path)
      * a FLEET client holds it (declared or not)        -> the first, in FLEET_CLIENTS order
      * exactly one OTHER client holds this mailbox     -> use it, and say so
      * two or more do                                  -> unchanged; guessing is a coin flip

    The fleet clients (`canopy`, `canopy-web`) are one app with two ways in, so
    holding both is not ambiguity: they are tried in order, never guessed between.
      * gog unreadable, or no token for this mailbox    -> unchanged; fail exactly as before

    `apply=True` writes the resolved client back onto `identity` — what the runtime path
    wants, so the correction lands before any gog command is built.
    """
    declared = identity.client
    found = clients_for_account(identity.account, runner=runner)
    out = ClientReconciliation(account=identity.account, declared=declared,
                               client=declared, candidates=None)
    if found is None:
        return out
    out.candidates = [c["client"] for c in found]
    if declared in out.candidates:
        return out
    fleet = [c for c in FLEET_CLIENTS if c in out.candidates]
    if fleet:
        out.client = fleet[0]
        out.changed = True
        out.note = (
            f"{identity.account} has no token under `{declared}`; using the fleet client "
            f"`{fleet[0]}` it is authed under. `canopy` and `canopy-web` are one app with "
            f"two ways to sign in, and either works."
        )
        if apply:
            identity.client = out.client
        return out
    others = [c for c in out.candidates if c]
    if len(others) == 1:
        out.client = others[0]
        out.changed = True
        out.note = (
            f"{identity.account} has no token under the configured `{declared}` gog client, "
            f"but is authed under `{others[0]}` — using that. Identity is the mailbox; the "
            f"client is plumbing. Re-login under `{declared}` (or update the repo's "
            f"gog_client) to make this box match its config."
        )
        if apply:
            identity.client = out.client
        return out
    if len(others) > 1:
        out.ambiguous = sorted(others)
        out.note = (
            f"{identity.account} is authed under {out.ambiguous} but not under the configured "
            f"`{declared}` — refusing to guess which one is intended."
        )
    return out


def resolve_email_identity(repo_dir: Path) -> EmailIdentity:
    """Resolve the agent's email identity from its repo (plugin.json + config/agent.json).

    The primary mail address is agent.json `email`; the Google account gog runs as is
    `google_account`, else that same `email` (every agent before the two were split);
    `addresses` lists any further mail addresses the agent answers at. The gog client
    comes from agent.json `gog_client`, defaulting to the fleet's shared client
    (`DEFAULT_CLIENT`). This is the DECLARED client; `reconcile_client` decides what this
    machine actually uses.
    """
    try:
        ident = resolve_identity(Path(repo_dir))
    except AgentWebError as e:
        raise AgentEmailError(str(e)) from e
    email = (ident.get("email") or "").strip()
    if not email:
        raise AgentEmailError(
            f"no mailbox for agent {ident['slug']!r} — add \"email\" to "
            f"{Path(repo_dir) / 'config' / 'agent.json'}"
        )
    google = str(ident.get("google_account") or "").strip()
    extra = ident.get("addresses") or []
    if isinstance(extra, str):
        extra = [extra]
    client = (ident.get("gog_client") or "").strip() or DEFAULT_CLIENT
    return EmailIdentity(slug=ident["slug"], account=google or email, client=client,
                         repo=Path(repo_dir), email=email, google_account=google,
                         addresses=frozenset(str(a) for a in extra if str(a).strip()))


def find_agent_repo(slug: str) -> Path:
    """Locate an agent repo by slug: a local checkout (the emdash root conventions), else the
    agent's INSTALLED plugin.

    The plugin fallback is what lets `--agent <slug>` work from any directory. A session in a
    project repo (connect-labs, say) working on an agent's project has no agent checkout to
    stand in, and a cloud runner may have only the installed plugin — which carries the same
    `.claude-plugin/plugin.json` + `config/agent.json` identity resolution reads."""
    path = resolve_repo_path(slug) or installed_plugin_root(slug)
    if path is None:
        raise AgentEmailError(
            f"no local repo or installed plugin found for agent {slug!r} — "
            "pass --repo <dir> explicitly"
        )
    return path


def installed_plugin_root(slug: str, home: Path | None = None) -> Path | None:
    """Install path of the agent's own plugin (`<slug>@<marketplace>`) per
    installed_plugins.json, when it carries a plugin.json. None when not installed."""
    reg = (home or Path.home()) / ".claude" / "plugins" / "installed_plugins.json"
    try:
        plugins = json.loads(reg.read_text(encoding="utf-8")).get("plugins") or {}
    except (OSError, ValueError, AttributeError):
        return None
    for key, entries in plugins.items():
        if str(key).split("@")[0] != slug or not isinstance(entries, list):
            continue
        for entry in entries:
            root = Path(str((entry or {}).get("installPath") or ""))
            if str(root) and (root / ".claude-plugin" / "plugin.json").is_file():
                return root
    return None


def agent_env_value(slug: str, var: str, home: Path | None = None) -> str:
    """`var` as the agent's own provisioned .env files set it (see `agent_env_files`), or "".

    A session that is not the agent's own turn never sourced `~/.<slug>/.env`, so the
    process env either lacks the agent's settings or holds a DIFFERENT agent's."""
    for path in agent_env_files(slug, home):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            if line.startswith("export "):
                line = line[len("export "):].strip()
            key, sep, value = line.partition("=")
            if sep and key.strip() == var:
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                    value = value[1:-1]
                if value:
                    return value
    return ""


# --------------------------------------------------------------------------------------
# Body shaping (ported verbatim from echo's proven wrapper)
# --------------------------------------------------------------------------------------

# A hard-wrapped line breaks near a fixed column, so it is LONG. A short line ended
# because its author meant it to.
WRAP_MIN_LEN = 64


def _is_wrap_continuation(prev: str, cur: str) -> bool:
    """True when `cur` is the wrapped remainder of `prev` rather than a line of its own.

    Hard-wrapped prose breaks near the wrap column and resumes mid-sentence, so a real
    continuation follows a LONG line and starts lowercase. Everything else — a short
    line, or one opening with a capital, a digit or a clock time — is deliberate
    structure (`BETH`, `09:00 MT · Gates Foundation`) and keeps its break.

    The asymmetry is the whole point: guessing wrong here costs one stray line break,
    while guessing wrong the other way silently flattens a structured block into a
    run-on paragraph, which is exactly what shipped for weeks.
    """
    return len(prev) >= WRAP_MIN_LEN and cur[:1].islower()


def normalize(text: str) -> str:
    """Keep the author's line breaks; re-join only genuinely hard-wrapped prose.

    Deliberate single-line structure — headings, timeline rows, address blocks — survives
    verbatim. Previously EVERY run of adjacent non-bullet lines was joined with a space,
    which flattened each agent's briefing timeline into one unreadable paragraph in BOTH
    the plain part and the HTML built from it. Only markdown bullets escaped, so the
    damage tracked whether an author happened to prefix rows with "- ".

    A fenced ``` block is passed through VERBATIM — no strip(), no re-joining. Both of this
    function's normal moves are wrong inside code: strip() destroys the indentation that
    carries the meaning, and a wrap-rejoin can weld a `-H …` continuation onto the `curl`
    line above it. Neither surfaces as an error; the recipient simply gets a command that no
    longer runs. `to_html` has the matching fence branch — the two must agree, so both key
    off FENCE_RE.
    """
    out: list[str] = []

    def can_extend() -> bool:
        """The last emitted line is real text a continuation could attach to."""
        return bool(out) and out[-1] != ""

    mergeable = False
    fence_marker: str | None = None
    for ln in text.split("\n"):
        m = FENCE_RE.match(ln)
        if fence_marker is not None:
            out.append(ln.rstrip())               # verbatim, leading whitespace intact
            if m and m.group(1)[0] * 3 == fence_marker and not m.group(2):
                fence_marker = None
            mergeable = False
            continue
        if m:
            out.append(ln.strip())
            fence_marker = m.group(1)[0] * 3
            mergeable = False
            continue
        s = ln.strip()
        if not s:
            out.append("")
            mergeable = False
        elif LIST_RE.match(s):
            out.append(s)
            mergeable = True          # a wrapped bullet rejoins its own bullet
        else:
            if mergeable and can_extend() and _is_wrap_continuation(out[-1], s):
                out[-1] = f"{out[-1]} {s}"
            else:
                out.append(s)
            mergeable = True
    collapsed: list[str] = []
    for line in out:
        if line == "" and collapsed and collapsed[-1] == "":
            continue
        collapsed.append(line)
    return "\n".join(collapsed).strip() + "\n"


def _autolink(escaped: str) -> str:
    """Make bare URLs clickable — but NEVER inside a `<code>` span.

    `_inline_md` runs first and has already turned code spans into
    `<code>…</code>`, deliberately leaving their URL text intact. Linkifying the
    whole string afterwards therefore reaches straight into them and emits
    `<code>… "<a href="…">…</a>" …</code>` — a nested anchor inside code, which is
    exactly wrong for the thing code spans are for: a command you copy and run.

    So skip the code regions. Everything between them still gets linkified.
    (Otherwise a PowerShell command's `-Uri "https://…"` argument would be rewritten
    into an anchor mid-command.)
    """
    def repl(m: re.Match) -> str:
        url = m.group(1)
        tail = ""
        punct = TRAILING_PUNCT_RE.search(url)
        if punct:
            url, tail = url[: punct.start()], punct.group(0)
        return f'<a href="{url}">{url}</a>{tail}'

    out: list[str] = []
    last = 0
    for m in CODE_SPAN_RE.finditer(escaped):
        out.append(URL_RE.sub(repl, escaped[last:m.start()]))
        out.append(m.group(0))          # verbatim — a command must survive intact
        last = m.end()
    out.append(URL_RE.sub(repl, escaped[last:]))
    return "".join(out)


def _inline_md(escaped: str) -> str:
    """`code` -> <code>, **bold** -> <strong>, on already-HTML-escaped text.

    One left-to-right pass. Code spans and bare URLs are consumed whole so the bold
    pass can never reach inside them; bold applies only to the prose between them. The
    URL text is emitted unchanged for `_autolink` to pick up afterwards."""
    def bold(seg: str) -> str:
        return MD_BOLD_RE.sub(lambda m: f"<strong>{m.group(1)}</strong>", seg)

    out: list[str] = []
    last = 0
    for m in MD_PROTECTED_RE.finditer(escaped):
        out.append(bold(escaped[last:m.start()]))
        tok = m.group(0)
        out.append(f"<code>{tok[1:-1]}</code>" if tok.startswith("`") else tok)
        last = m.end()
    out.append(bold(escaped[last:]))
    return "".join(out)


def _linkify(escaped: str) -> str:
    """Turn links clickable. Markdown `[text](url)` becomes an anchor with clean
    display text; bare URLs elsewhere are still auto-linked (shown as the URL).
    Runs on already-HTML-escaped text — the `[...](...)` literals survive escaping.
    Bare URLs inside a markdown link's target are not re-linked (we only autolink
    the segments between markdown matches).

    Inline emphasis is applied to the PROSE and to a link's display text, never to a
    URL — an href must survive verbatim, and a stray asterisk in a query string would
    otherwise be rewritten into a tag."""
    out: list[str] = []
    last = 0
    for m in MD_LINK_RE.finditer(escaped):
        out.append(_autolink(_inline_md(escaped[last:m.start()])))
        text, url = m.group(1), m.group(2)
        out.append(f'<a href="{url}">{_inline_md(text)}</a>')
        last = m.end()
    out.append(_autolink(_inline_md(escaped[last:])))
    return "".join(out)


def _list_kind(line: str) -> str | None:
    """'ol' for a numbered item (`1.`), 'ul' for a bullet (`- * +`), None if not a list line."""
    m = LIST_RE.match(line)
    if not m:
        return None
    return "ol" if m.group(1).rstrip().endswith(".") else "ul"


def _ordered_start(line: str) -> int | None:
    """The literal number an ordered item carries — `3. foo` -> 3, `- foo` -> None.

    A bare <ol> always renders from 1, so a list whose first item is not 1 needs an
    explicit start= or the author's numbering is silently rewritten.
    """
    m = ORDERED_START_RE.match(line)
    return int(m.group(1)) if m else None


def to_html(plain: str) -> str:
    """Markdown-ish plain text -> minimal HTML. Numbered lines become <ol> (numbers preserved),
    bullets become <ul>; a run of same-kind items coalesces into ONE list even across blank lines
    (so numbered lists keep their numbers and a run does not fragment into many
    single-item lists).

    "Numbers preserved" holds for a list that does NOT start at 1 as well: a bare
    <ol> always renders from 1, so the first item's literal number is emitted as start=. Without
    it, numbered section HEADINGS — a numbered line whose body is prose, so each heading closes
    its list after one item — all rendered as "1.", and a five-part reply arrived 1, 1, 1, 1, 1."""
    lines = plain.strip().split("\n")
    parts: list[str] = []
    para: list[str] = []

    def flush_para():
        if para:
            # <br> between the lines, not a space: normalize() has already rejoined the
            # genuinely hard-wrapped ones, so every break still standing is deliberate.
            rendered = "<br>".join(
                _linkify(html.escape(l.strip(), quote=False)) for l in para
            )
            parts.append(f"<p>{rendered}</p>")
            para.clear()

    i, n = 0, len(lines)
    while i < n:
        fence = FENCE_RE.match(lines[i])
        if fence:
            # A ``` block is the one construct where the SOURCE is the content: no inline
            # markdown, no autolinking, and whitespace is load-bearing. Until this existed,
            # a fenced block fell through to flush_para() and the recipient got the literal
            # ``` lines, `_inline_md` chewing on the code, and — worst — `_autolink` turning
            # a URL INSIDE a shell command into an <a>. A command someone is meant to copy
            # and run arrived as prose with a hyperlink in the middle of it.
            flush_para()
            marker = fence.group(1)[0] * 3
            body: list[str] = []
            i += 1
            while i < n:
                closing = FENCE_RE.match(lines[i])
                if closing and closing.group(1)[0] * 3 == marker and not closing.group(2):
                    i += 1
                    break
                body.append(lines[i])
                i += 1
            # Escape and emit verbatim. <pre> already preserves newlines and runs of spaces,
            # so no <br> and no strip() — indentation inside a code block is meaningful.
            code = html.escape("\n".join(body), quote=False)
            parts.append(
                '<pre style="white-space:pre-wrap;word-break:break-word;margin:0 0 1em">'
                f"<code>{code}</code></pre>"
            )
            continue
        kind = _list_kind(lines[i])
        if kind:
            flush_para()
            start = _ordered_start(lines[i]) if kind == "ol" else None
            items: list[str] = []
            while i < n:
                if _list_kind(lines[i]) == kind:
                    items.append(LIST_RE.sub("", lines[i]).strip())
                    i += 1
                elif not lines[i].strip():
                    # blank line: only stays in the list if a same-kind item follows
                    j = i
                    while j < n and not lines[j].strip():
                        j += 1
                    if j < n and _list_kind(lines[j]) == kind:
                        i = j
                    else:
                        break
                else:
                    break
            lis = "".join(
                f"<li>{_linkify(html.escape(it, quote=False))}</li>" for it in items
            )
            open_tag = (
                f'ol start="{start}"' if kind == "ol" and start not in (None, 1) else kind
            )
            parts.append(f"<{open_tag}>{lis}</{kind}>")
        elif not lines[i].strip():
            flush_para()
            i += 1
        else:
            para.append(lines[i])
            i += 1
    flush_para()
    # No font-family / size / color override: let the mail client render in its own
    # default (e.g. Gmail's default sans) so the message reads as a native reply,
    # not a styled-looking blast.
    return "<html><body>" + "".join(parts) + "</body></html>"


# --------------------------------------------------------------------------------------
# send
# --------------------------------------------------------------------------------------

def build_send_command(
    identity: EmailIdentity,
    *,
    to: str,
    subject: str,
    plain_path: str,
    html_body: str,
    cc: str | None = None,
    reply_to_message_id: str | None = None,
    attachments: Sequence[str] = (),
) -> list[str]:
    cmd = ["gog", "gmail", "send", "--account", identity.account, "--client", identity.client,
           "--to", to, "--subject", subject,
           "--body-file", plain_path, "--body-html", html_body, "--json"]
    if cc:
        cmd += ["--cc", cc]
    if reply_to_message_id:
        cmd += ["--reply-to-message-id", reply_to_message_id]
    # gog has carried `--attach` (repeatable file path) all along; the engine simply never
    # passed it, so "forward that to <person>" silently degraded to a body-text summary and
    # whatever links happened to be in the original.
    for path in attachments:
        cmd += ["--attach", path]
    return cmd


def parse_send_result(stdout: str) -> dict:
    """Normalize gog's --json send output to {message_id, thread_id, raw}.

    Liberal on key names (id/messageId vs message_id, threadId vs thread_id) so a gog
    version bump doesn't silently drop the thread_id the routing contract depends on.
    """
    try:
        raw = json.loads(stdout)
    except (ValueError, TypeError):
        return {"message_id": "", "thread_id": "", "raw": (stdout or "").strip()}
    obj = raw if isinstance(raw, dict) else {}
    message_id = obj.get("message_id") or obj.get("messageId") or obj.get("id") or ""
    thread_id = obj.get("thread_id") or obj.get("threadId") or ""
    return {"message_id": str(message_id), "thread_id": str(thread_id), "raw": raw}


SEND_TIMEOUT = 120  # seconds — a hung gog must not hang the whole turn


def send(
    identity: EmailIdentity,
    *,
    to: str,
    subject: str,
    body_text: str,
    cc: str | None = None,
    reply_to_message_id: str | None = None,
    attachments: Sequence[str] = (),
    dry_run: bool = False,
    review_text: str | None = None,
    html_override: str | None = None,
    runner=subprocess.run,
) -> dict:
    """Send an HTML multipart email as the agent. Returns the normalized JSON result.

    html_override is a PREPARED HTML part (e.g. a sheet-faithful table an agent's own
    builder rendered) sent instead of the HTML derived from body_text. Plain-text-to-HTML
    can only make paragraphs and lists, so without it an agent that had built a formatted
    deliverable could only ever send a flattened copy of it. body_text stays the text/plain
    alternative AND the text the pre-send review receipt is keyed to, so it must carry the
    same content as the HTML.

    review_text is the part of the body the AGENT wrote, which is what the pre-send review
    receipt is keyed to. It defaults to the whole body; `forward` passes only the note,
    because the quoted original is someone else's words and is not the agent's to review.

    dry_run renders the plain + HTML bodies without invoking gog; its result carries the
    same message_id/thread_id keys (empty) as a real send so scripted callers never branch.
    """
    plain = normalize(body_text)
    html_body = html_override if html_override is not None else to_html(plain)
    attachments = [str(p) for p in attachments]
    # Fail before the review rail, not after gog: a missing file is the agent's mistake and
    # the error should name it, rather than surfacing as an opaque gog exit code.
    missing = [p for p in attachments if not os.path.isfile(p)]
    if missing:
        raise AgentEmailError(
            "cannot attach — file(s) not found: " + ", ".join(missing)
        )
    # Before the dry run, so the recipient set an agent verifies there is one that can send.
    _refuse_undeliverable(to, cc)
    # A flat canopy-web artifact link is a 404 — one copied out
    # of `narrative post` reached an external reviewer. Judged on the
    # agent's own words (a forwarded original is not theirs) and before the dry run,
    # which is where the draft is iterated.
    from orchestrator.canopy_web import flat_canopy_links
    flat = flat_canopy_links(body_text if review_text is None else review_text)
    if flat:
        raise AgentEmailError(
            "refusing to send a flat canopy-web link — it 404s; links live under "
            "/w/<workspace>/. Use the scoped URL the CLI printed "
            "(or `canopy_web.scope_link`): " + ", ".join(flat)
        )
    if dry_run:
        # cc must appear here even when empty — the dry-run is HOW an agent verifies
        # recipients before approval, and omitting it hides cc'd people (same failure
        # class as the raw text mail view dropping the Cc: line). `attachments` is here
        # for exactly the same reason: a forward that silently lost its PDFs is a
        # failure the dry-run exists to expose, and the dry-run is where an agent must be able
        # to SEE what will actually ride along.
        return {"dry_run": True, "message_id": "", "thread_id": "",
                "account": identity.account, "client": identity.client,
                "to": to, "cc": cc or "", "subject": subject,
                "attachments": attachments,
                "plain": plain, "html": html_body}
    # Pre-send review rail (review_receipt.py explains why it lives here and not in each
    # agent's PreToolUse hook). Keyed to THIS body: a review of an earlier revision does
    # not carry over. dry_run above is exempt on purpose — it is how agents iterate.
    from orchestrator import review_receipt
    review_receipt.require(identity.slug, body_text if review_text is None else review_text)
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as tf:
        tf.write(plain)
        plain_path = tf.name
    try:
        cmd = build_send_command(
            identity, to=to, subject=subject, plain_path=plain_path,
            html_body=html_body, cc=cc, reply_to_message_id=reply_to_message_id,
            attachments=attachments,
        )
        try:
            r = runner(cmd, capture_output=True, text=True, timeout=SEND_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise AgentEmailError(
                f"gog gmail send timed out after {SEND_TIMEOUT}s as {identity.account} — "
                "check network; the message may NOT have been sent."
            )
        if r.returncode != 0:
            raise AgentEmailError(
                f"gog gmail send failed (exit {r.returncode}) as {identity.account}: "
                f"{(r.stderr or r.stdout or '').strip()[:400]}"
            )
        return parse_send_result(r.stdout)
    finally:
        os.unlink(plain_path)


# --------------------------------------------------------------------------------------
# reply-all derivation (ported from echo's bin/echo_email.py — guards a bug that happened)
# --------------------------------------------------------------------------------------

def _headers_of(msg: dict) -> dict:
    return {h["name"].lower(): h.get("value", "") for h in msg.get("payload", {}).get("headers", [])}


def derive_reply_all(
    identity: EmailIdentity,
    *,
    thread_id: str | None = None,
    message_id: str | None = None,
    check_quiet: bool = False,
    old_thread: str | None = None,
    runner=subprocess.run,
) -> tuple[str, str, str]:
    """Return (to, cc, reply_to_message_id) for a reply-all.

    Two modes (exactly one of thread_id / message_id):
    - **thread_id (preferred)** — reads the thread and replies to its LATEST non-self
      message: To = that sender, Cc = every other participant of the WHOLE thread
      (see _reply_all_of), reply_to_message_id = its id. `gog gmail read` is a THREAD reader and 404s on a
      bare message id — which is every multi-message thread's latest id. That bug bit
      echo live; thread mode is the shape that avoids it.
    - **message_id** — replies to that specific message when its id happens to be
      readable (single-message threads / thread-head ids). Kept for callers that only
      hold a message id; falls back to the latest message when the id isn't in the
      returned thread.

    Cc is de-duped and excludes the agent's own address and the sender. Uses `--json`
    because the default text view omits Cc — silently dropping cc'd people is the bug
    this guards against (see the reply-quality rules in agent-core/turn.md Step 2).

    check_quiet (the send) refuses a thread that went quiet long ago: `refuse_quiet_thread`.
    """
    from email.utils import getaddresses

    if bool(thread_id) == bool(message_id):
        raise AgentEmailError("reply-all: pass exactly one of thread_id / message_id")
    read_id = thread_id or message_id
    r = runner(
        ["gog", "gmail", "read", read_id, "--account", identity.account,
         "--client", identity.client, "--json"],
        capture_output=True, text=True, timeout=60,
    )
    if r.returncode != 0:
        hint = " (pass a THREAD id — gog reads threads, not bare message ids)" if message_id else ""
        raise AgentEmailError(
            f"reply-all: could not read {read_id}: "
            f"{(r.stderr or '').strip()[:200]}{hint}"
        )
    try:
        data = json.loads(r.stdout)
    except ValueError:
        raise AgentEmailError(f"reply-all: unparseable gog read output for {read_id}")
    msgs = data.get("thread", {}).get("messages", [])
    if not msgs:
        raise AgentEmailError(f"reply-all: no messages in {read_id}")
    if check_quiet:
        refuse_quiet_thread(_heard_on_gmail(msgs, identity), old_thread)
    if thread_id:
        # Whole-thread participants, one implementation shared with `read` (see
        # _reply_all_of for why a reply-all must not shrink to the latest message).
        ra = _reply_all_of(msgs, identity)
        if not ra["to"]:
            raise AgentEmailError(f"reply-all: message in {read_id} has no From header")
        return ra["to"].lower(), ra["cc"], ra["reply_to_message_id"]
    msg = next((m for m in msgs if m.get("id") == message_id), None) or msgs[-1]
    h = _headers_of(msg)
    sender = getaddresses([h.get("from", "")])
    sender_email = sender[0][1].lower() if sender else ""
    if not sender_email:
        raise AgentEmailError(f"reply-all: message in {read_id} has no From header")
    others = getaddresses([h.get("to", ""), h.get("cc", "")])
    cc, seen = [], {sender_email, *identity.addresses}
    for _name, email in others:
        e = email.lower()
        if not e or e in seen:
            continue
        seen.add(e)
        cc.append(email)
    return sender_email, ", ".join(cc), msg.get("id") or (message_id or "")


#: A thread no person has written on for this long is over: do not reopen it unasked. The
#: board's own limit (`project_audit.check_old_tasks`) is the same number.
QUIET_THREAD_DAYS = 30


def _now() -> "dt.datetime":
    return dt.datetime.now(dt.timezone.utc)


def refuse_quiet_thread(heard: "Sequence[tuple[str, dt.datetime | None]]",
                        old_thread: str | None = None) -> None:
    """Refuse a reply on a thread where the last word from a person is over
    QUIET_THREAD_DAYS old. `heard` is (sender, when) for each message a person other than
    the agent wrote; none, or none with a date, refuses nothing.

    An agent tidying its board found a two-month-old request it had dropped, and wrote to
    apologise and ask whether it was still wanted. Every fact in that mail was right, so the
    pre-send review passed it; only its age was wrong. The agent's own messages do not count:
    writing on an old thread must not make it young again."""
    dated = [h for h in heard if h[1]]
    if not dated or (old_thread or "").strip():
        return
    who, at = max(dated, key=lambda h: h[1])
    days = (_now() - at).days
    if days <= QUIET_THREAD_DAYS:
        return
    raise AgentEmailError(
        f"NOT SENT: nobody has written on this thread for {days} days (last: {who}, "
        f"{at:%Y-%m-%d}). Work quiet for over {QUIET_THREAD_DAYS} days is dropped, not "
        "reopened: close its card and send nothing. An open card, a promise nobody kept, or "
        "\"they were never told\" is not a reason to write. If a person asked for this "
        "message in the last few days, or it is a regular report they asked for, pass "
        "--old-thread \"<who asked, when and where>\".")


def _heard_on_gmail(msgs: list[dict], selves) -> "list[tuple[str, dt.datetime | None]]":
    """(sender, when) of each message a person other than the agent wrote."""
    out = []
    for m in msgs:
        h = _headers_of(m)
        sender = h.get("from", "")
        if not sender or _is_self(sender, selves) or _automation_of(h)["is_automated"]:
            continue
        out.append((sender, _header_time(h.get("date", ""))))
    return out


def dropped_participants(
    identity: EmailIdentity,
    *,
    message_id: str | None = None,
    thread_id: str | None = None,
    to: str | None,
    cc: str | None,
    runner=subprocess.run,
) -> list[str]:
    """Thread participants a manual-recipient reply would DROP (best-effort).

    A reply sent with explicit --to into an existing thread silently narrows the
    audience — the exact failure that hit hal (an answer on a
    4-person thread went to one person; the item's owner never saw it). This
    computes what reply-all WOULD target (latest non-self message's sender +
    To/Cc, via derive_reply_all) minus the agent itself and the chosen To/Cc.

    Best-effort by design: any read/parse failure returns [] rather than
    blocking a send the agent may legitimately need to make — the caller turns
    a NON-EMPTY result into a refusal, so only a confirmed drop blocks.
    """
    try:
        tid = thread_id
        if not tid and message_id:
            r = runner(
                ["gog", "gmail", "get", message_id, "--account", identity.account,
                 "--client", identity.client, "--json"],
                capture_output=True, text=True, timeout=30,
            )
            if r.returncode != 0:
                return []
            tid = json.loads(r.stdout).get("message", {}).get("threadId")
        if not tid:
            return []
        d_to, d_cc, _ = derive_reply_all(identity, thread_id=tid, runner=runner)
    except Exception:
        return []
    split = lambda s: {a.strip().lower() for a in (s or "").split(",") if a.strip()}
    participants = (split(d_to) | split(d_cc)) - identity.addresses
    return sorted(participants - split(to) - split(cc))


# --------------------------------------------------------------------------------------
# mark-read / archive — the turn's own-mailbox housekeeping pair
# --------------------------------------------------------------------------------------

def _remove_labels(
    identity: EmailIdentity,
    thread_ids: list[str],
    labels: str,
    *,
    runner=subprocess.run,
) -> list[dict]:
    """Remove LABELS from each thread as the agent. Per-thread results, keeps going.

    Shells out to `gog gmail thread modify` — gog's own token bucket handles auth, same
    as every other gog call in a turn. The previous implementation minted an access
    token itself via the macOS Keychain `security` call, which blocks FOREVER on a GUI
    prompt in non-interactive agent shells — never reintroduce
    a Keychain read here.

    Own-mailbox only: `identity.account` is always the AGENT's box, so this can never
    touch a sibling's mail. Label removal is reversible, which is why the turn procedure
    lets an agent do it as housekeeping without a human approval gate.
    """
    results = []
    for th in thread_ids:
        try:
            r = runner(
                ["gog", "gmail", "thread", "modify", th, "--remove", labels,
                 "--account", identity.account, "--client", identity.client],
                capture_output=True, text=True, timeout=30,
            )
        except subprocess.TimeoutExpired:
            results.append({"thread_id": th, "ok": False, "error": "timed out after 30s"})
            continue
        except FileNotFoundError:
            raise AgentEmailError(_gog_missing())
        if r.returncode == 0:
            results.append({"thread_id": th, "ok": True, "error": ""})
        else:
            err = (r.stderr or r.stdout or "").strip().replace("\n", " ")
            results.append({"thread_id": th, "ok": False, "error": err[:200]})
    return results


def mark_read(
    identity: EmailIdentity,
    thread_ids: list[str],
    *,
    runner=subprocess.run,
) -> list[dict]:
    """Remove the UNREAD label from each thread as the agent (API reads don't clear it)."""
    return _remove_labels(identity, thread_ids, "UNREAD", runner=runner)


def archive(
    identity: EmailIdentity,
    thread_ids: list[str],
    *,
    runner=subprocess.run,
) -> list[dict]:
    """Archive each thread out of the agent's OWN inbox — removes INBOX *and* UNREAD.

    Both labels in one call because that is exactly what the turn procedure asks for on a
    handled-or-not-actionable thread ("mark it read and archive it"): a thread left UNREAD
    in the archive still shows as unread mail, and re-surfaces on the next poll. Without
    this, `canopy email` would offer only `mark-read` and every agent would hand-roll the
    archive half as a raw `gog gmail thread modify … --remove INBOX`, rediscovering the
    flag spelling each turn.
    """
    return _remove_labels(identity, thread_ids, "INBOX,UNREAD", runner=runner)


# --------------------------------------------------------------------------------------
# preflight
# --------------------------------------------------------------------------------------

def _oauth_remedy(identity: EmailIdentity, stderr: str) -> list[str] | None:
    """Targeted fix for *API-not-enabled* failures (NOT a bad token — re-login won't help).

    The self-heal for the "accessNotConfigured" dead-end that stalled an echo turn on a
    fresh machine: gog is authed fine, but a Google API isn't enabled in the agent's
    OAuth project. Returns fix lines including the enable URL Google embeds, else None.
    """
    s = stderr or ""
    if not re.search(r"accessNotConfigured|SERVICE_DISABLED|has not been used in project|"
                     r"API has not been used", s, re.I):
        return None
    api = "A required Google API"
    am = re.search(r"([A-Z][\w ]*? API) has not been used", s)
    if am:
        api = am.group(1)
    url_m = re.search(r"https://console\.(?:developers|cloud)\.google\.com/\S+", s)
    lines = [
        f"FIX: {api} is not enabled for {identity.slug}'s OAuth project.",
        "     gog IS authed — this is NOT a token problem, so re-login won't fix it.",
        (f"     Enable it: {url_m.group(0).rstrip('.),')}" if url_m
         else "     Enable the API in the Google Cloud console for the agent's OAuth project."),
        "     Then wait ~1 min for it to propagate and re-run this preflight.",
    ]
    return lines


def granted_services(
    identity: EmailIdentity,
    *,
    runner=subprocess.run,
) -> set[str] | None:
    """Google services actually GRANTED for this identity's (account, client).

    Reads `clients_for_account` — gog's own record of what each stored account was
    authorized for — and returns the service-name set (e.g. {"gmail","drive","appscript"}).
    Returns None if gog is unavailable, the account isn't found, **or gog holds a token for
    this exact pair but publishes no scopes for it**, so the caller can decide whether
    "can't tell" is a hard failure (the doctor treats it as skip, not fail).

    That last case is why None must keep meaning "can't tell" and never "granted nothing":
    a client known only from the token store carries `services: None`, and reading it as an
    empty grant set would report a fully-authorized mailbox as missing every scope.

    NOTE the (account, client) pair: a mailbox authed under a DIFFERENT client reads as None
    here, same as no gog at all. Callers that need to tell those apart — the doctor does,
    because "authed under the wrong client" is a finding and "cannot look" is not — should
    use `clients_for_account`, which distinguishes them."""
    found = clients_for_account(identity.account, runner=runner)
    if found is None:
        return None
    for entry in found:
        if entry["client"] == identity.client:
            return entry["services"]
    return None


READ_TIMEOUT = 60  # seconds — a hung gog read/fetch must not hang the whole turn


def _attachments_of(msg: dict) -> list[dict]:
    """Walk a message payload's parts (recursively) for real attachments — a part with a
    filename AND a body.attachmentId. Returns [{attachment_id, filename, mime_type, size}].
    Surfacing the attachment_id here is the point: it's what `fetch_attachment` needs, and
    hand-walking the raw payload parts to find it is exactly what agents kept fumbling."""
    found: list[dict] = []

    def walk(part: dict) -> None:
        body = part.get("body", {}) or {}
        filename = part.get("filename") or ""
        if filename and body.get("attachmentId"):
            found.append({
                "attachment_id": body["attachmentId"],
                "filename": filename,
                "mime_type": part.get("mimeType", ""),
                "size": body.get("size"),
            })
        for sub in part.get("parts", []) or []:
            walk(sub)

    walk(msg.get("payload", {}) or {})
    return found


def _decode_mime(payload: dict, want: str) -> str:
    """Recursively concatenate the base64url-decoded parts of `payload` whose mimeType
    starts with `want`. gog's --json hands back base64 MIME parts (not decoded text) —
    this is the decode every read wrapper reimplemented (echo's bin/echo_read.py._plain)."""
    import base64
    out = ""
    body = payload.get("body", {}) or {}
    if payload.get("mimeType", "").startswith(want) and body.get("data"):
        out += base64.urlsafe_b64decode(body["data"] + "===").decode("utf-8", "replace")
    for part in payload.get("parts", []) or []:
        out += _decode_mime(part, want)
    return out


# Tags whose boundaries are line breaks once the markup is gone.
_HTML_BLOCK = r"p|div|br|tr|li|h[1-6]|table|blockquote|section|article|ul|ol|pre"


def _html_to_text(html: str) -> str:
    """Flatten an HTML mail body to readable plain text.

    Not a general-purpose renderer — just enough that an agent (and the human reading
    its turn) sees the words: script/style dropped, block boundaries become newlines,
    tags stripped, entities unescaped, runaway blank lines collapsed."""
    import html as _html
    t = re.sub(r"(?is)<(script|style)\b.*?</\1>", "", html)
    t = re.sub(r"(?is)<br\s*/?>", "\n", t)
    t = re.sub(rf"(?is)</(?:{_HTML_BLOCK})\s*>", "\n", t)
    t = re.sub(rf"(?is)<(?:{_HTML_BLOCK})\b[^>]*>", "\n", t)
    t = re.sub(r"(?s)<[^>]+>", "", t)          # every remaining tag
    t = _html.unescape(t)
    t = t.replace("\xa0", " ").replace("\r\n", "\n").replace("\r", "\n")
    t = "\n".join(ln.rstrip() for ln in t.split("\n"))
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


def _decode_body(payload: dict) -> str:
    """The message's readable text: text/plain when the sender provided it, else the
    text/html twin flattened.

    The fallback is load-bearing. A message whose ONLY body part is `text/html` — an
    out-of-office auto-reply is the canonical case — would decode to the empty string,
    so the fleet's sanctioned reader would render it as "(no plain-text body)" and an agent
    could not show the human what it had been handed without hand-rolling a raw gog +
    base64 read."""
    plain = _decode_mime(payload, "text/plain")
    if plain.strip():
        return plain
    return _html_to_text(_decode_mime(payload, "text/html"))


# Header evidence that a machine, not a person, generated a message. turn.md requires
# classifying on these BEFORE deciding an action — and warns about the spoof where a
# notification sets From: to a real human while Sender:/Auto-Submitted say machine.
_MACHINE_SENDER = re.compile(
    r"(noreply|no-reply|donotreply|do-not-reply|bounces?|mailer-daemon|"
    r"notification|notifications|automated)[@.-]", re.I)


# A no-reply FROM address. Narrower than `_MACHINE_SENDER` on purpose: `From:` is the
# address a person writes from, so only the addresses no person uses. Needed because
# plenty of machine mail carries no Sender: header at all — SES event receipts from
# `no-reply@sns.amazonaws.com` read as human and would start a read-mode session per
# receipt. Mirrors the canopy-web runner's gate.
_NOREPLY_FROM = re.compile(
    r"(?:^|[<\s\"])(?:noreply|no-reply|donotreply|do-not-reply|mailer-daemon|postmaster)@",
    re.I)


# A RECIPIENT no person reads. Matched on the whole local part, so it also
# catches the prefixed forms `_NOREPLY_FROM` deliberately does not — above all
# `comments-noreply@docs.google.com`, which is where a reply derived from a Google Docs
# comment notification goes (those carry no Reply-To). Gmail accepts the send, the bounce
# arrives later, and the next reply-all on that thread is addressed to the bounce's own
# sender, `mailer-daemon@…`. Both sends report success and reach nobody.
_UNDELIVERABLE_LOCAL = re.compile(
    r"^(?:(?:.*[-_.+])?(?:noreply|no-reply|donotreply|do-not-reply)"
    r"|mailer-daemon|postmaster)$", re.I)


def undeliverable_recipients(*fields: str | None) -> list[str]:
    """The addresses in the given To/Cc values that no person reads, in order, de-duplicated."""
    from email.utils import getaddresses
    found: list[str] = []
    for _, addr in getaddresses([f or "" for f in fields]):
        local = addr.rpartition("@")[0]
        if local and _UNDELIVERABLE_LOCAL.match(local) and addr not in found:
            found.append(addr)
    return found


def _refuse_undeliverable(to: str | None, cc: str | None) -> None:
    bad = undeliverable_recipients(to, cc)
    if bad:
        raise AgentEmailError(
            "refusing to send to an address no person reads: " + ", ".join(bad) + ". "
            "It would report success and reach nobody. A Google Docs comment "
            "is answered on its comment thread (`gog drive comments reply <fileId> "
            "<commentId>`), not by email; otherwise address the person with --to."
        )


def _automation_of(h: dict) -> dict:
    """Classify a message as machine- or human-generated from its headers alone."""
    auto_submitted = h.get("auto-submitted", "")
    precedence = h.get("precedence", "")
    sender = h.get("sender", "")
    x_autoreply = h.get("x-autoreply", "")
    automated = bool(
        (auto_submitted and auto_submitted.strip().lower() != "no")
        or precedence.strip().lower() in {"bulk", "list", "junk", "auto_reply"}
        or (x_autoreply and x_autoreply.strip().lower() not in {"", "no"})
        or (sender and _MACHINE_SENDER.search(sender))
        or _NOREPLY_FROM.search(h.get("from", ""))
    )
    return {"auto_submitted": auto_submitted, "precedence": precedence,
            "sender": sender, "is_automated": automated}


def _is_quote_boundary(stripped: str) -> bool:
    """The first line of a quoted reply chain: `>`, `On … wrote:`, or `-----Original`."""
    return (
        stripped.startswith(">")
        or (stripped.startswith("On ") and stripped.endswith("wrote:"))
        or stripped.startswith("-----Original")
    )


def _split_quoted_tail(text: str) -> tuple[str, str]:
    """(the message's own prose, the quoted reply chain below it)."""
    lines = text.splitlines()
    for i, ln in enumerate(lines):
        if _is_quote_boundary(ln.strip()):
            return "\n".join(lines[:i]).strip(), "\n".join(lines[i:]).strip()
    return text.strip(), ""


def inline_replies(tail: str, others: list[str]) -> str:
    """Answers typed BETWEEN quoted lines (a reply written inline, under each question).

    `_split_quoted_tail` cuts at the first boundary, so a reply that opens with
    `On … wrote:` and answers inline has an empty body and every answer in its tail.
    The `>` prefix cannot tell answer from quote: Gmail's plain part prefixes an inline
    answer's first line with `> ` like the quote around it. Content can: a tail line
    found in no sibling message (`others`) was typed in THIS one. Each run of such lines
    comes back under the last few quoted lines above it (as `> `), so the answer keeps
    its question. With no siblings to compare against, only unprefixed lines count.
    "" when nothing in the tail is new."""
    corpus = [_normalize_for_match(o) for o in others if o]
    out: list[str] = []
    context: list[str] = []
    answer: list[str] = []

    def flush() -> None:
        text = "\n".join(answer).strip()
        if text:
            out.append("\n".join(f"> {c}" for c in context[-3:]) + "\n" + text)
        answer.clear()

    for ln in tail.splitlines():
        s = _unquote(ln).strip()
        if not s or _ATTRIBUTION.match(s):
            continue
        n = _normalize_for_match(s)
        new = (not any(n in c for c in corpus)) if corpus else not ln.lstrip().startswith(">")
        if new:
            answer.append(s)
        else:
            if answer:
                flush()
                context = []
            context.append(s)
    flush()
    return "\n\n".join(out)


def _trim_quoted_tail(text: str) -> str:
    """Drop the quoted reply chain (echo_read.py._trim_quotes). Keeps the message's own
    prose, sheds the history."""
    return _split_quoted_tail(text)[0]


def _unquote(text: str) -> str:
    """Strip the `>` / `>>` quote prefixes so a quoted block reads as its original text."""
    out = []
    for ln in text.splitlines():
        s = ln.lstrip()
        while s.startswith(">"):
            s = s[1:].lstrip()
        out.append(s)
    return "\n".join(out)


_MD_LINK = re.compile(r"\[([^\]]*)\]\([^)\s]*\)")
_URL = re.compile(r"<?https?://[^\s>]+>?")
_MD_EMPHASIS = re.compile(r"[*_`]")


def _normalize_for_match(text: str) -> str:
    """Collapse all whitespace — quoting re-wraps lines, so newline placement cannot be
    part of the comparison. Lowercased; punctuation kept (it is signal, not noise).

    Markup is NOT signal: an agent's stored body is the markdown it sent, and a reply
    quotes the rendered mail — `[text](url)` arrives as `text <url>`, `**bold**` as
    `*bold*`. So link syntax, URLs and emphasis markers go on both sides."""
    text = _MD_LINK.sub(r"\1", text)
    text = _URL.sub(" ", text)
    text = _MD_EMPHASIS.sub("", text)
    return " ".join(text.split()).lower()


# An attribution line starts each quoted block: Gmail's "On <date> <name> <addr> wrote:",
# Outlook's "-----Original Message-----", or a bare "From: " header block.
_ATTRIBUTION = re.compile(
    r"^\s*(?:On\s.*\bwrote:\s*$|-----Original Message-----\s*$|From:\s.+$)",
    re.IGNORECASE,
)

# Below this many characters a block is a signature fragment or a stray line, not a
# message worth surfacing — matching it would be noise either way.
_MIN_BLOCK_CHARS = 80

# A block is "seen" if this many of its leading words appear in a sibling message.
_SHINGLE_WORDS = 12


def _quoted_blocks(tail: str) -> list[str]:
    """The quoted chain, un-quoted and split into one block per attributed message."""
    plain = _unquote(tail)
    blocks, current = [], []
    for ln in plain.splitlines():
        if _ATTRIBUTION.match(ln) and current:
            blocks.append("\n".join(current).strip())
            current = [ln]
        else:
            current.append(ln)
    if current:
        blocks.append("\n".join(current).strip())
    return [b for b in blocks if b]


def unseen_quoted(tail: str, sibling_bodies: "list[str]") -> str:
    """The part of a quoted tail that NO message in the thread accounts for.

    Normally a quoted tail is pure duplication — the history is already in the thread as
    its own messages, which is why `body_text` sheds it. But when a human takes a thread
    off-list and later adds the agent back, the messages exchanged meanwhile were never
    delivered to the agent's mailbox: they exist ONLY inside the quoted tail of whatever
    message re-added it. Trimming then deletes the entire reason the agent was brought
    back, and it does so silently — the read looks complete because every message the
    agent HAS is present and intact.

    Matching is by CONTENT, not by parsing the attribution's date: quoting re-wraps lines
    but does not rewrite words, so a normalized leading shingle either appears in a sibling
    body or it does not. Comparing (sender, date) instead would mean parsing Gmail's
    human-formatted attribution line against RFC-2822 headers, which is fragile in a way
    that fails toward "seen" — the wrong direction for a check whose whole job is to notice
    something missing.
    """
    corpus = _normalize_for_match(" \n ".join(sibling_bodies))
    unseen = []
    for block in _quoted_blocks(tail):
        norm = _normalize_for_match(block)
        if len(norm) < _MIN_BLOCK_CHARS:
            continue
        words = norm.split()
        # Skip the attribution line itself when probing: it is generated by the quoting
        # client and never appears verbatim in the message it attributes.
        body_words = words[_SHINGLE_WORDS:] if _ATTRIBUTION.match(block.splitlines()[0] or "") else words
        probe = " ".join(body_words[:_SHINGLE_WORDS])
        if probe and probe not in corpus:
            unseen.append(block)
    return "\n\n".join(unseen).strip()


def _reply_all_of(raw_messages: list[dict], selves) -> dict:
    """Compute reply-all recipients for a thread: To = the latest non-self sender, Cc =
    EVERY participant of the WHOLE thread (each message's From/To/Cc) minus self and the
    To, deduped — the latest message's recipients first, then the rest in thread order;
    reply_to_message_id = that latest message's id. derive_reply_all's thread mode calls
    this, and `read` computes it from the already-parsed messages in ONE gog read.

    Whole-thread, not latest-message, because a reply to a SUBSET is routine and must not
    shrink everyone else's thread. Example: A opens a thread to the agent cc'ing five
    colleagues; B replies to the agent + one colleague only; a latest-message reply-all
    would derive To=B, Cc=that colleague, dropping the person who asked and four of the
    five cc's, against the promise that "a reply-all goes to the thread's own
    participants". Narrowing stays possible, but explicit (`--narrow`).

    `selves` is the identity (or its addresses): every one of the agent's own addresses
    is "self", so its earlier reply from another of them is not the message replied to
    and never lands on its own Cc."""
    from email.utils import getaddresses
    if not raw_messages:
        return {"to": "", "cc": "", "reply_to_message_id": ""}
    mine = _own(selves)
    latest = next((m for m in reversed(raw_messages)
                   if not _is_self(_headers_of(m).get("from", ""), mine)), raw_messages[-1])
    h = _headers_of(latest)
    sender = [e for _, e in getaddresses([h.get("from", "")]) if e]
    to = sender[0] if sender else ""
    cc, seen = [], {*mine, to.lower()}

    def add(values):
        for _, e in getaddresses(values):
            el = e.lower()
            if e and el not in seen:
                seen.add(el)
                cc.append(e)

    add([h.get("to", ""), h.get("cc", "")])
    for m in raw_messages:
        mh = _headers_of(m)
        add([mh.get("from", ""), mh.get("to", ""), mh.get("cc", "")])
    return {"to": to, "cc": ", ".join(cc), "reply_to_message_id": latest.get("id", "")}


def resolve_thread_id(identity: EmailIdentity, ref: str, *, runner=subprocess.run) -> str:
    """A Gmail THREAD id for `ref`, which may be an RFC 822 Message-ID instead.

    A turn that came in by the resend-to-canopy-mailbox retry carries the SES
    `<...@email.amazonses.com>` Message-ID as `trigger.message_id`, and gog answers that
    with "Invalid id value". Gmail indexes every message by its
    Message-ID header (`rfc822msgid:`), so look the thread up. A real thread id (16 hex
    digits, no `@`) is returned untouched, with no extra gog call."""
    ref = (ref or "").strip()
    if "@" not in ref:
        return ref
    msgid = ref.strip("<>")
    rows = search_threads(identity, f"rfc822msgid:{msgid}", limit=1, runner=runner)
    if not rows or not rows[0].get("id"):
        raise AgentEmailError(
            f"read: {ref} is an email Message-ID, not a Gmail thread id, and {identity.account} "
            "has no message with that Message-ID (a canopy conversation id is a UUID; pass a "
            "16-hex Gmail thread id, or a Message-ID this mailbox received)")
    return str(rows[0]["id"])


def read_thread(
    identity: EmailIdentity,
    thread_id: str,
    *,
    runner=subprocess.run,
) -> dict:
    """Read a Gmail THREAD as the agent → a normalized dict the fleet can rely on:
      {thread_id,
       messages: [{message_id, from, to, cc, subject, date, snippet, body_text,
                   quoted_unseen,
                   attachments: [{attachment_id, filename, mime_type, size}],
                   auto_submitted, precedence, sender, is_automated}],
       reply_all: {to, cc, reply_to_message_id},
       has_unseen_quoted,
       unsent_drafts: [message_id]}

    `messages` holds mail that was actually sent; an unsent draft on the thread is listed
    only in `unsent_drafts`, which tells a later turn a reply is already parked here.

    `body_text` is the message's readable text (base64 MIME parts decoded, quoted reply
    tail trimmed) — text/plain when present, otherwise the text/html twin flattened, so an
    HTML-only message (a classic out-of-office auto-reply) is never returned blank.
    `quoted_unseen` is the part of a message's quoted tail that NO other message in the
    thread accounts for, and `has_unseen_quoted` flags a thread carrying any. It is empty
    on an ordinary reply chain, where the history duplicates messages already present. It
    is NON-empty exactly when a human took the thread off-list and added the agent back:
    those messages were never delivered here and exist only inside the tail, so trimming
    alone deletes the whole reason the agent was re-added — silently, because every message
    the agent HAS still reads complete. When it is non-empty, READ IT: it is inbound mail
    that reached you by no other route.
    `is_automated` answers turn.md's classify-the-machine-mail-FIRST step from the
    `Auto-Submitted` / `Precedence` / `Sender` headers, which are carried alongside it so
    an agent needn't drop to raw gog to triage. `reply_all` is the ready recipient set
    (latest non-self sender = To, the rest = Cc, minus self). Together those are the whole reason agents hand-rolled read wrappers
    (echo's bin/echo_read.py) — folded into the engine so they don't. `gog gmail read` is a
    THREAD reader and 404s on a bare message id (the bug that bit echo live — see
    derive_reply_all). Uses --json because the default text view omits Cc and attachment ids.
    This is the fleet's sanctioned inbound READ path. `thread_id` may also be an RFC 822
    Message-ID (`<...@...>`), resolved to its thread first (`resolve_thread_id`)."""
    thread_id = resolve_thread_id(identity, thread_id, runner=runner)
    r = runner(
        ["gog", "gmail", "read", thread_id, "--account", identity.account,
         "--client", identity.client, "--json"],
        capture_output=True, text=True, timeout=READ_TIMEOUT,
    )
    if r.returncode != 0:
        raise AgentEmailError(
            f"read: could not read thread {thread_id} as {identity.account}: "
            f"{(r.stderr or '').strip()[:200]} "
            "(pass a THREAD id — gog reads threads, not bare message ids)"
        )
    try:
        data = json.loads(r.stdout)
    except ValueError:
        raise AgentEmailError(f"read: unparseable gog read output for {thread_id}")
    raw = data.get("thread", {}).get("messages", [])
    # An unsent draft is not a message: Gmail returns it in the thread, last, From the
    # agent. Left in, it reads as "the agent replied" -- dangling_threads drops the thread
    # ("the ball is with them") and turn.md's newest-message-is-mine rule says mark it read,
    # so the reply parked at the approval gate vanishes from the one sweep meant to find it.
    unsent_drafts = [m.get("id") for m in raw if "DRAFT" in (m.get("labelIds") or ())]
    raw = [m for m in raw if "DRAFT" not in (m.get("labelIds") or ())]
    messages, tails = [], []
    for m in raw:
        h = _headers_of(m)
        body, tail = _split_quoted_tail(_decode_body(m.get("payload", {}) or {}))
        tails.append(tail)
        messages.append({
            "message_id": m.get("id"),
            "from": h.get("from", ""),
            "to": h.get("to", ""),
            "cc": h.get("cc", ""),
            "subject": h.get("subject", ""),
            "date": h.get("date", ""),
            "snippet": m.get("snippet", ""),
            "body_text": body,
            "inline_replies": "",
            "attachments": _attachments_of(m),
            **_automation_of(h),
            # The inbound-email table's row for this message (`canopy email why` explains it).
            "inbox_row": inbox_rules.classify(
                inbox_rules.message_from_gmail(m, identity.account)).row,
        })

    # Surface quoted history that no message in this thread accounts for — the off-list
    # exchange an agent was never sent. Computed after the loop because it needs every
    # sibling body as the corpus.
    bodies = [msg["body_text"] for msg in messages]
    # Nothing above the quote → maybe an inline reply, where the answers ARE the
    # message. Without this the reader returned an empty body for a reply that answered
    # seven questions. Top-posted replies are untouched.
    for i, (msg, tail) in enumerate(zip(messages, tails)):
        if tail and not msg["body_text"]:
            sibs = [b for j, b in enumerate(bodies) if j != i] + \
                   [t for j, t in enumerate(tails) if j != i]
            msg["inline_replies"] = inline_replies(tail, sibs)
            if msg["inline_replies"]:
                msg["body_text"] = msg["inline_replies"]
    bodies = [msg["body_text"] for msg in messages]
    for msg, tail in zip(messages, tails):
        others = [b for b in bodies if b is not msg["body_text"]]
        msg["quoted_unseen"] = unseen_quoted(tail, others) if tail else ""

    return {
        "thread_id": thread_id,
        "messages": messages,
        "reply_all": _reply_all_of(raw, identity),
        "has_unseen_quoted": any(msg["quoted_unseen"] for msg in messages),
        "unsent_drafts": unsent_drafts,
    }


def why_thread(identity: EmailIdentity, thread_id: str, *, runner=subprocess.run) -> dict:
    """Which row of the inbound-email table (``inbox_rules``) a thread lands in, and why.

    Classifies the NEWEST message not written by the agent itself — the one that would
    start a turn — exactly as the runner does, and reports the row labels the thread
    already carries, so a thread archived by a Gmail filter (which cannot say why) and one
    archived by the runner read the same way. ``{thread_id, message_id, from, subject, row,
    bucket, label, evidence, thread_labels, in_inbox, unread}``."""
    r = runner(["gog", "gmail", "thread", "get", thread_id, "--account", identity.account,
                "--client", identity.client, "--json"],
               capture_output=True, text=True, timeout=READ_TIMEOUT)
    if r.returncode != 0:
        raise AgentEmailError(f"why: could not read thread {thread_id} as {identity.account}: "
                              f"{(r.stderr or '').strip()[:200]}")
    try:
        data = json.loads(r.stdout or "{}")
    except ValueError:
        raise AgentEmailError(f"why: unparseable gog output for {thread_id}")
    msgs = data.get("messages") or (data.get("thread") or {}).get("messages") or []
    if not msgs:
        raise AgentEmailError(f"why: thread {thread_id} has no messages")
    inbound = [m for m in msgs if not _is_self(_headers_of(m).get("from", ""), identity)]
    newest = (inbound or msgs)[-1]
    msg = inbox_rules.message_from_gmail(newest, identity.account)
    verdict = inbox_rules.classify(msg)
    if not inbound:
        verdict = inbox_rules.Verdict(verdict.row, verdict.bucket,
                                      verdict.evidence + " (every message is the agent's own)")
    label_ids: set[str] = set()
    for m in msgs:
        label_ids.update(m.get("labelIds") or ())
    names = {}
    lr = runner(["gog", "gmail", "labels", "list", "--account", identity.account,
                 "--client", identity.client, "--json"],
                capture_output=True, text=True, timeout=READ_TIMEOUT)
    if lr.returncode == 0:
        try:
            names = {lb.get("id"): lb.get("name") for lb in json.loads(lr.stdout).get("labels") or []}
        except ValueError:
            names = {}
    rows = set(inbox_rules.ROWS)
    newest_labels = set(newest.get("labelIds") or ())
    return {
        "thread_id": thread_id,
        "message_id": newest.get("id"),
        "from": msg.from_,
        "subject": msg.subject,
        "row": verdict.row,
        "bucket": verdict.bucket,
        "label": verdict.label,
        "evidence": verdict.evidence,
        "thread_labels": sorted(n for n in (names.get(i, i) for i in label_ids) if n in rows),
        "in_inbox": "INBOX" in newest_labels,
        "unread": "UNREAD" in newest_labels,
    }


def fetch_attachment(
    identity: EmailIdentity,
    message_id: str,
    attachment_id: str,
    *,
    out_dir: str | None = None,
    runner=subprocess.run,
) -> dict:
    """Download ONE attachment as the agent → {message_id, attachment_id, path, bytes,
    cached, saved_to}.

    Two gotchas this wraps so no agent re-fumbles them (both seen live in an ACE turn):
      - `gog gmail attachment` has NO `-o`/`--out` flag. It writes the bytes into gog's
        cache dir and emits JSON `{bytes, cached, path}` — read `.path`; there is no
        base64 `data` field to decode.
      - The subcommand is `attachment` (singular); the attachment_id comes from walking
        the thread payload (use `read_thread`, whose `attachments[]` hands it to you).
    With out_dir, the cached file is copied there and `saved_to` is that path. To parse an
    xlsx/docx, use Python stdlib (zipfile + xml) — the runtime env is externally-managed,
    so a `pip install openpyxl` fails; don't reach for it."""
    r = runner(
        ["gog", "gmail", "attachment", message_id, attachment_id,
         "--account", identity.account, "--client", identity.client, "--json"],
        capture_output=True, text=True, timeout=READ_TIMEOUT,
    )
    if r.returncode != 0:
        raise AgentEmailError(
            f"fetch-attachment: gog failed for {message_id}/{attachment_id} "
            f"as {identity.account}: {(r.stderr or '').strip()[:200]}"
        )
    try:
        data = json.loads(r.stdout)
    except ValueError:
        raise AgentEmailError("fetch-attachment: unparseable gog attachment output")
    path = data.get("path")
    if not path:
        raise AgentEmailError(
            f"fetch-attachment: gog returned no path (keys: {sorted(data)})"
        )
    saved_to = None
    if out_dir:
        import shutil
        os.makedirs(out_dir, exist_ok=True)
        saved_to = os.path.join(out_dir, os.path.basename(path))
        shutil.copyfile(path, saved_to)
    return {
        "message_id": message_id,
        "attachment_id": attachment_id,
        "path": path,
        "bytes": data.get("bytes"),
        "cached": data.get("cached"),
        "saved_to": saved_to,
    }


def _staged_name(filename: str, taken: set[str]) -> str:
    """A safe, unique on-disk name that keeps the sender's filename and extension.

    The name is what the recipient sees: gog attaches a file under its basename, so a
    cache path like `<msg>_<att>_attachment.bin` arrives as an unopenable .bin.
    Path separators are stripped so a hostile filename cannot escape the
    staging dir; a repeat name gets a ` (2)` suffix the way a mail client would."""
    base = os.path.basename((filename or "").replace("\\", "/")).strip() or "attachment"
    stem, ext = os.path.splitext(base)
    name, n = base, 2
    while name in taken:
        name = f"{stem} ({n}){ext}"
        n += 1
    taken.add(name)
    return name


def collect_thread_attachments(
    identity: EmailIdentity,
    thread_id: str,
    *,
    out_dir: str | None = None,
    message_id: str | None = None,
    runner=subprocess.run,
) -> list[dict]:
    """Download EVERY attachment on a thread → [{filename, path, saved_to, message_id, ...}].

    This is the forward path. Re-attaching an inbound document by hand is a
    `email read` → eyeball the attachment ids → N× `fetch-attachment` → N× `--attach`
    round trip that agents skip, degrading the forward into a body-text summary
    instead. One call, so the cheap thing
    and the correct thing are the same thing.

    `saved_to` is the file to attach: a copy staged under the ORIGINAL filename (in
    out_dir, else a fresh temp dir). `path` is gog's cache file, whose name is an
    internal id — attaching that sent recipients `*_attachment.bin`.

    De-duplicates by (filename, size): a thread whose attachment was quoted forward and
    back carries the same file on several messages, and a forward should not ship it
    three times. message_id restricts the walk to one message (a single-message forward).
    """
    import shutil
    thread = read_thread(identity, thread_id, runner=runner)
    stage = out_dir or tempfile.mkdtemp(prefix="canopy-fwd-")
    os.makedirs(stage, exist_ok=True)
    seen: set[tuple[str, object]] = set()
    taken: set[str] = set()
    out: list[dict] = []
    for msg in thread.get("messages", []):
        if message_id and msg.get("message_id") != message_id:
            continue
        for att in msg.get("attachments", []):
            key = (att.get("filename", ""), att.get("size"))
            if key in seen:
                continue
            seen.add(key)
            got = fetch_attachment(
                identity, msg["message_id"], att["attachment_id"], runner=runner,
            )
            saved_to = os.path.join(stage, _staged_name(att.get("filename", ""), taken))
            shutil.copyfile(got["path"], saved_to)
            out.append({**got, "saved_to": saved_to,
                        "filename": att.get("filename", ""),
                        "mime_type": att.get("mime_type", "")})
    return out


# --------------------------------------------------------------------------------------
# forward — a real forward, not a summary
# --------------------------------------------------------------------------------------

def forward_subject(subject: str) -> str:
    """`Fwd: <subject>`, without stacking a second prefix on an already-forwarded one."""
    subject = (subject or "").strip()
    return subject if re.match(r"(?i)^(fwd?|fw):", subject) else f"Fwd: {subject}"


def forward_body(note: str, msg: dict) -> str:
    """The agent's note, then the original message under Gmail's forward header block.

    Same shape Gmail writes, so a human (or an expense system) reads the result as the
    original mail rather than the agent's retelling of it."""
    header = [
        "---------- Forwarded message ---------",
        f"From: {msg.get('from', '')}",
        f"Date: {msg.get('date', '')}",
        f"Subject: {msg.get('subject', '')}",
        f"To: {msg.get('to', '')}",
    ]
    if msg.get("cc"):
        header.append(f"Cc: {msg['cc']}")
    original = (msg.get("body_text") or "").replace("\r\n", "\n").strip()
    parts = [note.strip()] if note and note.strip() else []
    parts += ["\n".join(header), original]
    return "\n\n".join(parts) + "\n"


def forward(
    identity: EmailIdentity,
    thread_id: str,
    *,
    to: str,
    note: str = "",
    cc: str | None = None,
    message_id: str | None = None,
    dry_run: bool = False,
    runner=subprocess.run,
) -> dict:
    """Forward one message of a thread (default: the latest) — original headers, body and
    every attachment under its real filename.

    Exists because the fleet's send rails block raw `gog gmail send`, and `send
    --attach-from-thread` is a NEW message: agents were writing a summary of the mail and
    re-attaching the files, which is not what "forward this" asks for. The pre-send review
    is keyed to `note` only — the quoted original is not the agent's prose."""
    thread = read_thread(identity, thread_id, runner=runner)
    msgs = thread.get("messages", [])
    if message_id:
        msgs = [m for m in msgs if m.get("message_id") == message_id]
    if not msgs:
        raise AgentEmailError(
            f"forward: no message {message_id or ''} in thread {thread_id}".replace("  ", " ")
        )
    msg = msgs[-1]
    atts = collect_thread_attachments(
        identity, thread_id, message_id=msg["message_id"], runner=runner,
    )
    return send(
        identity, to=to, cc=cc, subject=forward_subject(msg.get("subject", "")),
        body_text=forward_body(note, msg),
        attachments=[a["saved_to"] for a in atts],
        dry_run=dry_run, review_text=note, runner=runner,
    )


# --------------------------------------------------------------------------------------
# the owed-reply sweep — threads where the ball is with US
# --------------------------------------------------------------------------------------
#
# A turn driven by NEW INBOUND cannot see the failure that actually costs a relationship:
# a thread where someone asked us something and we never answered. Such a thread produces
# no new mail by definition — the counterpart is waiting on us — so the quieter the inbox,
# the more certain the miss. It is inbox STATE, not an inbox EVENT, and it needs its own
# query.
#
# Measured cost: ACE went 42 days without replying to a partner who had answered all three
# of its scoping questions and attached the file it asked for. The deliverable he was
# waiting on had been finished for a week and simply sat there. Nobody noticed, because
# nothing in a turn ever looked. ACE fixed the reachability of
# its own aging section; every other agent had no such section to reach, and neither did
# agent-core/turn.md. So the sweep lives here, as a fleet capability, and turn.md Step 2
# mandates it before any early return.
#
# DETECTION IS NOT A VERDICT — and getting that backwards is its own failure mode. "Their
# last message, no reply from us" finds a DANGLING thread. It does not establish that a
# reply is owed.
#
# The discriminator is HANDLED-NESS, not age. An agent turn is synchronous: mail arrives,
# the agent fires, the session concludes. So a thread a turn LOOKED AT and closed out
# without replying was a DECISION — the exchange finished, or it moved to Slack, or the
# answer wasn't good enough and a human ended it. The thread is residue. The failure worth
# catching is the opposite one: a thread NOTHING ever disposed of.
#
#   unread -> nothing concluded on it. Either no turn ever looked (the implicit failure),
#             or a manual-mode draft is parked at the approval gate. Both are LIVE.
#   read   -> a turn saw it and disposed of it. Not a debt. Archive it.
#
# Read-state is a PROXY for "a turn disposed of this", and its limits are real: a human
# reading the mailbox, or a bulk mark-all-read, mutes a genuine miss. It is nevertheless
# the best signal that exists — agents keep no per-thread turn record — and it beats age,
# which gets the right answer only by accident.

SEARCH_TIMEOUT = 90  # seconds — a hung gog search must not hang the whole turn
OWED_DEFAULT_DAYS = 90
OWED_DEFAULT_LIMIT = 200
# Age does not decide the disposition (handled-ness does). It qualifies an UNREAD
# thread: past this, nobody looked for a long time AND the answer may be moot, so the move
# is usually to close it rather than answer it cold (ACE inbox-triage §4b, "a STALE inbound
# is closed, not answered late").
STALE_AFTER_DAYS = 14


def search_threads(
    identity: EmailIdentity,
    query: str,
    *,
    limit: int = OWED_DEFAULT_LIMIT,
    every_page: bool = True,
    runner=None,
) -> list[dict]:
    """Run a Gmail search as the agent → the thread rows gog returns, capped at `limit`.

    `--all` because Gmail paginates at 50 and a first-page-only sweep is a sweep with a
    silent horizon — old human threads hide behind newer noise exactly the way the
    counterpart we owe hides behind everything.

    NOTE on the row shape: gog's `from` is the thread's FIRST sender and `date` is its
    LAST message's date. Neither answers "who spoke last", which is the only question
    this sweep asks — hence the per-thread read in `owed_replies`.

    `every_page=False` asks for one page of `limit`: a look, not a sweep.
    """
    runner = runner or subprocess.run
    pages = ["--all", "--max", "100"] if every_page else ["--max", str(limit)]
    # The query stands after `--`: one that starts with a minus (`-from:…`) is no flag.
    cmd = ["gog", "gmail", "search", "--account", identity.account,
           "--client", identity.client, "--json", *pages, "--", query]
    try:
        r = runner(cmd, capture_output=True, text=True, timeout=SEARCH_TIMEOUT)
    except FileNotFoundError:
        raise AgentEmailError(_gog_missing())
    except subprocess.TimeoutExpired:
        raise AgentEmailError(f"search: gog timed out after {SEARCH_TIMEOUT}s on {query!r}")
    if r.returncode != 0:
        raise AgentEmailError(
            f"search: gog failed for {identity.account}: {(r.stderr or '').strip()[:200]}"
        )
    try:
        data = json.loads(r.stdout)
    except ValueError:
        raise AgentEmailError(f"search: unparseable gog search output for {query!r}")
    return (data.get("threads") or [])[:limit]


def _own(selves) -> frozenset:
    """The agent's own addresses, lowercased, from an identity, one address, or several.

    An agent may answer at more than one address (a Gmail mailbox and an SES one), so
    every "is this us?" check takes the whole set — testing one address calls the
    agent's own reply from its other address someone else's."""
    if isinstance(selves, EmailIdentity):
        return selves.addresses
    if isinstance(selves, str):
        selves = [selves]
    return frozenset(a.strip().lower() for a in selves if a and a.strip())


def _is_self(addr: str, selves) -> bool:
    """Is this From: header us? Matched on the ADDRESS inside the display name —
    `Echo <echo@dimagi-ai.com>` is us and a raw string compare says otherwise. `selves`
    is the identity (or its addresses): any of the agent's own addresses counts."""
    from email.utils import getaddresses
    mine = _own(selves)
    return any(e.lower() in mine for _, e in getaddresses([addr or ""]))


def _header_time(date_header: str) -> "dt.datetime | None":
    from email.utils import parsedate_to_datetime
    try:
        when = parsedate_to_datetime(date_header)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    return when if when.tzinfo else when.replace(tzinfo=dt.timezone.utc)


def _age_days(date_header: str, now: "dt.datetime") -> int | None:
    when = _header_time(date_header)
    return None if when is None else max(0, (now - when).days)


def _owner_predates(owner: dict, date_header: str) -> bool:
    """True when a FINISHED owner's last turn is older than the message `date_header`.

    Unparseable on either side → False: keep the owner, exactly as before this check.
    """
    if owner.get("live"):
        return False
    from email.utils import parsedate_to_datetime
    try:
        sent = parsedate_to_datetime(date_header)
        last = dt.datetime.fromisoformat(str(owner.get("last_at") or "").replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return False
    if sent is None:
        return False
    sent = sent if sent.tzinfo else sent.replace(tzinfo=dt.timezone.utc)
    last = last if last.tzinfo else last.replace(tzinfo=dt.timezone.utc)
    return sent > last


#: How far back a FINISHED canopy-web turn still counts as owning its thread. A
#: queued/claimed/running turn always does. A chat session is a conversation the
#: principal resumes at will — ten turns over two days on one email thread is the
#: shape that motivated this — so "finished" does not mean "let go".
OWNER_WINDOW_DAYS = 7

_LIVE_TURN_STATUSES = ("queued", "claimed", "running")


def harness_turn_owners(
    slug: str,
    *,
    now: "dt.datetime | None" = None,
    window_days: int = OWNER_WINDOW_DAYS,
    caller=None,
) -> dict[str, dict]:
    """Map Gmail thread id → the canopy-web turn that is working it.

    canopy-web keys a turn to an inbound thread in `origin_ref.thread_key` — a chat
    started from an email, an email-triggered turn, a dispatch on that ref. Those turns
    can run on ANY runner, so neither read-state nor `live-turns.sh` (local processes
    only) can see them. Asking canopy-web is the only way to know a thread has an owner.

    Newest matching turn wins. A turn counts if it is live, or it last moved within
    `window_days`. FAIL-SOFT: any error (no PAT, canopy-web down, odd payload) returns
    {} — the sweep then bands exactly as it did before this existed, which is the safe
    direction: it may over-report a thread, never hide one.
    """
    now = now or dt.datetime.now(dt.timezone.utc)
    if caller is None:
        from orchestrator.canopy_web import call as caller
    try:
        turns = caller("GET", f"/api/harness/turns/?agent={slug}&limit=200")
    except Exception:
        return {}
    if isinstance(turns, dict):  # tolerate a paginated / wrapped envelope
        turns = turns.get("items") or turns.get("results") or turns.get("result") or []
    if not isinstance(turns, list):
        return {}

    def when(t: dict):
        for k in ("finished_at", "started_at", "claimed_at", "created_at"):
            v = t.get(k)
            if v:
                try:
                    w = dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
                except ValueError:
                    continue
                return w if w.tzinfo else w.replace(tzinfo=dt.timezone.utc)
        return None

    cutoff = now - dt.timedelta(days=window_days)
    owners: dict[str, dict] = {}
    for t in turns:
        if not isinstance(t, dict):
            continue
        ref = t.get("origin_ref") or {}
        # A chat or dispatch keys the thread in `thread_key`; an EMAIL-triggered turn
        # records the inbound thread as `thread_id` and carries no `thread_key`. Both
        # name the thread the turn owns.
        key = (ref.get("thread_key") or ref.get("thread_id")) if isinstance(ref, dict) else None
        if not key:
            continue
        last = when(t)
        live = t.get("status") in _LIVE_TURN_STATUSES
        if not live and (last is None or last < cutoff):
            continue
        prev = owners.get(key)
        if prev and prev["_when"] and last and prev["_when"] >= last:
            prev["turns"] += 1
            prev["live"] = prev["live"] or live
            continue
        owners[key] = {
            "_when": last,
            "session": (ref.get("chat_session_id") or t.get("session_id")
                        or t.get("canopy_session_id") or ""),
            "origin": t.get("origin") or "",
            "status": t.get("status") or "",
            "runner": t.get("claimed_by_name") or "",
            "last_at": last.isoformat() if last else "",
            "live": live,
            "turns": (prev["turns"] + 1) if prev else 1,
        }
    for o in owners.values():
        o.pop("_when", None)
    return owners


def dangling_threads(
    identity: EmailIdentity,
    *,
    days: int = OWED_DEFAULT_DAYS,
    limit: int = OWED_DEFAULT_LIMIT,
    stale_after: int = STALE_AFTER_DAYS,
    include_automated: bool = False,
    now: "dt.datetime | None" = None,
    runner=subprocess.run,
    reader=None,
    owners: "dict[str, dict] | None" = None,
) -> list[dict]:
    """DANGLING threads in the agent's inbox — their last message, no reply from us.

    Deliberately does NOT filter on `is:unread`. That filter finds exactly the threads
    this sweep is not for and none of the ones it is: a dangling thread is usually already
    read — it went unanswered *after* we read it — and it generates no new mail while it
    sits. Filtering on unread is how the 42-day silence stayed invisible.

    Returns oldest-first:
      [{thread_id, subject, last_from, last_date, age_days, message_count, ever_replied,
        disposition}]

    `disposition` is the part that matters, and it is NOT "you owe a reply". It turns on
    whether a turn ever DISPOSED of the thread, which read-state proxies:

      "respond" (unread) — nothing concluded on it. Either no turn ever looked (the
                           implicit failure), or a manual-mode draft is parked at the
                           approval gate. Live either way.
      "handled" (read)   — a turn saw it and closed out without replying. That was a
                           decision: the exchange finished, moved to Slack, or a human
                           ended it. Residue. Archive it; do NOT answer it late.

      "owned"   (unread) — unread, BUT a canopy-web turn keyed to this thread
                           (`owners`, from `harness_turn_owners`) is working it or did
                           recently — often a chat with the principal on another runner.
                           Not yours to answer: read that session first.

    `stale` marks an UNREAD thread older than `stale_after` — nobody looked for a long
    time AND the answer is probably moot, so closing usually beats answering cold.

    `ever_replied` False means we never once wrote back. Read alongside `disposition`:
    unread + never-replied is the sharpest miss there is; read + never-replied means the
    thread was never ours to carry.

    One unreadable thread is skipped, not fatal: a sweep that dies on thread 3 of 40
    silently hides threads 4-40 — the same blindness it exists to remove.
    """
    now = now or dt.datetime.now(dt.timezone.utc)
    read = reader or read_thread
    query = f"in:inbox newer_than:{days}d"
    rows = search_threads(identity, query, limit=limit, runner=runner)

    # Thread-level unread, asked as its OWN query rather than read off a search row.
    # A row's `labels` is a PER-MESSAGE projection — gog returns one row per thread
    # carrying the originating message's labels — so a thread whose NEWEST message is
    # unread comes back WITHOUT UNREAD. (Observed on the same row: no INBOX either,
    # though `in:inbox` is what matched it. The list is not the thread's state.)
    # Trusting it banded a live ask as "handled" and told the agent to archive an
    # unanswered request sent three hours earlier — precisely the miss this sweep
    # exists to catch, delivered under a "do NOT answer these late" banner.
    # The enumeration query above deliberately stays unfiltered; this second query
    # only asks which of those threads nobody has looked at.
    unread_ids = {
        r.get("id")
        for r in search_threads(
            identity, f"in:inbox is:unread newer_than:{days}d", limit=limit, runner=runner
        )
        if r.get("id")
    }

    return _band_threads(rows, identity, unread_ids=unread_ids, now=now, stale_after=stale_after,
                         include_automated=include_automated, owners=owners,
                         read=lambda tid: read(identity, tid, runner=runner))


def _band_threads(rows: list[dict], identity: EmailIdentity, *, unread_ids: set, read,
                  now: "dt.datetime", stale_after: int, include_automated: bool,
                  owners: "dict[str, dict] | None") -> list[dict]:
    """The rows whose last word is not ours, banded and oldest first (see `dangling_threads`).
    `read(thread_id)` gives the thread as `read_thread` shapes it, whatever holds the mailbox."""
    owed = []
    for row in rows:
        tid = row.get("id")
        if not tid:
            continue
        try:
            msgs = read(tid).get("messages") or []
        except Exception:
            continue  # one bad thread must not end the sweep
        if not msgs:
            continue
        last = msgs[-1]
        if _is_self(last.get("from", ""), identity):
            continue  # the ball is with them
        if last.get("is_automated") and not include_automated:
            continue  # nobody waits on a reply to a share notification
        unread = tid in unread_ids
        age = _age_days(last.get("date", ""), now)
        owner = (owners or {}).get(tid)
        # An owner that FINISHED before this message arrived never saw it: it cannot
        # be working an ask it has not read. Band it NEEDS ATTENTION, naming the owner.
        # A LIVE owner still owns it — the message may be what it is reading now.
        new_since_owner = bool(owner and _owner_predates(owner, last.get("date", "")))
        disposition = "handled"
        if unread:
            disposition = "owned" if owner and not new_since_owner else "respond"
        owed.append({
            "thread_id": tid,
            # the thread subject (gog's row) over the last message's, which carries
            # a "Re:" chain and reads worse in a report
            "subject": row.get("subject") or last.get("subject", ""),
            "last_from": last.get("from", ""),
            "last_date": last.get("date", ""),
            "age_days": age,
            "message_count": len(msgs),
            "ever_replied": any(_is_self(m.get("from", ""), identity) for m in msgs),
            # From the thread-level `is:unread` query above, not the row's labels.
            # UNREAD is the proxy for "no turn has disposed of this yet"; anything else
            # means a turn looked and closed out.
            "unread": unread,
            "disposition": disposition,
            # The canopy-web turn keyed to this thread, if any.
            "owner": owner,
            # The newest message landed after that owner's last turn finished.
            "new_since_owner": new_since_owner,
            # Only meaningful on the unread, UNOWNED band: old AND unlooked-at.
            "stale": bool(disposition == "respond" and (age is None or age > stale_after)),
        })
    return _oldest_first(owed)


def _oldest_first(owed: list[dict]) -> list[dict]:
    return sorted(owed, key=lambda o: (o["age_days"] is None, -(o["age_days"] or 0)))


def hosted_dangling_threads(
    identity: EmailIdentity,
    routes: list[dict],
    *,
    days: int = OWED_DEFAULT_DAYS,
    limit: int = OWED_DEFAULT_LIMIT,
    stale_after: int = STALE_AFTER_DAYS,
    include_automated: bool = False,
    now: "dt.datetime | None" = None,
    owners: "dict[str, dict] | None" = None,
) -> list[dict]:
    """`dangling_threads` for the mailboxes canopy-web hosts (`routes`, from `hosted_routes`):
    the same question and bands, asked of canopy-web instead of Gmail."""
    from email.utils import format_datetime
    now = now or dt.datetime.now(dt.timezone.utc)

    def when(value) -> "dt.datetime | None":
        try:
            got = dt.datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
        except ValueError:
            return None
        return got if got.tzinfo else got.replace(tzinfo=dt.timezone.utc)

    def message(m: dict) -> dict:
        sent, sender = when(m.get("created_at")), m.get("from_addr") or ""
        return {"from": identity.email if m.get("direction") == "out" else sender,
                "date": format_datetime(sent) if sent else "", "subject": m.get("subject") or "",
                "is_automated": bool(_NOREPLY_FROM.search(sender))}

    owed: list[dict] = []
    for route in routes:
        rows, unread_ids = [], set()
        for t in ses_list_threads(route, slug=identity.slug, unread_only=False):
            last = when(t.get("last_message_at"))
            if last and (now - last).days >= days:
                continue
            # The counterpart is the newest message's other party, so a machine's needs no read.
            if not include_automated and _NOREPLY_FROM.search(t.get("counterpart") or ""):
                continue
            rows.append({"id": t.get("thread_id"), "subject": t.get("subject")})
            if t.get("unread"):
                unread_ids.add(t.get("thread_id"))

        def read(tid: str, route=route) -> dict:
            try:
                got = ses_read_thread(route, tid)
            except AgentEmailError as e:
                sys.stderr.write(f"WARNING: hosted thread {tid} not swept: {e}\n")
                raise
            return {"messages": [message(m) for m in got.get("messages") or []]}

        owed += _band_threads(rows[:limit], identity, unread_ids=unread_ids, read=read, now=now,
                              stale_after=stale_after, include_automated=include_automated,
                              owners=owners)
    return _oldest_first(owed)


# Back-compat: `owed_replies` was the name for one day. Kept so nothing that
# imported it breaks, deliberately NOT the name anyone should reach for.
owed_replies = dangling_threads


# --------------------------------------------------------------------------------------
# Keyring a RUNNER-SPAWNED session can open (macOS laptops)
# --------------------------------------------------------------------------------------
#
# gog keeps refresh tokens in a keyring. On a Mac that should be the Keychain: the login
# session unlocks it, so a turn the runner spawns (launchd env = PATH + PYTHONUNBUFFERED,
# no TTY) reads it with no password anywhere. gog's `file` backend instead needs
# GOG_KEYRING_PASSWORD in the environment or a TTY to prompt on — fine on the cloud
# runner, which injects the password at boot, and DEAD in every laptop turn.
#
# A plugin env file that selects the file backend + password passes a doctor that exports
# those itself, yet the first real caller turn can neither read nor send mail ("no TTY
# available for keyring file backend password prompt"). The check therefore models what a TURN sees —
# launchd's environment and gog's config.json — never this process's own env.

KEYRING_VARS = ("GOG_KEYRING_BACKEND", "GOG_KEYRING_PASSWORD")

#: Overridable in tests; the check only applies on macOS.
_PLATFORM = sys.platform


def _launchd_env(name: str, runner=subprocess.run) -> str:
    """`launchctl getenv NAME` — what a launchd-spawned runner (and so its turns) inherit."""
    try:
        r = runner(["launchctl", "getenv", name], capture_output=True, text=True, timeout=10)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return ""
    return (r.stdout or "").strip() if r.returncode == 0 else ""


def gog_keyring_backend(gog_dir: str | None = None) -> str:
    """gog's configured backend (`keyring_backend` in config.json), lowercased, or ""."""
    try:
        with open(os.path.join(gog_dir or GOG_CONFIG_DIR, "config.json"), encoding="utf-8") as f:
            return str(json.load(f).get("keyring_backend") or "").strip().lower()
    except (OSError, ValueError, AttributeError):
        return ""


def agent_env_files(slug: str, home: Path | None = None) -> list[Path]:
    """The .env files an agent's tooling loads, first-wins: this turn's
    `$CANOPY_AGENT_ENV_FILE` (a runner's per-turn file, when the turn is `slug`'s), canopy's
    `~/.<slug>/.env`, and the agent plugin's data dir (`~/.claude/plugins/data/<slug>-*/.env`)."""
    from orchestrator.agent_env_file import legacy_env_path, turn_env_file
    home = home or Path.home()
    turn = turn_env_file(slug)
    found = ([turn] if turn else []) + [legacy_env_path(slug, home)]
    found += sorted((home / ".claude" / "plugins" / "data").glob(f"{slug}-*/.env"))
    return [p for p in found if p.is_file()]


def env_file_keyring_settings(paths: Sequence[Path]) -> dict[Path, dict[str, str]]:
    """{path: {VAR: value}} for every GOG_KEYRING_* assignment in those .env files."""
    out: dict[Path, dict[str, str]] = {}
    for p in paths:
        try:
            lines = p.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            s = line.strip()
            if s.startswith("export "):
                s = s[len("export "):].lstrip()
            key, sep, val = s.partition("=")
            if sep and key.strip() in KEYRING_VARS:
                out.setdefault(p, {})[key.strip()] = val.strip().strip('"').strip("'")
    return out


def session_keyring_problems(slug: str, *, gog_dir: str | None = None,
                             home: Path | None = None, environ=None,
                             runner=subprocess.run, platform: str | None = None) -> list[str]:
    """[] when a turn the runner spawns on this Mac can open gog's keyring; otherwise
    FIX lines. A no-op off macOS (the cloud runner's file backend is correct there)."""
    if (platform or _PLATFORM) != "darwin":
        return []
    environ = os.environ if environ is None else environ
    launchd_backend = _launchd_env("GOG_KEYRING_BACKEND", runner).lower()
    launchd_password = _launchd_env("GOG_KEYRING_PASSWORD", runner)
    turn_backend = launchd_backend or gog_keyring_backend(gog_dir) or "auto"
    files = env_file_keyring_settings(agent_env_files(slug, home))
    file_backends = {p: v["GOG_KEYRING_BACKEND"].lower()
                     for p, v in files.items() if v.get("GOG_KEYRING_BACKEND")}
    here = (environ.get("GOG_KEYRING_BACKEND") or "").strip().lower()

    problems: list[str] = []
    if turn_backend == "file" and not launchd_password:
        problems.append(
            f"FIX: gog uses the FILE keyring, and a turn the runner spawns has no TTY and no "
            f"GOG_KEYRING_PASSWORD — so {slug}'s email is dead in every turn on this Mac "
            f"(read AND send).")
    elsewhere = [str(p) for p, b in file_backends.items() if b == "file"]
    if here == "file":
        elsewhere.append("this shell's environment")
    if turn_backend != "file" and elsewhere:
        problems.append(
            f"FIX: turns use the {turn_backend} keyring, but {', '.join(elsewhere)} select the "
            f"FILE keyring — two keyrings, so a token imported under one is invisible to the "
            f"other and checks run here can pass while turns fail.")
    if not problems:
        return []
    remove = sorted({str(p) for p in files} | ({"this shell"} if here else set()))
    return problems + [
        "     On a Mac, use the Keychain (your login unlocks it; no password, no TTY):",
        "       1. gog auth keyring keychain",
        f"       2. delete {' and '.join(KEYRING_VARS)} from: "
        + (", ".join(remove) if remove else "(no agent .env sets them)"),
        f"       3. {reimport_command(slug)}   # re-imports the token into the Keychain",
        "     Never `launchctl setenv GOG_KEYRING_PASSWORD` — it hands the password to every "
        "process of this user.",
    ]


def preflight(
    identity: EmailIdentity,
    *,
    gog_dir: str | None = None,
    runner=subprocess.run,
) -> tuple[bool, list[str]]:
    """Is the agent's gog Gmail auth alive? (ok, report-lines) — read-only, never logs in."""
    gog_home = gog_dir or GOG_CONFIG_DIR
    # First, and a hard fail: a keyring turns can't open means a live search from HERE
    # proves nothing about the agent's actual turns.
    keyring = session_keyring_problems(identity.slug, gog_dir=gog_home)
    if keyring:
        return False, keyring
    login_cmd = login_command(identity.account, identity.client)
    if not gog_client_credentials(gog_home, identity.client):
        return False, [
            f"FIX: gog `{identity.client}` OAuth client file missing: "
            f"{gog_client_credentials_paths(gog_home, identity.client)[0]}",
            "     This is the SHARED fleet OAuth client (client_id + client_secret), not the "
            "token — the mailbox can be connected on canopy-web and still fail here.",
            client_file_fix(identity.slug),
        ]
    # Live token check: a read-only search confirms the refresh token is good. It names the
    # client, as every send and read does, so gog's own `account_clients` default is not
    # checked: a mailbox mapped to the other fleet client there sends fine.
    try:
        r = runner(
            ["gog", "gmail", "search", "--account", identity.account,
             "--client", identity.client, "in:inbox", "--max", "1"],
            capture_output=True, text=True, timeout=30,
        )
    except FileNotFoundError:
        return False, [f"FIX: gog CLI not installed ({gog_install_hint()})."]
    except subprocess.TimeoutExpired:
        return False, ["FIX: gog gmail search timed out — check network / re-login."]
    if r.returncode != 0:
        remedy = _oauth_remedy(identity, r.stderr)
        if remedy:
            return False, remedy
        first_err = (r.stderr or "").strip().splitlines()[:1]
        if re.search(r"insufficient\s?(?:Permissions|authentication scopes)", r.stderr or "", re.I) \
                and has_no_gmail(identity):
            # Google knew the token and refused only Gmail, which this account doesn't have.
            return True, [f"OK: gog login ready (account {identity.account}, client {identity.client}); "
                          "its mail is hosted by canopy-web, so it has no Gmail."]
        if re.search(r"OAuth client credentials missing|credentials-[\w-]+\.json", r.stderr or ""):
            # gog could not find the CLIENT file — not a token problem; reconnecting the
            # mailbox cannot fix it (reporting it as "token bad" sends people to reconnect a
            # mailbox canopy-web shows as Connected).
            return False, [
                f"FIX: gog `{identity.client}` OAuth client file missing where gog reads it "
                f"({gog_client_credentials_paths(gog_home, identity.client)[0]}) — the token "
                "is not the problem.",
                client_file_fix(identity.slug),
                f"     ({first_err[0] if first_err else 'no detail'})",
            ]
        if machine_mode(identity.slug) == "license":
            # A licence holder cannot sign in as the agent, and "Connect Google mailbox" is
            # an admin's button: the login is the agent's, imported from canopy-web.
            return False, [
                f"FIX: gog `{identity.client}` creds present but {identity.account} is not "
                "logged in here / its token is bad.",
                f"     Fix: {reimport_command(identity.slug, 'license')}   (re-imports "
                f"{identity.slug}'s Google login from canopy-web); if that fails, ask an admin "
                f"of {identity.slug} to reconnect its Google mailbox on canopy-web.",
                f"     ({first_err[0] if first_err else 'no token'})",
            ]
        return False, [
            f"FIX: gog `{identity.client}` creds present but not logged in / token bad.",
            f"     Run: {login_cmd}",
            f"     {button_remedy(identity.slug)}",
            f"     ({first_err[0] if first_err else 'no token'})",
        ]
    return True, [f"OK: gog Gmail ready (account {identity.account}, client {identity.client})."]


#: The fleet's Google Workspace domain: an address here IS a Google account, so it needs
#: no backend probe before gog runs as it.
GOOGLE_WORKSPACE_DOMAIN = "dimagi-ai.com"


def hosted_only(ident) -> bool:
    """Is the agent's mail wholly canopy-hosted — an SES address and no Google account?

    Such an agent is complete for mail: canopy-web receives, threads and sends it, and its
    turns arrive as `--thread <uuid>`. It simply has no gog (Gmail, Drive, Docs) yet, which
    is a capability not connected, not a misconfiguration — so readiness checks skip the
    gog surface for it rather than fail. Declaring `google_account` turns gog back on.
    Only probes when it could matter (same rule as `require_google_account`); an
    unreachable canopy-web answers False, so the gog checks run as before."""
    return not getattr(ident, "google_account", "") and has_no_gmail(ident)


def has_no_gmail(ident) -> bool:
    """Is the address gog runs as one whose mail canopy-web hosts, so there is no Gmail behind it?

    True for a `hosted_only` agent, and for one whose `google_account` is itself a hosted
    address: a Google login with Calendar and Drive but no Gmail, where every Gmail call answers
    403. Ask this before a GMAIL call, and `hosted_only` before any gog call."""
    address = (getattr(ident, "account", "") or "").strip().lower()
    if not address or address.endswith("@" + GOOGLE_WORKSPACE_DOMAIN):
        return False
    return _ses_route(address, quiet=True) is not None


def hosted_only_note(ident) -> str:
    """The one sentence every skipped gog check says about a hosted-only agent."""
    return (f"{ident.account} is a mailbox canopy-web hosts, so mail needs no gog. Gmail, "
            f"Drive and Docs run on an account lent to it (canopy-web's connect/google page), or on "
            f"its own: \"google_account\" in config/agent.json")


class NoGoogleAccountError(AgentEmailError):
    """The agent has no Google account of its own (`ident`); one may have been lent to it
    (`cred_cli.lent_google_token`)."""

    def __init__(self, message: str, ident: EmailIdentity):
        super().__init__(message)
        self.ident = ident


def require_google_account(ident: EmailIdentity) -> None:
    """Refuse a gog call that would run as an SES address — there is no Google account
    behind one.

    An agent whose primary `email` canopy-web hosts on SES does its Drive/Docs/Gmail work
    as a separate Google account, named by agent.json `google_account`. Without one,
    `account` falls back to the SES address and gog would fail on "No auth" far from the
    cause, so this names the missing key instead. Only probes when it could matter: no
    `google_account` declared and the address is outside the fleet's Workspace domain;
    the probe is quiet (an unreachable canopy-web lets gog try, as before)."""
    if not hosted_only(ident):
        return
    raise NoGoogleAccountError(
        f"{ident.account} is an SES address canopy-web hosts — it has no Google account, so "
        f"gog (Gmail, Drive, Docs) cannot run as it. Lend it one at "
        f"/w/<workspace>/agents/{ident.slug}/connect/google (a person's, or another agent's by its "
        f"owner), or set \"google_account\" in "
        f"{ident.repo / 'config' / 'agent.json' if ident.repo else 'config/agent.json'} to "
        f"an account of its own (e.g. {ident.slug}@{GOOGLE_WORKSPACE_DOMAIN}).", ident)


# --------------------------------------------------------------------------------------
# CLI — `canopy email …`
# --------------------------------------------------------------------------------------

def _hosted_identity(repo: str | None, agent: str | None,
                     account: str | None) -> EmailIdentity | None:
    """The repo's identity when it is hosted-only (see `hosted_only`), else None. An explicit
    `--account` is a deliberate gog identity, so it never reads as hosted."""
    if account:
        return None
    ident = _identity_from_opts(repo, agent, None, None, gog=False)
    return ident if hosted_only(ident) else None


def _identity_from_opts(repo: str | None, agent: str | None,
                        account: str | None, client: str | None, *,
                        gog: bool = True) -> EmailIdentity:
    """The identity a verb acts as. `gog=False` for a verb that never calls gog (the
    review receipt needs only the slug), so an SES-only agent is not refused for lacking
    a Google account it does not need there."""
    if account:  # fully explicit identity — no repo needed, but warn on identity bleed
        # No --client: declared as `canopy email client` declares a bare mailbox, and settled below
        # by the same rule as without --account. Never a client named after the agent.
        explicit = EmailIdentity(slug=agent or account.split("@")[0],
                                 account=account, client=client or DEFAULT_CLIENT)
        try:
            repo_dir = Path(repo) if repo else (find_agent_repo(agent) if agent else Path.cwd())
            explicit.repo = repo_dir
            resolved = resolve_email_identity(repo_dir)
        except AgentEmailError:
            resolved = None
        if resolved and explicit.account.lower() not in resolved.addresses:
            sys.stderr.write(
                f"WARNING: sending as {explicit.account} from {resolved.slug!r}'s repo "
                f"(its identity is {resolved.account}). One agent per mailbox, never "
                "shared, is the fleet's one hard rule — make sure this cross-identity send "
                "is deliberate.\n"
            )
        elif resolved and not client:
            explicit.client = resolved.client
        if gog and not client:
            _use_the_client_held_here(explicit)
        return explicit
    repo_dir = Path(repo) if repo else (find_agent_repo(agent) if agent else Path.cwd())
    ident = resolve_email_identity(repo_dir)
    if not gog:
        return ident
    require_google_account(ident)
    if client:
        return ident_with_client(ident, client)
    # No explicit override: let the client follow the token this machine actually holds for
    # the mailbox. The repo pins ONE gog_client for every box while the token store is
    # per-machine, so an un-migrated box is pinned to a pair with no credentials and dies on
    # `No auth for gmail <mailbox>` with a working token sitting beside it. Only the client
    # moves — never the account.
    _use_the_client_held_here(ident)
    return ident


def _use_the_client_held_here(ident: EmailIdentity) -> None:
    """Move `ident` to the client this machine holds its mailbox's token under, saying so."""
    rec = reconcile_client(ident, runner=subprocess.run, apply=True)
    if rec.changed:
        sys.stderr.write(f"NOTE: {rec.note}\n")


def _is_own_address(repo: str | None, agent: str | None, account: str) -> bool:
    """Is `account` one of the addresses of the agent whose repo this is?"""
    try:
        repo_dir = Path(repo) if repo else (find_agent_repo(agent) if agent else Path.cwd())
        return account.strip().lower() in resolve_email_identity(repo_dir).addresses
    except AgentEmailError:
        return False


# --------------------------------------------------------------------------------------
# Backend switch — Gmail (gog) vs canopy-web's SES mail backend, decided per mailbox
# --------------------------------------------------------------------------------------

#: address (lowercased) -> the resolve payload for an SES mailbox, or None for Gmail.
#: Per process: one probe per address, and so at most one loud fallback line per address.
_BACKEND_CACHE: dict[str, dict | None] = {}
#: address -> why the (non-404) lookup failed, for the Gmail-path error message.
_RESOLVE_FAILURES: dict[str, str] = {}


def _ses_route(address: str, *, quiet: bool = False) -> dict | None:
    """canopy-web's routing for `address` if it is an SES mailbox, else None (use Gmail).

    `GET /api/mail/resolve` answers 200 {backend:"ses", workspace, agent, address} for a
    workspace email domain's mailbox and 404 for everything else (= Gmail, silently). Any
    OTHER failure — network, 5xx, auth, no token — also lands on Gmail, but loudly: one
    stderr line, the same "falls back, and says so" convention as the gog client helper.
    We never send through SES on a guess; only an explicit 200 "ses" selects it. `quiet`
    drops that line for a probe whose answer only sharpens an error message.
    """
    key = address.strip().lower()
    if key in _BACKEND_CACHE:
        return _BACKEND_CACHE[key]
    from urllib.parse import quote
    from orchestrator import canopy_web
    route: dict | None = None
    problem = ""
    try:
        got = canopy_web.call("GET", f"/api/mail/resolve?address={quote(key, safe='')}")
        if isinstance(got, dict) and got.get("backend") == "ses":
            ws = got.get("workspace")
            if isinstance(ws, str) and ws.strip():
                route = got
            else:
                problem = f"malformed resolve response (no workspace): {str(got)[:200]}"
        else:
            problem = f"unexpected resolve response: {str(got)[:200]}"
    except Exception as e:  # noqa: BLE001 — every failure mode degrades the same way
        if not _is_not_found(e):
            problem = str(e)
    if problem:
        _RESOLVE_FAILURES[key] = problem
        if not quiet:
            sys.stderr.write(
                f"WARNING: could not resolve the mail backend for {key} ({problem}); "
                "falling back to gmail (gog).\n"
            )
    _BACKEND_CACHE[key] = route
    return route


def _is_uuid(value: str | None) -> bool:
    """An SES thread ref is a UUID; a Gmail thread id is 16 hex digits — never both."""
    import uuid
    try:
        uuid.UUID(str(value or ""))
    except ValueError:
        return False
    return "-" in str(value)


#: thread UUID (lowercased) -> the resolve payload, or None when canopy-web did not
#: claim it. Per process, like `_BACKEND_CACHE`.
_THREAD_CACHE: dict[str, dict | None] = {}
#: thread UUID (lowercased) -> why its `?thread=` lookup failed (not a 404): a refused or
#: unauthenticated login reads very differently from "no address of yours is hosted".
_THREAD_FAILURES: dict[str, str] = {}

_CX_TASK = re.compile(r"^cx-[a-z0-9-]{1,200}$")


def _confined_profile(cwd: Path | None = None) -> dict | None:
    """This session's confined profile, the file the runner wrote before it started:
    `$CANOPY_PROFILE`, else `~/.canopy/profiles/<cx-task>.json` for the emdash task
    (`$EMDASH_TASK_NAME`, or an `emdash-cx-…` component of the working directory, with and
    without emdash's random suffix). Found the same way `canopy-web-mcp-headers.js`
    (`confinedProfile`) finds it. None outside a confined session or when unreadable."""
    def read(p: Path) -> dict | None:
        try:
            got = json.loads(Path(p).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return got if isinstance(got, dict) else None

    explicit = os.environ.get("CANOPY_PROFILE", "").strip()
    if explicit:
        return read(Path(explicit))
    names = []
    task = os.environ.get("EMDASH_TASK_NAME", "").strip()
    if task.startswith("cx-"):
        names.append(task)
    for part in (cwd or Path.cwd()).parts:
        if part.startswith("emdash-cx-"):
            leaf = part[len("emdash-"):]
            names += [leaf, re.sub(r"-[a-z0-9]+$", "", leaf)]
    root = Path.home() / ".canopy" / "profiles"
    for name in names:
        if _CX_TASK.match(name):
            got = read(root / f"{name}.json")
            if got is not None:
                return got
    return None


def _norm_uuid(value) -> str:
    import uuid
    try:
        return str(uuid.UUID(str(value or "")))
    except ValueError:
        return ""


def _own_thread_caller_token(thread_id: str | None) -> str | None:
    """The confined turn's `cct_` caller token, when THIS session is a confined turn and
    `thread_id` is the very thread that started it (its profile's `thread_id`); else None.

    canopy-web refuses a confined turn the agent's login, but lets its caller token
    resolve, read and reply on that one thread (canopy-web `apps/mail/caller_thread.py`).
    The token is used for nothing else. A confined turn's own thread with no readable
    token is an error, never a fall back to a PAT or to gog."""
    want = _norm_uuid(thread_id)
    if not want:
        return None
    prof = _confined_profile()
    if prof is None or _norm_uuid(prof.get("thread_id")) != want:
        return None
    tok = str(prof.get("mcp_token") or "")
    if not tok.startswith("cct_"):
        raise AgentEmailError(
            f"this confined turn is about thread {want}, but its profile holds no caller "
            "token to read it with; nothing else may (no PAT, no Gmail fallback).")
    return tok


def _mail_call(method: str, path: str, body=None, *, thread_id: str | None = None):
    """A mail request to canopy-web: with the confined turn's caller token when it is about
    the turn's own thread (`_own_thread_caller_token`), else as `canopy_web.call` decides.
    A refusal of the caller token is raised as itself, naming what was refused."""
    from orchestrator import canopy_web
    tok = _own_thread_caller_token(thread_id)
    if tok is None:
        return canopy_web.call(method, path, body)
    try:
        return canopy_web.call_with_caller_token(method, path, body, token=tok)
    except Exception as e:  # noqa: BLE001 — every refusal reads the same way
        raise AgentEmailError(
            f"canopy-web refused this confined turn's caller token on its own thread "
            f"{_norm_uuid(thread_id)} ({method} {path.split('?')[0]}): {e}. Nothing falls back "
            "to Gmail or another login. If canopy-web answered 401/403, it may predate the "
            "own-thread mail rule (canopy-web apps/mail/caller_thread.py) or the turn's token "
            "has expired.") from e



def _ses_thread_route(thread_id: str, own: Sequence[str]) -> dict | None:
    """The SES route for a thread UUID, whatever the agent's PRIMARY address is.

    An agent with a Gmail primary can still own SES threads (a second address canopy-web
    hosts), so the thread, not the primary, picks the backend. Asks
    `GET /api/mail/resolve?thread=<uuid>` first; a server without that query (older
    canopy-web) or one that does not know the thread falls back to `?address=` for each
    of the agent's own addresses, primary first, and takes the first SES answer.
    """
    key = str(thread_id).strip().lower()
    if key in _THREAD_CACHE:
        return _THREAD_CACHE[key]
    from urllib.parse import quote
    route: dict | None = None
    path = f"/api/mail/resolve?thread={quote(key, safe='')}"
    if _own_thread_caller_token(thread_id) is not None:
        # A confined turn's own thread: its caller token alone answers, or the refusal is
        # the error. No `?address=` probes (they would need a login the turn does not have).
        got = _mail_call("GET", path, thread_id=thread_id)
        ws = got.get("workspace") if isinstance(got, dict) else None
        if not (isinstance(got, dict) and got.get("backend") == "ses"
                and isinstance(ws, str) and ws.strip()):
            raise AgentEmailError(
                f"unexpected resolve response for this confined turn's thread {key}: "
                f"{str(got)[:200]}")
        _THREAD_CACHE[key] = got
        return got
    try:
        got = _mail_call("GET", path)
        ws = got.get("workspace") if isinstance(got, dict) else None
        if (isinstance(got, dict) and got.get("backend") == "ses"
                and isinstance(ws, str) and ws.strip()):
            route = got
    except Exception as e:  # noqa: BLE001 — older server / unknown thread: try the addresses
        route = None
        if not _is_not_found(e) and " -> 422" not in str(e):   # 422: a server without ?thread=
            _THREAD_FAILURES[key] = str(e)[:300]
    if route is None:
        for address in own:
            route = _ses_route(address)
            if route is not None:
                route = {**route, "address": route.get("address") or address}
                break
    _THREAD_CACHE[key] = route
    return route


def _no_thread_route_message(thread_id: str, own: Sequence[str]) -> str:
    """Why a thread UUID has no SES route. A lookup canopy-web refused or could not
    authenticate (no login in this session, a 401/403, unreachable) is said as that, since
    adding an address would not help; only clean 404s point at `addresses`."""
    key = str(thread_id).strip().lower()
    why = [f"?thread=: {_THREAD_FAILURES[key]}"] if key in _THREAD_FAILURES else []
    why += [f"{a}: {_RESOLVE_FAILURES[a.strip().lower()]}" for a in own
            if a.strip().lower() in _RESOLVE_FAILURES]
    if why:
        return (f"{thread_id} is an SES thread ref (a UUID), but canopy-web's mail backend "
                "lookup was refused or unauthenticated, so it could not say which mailbox "
                f"holds it ({'; '.join(why)}). This is not a missing address: the session "
                "needs a canopy-web login that may read the thread (a confined turn reads "
                "only its own thread, with its caller token).")
    return (f"{thread_id} is an SES thread ref (a UUID), but canopy-web resolves none "
            f"of this agent's addresses ({', '.join(own)}) to SES. Add the address the "
            "thread arrived at to config/agent.json `addresses`, or pass a Gmail "
            "thread id.")


def _is_not_found(exc: Exception) -> bool:
    """True when canopy-web answered 404. `CanopyError` carries no status attribute, only
    "<METHOD> <path> -> <status>: <body>" in its message, so the check lives here, once."""
    status = getattr(exc, "status", None)
    if status is not None:
        return status == 404
    return " -> 404" in str(exc)


def _fallback_note(address: str) -> str:
    """Suffix for a Gmail-path failure when the backend lookup had failed earlier."""
    why = _RESOLVE_FAILURES.get(address.strip().lower())
    if not why:
        return ""
    return (f" (mail backend lookup failed earlier: {why}; if this is an SES mailbox, "
            "canopy-web was unreachable)")


def _backend(mailbox: str) -> str:
    """`"ses"` or `"gmail"` for a mailbox (cached per process)."""
    return "ses" if _ses_route(mailbox) else "gmail"


def _ses_path(route: dict, thread_id: str, suffix: str = "") -> str:
    import uuid
    try:
        thread_id = str(uuid.UUID(str(thread_id)))
    except ValueError:
        raise AgentEmailError(
            f"not an SES thread id: {thread_id!r} (expected a UUID)") from None
    return f"/api/mail/threads/{route['workspace']}/{thread_id}{suffix}"


def _split_addrs(value: str | None) -> list[str]:
    return [a.strip() for a in (value or "").split(",") if a.strip()]


def ses_send(identity: EmailIdentity, route: dict, *, to: str | None, subject: str,
             body_text: str, cc: str | None = None, thread_id: str | None = None,
             attachments: Sequence[str] = (), dry_run: bool = False,
             from_address: str | None = None,
             seen_messages: int | None = None, old_thread: str | None = None) -> dict:
    """Send (new thread) or reply (`thread_id`) through canopy-web's SES backend.

    Same rails as the Gmail send: attachments are refused (not silently dropped), flat
    canopy-web links and no-reply recipients are refused, and the pre-send review receipt
    is required. `from_address` (new threads only) names which of the agent's own SES
    addresses sends; without it canopy-web sends from the agent's primary. A reply needs
    none — it goes from the address the thread arrived at.
    """
    if attachments:
        raise AgentEmailError(
            "attachments are not supported for SES mailboxes yet — put the artifact in a "
            "shared gdoc and link it, or send from a Gmail mailbox."
        )
    # Only explicit addresses: a thread reply with no --to is addressed server-side.
    _refuse_undeliverable(to, cc)
    plain = normalize(body_text)
    html_body = to_html(plain)
    from orchestrator import canopy_web
    flat = canopy_web.flat_canopy_links(body_text)
    if flat:
        raise AgentEmailError(
            "refusing to send a flat canopy-web link — it 404s; links live under "
            "/w/<workspace>/. Use the scoped URL the CLI printed "
            "(or `canopy_web.scope_link`): " + ", ".join(flat)
        )
    if thread_id:
        path = _ses_path(route, thread_id, "/reply")
        if not (old_thread or "").strip():
            refuse_quiet_thread(_heard_on_ses(identity, route, thread_id))
        payload: dict = {"text": plain, "html": html_body}
        if to:
            payload["to"] = _split_addrs(to)
        if not to:
            # canopy-web picks the To of a reply with none (the sender, or a same-domain
            # Reply-To) but never adds a Cc, so a reply-all would reach only the sender.
            # Cc the rest of the thread here, as the Gmail path's derive_reply_all does.
            derived = ses_reply_all_cc(identity, route, thread_id)
            cc = ", ".join(x for x in (derived, cc) if x) or None
        if cc:
            payload["cc"] = _split_addrs(cc)
    else:
        if not to:
            raise AgentEmailError("--to is required for a new SES thread")
        path = f"/api/mail/send/{route['workspace']}"
        payload = {"agent": route.get("agent") or identity.slug, "to": _split_addrs(to),
                   "cc": _split_addrs(cc), "subject": subject, "text": plain,
                   "html": html_body}
        if from_address:
            payload["from_address"] = from_address
    if dry_run:
        return {"dry_run": True, "backend": "ses", "message_id": "", "thread_id": thread_id or "",
                "account": identity.account, "path": path, "request": payload}
    from orchestrator import review_receipt
    review_receipt.require(identity.slug, body_text)
    if thread_id and seen_messages is not None:
        _refuse_if_thread_moved(route, thread_id, seen_messages)
    try:
        got = _mail_call("POST", path, payload, thread_id=thread_id)
    except AgentEmailError:
        raise
    except Exception as e:  # noqa: BLE001
        raise AgentEmailError(f"SES send failed as {identity.account}: {e}") from e
    return {"backend": "ses", "account": identity.account,
            "thread_id": got.get("thread_id", thread_id or ""),
            "message_id": got.get("message_id") or got.get("id", ""), "message": got}


def _heard_on_ses(identity: EmailIdentity, route: dict,
                  thread_id: str) -> "list[tuple[str, dt.datetime | None]]":
    out = []
    for m in ses_read_thread(route, thread_id).get("messages") or []:
        sender = m.get("from_addr") or ""
        if m.get("direction") == "out" or not sender or _is_self(sender, identity) \
                or _NOREPLY_FROM.search(sender):
            continue
        try:
            when = dt.datetime.fromisoformat(str(m.get("created_at") or "").replace("Z", "+00:00"))
        except ValueError:
            when = None
        if when is not None and when.tzinfo is None:
            when = when.replace(tzinfo=dt.timezone.utc)
        out.append((sender, when))
    return out


def _refuse_if_thread_moved(route: dict, thread_id: str, seen: int) -> None:
    """Stop a reply written before somebody else's landed, and show what landed. Agents
    answering one email together write at the same moment, so a re-read before the review is
    already old by the send."""
    msgs = ses_read_thread(route, thread_id).get("messages") or []
    new = msgs[max(seen, 0):]
    if not new:
        return
    shown = "\n\n".join(f"From: {m.get('from_addr', '')}\n"
                        f"{(m.get('text') or _html_to_text(m.get('html') or '')).strip()}" for m in new)
    raise AgentEmailError(
        f"NOT SENT: {len(new)} message(s) landed on this thread since you read it. Cut what they "
        f"already said, or stay silent if nothing is left; then send with "
        f"--seen-messages {len(msgs)}.\n\n{shown}")


def ses_set_state(route: dict, thread_ids: list[str], state: dict) -> list[dict]:
    """POST a thread-state change per thread; same result shape as `mark_read`/`archive`."""
    from orchestrator import canopy_web
    out = []
    for tid in thread_ids:
        try:
            canopy_web.call("POST", _ses_path(route, tid, "/state"), dict(state))
            out.append({"thread_id": tid, "ok": True, "error": ""})
        except Exception as e:  # noqa: BLE001
            out.append({"thread_id": tid, "ok": False, "error": str(e)[:400]})
    return out


def ses_reply_all_cc(identity: EmailIdentity, route: dict, thread_id: str) -> str:
    """The Cc of a reply-all on a hosted thread: every participant of the WHOLE thread
    (each message's From/To/Cc) except the agent's own addresses and the person replied
    to (the latest non-self sender, whom canopy-web puts on To). Same rule as the Gmail
    path (`_reply_all_of`), from the hosted thread's messages."""
    thread = ses_read_thread(route, thread_id)
    msgs = []
    for m in thread.get("messages") or []:
        heads = [{"name": "from", "value": m.get("from_addr") or ""},
                 {"name": "to", "value": ", ".join(m.get("to") or [])},
                 {"name": "cc", "value": ", ".join(m.get("cc") or [])}]
        msgs.append({"id": str(m.get("id", "")), "payload": {"headers": heads}})
    selves = set(_own(identity))
    for a in (thread.get("address"), route.get("address")):
        if a:
            selves.add(a.strip().lower())
    return _reply_all_of(msgs, selves)["cc"]


def ses_read_thread(route: dict, thread_id: str) -> dict:
    path = _ses_path(route, thread_id)
    try:
        return _mail_call("GET", path, thread_id=thread_id)
    except AgentEmailError:
        raise
    except Exception as e:  # noqa: BLE001
        raise AgentEmailError(f"cannot read SES thread {thread_id}: {e}") from e


def format_ses_thread(thread: dict) -> str:
    """A thread as readable plain text (headers, then each message's text body)."""
    lines = [f"Thread {thread.get('thread_id', '')}  {thread.get('subject', '')!r}",
             f"Mailbox: {thread.get('address', '')}  Agent: {thread.get('agent', '')}",
             f"Messages: {thread.get('message_count', 0)}  Unread: {thread.get('unread')}  "
             f"Archived: {thread.get('archived')}  Last: {thread.get('last_message_at', '')}"]
    # A team's mail from before this mailbox was on the conversation, from its teammates' copies
    # (canopy-web apps/mail/earlier.py). First, since it is what the rest answers; not in `Messages: N`.
    earlier = thread.get("earlier") or []
    own = thread.get("messages") or []
    if earlier:
        lines += ["", f"EARLIER ({len(earlier)}): your team's mail from before you were on this conversation. "
                      "Read it, attachments too, as part of the thread."]
    for i, m in enumerate([*earlier, *own]):
        if earlier and i == len(earlier):
            lines += ["", "=" * 72, "YOUR MAILBOX starts here."]
        frm = m.get("from_addr", "")
        if m.get("from_name"):
            frm = f"{m['from_name']} <{frm}>"
        lines += ["", "-" * 72,
                  f"[{'earlier' if i < len(earlier) else m.get('direction', '')}] {m.get('created_at', '')}  "
                  f"{m.get('delivery_status', '')}".rstrip(),
                  f"From: {frm}", f"To: {', '.join(m.get('to') or [])}"]
        if m.get("cc"):
            lines.append(f"Cc: {', '.join(m['cc'])}")
        lines += [f"Subject: {m.get('subject', '')}", ""]
        body = m.get("text") or _html_to_text(m.get("html") or "")
        lines.append(body.rstrip())
        for a in m.get("attachments") or []:
            lines.append(f"[attachment] {a.get('filename')} ({a.get('content_type')}, "
                         f"{a.get('size')} bytes) {a.get('url', '')}")
    return "\n".join(lines) + "\n"


def hosted_routes(own: Sequence[str]) -> tuple[list[dict], list[str]]:
    """The SES mailboxes among the agent's OWN addresses, one route per (workspace, agent).

    Returns `(routes, problems)`. `problems` names each address whose lookup failed for a
    reason other than "not an SES mailbox" (network, auth, 5xx) — so a caller can tell a
    Gmail-only agent from a canopy-web it could not ask. Addresses on the fleet's Google
    Workspace domain are Google accounts and are never probed."""
    routes: list[dict] = []
    seen: set[tuple[str, str]] = set()
    problems: list[str] = []
    for address in own:
        key = (address or "").strip().lower()
        if not key or key.endswith("@" + GOOGLE_WORKSPACE_DOMAIN):
            continue
        route = _ses_route(key, quiet=True)
        if route is None:
            if key in _RESOLVE_FAILURES:
                problems.append(f"{key}: {_RESOLVE_FAILURES[key]}")
            continue
        pair = (str(route["workspace"]), str(route.get("agent") or ""))
        if pair not in seen:
            seen.add(pair)
            routes.append({**route, "address": route.get("address") or key})
    return routes, problems


def ses_list_threads(route: dict, *, slug: str, archived: bool = False,
                     unread_only: bool = True) -> list[dict]:
    """The agent's hosted threads, newest first: `GET /api/mail/threads/<ws>?agent=&archived=`.

    canopy-web stores every inbound message — including mail that never started a turn (a
    no-reply sender the admission rules refuse) — so this is how an agent SEES that mail.
    Unread filtering happens here; the server filters only on agent and archived."""
    from urllib.parse import urlencode
    from orchestrator import canopy_web
    agent = route.get("agent") or slug
    query = urlencode({"agent": agent, "archived": "true" if archived else "false"})
    path = f"/api/mail/threads/{route['workspace']}?{query}"
    try:
        got = canopy_web.call("GET", path)
    except Exception as e:  # noqa: BLE001
        raise AgentEmailError(
            f"cannot list hosted threads for {agent} in {route['workspace']}: {e}") from e
    items = got.get("items") if isinstance(got, dict) else None
    if not isinstance(items, list):
        raise AgentEmailError(f"unexpected thread list from {path}: {str(got)[:200]}")
    if unread_only:
        items = [t for t in items if t.get("unread")]
    return sorted(items, key=lambda t: str(t.get("last_message_at") or ""), reverse=True)


def format_inbox_line(thread: dict) -> str:
    """One thread as one line: uuid, date, counterpart, subject, and `*` when unread."""
    when = str(thread.get("last_message_at") or "")[:16].replace("T", " ")
    who = str(thread.get("counterpart") or "?")
    subject = str(thread.get("subject") or "(no subject)")
    mark = "*" if thread.get("unread") else " "
    return f"{mark} {thread.get('thread_id', '')}  {when:16}  {who[:40]:40}  {subject}"


def _acct(ident) -> str:
    return ident.account if ident is not None else ""


def _own_from_address(repo, agent, account, from_address: str) -> str:
    """`send --from`, checked: it must be one of the agent's own addresses, never another's.

    The address is matched case-insensitively against `EmailIdentity.addresses`; a miss is
    refused naming the allowed set, so a typo or another agent's address never sends."""
    wanted = from_address.strip()
    if account:
        allowed = frozenset({account.strip().lower()})
    else:
        repo_dir = Path(repo) if repo else (find_agent_repo(agent) if agent else Path.cwd())
        allowed = resolve_email_identity(repo_dir).addresses
    if wanted.lower() not in allowed:
        raise AgentEmailError(
            f"--from {wanted} is not one of this agent's own addresses "
            f"({', '.join(sorted(allowed))}). Add it to config/agent.json `addresses` if "
            "it is the agent's; an agent never sends as another's mailbox."
        )
    return wanted


def _route_for(repo, agent, account, client, *, thread_id: str | None = None,
               from_address: str | None = None) -> tuple[EmailIdentity, dict | None]:
    """The identity to act as, plus the SES route if the mail goes through SES.

    Three things can pick the backend, most specific first:
    - a THREAD that is an SES ref (a UUID) is SES, whatever the agent's primary address —
      an agent can own a Gmail mailbox and an SES address at once, and a turn replies
      from the address the thread arrived at;
    - an explicit `from_address` (`send --from`, new threads only) is routed as itself;
    - otherwise the primary mail address (agent.json `email`) decides.

    The backend is decided BEFORE any gog-side reconciliation, so an SES send never
    touches the gog token store. A Gmail mailbox goes through `_identity_from_opts`
    exactly as it always did.
    """
    resolved: EmailIdentity | None = None
    repo_dir = None
    if account:
        address = account
        slug = agent or account.split("@")[0]
        own = [account]
    else:
        repo_dir = Path(repo) if repo else (find_agent_repo(agent) if agent else Path.cwd())
        resolved = resolve_email_identity(repo_dir)
        address, slug = resolved.email, resolved.slug
        own = [address] + sorted(resolved.addresses - {address.lower()})
    mine = resolved.addresses if resolved else frozenset(a.lower() for a in own)
    route = None
    if thread_id and _is_uuid(thread_id):
        route = _ses_thread_route(thread_id, own)
        if route is None:
            raise AgentEmailError(_no_thread_route_message(thread_id, own))
        address = str(route.get("address") or "").strip() or address
    else:
        if from_address:
            address = from_address
        route = _ses_route(address)
    if route is None:
        if from_address and resolved is not None and (
                from_address.lower() != resolved.account.lower()):
            raise AgentEmailError(
                f"--from {from_address} is neither SES-hosted (canopy-web does not route "
                f"it) nor this agent's Google account ({resolved.account}), so there is "
                "no way to send as it."
            )
        return _identity_from_opts(repo, agent, account, client), None
    return EmailIdentity(slug=slug, account=address, client=client or "ses",
                         repo=repo_dir, email=address, addresses=mine), route


def ident_with_client(ident: EmailIdentity, client: str) -> EmailIdentity:
    """An explicit `--client` is a human decision — honour it verbatim, no reconciliation."""
    ident.client = client
    return ident


_identity_options = [
    click.option("--repo", type=click.Path(exists=True, file_okay=False),
                 help="Agent repo root (default: cwd). Identity from its config/agent.json."),
    click.option("--agent", help="Agent slug — locate its local repo instead of --repo."),
    click.option("--account", help="Explicit mailbox override (skips repo resolution)."),
    click.option("--client", help="Explicit gog client override."),
]


def _with_identity_options(fn):
    for opt in reversed(_identity_options):
        fn = opt(fn)
    return fn


@click.group("email")
def email_group():
    """Guarded agent email — shared engine, per-agent identity (shared-gog-gdrive.md §3)."""


@email_group.command("send")
@_with_identity_options
@click.option("--to", help="Comma-separated recipients (required unless --reply-all).")
@click.option("--cc")
@click.option("--subject", required=True)
@click.option("--body-file", required=True, type=click.Path(exists=True, dir_okay=False),
              help="Plain-text body: single-line paragraphs, blank-line separated; '- ' bullets.")
@click.option("--reply-to-message-id", help="Thread the send as a reply to this message id.")
@click.option("--thread-id",
              help="Thread to reply into (preferred for --reply-all): recipients + the "
                   "threading message-id derive from the thread's LATEST non-self message. "
                   "gog reads THREADS — a bare message id 404s on multi-message threads.")
@click.option("--reply-all", is_flag=True,
              help="Derive To (original sender) + Cc (everyone else on To+Cc) from JSON "
                   "headers — raw reads hide Cc and drop cc'd people. Pass --thread-id "
                   "(preferred) or --reply-to-message-id; explicit --cc is merged in.")
@click.option("--narrow", is_flag=True,
              help="Deliberately reply to FEWER people than are on the thread. Without "
                   "this flag, a reply (--reply-to-message-id) whose To/Cc drops known "
                   "thread participants is refused — reply-all is the default on "
                   "existing threads.")
@click.option("--attach", "attach", multiple=True,
              type=click.Path(exists=True, dir_okay=False),
              help="Attach a file. Repeatable. Use for a deliverable that must ride ON the "
                   "message; a substantial artifact still belongs in a shared gdoc.")
@click.option("--attach-from-thread", "attach_from_thread",
              help="Re-attach EVERY attachment on this thread (de-duplicated) — the "
                   "forward path. Without it a forward silently degrades to a body-text "
                   "summary plus whatever links were in the original. "
                   "Combines with --attach.")
@click.option("--from", "from_address",
              help="Which of the agent's OWN addresses starts this NEW thread (agent.json "
                   "`email`, `google_account` or `addresses`). An SES address sends through "
                   "canopy-web; the Google account sends through Gmail. Replies need none: "
                   "they go from the address the thread arrived at.")
@click.option("--html-file", type=click.Path(exists=True, dir_okay=False),
              help="A PREPARED HTML part to send instead of the one derived from "
                   "--body-file (which stays the text/plain alternative and the text the "
                   "review receipt is keyed to). For a formatted deliverable an agent's "
                   "own builder rendered, e.g. tables. Gmail mailboxes only.")
@click.option("--seen-messages", type=click.IntRange(min=0),
              help="How many messages the thread had when you read it (`email thread` prints "
                   "`Messages: N`). Refuses the reply, and shows what is new, if more have "
                   "landed. Canopy-hosted mailboxes only, with --thread-id.")
@click.option("--old-thread", metavar="WHO ASKED",
              help="A reply is refused on a thread where no person has written for "
                   f"{QUIET_THREAD_DAYS} days: old work is dropped, not reopened. Only when a "
                   "person asked for this message recently, or it is a regular report they "
                   "asked for: say who, when and where.")
@click.option("--dry-run", is_flag=True, help="Render plain + HTML bodies without sending.")
def email_send(repo, agent, account, client, to, cc, subject, body_file,
               reply_to_message_id, thread_id, reply_all, narrow,
               attach, attach_from_thread, from_address, html_file, seen_messages, old_thread, dry_run):
    """Send an HTML multipart email as the agent (the fleet's ONLY send path).

    Emits JSON with message_id + thread_id — record thread_id into the agent's state
    layer (comms-log / contact-memory) so inbound triage can route the reply.
    """
    stale = engine_staleness_error()
    if stale:
        raise click.ClickException(f"REFUSING to send — {stale}")
    if reply_all and not (thread_id or reply_to_message_id):
        raise click.ClickException("--reply-all requires --thread-id (preferred) or --reply-to-message-id")
    if thread_id and not reply_all:
        raise click.ClickException("--thread-id is only meaningful with --reply-all")
    if seen_messages is not None and not thread_id:
        raise click.ClickException("--seen-messages needs --reply-all --thread-id")
    if not reply_all and not to:
        raise click.ClickException("--to is required (or pass --reply-all)")
    if from_address and (thread_id or reply_to_message_id):
        raise click.ClickException(
            "--from is for NEW threads — a reply goes from the address the thread arrived "
            "at. Drop --from, or drop the thread to start a new one.")
    ident = None
    try:
        if from_address:
            from_address = _own_from_address(repo, agent, account, from_address)
        ident, ses = _route_for(repo, agent, account, client, thread_id=thread_id,
                                from_address=from_address)
        if ses is not None:
            if html_file:
                raise click.ClickException(
                    "--html-file is supported on Gmail mailboxes only; this one sends "
                    "through SES.")
            if reply_to_message_id and not thread_id:
                raise click.ClickException(
                    "SES mailboxes reply by thread: pass --reply-all --thread-id <uuid> "
                    "(--reply-to-message-id is a Gmail message id).")
            result = ses_send(
                ident, ses, to=to, subject=subject,
                body_text=Path(body_file).read_text(encoding="utf-8"), cc=cc,
                thread_id=thread_id, attachments=list(attach) + (
                    [attach_from_thread] if attach_from_thread else []),
                dry_run=dry_run, from_address=from_address, seen_messages=seen_messages,
                old_thread=old_thread,
            )
            click.echo(json.dumps(result, indent=2))
            return
        if seen_messages is not None:
            raise click.ClickException("--seen-messages works on canopy-hosted mailboxes only.")
        if reply_to_message_id and not reply_all and not narrow:
            dropped = dropped_participants(
                ident, message_id=reply_to_message_id, to=to, cc=cc,
            )
            if dropped:
                raise click.ClickException(
                    "REFUSING narrow reply — this thread has participants missing from "
                    f"To/Cc: {', '.join(dropped)}. Reply-all is the default on existing "
                    "threads (--reply-all --thread-id <id>); pass --narrow to "
                    "deliberately drop them."
                )
        if reply_all:
            derived_to, derived_cc, derived_msg_id = derive_reply_all(
                ident, thread_id=thread_id,
                message_id=None if thread_id else reply_to_message_id,
                check_quiet=True, old_thread=old_thread,
            )
            to = derived_to
            cc = ", ".join(x for x in (derived_cc, cc) if x) or None
            reply_to_message_id = reply_to_message_id or derived_msg_id
            if thread_id:
                reply_to_message_id = derived_msg_id
        attachments = list(attach)
        if attach_from_thread:
            attachments += [
                a["saved_to"]
                for a in collect_thread_attachments(ident, attach_from_thread)
            ]
        result = send(
            ident, to=to, subject=subject, body_text=Path(body_file).read_text(encoding="utf-8"),
            cc=cc, reply_to_message_id=reply_to_message_id,
            attachments=attachments, dry_run=dry_run,
            html_override=(Path(html_file).read_text(encoding="utf-8")
                           if html_file else None),
        )
    except AgentEmailError as e:
        raise click.ClickException(str(e) + _fallback_note(account or _acct(ident)))
    click.echo(json.dumps(result, indent=2))


@email_group.command("forward")
@_with_identity_options
@click.argument("thread_id")
@click.option("--to", required=True, help="Comma-separated recipients.")
@click.option("--cc")
@click.option("--note-file", type=click.Path(exists=True, dir_okay=False),
              help="Your note above the forwarded message (plain text). The pre-send "
                   "review receipt is keyed to THIS file — record it with `review-receipt "
                   "--body-file <note-file>`. Omit for a bare forward (review an empty file).")
@click.option("--message-id", help="Forward this message of the thread instead of the latest.")
@click.option("--dry-run", is_flag=True, help="Render the forward without sending.")
def email_forward(repo, agent, account, client, thread_id, to, cc, note_file,
                  message_id, dry_run):
    """Forward a message as the agent — original From/Date/Subject/To, its body, and every
    attachment under its real filename. Use this, not `send --attach-from-thread`, when
    asked to "forward" something."""
    stale = engine_staleness_error()
    if stale:
        raise click.ClickException(f"REFUSING to send — {stale}")
    note = Path(note_file).read_text(encoding="utf-8") if note_file else ""
    try:
        ident = _identity_from_opts(repo, agent, account, client)
        result = forward(ident, thread_id, to=to, cc=cc, note=note,
                         message_id=message_id, dry_run=dry_run)
    except AgentEmailError as e:
        raise click.ClickException(str(e))
    click.echo(json.dumps(result, indent=2))


@email_group.command("review-receipt")
@_with_identity_options
@click.option("--body-file", type=click.File("r"), required=True,
              help="The EXACT body file you are about to send.")
@click.option("--caught", multiple=True,
              help="What the review actually found and you fixed. Repeatable. Omit only "
                   "if the review genuinely found nothing AFTER you read the draft back.")
@click.option("--verdict", default="clean",
              type=click.Choice(["clean", "fixed"]),
              help="clean = nothing found; fixed = found something and corrected it.")
@click.option("--commitment", "commitments", multiple=True,
              help='Rule ONE commitment-class phrase: "<substring>=grounded:<mechanism>" '
                   'or "<substring>=cut". Repeatable. The receipt is REFUSED while any '
                   "such phrase in the body is unruled — run it once to see the list.")
def email_review_receipt(repo, agent, account, client, body_file, caught, verdict,
                         commitments):
    """Record that agent-turn-review ran against THIS body, unblocking the send.

    The receipt is keyed to a fingerprint of the body as it will be rendered, so revising
    the draft invalidates it — a review of an earlier revision never carries over. That is
    the point: it makes "reviewed v1, sent v3" impossible rather than merely discouraged.
    """
    from orchestrator import review_receipt
    try:
        ident = _identity_from_opts(repo, agent, account, client, gog=False)
    except AgentEmailError as e:
        raise click.ClickException(str(e))
    body = body_file.read()
    try:
        path = review_receipt.record(ident.slug, body, caught=list(caught), verdict=verdict,
                                     commitments=list(commitments))
    except AgentEmailError as e:
        # Unruled commitment-class phrases: the refusal enumerates them and how to rule.
        raise click.ClickException(str(e))
    click.echo(json.dumps({
        "recorded": True,
        "slug": ident.slug,
        "fingerprint": review_receipt.fingerprint(body),
        "verdict": verdict,
        "caught": list(caught),
        "commitments": list(commitments),
        "receipt": str(path),
    }, indent=2))


def _awaiting_reply(ident: EmailIdentity, ses: dict | None, thread_id: str) -> str:
    """Why this thread may not be marked read or archived without a reason, or "".

    A read thread is what the owed-reply sweep calls HANDLED, so clearing one whose newest
    message is someone else's hides an unanswered message. Machine mail waits on nobody.
    A thread that cannot be read is refused too: nothing was checked."""
    try:
        if ses:
            msgs = ses_read_thread(ses, thread_id).get("messages") or []
        else:
            msgs = read_thread(ident, thread_id).get("messages") or []
    except (AgentEmailError, subprocess.SubprocessError, OSError) as e:
        return f"could not read the thread to see whose message is newest: {e}"
    if not msgs:
        return ""
    last = msgs[-1]
    sender = last.get("from") or last.get("from_addr") or ""
    if (last.get("direction") == "out" or _is_self(sender, ident)
            or last.get("is_automated") or _NOREPLY_FROM.search(sender)):
        return ""
    return (f"refused: the newest message is from {sender or 'an unknown sender'}, not you. "
            "Reply first, or say why none is owed: --no-reply \"<why>\"")


def _set_state_by_thread(repo, agent, account, client, thread_ids: list[str], state: dict,
                         gmail_fn, no_reply: str = "") -> tuple[EmailIdentity, list[dict]]:
    """mark-read / archive with each thread routed by its own ref: SES UUIDs through
    canopy-web (whatever the primary address is), everything else through the primary's
    backend. Without a `no_reply` reason, a thread still waiting on the agent's answer is
    left as it is (`_awaiting_reply`). Results come back in the order the ids were given."""
    by_tid: dict[str, dict] = {}
    ident = None

    def clear(ident, ses, tids: list[str]) -> None:
        for tid in tids:
            why = "" if no_reply.strip() else _awaiting_reply(ident, ses, tid)
            if why:
                by_tid[tid] = {"thread_id": tid, "ok": False, "error": why}
        todo = [t for t in tids if t not in by_tid]
        if todo:
            got = ses_set_state(ses, todo, state) if ses else gmail_fn(ident, todo)
            by_tid.update({r["thread_id"]: r for r in got})

    uuids = [t for t in thread_ids if _is_uuid(t)]
    others = [t for t in thread_ids if not _is_uuid(t)]
    for tid in uuids:
        ident, ses = _route_for(repo, agent, account, client, thread_id=tid)
        clear(ident, ses, [tid])
    if others:
        ident, ses = _route_for(repo, agent, account, client)
        clear(ident, ses, others)
    return ident, [by_tid[t] for t in thread_ids if t in by_tid]


_no_reply_option = click.option(
    "--no-reply", default="", metavar="WHY",
    help="Why no reply is owed. Needed when a thread's newest message is a person's, not yours.")


@email_group.command("mark-read")
@_with_identity_options
@_no_reply_option
@click.argument("thread_ids", nargs=-1, required=True)
def email_mark_read(repo, agent, account, client, no_reply, thread_ids):
    """Remove the UNREAD label from THREAD_IDS (gog thread modify; API reads don't clear it).

    Refuses a thread whose newest message is a person's, not yours, unless --no-reply says
    why none is owed."""
    ident = None
    try:
        ident, results = _set_state_by_thread(
            repo, agent, account, client, list(thread_ids), {"unread": False}, mark_read,
            no_reply)
    except AgentEmailError as e:
        raise click.ClickException(str(e) + _fallback_note(account or _acct(ident)))
    failed = 0
    for res in results:
        if res["ok"]:
            click.echo(f"{res['thread_id']} -> read"
                       + (f" (no reply: {no_reply.strip()})" if no_reply.strip() else ""))
        else:
            failed += 1
            click.echo(f"{res['thread_id']} -> ERROR {res['error']}"
                       f"{_fallback_note(ident.account)}")
    if failed:
        sys.exit(1)


@email_group.command("archive")
@_with_identity_options
@_no_reply_option
@click.argument("thread_ids", nargs=-1, required=True)
def email_archive(repo, agent, account, client, no_reply, thread_ids):
    """Archive THREAD_IDS out of the agent's OWN inbox (removes INBOX + UNREAD).

    Turn housekeeping for a handled or not-actionable thread — own mailbox only,
    reversible, so it needs no approval gate. Name it in the turn closeout. Refuses a
    thread whose newest message is a person's, not yours, unless --no-reply says why none
    is owed.
    """
    ident = None
    try:
        ident, results = _set_state_by_thread(
            repo, agent, account, client, list(thread_ids),
            {"archived": True, "unread": False}, archive, no_reply)
    except AgentEmailError as e:
        raise click.ClickException(str(e) + _fallback_note(account or _acct(ident)))
    failed = 0
    for res in results:
        if res["ok"]:
            click.echo(f"{res['thread_id']} -> archived"
                       + (f" (no reply: {no_reply.strip()})" if no_reply.strip() else ""))
        else:
            failed += 1
            click.echo(f"{res['thread_id']} -> ERROR {res['error']}"
                       f"{_fallback_note(ident.account)}")
    if failed:
        sys.exit(1)


def _dangling_options(fn):
    for opt in reversed([
        click.option("--days", default=OWED_DEFAULT_DAYS, show_default=True,
                     help="How far back to sweep."),
        click.option("--limit", default=OWED_DEFAULT_LIMIT, show_default=True,
                     help="Cap on threads inspected."),
        click.option("--stale-after", default=STALE_AFTER_DAYS, show_default=True,
                     help="Flag an UNREAD thread older than this as stale — nobody "
                          "looked in a long time and the answer is likely moot."),
        click.option("--older-than", default=0, show_default=True,
                     help="Only report threads at least this many days old."),
        click.option("--include-automated", is_flag=True,
                     help="Also report threads whose last message is machine-generated."),
        click.option("--json", "as_json", is_flag=True,
                     help="Emit JSON instead of a table."),
        click.option("--no-owners", is_flag=True,
                     help="Skip the canopy-web lookup that bands an unread thread OWNED "
                          "when a turn keyed to it is working it."),
    ]):
        fn = opt(fn)
    return fn


def _run_dangling(repo, agent, account, client, days, limit, stale_after, older_than,
                  include_automated, as_json, no_owners=False, owner_lookup=None):
    try:
        ident = _identity_from_opts(repo, agent, account, client, gog=False)
        gmail = not has_no_gmail(ident)
        if gmail:
            ident = _identity_from_opts(repo, agent, account, client)
        # An explicit --account names one mailbox; else every address the agent has is swept.
        routes, problems = hosted_routes([ident.account] if account else sorted(ident.addresses))
        for problem in problems:
            click.echo(f"WARNING: not swept, canopy-web could not say who hosts {problem}", err=True)
        owners = None
        if not no_owners:
            owners = (owner_lookup or harness_turn_owners)(ident.slug)
        how = dict(days=days, limit=limit, stale_after=stale_after,
                   include_automated=include_automated, owners=owners)
        rows = _oldest_first((dangling_threads(ident, **how) if gmail else [])
                             + (hosted_dangling_threads(ident, routes, **how) if routes else []))
        swept = ", ".join(([ident.account] if gmail else []) + [r["address"] for r in routes])
    except AgentEmailError as e:
        raise click.ClickException(str(e))
    if older_than:
        rows = [o for o in rows if (o["age_days"] or 0) >= older_than]
    if as_json:
        click.echo(json.dumps({"account": ident.account, "swept": swept.split(", "), "days": days,
                               "stale_after": stale_after, "dangling": rows}, indent=2))
        return
    if not rows:
        click.echo(f"No dangling threads in the last {days}d for {swept} "
                   "— every thread's last word is ours.")
        return

    def line(o):
        age = "?" if o["age_days"] is None else f"{o['age_days']}d"
        tags = []
        if not o["ever_replied"]:
            tags.append("never replied")
        if o.get("new_since_owner"):
            w = o["owner"]
            tags.append(f"new since its owner's last turn ({w.get('origin') or 'turn'} "
                        f"session {w.get('session') or '?'}, {w.get('last_at') or '?'})")
        if o.get("stale"):
            tags.append("STALE — nobody looked in "
                        f"{'?' if o['age_days'] is None else o['age_days']}d")
        tag = ("  [" + "; ".join(tags) + "]") if tags else ""
        return (f"  {age:>5}  {o['thread_id']}  {o['last_from'][:36]:<36} "
                f"{o['subject'][:44]}{tag}")

    respond = [o for o in rows if o["disposition"] == "respond"]
    owned = [o for o in rows if o["disposition"] == "owned"]
    handled = [o for o in rows if o["disposition"] == "handled"]

    if owned:
        click.echo(f"OWNED — {len(owned)} unread thread(s) a canopy-web turn keyed to "
                   "the thread is working (or did recently):\n")
        for o in owned:
            click.echo(line(o))
            w = o["owner"]
            state = "LIVE" if w.get("live") else f"last {w.get('last_at') or '?'}"
            click.echo(f"         owner: {w.get('origin') or 'turn'} session "
                       f"{w.get('session') or '?'} on {w.get('runner') or '?'} "
                       f"({w.get('turns', 1)} turn(s), {state})")
        click.echo("\n  Unread is not the same as unhandled here: the work is happening in "
                   "that session,\n  often a chat with the principal on another runner. "
                   "Read it before acting; do NOT\n  answer this thread on top of it. "
                   "Leave it unread — the owner disposes of it.\n")

    if respond:
        click.echo(f"NEEDS ATTENTION — {len(respond)} thread(s) NOTHING has disposed of "
                   f"(still unread):\n")
        for o in respond:
            click.echo(line(o))
        click.echo("\n  Either no turn ever looked at it — the implicit failure this "
                   "sweep exists to catch —\n  or a draft is parked at the approval "
                   "gate. Read one:\n")
        click.echo("    canopy email read <threadId> --repo <agent repo>   (a UUID is a hosted "
                   "thread)\n")
        click.echo("  A STALE one is usually closed rather than answered cold: the "
                   "answer has been\n  overtaken. Any reply still goes through your "
                   "approval gate.\n")

    if handled:
        click.echo(f"HANDLED — {len(handled)} thread(s) a turn already disposed of "
                   "(read, last word theirs).\n  Not a debt. Do NOT answer these "
                   "late:\n")
        for o in handled:
            click.echo(line(o))
        click.echo("\n  A turn looked at each of these and closed out without replying. "
                   "That was a\n  DECISION: the exchange finished, it moved to Slack, or "
                   "the answer wasn't good\n  enough and a human ended it. Answering now "
                   "reopens what someone closed.\n  Archive them (reversible, own "
                   "mailbox only):\n")
        click.echo("    canopy email archive "
                   + " ".join(o["thread_id"] for o in handled)
                   + " --repo <agent repo> --no-reply \"<why>\"\n")
        click.echo("  Override only if you know the work is still live — and then it is "
                   "the WORK you\n  restart, on its own channel, not this thread you "
                   "answer.")


@email_group.command("dangling")
@_with_identity_options
@_dangling_options
def email_dangling(repo, agent, account, client, days, limit, stale_after, older_than,
                   include_automated, as_json, no_owners):
    """DANGLING threads — their last message, no reply from us.

    Run this EVERY turn, BEFORE any "inbox clear" early return. A dangling thread
    generates no new inbound by definition, so a turn driven by unread mail can never
    surface it, and a quiet inbox is exactly when it matters most. Sweeps Gmail and every
    address canopy-web hosts for the agent; one without Gmail is swept on canopy-web alone.

    FINDING ONE IS NOT A VERDICT. What decides is whether a turn ever DISPOSED of it:

    \b
      NEEDS ATTENTION (unread)  nothing concluded on it — no turn looked, or a draft
                                is parked at the gate. Live.
      HANDLED (read)            a turn saw it and closed out without replying. That
                                was a decision. Archive it; don't answer it late.

    A turn is synchronous: mail arrives, you fire, the session concludes. So a thread you
    read and closed out is one you decided about — it finished, moved to Slack, or a
    human ended it. Answering it now reopens what someone closed.

    Read-only. It prints the `canopy email archive` line; it never archives anything.
    """
    _run_dangling(repo, agent, account, client, days, limit, stale_after, older_than,
                  include_automated, as_json, no_owners)


@email_group.command("owed", hidden=True)
@_with_identity_options
@_dangling_options
def email_owed(repo, agent, account, client, days, limit, stale_after, older_than,
               include_automated, as_json, no_owners):
    """Deprecated alias for `dangling`.

    Renamed because the noun was teaching the wrong model: "owed" states a conclusion the
    query cannot support, and twice produced the wrong action from a correct finding. What
    the sweep observes is that a thread DANGLES; whether anything is owed is decided
    afterwards, by handled-ness.
    """
    sys.stderr.write("NOTE: `canopy email owed` is now `canopy email dangling` — the "
                     "sweep finds dangling threads; it does not establish a debt.\n")
    _run_dangling(repo, agent, account, client, days, limit, stale_after, older_than,
                  include_automated, as_json, no_owners)


@email_group.command("read")
@_with_identity_options
@click.argument("thread_id")
def email_read(repo, agent, account, client, thread_id):
    """Read a Gmail THREAD as the agent → normalized JSON: per message the headers, the
    decoded `body_text` (quoted tail trimmed; text/plain, falling back to the flattened
    text/html twin so an HTML-only message is never blank), an `is_automated` flag with the
    `Auto-Submitted`/`Precedence`/`Sender` headers behind it, and each attachment's id; plus
    a thread-level `reply_all` recipient set (To/Cc/reply_to_message_id). Pass a THREAD id
    (gog 404s on a bare message id); an email Message-ID (`<...@...>`) is looked up to its
    thread, and a canopy conversation UUID reads the SES thread. Attachment ids feed `fetch-attachment`. The fleet's
    sanctioned inbound read path — replaces per-agent gog read + base64-decode wrappers."""
    try:
        if _is_uuid(thread_id):
            # A canopy conversation id: an SES thread. `_route_for` reads it from canopy-web,
            # or says plainly that none of this agent's addresses resolves to SES.
            _ident, ses = _route_for(repo, agent, account, client, thread_id=thread_id)
            click.echo(json.dumps(ses_read_thread(ses, thread_id), indent=2))
            return
        ident = _identity_from_opts(repo, agent, account, client)
        result = read_thread(ident, thread_id)
    except AgentEmailError as e:
        raise click.ClickException(str(e))
    click.echo(json.dumps(result, indent=2))


class _GmailQuery(click.Command):
    """Lets a query start with a minus (`-from:ann@example.org`), as Gmail writes "not".

    Only what cannot be a mistyped flag: `-max 5` or `-json`, searched for, would answer that there is no such mail."""

    MARK = "\0"
    NOT = re.compile(r"""-(?:\w+:|["({]|[^-].*\s)""")

    def parse_args(self, ctx, args):
        return super().parse_args(ctx, [self.MARK + a if self.NOT.match(a) else a for a in args])


def _search_line(row: dict) -> str:
    """One thread as one line. What a sender wrote is flattened: a subject cannot start a line of its own."""
    def flat(value):
        return " ".join(str(value or "").split())
    count = row.get("messageCount") or 1
    state = [f"{count} message{'s' if count != 1 else ''}"]
    if "UNREAD" in (row.get("labels") or []):
        state.append("unread")
    return (f"{flat(row.get('id'))}  {flat(row.get('date'))}  {flat(row.get('from')) or '?'}  "
            f"{flat(row.get('subject')) or '(no subject)'}  [{', '.join(state)}]")


@email_group.command("search", cls=_GmailQuery)
@_with_identity_options
@click.option("--max", "--limit", "most", type=click.IntRange(1, 100), default=20, show_default=True,
              help="The most threads to show.")
@click.option("--json", "-j", "as_json", is_flag=True,
              help="Emit JSON: {account, more, threads}, each thread as `gog gmail search` gives it.")
@click.argument("query", nargs=-1, required=True)
def email_search(repo, agent, account, client, most, as_json, query):
    """Search the agent's own Gmail → one line per thread: id, last message, first sender, subject.

    QUERY is Gmail's own search language: `canopy email search "from:ann@example.org newer_than:4d"`.
    Read a thread with `canopy email read <id>`. It only reads. Mail that canopy-web hosts is not in
    Gmail: list that with `canopy email inbox --all`."""
    asked = " ".join(query).replace(_GmailQuery.MARK, "").strip()
    if not asked:
        raise click.UsageError("the query is empty")
    try:
        ident = _identity_from_opts(repo, agent, account, client, gog=False)
        if has_no_gmail(ident):
            raise AgentEmailError(f"{ident.account} is a mailbox canopy-web hosts, not Gmail, and it has no search. "
                                  "List its threads with `canopy email inbox --all`.")
        ident = _identity_from_opts(repo, agent, account, client)
        rows = search_threads(ident, asked, limit=most + 1, every_page=False)
    except AgentEmailError as e:
        raise click.ClickException(str(e))
    more, rows = len(rows) > most, rows[:most]
    others = [] if account else sorted(ident.addresses - {ident.account.lower()})
    if others:
        click.echo(f"Only {ident.account} was searched, not {', '.join(others)} "
                   "(hosted mail: `canopy email inbox --all`).", err=True)
    if as_json:
        click.echo(json.dumps({"account": ident.account, "more": more, "threads": rows}, indent=2))
        return
    for row in rows:
        click.echo(_search_line(row))
    if more:
        click.echo(f"There are more than these {most}: narrow the query, or raise --max (100 at most).")
    if not rows:
        click.echo(f"no thread in {ident.account} matches {asked!r}")


@email_group.command("thread")
@_with_identity_options
@click.argument("thread_id")
def email_thread(repo, agent, account, client, thread_id):
    """Print a THREAD's messages as readable plain text (SES mailboxes only for now).

    For a Gmail mailbox use `canopy email read <thread-id>` (normalized JSON)."""
    try:
        ident, ses = _route_for(repo, agent, account, client, thread_id=thread_id)
        if ses is None:
            raise click.ClickException(
                f"thread is SES-only for now ({ident.account} is a Gmail mailbox) — "
                "use `canopy email read <thread-id>` for Gmail threads.")
        click.echo(format_ses_thread(ses_read_thread(ses, thread_id)), nl=False)
    except AgentEmailError as e:
        raise click.ClickException(str(e))


@email_group.command("inbox")
@_with_identity_options
@click.option("--all", "show_all", is_flag=True,
              help="Include read threads (default: unread only).")
@click.option("--archived", is_flag=True,
              help="List archived threads, read and unread, instead of the inbox.")
@click.option("--json", "as_json", is_flag=True,
              help="Emit JSON: {agent, mailboxes, threads} instead of one line per thread.")
def email_inbox(repo, agent, account, client, show_all, archived, as_json):
    """List the agent's canopy-hosted mailbox (unread by default).

    canopy-web keeps every message to a hosted address, including mail that never started a
    turn, so this is the hosted inbox sweep. One line per thread: `*` (unread), thread
    UUID, last-message time, counterpart, subject. Triage each with
    `canopy email thread <uuid>`, then `mark-read` / `archive`. A Gmail-only agent has no
    hosted mailbox; its sweep is `canopy email dangling` and an unread scan of Gmail."""
    try:
        if account:
            slug, own = agent or account.split("@")[0], [account]
        else:
            repo_dir = Path(repo) if repo else (find_agent_repo(agent) if agent else Path.cwd())
            ident = resolve_email_identity(repo_dir)
            slug = ident.slug
            own = [ident.email] + sorted(ident.addresses - {ident.email.lower()})
        routes, problems = hosted_routes(own)
        if not routes and problems:
            raise AgentEmailError(
                "could not ask canopy-web whether this agent has a hosted mailbox — "
                + "; ".join(problems))
        threads = []
        for route in routes:
            for t in ses_list_threads(route, slug=slug, archived=archived,
                                      unread_only=not (show_all or archived)):
                threads.append({**t, "workspace": route["workspace"]})
    except AgentEmailError as e:
        raise click.ClickException(str(e))
    threads.sort(key=lambda t: str(t.get("last_message_at") or ""), reverse=True)
    mailboxes = [{"address": r["address"], "workspace": r["workspace"],
                  "agent": r.get("agent") or slug} for r in routes]
    if as_json:
        click.echo(json.dumps({"agent": slug, "mailboxes": mailboxes, "threads": threads},
                              indent=2))
        return
    if not routes:
        click.echo(
            f"{slug} has no canopy-hosted mailbox: canopy-web hosts none of "
            f"{', '.join(own)}. Its inbox sweep is the Gmail one — `canopy email dangling` "
            "plus an unread scan of the Gmail inbox.")
        return
    which = "archived" if archived else ("all" if show_all else "unread")
    for m in mailboxes:
        click.echo(f"# {m['address']} (workspace {m['workspace']}) — {which}")
    if not threads:
        click.echo(f"no {which} threads")
        return
    for t in threads:
        click.echo(format_inbox_line(t))


@email_group.command("why")
@_with_identity_options
@click.argument("thread_id")
@click.option("--json-output", is_flag=True, help="Print the verdict as JSON.")
def email_why(repo, agent, account, client, thread_id, json_output):
    """Which row of the fleet's inbound-email table a thread lands in (wake or archive),
    and the header, address or phrase that put it there. The table is
    orchestrator/inbox_rules.py; the same rows drive the Gmail filters and the runner."""
    try:
        ident = _identity_from_opts(repo, agent, account, client)
        res = why_thread(ident, thread_id)
    except AgentEmailError as e:
        raise click.ClickException(str(e))
    if json_output:
        click.echo(json.dumps(res, indent=2))
        return
    click.echo(f"thread   {res['thread_id']} ({ident.account})")
    click.echo(f"message  {res['message_id']}  from {res['from']}")
    click.echo(f"subject  {res['subject']}")
    click.echo(f"row      {res['row']}")
    action = f"label {res['label']}" if res["bucket"] == "archive" else "start a turn"
    click.echo(f"bucket   {res['bucket']} — {action}")
    click.echo(f"evidence {res['evidence']}")
    state = ", ".join(res["thread_labels"]) or "none"
    click.echo(f"now      row labels on thread: {state}; "
               f"{'in inbox' if res['in_inbox'] else 'archived'}, "
               f"{'unread' if res['unread'] else 'read'}")


@email_group.command("fetch-attachment")
@_with_identity_options
@click.argument("message_id")
@click.argument("attachment_id")
@click.option("--out", "out_dir", type=click.Path(file_okay=False),
              help="Copy the downloaded file into this dir (else it stays in gog's cache).")
def email_fetch_attachment(repo, agent, account, client, message_id, attachment_id, out_dir):
    """Download ONE attachment as the agent → JSON {path, bytes, saved_to}. There is NO -o
    flag; the file lands in gog's cache and this returns its .path (no base64 `data`). Get
    the attachment_id from `email read`'s attachments[]. Parse xlsx/docx with Python stdlib
    (zipfile+xml) — the env is externally-managed, so don't pip install."""
    try:
        ident = _identity_from_opts(repo, agent, account, client)
        result = fetch_attachment(ident, message_id, attachment_id, out_dir=out_dir)
    except AgentEmailError as e:
        raise click.ClickException(str(e))
    click.echo(json.dumps(result, indent=2))


@email_group.command("apply-filters")
@click.option("--all", "all_agents", is_flag=True, help="Apply to EVERY discovered agent mailbox.")
@click.option("--repo", type=click.Path(exists=True, file_okay=False), help="Agent repo (resolve its mailbox).")
@click.option("--agent", help="Agent slug (locate its repo).")
@click.option("--account", help="Explicit mailbox.")
@click.option("--client", help="Explicit gog client.")
@click.option("--sweep", is_flag=True,
              help="Also retroactively archive+mark-read matching mail ALREADY in the inbox "
                   "(clears the junk backlog so it doesn't spawn turns).")
@click.option("--dry-run", is_flag=True)
def email_apply_filters(all_agents, repo, agent, account, client, sweep, dry_run):
    """Push the fleet inbox filters to one mailbox or, with --all, every agent's: the Gmail
    half of the inbound-email table (orchestrator/inbox_rules.py — the single source of
    truth). Creates the row labels, then one labelled filter per Gmail query. Idempotent."""
    from orchestrator import inbox_filters
    targets = []  # (label, account, client)
    if all_agents:
        import json as _json
        from orchestrator.fleet_align import discover_agents
        for a in discover_agents():
            aj = a.path / "config" / "agent.json"
            if not aj.is_file():
                continue
            d = _json.loads(aj.read_text(encoding="utf-8"))
            # The Gmail inbox is the Google account's (EmailIdentity.account).
            acct = d.get("google_account") or d.get("email") or d.get("mailbox")
            if acct:
                targets.append((a.slug, acct, d.get("gog_client") or "canopy"))
    else:
        try:
            ident = _identity_from_opts(repo, agent, account, client)
        except AgentEmailError as e:
            raise click.ClickException(str(e))
        targets.append((ident.slug, ident.account, ident.client))
    if not targets:
        raise click.ClickException("no target mailboxes (use --all, or --agent/--repo/--account+--client)")
    for label, acct, cli in targets:
        try:
            res = inbox_filters.apply_filters(acct, cli, dry_run=dry_run)
            line = f"{label} ({acct}): applied={res['applied']} skipped={res['skipped']}"
            # Deleting a live filter is the one destructive thing this command does — say so
            # rather than folding it into a silent "applied".
            if res.get("superseded"):
                line += f" superseded={res['superseded']}"
            if res.get("relabelled"):
                line += f" replaced-unlabelled={res['relabelled']}"
            if res.get("labels_created"):
                line += f" labels-created={res['labels_created']}"
            if sweep:
                line += f" | swept-existing={inbox_filters.sweep_existing(acct, cli, dry_run=dry_run)}"
        except inbox_filters.FilterError as e:
            line = f"{label} ({acct}): ERROR {e}"
        click.echo(line)


@email_group.command("client")
@_with_identity_options
@click.option("--json", "as_json", is_flag=True,
              help="Print account, client, declared client, the clients holding the mailbox, and why.")
def email_client(repo, agent, account, client, as_json):
    """The gog client this agent's Google calls use on THIS machine — the one rule.

    Print it and pass it to gog: `gog … --account <mailbox> --client "$(canopy email
    client --repo .)"`. The declared `gog_client` when this machine holds a token under
    it; else the fleet client it does hold (`canopy`, then `canopy-web` — one app, two
    ways to sign in); else the single other client holding the mailbox. Every caller
    that builds a gog command — Python, TypeScript or a shell line in a skill — asks
    this instead of hardcoding a client, so a mailbox signed in either way works.
    """
    try:
        if account:
            # A bare mailbox: the fleet client is what it declares (no repo to read).
            ident = EmailIdentity(slug=agent or account.split("@")[0], account=account,
                                  client=DEFAULT_CLIENT)
        else:
            repo_dir = Path(repo) if repo else (find_agent_repo(agent) if agent else Path.cwd())
            ident = resolve_email_identity(repo_dir)
    except AgentEmailError as e:
        raise click.ClickException(str(e))
    if client:  # an explicit --client is a human decision: honoured, and reported as such
        ident.client = client
        rec = ClientReconciliation(account=ident.account, declared=client, client=client)
    else:
        rec = reconcile_client(ident, runner=subprocess.run, apply=True)
    if as_json:
        click.echo(json.dumps({
            "slug": ident.slug, "account": ident.account, "client": ident.client,
            "declared": rec.declared, "changed": rec.changed,
            "candidates": rec.candidates, "note": rec.note,
        }))
    else:
        click.echo(ident.client)


@email_group.command("preflight")
@_with_identity_options
def email_preflight(repo, agent, account, client):
    """Check the agent's gog Gmail auth is alive; print the exact remediation if not."""
    if account and not client and _is_own_address(repo, agent, account):
        account = None  # naming the agent's own address asks the same question as naming none
    try:
        hosted = _hosted_identity(repo, agent, account)
        ident = hosted or _identity_from_opts(repo, agent, account, client)
    except AgentEmailError as e:
        raise click.ClickException(str(e))
    if hosted:
        ok, lines = True, [f"OK: {hosted_only_note(ident)}."]
    else:
        ok, lines = preflight(ident)
    for line in lines:
        click.echo(line)
    stale = engine_staleness_error()
    if stale:
        ok = False
        click.echo(f"FIX: {stale}")
    if not ok:
        sys.exit(1)
