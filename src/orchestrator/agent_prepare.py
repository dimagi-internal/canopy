"""`canopy agent prepare` — make ONE agent runnable on THIS machine, the same way everywhere.

    canopy agent prepare --slug ace --runner [--agent-root /opt/agents] [--credentials-only]
                         [--env-only] [--report] [--json]
    canopy agent bootstrap [--slug …]          # a PERSON's laptop: the same steps, person mode

WHY ONE IMPLEMENTATION (docs/architecture/agent-setup-lifecycle.md).
Preparing an agent had five homes: canopy-web's runner/ec2/bootstrap_agents.sh (1,400 lines
of bash, a fleet-wide batch at box start), cloud_runner.py's per-claim patches (env refresh,
lazy clone, pull), this module's laptop twin, `canopy agent env`, and an unwired runtime
reconciler. The laptop runner did none of it. Every lesson in that bash — the token names its
client, newest token wins, the shared client needs the TENANT's key, a
stale clone is still a clone, readiness is a CALL — is kept here, once, and every runner calls
this per agent.

TWO CREDENTIAL MODES, one set of steps:
  person  — `canopy agent bootstrap`: the signed-in person's own canopy-web identity.
            (agent_bootstrap.py)
  runner  — `--runner`: everything from canopy-web's `/api/agents/<slug>/credentials/resolve`,
            asked with the RUNNER's token (CANOPY_TOKEN): the agent's Canopy vault values,
            the workspace's shared vault, the owner's lent GitHub token, the instance's
            mailbox, canopy-web's gog-token.

RUNNER STEPS, in order (each says what it did; one failing never stops the rest):
  1. repo — clone, or `git pull --ff-only`, with the owner's GitHub token on that one git
     command only. A pull that fails on an existing clone provisions the clone as it is.
     A STORED agent (the resolve payload's `definition.source == "stored"`) has no GitHub
     repo: the same dest is a clone of its canopy-web git repo (`definition.git_url`,
     fetched with the runner's token on that command only; agent_materialize.py,
     docs/architecture/stored-agents.md); every later step is unchanged. A stored dir whose
     agent was exported to GitHub is repointed at that repo and pulled.
  2. env — ~/.<slug>/.env written from the agent's Canopy vault values.
  3. plugins — its own plugin from the clone (a directory marketplace: the pull is the
     update); each required plugin cloned beside the CLI's marketplaces, pulled every pass,
     node deps installed, its declared key files staged from the agent's Canopy vault;
     then `bin/<slug>-setup`.
  4. gmail — the token's own client materialized from the right vault with the right key,
     canopy-web's token imported, the account mapped, then
     verified by making the call; turn-client compared with what turns present.
  5. report — POST /api/agents/<slug>/bootstrap-report: what this box could actually do.
`--credentials-only` does 4 + 5 only (no clone, no re-provision under a live agent);
`--env-only` does 2 only (a claim's cheap refresh).

SECRETS OFF DISK (opt-in; runner isolation units, spec §4). With `$CANOPY_TURN_ENV_ROOT`
set (the runner's tmpfs root for per-turn env files) or `--no-secret-files`, step 2
resolves the values IN MEMORY and checks them, and writes no `~/.<slug>/.env`, no
`<clone>/.env` and no `.gws-sa-key.json` copy. `bin/<slug>-setup` gets its env through a
0600 file under that root that is removed as soon as it exits. The runner writes each
turn's env itself at claim (`canopy cred env --runner --out …`). Without either, nothing
changes: the live fleet keeps its files until its runner opts in.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from orchestrator import canopy_web
from orchestrator.agent_bootstrap import (
    SHARED_CLIENT_ITEMS,
    AgentReport,
    Bootstrapper,
    _first_line,
    _write_private,
    client_missing_why,
)
from orchestrator.agent_doctor import declared_required_plugins
from orchestrator.agent_web import normalize_repo_url
from orchestrator.agent_email import gog_client_credentials
GIT_HELPER = ('!f() { test "$1" = get || exit 0; [ -n "$GH_TOKEN" ] || exit 0; '
              'echo username=x-access-token; echo "password=$GH_TOKEN"; }; f')

Runner = Callable[..., subprocess.CompletedProcess]


def canopy_fleet_updater(home: Path) -> Optional[Path]:
    """The installed canopy plugin's fleet updater, or None when it has no `--refresh` (an older
    one ignores the flag and runs a whole-fleet update instead)."""
    try:
        reg = json.loads((home / ".claude" / "plugins" / "installed_plugins.json")
                         .read_text(encoding="utf-8"))
        entries = (reg.get("plugins") or {}).get("canopy@canopy") or []
        script = Path(entries[0]["installPath"]) / "hooks" / "fleet_session_start_update.py"
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
        return None
    try:
        return script if "def refresh_plugin(" in script.read_text(encoding="utf-8") else None
    except OSError:
        return None


@dataclass
class RunnerCredentials:
    """What canopy-web lends a runner for one agent. Any field may be blank."""
    github_token: str = field(default="", repr=False)
    mailbox: str = ""
    #: Where `mailbox` lives (canopy-web): "ses" = canopy-hosted — mail goes through
    #: canopy-web (`canopy email`), there is no Gmail to sign in; "google"/"" = Gmail via gog.
    mailbox_backend: str = ""
    #: The agent's Google account (Drive/Docs/gog), when it is not `mailbox` — an
    #: SES-hosted primary has no Google account behind it. "" (or an older canopy-web
    #: that does not send it) = the Google account IS `mailbox`.
    google_account: str = ""
    web_gog_token: Optional[str] = field(default=None, repr=False)
    repo_url: str = ""
    #: Where the agent's definition lives: {source: "repo"|"stored", revision, root_sha256}
    #: from the resolve payload (or /runtime). {} from a canopy-web that does not say.
    definition: dict = field(default_factory=dict)
    error: str = ""
    #: The agent's env, from the Canopy vault: canopy-web's resolved values.
    values: dict = field(default_factory=dict, repr=False)
    #: The resolve body's top-level secrets a runner hands a turn as-is (`cred env --runner
    #: --print-json`), each only when the resolve returned it: RESOLVE_EXTRAS.
    extras: dict = field(default_factory=dict, repr=False)


#: Top-level fields of the /credentials/resolve body (its own names) that
#: `cred env --runner --print-json` passes through beside `values`. `delegated` is
#: {name: plaintext} of the credentials people delegated to the agent, opened with this
#: box's own key (`cred_resolve.open_delegated`) — never written to the agent's env.
#: `vault_layers` (`cred_resolve.merge_vault_layers`) and `sealed_skipped`
#: (`cred_resolve.open_zk`) are diagnostics, never values: which shared vaults this box
#: opened or could not (and why), and which sealed values it was not a recipient of. A
#: runner that never sees them cannot say why a value an attached vault holds did not
#: reach a turn (a Salesforce login that never got staged looked like "Not authenticated").
RESOLVE_EXTRAS = ("delegated", "vault_layers", "sealed_skipped")


#: What the credentials-only pass (the runner-update timer, every 30 minutes) actually
#: uses: canopy-web's copy of the gog token. Never the agent's other secrets — it writes no
#: env (a turn's claim does, naming its turn), so reading them every 30 minutes outside a
#: turn only put them on the wire.
#: The token AND the OAuth clients it may name: the pass imports the token only with its
#: client beside it (`step_token`), and a box that has never fully prepared an agent has
#: no client on disk to fall back on — asking for the token alone left such a box
#: reporting "the vaults this machine opened hold no 'gog-oauth-client-web'" for a
#: client that was there.
REFRESH_VALUES = ("gog-token", *SHARED_CLIENT_ITEMS.values())


CHECK_PREFIX = "check: "


def verification_purpose(why: str = "") -> str:
    """The X-Canopy-Read-Purpose of a person's (or an agent's) verification run — not the
    box's own refresh. canopy-web still raises its read-outside-a-turn alert for it (a
    header proves nothing; a stolen token could send it too), only worded as the labelled
    check it says it is, so an expected check reads as expected."""
    import getpass
    import socket

    try:
        who = f"{getpass.getuser()}@{socket.gethostname().split('.')[0]}"
    except Exception:  # noqa: BLE001
        who = "unknown"
    label = " ".join((why or "verification run").split())[:120]
    return f"{CHECK_PREFIX}{label} (by {who})"


#: The runner's tmpfs root for per-turn env files. Set → secrets stay off disk (see above).
TURN_ENV_ROOT_VAR = "CANOPY_TURN_ENV_ROOT"


def secrets_off_disk(environ=None) -> bool:
    """Whether this runner keeps decrypted secrets off persistent disk: opted in by
    ``$CANOPY_TURN_ENV_ROOT`` (or ``$CANOPY_NO_SECRET_FILES=1``)."""
    env = os.environ if environ is None else environ
    return bool((env.get(TURN_ENV_ROOT_VAR) or "").strip()
                or (env.get("CANOPY_NO_SECRET_FILES") or "").strip() in ("1", "true", "yes"))


def git_error(text: str, limit: int = 300) -> str:
    """The line of git's output that says what went wrong. git writes progress first
    ("Cloning into '…'...") and the reason last ("fatal: …", "remote: …"), so the first
    line names nothing: the last fatal/error/remote line, else the last line."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return "(no output)"
    told = [ln for ln in lines if ln.lower().startswith(("fatal:", "error:", "remote:"))]
    return (told or lines)[-1][:limit]


