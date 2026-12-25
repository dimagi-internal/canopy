"""Health checks for the canopy plugin install.

Each check is a small, read-only function returning a CheckResult. They
degrade gracefully — an absent file or unreadable JSON reports ``ok=False``
with a human-readable detail rather than raising. ``run_doctor`` composes
them all and reports an overall pass/fail.

Ported from the documented checks in
``plugins/canopy/skills/canopy-doctor/SKILL.md``: hook registration, repo
map, workbench token (presence + permissions), plugin version, the CLI's
install source and version against the canopy marketplace, and on Windows
whether hooks can launch. Network-dependent checks (live workbench API
connectivity, auth-preflight) are intentionally left to the skill launcher so
``canopy doctor`` stays fast, offline, and CI-gateable. The subprocesses it
does run (Homebrew's cached data; on Windows `sh -c "exit 0"` and the hook
interpreter's `-c "import sys"`) are local and under a timeout.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

from orchestrator.paths import CANOPY_DIR


@dataclass
class CheckResult:
    """Result of a single health check.

    ``warn`` is a third, non-gating state: the check ran, found something
    worth saying, but must not fail CI. It exists for conditions we do not
    control and cannot fix on demand — chiefly an upstream tool shipping a
    new release. ``overall_ok`` ignores it by design, so a warn never turns
    somebody else's release into our red build.
    """

    name: str
    ok: bool
    detail: str
    warn: bool = False
    #: `canopy agent doctor` only: a failure the agent cannot work with. Any other failure
    #: is a problem to fix while it keeps working.
    blocks: bool = False
    #: Who fixes it: the `agent`'s owner, whoever looks after the `machine`, or `canopy`.
    fixed_by: str = "agent"

    @property
    def level(self) -> str:
        """`ok`, `advice` (nothing is broken), `problem` or `blocker`."""
        if self.ok:
            return "advice" if self.warn else "ok"
        return "blocker" if self.blocks else "problem"

    def to_dict(self) -> dict:
        return {**asdict(self), "level": self.level}


def _claude_dir(home: Path) -> Path:
    return home / ".claude"


def _registers(data: dict, event: str, script: str) -> bool:
    """True if a hooks mapping registers ``script`` on ``event``.

    ``settings.json`` and a plugin's ``hooks.json`` share this shape. An exec-form hook
    names its script in ``args``, not ``command``, so both are searched.
    """
    entries = data.get("hooks", {}).get(event, [])
    return any(
        script in " ".join([str(h.get("command", ""))] + [str(a) for a in h.get("args") or []])
        for entry in entries
        if isinstance(entry, dict)
        for h in entry.get("hooks", [])
        if isinstance(h, dict)
    )


def _installed_plugin_dir(home: Path) -> Path | None:
    """Install path of the canopy plugin, per installed_plugins.json."""
    f = _claude_dir(home) / "plugins" / "installed_plugins.json"
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    for key, val in data.get("plugins", {}).items():
        if key.split("@")[0] == "canopy":   # not canopy-web@canopy
            entries = val if isinstance(val, list) else [val]
            if entries and isinstance(entries[0], dict):
                path = entries[0].get("installPath")
                if path:
                    return Path(path)
    return None


REPO_MAP_HOOK = "repo_map_capture.py"
LEGACY_CAPTURE_HOOK = "post_tool_use.py"


def check_hook_registered(home: Path | None = None) -> CheckResult:
    """The installed plugin must register the repo-map SessionStart hook.

    The hook is plugin-managed (``plugins/canopy/hooks/hooks.json``). A
    ``~/.claude/settings.json`` PostToolUse entry for the retired
    ``post_tool_use.py`` capture hook is left over from an old setup: it is a
    no-op now, so it only warns, and ``/canopy:setup`` removes it.
    """
    home = home or Path.home()
    name = "Hook registration"

    legacy = ""
    settings = _claude_dir(home) / "settings.json"
    try:
        if _registers(json.loads(settings.read_text(encoding="utf-8")),
                      "PostToolUse", LEGACY_CAPTURE_HOOK):
            legacy = (f"; {settings} still registers the retired {LEGACY_CAPTURE_HOOK} "
                      "hook — run /canopy:setup to remove it")
    except (json.JSONDecodeError, OSError):
        pass

    plugin_dir = _installed_plugin_dir(home)
    if plugin_dir is not None:
        hooks_json = plugin_dir / "hooks" / "hooks.json"
        try:
            if _registers(json.loads(hooks_json.read_text(encoding="utf-8")),
                          "SessionStart", REPO_MAP_HOOK):
                return CheckResult(
                    name, True,
                    f"repo-map hook registered by the canopy plugin ({hooks_json}){legacy}",
                    warn=bool(legacy),
                )
        except (json.JSONDecodeError, OSError):
            pass

    return CheckResult(
        name,
        False,
        f"the canopy plugin does not register the SessionStart {REPO_MAP_HOOK} hook — "
        f"run /canopy:update, or /canopy:setup if canopy is not installed{legacy}",
    )


def check_repo_map(canopy_dir: Path | None = None) -> CheckResult:
    """The repo map should exist and parse as JSON."""
    canopy_dir = canopy_dir or CANOPY_DIR
    repo_map = canopy_dir / "repo-map.json"
    name = "Repo map"
    if not repo_map.exists():
        # NOT a failure. The SessionStart repo-map hook writes this lazily, the first time a
        # session starts inside a git repo that has a GitHub remote — so on a correct fresh install the file
        # legitimately does not exist yet, and it appears on its own. Reporting FAIL sent new
        # operators hunting for a broken install and a fix that does not exist.
        return CheckResult(
            name,
            True,
            "repo-map.json not created yet — the repo-map hook writes it the first time "
            "a session starts inside a git repo with a GitHub remote; nothing to fix",
            warn=True,
        )
    try:
        data = json.loads(repo_map.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        return CheckResult(name, False, f"repo-map.json unreadable: {e}")
    if not isinstance(data, dict):
        return CheckResult(name, False, "repo-map.json is not a JSON object")
    return CheckResult(name, True, f"repo-map.json has {len(data)} project mappings")


def _resolve_token_file(home: Path, canopy_dir: Path) -> Path | None:
    """Mirror the skill's resolution: CLAUDE_PLUGIN_DATA first, then canopy dir."""
    plugin_data = os.environ.get("CLAUDE_PLUGIN_DATA")
    if plugin_data:
        candidate = Path(plugin_data) / "workbench-token"
        if candidate.exists():
            return candidate
    fallback = canopy_dir / "workbench-token"
    if fallback.exists():
        return fallback
    return None


