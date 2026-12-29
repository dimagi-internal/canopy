"""Per-AGENT health checks — `canopy agent doctor`.

`canopy doctor` diagnoses the canopy plugin install; THIS module diagnoses one
agent repo's operational readiness: identity config, gating rails, the materialized
env, gog email auth, and canopy-web registration + board reachability.
Composes the point-checks that already exist (`resolve_identity`,
`agent_email.preflight`,
`AgentClient.pending_actions`) into one command, so "the agent was set up on
some machine once" stops diverging from "this machine can run the agent".

Born from hal: hal's gog client existed somewhere, but this
machine had no credentials file and no
canopy-web registration — and nothing in the framework would have said so
short of an actual failed turn. `canopy create-agent` documents these steps
for NEW agents; this doctor verifies them for any agent, any machine, any day.

A check that cries wolf is worse than no check: three of the five agents reported FAIL on a
healthy machine, and every one was a false positive — gating counted only the
local `deny` array while the rails actually in force come from the fleet baseline mounted via
`channels`; hook wiring recognized only `.claude/settings.json` and not the plugin-style
`hooks/hooks.json` that ace uses; and auth-services demanded the fleet-wide LOGIN_SERVICES of
every agent, failing hal/ace over a scope they never call while missing that echo needs one
the constant omits. Each check must therefore model what actually runs at call time, and each
requirement must be the AGENT's, not the fleet's. This matters doubly because auto-heal is
built on top: healing a false positive damages a working agent.

Same shape as doctor.py: small read-only checks returning CheckResult,
injectable dependencies for tests, `run_agent_doctor` composes them. Unlike
the plugin doctor, two checks are intentionally LIVE (gog token liveness,
canopy-web reachability) — an agent doctor that can't see dead auth would
miss the exact failures it exists to catch.

Two rules decide what a finding means:
- It checks only for what the agent HAS, as canopy-web records it (`agent_facts`): no
  mailbox, canopy-hosted mail or no GitHub repo is how some agents are made, not a fault.
- A finding stops the agent (`CheckResult.blocks`) only when its code is not here or its
  safety rules are not in force. Everything else is a problem for `fixed_by` to put right
  while the agent keeps working, so the doctor's verdict (`verdict`) has three values.
"""
from __future__ import annotations

import json
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from copy import copy
from pathlib import Path

from orchestrator import agent_facts
from orchestrator.agent_definition import secret_kinds
from orchestrator.agent_facts import AgentFacts
from orchestrator.doctor import CheckResult
from orchestrator.agent_email import (
    GOG_CONFIG_DIR,
    EmailIdentity,
    clients_for_account,
    hosted_only,
    preflight,
    reconcile_client,
    DEFAULT_CLIENT,
    button_remedy,
    is_fleet_client,
    login_command,
)
from orchestrator.agent_client import AgentClient, CanopyError
from orchestrator.agent_web import AgentWebError, resolve_identity
from orchestrator.dependency_health import (
    check_dependency_upgrades,
    check_gog_keychain_trust,
)


_PLACEHOLDER_DOMAINS = {"example.com", "example.org", "example.net"}

# The gog services EVERY agent's mailbox needs. Deliberately NOT `LOGIN_SERVICES` — that
# constant is the generous default for an interactive `gog login`, not a per-agent
# REQUIREMENT. Demanding it of everyone reported hal/ace as broken over `appscript`, which
# neither uses, while missing that echo genuinely needs `slides` (not in the constant at all).
# Agents extend this by declaring `gog_services` in config/agent.json.
CORE_SERVICES = ("gmail", "drive", "docs", "sheets", "forms")
CORE_SOURCE = "fleet core"


def _canopy_plugin_dir() -> str:
    """The installed canopy plugin dir (CANOPY_PLUGIN_DIR overrides). Raises if unresolvable."""
    plugin_dir = os.environ.get("CANOPY_PLUGIN_DIR")
    if not plugin_dir:
        reg = json.loads(
            (Path("~/.claude/plugins/installed_plugins.json").expanduser()).read_text(encoding="utf-8"))
        plugin_dir = reg["plugins"]["canopy@canopy"][0]["installPath"]
    return plugin_dir


def _baseline_rails(cfg: dict) -> list | None:
    """The FLEET-BASELINE deny rails this agent mounts via `channels`, mirroring what
    hooks/gating_guard.py merges in at call time.

    A repo whose config/gating.json has `"deny": []` but `"channels": ["email"]` is fully
    railed at runtime — the baseline rails (agent-core/gating-baseline.json, shipped with the
    canopy plugin) are merged IN FRONT of the local list. Counting only the local `deny`
    array reported echo and hal as unrailed when they were not.

    Returns [] for legacy configs (no `channels`), or None when channels are mounted but the
    baseline can't be resolved — the state in which gating_guard fails CLOSED.
    """
    channels = cfg.get("channels")
    if not channels:
        return []
    try:
        base = json.loads(
            (Path(_canopy_plugin_dir()) / "agent-core" / "gating-baseline.json").read_text(encoding="utf-8"))
    except Exception:
        return None
    rails: list = []
    for ch in channels:
        rails.extend(base.get("channels", {}).get(ch, []))
    return rails