def failure_line(text: str, limit: int = 300) -> str:
    """The line of a failed command's output that says what went wrong. A Python crash
    prints "Traceback (most recent call last):" first and the exception last, so its first
    line names nothing (a box reported "refresh nova: Traceback (most recent call last):"
    for days): for a traceback, the last line; otherwise the first."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return "(no output)"
    if any(ln.startswith("Traceback (most recent call last)") for ln in lines):
        return lines[-1][:limit]
    return lines[0][:limit]


def add_marketplace_manifest(repo: Path) -> str:
    """Give a clone the one-plugin marketplace file Claude Code installs from, when its repo
    has a plugin.json and no marketplace.json: "" once written, else why it cannot be.

    Listed in the clone's own exclude file, so the clone stays clean and a pull that brings
    the repo's own file replaces this one."""
    folder = repo / ".claude-plugin"
    try:
        name = json.loads((folder / "plugin.json").read_text(encoding="utf-8")).get("name")
    except (OSError, ValueError, AttributeError):
        name = None
    if not name:
        return f"no .claude-plugin/plugin.json with a name in {repo}, so it has no plugin to install"
    try:
        info = repo / ".git" / "info"
        if (repo / ".git").is_dir():
            info.mkdir(exist_ok=True)
            with open(info / "exclude", "a", encoding="utf-8") as f:
                f.write("\n/.claude-plugin/marketplace.json\n")
        (folder / "marketplace.json").write_text(json.dumps(
            {"name": name, "owner": {"name": name}, "plugins": [{"name": name, "source": "./"}]},
            indent=2) + "\n", encoding="utf-8")
    except OSError as e:
        return f"could not write .claude-plugin/marketplace.json: {e}"
    return ""


