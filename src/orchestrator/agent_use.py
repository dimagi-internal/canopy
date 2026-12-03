"""`canopy agent use <slug>` — use an agent yourself, in Claude Code, on this computer.

There are two ways to run an agent (docs/running-an-agent.md):

1. **Use it yourself in Claude Code** — no runner needed. Run this command once on your
   computer; then a Claude Code session in the project starts the agent's turn.
2. **Let it run on its own** — a runner: your own Mac's runner app (set Private, it does
   only your work) or a fleet cloud box.

This module is way 1, in ONE idempotent command. Each step is checked, fixed when canopy
can fix it, and otherwise reported as NEEDS YOU with the exact URL, command or person:

  signed in        your canopy-web token works (`GET /api/me/`)
  agent            you can see the agent (`GET /api/agents/<slug>/`)
  this computer    registered for local use (`local_cli.register_this_computer`; canopy-web
                   calls the record a "private runner" — an internal word, never shown)
  secrets          the agent's secrets live in its canopy vault
  device key       canopy vault opens only on an approved device key (`canopy vault device`)
  vault access     this device holds a grant of the agent's zero-knowledge vault key
  licence          your licence to use the agent locally (`GET /api/agents/<slug>/licenses`)
  <provider>       one per credential a person delegated to the agent (their GitHub token):
                   only the machines that run it get it, so here you use your own account —
                   for GitHub, checked with `gh auth status`
  plugin           the agent's plugin is installed (`<plugin>@canopy-agents`); a STORED
                   agent (repo hosted by canopy-web) is first cloned into
                   ~/.canopy/agents/<slug> and installed from that dir (`definition` step; docs/architecture/stored-agents.md)
  this project     sessions in --dir use the agent (`$CANOPY_AGENT`)
  env              the agent's env synced from its vault (`canopy cred sync`'s path)
  google login     the agent's Google login in gog — OAuth client file, token, account
                   mapping, one Gmail call (`agent_bootstrap.Bootstrapper.google_login`);
                   skipped for an agent whose mail canopy-web hosts

and ends with one line: start a session and run `/<plugin>:turn`, or the NEEDS YOU list.

Everything that touches the world goes through `Deps`, so every branch is testable with
fakes (tests/test_agent_use.py). Nothing here prints a secret.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

OK, DONE, NEEDS, SKIP = "ok", "done", "NEEDS YOU", "skip"
CATALOG = "canopy-agents"


@dataclass
class Step:
    name: str
    status: str
    detail: str
    #: For NEEDS YOU: the one thing to do (a URL, a command, a person).
    fix: str = ""


@dataclass
class UseReport:
    slug: str
    directory: str
    plugin: str = ""
    steps: list[Step] = field(default_factory=list)
    #: This computer's device key waits for its person's passkey approval at this link.
    approve_url: str = ""

    @property
    def needs(self) -> list[Step]:
        return [s for s in self.steps if s.status == NEEDS]

    def add(self, name: str, status: str, detail: str, fix: str = "") -> Step:
        step = Step(name, status, detail, fix)
        self.steps.append(step)
        return step

    def end_line(self) -> str:
        if not self.needs:
            return (f"Start a new Claude Code session in {self.directory} and run "
                    f"/{self.plugin or self.slug}:turn")
        lines = ["NEEDS YOU:"]
        lines += [f"  - {s.name}: {s.fix or s.detail}" for s in self.needs]
        lines.append(f"Then run `canopy agent use {self.slug}` again.")
        return "\n".join(lines)

    def render(self) -> str:
        width = max([len(s.name) for s in self.steps] + [12])
        tag = {OK: "ok", DONE: "done", NEEDS: "NEEDS YOU", SKIP: "skip"}
        lines = [f"  [{tag.get(s.status, s.status):<9}] {s.name.ljust(width)}  {s.detail}"
                 for s in self.steps]
        return "\n".join(lines + ["", self.end_line()])

    def as_dict(self) -> dict:
        return {"agent": self.slug, "dir": self.directory, "plugin": self.plugin,
                "ready": not self.needs,
                "steps": [s.__dict__ for s in self.steps], "next": self.end_line()}


@dataclass
class Deps:
    """The world, injectable. Defaults are built by `real_deps()`."""
    base_url: Callable[[], str]
    web: Callable[..., object]                       # (method, path) -> body; raises
    read_registration: Callable[[], dict]
    register_computer: Callable[[], dict]
    access: Callable[[str], dict]                    # cred_cli.fetch_access
    device_status: Callable[[], dict]                # device_key.read_status
    machine_runner_id: Callable[[], str]
    enroll_device: Callable[[str], dict]             # runner_id -> status
    refresh_device: Callable[[str], dict]            # runner_id -> status
    zk_status: Callable[[str], dict]                 # vault_zk_cli.run_status
    installed_plugins: Callable[[], Optional[set]]
    known_marketplaces: Callable[[], set]
    install_plugin: Callable[[str], tuple]           # plugin -> (ok, last line)
    set_session_agent: Callable[[str, str], bool]
    sync_env: Callable[[str], str]
    #: slug -> [{name, why}]: the sealed values the last env sync left out on this device.
    sealed_skipped: Callable[[str], list] = field(default=lambda slug: [])
    #: The GitHub account this computer's `gh` is signed in as, or "".
    github_login: Callable[[], str] = field(default=lambda: "")
    #: Is the agent catalog declared in user settings WITH its headersHelper? Without it
    #: Claude Code fetches the catalog with no token and every update/install 401s.
    catalog_declared: Callable[[], bool] = field(default=lambda: True)
    #: slug -> {"repo_error": str, "hosted": str (the hosted-mail note, "" if not),
    #: "gog": bool (gog on PATH), "install": str (how to install gog on this OS)}.
    google_check: Callable[[str], dict] = field(
        default=lambda slug: {"repo_error": "", "hosted": "", "gog": True, "install": ""})
    #: slug -> {"ok", "imported", "wrote_client", "summary", "notes"}: the Google login
    #: put in place (`Bootstrapper.google_login`). Raises on an unexpected failure.
    google_login: Callable[[str], dict] = field(
        default=lambda slug: {"ok": True, "imported": False, "wrote_client": False,
                              "summary": "present", "notes": []})
    #: A STORED agent (no repo): (slug, dest) -> the materialize JSON dict; raises.
    materialize: Callable[[str, Path], dict] = field(
        default=lambda slug, dest: (_ for _ in ()).throw(RuntimeError("no materializer")))
    #: (plugin, marketplace name, dir) -> (ok, last line): install a directory marketplace.
    install_dir_plugin: Callable[[str, str, Path], tuple] = field(
        default=lambda plugin, mkt, path: (False, "no installer"))
    #: Where a stored agent is materialized on this computer.
    stored_dir: Callable[[str], Path] = field(
        default=lambda slug: Path.home() / ".canopy" / "agents" / slug)


def _first_line(e: BaseException) -> str:
    text = str(e).strip()
    return (text.splitlines()[0] if text else type(e).__name__)[:300]


def _is_denied(e: BaseException) -> bool:
    text = str(e)
    return any(f"-> {c}" in text or f" {c}:" in text for c in ("403", "404"))


def _owner(agent: dict) -> str:
    o = agent.get("owner")
    if isinstance(o, dict):
        return str(o.get("email") or o.get("name") or "")
    return str(agent.get("owner_email") or o or "")


def run(slug: str, directory: str, deps: Deps) -> UseReport:
    directory = str(Path(directory).expanduser().resolve())
    rep = UseReport(slug=slug, directory=directory)
    base = deps.base_url().rstrip("/")
    page = f"{base}/agents/{slug}"

    # 1. signed in ────────────────────────────────────────────────────────────────
    try:
        me = deps.web("GET", "/api/me/") or {}
    except Exception as e:  # noqa: BLE001 — every failure here is "not signed in"
        rep.add("signed in", NEEDS, f"no working canopy-web sign-in here ({_first_line(e)})",
                "run /canopy:setup in Claude Code (it signs you in to canopy-web in the browser)")
        return rep
    my_email = str(me.get("email") or "")
    my_id = str(me.get("id") or me.get("user_id") or "")
    rep.add("signed in", OK, f"as {my_email or 'you'} on {base}")

    # 2. the agent ────────────────────────────────────────────────────────────────
    try:
        agent = deps.web("GET", f"/api/agents/{slug}/") or {}
    except Exception as e:  # noqa: BLE001
        if _is_denied(e):
            rep.add("agent", NEEDS, f"you cannot see agent '{slug}' on {base}",
                    f"ask a workspace admin to add you to {slug}'s workspace (or check the slug)")
        else:
            rep.add("agent", NEEDS, f"could not read agent '{slug}' ({_first_line(e)})",
                    "check your connection to canopy-web, then re-run")
        return rep
    plugin = str(((agent.get("plugin") or {}) if isinstance(agent.get("plugin"), dict) else {})
                 .get("name") or slug)
    rep.plugin = plugin
    owner = _owner(agent)
    ask = f"{owner} (its owner)" if owner else f"an admin of {slug}"
    ws = agent.get("workspace")
    ws = ws.get("slug") if isinstance(ws, dict) else ws
    rep.add("agent", OK, f"{agent.get('name') or slug}" + (f" in workspace {ws}" if ws else ""))

    # 3. this computer ────────────────────────────────────────────────────────────
    reg = deps.read_registration()
    if reg and not reg.get("runner_id") and not deps.machine_runner_id():
        # Registering is idempotent; a newer canopy-web answers with the computer's own
        # runner id (a "computer" runner: private, never claims), which its device key
        # enrolls against. Ask again so an older registration picks it up.
        try:
            reg = deps.register_computer() or reg
        except Exception:  # noqa: BLE001 — the old registration still stands
            pass
    if reg:
        rep.add("this computer", OK, f"registered for local use as '{reg.get('name')}'")
    else:
        try:
            reg = deps.register_computer()
            rep.add("this computer", DONE, f"registered for local use as '{reg.get('name')}'")
        except Exception as e:  # noqa: BLE001
            rep.add("this computer", NEEDS, f"could not register this computer ({_first_line(e)})",
                    "re-run once canopy-web is reachable")

    # 4. where the secrets live ───────────────────────────────────────────────────
    access = deps.access(slug) or {}
    via = access.get("via")
    is_admin = via in ("admin", "runner")
    _canopy_vault_steps(rep, slug, deps, access, page=page, ask=ask, my_id=my_id,
                        is_admin=is_admin)

    # 5. licence ──────────────────────────────────────────────────────────────────
    if is_admin:
        rep.add("licence", OK, f"you are an admin of {slug} — no licence needed")
    else:
        _licence_step(rep, slug, deps, page=page, ask=ask, my_email=my_email, my_id=my_id)

    # 5b. what you bring yourself ─────────────────────────────────────────────────
    _own_account_steps(rep, slug, deps, access.get("delegated_withheld") or [])

    # 6. plugin ───────────────────────────────────────────────────────────────────
    definition = agent.get("definition") if isinstance(agent.get("definition"), dict) else {}
    if definition.get("source") == "stored":
        _stored_plugin_step(rep, slug, plugin, deps, ask=ask)
    else:
        _plugin_step(rep, plugin, deps)

    # 7. this project ─────────────────────────────────────────────────────────────
    try:
        changed = deps.set_session_agent(slug, directory)
        rep.add("this project", DONE if changed else OK,
                f"sessions in {directory} use {slug} ($CANOPY_AGENT)")
    except Exception as e:  # noqa: BLE001
        rep.add("this project", NEEDS, f"could not set $CANOPY_AGENT ({_first_line(e)})",
                f"add {{\"env\": {{\"CANOPY_AGENT\": \"{slug}\"}}}} to "
                f"{directory}/.claude/settings.local.json")

    # 8. env ──────────────────────────────────────────────────────────────────────
    _env_step(rep, slug, deps, may_resolve=bool(access.get("may_resolve")))

    # 9. google login ─────────────────────────────────────────────────────────────
    _google_step(rep, slug, deps, may_resolve=bool(access.get("may_resolve")),
                 is_admin=is_admin, ask=ask, page=page)
    return rep


#: How long `canopy agent use` waits, by default, for this computer's approval.
WAIT_FOR_APPROVAL = 600.0
#: How often it re-reads the device key's status while waiting.
WAIT_POLL = 5.0


def run_and_wait(slug: str, directory: str, deps: Deps, *, wait: float = WAIT_FOR_APPROVAL,
                 poll: float = WAIT_POLL, say: Callable[[str], None] = print,
                 sleep: Optional[Callable[[float], None]] = None,
                 clock: Optional[Callable[[], float]] = None) -> UseReport:
    """`run`, and when this computer's device key waits for its person's approval, show the
    link and wait for it (up to ``wait`` seconds), then check everything again — so the
    first session never starts on a machine that cannot open the agent's secrets. The
    approval is the person's own passkey; on a vault they hold a copy of, the same touch
    hands this machine the vault key."""
    import time

    sleep = sleep or time.sleep
    clock = clock or time.monotonic
    rep = run(slug, directory, deps)
    if not rep.approve_url or wait <= 0:
        return rep
    say(f"Approve this computer with your passkey: {rep.approve_url}\n"
        f"Waiting for the approval (up to {int(wait // 60) or 1} min; Ctrl-C to stop and re-run later)…")
    deadline = clock() + wait
    while clock() < deadline:
        sleep(poll)
        try:
            st = deps.device_status() or {}
            runner_id = (st.get("runner") or deps.machine_runner_id()
                         or str(deps.read_registration().get("runner_id") or ""))
            st = (deps.refresh_device(runner_id) or st) if runner_id else st
        except Exception:  # noqa: BLE001 — a blip while waiting: keep waiting
            continue
        if st.get("status") == "active" and not st.get("ecdh_waiting"):
            say("Approved — checking everything again.")
            return run(slug, directory, deps)
    say("Not approved yet.")
    return rep


def _canopy_vault_steps(rep: UseReport, slug: str, deps: Deps, access: dict, *, page: str,
                        ask: str, my_id: str, is_admin: bool) -> None:
    zk: Optional[dict] = None
    zk_err: Optional[BaseException] = None
    try:
        zk = deps.zk_status(slug)
    except Exception as e:  # noqa: BLE001 — a non-admin may not read the vault state
        zk_err = e
    if zk is not None and zk.get("enabled"):
        rep.add("secrets", OK, f"canopy vault (zero-knowledge, kv {zk.get('kv')})")
    elif zk is not None:
        rep.add("secrets", OK, "canopy vault (canopy-web holds the values)")
    else:
        rep.add("secrets", OK, "canopy vault")

    # device key ───────────────────────────────────────────────────────────────
    if zk is not None and not zk.get("enabled"):
        rep.add("device key", SKIP, "not needed (the values are not zero-knowledge)")
        rep.add("vault access", OK, "nothing to grant (not zero-knowledge)")
        return
    st = deps.device_status() or {}
    device_ok = False
    # The runner app's id (~/.canopy/runner.json), else this computer's own runner id from
    # its registration (canopy-web gives a computer with no runner app one, for its key).
    runner_id = (st.get("runner") or deps.machine_runner_id()
                 or str(deps.read_registration().get("runner_id") or ""))
    if st.get("jkt") and st.get("status") == "pending" and runner_id:
        try:
            st = deps.refresh_device(runner_id) or st
        except Exception:  # noqa: BLE001 — the cached status is still an answer
            pass
    if not st.get("jkt") or not st.get("id"):
        if not runner_id:
            rep.add("device key", NEEDS,
                    "this computer can't hold a vault key yet — canopy-web update pending "
                    "(registering it for local use returned no runner id to enroll a "
                    "device key against)",
                    "this computer can't hold a vault key yet — canopy-web update pending; "
                    "re-run `canopy agent use` after it ships")
        else:
            try:
                st = deps.enroll_device(runner_id) or {}
                if st.get("status") == "active":
                    device_ok = True
                    rep.add("device key", DONE, f"enrolled ({st.get('kind') or 'key'}, active)")
                else:
                    rep.approve_url = st.get("approve_url") or page
                    rep.add("device key", NEEDS, "enrolled; waiting for approval",
                            f"approve it with your passkey: {rep.approve_url}")
            except Exception as e:  # noqa: BLE001
                rep.add("device key", NEEDS, f"could not enroll ({_first_line(e)})",
                        "`canopy vault device --enroll`")
    elif st.get("status") in ("active", "pending") and not st.get("ecdh_jkt"):
        # Enrolled with no ECDH key — a TPM that would not make one, before the software
        # fallback. No vault key can be wrapped to it, so "Grant pending" never lists it.
        # Enrolling again is idempotent for the signing key and adds the ECDH key, which
        # then waits for its owner's approval.
        try:
            st = deps.enroll_device(runner_id) or st
        except Exception as e:  # noqa: BLE001
            rep.add("device key", NEEDS,
                    f"this computer's key can't receive a vault grant, and adding one failed "
                    f"({_first_line(e)})", "`canopy vault device --enroll`, then approve it")
        else:
            if st.get("ecdh_jkt"):
                rep.approve_url = st.get("approve_url") or page
                rep.add("device key", NEEDS,
                        "added the key a vault grant is sealed to; waiting for approval",
                        f"approve it with your passkey: {rep.approve_url}")
            else:
                rep.add("device key", NEEDS,
                        f"this computer's key can't receive a vault grant "
                        f"({st.get('ecdh_note') or 'no ECDH key'})",
                        "`canopy vault device --reenroll --kind software`, then approve it")
    elif st.get("status") == "active":
        device_ok = True
        rep.add("device key", OK, f"{st.get('kind') or 'key'} {str(st['jkt'])[:12]}…, approved")
    elif st.get("status") == "pending":
        rep.approve_url = st.get("approve_url") or page
        rep.add("device key", NEEDS, "enrolled; waiting for approval",
                f"approve it with your passkey: {rep.approve_url}")
    else:
        rep.add("device key", NEEDS, f"this computer's device key is '{st.get('status')}'",
                "`canopy vault device --reenroll`, then approve it")

    # vault access ─────────────────────────────────────────────────────────────
    if zk is None:
        if zk_err is not None and _is_denied(zk_err) and not device_ok:
            rep.add("vault access", SKIP,
                    f"only an admin of {slug} can see which devices hold a grant — "
                    + _grant_next(slug, deps, page=page, ask=ask,
                                  first="once the device key above is approved, "))
        elif zk_err is not None and _is_denied(zk_err):
            rep.add("vault access", SKIP,
                    f"only an admin of {slug} can see which devices hold a grant — if your "
                    f"first session says this device has none: "
                    + _grant_next(slug, deps, page=page, ask=ask))
        else:
            rep.add("vault access", SKIP, f"could not read {slug}'s vault state "
                                          f"({_first_line(zk_err) if zk_err else 'no answer'})")
        return
    if str(zk.get("kv")) == "0":
        rep.add("vault access", OK, "zero-knowledge from birth (kv 0): each value is sealed to "
                                    "every approved device as it is set")
        return
    pending = zk.get("pending") or []
    if str(zk.get("this_device") or "").startswith("holds a wrap"):
        detail = f"this device holds a grant (kv {zk.get('kv')})"
        if pending:
            detail += (f"; {len(pending)} other device(s)/people wait for one — grant them: "
                       f"`canopy vault zk grant --agent {slug}`")
        rep.add("vault access", OK, detail)
        return
    i_hold_member_wrap = bool(my_id) and any(
        w.get("kind") == "member" and str(w.get("target")) == my_id for w in zk.get("wraps") or [])
    if i_hold_member_wrap:
        who = "press Grant pending on " + page + " (you hold a grant; your passkey unlocks it)"
        if not device_ok:
            who = "once the device key is approved, " + who
    else:
        who = _grant_next(slug, deps, page=page, ask=ask,
                          first="" if device_ok else "once the device key is approved, ")
    rep.add("vault access", NEEDS, "this device holds no grant of the vault key yet", who)


def _grant_next(slug: str, deps: Deps, *, page: str, ask: str, first: str = "") -> str:
    """What happens next for a device with no grant, from who canopy-web says can pass the
    key on (`GET /api/agents/<slug>/vault/members` → `holders`). A keeper grants a device
    its person approved by itself, and the vault's admins are emailed if none has in 15
    minutes — so a named person is asked only when nothing and nobody would be told."""
    try:
        holders = (deps.web("GET", f"/api/agents/{slug}/vault/members") or {}).get("holders") or {}
    except Exception:  # noqa: BLE001 — an older canopy-web, or no answer: ask a person
        holders = {}
    keepers = [str(k) for k in holders.get("keepers") or []]
    admins = [str(p) for p in holders.get("people") or []]
    if holders.get("has_key") is False:
        # Nobody holds a vault key yet (an agent born zero-knowledge, kv 0): there is no
        # grant to pass on, so "press Grant pending" sends a teammate to ask for a button
        # that does nothing. The one real step is creating the key, once.
        return (f"{first}{slug} has no vault key yet, so there is no grant to pass on and "
                f"nothing to press on {page} — {ask} creates the key once, from a machine "
                f"already approved for {slug}: `canopy vault zk enable --agent {slug}`; after "
                f"that a keeper grants this device by itself — re-run `canopy agent use {slug}`")
    if keepers:
        return (f"{first}nothing to do: a keeper ({', '.join(keepers)}) passes {slug}'s key to this "
                f"device by itself within a couple of minutes while online, and {slug}'s admins are "
                f"emailed if none has in 15 minutes — then re-run `canopy agent use {slug}`")
    if admins:
        return (f"{first}no keeper passes {slug}'s key on by itself, so an admin who holds it "
                f"grants it ({', '.join(admins)}, emailed after 15 minutes) — re-run "
                f"`canopy agent use {slug}` once they have")
    return f"{first}ask {ask} to press Grant pending on {page}"


def _licence_step(rep: UseReport, slug: str, deps: Deps, *, page: str, ask: str,
                  my_email: str, my_id: str) -> None:
    try:
        rows = deps.web("GET", f"/api/agents/{slug}/licenses") or []
    except Exception as e:  # noqa: BLE001
        rep.add("licence", SKIP, f"could not read licences ({_first_line(e)})")
        return
    if isinstance(rows, dict):
        rows = rows.get("items") or rows.get("results") or []
    mine = next((r for r in rows if isinstance(r, dict) and (
        (my_id and str(r.get("user_id")) == my_id)
        or (my_email and str(r.get("email") or "").lower() == my_email.lower()))), None)
    if mine is None:
        rep.add("licence", OK, f"requested automatically when your first session opens — "
                               f"granted at once if {slug}'s caller list gives you the whole "
                               f"agent, otherwise an admin approves it on {page}")
    elif mine.get("status") == "active":
        rep.add("licence", OK, "active" + (f" ({mine['basis']})" if mine.get("basis") else ""))
    elif mine.get("status") == "requested":
        rep.add("licence", NEEDS, "requested, not approved yet",
                f"ask {ask} to approve your licence on {page}")
    else:
        by = mine.get("revoked_by_email")
        rep.add("licence", NEEDS, "revoked" + (f" by {by}" if by else ""),
                f"ask {ask} to restore your licence on {page}")


PROVIDER_NAMES = {"github": "GitHub", "salesforce": "Salesforce", "anthropic": "Claude"}


def _own_account_steps(rep: UseReport, slug: str, deps: Deps, withheld: list) -> None:
    """A credential a person delegated to the agent (their own GitHub token, given to it)
    goes only to the machines that run it — never to you here. So on this computer the
    agent acts as YOUR account for it: say so, and check you have one."""
    for w in withheld:
        provider = str(w.get("provider") or "")
        name = PROVIDER_NAMES.get(provider, provider or str(w.get("name") or "credential"))
        whose = str(w.get("delegated_by_email") or "someone")
        mine_not_theirs = (f"{slug}'s {name} token is {whose}'s and is not given to you; "
                           f"here {slug} acts as your own {name} account")
        if provider != "github":
            rep.add(name, OK, mine_not_theirs)
            continue
        try:
            login = deps.github_login()
        except Exception:  # noqa: BLE001 — no gh, a timeout: the same as not signed in
            login = ""
        if login:
            rep.add(name, OK, f"{mine_not_theirs} (@{login}): pushes and pull requests go out as you")
        else:
            rep.add(name, NEEDS, f"{mine_not_theirs}, and this computer has no GitHub sign-in",
                    "run `gh auth login` with an account that can push to the repos you will work on")


def _plugin_step(rep: UseReport, plugin: str, deps: Deps) -> None:
    line = f"/plugin install {plugin}@{CATALOG}"
    try:
        known = deps.known_marketplaces()
    except Exception:  # noqa: BLE001
        known = set()
    # Known by name is not set up: only the user-settings declaration carries the
    # headersHelper, and without it every fetch of the catalog goes out with no token (401).
    # Checked before "installed" too, because an installed plugin from an undeclared catalog
    # never updates.
    if CATALOG in known and not deps.catalog_declared():
        rep.add("plugin", NEEDS,
                f"your agent catalog ({CATALOG}) is registered without its sign-in helper, so "
                f"Claude Code fetches it with no token and updates fail with HTTP 401",
                f"run `canopy agents connect` in a terminal, then restart Claude Code and "
                f"re-run this")
        return
    installed = deps.installed_plugins()
    if installed is not None and plugin in installed:
        rep.add("plugin", OK, f"{plugin} installed")
        return
    if CATALOG not in known:
        rep.add("plugin", NEEDS, f"{plugin} is not installed and your agent catalog is not set up",
                f"run /canopy:setup in Claude Code, then `{line}`")
        return
    try:
        ok, last = deps.install_plugin(plugin)
    except Exception as e:  # noqa: BLE001 — no `claude` on PATH, a timeout
        ok, last = False, _first_line(e)
    if ok:
        rep.add("plugin", DONE, f"installed {plugin}@{CATALOG}")
    else:
        rep.add("plugin", NEEDS, f"could not install {plugin} ({last or 'no output'})",
                f"run `{line}` in Claude Code (it needs your GitHub read access to "
                f"{plugin}'s repo)")


def _stored_plugin_step(rep: UseReport, slug: str, plugin: str, deps: Deps, *, ask: str) -> None:
    """A STORED agent's repo is hosted by canopy-web and it is not in the canopy-agents
    catalog: clone its live revision into ~/.canopy/agents/<slug> (`materialize`, with your
    token on each git command only) and install that dir as a directory marketplace. The
    fleet updater then keeps it current (`canopy agent sync`)."""
    dest = Path(deps.stored_dir(slug))
    try:
        out = deps.materialize(slug, dest) or {}
    except Exception as e:  # noqa: BLE001
        rep.add("definition", NEEDS, f"could not materialize {slug}'s definition "
                                     f"({_first_line(e)})",
                f"re-run `canopy agent use {slug}`; if it keeps failing, ask {ask}")
        rep.add("plugin", SKIP, "after definition")
        return
    rep.add("definition", DONE if out.get("changed") else OK,
            f"revision {out.get('revision')} at {dest} (stored in canopy-web)")
    try:
        import json as _json
        mname = _json.loads((dest / ".claude-plugin" / "marketplace.json")
                            .read_text(encoding="utf-8")).get("name") or slug
    except (OSError, ValueError, AttributeError):
        mname = slug
    try:
        ok, last = deps.install_dir_plugin(plugin, mname, dest)
    except Exception as e:  # noqa: BLE001 — no `claude` on PATH, a timeout
        ok, last = False, _first_line(e)
    if ok:
        rep.add("plugin", DONE if last else OK, last or f"{plugin}@{mname} installed from {dest}")
    else:
        rep.add("plugin", NEEDS, f"could not install {plugin} from {dest} ({last or 'no output'})",
                f"run `claude plugin marketplace add {dest}` then "
                f"`claude plugin install {plugin}@{mname}`")


def _env_step(rep: UseReport, slug: str, deps: Deps, *, may_resolve: bool) -> None:
    blocked = [s.name for s in rep.needs if s.name in ("device key", "vault access", "licence")]
    if blocked:
        rep.add("env", SKIP, f"after {', '.join(blocked)}")
        return
    if not may_resolve:
        rep.add("env", OK, "synced from canopy vault when each session starts "
                           "(inside your local turn)")
        return
    try:
        what = deps.sync_env(slug)
    except Exception as e:  # noqa: BLE001
        rep.add("env", NEEDS, f"could not sync from canopy vault ({_first_line(e)})",
                f"`canopy cred refresh --agent {slug}` once the steps above are done")
        return
    changed = what.startswith("re-injected")
    rep.add("env", DONE if changed else OK, f"~/.{slug}/.env from canopy vault ({what})")
    # A value sealed to other devices before this one existed is left out, not a failure:
    # most people never use it. Name it and its price; nobody is asked to act for it.
    for skip in deps.sealed_skipped(slug) or []:
        rep.add(f"env {skip.get('name')}", SKIP, str(skip.get("why") or "sealed to other devices"))


def _google_step(rep: UseReport, slug: str, deps: Deps, *, may_resolve: bool, is_admin: bool,
                 ask: str, page: str) -> None:
    """The agent's Google login on this computer: what `canopy agent bootstrap` does for an
    admin, so the agent's first Gmail or Drive call (gog, `canopy cred google-token`) works.

    Without this step a licensee's turn on a fresh laptop dies on its first
    `gog gmail search` ("OAuth client credentials missing … credentials-canopy.json"), and
    the fix it would print is `canopy agent bootstrap`, an admin's command. The agent acts on
    Google as itself. A licence holder reads its login only inside
    their own local turn, so for them the session's start does the import
    (`canopy agent google-login --if-needed`, hooks/agent_session_start.py) and this step says so.
    No fix here ever says `gog login <agent mailbox>` or "Connect Google": a
    licence holder can do neither."""
    blocked = [s.name for s in rep.needs
               if s.name in ("device key", "vault access", "licence", "plugin")]
    if blocked:
        rep.add("google login", SKIP, f"after {', '.join(blocked)}")
        return
    try:
        chk = deps.google_check(slug) or {}
    except Exception as e:  # noqa: BLE001
        rep.add("google login", NEEDS, f"could not read {slug}'s Google identity ({_first_line(e)})",
                f"re-run `canopy agent use {slug}`")
        return
    if chk.get("repo_error"):
        rep.add("google login", NEEDS, f"{slug}'s plugin is not readable here ({chk['repo_error']})",
                f"install it: `/plugin install {rep.plugin or slug}@{CATALOG}`, then re-run")
        return
    if chk.get("hosted"):
        rep.add("google login", SKIP, f"not needed: {chk['hosted']}")
        return
    if not chk.get("gog"):
        rep.add("google login", NEEDS, f"gog (the Google CLI {slug} uses for Gmail and Drive) "
                                       "is not installed",
                f"install gog: {chk.get('install') or 'see https://github.com/openclaw/gogcli'}")
        return
    if not may_resolve:
        rep.add("google login", OK, f"imported when your first session starts (inside your local "
                                    f"turn — canopy-web gives a licence holder {slug}'s Google "
                                    f"login only then)")
        return
    try:
        res = deps.google_login(slug) or {}
    except Exception as e:  # noqa: BLE001
        res = {"ok": False, "summary": _first_line(e), "notes": []}
    if res.get("ok"):
        done = res.get("imported") or res.get("wrote_client")
        rep.add("google login", DONE if done else OK, str(res.get("summary") or "present"))
        return
    notes = [str(n) for n in res.get("notes") or []]
    detail = notes[0] if notes else str(res.get("summary") or "failed")
    fix = ("; ".join(notes) if is_admin and notes
           else f"ask {ask} to check {slug}'s Google mailbox on {page}, then re-run "
                f"`canopy agent use {slug}`")
    rep.add("google login", NEEDS, detail[:300], fix)


# ──────────────────────────────────────────────────────────────────────────────
# the real world
# ──────────────────────────────────────────────────────────────────────────────

def real_deps() -> Deps:
    import subprocess

    from orchestrator import canopy_web, cred_cli, device_key, local_cli, workspace_cli
    from orchestrator.agent_doctor import installed_plugin_names
    from orchestrator.runner_pin import _machine_runner_id

    def web(method, path, body=None):
        return canopy_web.call(method, path, body, token=local_cli.person_token())

    def dev_call(method, path, body):
        return canopy_web.call(method, path, body, token=local_cli.person_token())

    def zk_status(slug):
        from orchestrator import vault_zk_cli
        return vault_zk_cli.run_status(
            vault_zk_cli.ZkVault(slug, token=local_cli.person_token()))

    def sync_env(slug):
        return cred_cli.sync_env(slug, ttl=0)

    return Deps(
        base_url=lambda: canopy_web.resolve_base_url(None),
        web=web,
        read_registration=local_cli.read_private_runner,
        register_computer=lambda: local_cli.register_this_computer(),
        access=lambda slug: cred_cli.fetch_access(slug, refresh=True),
        device_status=device_key.read_status,
        machine_runner_id=_machine_runner_id,
        enroll_device=lambda rid: device_key.enroll(runner_id=rid, call=dev_call,
                                                    owner_token=local_cli.person_token()),
        refresh_device=lambda rid: device_key.refresh(runner_id=rid, call=dev_call),
        zk_status=zk_status,
        installed_plugins=installed_plugin_names,
        known_marketplaces=lambda: workspace_cli._known(subprocess.run),
        catalog_declared=workspace_cli.catalog_declared,
        install_plugin=lambda p: workspace_cli.install_plugins(CATALOG, [p], subprocess.run)[0][1:],
        set_session_agent=local_cli.set_session_agent,
        sync_env=sync_env,
        sealed_skipped=cred_cli.sealed_skipped,
        github_login=_gh_login,
        google_check=_google_check,
        google_login=_google_login,
        materialize=_materialize,
        install_dir_plugin=_install_dir_plugin,
    )


def _materialize(slug: str, dest: Path) -> dict:
    from orchestrator import local_cli
    from orchestrator.agent_materialize import materialize
    return materialize(slug, dest, token=local_cli.person_token())


def _install_dir_plugin(plugin: str, mkt: str, path: Path) -> tuple:
    """(ok, what was done — "" when nothing). `claude plugin marketplace add <dir>` +
    `install <plugin>@<mkt>`; an installed one is refreshed from the dir's HEAD with the
    canopy plugin's fleet updater (the one copy path)."""
    import subprocess

    from orchestrator.agent_prepare import canopy_fleet_updater

    def claude(*args, timeout=600):
        r = subprocess.run(["claude", "plugin", *args], capture_output=True, text=True,
                           timeout=timeout)
        return r.returncode, (r.stdout or ""), (r.stderr or r.stdout or "").strip()

    rc, listed, _ = claude("marketplace", "list", timeout=120)
    if mkt not in listed.split():
        rc, _, err = claude("marketplace", "add", str(path))
        if rc != 0:
            return False, f"marketplace add: {err.splitlines()[-1] if err else rc}"
    rc, installed, _ = claude("list", timeout=120)
    if f"{plugin}@{mkt}" in installed:
        updater = canopy_fleet_updater(Path.home())
        if updater is None:
            return True, ""
        r = subprocess.run(["python3", str(updater), "--refresh", plugin, "--clone", str(path)],
                           capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            return False, f"refresh: {(r.stdout or r.stderr).strip()[:200]}"
        return True, "" if "up-to-date" in (r.stdout or "") else f"refreshed {plugin}@{mkt}"
    rc, _, err = claude("install", f"{plugin}@{mkt}")
    if rc != 0:
        return False, f"install: {err.splitlines()[-1] if err else rc}"
    return True, f"installed {plugin}@{mkt} from {path}"


def _google_check(slug: str) -> dict:
    import shutil

    from orchestrator.agent_bootstrap import hosted_identity
    from orchestrator.agent_email import (AgentEmailError, find_agent_repo, gog_install_hint,
                                          hosted_only_note)
    try:
        repo = find_agent_repo(slug)
    except AgentEmailError as e:
        return {"repo_error": _first_line(e)}
    hosted = hosted_identity(repo)
    return {"repo_error": "", "hosted": hosted_only_note(hosted) if hosted else "",
            "gog": bool(shutil.which("gog")), "install": gog_install_hint()}


def _google_login(slug: str) -> dict:
    """`Bootstrapper.google_login` — the same code `canopy agent bootstrap` runs."""
    from orchestrator.agent_bootstrap import Bootstrapper
    from orchestrator.agent_email import find_agent_repo

    import sys

    # Its one heads-up (the macOS Keychain dialog) goes to stderr: --json owns stdout.
    boot = Bootstrapper(echo=lambda m: print(m, file=sys.stderr))
    rep = boot.google_login(slug, find_agent_repo(slug))
    wrote = any(n.startswith("token: wrote ") for n in rep.notes)
    return {"ok": rep.ok, "imported": rep.token.endswith("(imported)"), "wrote_client": wrote,
            "summary": f"{rep.token}, gmail {rep.gmail}", "notes": list(rep.notes)}


def _gh_login() -> str:
    """Who `gh` is signed in as here, or "" (no gh, not signed in)."""
    import subprocess

    try:
        res = subprocess.run(["gh", "api", "user", "-q", ".login"], capture_output=True, text=True,
                             timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return res.stdout.strip() if res.returncode == 0 else ""