def required_services(identity: EmailIdentity | None, *, gmail: bool = True) -> tuple[set[str], str]:
    """(required services, where that came from) for an agent's gog login.

    Per-agent via `gog_services` in config/agent.json; otherwise CORE_SERVICES. Lets echo
    require `slides` and hal not require `appscript`, instead of one fleet-wide list that is
    simultaneously too strict for some agents and too loose for others. `gmail` False: its
    mail is not in Google (canopy hosts it), so the core list asks for no Gmail.
    """
    repo = getattr(identity, "repo", None)
    if repo:
        try:
            data = json.loads((Path(repo) / "config" / "agent.json").read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            data = {}
        declared = data.get("gog_services")
        if isinstance(declared, str):
            declared = declared.split(",")
        if declared:
            svc = {s.strip() for s in declared if isinstance(s, str) and s.strip()}
            if svc:
                return svc, "config/agent.json gog_services"
    return {s for s in CORE_SERVICES if gmail or s != "gmail"}, CORE_SOURCE


def _is_placeholder_mailbox(addr: str) -> bool:
    """The factory stamps `<slug>@example.com` when no real address is given — resolvable, but
    NOT a configured agent. Treat that (and an empty address) as not-ready."""
    a = (addr or "").strip().lower()
    return not a or a.rsplit("@", 1)[-1] in _PLACEHOLDER_DOMAINS


def check_identity(repo: Path, facts: AgentFacts | None = None) -> tuple[CheckResult, EmailIdentity | None]:
    """Who the agent is: its slug from the files here, its addresses from canopy (`facts`).

    An agent with no mailbox is whole. Only when canopy could not be asked do the addresses
    come from config/agent.json, where the factory's `<slug>@example.com` means "none yet"."""
    name = "Identity"
    try:
        cfg = resolve_identity(Path(repo))
    except (AgentWebError, OSError, ValueError) as e:
        return CheckResult(name, False, str(e), blocks=True, fixed_by="machine"), None
    written = str(cfg.get("email") or "").strip()
    google = str(cfg.get("google_account") or "").strip()
    note = ""
    if facts is not None and facts.asked:
        email = facts.mail_address
        account = facts.google_account
        if written.lower() != email.lower():
            note = (f"config/agent.json says mailbox {written or '(none)'}, canopy says "
                    f"{email or 'none'}: correct the file")
    else:
        email = "" if _is_placeholder_mailbox(written) else written
        account = google or email
        if not email:
            note = "no mailbox in config/agent.json, and canopy could not say whether it has one"
    extra = cfg.get("addresses") or []
    ident = EmailIdentity(
        slug=cfg["slug"], account=account, email=email, repo=Path(repo),
        client=str(cfg.get("gog_client") or "").strip() or DEFAULT_CLIENT, google_account=google,
        addresses=frozenset(str(a) for a in ([extra] if isinstance(extra, str) else extra)))
    detail = f"slug={ident.slug} mailbox={email or 'none'}"
    if account:
        detail += f" google_account={account} gog_client={ident.client}"
    others = sorted(ident.addresses - {email.lower(), account.lower(), google.lower()})
    if others:
        detail += f" addresses={','.join(others)}"
    return CheckResult(name, True, f"{detail} — {note}" if note else detail, warn=bool(note)), ident


def uses_google(identity: EmailIdentity | None, facts: AgentFacts) -> bool:
    """Does the agent sign in to Google at all? canopy's answer, else the files' best guess."""
    if identity is None or not identity.account:
        return False
    return True if facts.asked else not hosted_only(identity)


def _can_send(repo: Path) -> bool:
    """The agent ships a way to send mail, so it must not run without rails."""
    return any((Path(repo) / "bin").glob("*-email"))


def check_gating(repo: Path) -> CheckResult:
    """config/gating.json must exist and parse — the agent's rails.

    An outbound-capable agent (it has an email shim) with ZERO deny rails is the exact
    unsafe state the rails exist to prevent, so that combination fails rather than
    passing on "the file parses".
    """
    name = "Gating rails"
    path = Path(repo) / "config" / "gating.json"
    if not path.exists():
        return CheckResult(name, False, f"{path} not found — the agent has no rails",
                           blocks=_can_send(repo))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        return CheckResult(name, False, f"{path} unreadable: {e}", blocks=True)
    deny, approve = data.get("deny", []), data.get("approve", [])
    channels = data.get("channels") or []
    baseline = _baseline_rails(data)
    if baseline is None:
        return CheckResult(
            name, False,
            f"gating.json mounts channels {channels} but the fleet gating baseline "
            "(agent-core/gating-baseline.json) is unresolvable — gating_guard fails CLOSED, "
            "so every guarded tool call is blocked until the canopy plugin is installed or "
            "updated (/canopy:update)",
            blocks=True, fixed_by="machine",
        )
    effective = len(baseline) + len(deny)
    if not effective and _can_send(repo):
        return CheckResult(
            name, False,
            "0 effective deny rails but it has a bin/*-email — an outbound-capable agent "
            "needs at least the raw-send rail: mount it with \"channels\": [\"email\"] or add "
            "a local rail (see the factory's templated gating.json)",
            blocks=True,
        )
    return CheckResult(
        name, True,
        f"{effective} effective deny rail(s) — {len(baseline)} fleet-baseline via "
        f"channels={channels} + {len(deny)} local; {len(approve)} approve rule(s)",
    )


# Every shell tool the harness can offer. On Windows, Claude Code has PowerShell beside Bash,
# and a guard the matcher never routes a shell to is not guarding that shell. Mirrors the
# engine's SHELL_TOOLS (agent-core/gating_guard.py).
SHELL_TOOLS = ("Bash", "PowerShell")


def _matcher_covers(matcher: str | None, tool: str) -> bool:
    """Does a Claude Code hook matcher route `tool` to its hooks?

    Empty / `*` match everything. A plain `A|B|C` list is exact names. Anything carrying regex
    syntax (eva's `…|^mcp__`) is a regex searched against the tool name."""
    if not matcher or matcher == "*":
        return True
    if re.fullmatch(r"[\w|]+", matcher):
        return tool in matcher.split("|")
    try:
        return re.search(matcher, tool) is not None
    except re.error:
        return False


def legacy_gating_hooks(repo: Path) -> list[str]:
    """Where this agent repo still registers its OWN PreToolUse gating hook (labels), if anywhere.

    Two historical registration paths: `.claude/settings.json` (repo-style agents) and
    `hooks/hooks.json` (agents shipped as a plugin — ace). Neither is needed:
    canopy's own plugin registers one session hook (`agent-core/gating_guard.py --session`)
    that applies the session's agent's `config/gating.json`. A plugin-registered agent hook is
    the harmful one — every plugin is installed user-scope, so it fires in every session."""
    found = []
    for rel in (".claude/settings.json", "hooks/hooks.json"):
        path = Path(repo) / rel
        try:
            settings = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        pre = (settings.get("hooks") or {}).get("PreToolUse") or []
        if any("gating_guard.py" in (h.get("command") or "")
               for entry in pre for h in (entry.get("hooks") or [])):
            found.append(rel)
    return found


# Token-source rail (turn-scoped agent token, phase 2). Canopy alone decides an agent's
# canopy-web token: `canopy agent token --slug <slug>` (agent-core/agent-runtime.md
# § Session identity). A script that reads CANOPY_WEB_PAT itself breaks when the stored PAT
# is retired; one that reads the operator's workbench-token acts as the wrong person.
_TOKEN_CODE_DIRS = ("bin", "scripts", "lib", "mcp", "src", "hooks")
_TOKEN_CODE_EXT = {".py", ".ts", ".js", ".mjs", ".cjs", ".sh", ""}
_TOKEN_SKIP_PARTS = {"node_modules", "tests", "test", "__tests__", ".venv", "dist", "build"}
# A READ of the stored PAT — env/.env lookups, $VAR, process.env — not a mention (an env
# allowlist naming it, a `pop` that clears it, prose saying "never read it").
_READS_PAT = re.compile(
    r"""(?:environ\s*\[|environ\.get\s*\(|getenv\s*\(|\.get\s*\(|process\.env\s*\[)\s*["']CANOPY_WEB_PAT"""
    r"""|process\.env\.CANOPY_WEB_PAT|\$\{?CANOPY_WEB_PAT\b""")
_OPERATOR_FILE = re.compile(r"canopy/workbench-token")
# Comments and docstrings name the workbench-token to say "never this" — strip them first.
_TOKEN_PROSE = re.compile(
    r'''"""[\s\S]*?"""|\'\'\'[\s\S]*?\'\'\'|/\*[\s\S]*?\*/|(?:^|\s)(?:#|//).*$''',
    re.MULTILINE)
_ASKS_CANOPY = re.compile(r"""agent["'`,\s]+token\b""")
TOKEN_SOURCE_MARKER = "canopy-token: allow"


def _token_source_offenders(repo: Path) -> list[str]:
    out: list[str] = []
    for top in _TOKEN_CODE_DIRS:
        base = repo / top
        if not base.is_dir():
            continue
        for f in sorted(base.rglob("*")):
            if not f.is_file() or f.suffix not in _TOKEN_CODE_EXT:
                continue
            if _TOKEN_SKIP_PARTS & set(f.relative_to(repo).parts):
                continue
            if f.name.startswith("test_") or ".test." in f.name or ".spec." in f.name:
                continue
            try:
                text = f.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if TOKEN_SOURCE_MARKER in text:
                continue
            code = _TOKEN_PROSE.sub(" ", text)
            if _OPERATOR_FILE.search(code) or (
                    _READS_PAT.search(code) and not _ASKS_CANOPY.search(code)):
                out.append(str(f.relative_to(repo)))
    return out


def check_token_source(repo: Path) -> CheckResult:
    """No agent script decides its own canopy-web token.

    Fails on a code file (bin/ scripts/ lib/ mcp/ src/ hooks/, tests excluded) that names the
    operator's `~/.claude/canopy/workbench-token`, or reads `CANOPY_WEB_PAT` without asking
    `canopy agent token` first (a stored-PAT fallback BEHIND canopy's answer is phase-1
    compatibility and passes). A script that must act as someone else on purpose (e.g. a
    runner-owner tool) says so with a `canopy-token: allow (<why>)` comment.
    """
    name = "canopy-web token source"
    bad = _token_source_offenders(Path(repo))
    if not bad:
        return CheckResult(name, True, "every script asks `canopy agent token`")
    shown = ", ".join(bad[:6]) + (f" (+{len(bad) - 6} more)" if len(bad) > 6 else "")
    return CheckResult(
        name, False,
        f"{len(bad)} script(s) pick their own canopy-web token: {shown} — get it from "
        f"`canopy agent token --slug <slug>` (agent-runtime.md § Session identity), or mark a "
        f"deliberate other-identity script `{TOKEN_SOURCE_MARKER} (<why>)`")


def check_hook_wiring(repo: Path) -> CheckResult:
    """Who enforces this agent's rails — canopy's session hook, not the agent.

    Agent plugins are installed user-scope, so a PreToolUse hook registered by one fires
    in every session on the machine (one agent's rails would block another agent's
    `gh pr create`). canopy registers ONE hook that
    resolves the session's agent and applies that agent's config/gating.json, so an agent that
    still registers its own is a leftover: harmless while the engine makes a sibling's
    loader stand down, but redundant — a WARNING, never a failure.
    """
    name = "Hook wiring"
    legacy = legacy_gating_hooks(repo)
    if legacy:
        return CheckResult(
            name, True,
            f"still registers its own gating hook via {', '.join(legacy)} — canopy's session "
            "hook (agent-core/gating_guard.py --session) now enforces config/gating.json for "
            "this agent's sessions; remove the gating_guard.py PreToolUse entry and "
            "hooks/gating_guard.py",
            warn=True,
        )
    return CheckResult(name, True,
                       "rails enforced by canopy's session gating hook "
                       "(agent-core/gating_guard.py --session); no agent-registered hook")


def env_home(repo: Path, home: Path | None = None) -> Path:
    """Where `canopy agent env` writes this agent's env: ~/.<plugin>/.env (its default)."""
    from orchestrator.agent_web import AgentWebError, resolve_identity

    try:
        slug = resolve_identity(Path(repo))["slug"]
    except (AgentWebError, OSError, ValueError):
        slug = Path(repo).name
    from orchestrator.agent_env_file import agent_env_path
    return agent_env_path(slug, home or Path.home())


def check_secrets_materialized(repo: Path, *, home: Path | None = None,
                               declared: tuple[str, ...] | None = None) -> CheckResult:
    """The agent's env file EXISTS on this machine and holds values.

    The agent's Canopy vault on canopy-web declares what the agent needs; this proves THIS
    machine has it written out (`~/.<slug>/.env`, or the turn's env file). A fresh machine
    has every repo and none of the resolved files. Values are read, never shown.
    `declared` is canopy's list of names: an agent that declares none needs no file."""
    name = "Secrets materialized"
    if declared == ():
        return CheckResult(name, True, "it needs none")
    target = env_home(Path(repo), home)
    slug = target.parent.name.lstrip(".")
    if not target.exists():
        return CheckResult(
            name, False,
            f"{target} does not exist on this machine — run `/{slug}:setup` "
            f"(`canopy agent env --plugin {slug}`)",
            fixed_by="machine",
        )
    have = {}
    for line in target.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            have[k.strip()] = bool(v.strip())
    empty = [k for k, filled in have.items() if not filled]
    if not have:
        return CheckResult(name, False, f"{target} holds no variables — run `/{slug}:setup`",
                           fixed_by="machine")
    if empty:
        return CheckResult(
            name, False,
            f"{target}: empty {', '.join(empty)} (set them in its Canopy vault — /agents/{slug} "
            f"→ Settings → Security — then `/{slug}:setup`)")
    return CheckResult(name, True, f"{target} has all {len(have)} var(s) with values")


RAILS_PROBE = "gog gmail send --to probe@example.invalid --subject probe"


def _rail_matches(rule: dict, tool_name: str, subject: str) -> bool:
    """Mirror of gating_guard.matches — predicts whether a rule fires on a subject.

    Including the shell family: a `"tool": "Bash"` rule covers PowerShell too unless it is
    `bash_only` (gating_guard.tool_applies)."""
    want = rule.get("tool")
    if want and want != tool_name and not (
        want == "Bash" and tool_name in SHELL_TOOLS and not rule.get("bash_only")
    ):
        return False
    if rule.get("tool_pattern"):
        try:
            if re.search(rule["tool_pattern"], tool_name) is None:
                return False
        except re.error:
            return False
    pattern = rule.get("pattern")
    if not pattern:
        return True
    try:
        return re.search(pattern, subject) is not None
    except re.error:
        return False


def check_rails_fire(repo: Path, *, runner=subprocess.run) -> CheckResult:
    """Rails are CONFIGURED vs rails are ENFORCED — an active probe, not a file read.

    Every other rails check reads JSON. None of them prove the guard actually blocks anything:
    a broken import, a bad interpreter, or a subtly wrong pattern all leave a perfectly valid
    config that stops nothing. So predict the guard's answer from its own effective rails, then
    execute the guard with a synthetic PreToolUse payload and require it to agree.

    The probe command is never run — it is passed as text to the hook on stdin, exactly as the
    harness would. Deny → exit 2 (gating_guard's contract). Anything else means the rails are
    declared but not in force.
    """
    name = "Rails enforced"
    try:
        guard = Path(_canopy_plugin_dir()) / "agent-core" / "gating_guard.py"
    except Exception:  # noqa: BLE001 — no canopy plugin is itself the finding
        guard = None
    try:
        cfg = json.loads((Path(repo) / "config" / "gating.json").read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return CheckResult(name, True, "skipped — gating.json unreadable (see Gating rails)")
    baseline = _baseline_rails(cfg)
    if baseline is None:
        return CheckResult(name, True, "skipped — fleet baseline unresolvable (see Gating rails)")
    rails = baseline + (cfg.get("deny") or [])
    if not any(_rail_matches(r, "Bash", RAILS_PROBE) for r in rails):
        return CheckResult(
            name, True,
            "skipped — no deny rail predicts a block for the raw-send probe, so there is "
            "nothing to assert",
        )
    if guard is None or not guard.is_file():
        return CheckResult(
            name, False,
            "the canopy gating engine (agent-core/gating_guard.py) is not installed — nothing "
            "enforces config/gating.json. Install or update the canopy plugin (/canopy:update)",
            blocks=True, fixed_by="machine",
        )
    # Probe the hook that actually runs: canopy's SESSION hook, as it would fire in this
    # agent's own session. Probing an agent's legacy loader proved only the loader.
    env = {k: v for k, v in os.environ.items()
           if k not in ("CANOPY_AGENT", "CANOPY_AGENT_SLUG", "CANOPY_AGENT_REPO")}
    env["CLAUDE_PROJECT_DIR"] = str(Path(repo).resolve())
    # Probe from EVERY shell, not just Bash. A single Bash payload would report "rails are
    # in force" on an agent whose rails do nothing at all in PowerShell — the guard
    # answers only the question it is asked. Each shell is its own way in.
    for shell in SHELL_TOOLS:
        payload = json.dumps({"tool_name": shell, "tool_input": {"command": RAILS_PROBE}})
        try:
            proc = runner([sys.executable, str(guard), "--session"], input=payload,
                          capture_output=True, text=True, timeout=30, env=env)
        except Exception as e:  # noqa: BLE001 — any launch failure is a real finding
            return CheckResult(name, False, f"could not execute {guard}: {e}",
                               blocks=True, fixed_by="machine")
        if proc.returncode != 2:
            return CheckResult(
                name, False,
                f"config denies the raw-send probe but canopy's session gating hook exited "
                f"{proc.returncode} instead of 2 for a {shell} call — rails are DECLARED BUT "
                f"NOT ENFORCED from {shell}"
                + (f"; stderr: {proc.stderr.strip()[:200]}"
                   if (proc.stderr or "").strip() else ""),
                blocks=True, fixed_by="machine",
            )
    return CheckResult(name, True,
                       f"guard blocked the raw-send probe (exit 2) from every shell "
                       f"({', '.join(SHELL_TOOLS)}) — rails are in force")


def check_email_auth(
    identity: EmailIdentity | None,
    *,
    gog_dir: str | None = None,
    runner=subprocess.run,
) -> CheckResult:
    """Live gog Gmail auth for the agent's mailbox (wraps email preflight).

    Probes the EFFECTIVE identity — the client runtime will actually use, after
    `reconcile_client` lets it follow the token this box holds for the mailbox. This check
    answers "can the agent read its mail right now?", and on a box the client migration never
    reached the honest answer is yes. Probing the declared pin instead would report a hard
    auth failure for an agent that works, and turn one root cause into three red checks —
    exactly the crying-wolf this module was rebuilt to stop. The config drift is real and
    still reported, once, by `check_auth_client`.
    """
    name = "Email auth (gog)"
    if identity is None:
        return CheckResult(name, False, "skipped — identity unresolved")
    # copy, not dataclasses.replace: callers (and tests) legitimately pass any object
    # exposing slug/account/client, and this check must not become the one that demands a
    # concrete type.
    effective = copy(identity)
    rec = reconcile_client(effective, runner=runner, apply=True)
    ok, lines = preflight(effective, gog_dir=gog_dir or GOG_CONFIG_DIR, runner=runner)
    if ok and rec.changed:
        return CheckResult(
            name, True,
            f"gog Gmail ready for {identity.account} via the `{rec.client}` client, which "
            f"this machine actually holds a token for (the repo pins `{rec.declared}` — see "
            f"Auth client)")
    # Keep the WHOLE remediation — preflight's multi-line FIX blocks carry the exact
    # command / console URL; truncating to the first line hides the actual fix.
    detail = " ".join(l.strip() for l in lines) if lines else ("ready" if ok else "failed")
    return CheckResult(name, ok, detail.removeprefix("OK: ").removeprefix("FIX: "))


def check_auth_client(
    identity: EmailIdentity | None,
    *,
    runner=subprocess.run,
) -> CheckResult:
    """The mailbox's gog token is stored under the OAuth client this repo actually pins.

    `gog` keys credentials on the PAIR (mailbox, client). `gog_client` is one repo-global
    value; the token store is per-machine. So a fleet migration onto the shared `canopy`
    client, performed box by box, leaves every un-migrated box pinned to a pair with no
    credentials — reads and sends die on `No auth for gmail <mailbox>` while a perfectly good
    token sits beside them under the old client name.

    `granted_services` looks up the pair, so a mailbox
    authed under a DIFFERENT client returns None — indistinguishable from "gog isn't
    installed" — and `check_auth_services` treats None as a skip, which would report
    green on a broken box. Hence this check, and hence
    `clients_for_account` separating "cannot look" from "looked, nothing there".

    Runtime now self-heals this (`agent_email.reconcile_client` follows the token, because
    identity is the mailbox and the client is plumbing), so the agent keeps working — which
    is exactly why the drift still has to be REPORTED here rather than silently absorbed.
    """
    name = "Auth client"
    if identity is None:
        return CheckResult(name, False, "skipped — identity unresolved")
    found = clients_for_account(identity.account, runner=runner)
    if found is None:
        return CheckResult(name, True, "skipped — gog auth not introspectable (see Email auth)")
    holders = [e for e in found if e["client"]]
    if any(e["client"] == identity.client for e in holders):
        return CheckResult(
            name, True,
            f"{identity.account} is authed under the configured `{identity.client}` client")
    # `canopy` and `canopy-web` are one app with two ways to sign in (FLEET_CLIENTS): a
    # repo pinning one is served by a token under the other, and turns resolve to it
    # (reconcile_client). Not drift — "Connect Google mailbox" can ONLY mint under
    # `canopy-web`, so calling this a disagreement failed every button-minted mailbox and
    # told the operator to re-mint at a terminal.
    fleet = sorted(e["client"] for e in holders if is_fleet_client(e["client"]))
    if is_fleet_client(identity.client) and fleet:
        return CheckResult(
            name, True,
            f"{identity.account} is authed under fleet client `{fleet[0]}` (repo declares "
            f"`{identity.client}`; either fleet client serves turns)")
    if not holders:
        return CheckResult(
            name, False,
            f"no gog token on this machine for {identity.account} under any client — "
            f"run: {login_command(identity.account, identity.client, ','.join(sorted(required_services(identity)[0])))} "
            f"— {button_remedy(identity.slug)}")
    names = sorted(e["client"] for e in holders)
    # Re-login onto the configured client must re-request what the stray token already had:
    # `gog login --services` REPLACES the grant set, so migrating the client with a narrower
    # list would quietly revoke scopes the agent uses.
    # `services` is None for a client gog lists only in its token store (no per-pair scope
    # data exists) — that is UNKNOWN, not empty, so it contributes nothing to the union
    # rather than narrowing it.
    keep = (set().union(*(e["services"] or set() for e in holders))
            | required_services(identity)[0])
    # Name BOTH directions. Which side is stale is not knowable from here — the box may have
    # missed the migration, or this checkout may simply predate a pin that already moved. A one-way fix
    # would be wrong half the time, and the wrong half costs a browser re-login and a
    # scope-replacing grant.
    return CheckResult(
        name, False,
        f"{identity.account} is authed under {'`' + '`, `'.join(names) + '`'} but the repo "
        f"pins `{identity.client}` — this box and this checkout disagree. Runtime follows the "
        f"token, so the agent still works. Fix whichever side is stale: if the pin is right, "
        f"migrate the box — {login_command(identity.account, identity.client, ','.join(sorted(keep)))} "
        f"— or if the box is right, point gog_client at "
        f"`{names[0]}` in config/agent.json (pull first; the pin may already have moved)")


def check_auth_services(
    identity: EmailIdentity | None,
    *,
    runner=subprocess.run,
    gmail: bool = True,
) -> CheckResult:
    """Every service THIS agent requires is actually granted for its gog auth.

    Email auth (check_email_auth) proves the token is alive for Gmail; this proves the login
    covered the surface the agent actually uses. A token that works for Gmail but never
    consented to, say, Slides would silently 403 the first time the agent builds a deck, so
    we catch it here with the exact re-login fix.

    The requirement is PER-AGENT (`required_services`), not the fleet-wide LOGIN_SERVICES
    default: requiring that constant of everyone failed hal and ace over `appscript`, which
    neither uses, while never noticing that echo needs `slides`, which the constant omits.

    Score the client that ACTUALLY holds the mailbox's token, not the one the repo pins. The
    two diverge on any box the fleet's client migration never reached, and scoring the pinned
    pair there yields no grant set at all — which would read as "can't tell" and
    skip, going green on a genuinely broken box. The mismatch
    itself is `check_auth_client`'s finding; here it must not stop the scopes being scored.

    "Cannot introspect gog" and "this mailbox has no token anywhere" remain skips —
    `check_email_auth` and `check_auth_client` own those, and repeating them here would just
    be a second red herring."""
    name = "Auth services"
    if identity is None:
        return CheckResult(name, False, "skipped — identity unresolved")
    required, source = required_services(identity, gmail=gmail)
    found = clients_for_account(identity.account, runner=runner)
    if found is None:
        return CheckResult(name, True, "skipped — gog auth not introspectable (see Email auth)")
    holders = [e for e in found if e["client"]]
    if not holders:
        return CheckResult(name, True, "skipped — mailbox has no gog token (see Auth client)")
    granted = next((e["services"] for e in holders if e["client"] == identity.client),
                   None)
    if granted is None:
        # Either the pinned client holds nothing, or it holds a token whose grant set gog
        # will not reveal (`services` is None = UNKNOWN, not empty — gog publishes no
        # per-pair scopes). Score the tokens the mailbox really has. With one holder that is
        # unambiguous; with several, the union is the charitable reading — it cannot
        # manufacture a false MISSING scope.
        known = [e["services"] for e in holders if e["services"] is not None]
        if not known:
            # Every holder's grant set is unknown. An empty union here would report the
            # mailbox as missing EVERY required scope — a false red on a box that may be
            # perfectly authorized. "Cannot tell" is a skip, exactly as above.
            return CheckResult(
                name, True,
                "skipped — gog exposes no scopes for this mailbox's stored client(s) "
                "(see Auth client)")
        granted = set().union(*known)
    missing = sorted(required - granted)
    if missing:
        # Re-login with required UNION already-granted: `gog login --services` REPLACES the
        # grant set, so remediating with the required list alone would silently revoke scopes
        # the agent had and uses.
        relogin = ",".join(sorted(required | granted))
        # Its own list is a requirement; the fleet's default is what most agents use, which
        # this one never said it does.
        advice = source == CORE_SOURCE
        return CheckResult(
            name, advice,
            f"missing scope(s) {missing} for {identity.account} (required per {source}) — "
            f"re-run: {login_command(identity.account, identity.client, relogin)}"
            + (" (or list what it does use as gog_services in config/agent.json)" if advice else ""),
            warn=advice,
        )
    return CheckResult(
        name, True,
        f"all {len(required)} required service(s) granted per {source} "
        f"({','.join(sorted(required))})",
    )


PLUGIN_REGISTRY = "~/.claude/plugins/installed_plugins.json"


def check_plugin_install(repo: Path, *, registry_path: str | None = None) -> CheckResult:
    """The agent's Claude Code PLUGIN is installed on this machine.

    Every other check reads the agent's REPO, so all of them pass on a machine where the
    repo is cloned but the plugin was never installed — and none of the agent's skills
    (`/ada:turn`, `/echo:turn`) can actually be invoked there. That is the dominant real-world
    gap when moving to a new machine or macOS user: on one such account, four of five agents
    had a full checkout, valid config, and no plugin.

    A missing registry is a SKIP, not a failure — same pattern as auth services: absence of
    introspection is not evidence of breakage.
    """
    name = "Plugin install"
    manifest = Path(repo) / ".claude-plugin" / "plugin.json"
    if not manifest.exists():
        return CheckResult(name, True, "n/a — repo ships no .claude-plugin/plugin.json")
    try:
        plugin_name = (json.loads(manifest.read_text(encoding="utf-8")).get("name") or "").strip()
    except (json.JSONDecodeError, OSError) as e:
        return CheckResult(name, False, f"{manifest} unreadable: {e}")
    if not plugin_name:
        return CheckResult(name, False, f'{manifest} has no "name"')
    reg_file = Path(registry_path or PLUGIN_REGISTRY).expanduser()
    try:
        installed = json.loads(reg_file.read_text(encoding="utf-8")).get("plugins", {})
    except (json.JSONDecodeError, OSError):
        return CheckResult(name, True, f"skipped — no plugin registry at {reg_file}")
    matches = {k: v for k, v in installed.items() if k.split("@", 1)[0] == plugin_name}
    if not matches:
        source = _plugin_source(repo)
        return CheckResult(
            name, False,
            f"plugin {plugin_name!r} is NOT installed — its repo is here but none of its "
            f"skills can be invoked on this machine. Install it: "
            f"`/plugin marketplace add {source}` then `/plugin install {plugin_name}@{plugin_name}`",
            fixed_by="machine",
        )
    key, entries = next(iter(matches.items()))
    entry = (entries or [{}])[0]
    detail = f"{key} installed ({entry.get('scope', 'unknown')} scope, v{entry.get('version', '?')})"
    return CheckResult(name, True, detail)


def _plugin_source(repo: Path) -> str:
    """`owner/repo` for the marketplace-add remediation — from config/agent.json's `repo`,
    else the git origin remote, else the directory name as a last resort."""
    try:
        data = json.loads((Path(repo) / "config" / "agent.json").read_text(encoding="utf-8"))
        if (declared := (data.get("repo") or "").strip()):
            return declared
    except (json.JSONDecodeError, OSError):
        pass
    try:
        r = subprocess.run(["git", "-C", str(repo), "remote", "get-url", "origin"],
                           capture_output=True, text=True, timeout=10)
        if r.returncode == 0 and (url := r.stdout.strip()):
            slug = url.removesuffix(".git").replace("git@github.com:", "")
            slug = slug.replace("https://github.com/", "")
            if slug:
                return slug
    except Exception:
        pass
    # RESOLVE before taking `.name`: the documented invocation is
    # `canopy agent doctor --repo .`, and `Path(".").name` is the EMPTY STRING.
    # Unresolved, the last-resort fallback would render the remediation as
    # "`/plugin marketplace add ` then `/plugin install scout@scout`" — a command
    # a new operator cannot run and cannot guess the missing argument for. This
    # fallback fires exactly when the other two legs are empty, which is the
    # freshly-scaffolded repo (`create-agent` writes no `repo` key and `git init`s
    # with no remote) — i.e. the one case where the reader is newest and least able
    # to recover.
    return Path(repo).resolve().name


class RequiredPlugin:
    """One parsed `required_plugins` entry — the contract doctor AND bootstrap read.

    `marketplace` is the declared `owner/repo` ("" when the entry is a bare name, which
    bootstrap cannot install and doctor can only name). `marketplace_name` defaults to the
    plugin name — true across this fleet (eva@eva, chrome-sales@chrome-sales).
    """
    __slots__ = ("name", "marketplace", "marketplace_name", "note")

    def __init__(self, name: str, marketplace: str = "", marketplace_name: str = "",
                 note: str = ""):
        self.name = name
        self.marketplace = marketplace
        self.marketplace_name = marketplace_name or name
        self.note = note

    def __eq__(self, other):
        return isinstance(other, RequiredPlugin) and all(
            getattr(self, a) == getattr(other, a) for a in self.__slots__)

    def __repr__(self):
        return (f"RequiredPlugin({self.name!r}, {self.marketplace!r}, "
                f"{self.marketplace_name!r}, {self.note!r})")


def parse_required_plugins(declared) -> tuple[list[RequiredPlugin], list]:
    """(parsed entries, malformed entries) for a config/agent.json `required_plugins` list.

    ONE parser, shared by `check_required_plugins` and `canopy agent bootstrap`, because the
    two MUST agree: a doctor failing an agent over a plugin bootstrap could not have installed
    (or bootstrap installing one doctor does not look for) is worse than either alone. Mirrors
    canopy-web runner/ec2/required_plugins.py, which the cloud bootstrap uses.
    """
    out: list[RequiredPlugin] = []
    bad: list = []
    if not isinstance(declared, list):
        return out, ([declared] if declared else [])
    for entry in declared:
        spec = {"name": entry} if isinstance(entry, str) else entry
        if not isinstance(spec, dict) or not str(spec.get("name") or "").strip():
            bad.append(entry)
            continue
        out.append(RequiredPlugin(
            name=str(spec["name"]).strip(),
            marketplace=str(spec.get("marketplace") or "").strip(),
            marketplace_name=str(spec.get("marketplace_name") or "").strip(),
            note=" ".join(str(spec.get("note") or "").split()),
        ))
    return out, bad


def declared_required_plugins(repo: Path) -> tuple[list[RequiredPlugin], list]:
    """`parse_required_plugins` over the repo's config/agent.json (absent/unreadable → none)."""
    try:
        declared = json.loads(
            (Path(repo) / "config" / "agent.json").read_text(encoding="utf-8")).get("required_plugins") or []
    except (json.JSONDecodeError, OSError, AttributeError):
        declared = []
    return parse_required_plugins(declared)


def installed_plugin_names(registry_path: str | None = None) -> set[str] | None:
    """Plugin NAMES in the Claude Code plugin registry (marketplace suffix ignored), or None
    when the registry cannot be read — absence of introspection, not evidence of absence."""
    reg_file = Path(registry_path or PLUGIN_REGISTRY).expanduser()
    try:
        installed = json.loads(reg_file.read_text(encoding="utf-8")).get("plugins", {})
    except (json.JSONDecodeError, OSError, AttributeError):
        return None
    return {k.split("@", 1)[0] for k in installed}


def check_required_plugins(repo: Path, *, registry_path: str | None = None) -> CheckResult:
    """OTHER plugins this agent's skills call must be installed here too.

    `check_plugin_install` covers the agent's OWN plugin; an agent whose capabilities come
    from a sibling plugin passes that check and still can't work. Eva's Salesforce + Drive
    tools are `mcp__plugin_chrome-sales_*` from the chrome-sales plugin — a dependency stated
    only in her CLAUDE.md and `.mcp.json` `_doc`, i.e. prose no check reads. Without a
    check, a turn would reach for a tool that isn't there.

    Declared per-agent in config/agent.json `required_plugins` — the AGENT's dependency, not a
    fleet constant (same rule as `gog_services`: hal must not fail over a plugin only eva
    calls). Parsed by `parse_required_plugins`, which `canopy agent bootstrap` shares.

    A missing registry is a SKIP, not a failure — absence of introspection is not evidence of
    breakage, same as auth services.
    """
    name = "Required plugins"
    declared, bad = declared_required_plugins(repo)
    if bad:
        return CheckResult(name, False,
                           f"config/agent.json required_plugins has an entry with no name: "
                           f"{bad[0]!r}")
    if not declared:
        return CheckResult(name, True, "n/a — none declared in config/agent.json")
    have = installed_plugin_names(registry_path)
    if have is None:
        reg_file = Path(registry_path or PLUGIN_REGISTRY).expanduser()
        return CheckResult(name, True, f"skipped — no plugin registry at {reg_file}")
    missing = []
    for spec in declared:
        if spec.name in have:
            continue
        source = spec.marketplace or spec.name
        fix = (f"`/plugin marketplace add {source}` then "
               f"`/plugin install {spec.name}@{spec.marketplace_name}`")
        if spec.note:
            fix += f" — {spec.note}"
        missing.append(f"{spec.name}: {fix}")
    if missing:
        return CheckResult(
            name, False,
            f"{len(missing)} declared dependency plugin(s) NOT installed — the skills that "
            f"call them will fail mid-turn. " + " | ".join(missing),
            fixed_by="machine",
        )
    names = ", ".join(sorted(s.name for s in declared))
    return CheckResult(name, True, f"all {len(declared)} declared plugin(s) installed ({names})")


SECRETS_BACKEND_CHECK = "Secrets backend"


def probe_secrets_backend(slug: str) -> dict:
    """Whether THIS device can open agent `slug`'s Canopy vault:
    {enabled, kv, this_device (True/False/None = cannot tell), error}."""
    from orchestrator.cred_cli import fetch_access
    access = fetch_access(slug)
    out = {"enabled": None, "kv": None, "this_device": None,
           "error": access.get("error") or ""}
    if out["error"]:
        return out
    try:
        from orchestrator import vault_zk_cli
        from orchestrator.vault_cli import _token
        st = vault_zk_cli.run_status(vault_zk_cli.ZkVault(slug, token=_token()))
    except Exception as e:  # noqa: BLE001 — a non-admin may not read the vault state
        out["zk_error"] = str(e).splitlines()[0][:200] if str(e) else type(e).__name__
        return out
    out.update(enabled=bool(st.get("enabled")), kv=st.get("kv"),
               this_device=str(st.get("this_device") or "").startswith("holds a wrap"))
    return out


def check_secrets_backend(identity: EmailIdentity | None, *, probe=None,
                          written: bool = False) -> CheckResult:
    """Say whether this device can open the agent's secrets in the Canopy vault.

    `written`: the values are already here (a runner wrote them out for the turn, whose own
    account holds no vault key), so not opening the vault costs nothing."""
    name = SECRETS_BACKEND_CHECK
    if identity is None:
        return CheckResult(name, False, "skipped — identity unresolved")
    slug = identity.slug
    try:
        b = (probe or probe_secrets_backend)(slug)
    except Exception as e:  # noqa: BLE001 — a probe failure is not a red agent
        return CheckResult(name, True, f"could not tell ({str(e)[:200]})", warn=True)
    if b.get("error"):
        return CheckResult(name, True, f"could not ask canopy-web ({b['error']})", warn=True)
    if b.get("enabled") is None:
        return CheckResult(name, True, "secrets: canopy vault (only an admin of "
                                       f"{slug} can see whether this device holds a grant)")
    if not b.get("enabled"):
        return CheckResult(name, True, "secrets: canopy vault (canopy-web holds the values)")
    kv = b.get("kv")
    if str(kv) == "0":
        return CheckResult(name, True, "secrets: canopy vault (zero-knowledge, kv 0 — values "
                                       "sealed to each approved device)")
    access = "yes" if b.get("this_device") else "no"
    detail = f"secrets: canopy vault (zero-knowledge, kv {kv}), this device has access: {access}"
    if not b.get("this_device") and written:
        return CheckResult(name, True, detail + " (not needed: its values are already here)")
    if not b.get("this_device"):
        return CheckResult(name, False, detail + f" — `canopy agent use {slug}` says who "
                                                 f"grants it (often a keeper, by itself; "
                                                 f"otherwise an admin on /agents/{slug})")
    return CheckResult(name, True, detail)


SETUP_CHECK = "canopy-web setup"


def check_setup(
    identity: EmailIdentity | None,
    *,
    client_factory=AgentClient,
    facts: AgentFacts | None = None,
) -> CheckResult:
    """Everything about the agent that is FLEET state — repo, GitHub identity, mailbox, vault,
    runner, job, first turn — read from canopy-web's own setup checklist (one live GET), not
    re-derived here. The doctor keeps only what is true of THIS machine (local auth, plugins,
    rails firing, the materialized env); canopy-web answers the rest, so the doctor and the
    Settings page can never disagree (docs/architecture/agent-setup-lifecycle.md).
    It replaced a board-reachability ping that said nothing about what was left to do."""
    name = SETUP_CHECK
    if identity is None:
        return CheckResult(name, False, "skipped — identity unresolved")
    if facts is not None and facts.canopy_login is False:
        return CheckResult(name, False, "it has no canopy login of its own, so it cannot read its board or "
                                        f"tasks: give it one on canopy-web (/agents/{identity.slug} → Settings)")
    try:
        steps = client_factory({"slug": identity.slug}).setup_steps()
    except CanopyError as e:
        msg = str(e)
        if "404" in msg or "not found" in msg.lower():
            return CheckResult(
                name, False,
                f"agent {identity.slug!r} not registered — run "
                "`canopy agent-publish register --repo .`",
            )
        return CheckResult(name, False, msg)
    except RuntimeError as e:  # missing PAT / transport config
        return CheckResult(name, False, str(e), fixed_by="machine")
    except OSError as e:  # canopy-web unreachable: one failed check, not a doctor with no output
        return CheckResult(name, False, f"canopy-web unreachable: {e}", fixed_by="machine")
    left = [s for s in steps if s.get("status") not in ("done", "optional")]
    if not left:
        return CheckResult(name, True, f"registered; all {len(steps)} setup step(s) done")
    parts = []
    for s in left:
        how = (f" — run `{s['command']}`" if s.get("where") == "terminal" and s.get("command")
               else "")
        parts.append(f"{s.get('title', s.get('key'))} ({s.get('status')}){how}")
    # What is left to set up is a to-do list, not something broken.
    return CheckResult(name, True, f"{len(left)} of {len(steps)} setup step(s) left on "
                                   f"canopy-web: " + "; ".join(parts), warn=True)


def _default_registrar(repo: Path) -> str:
    from orchestrator.agent_web import register as _register
    result = _register(Path(repo))
    return f"registered {result.get('slug', Path(repo).name)} on canopy-web"


# Which failing checks `--fix` can heal, and with what. Deliberately SHORT: a fixer earns its
# place only if it is non-interactive, idempotent, and cannot destroy work. Everything else
# (gog consent, plugin install, PAT mint, config authorship) stays a printed instruction —
# a doctor that half-performs an interactive step leaves a worse mess than one that asks.
FIXERS = {
    SETUP_CHECK: ("canopy agent-publish register", _default_registrar),
}


def heal_agent(repo: Path, results: list[CheckResult], *, fixers=None) -> list[tuple[str, bool, str]]:
    """Attempt the safe fixes for whichever checks failed. Returns [(action, ok, detail)]."""
    fixers = FIXERS if fixers is None else fixers
    actions: list[tuple[str, bool, str]] = []
    for r in results:
        if r.ok or r.name not in fixers:
            continue
        # Registering fixes "not registered" — not a setup step left on canopy-web (a vault,
        # a mailbox): those are a person's to do, and the check names how.
        if r.name == SETUP_CHECK and "not registered" not in r.detail:
            continue
        label, fn = fixers[r.name]
        try:
            actions.append((label, True, fn(Path(repo))))
        except Exception as e:  # noqa: BLE001 — surface any fixer failure verbatim
            actions.append((label, False, str(e)))
    return actions


NO_GOOGLE = "Google account"


def _gog_checks(identity, facts: AgentFacts, *, gog_dir, runner) -> list[CheckResult]:
    """Its Google sign-in, asked only of an agent that has one. Mail that canopy hosts needs
    no Gmail, whatever the account is used for."""
    if not uses_google(identity, facts):
        return [CheckResult(NO_GOOGLE, True, "it uses none")]
    gmail = facts.mail_kind != agent_facts.HOSTED
    client = check_auth_client(identity, runner=runner)
    out = [check_email_auth(identity, gog_dir=gog_dir, runner=runner)] if gmail else []
    works = out[0].ok if gmail else client.ok
    # The live gog call is the "gog was used" evidence that lets a prompt-free keychain log
    # confirm (or clear) the date heuristic.
    trust = check_gog_keychain_trust(identity, runner=runner, gog_used=gmail and works)
    trust.fixed_by = "machine"
    return [*out, client, check_auth_services(identity, runner=runner, gmail=gmail),
            check_state_readable(identity.repo, identity, gog_ok=works, runner=runner), trust]


GITHUB_PROBES = (
    # Asks for something that cannot exist, so nothing is created: GitHub checks permission
    # first, and answers 422 only to a token that has it.
    ("open pull requests", "pulls", {"title": "canopy readiness probe", "base": "main",
                                     "head": "canopy-drill-probe/does-not-exist"}),
    ("push", "git/refs", {"ref": "refs/heads/canopy-drill-probe/does-not-exist",
                          "sha": "0" * 39 + "1"}),
)


def check_github(facts: AgentFacts, *, token: str | None = None,
                 opener=urllib.request.urlopen) -> CheckResult | None:
    """Can this turn's GitHub token change the agent's own repo? None when its code is not on
    GitHub. Run in a readiness check only: elsewhere the token here is a person's."""
    name = "GitHub"
    if facts.code_host != agent_facts.GITHUB or not facts.github_repo:
        return None
    token = os.environ.get("GH_TOKEN", "") if token is None else token
    if not token:
        return CheckResult(name, False, f"this turn was given no GitHub access, so it cannot change its own "
                                        f"code ({facts.github_repo}): connect GitHub in its settings on canopy-web")
    refused = []
    for what, path, body in GITHUB_PROBES:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{facts.github_repo}/{path}", method="POST",
            data=json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
        try:
            with opener(req, timeout=20):
                code = 200
        except urllib.error.HTTPError as e:
            code = e.code
        except OSError as e:
            return CheckResult(name, True, f"could not ask GitHub ({e})", warn=True)
        if code == 401:
            return CheckResult(name, False, "its GitHub token is expired or revoked: reconnect GitHub in its "
                                            "settings on canopy-web")
        if code in (403, 404):
            refused.append(what)
        elif code != 422:
            return CheckResult(name, True, f"could not tell: GitHub answered {code}", warn=True)
    if refused:
        return CheckResult(name, False, f"its GitHub token cannot {' or '.join(refused)} on {facts.github_repo}")
    return CheckResult(name, True, f"can push and open pull requests on {facts.github_repo}")


def check_state_readable(repo: Path, identity: EmailIdentity | None, *, gog_ok: bool,
                         runner=subprocess.run) -> CheckResult:
    """One file in the agent's Drive state folder really downloads.

    A folder can be listed and written while downloading is switched off for it, and the agent
    then finds out in the middle of a cycle, reading its cursor. Only a real download shows it.
    The Drive root comes from the AGENT's own env file, not this process's: under `--all` the
    environment is the current directory's agent."""
    name = "State files (Drive)"
    if identity is None or not gog_ok:
        return CheckResult(name, True, "skipped — no working Google login (see Email auth)")
    from orchestrator.agent_env_file import read_env_value
    from orchestrator.agent_gdoc import GDRIVE_ROOT_ENV, AgentGdocError
    from orchestrator.work_cursor import CursorError, DriveCursorStore
    root = read_env_value(identity.slug, GDRIVE_ROOT_ENV)
    if not root:
        return CheckResult(name, True, f"skipped — no {GDRIVE_ROOT_ENV} in the agent's env file")
    try:
        read = DriveCursorStore(repo, runner=runner, root=root).read_one_file()
    except (CursorError, AgentGdocError) as e:
        return CheckResult(name, False, str(e))
    return CheckResult(name, True, f"read {read}" if read else "no state files yet")


_SAVES_TO_DRIVE = re.compile(r"\bcanopy (?:gdoc|gsheet|gslides)\b|\bDrive folder\b")


def check_drive_folder(repo: Path, identity: EmailIdentity | None, facts: AgentFacts) -> CheckResult:
    """An agent whose own skills save documents to Google Drive has an account and a folder to
    save them in. Advice, not a problem: it goes by the skills' words, and a skill may bring
    its own way into Drive."""
    from orchestrator.agent_env_file import read_env_value
    from orchestrator.agent_gdoc import GDRIVE_ROOT_ENV
    name = "Drive folder"
    skills = sorted(p.parent.name for p in (Path(repo) / "skills").glob("*/SKILL.md")
                    if _SAVES_TO_DRIVE.search(p.read_text(encoding="utf-8", errors="replace")))
    if identity is None or not skills:
        return CheckResult(name, True, "none of its skills saves to Google Drive")
    named = ", ".join(skills[:5]) + (f" and {len(skills) - 5} more" if len(skills) > 5 else "")
    if not uses_google(identity, facts):
        return CheckResult(name, True, f"skills that name Google Drive ({named}), and it has no Google account: "
                                       "have them save to its canopy-web page instead", warn=True)
    if (read_env_value(identity.slug, GDRIVE_ROOT_ENV) or GDRIVE_ROOT_ENV in (facts.secrets or ())
            or resolve_identity(repo).get("gdrive_root_folder")):
        return CheckResult(name, True, f"set ({GDRIVE_ROOT_ENV})")
    return CheckResult(name, True, f"skills that name Google Drive ({named}), and no folder is set: store its folder's "
                                   f"id as {GDRIVE_ROOT_ENV} in its vault (its page > Settings > Credentials)", warn=True)


def facts_for(slug: str, *, client_factory=AgentClient) -> AgentFacts:
    """What canopy says the agent is made of, asked as the agent."""
    try:
        return agent_facts.from_canopy(client_factory({"slug": slug}).facts())
    except KeyError:
        return AgentFacts(why_not="its answer did not say")
    except (CanopyError, RuntimeError, OSError, ValueError, AttributeError, TypeError) as e:
        return AgentFacts(why_not=(str(e).splitlines() or [""])[0][:200] or type(e).__name__)


def check_facts(facts: AgentFacts) -> CheckResult:
    """Whether canopy said what the agent is made of, and what it said."""
    name = "What it is made of"
    if not facts.asked:
        return CheckResult(name, True, f"canopy could not be asked ({facts.why_not}), so this went by the "
                                       "files here", warn=True)
    code = {agent_facts.GITHUB: f"GitHub ({facts.github_repo})", agent_facts.CANOPY: "kept by canopy"}
    mail = {agent_facts.HOSTED: "kept by canopy", agent_facts.GOOGLE: "Gmail"}
    return CheckResult(name, True, f"code: {code.get(facts.code_host, 'none recorded')}; "
                                   f"mail: {mail.get(facts.mail_kind, 'none')}; "
                                   f"Google account: {'yes' if facts.google_account else 'none'}")


SMOKE_TIMEOUT = 60
SMOKE_TIMEOUT_MAX = 300


#: Arguments that plainly write or send: a check never runs a command that carries one.
SMOKE_WRITES = frozenset({
    "--send", "--apply", "--publish", "--delete", "--fix", "--post", "--commit", "--push", "--deploy", "--write"})
#: How much of the end of a script's stderr is looked at for the exception that ended it.
_STDERR_TAIL = 64 * 1024
_EXCEPTION = re.compile(r"^(?:[A-Za-z_]\w*\.)*([A-Za-z_]\w{0,60}(?:Error|Exception))(?=:|\s*$)")


def check_smoke(repo: Path) -> list[CheckResult]:
    """Run each command the agent declares under `"smoke"` in config/agent.json, once.

    A service that answers does not prove the agent's own script works: the script finds its
    own sign-in and files. Each entry is `{"name", "run": [argv], "timeout"}`; `run` starts with
    a file of the repo (`bin/x`), there is no shell, and the agent's owner picks commands that
    change nothing (one with an argument that plainly writes is not run). One that fails is a
    problem, never a blocker. What a script prints may hold a secret and the report leaves this
    machine, so only the exit code and the exception's type are said."""
    repo = Path(repo).resolve()
    try:
        declared = json.loads((repo / "config" / "agent.json").read_text(encoding="utf-8")).get("smoke") or []
    except (OSError, ValueError, AttributeError):
        return []  # `check_identity` says what is wrong with the file
    rows, seen = [], []
    for item in declared if isinstance(declared, list) else [declared]:
        argv = item.get("run") if isinstance(item, dict) else None
        if argv and argv in seen:
            continue
        seen.append(argv)
        rows.append(_smoke(repo, item))
    return rows


def _smoke(repo: Path, item) -> CheckResult:
    argv = item.get("run") if isinstance(item, dict) else None
    if not (isinstance(argv, list) and argv and all(isinstance(a, str) and a for a in argv)):
        return CheckResult("Own script", False, 'an entry under "smoke" in config/agent.json is not '
                           '{"name": "...", "run": ["bin/x", "--dry-run"], "timeout": 60}')
    said = _sayable(" ".join(argv), "its command")
    name = f"Own script: {_sayable(str(item.get('name') or argv[0])[:100], 'unnamed')}"
    try:
        script = (repo / argv[0]).resolve()
        ours = repo in script.parents and script.is_file()
    except (OSError, ValueError):
        ours = False
    if not ours:
        return CheckResult(name, False, f'"run" must start with a file in the agent\'s repo; '
                                        f'{_sayable(argv[0], "this")} is not one')
    writes = sorted({word.split("=")[0].lower() for arg in argv[1:] for word in arg.split()} & SMOKE_WRITES)
    if writes:
        return CheckResult(name, False, f"`{said}` was not run: {', '.join(writes)} changes something, and a check "
                                        'must not. Declare a command under "smoke" that only reads')
    seconds = _smoke_seconds(item.get("timeout"))
    try:
        code, error = _run_alone([str(script), *argv[1:]], repo, seconds)
    except subprocess.TimeoutExpired:
        return CheckResult(name, False, f"`{said}` did not finish in {seconds:.0f}s")
    except (OSError, ValueError) as e:
        return CheckResult(name, False, f"`{said}` could not start: {getattr(e, 'strerror', None) or type(e).__name__}")
    if code == 0:
        return CheckResult(name, True, f"`{said}` ran")
    return CheckResult(name, False, f"`{said}` exited {code}{f' ({error})' if error else ''}. "
                                    "Run it yourself to see what it says")


def _sayable(text: str, instead: str) -> str:
    """`text`, or `instead` when it holds something shaped like a secret."""
    return instead if secret_kinds(text) else text


def _smoke_seconds(asked) -> float:
    if isinstance(asked, (int, float)) and not isinstance(asked, bool):
        try:
            seconds = float(asked)
        except OverflowError:
            seconds = math.inf
        if math.isfinite(seconds):
            return min(max(seconds, 1), SMOKE_TIMEOUT_MAX)
    return SMOKE_TIMEOUT


def _run_alone(argv: list[str], cwd: Path, seconds: float) -> tuple[int, str]:
    """Run `argv` in a process group of its own: (exit code, the type of the exception that ended it, or "").
    Whatever it started is ended with it when time is up."""
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(argv, cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err,
                                start_new_session=True)
        try:
            code = proc.wait(timeout=seconds)
        except BaseException:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                proc.kill()
            proc.wait()
            raise
        err.seek(max(err.seek(0, os.SEEK_END) - _STDERR_TAIL, 0))
        text = err.read().decode("utf-8", "replace")
    if "Traceback (most recent call last)" not in text:
        return code, ""
    found = [m.group(1) for line in text.splitlines() if (m := _EXCEPTION.match(line))]
    return code, found[-1] if found else ""


def _names_tool(rule: dict, tool: str) -> bool:
    """Whether a rule is about this very tool: a rule with no `tool` or `tool_pattern` applies
    to every call, and says nothing of any."""
    if rule.get("tool") and rule["tool"] != tool:
        return False
    if rule.get("tool_pattern"):
        try:
            return re.search(rule["tool_pattern"], tool) is not None
        except re.error:
            return False
    return bool(rule.get("tool"))


def check_write_tools(repo: Path, facts: AgentFacts) -> CheckResult | None:
    """Advice: tools of connected accounts that change things, which no rail speaks of. The
    owner may well want them free; the check makes that a choice. None when there is nothing
    to say (canopy did not answer, or it has no such tool)."""
    tools = [f"mcp__{server}__{t}" for server, names in sorted((facts.write_tools or {}).items()) for t in names]
    if not tools:
        return None
    name = "Connected tools that change things"
    try:
        cfg = json.loads((Path(repo) / "config" / "gating.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}
    try:
        always = json.loads((Path(_canopy_plugin_dir()) / "agent-core" / "gating-baseline.json")
                            .read_text(encoding="utf-8")).get("always") or []
    except Exception:  # noqa: BLE001 — `check_gating` says when the baseline cannot be read
        always = []
    rules = [*always, *(_baseline_rails(cfg) or []), *(cfg.get("deny") or []), *(cfg.get("approve") or [])]
    bare = [t for t in tools if not any(_names_tool(r, t) for r in rules if isinstance(r, dict))]
    if not bare:
        return CheckResult(name, True, f"{len(tools)} of them, each named by a rule in its gating rails")
    shown = ", ".join(t.removeprefix("mcp__") for t in bare[:6]) + (f" and {len(bare) - 6} more" if len(bare) > 6 else "")
    return CheckResult(name, True, f"it can use {shown} with no rule about them in config/gating.json. If one "
                       'reaches people or cannot be undone, add a `deny` rule with its `tool_pattern` that names the '
                       "way to use it", warn=True)


#: canopy-web reads this row by name (`contacts/coaching_pass.py::CHECK_NAME`).
COACHING = "Coaching"


def check_coaching(repo: Path, facts: AgentFacts) -> CheckResult | None:
    """People opted in to be coached by this agent, and nothing coaches them: no schedule runs
    the pass, or its own settings hold every note. None when it coaches nowhere."""
    if not facts.coaching:
        return None
    if not facts.coaching.get("people_waiting"):
        return CheckResult(COACHING, True, "it may coach, and nobody has opted in yet")
    wrong = [facts.coaching["schedule_problem"]] if facts.coaching.get("schedule_problem") else []
    path = Path(repo) / "config" / "coach.json"
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
        held = settings.get("dry_run", True)  # left out, it holds (`coach_ledger.DEFAULTS`)
        why = 'config/coach.json has "dry_run" on, so every note is held and nothing is recorded'
    except FileNotFoundError:
        held, why = True, "it has no config/coach.json, so every note is held (a new coach starts as a dry run)"
    except (OSError, ValueError, AttributeError):
        held, why = True, "config/coach.json cannot be read, so every note is held"
    if held:
        wrong.append(why)
    if not wrong:
        return CheckResult(COACHING, True, "a schedule runs it and its notes go out")
    return CheckResult(COACHING, False, f"people opted in to its coaching and get none: {'; '.join(wrong)}. Its owner "
                       "decides: finish the setup, or end its coaching role")


READY, PROBLEMS, CANNOT_RUN = "ready", "problems", "cannot_run"


def verdict(results: list[CheckResult]) -> str:
    """Can the agent work here: `ready`, `problems` (it can, and something needs fixing) or
    `cannot_run`."""
    levels = {r.level for r in results}
    return CANNOT_RUN if "blocker" in levels else PROBLEMS if "problem" in levels else READY


def report_body(results: list[CheckResult]) -> dict:
    """The doctor's answer in the shape a readiness check reports (canopy-web `DrillReportIn`)."""
    v = verdict(results)
    worst = [r for r in results if r.level == ("blocker" if v == CANNOT_RUN else "problem")]
    said = "; ".join(f"{r.name}: {r.detail}" for r in worst)
    summary = {READY: "It can work here, and nothing needs fixing.",
               PROBLEMS: f"It can work here. To fix: {said}",
               CANNOT_RUN: f"It cannot work here: {said}"}[v]
    return {"outcome": {READY: "pass", PROBLEMS: "warn", CANNOT_RUN: "fail"}[v], "summary": summary[:8000],
            "checks": [{"name": r.name[:120], "level": r.level, "detail": r.detail[:2000],
                        "owner": r.fixed_by} for r in results[:100]]}


def run_agent_doctor(
    repo: Path,
    *,
    gog_dir: str | None = None,
    runner=subprocess.run,
    client_factory=None,
    registry_path: str | None = None,
    secrets_probe=None,
    facts: AgentFacts | None = None,
    github: bool = False,
    smoke: bool = False,
) -> tuple[list[CheckResult], bool]:
    """Run every check that applies to this agent: (results, whether it can work here).

    ``gog_dir``, ``runner``, ``client_factory`` and ``facts`` are injectable for testing;
    production callers pass nothing and the real dependencies are used. ``github`` also asks
    GitHub what this turn's token may do; ``smoke`` also runs the agent's own declared commands.
    """
    repo = Path(repo)
    client_factory = client_factory or AgentClient
    try:
        slug = resolve_identity(repo)["slug"]
    except (AgentWebError, OSError, ValueError):
        # Its code is not here: nothing else can be looked at, and nothing else matters.
        return [check_identity(repo)[0]], False
    if facts is None:
        facts = facts_for(slug, client_factory=client_factory)
    elif not facts.said_for_check:
        facts = agent_facts.with_check_facts(facts, facts_for(slug, client_factory=client_factory))
    write_tools, coaching = check_write_tools(repo, facts), check_coaching(repo, facts)
    ident_result, identity = check_identity(repo, facts)
    secrets = check_secrets_materialized(repo, declared=facts.secrets)
    upgrades = check_dependency_upgrades(runner=runner)
    upgrades.fixed_by = "machine"
    on_github = check_github(facts) if github else None
    results = [
        check_facts(facts),
        ident_result,
        check_plugin_install(repo, registry_path=registry_path),
        check_required_plugins(repo, registry_path=registry_path),
        check_gating(repo),
        check_hook_wiring(repo),
        check_token_source(repo),
        secrets,
        check_secrets_backend(identity, probe=secrets_probe, written=secrets.ok),
        check_rails_fire(repo),
        *([write_tools] if write_tools else []),
        *([coaching] if coaching else []),
        *(check_smoke(repo) if smoke else []),
        *_gog_checks(identity, facts, gog_dir=gog_dir, runner=runner),
        check_drive_folder(repo, identity, facts),
        *([on_github] if on_github else []),
        check_setup(identity, client_factory=client_factory, facts=facts),
        upgrades,
    ]
    return results, verdict(results) != CANNOT_RUN