def remote_plugin_source(clone: Path, name: str) -> str:
    """'' when `clone`'s marketplace.json gives plugin `name` a path in the clone (or says
    nothing); otherwise what the remote source is, e.g. "url https://…/nova-plugin.git".
    A marketplace whose plugin lives in ANOTHER repo holds no plugin to copy, so the clone
    cannot refresh it; Claude Code's own `plugin update` fetches it."""
    try:
        mp = json.loads((clone / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    for plug in (mp.get("plugins") or []) if isinstance(mp, dict) else []:
        if isinstance(plug, dict) and plug.get("name") == name:
            src = plug.get("source")
            if isinstance(src, dict):
                kind = str(src.get("source") or "remote")
                where = src.get("url") or src.get("repo") or ""
                return f"{kind} {where}".strip()
            return ""
    return ""


def fetch_runner_credentials(slug: str, *, base_url: str, token: str,
                             transport: Optional[canopy_web.Transport] = None,
                             minimal: bool = False, purpose: str = "",
                             in_turn: bool = False) -> RunnerCredentials:
    """`/credentials/resolve` with the runner's token. Unreachable is not unregistered: it
    returns an `error` the report states, so a human retries instead of registering.

    `minimal`: the credentials-only pass — ask only for REFRESH_VALUES. canopy-web hands back
    those that are stored and nothing for the rest; whether the agent "declares" a name is
    no part of it (canopy-web gates a read on what is stored, not on a second list).

    `purpose`: what the read says it is (X-Canopy-Read-Purpose). Default the box's own
    refresh; a person's verification run says `check: …` (see `verification_purpose`),
    which canopy-web still alerts on, labelled, rather than staying quiet."""
    # Where the agent's code lives — canopy-web's record (`/runtime`), never a convention: an
    # agent in another org or under another name would otherwise clone the wrong repo.
    try:
        rt = canopy_web.call("GET", f"/api/agents/{slug}/runtime", base_url=base_url,
                             token=token, transport=transport) or {}
        repo_url = str(rt.get("repo_url") or "").strip()
    except Exception:  # noqa: BLE001 — the report says "no repo" if it matters
        rt, repo_url = {}, ""
    refs = list(REFRESH_VALUES) if minimal else None
    try:
        from orchestrator import cred_resolve
        # A box staging an agent outside any turn (bootstrap, the runner-update timer)
        # says so, or canopy-web emails the owner "read outside a turn" for routine
        # maintenance every hour.
        # A claim resolving the env FOR a turn (`in_turn`, the turn id rides
        # X-Canopy-Turn-Id) is the read the alert is about — it carries no refresh label.
        body = cred_resolve.resolve(slug, base_url=base_url, token=token,
                                    transport=transport, refs=refs, fallback=not minimal,
                                    purpose=purpose or ("" if in_turn else
                                                        cred_resolve.RUNNER_REFRESH)) or {}
    except Exception as e:  # noqa: BLE001
        return RunnerCredentials(error=f"could not reach canopy-web for {slug}'s credentials: "
                                       f"{_first_line(str(e), 200)}")
    values = body.get("values") if isinstance(body.get("values"), dict) else {}
    extras = {k: body[k] for k in RESOLVE_EXTRAS if body.get(k) not in (None, "", [], {})}
    definition = body.get("definition") or rt.get("definition") or {}
    return RunnerCredentials(
        values=values, extras=extras,
        repo_url=repo_url, definition=definition if isinstance(definition, dict) else {},
        github_token=str(body.get("github_token") or ""), mailbox=str(body.get("mailbox") or ""),
        mailbox_backend=str(body.get("mailbox_backend") or ""),
        google_account=str(body.get("google_account") or "").strip(),
        web_gog_token=((body.get("values") or {}).get("gog-token")) or None)


#: Where a runner hands `canopy agent prepare --runner` the GitHub token of the turn it
#: prepares the agent in (canopy-web's runner/ec2/cloud_runner.py::prepare_agent).
TURN_GITHUB_TOKEN_ENV = "CANOPY_TURN_GITHUB_TOKEN"


@dataclass
class RunnerReport(AgentReport):
    """AgentReport plus the readiness facts canopy-web stores (AgentBootstrapReport).
    Tri-state where the box may not have checked: None means "did not say", never False."""
    client_creds_ok: bool = False
    mailbox_ok: bool = False
    gog_client: str = ""
    turn_client: str = ""
    turn_ready: Optional[bool] = None
    env_ok: Optional[bool] = None

    def detail(self) -> str:
        return "; ".join(n for n in self.notes if not n.startswith("ok: "))[:2000]

    def payload(self, runner_name: str) -> dict:
        return {"runner_name": runner_name, "client_creds_ok": self.client_creds_ok,
                "mailbox_ok": self.mailbox_ok, "gog_client": self.gog_client,
                "turn_client": self.turn_client, "turn_ready": self.turn_ready,
                "env_ok": self.env_ok, "detail": self.detail()}


def _remove_tree(path: Path) -> None:
    import shutil
    shutil.rmtree(path, ignore_errors=True)


def turn_readiness(repo: Path, tok, mailbox_ok: bool) -> tuple[str, Optional[bool]]:
    """(the client turns will present, can they read the mailbox). Turns ask for what
    config/agent.json declares; either FLEET client serves a fleet declaration (one app,
    two sign-in routes — reconcile_client), so then they present the live token's. None
    when nothing was checked: never report "broken" for "did not look"."""
    from orchestrator.agent_email import AgentEmailError, is_fleet_client, resolve_email_identity

    try:
        declared = resolve_email_identity(Path(repo)).client
    except AgentEmailError:
        return "", None
    if tok is None or not tok.client:
        return declared, None
    if tok.client == declared or (is_fleet_client(declared) and is_fleet_client(tok.client)):
        return tok.client, bool(mailbox_ok)
    return declared, False


def _setup_failure(stdout: str, stderr: str, limit: int = 300) -> str:
    """The line that says WHY an installer failed — not its first line, which is an INFO
    banner (ACE's setup opens with `INFO plugin_root=…`, and that is all the report said
    on every failed pass). The first FAIL / ERROR line, plus the next line when it ends
    in a colon (the cause follows it); else the last non-empty line."""
    lines = [ln.rstrip() for ln in f"{stdout or ''}\n{stderr or ''}".splitlines() if ln.strip()]
    for i, ln in enumerate(lines):
        if ln.lstrip().startswith(("FAIL", "ERROR", "Error:", "error:", "fatal:")):
            out = ln.strip()
            if out.endswith(":") and i + 1 < len(lines):
                out = f"{out} {lines[i + 1].strip()}"
            return out[:limit]
    return (lines[-1].strip() if lines else "(no output)")[:limit]


class RunnerPreparer(Bootstrapper):
    """The runner mode. Same steps as a person's bootstrap; different keys, plus what only a
    machine that RUNS turns needs (the clone, directory plugins, the provisioner, a report)."""

    def __init__(self, *, base_url: str, token: str, agent_root: Path,
                 plugin_deps_root: Optional[Path] = None,
                 transport: Optional[canopy_web.Transport] = None,
                 creds_for: Optional[Callable[[str], RunnerCredentials]] = None,
                 runner_name: str = "", purpose: str = "",
                 no_secret_files: Optional[bool] = None, in_turn: bool = False,
                 materialize: Optional[Callable[[str, Path], dict]] = None, **kw):
        self.base_url, self.token, self.transport = base_url, token, transport
        #: (slug, dest) -> the materialize JSON dict; raises. A STORED agent's step 1.
        self._materialize = materialize or self._materialize_live
        #: Secrets off disk (module doc): resolve and check, write no value to a file.
        self.no_secret_files = secrets_off_disk() if no_secret_files is None else no_secret_files
        self.agent_root = Path(agent_root)
        # The agent's GitHub token for THIS turn, when a runner prepares an agent inside
        # one (canopy-web does not return it from credentials/resolve: it reaches a box
        # only per turn). Taken out of the environment so no setup child inherits it;
        # only `_git` uses it.
        self._turn_github_token = os.environ.pop(TURN_GITHUB_TOKEN_ENV, "").strip()
        self.plugin_deps_root = Path(plugin_deps_root or
                                     Path.home() / ".claude" / "plugins" / "agent-deps")
        self.runner_name = runner_name or os.uname().nodename
        self._minimal = False   # set by prepare(credentials_only=True)
        self._creds_for = creds_for or (lambda s: fetch_runner_credentials(
            s, base_url=base_url, token=token, transport=transport, minimal=self._minimal,
            purpose=purpose, in_turn=in_turn))
        self._creds: dict[str, RunnerCredentials] = {}
        self._values: dict[str, dict] = {}   # off-disk: this pass's resolved env, in memory
        self._gog_env: dict = {}              # this agent's gog home + password, if any
        self._slug = ""
        super().__init__(web_token=self._web_token, **kw)

    # ── credentials ──────────────────────────────────────────────────────────
    def creds(self, slug: str) -> RunnerCredentials:
        if slug not in self._creds:
            self._creds[slug] = self._creds_for(slug)
        return self._creds[slug]

    def _web_token(self, slug: str) -> tuple[Optional[str], str]:
        c = self.creds(slug)
        return c.web_gog_token, c.error

    def client_from_vault(self, slug: str, client: str):
        """From this box's own resolve: a workspace vault layered under the agent's values."""
        item = SHARED_CLIENT_ITEMS.get(client)
        value = (self.creds(slug).values or {}).get(item) if item else None
        return str(value) if value else None

    def client_vault_why(self, slug: str, client: str) -> str:
        """Why this box's resolve holds no `client`: its fetch error (e.g. "<box> does not
        run <agent>"), else the vaults it could not open, from the resolve's diagnostics."""
        c = self.creds(slug)
        if c.error:
            return f"canopy-web refused this box's read: {' '.join(c.error.split())[:300]}"
        return client_missing_why(c.extras or {}, SHARED_CLIENT_ITEMS.get(client, client))

    def expected_mailbox(self, slug: str, repo: Path) -> str:
        """The Google account THIS instance's token must be for — canopy-web's
        `google_account` when it records one (an SES-primary agent keeps Drive/Docs under
        a separate Google account), else its mailbox (`Agent.email`). Never the repo's or
        the slug's: instances share a repo, so either would point two at one inbox."""
        c = self.creds(slug)
        return (c.google_account or c.mailbox).lower()

    # ── runner-only steps ────────────────────────────────────────────────────
    def _git(self, args: list[str], github_token: str, timeout: int = 300):
        env = {**os.environ, "GH_TOKEN": github_token or self._turn_github_token}
        return self.run(["git", "-c", "credential.https://github.com.helper=",
                         "-c", f"credential.https://github.com.helper={GIT_HELPER}", *args],
                        capture_output=True, text=True, timeout=timeout, env=env)

    def clone_or_pull(self, url: str, dest: Path, github_token: str) -> str:
        """'' on success, else git's own error line."""
        try:
            if (dest / ".git").is_dir():
                r = self._git(["-C", str(dest), "pull", "--ff-only"], github_token)
                self._deepen(dest, github_token)
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                # `--`: a url or dest that starts with `-` is an argument, never an option.
                # The whole history: an agent compares with older versions of its repo, and a
                # session's own login may not reach the repo to fetch them later.
                r = self._git(["clone", "--", url, str(dest)], github_token)
        except (OSError, subprocess.TimeoutExpired) as e:
            return str(e)
        return "" if r.returncode == 0 else git_error(r.stderr or r.stdout, 300)

    def _deepen(self, dest: Path, github_token: str) -> None:
        """Fetch the rest of the history of a clone that was made without it, once. Best-effort:
        a clone that stays cut off works as before, and the next prepare tries again."""
        if not (dest / ".git" / "shallow").is_file():
            return
        try:
            self._git(["-C", str(dest), "fetch", "--unshallow"], github_token)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def _materialize_live(self, slug: str, dest: Path) -> dict:
        from orchestrator.agent_materialize import materialize
        git_url = str((self.creds(slug).definition or {}).get("git_url") or "")
        return materialize(slug, dest, runner=True, base_url=self.base_url,
                           token=self.token or None, git_url=git_url)

    def is_stored(self, slug: str, dest: Path, repo_url: str = "") -> bool:
        """A STORED agent: canopy-web says so, or (no repo recorded) its dir is one already."""
        if repo_url:
            return False
        c = self.creds(slug)
        if str((c.definition or {}).get("source") or "") == "stored":
            return True
        if c.repo_url:
            return False
        from orchestrator.agent_materialize import is_stored_clone
        return is_stored_clone(dest)

    def step_materialize(self, slug: str, dest: Path, rep: RunnerReport) -> Optional[Path]:
        """Step 1 for a stored agent: its live revision materialized into the clone dest
        (`canopy agent materialize --runner`), in place of a clone or pull."""
        if self.dry_run:
            rep.notes.append(f"repo: would materialize {slug}'s live definition into {dest}")
            return dest if (dest / ".git").is_dir() else None
        try:
            out = self._materialize(slug, dest) or {}
        except Exception as e:  # noqa: BLE001 — MaterializeError, git, the network
            if (dest / ".git").is_dir():
                rep.notes.append(f"repo not updated: {_first_line(str(e), 300)} — provisioning "
                                 "the materialized dir as it is")
                return dest
            rep.fail(f"repo: could not materialize {slug}'s definition: {_first_line(str(e), 300)}")
            return None
        rep.notes.append(f"ok: repo: {slug} definition revision {out.get('revision')} "
                         f"({str(out.get('commit') or '')[:8]}"
                         f"{', changed' if out.get('changed') else ', unchanged'})")
        return dest

    def step_repo(self, slug: str, repo_url: str, rep: RunnerReport) -> Optional[Path]:
        dest = self.agent_root / slug
        if self.is_stored(slug, dest, repo_url):
            return self.step_materialize(slug, dest, rep)
        url = repo_url or self.creds(slug).repo_url
        if not url:
            if (dest / ".git").is_dir():
                rep.notes.append("repo not updated: canopy-web records no repository for "
                                 f"{slug} — provisioning the clone as it is")
                return dest
            rep.fail(f"repo: canopy-web records no repository for {slug} — set it on the "
                     "agent's settings")
            return None
        if self.dry_run:
            rep.notes.append(f"repo: would {'pull' if (dest / '.git').is_dir() else 'clone'} {url}")
            return dest if (dest / ".git").is_dir() else None
        # canopy-web's record is data, not a git argument: only a GitHub repo, as https.
        # (`ext::`, `file://`, `--upload-pack=…` and the like are refused here.)
        safe = normalize_repo_url(url)
        if not safe:
            rep.fail(f"repo: canopy-web's repository for {slug} is not a GitHub repo "
                     f"({url[:120]!r}) — set it on the agent's settings")
            return None
        if (dest / ".git").is_dir():
            from orchestrator.agent_materialize import is_stored_clone, repoint_to_repo
            if is_stored_clone(dest):
                # Was stored, now a repo agent (exported to GitHub): the dir's origin moves
                # to the repo, whose main carries the same history, so the pull is a
                # fast-forward. Untracked files (.env, node_modules) stay.
                try:
                    repoint_to_repo(dest, safe)
                    rep.notes.append(f"repo: {slug} moved from canopy-web to {safe}")
                except Exception as e:  # noqa: BLE001
                    rep.notes.append(f"repo: could not repoint {dest} at {safe}: "
                                     f"{_first_line(str(e), 200)}")
        err = self.clone_or_pull(safe + ".git", dest, self.creds(slug).github_token)
        if err and (dest / ".git").is_dir():
            # A clone that could not be UPDATED is still a clone — provision it as it is,
            # the way a turn runs in a clone whose pull failed.
            rep.notes.append(f"repo not updated: {err} — its owner may have lent no GitHub "
                             "token that can read it (Settings → External accounts → GitHub)")
        elif err:
            rep.fail(f"repo: clone of {url} failed: {err}")
            return None
        return dest

    def _claude(self, args: list[str], timeout: int = 600) -> str:
        try:
            r = self.run(["claude", "plugin", *args], capture_output=True, text=True,
                         timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as e:
            return f"claude plugin {' '.join(args)}: {e}"
        return "" if r.returncode == 0 else f"claude plugin {' '.join(args)}: " + failure_line(
            r.stderr or r.stdout)

    def _listed(self, args: list[str]) -> str:
        try:
            r = self.run(["claude", "plugin", *args], capture_output=True, text=True, timeout=120)
            return r.stdout or ""
        except (OSError, subprocess.TimeoutExpired):
            return ""

    def install_dir_plugin(self, name: str, marketplace_name: str, path: Path) -> str:
        """A plugin whose marketplace IS a clone on this box. Installing copies it into the
        plugin cache, which is what turns load, so an installed one is refreshed from the
        clone's HEAD (`refresh_dir_plugin`): pulling the clone alone changes nothing a turn runs.

        A box may already have the marketplace from ANOTHER clone of the same repo: an agent
        that is itself installed here and is also a plugin a second agent requires. There is
        one install per box, so that one is kept current from where it came from."""
        markets = self._listed(["marketplace", "list"]).split()
        if marketplace_name not in markets:
            err = self._claude(["marketplace", "add", str(path)])
            if err:
                return err
        if f"{name}@{marketplace_name}" in self._listed(["list"]):
            if remote_plugin_source(path, name):
                return self._claude(["update", f"{name}@{marketplace_name}"])
            other, is_dir = self.other_clone(marketplace_name, path)
            if other is None:
                return self.refresh_dir_plugin(name, path)
            if is_dir:
                # Bring it to where `path` just got to; a pull that fails leaves a working,
                # maybe older, copy, as a failed pull of the agent's own clone does.
                if {self.agent_root, self.plugin_deps_root} & set(other.parents):
                    self.clone_or_pull("", other, self.creds(self._slug).github_token)
                return self.refresh_dir_plugin(name, other)
            return (self._claude(["marketplace", "update", marketplace_name])
                    or self._claude(["update", f"{name}@{marketplace_name}"]))
        return self._claude(["install", f"{name}@{marketplace_name}"])

    def other_clone(self, marketplace_name: str, path: Path) -> "tuple[Optional[Path], bool]":
        """Where `marketplace_name` is registered from, when that is a clone other than `path`
        of the SAME repo, and whether it is a directory this box keeps (else Claude Code's own
        clone). (None, False) otherwise — including a different repo under the same name, whose
        refresh from `path` then fails and says so."""
        try:
            known = json.loads((self.home / ".claude" / "plugins" / "known_marketplaces.json")
                               .read_text(encoding="utf-8"))
            entry = known[marketplace_name]
            where = Path(entry["installLocation"])
            kind = str((entry.get("source") or {}).get("source") or "")
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None, False
        if os.path.realpath(where) == os.path.realpath(path) or not (where / ".git").exists():
            return None, False
        mine, theirs = self._origin(path), self._origin(where)
        return (where, kind == "directory") if mine and mine == theirs else (None, False)

    def _origin(self, clone: Path) -> str:
        """`clone`'s origin as `host/owner/repo`, or ""."""
        try:
            r = self.run(["git", "-C", str(clone), "remote", "get-url", "origin"],
                         capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            return ""
        m = re.match(r"(?:\w+://)?(?:[^@/]+@)?([^/:]+)(?::\d+)?[/:](.+?)(?:\.git)?/?$",
                     (r.stdout or "").strip()) if r.returncode == 0 else None
        return f"{m[1]}/{m[2]}".lower() if m else ""

    def refresh_dir_plugin(self, name: str, path: Path) -> str:
        """Copy the clone's HEAD into the plugin cache when it is not what is installed, with
        the canopy plugin's fleet updater (`--refresh`), so there is one copy path. A box
        without that updater has nothing to refresh with and is left as it is."""
        updater = canopy_fleet_updater(self.home)
        if updater is None:
            return ""
        try:
            r = self.run(["python3", str(updater), "--refresh", name, "--clone", str(path)],
                         capture_output=True, text=True, timeout=600)
        except (OSError, subprocess.TimeoutExpired) as e:
            return f"refresh {name}: {e}"
        return "" if r.returncode == 0 else f"refresh {name}: " + failure_line(
            "\n".join(t for t in (r.stdout, r.stderr) if t))

    def node_deps(self, path: Path) -> str:
        """`npm ci` (or install) when there are no node_modules, or the lockfile is newer than
        the one npm last installed from — a dependency added upstream otherwise never
        arrives and the MCP server dies at import."""
        if not (path / "package.json").is_file():
            return ""
        nm, lock = path / "node_modules", path / "package-lock.json"
        hidden = nm / ".package-lock.json"
        if nm.is_dir() and not (lock.is_file() and hidden.is_file()
                                and lock.stat().st_mtime > hidden.stat().st_mtime):
            return ""
        verb = "ci" if lock.is_file() else "install"
        try:
            r = self.run(["npm", verb, "--silent"], cwd=str(path), capture_output=True,
                         text=True, timeout=600)
        except (OSError, subprocess.TimeoutExpired) as e:
            return f"npm {verb} in {path}: {e}"
        return "" if r.returncode == 0 else f"npm {verb} in {path}: " + _first_line(r.stderr)

    def stage_plugin_secrets(self, slug: str, name: str, path: Path, rep: RunnerReport) -> None:
        """A dependency plugin's declared key FILES (config/secrets.yaml, required, inside
        the plugin), each written from the agent's Canopy vault credential of that name."""
        spec = path / "config" / "secrets.yaml"
        if not spec.is_file():
            return
        try:
            import yaml
            data = yaml.safe_load(spec.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 — a dependency's secrets list never sinks the agent
            return
        c = self.creds(slug)
        for entry in (data or {}).get("secrets") or [] if isinstance(data, dict) else []:
            if not isinstance(entry, dict) or entry.get("optional") is True:
                continue
            sname = str(entry.get("name") or "")
            target, mode = str(entry.get("target") or ""), str(entry.get("mode") or "0600")
            if not (sname and target.startswith("{repo}/")):
                continue
            rel = target[len("{repo}/"):]
            if not rel or rel.startswith("/") or ".." in rel.split("/"):
                continue
            dest = path / rel
            if dest.is_file() and dest.stat().st_size:
                continue
            value = (c.values or {}).get(sname)
            if value:
                if not self.dry_run:
                    _write_private(dest, str(value))
                    os.chmod(dest, int(mode, 8))
            else:
                rep.notes.append(f"{name}: secret '{sname}' is not in the agent's Canopy vault "
                                 f"— add a credential named '{sname}' on /agents/{slug}")

    def step_runner_plugins(self, slug: str, repo: Path, rep: RunnerReport) -> None:
        installed = 0
        problems: list[str] = []
        manifest = repo / ".claude-plugin" / "marketplace.json"
        if not manifest.is_file() and not self.dry_run:
            if err := add_marketplace_manifest(repo):
                problems.append(f"{slug}: {err}")
        if self.dry_run:
            rep.notes.append(f"plugins: would install {slug} from {repo}")
        elif manifest.is_file():
            try:
                mname = json.loads(manifest.read_text(encoding="utf-8")).get("name") or slug
            except (OSError, ValueError):
                mname = slug
            if err := self.install_dir_plugin(slug, mname, repo):
                problems.append(err)
            else:
                installed += 1
        specs, bad = declared_required_plugins(repo)
        problems += [f"required_plugins entry with no name: {b!r}" for b in bad]
        for s in specs:
            if not s.marketplace:
                problems.append(f"{s.name}: declares no marketplace (owner/repo)")
                continue
            pdir = self.plugin_deps_root / s.name
            if self.dry_run:
                rep.notes.append(f"plugins: would clone/pull {s.marketplace} and install "
                                 f"{s.name}@{s.marketplace_name}")
                continue
            # Pulled EVERY pass, installed or not — a plugin installed once was never updated
            # again, and never got its node deps.
            err = self.clone_or_pull(f"https://github.com/{s.marketplace}.git", pdir,
                                     self.creds(slug).github_token)
            if err and not (pdir / ".git").is_dir():
                problems.append(f"{s.name}: clone of {s.marketplace} failed: {err}")
                continue
            if err := self.node_deps(pdir):
                problems.append(err)
            self.stage_plugin_secrets(slug, s.name, pdir, rep)
            if err := self.install_dir_plugin(s.name, s.marketplace_name, pdir):
                problems.append(err)
            else:
                installed += 1
                if s.note:
                    rep.notes.append(f"plugins: follow-up for {s.name}: {s.note}")
        for p in problems:
            rep.fail(f"plugins: {p}")
        rep.plugins = f"{installed} ok" + (" FAIL" if problems else "")

    def step_provisioner(self, slug: str, repo: Path, rep: RunnerReport) -> None:
        """The agent's own installer. Then mirror its
        data-dir key file to the plugin root, where a directory-source plugin's MCP server
        looks for it (otherwise every Drive call fails "unregistered callers")."""
        if err := self.node_deps(repo):
            rep.notes.append(f"provisioner: {err}")
        setup = repo / "bin" / f"{slug}-setup"
        if not setup.is_file() or self.dry_run:
            return
        data_dir = self.home / ".claude" / "plugins" / "data" / f"{slug}-{slug}"
        data_dir.mkdir(parents=True, exist_ok=True)
        base = {**os.environ, "CLAUDE_PLUGIN_DATA": str(data_dir), "AGENT_SLUG": slug}
        # What this pass already resolved, handed over so the installer need not resolve
        # it again: the .env the env step just filled. An agent's setup re-resolving it goes
        # through `canopy agent env`, which needs a PERSON's canopy-web token — a runner has
        # none, so the setup would die there on every pass.
        transient = None
        if self.no_secret_files:
            # Off disk: the values this pass resolved in memory, through a 0600 file under
            # the runner's tmpfs root that is gone as soon as the installer exits.
            if rep.env_ok and self._values.get(slug):
                transient = self._transient_env(slug, self._values[slug])
                base["AGENT_ENV_FILE"] = base["CANOPY_AGENT_ENV_FILE"] = str(transient)
        else:
            env_file = self.home / f".{slug}" / ".env"
            if rep.env_ok and env_file.is_file():
                base["AGENT_ENV_FILE"] = str(env_file)
        try:
            r = self.run(["bash", str(setup), "--skip-doctor"], capture_output=True, text=True,
                         timeout=900, env=base, cwd=str(repo))
            if r.returncode != 0:
                rep.notes.append(f"provisioner: bin/{slug}-setup failed: "
                                 f"{_setup_failure(r.stdout, r.stderr)}")
        except (OSError, subprocess.TimeoutExpired) as e:
            rep.notes.append(f"provisioner: bin/{slug}-setup: {e}")
        finally:
            if transient is not None:
                _remove_tree(transient.parent)
        if self.no_secret_files:
            return   # no `.gws-sa-key.json` / `.env` copy into the clone
        for name, dest in (("gws-sa-key.json", repo / ".gws-sa-key.json"),
                           (".env", repo / ".env")):
            src = data_dir / name
            if src.is_file() and (name != ".env" or not dest.exists()):
                _write_private(dest, src.read_text(encoding="utf-8"))

    def _transient_env(self, slug: str, values: dict) -> Path:
        """A 0700 dir + 0600 env file under the runner's tmpfs root (else the system temp
        dir) holding ``values``; the caller removes the directory."""
        import tempfile

        from orchestrator.cred_cli import _env_line, _for_a_session, env_values, mkdirs_private
        root = (os.environ.get(TURN_ENV_ROOT_VAR) or "").strip() or None
        if root:
            mkdirs_private(Path(root))
        d = Path(tempfile.mkdtemp(prefix=f"prepare-{slug}-", dir=root))
        os.chmod(d, 0o700)
        usable, _ = env_values(_for_a_session(values))
        f = d / "env"
        _write_private(f, "".join(f"{_env_line(k, v)}\n" for k, v in usable.items()))
        os.chmod(f, 0o600)
        return f

    def report(self, slug: str, rep: RunnerReport) -> None:
        """Tell canopy-web what this box could actually do. Best-effort: a box that cannot
        reach the control plane still finishes; a missing report reads as "not said"."""
        if self.dry_run:
            return
        try:
            canopy_web.call("POST", f"/api/agents/{slug}/bootstrap-report",
                            rep.payload(self.runner_name), base_url=self.base_url,
                            token=self.token, transport=self.transport)
        except Exception as e:  # noqa: BLE001
            rep.notes.append(f"report: could not reach canopy-web ({_first_line(str(e))})")

    # ── per-agent gog home (runner isolation units §6) ───────────────────────
    def _gog(self, argv: list[str], **kw):
        """gog with THIS agent's own home and keyring password when the box names a unit
        gog secret (`orchestrator.gog_home`); else exactly the person's/box's gog."""
        if self._gog_env:
            kw["env"] = {**{k: v for k, v in os.environ.items() if k not in self._gog_env},
                         **self._gog_env}
            return self.run(argv, **kw)
        return super()._gog(argv, **kw)

    # ── orchestration ────────────────────────────────────────────────────────
    def prepare(self, slug: str, *, repo_url: str = "", credentials_only: bool = False,
                env_only: bool = False, report: bool = True) -> RunnerReport:
        """`_prepare` for one agent, inside that agent's own gog home and keyring when the
        box names a unit gog secret (`$CANOPY_GOG_SECRET_FILE`). The pair is set on this
        process for the call (the mailbox check's gog inherits it) and restored after."""
        from orchestrator.agent_email import _default_gog_config_dir
        from orchestrator.gog_home import GogHomeError, agent_gog_env

        try:
            own = agent_gog_env(slug, strict=True)
        except GogHomeError as e:
            rep = RunnerReport(slug=slug)
            rep.fail(f"gog: {e}")
            if report:
                self.report(slug, rep)
            return rep
        if not own:
            return self._prepare(slug, repo_url=repo_url, credentials_only=credentials_only,
                                 env_only=env_only, report=report)
        saved = {k: os.environ.get(k) for k in own}
        saved_dir, saved_accounts = self.gog_dir, (self._accounts, self._accounts_read)
        Path(own["GOG_HOME"]).mkdir(parents=True, exist_ok=True, mode=0o700)
        os.environ.update(own)
        self._gog_env = own
        self.gog_dir = Path(_default_gog_config_dir())
        self.gog_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._accounts, self._accounts_read = None, False   # another keyring: re-list
        try:
            return self._prepare(slug, repo_url=repo_url, credentials_only=credentials_only,
                                 env_only=env_only, report=report)
        finally:
            self._gog_env = {}
            self.gog_dir = saved_dir
            self._accounts, self._accounts_read = saved_accounts
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def _prepare(self, slug: str, *, repo_url: str = "", credentials_only: bool = False,
                 env_only: bool = False, report: bool = True) -> RunnerReport:
        self._slug = slug
        # The credentials-only pass stages the gog token and reports readiness, nothing
        # else, so it asks canopy-web for only what that uses (REFRESH_VALUES).
        self._minimal = credentials_only and not env_only
        rep = RunnerReport(slug=slug)
        c = self.creds(slug)
        if c.error:
            rep.fail(c.error)
        repo = self.agent_root / slug
        if env_only:
            self._env_sync(slug, repo, rep)
            return rep
        if not credentials_only:
            repo = self.step_repo(slug, repo_url, rep)
            if repo is None:
                if report:
                    self.report(slug, rep)
                return rep
            self._env(slug, repo, rep)
            for step in (lambda: self.step_runner_plugins(slug, repo, rep),
                         lambda: self.step_provisioner(slug, repo, rep)):
                try:
                    step()
                except Exception as e:  # noqa: BLE001 — one step must not sink the agent
                    rep.fail(f"unexpected error: {_first_line(str(e))}")
        if c.mailbox and c.mailbox_backend == "ses":
            self._hosted_mailbox(slug, repo, c, rep)
        elif c.mailbox:
            tok = None
            try:
                tok = self.step_token(slug, repo, rep)
            except Exception as e:  # noqa: BLE001
                rep.fail(f"token: unexpected error: {_first_line(str(e))}")
            if tok is not None:
                rep.gog_client = tok.client
                rep.client_creds_ok = bool(gog_client_credentials(str(self.gog_dir), tok.client))
            try:
                self.step_verify(repo, tok, rep)
            except Exception as e:  # noqa: BLE001
                rep.fail(f"verify: unexpected error: {_first_line(str(e))}")
            rep.mailbox_ok = rep.gmail.startswith("LIVE")
            rep.turn_client, rep.turn_ready = turn_readiness(repo, tok, rep.mailbox_ok)
        else:
            rep.notes.append(f"canopy-web records no mailbox for {slug} — Gmail not set up")
        if report:
            self.report(slug, rep)
        return rep

    def _hosted_mailbox(self, slug: str, repo: Path, c: RunnerCredentials, rep: RunnerReport) -> None:
        """A canopy-hosted address: mail in is the agent's turn and `canopy email` sends
        through canopy-web, so there is no Gmail token to check and nothing is broken
        without one. A Google sign-in (Drive, Docs) is optional: staged when one exists,
        never a failure when not. It is for the agent's Google account — canopy-web's
        `google_account` (e.g. <slug>@dimagi-ai.com), else the same address."""
        rep.gmail = "canopy-hosted"
        rep.turn = "OK (canopy-hosted)"
        rep.mailbox_ok = True
        rep.turn_ready = True
        rep.notes.append(f"ok: {c.mailbox} is canopy-hosted email — no Gmail sign-in needed")
        if not c.web_gog_token:
            return
        side = RunnerReport(slug=slug)
        try:
            tok = self.step_token(slug, repo, side)
        except Exception as e:  # noqa: BLE001 — optional: must never sink a hosted agent
            tok, side.ok = None, False
            side.notes.append(_first_line(str(e)))
        if tok is not None and side.ok:
            rep.token, rep.gog_client = side.token, tok.client
            rep.client_creds_ok = bool(gog_client_credentials(str(self.gog_dir), tok.client))
            rep.notes.append("ok: Google sign-in staged (Drive/Docs)")
        else:
            rep.notes.append("google sign-in (optional, for Drive/Docs) not staged: "
                             + "; ".join(n for n in side.notes if not n.startswith("ok: "))[:200])

    # ── secrets off disk: resolve + check in memory ─────────────────────────────
    def env_values(self, slug: str, repo: Path) -> tuple[dict, str]:
        """({NAME: value}, which backend) for the agent's env, resolved IN MEMORY from
        canopy-web's values. Raises RuntimeError with the reason (never a value)."""
        from orchestrator.cred_cli import env_values, not_handed

        c = self.creds(slug)
        if c.error:
            raise RuntimeError(c.error)
        if stuck := not_handed(c.values):
            c.extras["not_handed"] = stuck   # the runner names them to the turn and in its health
        usable, _ = env_values(c.values)
        return usable, "canopy-web"

    def _env_in_memory(self, slug: str, repo: Path, rep: RunnerReport) -> None:
        """Step 2 with secrets off disk: resolve and check, keep the values in this process
        only (for the provisioner's transient file), write nothing."""
        if self.dry_run:
            rep.env, rep.env_ok = "would resolve (in memory)", None
            return
        try:
            values, how = self.env_values(slug, repo)
        except RuntimeError as e:
            rep.env, rep.env_ok = "FAIL", False
            rep.fail(f"env: {e}")
            return
        self._values[slug] = values
        self._note_not_handed(self.creds(slug).values, rep)
        rep.env, rep.env_ok = f"OK ({len(values)} vars from {how}, not written)", True

    def _env_sync(self, slug: str, repo: Path, rep: RunnerReport) -> None:
        """The claim-time refresh: ~/.<slug>/.env from the values canopy-web resolved for
        this runner, or in memory when secrets stay off disk."""
        if self.no_secret_files:
            self._env_in_memory(slug, repo, rep)
            return
        c = self.creds(slug)
        if c.error:
            rep.env, rep.env_ok = "skipped", None
            return
        self._env_from_web(slug, c, rep)

    def _env_from_web(self, slug: str, c: RunnerCredentials, rep: RunnerReport) -> None:
        """~/.<slug>/.env from the values canopy-web resolved for this runner — the same
        file `canopy cred env` writes."""
        from orchestrator.cred_cli import write_env_from_values

        if self.dry_run:
            rep.env, rep.env_ok = "would write from canopy-web", None
            return
        try:
            n, _ = write_env_from_values(slug, self.home / f".{slug}" / ".env", c.values)
        except OSError as e:
            rep.env, rep.env_ok = "FAIL", False
            rep.fail(f"env: could not write from canopy-web: {e}")
            return
        self._note_not_handed(c.values, rep)
        rep.env, rep.env_ok = f"OK ({n} vars from canopy-web)", True

    @staticmethod
    def _note_not_handed(values: dict, rep: RunnerReport) -> None:
        """Name, in the readiness report, each value no turn can be handed (never the value)."""
        from orchestrator.cred_cli import not_handed

        rep.notes += [f"env: turns do not get {s['name']}: {s['why']}" for s in not_handed(values)]

    def _env(self, slug: str, repo: Path, rep: RunnerReport) -> None:
        if self.no_secret_files:
            self._env_in_memory(slug, repo, rep)
            return
        c = self.creds(slug)
        if c.error:
            rep.env, rep.env_ok = "skipped", None
            return
        self._env_from_web(slug, c, rep)