def check_workbench_token(
    home: Path | None = None, canopy_dir: Path | None = None
) -> CheckResult:
    """A canopy-web PAT must be resolvable — from the environment or the file.

    This MUST mirror `canopy_web.resolve_pat()`, which reads CANOPY_WEB_PAT first
    and only then falls back to the token file. Checking for the file alone made
    the doctor stricter than the runtime it reports on: on a headless box (the EC2
    cloud runner) the PAT arrives as an env var, every canopy-web call succeeds,
    and yet the doctor reported the agent BROKEN and told it to run
    `/canopy:setup` — a browser-loopback flow that cannot run there at all.

    CANOPY_TOKEN is accepted too: it is the variable the cloud runner already
    exports into each agent's turn environment.
    """
    home = home or Path.home()
    canopy_dir = canopy_dir or CANOPY_DIR
    name = "Workbench token"

    for var in ("CANOPY_WEB_PAT", "CANOPY_TOKEN"):
        if os.environ.get(var, "").strip():
            return CheckResult(name, True, f"PAT supplied via ${var}")

    token_file = _resolve_token_file(home, canopy_dir)
    if token_file is None:
        return CheckResult(
            name,
            False,
            f"no canopy-web PAT: ${{CANOPY_WEB_PAT}} unset and no workbench-token at "
            f"{canopy_dir / 'workbench-token'} — run /canopy:setup, or set CANOPY_WEB_PAT "
            f"(headless hosts should set it in the environment rather than use the browser flow)",
        )
    try:
        contents = token_file.read_text(encoding="utf-8").strip()
    except OSError as e:
        return CheckResult(name, False, f"could not read {token_file}: {e}")
    if not contents:
        return CheckResult(name, False, f"workbench-token at {token_file} is empty — run /canopy:setup")

    # POSIX mode bits are not a thing on Windows: os.stat there synthesises
    # 0o666 (or 0o444 when read-only) from the archive bit, so `!= "600"` can
    # NEVER pass no matter how tightly the file is actually locked down with
    # icacls. Checking it there reports a false failure and, worse, sends the
    # operator to chmod — which does nothing. Access control on NTFS is an ACL
    # question; this check only has meaning where the mode bits are real.
    if sys.platform == "win32":
        return CheckResult(
            name,
            True,
            f"workbench-token exists ({len(contents)} bytes; POSIX permission bits are not "
            f"meaningful on Windows — restrict it with icacls if it is on a shared machine)",
        )

    perms = oct(token_file.stat().st_mode & 0o777)[2:]
    if perms != "600":
        return CheckResult(
            name,
            False,
            f"workbench-token exists ({len(contents)} bytes) but permissions are {perms} "
            f"(should be 600) — chmod 600 {token_file}",
        )
    return CheckResult(name, True, f"workbench-token exists ({len(contents)} bytes, permissions {perms})")


def check_plugin_version(home: Path | None = None) -> CheckResult:
    """The installed_plugins.json should record an installed canopy version."""
    home = home or Path.home()
    f = _claude_dir(home) / "plugins" / "installed_plugins.json"
    name = "Plugin version"
    if not f.exists():
        return CheckResult(name, False, "installed_plugins.json not found")
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        return CheckResult(name, False, f"installed_plugins.json unreadable: {e}")

    for key, val in data.get("plugins", {}).items():
        if "canopy" in key:
            entries = val if isinstance(val, list) else [val]
            if entries and isinstance(entries[0], dict):
                version = entries[0].get("version", "unknown")
                return CheckResult(name, True, f"canopy {version}")
    return CheckResult(name, False, "no canopy entry in installed_plugins.json")


def _uv_tool_dir(home: Path) -> Path:
    """Where `uv tool install` put canopy, on THIS platform.

    uv does not use one layout everywhere, and hardcoding the POSIX one would
    make doctor report false failures on Windows whose remediation LOOPS: the
    suggested fix is to reinstall, which puts the files back at the same
    (correct) place doctor was not looking, so the check fails again forever.

      UV_TOOL_DIR   explicit override, honoured on every platform
      Windows       %APPDATA%\\uv\\tools      (~/AppData/Roaming/uv/tools)
      otherwise     $XDG_DATA_HOME/uv/tools  (~/.local/share/uv/tools)
    """
    if override := os.environ.get("UV_TOOL_DIR"):
        return Path(override)
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else home / "AppData" / "Roaming"
        return base / "uv" / "tools"
    if xdg := os.environ.get("XDG_DATA_HOME"):
        return Path(xdg) / "uv" / "tools"
    return home / ".local" / "share" / "uv" / "tools"


#: Where a shared cloud machine keeps the one canopy CLI every login runs. The machine's own
#: updater replaces it; a login can neither reinstall it nor should.
SHARED_INSTALL_ROOT = Path("/opt/canopy-shared")


def _shared_install(prefix: str | None = None) -> Path | None:
    """The shared install this process runs from, or None when it runs from anywhere else.

    Asked of the running interpreter, not the disk: a login with its own older per-user
    install on the same machine is still checked against that one."""
    here = Path(prefix or sys.prefix)
    try:
        inside = here.resolve().is_relative_to(SHARED_INSTALL_ROOT.resolve())
    except OSError:
        return None
    return here if inside else None


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) if part.isdigit() else 0 for part in version.split("."))


def _uv_receipt(home: Path) -> Path:
    return _uv_tool_dir(home) / "canopy" / "uv-receipt.toml"


def _canopy_dist_infos(home: Path) -> list[Path]:
    """Installed canopy dist-info dirs, across uv's two site-packages layouts.

    POSIX installs to `lib/python3.x/site-packages`; Windows to `Lib/site-packages`
    with no interpreter-version segment. Globbing only the first found nothing on
    Windows even though the dist-info was present and correct.
    """
    tool_root = _shared_install() or _uv_tool_dir(home) / "canopy"
    found = [
        *tool_root.glob("lib/python*/site-packages/canopy-*.dist-info"),
        *tool_root.glob("Lib/site-packages/canopy-*.dist-info"),
    ]
    # de-duplicate: a case-insensitive filesystem answers both globs with the
    # same real directory, which would otherwise show up twice.
    return sorted({p.resolve(): p for p in found}.values())


MARKETPLACE = "canopy"


def _default_marketplace_clone(home: Path) -> Path:
    return _claude_dir(home) / "plugins" / "marketplaces" / MARKETPLACE


def _marketplace_clone(home: Path) -> Path:
    """Where the canopy marketplace lives, as Claude Code recorded it.

    A GitHub marketplace is cloned to ``~/.claude/plugins/marketplaces/canopy``,
    but a directory marketplace (``claude plugin marketplace add <dir>``) is
    served from that directory, and nothing exists at the default path. Read
    ``known_marketplaces.json`` first; fall back to the default clone path.
    """
    default = _default_marketplace_clone(home)
    known = _claude_dir(home) / "plugins" / "known_marketplaces.json"
    try:
        data = json.loads(known.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default
    entry = data.get(MARKETPLACE) if isinstance(data, dict) else None
    if isinstance(entry, dict):
        location = entry.get("installLocation")
        if not location and isinstance(entry.get("source"), dict):
            location = entry["source"].get("path")
        if isinstance(location, str) and location:
            return Path(location).expanduser()
    return default


def _in_place_plugin_dir(home: Path) -> Path | None:
    """The canopy plugin's directory when Claude Code loads it in place, else None.

    A relative-path plugin in a directory marketplace is not copied to the cache: Claude Code
    loads it from the marketplace folder, whatever ``installPath`` says, so its hooks.json is
    the tracked file in that checkout."""
    known = _claude_dir(home) / "plugins" / "known_marketplaces.json"
    try:
        entry = json.loads(known.read_text(encoding="utf-8")).get(MARKETPLACE)
    except (OSError, ValueError, AttributeError):
        return None
    if not (isinstance(entry, dict) and isinstance(entry.get("source"), dict)
            and entry["source"].get("source") == "directory"):
        return None
    clone = _marketplace_clone(home)
    try:
        manifest = json.loads((clone / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    for plugin in manifest.get("plugins", []) if isinstance(manifest, dict) else []:
        if isinstance(plugin, dict) and plugin.get("name") == "canopy":
            source = plugin.get("source")
            if isinstance(source, str) and source.startswith("./"):
                return clone / source[2:]
    return None


CLI_REMEDY = (
    "uv tool install --reinstall --force ~/.claude/plugins/marketplaces/canopy"
)


def _cli_remedy(home: Path, marketplace: Path) -> str:
    """The reinstall command, pointed at wherever the marketplace really lives."""
    if marketplace == _default_marketplace_clone(home):
        return CLI_REMEDY
    return f'uv tool install --reinstall --force "{marketplace}"'


def _receipt_source_dir(home: Path) -> tuple[Path | None, str | None]:
    """Return (source directory the canopy CLI was installed from, error)."""
    receipt = _uv_receipt(home)
    if not receipt.exists():
        return None, f"no uv receipt at {receipt} — canopy CLI not installed via `uv tool`"
    try:
        import tomllib

        data = tomllib.loads(receipt.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return None, f"could not read {receipt}: {e}"
    for req in data.get("tool", {}).get("requirements", []):
        if isinstance(req, dict) and req.get("directory"):
            return Path(req["directory"]), None
    return None, f"{receipt} records no directory requirement (installed from a index/VCS?)"


def check_cli_install_source(home: Path | None = None) -> CheckResult:
    """The `canopy` CLI must be installed from the canopy marketplace.

    canopy is dual-surface: the plugin ships via the marketplace cache, but the
    CLI is a separate `uv tool install`. Installing it from anywhere else (say a
    dev checkout) couples the CLI to whatever branch happens to be checked out
    there, so it serves code the plugin was not built from. The marketplace is
    the GitHub clone, or the registered directory of a directory marketplace —
    which is a checkout by design, and then the plugin itself is served from it,
    so the two stay in step.
    """
    home = home or Path.home()
    name = "CLI install source"
    if shared := _shared_install():
        return CheckResult(name, True, f"this machine's shared install ({shared}), kept current by its updater")
    expected = _marketplace_clone(home)
    remedy = _cli_remedy(home, expected)
    source, err = _receipt_source_dir(home)
    if err is not None:
        return CheckResult(name, False, f"{err} — run: {remedy}")

    try:
        matches = source.resolve() == expected.resolve()
    except OSError:
        matches = source == expected
    if not matches:
        return CheckResult(
            name,
            False,
            f"canopy CLI installed from {source}, not the canopy marketplace "
            f"({expected}), so it drifts from the plugin it serves. Fix: {remedy}",
        )
    return CheckResult(name, True, f"installed from {expected}")


def check_cli_version_sync(home: Path | None = None) -> CheckResult:
    """The installed CLI version must match the canopy marketplace's VERSION.

    Catches the other half of the same failure: installed from the right place,
    but never re-installed after the clone was pulled, so `canopy <verb>` runs
    older code than the plugin that calls it.
    """
    home = home or Path.home()
    name = "CLI version sync"
    marketplace = _marketplace_clone(home)
    remedy = _cli_remedy(home, marketplace)

    clone_version_file = marketplace / "VERSION"
    if not clone_version_file.is_file():
        return CheckResult(name, False, f"{clone_version_file} not found — run /canopy:setup")
    try:
        clone_version = clone_version_file.read_text(encoding="utf-8").strip()
    except OSError as e:
        return CheckResult(name, False, f"could not read {clone_version_file}: {e}")

    tool_lib = _uv_tool_dir(home) / "canopy"
    dist_infos = _canopy_dist_infos(home)
    if not dist_infos:
        return CheckResult(
            name, False, f"no installed canopy dist-info under {tool_lib} — run: {remedy}"
        )
    # canopy-0.2.342.dist-info -> 0.2.342
    installed = dist_infos[-1].name[len("canopy-"):-len(".dist-info")]

    if _shared_install():
        # Updated on its own clock, so it may briefly lead or trail the plugin, and nobody here
        # can reinstall it: trailing is worth saying, not a failure.
        behind = _version_key(installed) < _version_key(clone_version)
        return CheckResult(
            name, True,
            f"shared CLI {installed}, marketplace {clone_version}"
            + (": the machine's updater has not caught up yet" if behind else ""),
            warn=behind,
        )

    if installed != clone_version:
        return CheckResult(
            name,
            False,
            f"CLI is {installed} but the marketplace ({marketplace}) is {clone_version} — "
            f"the plugin calls a CLI older than itself. Fix: {remedy}",
        )
    return CheckResult(name, True, f"CLI {installed} matches the marketplace ({marketplace})")


def _sh_works() -> bool:
    """Whether `sh` starts here. Mirror of fleet_session_start_update.py's; keep them in step.

    Searches absolute PATH entries only: on Windows a bare which() also finds an sh.exe planted
    in the current directory. `sh` must start a child process, as python.sh does: an MSYS sh
    can start yet fail every fork (0xC0000142). A timeout is retried once before it counts."""
    path = os.pathsep.join(d for d in os.environ.get("PATH", "").split(os.pathsep) if os.path.isabs(d))
    sh = shutil.which("sh", path=path)
    if not sh:
        return False
    probe = [sh, "-c", '"$1" -c "" && echo canopy-sh-ok', "sh", sys.executable]
    for _ in range(2):
        try:
            proc = subprocess.run(probe, capture_output=True, text=True, timeout=10)
            return proc.returncode == 0 and "canopy-sh-ok" in proc.stdout
        except subprocess.TimeoutExpired:
            continue
        except (OSError, subprocess.SubprocessError):
            return False
    return False


def _runs(argv: list[str]) -> bool:
    try:
        return subprocess.run(argv, capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _hook_entries(data: dict) -> list[dict]:
    out = []
    for groups in (data.get("hooks") or {}).values() if isinstance(data.get("hooks"), dict) else []:
        for group in groups if isinstance(groups, list) else []:
            hooks = group.get("hooks") if isinstance(group, dict) else None
            out += [h for h in (hooks if isinstance(hooks, list) else []) if isinstance(h, dict)]
    return out


def _ps_quote(path: Path) -> str:
    """A PowerShell single-quoted literal: nothing in it ($, `) expands when pasted."""
    return "'" + str(path).replace("'", "''") + "'"


#: Present in an installed fleet_session_start_update.py that has `--exec-form`
#: (pinned by tests/hooks/test_windows_exec_form.py).
EXEC_FORM_MARKER = "def _exec_form_from_argv("


def _exec_form_fix(home: Path, plugin: Path) -> str:
    """The sh-free fix, run from PowerShell: rewrite the installed version's hooks to exec form.

    An installed version older than ``--exec-form`` cannot do that itself; then the fix is the
    marketplace's own ``--sync-cache``, which installs the marketplace version and rewrites it."""
    script = plugin / "hooks" / "fleet_session_start_update.py"
    try:
        current = EXEC_FORM_MARKER in script.read_text(encoding="utf-8")
    except OSError:
        current = False
    if current:
        return f"fix from PowerShell: py -3 {_ps_quote(script)} --exec-form"
    clone = _marketplace_clone(home)
    try:
        version = (clone / "VERSION").read_text(encoding="utf-8").strip() or "<version>"
    except OSError:
        version = "<version>"
    newer = clone / "plugins" / "canopy" / "hooks" / "fleet_session_start_update.py"
    return ("the installed version predates --exec-form, so pull the canopy marketplace, then fix "
            f"from PowerShell: py -3 {_ps_quote(newer)} --sync-cache --clone {_ps_quote(clone)} "
            f"--version {version}")


def _parse_exec_line(line: str) -> tuple[list[str], list[str]] | None:
    """(interpreter argv, the .py paths) from an exec-form line, or None if it is not one.

    Reads back what fleet_session_start_update.py's exec_line writes:
    ``if exist <launcher> <interpreter> [-3] <launcher> [--guard] <script> [args]``."""
    tokens = line.split(" ")
    if tokens[:2] != ["if", "exist"] or len(tokens) < 5:
        return None
    launcher, rest = tokens[2], tokens[3:]
    if launcher not in rest:
        return None
    interp = rest[: rest.index(launcher)]
    if not interp:
        return None
    return interp, [t for t in tokens[3:] if t.lower().endswith(".py")]


def check_hook_launch(home: Path | None = None, platform: str | None = None,
                      sh_works=None, runs=None) -> CheckResult:
    """On Windows, every installed canopy hook must have a way to start.

    hooks.json launches hooks through ``sh``; a box without a working ``sh`` runs
    none of them, silently. There the fleet updater installs hooks.json in
    ``cmd.exe`` exec form (see fleet_session_start_update.py) with an interpreter
    chosen once. This fails when hooks are on an ``sh`` that does not run (all or
    some of them); when the exec-form interpreter does not run, or the launcher
    is gone (cmd then exits non-blocking: every rail off); or when a script a hook
    names is gone (a missing guard blocks every tool call).
    """
    home = home or Path.home()
    name = "Hook launch"
    if (platform or sys.platform) != "win32":
        return CheckResult(name, True, "not Windows — hooks launch through sh")
    sh_works, runs = sh_works or _sh_works, runs or _runs
    in_place = _in_place_plugin_dir(home)
    plugin = in_place or _installed_plugin_dir(home)
    try:
        data = json.loads((plugin / "hooks" / "hooks.json").read_text(encoding="utf-8")) if plugin else None
    except (OSError, ValueError):
        data = None
    if not isinstance(data, dict):
        return CheckResult(name, False, f"canopy hooks.json not found or unreadable under {plugin} — run /canopy:update")
    # The updater rewrites the cached copy, which an in-place plugin never reads, and leaves the
    # checkout's tracked hooks.json alone: there the fix is an install Claude Code copies.
    fix = (f"canopy loads in place from {in_place} (a directory marketplace), so Claude Code reads "
           "that checkout's tracked hooks.json, which the updater does not rewrite: install canopy "
           "from its GitHub marketplace, which Claude Code copies to the plugin cache"
           ) if in_place else _exec_form_fix(home, plugin)
    hooks = _hook_entries(data)
    exec_form = [h for h in hooks if isinstance(h.get("args"), list) and h["args"][:2] == ["/d", "/c"]]
    on_sh = len(hooks) - len(exec_form)
    if on_sh and not sh_works():
        some = "no canopy hook runs (every rail is off)" if not exec_form else f"{on_sh} hooks do not run"
        return CheckResult(name, False, f"hooks launch through sh, which does not run here, so {some} — {fix}")
    if not exec_form:
        return CheckResult(name, True, "hooks launch through sh, which runs here")
    interpreters, missing = set(), set()
    for h in exec_form:
        parsed = _parse_exec_line(str(h["args"][-1]))
        if parsed is None:
            return CheckResult(name, False, f"a hook's exec-form line is not one canopy writes: {h['args'][-1]} — {fix}")
        interp, scripts = parsed
        interpreters.add(tuple(interp))
        if not Path(str(h.get("command", ""))).is_file():
            missing.add(str(h.get("command")))
        missing.update(s for s in scripts if not Path(s).is_file())
    found = ", ".join(sorted(" ".join(i) for i in interpreters))
    dead = sorted(" ".join(i) for i in interpreters if not i or not runs([*i, "-c", "import sys"]))
    if dead:
        return CheckResult(name, False, f"hooks run {', '.join(dead)}, which does not run, so no canopy hook runs — {fix}")
    if missing:
        return CheckResult(name, False, f"hooks name {', '.join(sorted(missing))}, which is gone, so those hooks do not run (or, for a guard, block every tool call) — {fix}")
    return CheckResult(name, True, f"{len(exec_form)} hooks in exec form via {found}")


# Third-party CLIs canopy shells out to, by Homebrew formula name. Drift here
# is invisible until something silently lacks a verb: the fleet ran gogcli
# 0.12.0 against an upstream 0.38.1 for months, and the missing Docs
# batch-update verb read as a permissions problem instead of a stale install.
_EXTERNAL_TOOLS = {
    "gogcli": "gog — Google Workspace access (Gmail/Calendar/Drive/Docs/Sheets)",
    "gh": "gh — GitHub CLI (PRs, CI, issues)",
}


def check_external_tools(runner=None) -> CheckResult:
    """Warn when a third-party CLI canopy depends on has a newer release.

    Warn-only, never fail: a new upstream release is not a broken install, and
    ``canopy doctor`` gates CI. Deliberately reads Homebrew's *cached* API data
    (``HOMEBREW_NO_AUTO_UPDATE``) and times out, to honour this module's
    fast-and-offline contract.

    Degrades loudly rather than quietly. ``brew outdated`` exits non-zero with
    an EMPTY stdout and the reason only on stderr, so parsing stdout alone
    would either raise on the empty string or -- worse -- report "everything
    current" having checked nothing. Any failure to look is reported as such.
    """
    name = "External tool versions"
    runner = runner or _brew_outdated

    try:
        code, out, err = runner()
    except FileNotFoundError:
        return CheckResult(name, True, "brew not installed — skipping version check", warn=True)
    except Exception as e:  # subprocess timeout, OSError, ...
        return CheckResult(name, True, f"could not run brew outdated: {e}", warn=True)

    if not out.strip():
        reason = err.strip().splitlines()[0] if err.strip() else f"exit {code}, no output"
        return CheckResult(name, True, f"could not check tool versions: {reason}", warn=True)

    try:
        formulae = json.loads(out).get("formulae", [])
    except (ValueError, AttributeError) as e:
        return CheckResult(name, True, f"could not parse brew outdated: {e}", warn=True)

    stale = []
    for f in formulae:
        formula = f.get("name", "")
        if formula not in _EXTERNAL_TOOLS:
            continue
        installed = ", ".join(f.get("installed_versions") or ["?"])
        current = f.get("current_version", "?")
        stale.append(f"{formula} {installed} -> {current}")

    if not stale:
        return CheckResult(name, True, f"{len(_EXTERNAL_TOOLS)} tracked tools up to date")

    return CheckResult(
        name,
        True,
        f"update available: {'; '.join(sorted(stale))} — run: brew upgrade {' '.join(sorted(f.split()[0] for f in stale))}",
        warn=True,
    )


def _brew_outdated() -> tuple[int, str, str]:
    """Run ``brew outdated`` against cached data, returning (code, stdout, stderr)."""
    env = {**os.environ, "HOMEBREW_NO_AUTO_UPDATE": "1"}
    p = subprocess.run(
        ["brew", "outdated", "--json=v2"],
        capture_output=True, text=True, timeout=20, env=env,
    )
    return p.returncode, p.stdout, p.stderr


# Order matters for display: registration → state → auth → CLI deploy.
_CHECKS = (
    check_hook_registered,
    check_repo_map,
    check_workbench_token,
    check_plugin_version,
    check_cli_install_source,
    check_cli_version_sync,
    check_hook_launch,
    check_external_tools,
)


def run_doctor(
    home: Path | None = None, canopy_dir: Path | None = None
) -> tuple[list[CheckResult], bool]:
    """Run every check and return (results, overall_ok).

    ``home`` and ``canopy_dir`` are injectable for testing; production callers
    pass nothing and the real paths are used.
    """
    home = home or Path.home()
    canopy_dir = canopy_dir or CANOPY_DIR

    results = [
        check_hook_registered(home=home),
        check_repo_map(canopy_dir=canopy_dir),
        check_workbench_token(home=home, canopy_dir=canopy_dir),
        check_plugin_version(home=home),
        check_cli_install_source(home=home),
        check_cli_version_sync(home=home),
        check_hook_launch(home=home),
        check_external_tools(),
    ]
    overall_ok = all(r.ok for r in results)
    return results, overall_ok
