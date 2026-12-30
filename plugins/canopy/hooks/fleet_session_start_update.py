#!/usr/bin/env python3
"""Fleet session-start auto-updater — canopy's whole-fleet self-heal hook.

canopy is installed user-scope alongside every fleet agent (eva, hal, ada,
echo, ace, …), so a canopy SessionStart hook fires on EVERY Claude Code
session across all projects. This script uses that reach to keep the whole
fleet's *installed plugin cache* in lock-step with each repo's `main`.

Why this exists: fleet agents run from a versioned plugin cache
(`~/.claude/plugins/cache/<p>/<p>/<version>/`), NOT their repo. Merging a PR to
an agent's `main` changes the repo but does nothing to the running harness
(interactive sessions AND cron turns) until the plugin is re-installed. There
was no auto-update, so installs froze for days.

Design — SHA-driven, and it does the update itself:
  * Detection keys on the git commit SHA (installed `gitCommitSha` vs
    `origin/main`), NOT the manifest version. A SHA advances on EVERY merge, so
    this is immune to the "skill changed but version wasn't bumped" failure mode
    that makes a version-keyed `claude plugin update` a silent no-op.
  * It PERFORMS the update the way the `canopy:update` / `chrome-sales:update`
    skills do by hand — git-pull the marketplace clone, mirror the plugin source
    into a version-keyed cache dir, `npm install` if needed, then patch
    `installed_plugins.json`. Because the sync + registry-patch is done here
    (not delegated to the version-keyed CLI), self-heal does NOT depend on the
    version having bumped. The bump-on-merge CI (issue piece B) rides on top
    only to keep the human-facing version label + `claude plugin list` honest.

Blast radius is high (runs on every session everywhere), so this is built to be
inert and invisible on the happy path:
  * Registered `async: true` — the harness backgrounds it; it never blocks or
    slows session startup.
  * A non-blocking lock means concurrent sessions don't stack into a git storm.
  * Every subprocess is timeout-bounded; every error is swallowed and logged.
  * It emits NOTHING on stdout (no context injection / no per-session noise);
    one line per run goes to ~/.claude/canopy/fleet-update.log.

It also keeps the `canopy` CLI (the engine most hooks shell out to — `canopy local`,
`canopy agent`, credential reads) at the plugin's version: canopy ships as a plugin AND
a `uv tool` CLI, and a plugin update alone left a machine running new hooks against an
old engine. When `canopy --version` is BEHIND the canopy marketplace clone it reinstalls
from that clone (see refresh_cli). The canopy runner app does the same on a timer
(canopy-web `cli_refresh`), but a person who only uses an agent in their own Claude Code
has no runner app — this hook is the one thing that runs there. Opt out of just this
step with CANOPY_CLI_REFRESH=0 (the runner's switch too).

`--refresh <name> --clone <path>` does one plugin synchronously: it installs the clone's HEAD
now (no fetch), for a caller that has just pulled the clone and is about to start a session on
it — a cloud runner claiming a turn, or `canopy agent prepare`. See refresh_plugin.

Where the plugin registry cannot be written (a session on a cloud runner) it tries nothing and logs
one line: the runner updates that machine itself, outside the session.

Opt out per machine (any one):
  * env  CANOPY_FLEET_AUTOUPDATE=0   (also: false / no / off)
  * touch ~/.claude/canopy/fleet-autoupdate-disabled

Tuning envs:
  * CANOPY_FLEET_UPDATE_PLUGINS   comma list — updates EXACTLY these plugin
                                  names instead of auto-discovering the fleet.
  * CANOPY_FLEET_UPDATE_EXCLUDE   comma list — drop these names from the fleet.
  * CANOPY_FLEET_UPDATE_MIN_INTERVAL  seconds — skip if a run finished more
                                  recently than this (default 0 = every session).

stdlib only — this runs under whatever `python3` the harness has (no PyYAML,
no `orchestrator` package on sys.path from a plugin-cache hook).
"""

from __future__ import annotations

import copy
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

# ── paths & config ──────────────────────────────────────────────────────────

HOME = Path(os.path.expanduser("~"))
PLUGINS_DIR = HOME / ".claude" / "plugins"
REGISTRY = PLUGINS_DIR / "installed_plugins.json"
MARKETPLACES = PLUGINS_DIR / "known_marketplaces.json"
CANOPY_DIR = HOME / ".claude" / "canopy"
LOCK_FILE = CANOPY_DIR / "fleet-update.lock"
LOG_FILE = CANOPY_DIR / "fleet-update.log"
STAMP_FILE = CANOPY_DIR / "fleet-update.stamp"
DISABLE_FILE = CANOPY_DIR / "fleet-autoupdate-disabled"

FETCH_TIMEOUT = 60
PULL_TIMEOUT = 60
NPM_TIMEOUT = 180
# `--ignore-scripts`: this install runs on every operator's machine for every new plugin version,
# so a compromised transitive dependency's install/postinstall script would run as the operator.
# Nothing the fleet's plugins load needs one: esbuild (via tsx) and sharp both fall back to their
# prebuilt optional-dependency binaries. `npm install`, not `npm ci`: it still follows the shipped
# lockfile, but keeps the node_modules a same-version swap carries over and does not fail hard
# when a plugin's lock has drifted from its package.json.
NPM_INSTALL = ["npm", "install", "--ignore-scripts", "--no-audit", "--no-fund"]


def _falsey(val: str) -> bool:
    return val.strip().lower() in {"0", "false", "no", "off", ""}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _env_list(name: str) -> list[str]:
    raw = os.environ.get(name, "")
    return [p.strip() for p in raw.split(",") if p.strip()]


def run(cmd: list[str], timeout: int, cwd: str | None = None):
    """Run a command; return (rc, stdout, stderr). Never raises."""
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s"
    except (OSError, ValueError) as exc:
        return 1, "", str(exc)


def load_json(path: Path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


# ── fleet discovery ─────────────────────────────────────────────────────────


def is_fleet_plugin(name: str, install_path: str) -> bool:
    """canopy itself, plus any factory-stamped agent (ships config/agent.json)."""
    if name == "canopy":
        return True
    try:
        return (Path(install_path) / "config" / "agent.json").is_file()
    except OSError:
        return False


def discover_fleet(registry: dict, marketplaces: dict) -> list[dict]:
    """Resolve the fleet into a list of update targets.

    Honors CANOPY_FLEET_UPDATE_PLUGINS (explicit allowlist) and
    CANOPY_FLEET_UPDATE_EXCLUDE (denylist) over the auto-detected set.
    """
    only = set(_env_list("CANOPY_FLEET_UPDATE_PLUGINS"))
    exclude = set(_env_list("CANOPY_FLEET_UPDATE_EXCLUDE"))

    plugins = (registry or {}).get("plugins", {})
    targets: list[dict] = []
    for key, entries in plugins.items():
        if not entries:
            continue
        entry = entries[0]
        # key is "<name>@<marketplace>"
        name, _, mkt = key.rpartition("@")
        if not name:
            name, mkt = mkt, key  # no '@' — degenerate; keep name
        install_path = entry.get("installPath", "")

        wanted = name in only if only else is_fleet_plugin(name, install_path)
        if not wanted or name in exclude:
            continue

        mkt_entry = (marketplaces or {}).get(mkt, {})
        clone = mkt_entry.get("installLocation") or str(
            PLUGINS_DIR / "marketplaces" / mkt
        )
        targets.append(
            {
                "key": key,
                "name": name,
                "marketplace": mkt,
                "install_path": install_path,
                "version": entry.get("version", "unknown"),
                "sha": entry.get("gitCommitSha", ""),
                "clone": clone,
            }
        )
    targets.sort(key=lambda t: t["name"])
    return targets


# ── update one plugin ───────────────────────────────────────────────────────


def _default_branch(clone: str) -> str:
    rc, out, _ = run(
        ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"], 10, cwd=clone
    )
    if rc == 0 and out.startswith("origin/"):
        return out.split("/", 1)[1]
    return "main"


# ── release channel ─────────────────────────────────────────────────────────
#
# A repo can publish a `fleet-stable` tag (canopy's `.github/workflows/fleet-stable.yml`
# advances it to the newest main commit whose required checks passed and that has soaked on the `main` channel). The
# fleet follows the tag; a canary machine follows `main` with CANOPY_FLEET_CHANNEL=main or a
# `main` line in ~/.claude/canopy/fleet-channel. A repo without the tag is followed at main.

STABLE_TAG = "fleet-stable"
CHANNEL_FILE = CANOPY_DIR / "fleet-channel"


def fleet_channel() -> str:
    val = os.environ.get("CANOPY_FLEET_CHANNEL", "").strip().lower()
    if not val:
        try:
            val = CHANNEL_FILE.read_text(encoding="utf-8").strip().lower()
        except OSError:
            val = ""
    return "main" if val == "main" else "stable"


def _is_ancestor(clone: str, older: str, newer: str) -> bool:
    if not older or not newer:
        return False
    rc, _, _ = run(["git", "merge-base", "--is-ancestor", older, newer], 15, cwd=clone)
    return rc == 0


def off_release_branch(clone: str, head: str = "") -> str:
    """"" when `clone`'s HEAD (or `head`) is on origin/<default branch>, else why not.

    `--refresh` and the CLI reinstall install the clone as it stands, without fetching or
    moving it. A clone left on a PR branch (`gh pr checkout`, a hand edit) would otherwise put
    unreviewed hooks into the plugin cache, where every later session on the box runs them. So
    both install only what has landed on the remote default branch. No such ref counts as off."""
    if not head:
        rc, head, err = run(["git", "rev-parse", "HEAD"], 10, cwd=clone)
        if rc != 0 or not head:
            return f"rev-parse HEAD: {err or rc}"
    ref = f"origin/{_default_branch(clone)}"
    if not _is_ancestor(clone, head, ref):
        return f"HEAD {head[:8]} is not on {ref}; refusing to install a commit that has not landed"
    return ""


def target_ref(clone: str, branch: str) -> str:
    """The ref this machine should run: the repo's fleet-stable tag, else origin/<branch>.

    The tag is honoured only while it points into main's history, so a stray tag can never
    send the fleet somewhere main has not been."""
    main_ref = f"origin/{branch}"
    if fleet_channel() == "main":
        return main_ref
    rc, _, _ = run(["git", "fetch", "--quiet", "--force", "origin",
                    f"+refs/tags/{STABLE_TAG}:refs/tags/{STABLE_TAG}"], FETCH_TIMEOUT, cwd=clone)
    if rc != 0:
        return main_ref                      # no tag published: follow main, as before
    rc, tag_sha, _ = run(["git", "rev-parse", f"{STABLE_TAG}^{{commit}}"], 10, cwd=clone)
    if rc != 0 or not _is_ancestor(clone, tag_sha, main_ref):
        return main_ref
    return f"refs/tags/{STABLE_TAG}"


def _current_branch(clone: str) -> str:
    rc, out, _ = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], 10, cwd=clone)
    return out if rc == 0 else ""


def _dirty(clone: str) -> bool:
    """Uncommitted changes to TRACKED files. Untracked junk (stray node_modules,
    a scratch file) is ignored — it is not work anyone can lose."""
    rc, out, _ = run(
        ["git", "status", "--porcelain", "--untracked-files=no"], 15, cwd=clone
    )
    return rc == 0 and bool(out.strip())


def ensure_on_branch(clone: str, branch: str) -> str:
    """Put the clone on `branch` before anything resets it. "" ok, else an error.

    `git reset --hard origin/<branch>` rewrites whatever ref HEAD points at, not
    the ref named in the argument. So when the clone sits on a feature branch —
    which happens, despite the clone being documented as never-a-workspace; the
    canopy one was found on `ddd/preflight-applies-scroll` — the
    reset silently moved THAT branch to main's tip. Those commits survived only
    because they had been pushed.

    Two cases, deliberately different:
      * parked and clean  → switch to `branch`, leaving the parked ref where it is.
      * parked and dirty  → refuse. The clone has been repurposed as a workspace,
        and switching would strand the work while the reset destroys it. A logged
        error a human can act on beats a silent deletion.

    A dirty clone already ON `branch` is left alone to reset as before: that is
    the mirror contract this hook has always had, and blocking there would freeze
    fleet updates over a stray edit to a file that is meant to be overwritten.
    """
    current = _current_branch(clone)
    if current == branch:
        return ""
    where = current or "detached HEAD"
    if _dirty(clone):
        return (f"clone parked on '{where}' with uncommitted changes — refusing to "
                f"switch to {branch} (that would strand the branch and destroy the edit)")
    rc, _, err = run(["git", "checkout", branch], PULL_TIMEOUT, cwd=clone)
    if rc != 0:
        first = (err.splitlines() or [""])[0]
        return f"clone parked on '{where}', cannot switch to {branch}: {first or rc}"
    return ""


def _plugin_source(clone: str, name: str):
    """The plugin's `source` from the clone's marketplace.json (default './'): a path in the
    clone, or a dict when the plugin lives in another repo (`{"source": "url", "url": …}`)."""
    mp = load_json(Path(clone) / ".claude-plugin" / "marketplace.json")
    if isinstance(mp, dict):
        for plug in mp.get("plugins", []):
            if isinstance(plug, dict) and plug.get("name") == name:
                return plug.get("source", "./") or "./"
    return "./"


def _remote_source(clone: str, name: str) -> str:
    """'' when the plugin is a path in `clone`; else what its remote source is. Such a clone
    holds only the marketplace, so there is nothing in it to copy into the cache."""
    src = _plugin_source(clone, name)
    if not isinstance(src, dict):
        return ""
    return f"{src.get('source') or 'remote'} {src.get('url') or src.get('repo') or ''}".strip()


def _plugin_source_subdir(clone: str, name: str) -> str:
    """The plugin's path in the clone. A remote source has none: callers check
    `_remote_source` first, and this refuses one by name rather than as a TypeError."""
    src = _plugin_source(clone, name)
    if isinstance(src, dict):
        raise ValueError(f"{name}'s marketplace source is remote ({_remote_source(clone, name)}), "
                         f"not a path in {clone}")
    return src


def _read_version(plugin_dir: Path) -> str:
    data = load_json(plugin_dir / ".claude-plugin" / "plugin.json")
    if isinstance(data, dict) and data.get("version"):
        return str(data["version"])
    return ""


def _install_version(plugin_dir: Path, sha: str) -> str:
    """The version label an install of `sha` goes under.

    plugin.json's `version` when it has one. A plugin whose plugin.json carries no
    `version` (chrome-sales keeps its version in marketplace.json) is labelled the way
    Claude Code labels it: the commit's first 12 hex characters. Refusing it instead
    froze such a plugin at whatever `claude plugin install` first put down.
    """
    return _read_version(plugin_dir) or (sha or "")[:12]


# ── runtime bundle (repo-root code shipped alongside the plugin) ────────────
#
# Some plugins (canopy) keep their executable runtime at the REPO root, outside
# the plugin source subdir, so a plain plugin sync would strand it. Such a
# plugin declares `.claude-plugin/runtime.json`:
#   {"dest": "runtime", "paths": ["src", "scripts", "evals", "pyproject.toml"]}
# and we mirror each listed clone-root path into <cache>/<dest>/ after the
# plugin sync. Skills resolve the bundle via scripts/canopy-runtime.sh, so the
# runtime a skill executes is version-locked to the installed plugin.


#: Paths (relative to the mirrored source) that are never plugin content.
EPHEMERAL_PATHS = frozenset({".claude/worktrees"})


def mirror_tree(src: Path, dest: Path, *, exclude: set[str], delete: bool = False) -> str:
    """Copy `src` into `dest`, in pure Python (an rsync-style mirror).

    WHY NOT rsync: it does not exist on Windows, and this hook runs on EVERY Claude Code
    session, so shelling out would fail the fleet self-updater every time on a Windows
    machine. The agent would stay frozen on whatever plugin version it was installed with,
    and the only visible symptom would be `canopy doctor` reporting the CLI and the
    marketplace clone drifting apart.

    Semantics: `exclude` matches a path COMPONENT (like `--exclude=node_modules`), and
    `delete=True` behaves like `--delete`, removing entries in dest that are not in src — except the ones we deliberately preserve
    (`.venv`/`uv.lock`, which uv materializes and a same-version resync must not thrash).

    Never copied, whatever `exclude` says: Claude Code's ephemeral worktrees
    (`.claude/worktrees/`, relative to `src`), and a symlink whose target is gone. An agent's
    directory marketplace IS its working clone, so a subagent's worktree there is a whole stale
    checkout, and following one dangling `node_modules` link inside it raises ENOENT and
    aborts the whole build, so the plugin never moves.

    Returns "" on success, else an error string — matching the callers' contract.
    """
    PRESERVE = {".venv", "uv.lock"}
    src_root = Path(src)

    def _never(path: Path) -> bool:
        if path.is_symlink() and not path.exists():
            return True                                   # dangling: nothing to copy
        try:
            rel = path.relative_to(src_root).as_posix()
        except ValueError:
            return False
        return rel in EPHEMERAL_PATHS

    def _skip(name: str) -> bool:
        return name in exclude

    def _ignore(dirpath: str, names: list[str]) -> set[str]:
        return {n for n in names if _skip(n) or _never(Path(dirpath) / n)}

    try:
        if delete and dest.is_dir():
            keep = {p.name for p in src.iterdir()} | PRESERVE | exclude
            for existing in dest.iterdir():
                if existing.name in keep:
                    continue
                if existing.is_dir() and not existing.is_symlink():
                    shutil.rmtree(existing, ignore_errors=True)
                else:
                    existing.unlink(missing_ok=True)

        for item in src.iterdir():
            if _skip(item.name) or _never(item):
                continue
            target = dest / item.name
            if item.is_dir() and not item.is_symlink():
                shutil.copytree(
                    item, target,
                    ignore=_ignore,
                    dirs_exist_ok=True,
                )
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, target)
    except (OSError, shutil.Error) as exc:
        return f"copy {src} -> {dest}: {exc}"
    return ""


def _runtime_manifest(plugin_dir: Path) -> dict | None:
    data = load_json(plugin_dir / ".claude-plugin" / "runtime.json")
    if not isinstance(data, dict) or not isinstance(data.get("paths"), list):
        return None
    return data


def _runtime_present(cache_dir: Path, manifest: dict) -> bool:
    dest = cache_dir / str(manifest.get("dest") or "runtime")
    return all((dest / str(p).rstrip("/").split("/")[-1]).exists() for p in manifest["paths"])


def _relative_inside(rel: str) -> bool:
    """A manifest path is plugin data: relative, with no `..`, so it stays under its root."""
    p = Path(rel)
    return bool(rel) and not p.is_absolute() and ".." not in p.parts and not rel.startswith("~")


def sync_runtime(clone: str, manifest: dict, cache_dir: Path) -> str:
    """Mirror manifest paths from the clone root into <cache>/<dest>/.

    Returns "" on success, else an error string. The clone has already been
    reset to origin/<branch> by the caller, so what we copy is exactly the
    installed SHA. `.venv`/`uv.lock` in dest are preserved (uv materializes
    them on first use; a same-version resync must not thrash them).
    """
    dest_rel = str(manifest.get("dest") or "runtime")
    if not _relative_inside(dest_rel):
        return f"runtime dest must be a relative path inside the cache: {dest_rel!r}"
    for rel in manifest["paths"]:
        if not _relative_inside(str(rel)):
            return f"runtime path must be relative and inside the clone: {rel!r}"
    dest = cache_dir / dest_rel
    try:
        dest.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return f"mkdir runtime: {exc}"
    excl = {".venv", "__pycache__", "node_modules", ".git"}
    for rel in manifest["paths"]:
        src = Path(clone) / str(rel)
        if not src.exists():
            return f"runtime path missing in clone: {rel}"
        # `rsync -a <src> <dest>/` (no trailing slash on src) copies the DIRECTORY into dest,
        # which is what _runtime_present() checks for; a file copies as itself.
        if src.is_dir():
            err = mirror_tree(src, dest / src.name, exclude=excl)
        else:
            try:
                shutil.copy2(src, dest / src.name)
                err = ""
            except OSError as exc:
                err = str(exc)
        if err:
            return f"sync runtime {rel}: {err}"
    return ""


def install_node_deps(name: str, cache_dir: Path) -> None:
    """Best-effort JS deps for a freshly mirrored version (canopy-gws MCP etc.). Never fatal.

    A plugin that ships `bin/<name>-install-deps` owns how its deps are installed, and
    this defers to it. ACE's links one runtime-only store per lockfile into each version
    and prunes long-orphaned versions — a full `npm install` per version, here, had left
    one machine holding 93 ACE versions, 16GB. Anything else, or no bash to
    run the script with, gets the plain in-place install it always had.
    """
    script = cache_dir / "bin" / f"{name}-install-deps"
    if script.is_file() and os.access(script, os.X_OK) and shutil.which("bash"):
        rc, _out, _err = run(["bash", str(script), str(cache_dir)], NPM_TIMEOUT, cwd=str(cache_dir))
        if rc == 0:
            return
    if (cache_dir / "package.json").exists() and shutil.which("npm"):
        run(NPM_INSTALL, NPM_TIMEOUT, cwd=str(cache_dir))


def update_one(target: dict) -> dict:
    """Fetch → (if behind) pull + mirror into cache + npm + patch registry."""
    name = target["name"]
    result = {
        "name": name,
        "status": "unknown",
        "old_ver": target["version"],
        "new_ver": target["version"],
        "old_sha": (target["sha"] or "")[:8],
        "new_sha": (target["sha"] or "")[:8],
        "error": "",
    }
    clone = target["clone"]

    if not (Path(clone) / ".git").exists():
        result.update(status="error", error="no marketplace clone")
        return result
    if not shutil.which("git"):
        result.update(status="error", error="git not found")
        return result

    if is_stored_clone(clone):
        stored = _update_stored(target, result, clone)
        if stored is not None:
            return stored

    branch = _default_branch(clone)
    rc, _, err = run(["git", "fetch", "--quiet", "origin", branch], FETCH_TIMEOUT, cwd=clone)
    if rc != 0:
        result.update(status="error", error=f"fetch: {err or rc}")
        return result

    ref = target_ref(clone, branch)
    rc, remote_sha, err = run(["git", "rev-parse", f"{ref}^{{commit}}"], 10, cwd=clone)
    if rc != 0 or not remote_sha:
        result.update(status="error", error=f"rev-parse {ref}: {err or rc}")
        return result

    if remote_sha != target["sha"] and _is_ancestor(clone, remote_sha, target["sha"]):
        # Installed is AHEAD of the channel (a manual /canopy:update, or a machine that left
        # the main channel): never move a machine backwards; it rejoins when the channel passes.
        result.update(status="up-to-date")
        return result

    if remote_sha == target["sha"]:
        # Repair pass: a native Claude Code re-install syncs only the plugin
        # subdir, so a declared runtime bundle can be missing even at the right
        # SHA. Top it up in place.
        source = _plugin_source_subdir(clone, name)
        plugin_dir = (Path(clone) / source).resolve()
        manifest = _runtime_manifest(plugin_dir)
        install_path = Path(target["install_path"]) if target["install_path"] else None
        if manifest and install_path and install_path.is_dir() and not _runtime_present(install_path, manifest):
            err = sync_runtime(clone, manifest, install_path)
            if err:
                result.update(status="error", error=f"runtime repair: {err}")
            else:
                result.update(status="runtime-repaired")
            return result
        result.update(status="up-to-date")
        return result

    # Behind — hard-reset the (mirror) clone to origin, then sync into cache. Another process
    # building this plugin right now (a runner's `--refresh`) is left to finish it.
    with plugin_lock(name) as lock:
        if not lock.held:
            result.update(status="up-to-date")
            return result
        return _update_behind(target, result, clone, branch, remote_sha)


# ── stored agents: canopy-web hosts the repo ───────────────────────────────────────────────
#
# A stored agent's definition is a git repo hosted by canopy-web
# (docs/architecture/stored-agents.md); its marketplace dir is a clone whose origin is
# `<canopy base>/git/<workspace>/<slug>.git` (or, written before canopy hosted git,
# `canopy://<workspace>/<slug>`). A plain `git fetch` would carry no canopy token, so it is
# never run on such a dir: `canopy agent sync` fetches it with the token on that command
# only and resets to origin/main (converting a `canopy://` dir in place). Then the install
# is the same build_and_swap + patch_registry as any other plugin. An agent exported to
# GitHub comes back from the sync with its origin on GitHub, and takes the ordinary path.

STORED_ORIGIN = "canopy://"
CANOPY_BASE_DEFAULT = "https://canopy.dimagi.com"
SYNC_TIMEOUT = 300
_CANOPY_GIT_RE = re.compile(r"^https?://[^/]+(/[^?#]*)?/git/[^/]+/[^/]+\.git/?$")


def _canopy_base() -> str:
    return (os.environ.get("CANOPY_WEB_API_URL") or CANOPY_BASE_DEFAULT).strip().rstrip("/")


def is_canopy_origin(url: str) -> bool:
    url = (url or "").strip()
    return url.startswith(STORED_ORIGIN) or url.startswith(_canopy_base() + "/git/")


def is_stored_clone(clone: str) -> bool:
    """Origin under the canopy base's /git/ (or canopy://); a dir from another canopy-web
    (staging) by its url's shape plus the canopy.slug the sync records."""
    rc, url, _ = run(["git", "config", "--get", "remote.origin.url"], 10, cwd=clone)
    if rc != 0:
        return False
    if is_canopy_origin(url):
        return True
    if not _CANOPY_GIT_RE.match(url.strip()):
        return False
    rc, slug, _ = run(["git", "config", "--get", "canopy.slug"], 10, cwd=clone)
    return rc == 0 and bool(slug)


def _update_stored(target: dict, result: dict, clone: str) -> dict:
    name = target["name"]
    cli = _which("canopy")
    if not cli:
        result.update(status="error", error="stored agent: no canopy CLI to sync it with")
        return result
    rc, slug, _ = run(["git", "config", "--get", "canopy.slug"], 10, cwd=clone)
    slug = slug if rc == 0 and slug else name
    rc, out, err = run([cli, "agent", "sync", "--slug", slug, "--dest", clone], SYNC_TIMEOUT)
    if rc != 0:
        why = (err or out or str(rc)).strip().splitlines()
        result.update(status="error", error=f"sync: {why[-1] if why else rc}"[:300])
        return result
    if not is_stored_clone(clone):
        return None  # exported to GitHub: the sync repointed origin; the ordinary path runs
    rc, head, err = run(["git", "rev-parse", "HEAD"], 10, cwd=clone)
    if rc != 0 or not head:
        result.update(status="error", error=f"rev-parse HEAD: {err or rc}")
        return result
    if head == target["sha"]:
        result.update(status="up-to-date")
        return result
    with plugin_lock(name) as lock:
        if not lock.held:
            result.update(status="up-to-date")
            return result
        # Already on main at origin/main (the sync reset it there): the reset is a no-op.
        return _update_behind(target, result, clone, "main", head)


def _update_behind(target: dict, result: dict, clone: str, branch: str, remote_sha: str) -> dict:
    name = target["name"]
    # On `branch` FIRST: reset --hard rewrites the checked-out ref, whatever it is.
    err = ensure_on_branch(clone, branch)
    if err:
        result.update(status="error", error=err)
        return result
    rc, _, err = run(["git", "reset", "--hard", remote_sha], PULL_TIMEOUT, cwd=clone)
    if rc != 0:
        result.update(status="error", error=f"reset: {err or rc}")
        return result

    source = _plugin_source_subdir(clone, name)
    plugin_dir = (Path(clone) / source).resolve()
    version = _install_version(plugin_dir, remote_sha)
    if not version:
        result.update(status="error", error="unreadable plugin.json version")
        return result

    cache_dir = PLUGINS_DIR / "cache" / name / name / version
    err = build_and_swap(name, Path(plugin_dir), clone, cache_dir)
    if err:
        result.update(status="error", error=err)
        return result

    if not patch_registry(name, target["marketplace"], version, str(cache_dir), remote_sha):
        result.update(status="error", error="registry patch failed")
        return result

    result.update(
        status="updated",
        new_ver=version,
        new_sha=remote_sha[:8],
    )
    return result


# ── build off to the side, check, then swap ─────────────────────────────────
#
# Running sessions execute hooks and skills out of the version dir. A commit that does not bump
# the version lands in the SAME dir, so mirroring into it in place deleted `runtime/` and
# `node_modules/` under live sessions for as long as the rebuild took. Instead the new version is
# built complete in a staging dir on the same filesystem, checked, and renamed into place; a
# failed build or check leaves the installed version exactly as it was.

STAGING_DIR = "canopy-update-staging"   # under PLUGINS_DIR, outside cache/ so no scanner sees it
RETIRED_KEEP_SECONDS = 24 * 3600
# Carried over from the old version dir by hard link (a symlink stays a symlink), so a
# same-version update never has a moment without them and does not reinstall from scratch.
REUSE = ("node_modules", "runtime/.venv", "runtime/uv.lock")


def _staging_root() -> Path:
    return PLUGINS_DIR / STAGING_DIR


def _link_tree(src: Path, dest: Path) -> None:
    def _link(s, d):
        try:
            os.link(s, d)
        except OSError:
            shutil.copy2(s, d)
    if src.is_dir() and not src.is_symlink():
        shutil.copytree(src, dest, copy_function=_link, symlinks=True, dirs_exist_ok=True)
    elif src.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        _link(src, dest)


def _link_node_modules(src: Path, dest: Path) -> str:
    """Give a staged version the clone's node_modules by hard link, when it has none of its own.

    A symlinked node_modules (a shared store) is linked as the same symlink. "" or an error."""
    if dest.exists() or dest.is_symlink():
        return ""
    try:
        if src.is_symlink():
            if src.exists():
                os.symlink(os.readlink(src), dest)
        elif src.is_dir():
            _link_tree(src, dest)
    except (OSError, shutil.Error) as exc:
        return f"link node_modules: {exc}"
    return ""


# ── Windows: hooks.json in exec form ─────────────────────────────────────────
#
# hooks.json launches every hook as `sh "${CLAUDE_PLUGIN_ROOT}/hooks/python.sh" …`. A Windows box
# with no working `sh` (none on PATH, or Git's MSYS bash unable to fork under an EDR agent) runs
# none of them: each exits 127, which Claude Code reads as non-blocking, so every rail is off.
# Only there is hooks.json rewritten: where `sh` runs, python.sh stays, with its stricter rules.
# The committed hooks.json keeps the sh form for POSIX, and any local edit to the clone is undone
# by `_update_behind`'s `git reset --hard`, so the version being installed is rewritten instead —
# after the mirror and runtime sync and before it goes live (build_and_swap, which keeps the old
# version rather than swap in one whose hooks cannot start; sync_cache for /canopy:update; and
# `--exec-form`, which redoes the installed version in place and is the one entry point that
# needs no `sh`).
#
# Exec form spawns cmd.exe with an argv array. Quotes inside that array do NOT survive the trip
# (Python receives `"C:\Users\First` for `C:\Users\First Last\…`: quote kept, split at the space)
# and Python exits 2, which for a PreToolUse guard means BLOCK every tool call. So the emitted line
# has no quote and no space inside a token: a path component that is not cmd-safe is replaced by
# its 8.3 short name. If any hook cannot be made safe, or any check below fails, nothing is
# written: build_and_swap refuses the update and keeps the installed version (logged, retried
# each session); sync_cache and `--exec-form` leave hooks.json on `sh` and exit non-zero.
# `canopy doctor`'s Hook launch check reports hooks that cannot start.
#
# The line is `if exist <launcher> <python> <launcher> [--guard] <script> [args]`, with
# hook_launch.py inside the same version dir. A session that outlives its version dir finds no
# launcher, and cmd exits 0 — as `sh` failing to find python.sh did — where Python's own "can't
# open file" would be exit 2, a block. hook_launch.py keeps python.sh's `--guard` contract. The
# interpreter is chosen once, from the registry PATH rather than one session's environment:
# `py -3` first, which survives Python upgrades, then python3/python. If it later disappears, cmd
# fails with a non-2 exit: non-blocking, never a lockout.

_PY_LAUNCHER = re.compile(r'^sh\s+"\$\{CLAUDE_PLUGIN_ROOT\}/hooks/python\.sh"\s+')
_ROOT_VAR = "${CLAUDE_PLUGIN_ROOT}/"
#: Characters cmd.exe gives meaning to (`%` and `!` expand variables, `^` escapes, `,;=` split a
#: command name), plus whitespace and quotes, which would split or survive into an argv. None may
#: appear in a token.
_CMD_UNSAFE = set(" \t\r\n\"'&|<>^%!(),;=")
_MAX_PATH_CHARS = 32768
HOOK_LAUNCH = "hook_launch.py"
SH_FORM_COPY = "hooks.json.sh"   # the committed sh form, kept beside an exec-form hooks.json
#: Written once this box's hooks go to exec form; from then on every install stays in exec form.
EXEC_FORM_MARKER = CANOPY_DIR / "hooks-exec-form"


class ExecHook(NamedTuple):
    """One hook rewritten to exec form: its script (relative to the plugin root), args, guard flag."""
    rel: str
    args: tuple[str, ...]
    guard: bool


def _cmd_safe(token: str) -> bool:
    return bool(token) and not (set(token) & _CMD_UNSAFE)


def _short_path(path: str) -> str:
    """`path` with every component that is not cmd-safe replaced by its 8.3 short name.

    Only the unsafe components are shortened: a version dir (digits and dots) keeps its long name,
    because its short name can change when a staged dir is renamed into its place. A trailing
    part that does not exist yet must itself be safe. "" when it cannot be made safe."""
    if _cmd_safe(path):
        return path
    if sys.platform != "win32":
        return ""
    import ctypes  # Windows-only: GetShortPathNameW

    parts = list(Path(path).parts)
    out = [parts[0]]
    for i, part in enumerate(parts[1:], start=1):
        if _cmd_safe(part):
            out.append(part)
            continue
        prefix = Path(*parts[: i + 1])
        if not prefix.exists():
            return ""
        buf = ctypes.create_unicode_buffer(_MAX_PATH_CHARS)
        if not ctypes.windll.kernel32.GetShortPathNameW(str(prefix), buf, len(buf)):
            return ""
        short = Path(buf.value).name
        if not _cmd_safe(short):
            return ""
        out.append(short)
    result = str(Path(*out))
    return result if _cmd_safe(result) else ""


def _registry_path() -> str | None:
    """The machine + user PATH as the registry holds it, not as this process inherited it.

    A project's settings can put its own dirs on a session's PATH; the interpreter frozen into
    hooks.json runs in every session, so it is chosen from the persistent PATH only."""
    try:
        import winreg
    except ImportError:
        return None
    parts = []
    for hive, key in ((winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
                      (winreg.HKEY_CURRENT_USER, "Environment")):
        try:
            with winreg.OpenKey(hive, key) as k:
                parts.append(winreg.ExpandEnvironmentStrings(winreg.QueryValueEx(k, "Path")[0]))
        except OSError:
            continue
    return os.pathsep.join(parts) if parts else None


def _in_venv(exe: Path) -> bool:
    return any((d / "pyvenv.cfg").is_file() for d in (exe.parent, exe.parent.parent))


def _under(path: Path, root: str | None) -> bool:
    """Whether `path` lies in the project dir `root`. A root that is the home dir or above it is
    no project: per-user Pythons (%LOCALAPPDATA%\\Programs\\Python) live there."""
    if not root:
        return False
    try:
        base = Path(root).resolve()
        if Path.home().resolve().is_relative_to(base):
            return False
        return path.resolve().is_relative_to(base)
    except (OSError, ValueError):
        return False


def windows_interpreter(path_env: str | None = None) -> list[str]:
    """A system Python 3 as space-free argv, frozen into hooks.json. [] when there is none.

    `py -3` first, because the launcher outlives any one Python install; then `python3`, then
    `python`, skipping the WindowsApps Store stub as python.sh does. Only absolute PATH entries
    count, and an interpreter in a venv, the session's project or its cwd is skipped: any of
    those would follow one project into every session."""
    raw = path_env if path_env is not None else (_registry_path() or os.environ.get("PATH", ""))
    dirs = [Path(d) for d in raw.split(os.pathsep) if d and os.path.isabs(d)]
    for cand, extra in (("py", ["-3"]), ("python3", []), ("python", [])):
        for d in dirs:
            exe = d / f"{cand}.exe"
            if ("windowsapps" in str(exe).lower() or not exe.is_file() or _in_venv(exe)
                    or _under(exe, os.environ.get("CLAUDE_PROJECT_DIR")) or _under(exe, os.getcwd())):
                continue
            short = _short_path(str(exe.resolve()))
            if short:
                return [short, *extra]
    return []


def _cmd_exe() -> str:
    """System32's cmd.exe as an absolute, cmd-safe path. "" when there is none.

    Never a bare `cmd.exe` (resolved against each session's cwd first) nor %ComSpec% (a
    session's environment can set it)."""
    if sys.platform != "win32":
        return ""
    import ctypes

    buf = ctypes.create_unicode_buffer(_MAX_PATH_CHARS)
    if not ctypes.windll.kernel32.GetSystemDirectoryW(buf, len(buf)):
        return ""
    exe = Path(buf.value) / "cmd.exe"
    return _short_path(str(exe)) if exe.is_file() else ""


def exec_line(interpreter: list[str], launcher: str, root: str, hook: ExecHook) -> str:
    """The cmd.exe /c line for `hook` under plugin `root`, or "" if a token is not cmd-safe.

    `if exist <launcher> <interpreter…> <launcher> [--guard] <script> [args]` — canopy doctor's
    Hook launch check parses this shape back (src/orchestrator/doctor.py, _parse_exec_line)."""
    argv = [*interpreter, launcher, *(["--guard"] if hook.guard else []),
            str(Path(root) / hook.rel), *hook.args]
    if not all(_cmd_safe(t) for t in argv):
        return ""
    return " ".join(["if", "exist", launcher, *argv])


def _has_sh_hooks(doc: dict) -> bool:
    """Whether `doc` launches any hook through python.sh (the only kind to_exec_form rewrites)."""
    events = doc.get("hooks")
    for groups in events.values() if isinstance(events, dict) else []:
        for group in groups if isinstance(groups, list) else []:
            hooks = group.get("hooks") if isinstance(group, dict) else None
            for hook in hooks if isinstance(hooks, list) else []:
                cmd = hook.get("command") if isinstance(hook, dict) else None
                if isinstance(cmd, str) and "args" not in hook and _PY_LAUNCHER.match(cmd):
                    return True
    return False


def to_exec_form(doc: dict, root: str, interpreter: list[str], launcher: str,
                 cmd_exe: str) -> tuple[dict, list[ExecHook]]:
    """Rewrite `sh python.sh [--guard] <script> [args]` hooks as `<cmd_exe> /d /c <exec_line>`.

    Pure. Returns (new doc, the hooks rewritten). Trailing arguments and every other field
    (timeout, async, the group's matcher) are kept. A hook already in exec form, or not launched
    through python.sh, is left as it was. If any python.sh hook cannot be expressed without a
    quote or a space, nothing is rewritten: (`doc` itself, [])."""
    if not (_cmd_safe(cmd_exe) and _cmd_safe(launcher) and interpreter):
        return doc, []
    out = copy.deepcopy(doc)
    done: list[ExecHook] = []
    for groups in (out.get("hooks") or {}).values():
        for group in groups if isinstance(groups, list) else []:
            hooks = group.get("hooks") if isinstance(group, dict) else None
            for hook in hooks if isinstance(hooks, list) else []:
                cmd = hook.get("command") if isinstance(hook, dict) else None
                if not isinstance(cmd, str) or "args" in hook or not _PY_LAUNCHER.match(cmd):
                    continue
                try:
                    tokens = shlex.split(_PY_LAUNCHER.sub("", cmd, count=1))
                except ValueError:
                    return doc, []
                guard = tokens[:1] == ["--guard"]
                if guard:
                    tokens = tokens[1:]
                if not tokens or not tokens[0].startswith(_ROOT_VAR):
                    return doc, []
                rec = ExecHook(tokens[0][len(_ROOT_VAR):], tuple(tokens[1:]), guard)
                line = exec_line(interpreter, launcher, root, rec)
                if not line:
                    return doc, []
                hook["command"] = cmd_exe
                hook["args"] = ["/d", "/c", line]
                done.append(rec)
    return out, done


# ── guard checks, shared by preflight and the exec-form verification ────────

#: (script, args, command, expected exit). Each broad PreToolUse guard must allow a plain
#: command; the gating guard must also block a raw send. Every `--guard` hook in hooks.json needs
#: an entry here, or Windows exec form is refused (tests/hooks/test_windows_exec_form.py pins it).
GUARD_CHECKS = (
    ("agent-core/gating_guard.py", ("--session",), "git status", 0),
    ("agent-core/gating_guard.py", ("--session",), "gog gmail send --to a@b.c --subject s --body b", 2),
    ("hooks/profile_guard.py", (), "git status", 0),
    ("hooks/one_shot_turn_guard.py", (), "git status", 0),
    ("hooks/credential_guard.py", ("--pre",), "git status", 0),
)


def _run_guard_checks(staged: Path, launch) -> str:
    """Run GUARD_CHECKS against `staged`. `launch(script, args)` gives the argv, or None to skip.

    "" when every check answered as expected, else why not."""
    agent = _staging_root() / f"guard-check-agent-{os.getpid()}"
    try:
        (agent / "config").mkdir(parents=True, exist_ok=True)
        (agent / "config" / "gating.json").write_text(
            json.dumps({"slug": "guard-check", "channels": ["email"], "deny": [], "approve": []}),
            encoding="utf-8")
        env = {**os.environ, "CANOPY_PLUGIN_DIR": str(staged)}
        for var in ("CANOPY_AGENT", "CANOPY_AGENT_SLUG", "CLAUDE_PROJECT_DIR"):
            env.pop(var, None)
        for script, args, cmd, want in GUARD_CHECKS:
            if not (staged / script).exists():
                continue
            argv = launch(script, args)
            if argv is None:
                continue
            payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd},
                                  "cwd": str(agent)})
            try:
                proc = subprocess.run(argv, input=payload, env=env, cwd=str(agent),
                                      capture_output=True, encoding="utf-8", errors="replace",
                                      timeout=30)
            except (OSError, subprocess.SubprocessError) as exc:
                return f"{script} did not run: {exc}"
            if proc.returncode != want:
                tail = (proc.stderr or "").strip().splitlines()[-1:] or [""]
                return (f"{script} exited {proc.returncode} on `{cmd.split()[0]} …` "
                        f"(want {want}) via `{' '.join(argv)[:160]}`: {tail[0][:200]}")
        return ""
    finally:
        shutil.rmtree(agent, ignore_errors=True)


def _verify_exec_form(hooks: list[ExecHook], staged: Path, staged_root: str, interpreter: list[str],
                      launcher: str, cmd_exe: str) -> str:
    """Check the rewrite the way Claude Code will run it, against the staged files. "" if fine.

    The interpreter must start; every hook's script must exist (hook_launch.py blocks on a missing
    guard and skips a missing advisory hook); every guard must have a GUARD_CHECKS entry, and each
    check is spawned through cmd.exe and hook_launch.py and must answer as expected."""
    try:
        if subprocess.run([*interpreter, "-c", "import sys"], capture_output=True, timeout=30).returncode:
            return f"{' '.join(interpreter)} does not run"
    except (OSError, subprocess.SubprocessError) as exc:
        return f"{' '.join(interpreter)} does not run: {exc}"
    for hook in hooks:
        if not (staged / hook.rel).is_file():
            return f"{hook.rel} not found"
    checked = {(s, a) for s, a, _c, _w in GUARD_CHECKS}
    unchecked = sorted({h.rel for h in hooks if h.guard and (h.rel, h.args) not in checked})
    if unchecked:
        return f"no GUARD_CHECKS entry for {', '.join(unchecked)} — add one"
    by_check = {(h.rel, h.args): h for h in hooks if h.guard}

    def launch(script, args):
        hook = by_check.get((script, tuple(args)))
        return [cmd_exe, "/d", "/c", exec_line(interpreter, launcher, staged_root, hook)] if hook else None

    return _run_guard_checks(staged, launch)


def _write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def windows_exec_form(name: str, staged: Path, live_root: Path) -> tuple[bool, str]:
    """On a Windows box where `sh` does not run, put canopy's hooks.json under `staged` in exec
    form for its final home `live_root`.

    `staged` is a build dir being swapped into `live_root` (build_and_swap), or `live_root` itself
    (sync_cache and `--exec-form` rewrite the installed version in place). Works from the sh form:
    hooks.json while it still launches through sh (a fresh sync), else the copy kept beside it once
    rewritten, so a rerun re-chooses the interpreter. Writes only when _verify_exec_form passes.

    Returns (ok, note). ok is False only when hooks that need rewriting stay on sh, which here
    means none of them runs. note is "" when there was nothing to do (not Windows, another plugin,
    `sh` runs, no python.sh hooks). Never raises."""
    if sys.platform != "win32" or name != "canopy":
        return True, ""
    try:
        hooks_dir = staged / "hooks"
        sh_copy, live = hooks_dir / SH_FORM_COPY, hooks_dir / "hooks.json"
        doc = load_json(live) if live.exists() else None
        fresh = isinstance(doc, dict) and _has_sh_hooks(doc)
        if not fresh and sh_copy.is_file():
            kept = load_json(sh_copy)
            if isinstance(kept, dict):
                doc = kept
            elif isinstance(doc, dict):
                return False, f"exec-form: {SH_FORM_COPY} unreadable, so the interpreter cannot be re-chosen"
        if doc is None and not live.exists():
            return True, ""              # no hooks to launch, so nothing to rewrite
        if isinstance(doc, dict) and not _has_sh_hooks(doc):
            return True, ""              # nothing launches through sh
        # Sticky: once this box needed exec form, keep it, so one lucky probe cannot put the
        # updater back on an sh that fails again later (nothing would re-check then).
        if not EXEC_FORM_MARKER.is_file() and _sh_works():
            return True, ""              # sh runs here: python.sh stays, with its stricter rules
        if not isinstance(doc, dict):
            return False, "exec-form: left on sh — hooks.json unreadable"
        root, staged_root = _short_path(str(live_root)), _short_path(str(staged))
        launcher = str(Path(root) / "hooks" / HOOK_LAUNCH) if root else ""
        staged_launcher = str(Path(staged_root) / "hooks" / HOOK_LAUNCH) if staged_root else ""
        interp, cmd_exe = windows_interpreter(), _cmd_exe()
        missing = [what for what, val in (("plugin path", root and staged_root),
                                          ("hook_launch.py", (hooks_dir / HOOK_LAUNCH).is_file()),
                                          ("python", interp), ("cmd.exe", cmd_exe)) if not val]
        if missing:
            return False, f"exec-form: left on sh — no cmd-safe {', '.join(missing)}"
        new, hooks = to_exec_form(doc, root, interp, launcher, cmd_exe)
        if not hooks:
            return False, "exec-form: left on sh — a hook cannot be written without a quote or space"
        err = _verify_exec_form(hooks, staged, staged_root, interp, staged_launcher, cmd_exe)
        if err:
            return False, f"exec-form: left on sh — {err}"
        if fresh or not sh_copy.is_file():
            _write_atomic(sh_copy, (json.dumps(doc, indent=2) + "\n").encode("utf-8"))
        _write_atomic(live, (json.dumps(new, indent=2) + "\n").encode("utf-8"))
        EXEC_FORM_MARKER.parent.mkdir(parents=True, exist_ok=True)
        EXEC_FORM_MARKER.write_text(f"{' '.join(interp)}\n", encoding="utf-8")
        return True, f"exec-form: {len(hooks)} hooks via {' '.join(interp)}"
    except Exception as exc:  # noqa: BLE001 — leaving hooks.json as it was is always safe
        # Not a failure where sh runs: those hooks still start.
        return _sh_works(), f"exec-form: left on sh — {exc}"


def preflight(name: str, staged: Path) -> str:
    """Check a staged version before it goes live. "" when it may, else why not.

    Every plugin: the JSON its hooks read must parse. canopy: each PreToolUse guard must run
    under this python — allow a plain command, and the gating guard must block a raw send. Guards
    fail closed, so a guard that cannot start would block every tool call in every session on this
    machine. (On Windows exec form, _verify_exec_form has run the same checks under the frozen
    interpreter through cmd.exe.)"""
    for rel in ("hooks/hooks.json", ".claude-plugin/plugin.json", "config/gating.json",
                "agent-core/gating-baseline.json"):
        p = staged / rel
        if p.exists() and not isinstance(load_json(p), dict):
            return f"preflight: {rel} is not a JSON object"
    if name != "canopy":
        return ""
    err = _run_guard_checks(staged, lambda script, args: [sys.executable, str(staged / script), *args])
    return f"preflight: {err}" if err else ""


def _clean_retired(now: float | None = None) -> None:
    """Drop retired version dirs once no session can plausibly still be running from them."""
    now = time.time() if now is None else now
    root = _staging_root()
    if not root.is_dir():
        return
    for entry in root.iterdir():
        try:
            if entry.name.startswith("retired-") and now - entry.stat().st_mtime > RETIRED_KEEP_SECONDS:
                shutil.rmtree(entry, ignore_errors=True)
            elif entry.name.startswith("build-") and now - entry.stat().st_mtime > 3600:
                shutil.rmtree(entry, ignore_errors=True)   # a crashed run's leftovers
        except OSError:
            continue


def build_and_swap(name: str, plugin_dir: Path, clone: str, cache_dir: Path) -> str:
    """Build `cache_dir`'s new contents in staging, preflight them, then rename into place.

    Returns "" on success, else an error; on error the installed dir is untouched."""
    root = _staging_root()
    stamp = f"{name}-{cache_dir.name}-{os.getpid()}-{int(time.time())}"
    staged = root / f"build-{stamp}"
    try:
        _clean_retired()
        root.mkdir(parents=True, exist_ok=True)
        shutil.rmtree(staged, ignore_errors=True)
        staged.mkdir(parents=True)
        if cache_dir.is_dir():
            for rel in REUSE:
                _link_tree(cache_dir / rel, staged / rel)
    except (OSError, shutil.Error) as exc:
        shutil.rmtree(staged, ignore_errors=True)
        return f"staging: {exc}"

    # Pure-Python mirror, not rsync: rsync does not exist on Windows. The clone's node_modules
    # is never copied (ACE's is 143 MB): the version keeps its own, linked above, or links the
    # clone's in, and the plugin's installer below brings it up to the lockfile.
    err = mirror_tree(plugin_dir, staged, exclude={".git", "node_modules"})
    if not err:
        err = _link_node_modules(plugin_dir / "node_modules", staged / "node_modules")
    if not err:
        # Runtime bundle (repo-root code declared in .claude-plugin/runtime.json). Fatal when
        # declared: a cache without its runtime strands every skill that shells into it.
        manifest = _runtime_manifest(plugin_dir)
        if manifest:
            err = sync_runtime(clone, manifest, staged)
    if not err:
        ok, note = windows_exec_form(name, staged, cache_dir)
        if note:
            print(f"{name}: {note}", file=sys.stderr)
        # Hooks left on an sh that does not run would include this updater: swapping that version
        # in would stop every rail AND every later update. Keep the installed version instead.
        err = preflight(name, staged) if ok else f"preflight: {note} (installed version kept)"
    if err:
        shutil.rmtree(staged, ignore_errors=True)
        return err if err.startswith("preflight") else f"sync: {err}"

    retired = root / f"retired-{stamp}"
    try:
        cache_dir.parent.mkdir(parents=True, exist_ok=True)
        if cache_dir.exists():
            os.replace(cache_dir, retired)       # the gap between these two renames is the
        os.replace(staged, cache_dir)            # only moment the dir is missing
    except OSError as exc:
        # Windows refuses to rename a dir a running process holds open. Put the old one back
        # and try again next session rather than mirror over files in use.
        if retired.exists() and not cache_dir.exists():
            try:
                os.replace(retired, cache_dir)
            except OSError:
                pass
        shutil.rmtree(staged, ignore_errors=True)
        return f"swap: {exc} (installed version left in place; retried next session)"
    # JS deps install against the FINAL path: a plugin's own installer (ACE's) keys its shared
    # store and its pruning on the cache layout. A same-version update already carries the old
    # node_modules (linked above), so this refreshes a working tree rather than an empty one.
    install_node_deps(name, cache_dir)
    return ""


class _Lock:
    """An flock on ~/.claude/canopy/<name>.lock, waited for up to `wait` seconds.

    `held` is False when it could not be had in time. Without fcntl (Windows) it is always held:
    there is nothing to wait on, as before."""

    def __init__(self, name: str, wait: float):
        self.path, self.wait, self.fh, self.held = CANOPY_DIR / f"{name}.lock", wait, None, False

    def __enter__(self) -> "_Lock":
        try:
            import fcntl
        except ImportError:
            self.held = True
            return self
        try:
            CANOPY_DIR.mkdir(parents=True, exist_ok=True)
            self.fh = open(self.path, "w", encoding="utf-8")
        except OSError:
            return self
        deadline = time.monotonic() + self.wait
        while True:
            try:
                fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.held = True
                return self
            except OSError:
                if time.monotonic() >= deadline:
                    return self
                time.sleep(0.2)

    def __exit__(self, *exc) -> None:
        if self.fh is not None:
            self.fh.close()


def plugin_lock(name: str, wait: float = 0) -> _Lock:
    """Held while one plugin's clone is reset and its version built and registered, so the
    session-start run and a runner's `--refresh` never build the same plugin at once."""
    return _Lock(f"fleet-update-{re.sub(r'[^A-Za-z0-9_.-]', '_', name)}", wait)


def patch_registry(name: str, mkt: str, version: str, cache_dir: str, sha: str) -> bool:
    """Re-read installed_plugins.json, update just our entry, write atomically.

    Under a registry lock: two plugins refreshed at once must not each write back the
    registry they read, dropping the other's entry."""
    with _Lock("fleet-update-registry", 30) as lock:
        if not lock.held:
            return False
        return _patch_registry(name, mkt, version, cache_dir, sha)


def _patch_registry(name: str, mkt: str, version: str, cache_dir: str, sha: str) -> bool:
    data = load_json(REGISTRY)
    if not isinstance(data, dict):
        return False
    entries = data.get("plugins", {}).get(f"{name}@{mkt}")
    if not entries:
        return False
    entries[0]["version"] = version
    entries[0]["installPath"] = cache_dir
    entries[0]["gitCommitSha"] = sha
    entries[0]["lastUpdated"] = _now_iso()
    try:
        tmp = REGISTRY.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
            fh.write("\n")
        os.replace(tmp, REGISTRY)
        return True
    except OSError:
        return False


# ── logging ─────────────────────────────────────────────────────────────────


def _fmt(result: dict) -> str:
    name, status = result["name"], result["status"]
    if status == "updated":
        return f"{name} {result['old_ver']}→{result['new_ver']} (sha {result['old_sha']}→{result['new_sha']})"
    if status == "up-to-date":
        return f"{name} up-to-date"
    if status == "cli":
        return f"{name} {result['detail']}"
    if status == "runtime-repaired":
        return f"{name} runtime bundle repaired into installed cache"
    return f"{name} error: {result['error']}"


def _log_line(text: str) -> None:
    try:
        CANOPY_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(f"{_now_iso()} fleet-update: {text}\n")
    except OSError:
        pass


def log_run(results: list[dict]) -> None:
    _log_line("; ".join(_fmt(r) for r in results))


# ── the canopy CLI ──────────────────────────────────────────────────────────

CLI_TIMEOUT = 300


def _version_tuple(v: str) -> tuple:
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", v or "")
    return tuple(int(x) for x in m.groups()) if m else ()


def _which(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for cand in (HOME / ".local" / "bin" / name, HOME / ".local" / "bin" / f"{name}.exe",
                 HOME / ".cargo" / "bin" / name, Path("/opt/homebrew/bin") / name,
                 Path("/usr/local/bin") / name):
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def _uv_receipt(uv: str) -> Path | None:
    rc, out, _ = run([uv, "tool", "dir"], 30)
    return Path(out) / "canopy" / "uv-receipt.toml" if rc == 0 and out else None


def refresh_cli(clone: str) -> str:
    """Reinstall the `canopy` CLI from the marketplace clone when it is BEHIND the
    clone's plugin version. Returns what it did: "current", "refreshed", or why not.

    Only behind: a CLI ahead of the clone is a developer's install and is left alone.
    No CLI at all is left alone too — installing it is setup's job. Same reinstall as
    the /canopy:update skill and scripts/canopy-setup.sh: when the CLI already comes from
    this clone, `uv tool upgrade --reinstall canopy` rebuilds it and keeps what was
    installed beside it (`--with canopy-kb`); otherwise `install --reinstall --force`.
    On Windows a canopy.exe that is running cannot be replaced: that fails, is logged,
    and the next session tries again."""
    if _falsey(os.environ.get("CANOPY_CLI_REFRESH", "1")):
        return "off"
    want = _version_tuple(_read_version(Path(clone) / _plugin_source_subdir(clone, "canopy")))
    if not want:
        return "no canopy plugin version in the clone"
    cli = _which("canopy")
    if not cli:
        return "no canopy CLI"
    rc, out, _ = run([cli, "--version"], 30)
    have = _version_tuple(out) if rc == 0 else ()
    if have and have >= want:
        return "current"
    why = off_release_branch(clone)
    if why:
        return f"not reinstalling: {why}"
    uv = _which("uv")
    if not uv:
        return "behind, and no uv to reinstall it"
    receipt = _uv_receipt(uv)
    try:
        text = receipt.read_text(encoding="utf-8") if receipt else ""
    except OSError:
        text = ""
    # TOML escapes a Windows path's backslashes.
    from_clone = any(f'directory = "{c}"' in text for c in (clone, clone.replace("\\", "\\\\")))
    cmd = ([uv, "tool", "upgrade", "--reinstall", "canopy"] if from_clone
           else [uv, "tool", "install", "--reinstall", "--force", clone])
    rc, out, err = run(cmd, CLI_TIMEOUT)
    if rc != 0:
        return f"reinstall failed: {(err or out)[-200:]}"
    fmt = lambda v: ".".join(map(str, v)) or "?"   # noqa: E731
    return f"refreshed {fmt(have)}→{fmt(want)}"


# ── orchestration ───────────────────────────────────────────────────────────


def _disabled() -> bool:
    if _falsey(os.environ.get("CANOPY_FLEET_AUTOUPDATE", "1")):
        return True
    return DISABLE_FILE.exists()


def _throttled() -> bool:
    try:
        interval = int(os.environ.get("CANOPY_FLEET_UPDATE_MIN_INTERVAL", "0"))
    except ValueError:
        interval = 0
    if interval <= 0 or not STAMP_FILE.exists():
        return False
    return (time.time() - STAMP_FILE.stat().st_mtime) < interval


def main() -> int:
    if _disabled():
        return 0
    if _throttled():
        return 0

    try:
        CANOPY_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        return 0

    # Non-blocking lock: if another session is already updating, bow out.
    try:
        import fcntl

        lock_fh = open(LOCK_FILE, "w", encoding="utf-8")
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return 0  # held elsewhere
    except ImportError:
        lock_fh = None  # non-POSIX; proceed without a lock

    try:
        registry = load_json(REGISTRY)
        marketplaces = load_json(MARKETPLACES)
        if not isinstance(registry, dict):
            return 0
        targets = discover_fleet(registry, marketplaces or {})
        if not targets:
            return 0
        if REGISTRY.exists() and not os.access(REGISTRY, os.W_OK):
            # A cloud runner's session: every step below would fail. The runner updates its own machine.
            _log_line(f"{REGISTRY} is read-only here, so nothing was tried: this machine's runner updates the plugins")
            return 0

        results = []
        for target in targets:
            try:
                results.append(update_one(target))
            except Exception as exc:  # noqa: BLE001 — never let one plugin abort the run
                results.append(
                    {
                        "name": target["name"],
                        "status": "error",
                        "old_ver": target["version"],
                        "new_ver": target["version"],
                        "old_sha": (target["sha"] or "")[:8],
                        "new_sha": (target["sha"] or "")[:8],
                        "error": f"unexpected: {exc}",
                    }
                )

        canopy = next((t for t in targets if t["name"] == "canopy"), None)
        if canopy:
            try:
                cli = refresh_cli(canopy["clone"])
            except Exception as exc:  # noqa: BLE001 — never let the CLI step abort the run
                cli = f"error: {exc}"
            if cli not in ("current", "off", "no canopy CLI"):
                results.append({"name": "canopy-cli", "status": "cli", "detail": cli})

        if any(r["status"] != "up-to-date" for r in results):
            log_run(results)
        try:
            STAMP_FILE.write_text(_now_iso(), encoding="utf-8")
        except OSError:
            pass
    finally:
        if lock_fh is not None:
            lock_fh.close()
    return 0


# ── `--refresh`: one plugin, to its clone's HEAD, now ──────────────────────────────────────
#
# The session-start run is asynchronous, so a session loads the version installed before it
# started. A cloud runner pulls an agent's clone when it claims the agent's turn and calls this
# straight after, before the turn starts, so the turn runs what was just pulled. It does not
# fetch (the caller has) and does not move the clone: it installs the clone's HEAD. The
# no-change case is one `git rev-parse`.

REFRESH_WAIT = 120


def _registry_key(registry: dict, marketplaces: dict, name: str, clone: str) -> str:
    """The `name@marketplace` key whose marketplace IS `clone`, else "". Never a guess: a clone
    that is not where the plugin was installed from must not be installed over it."""
    want = os.path.realpath(clone)
    for key in (registry.get("plugins") or {}):
        pname, _, mkt = key.rpartition("@")
        loc = ((marketplaces or {}).get(mkt) or {}).get("installLocation", "")
        if pname == name and loc and os.path.realpath(loc) == want:
            return key
    return ""


def refresh_plugin(name: str, clone: str, *, wait: float = REFRESH_WAIT) -> dict:
    """Install `clone`'s HEAD as plugin `name` unless it already is. Returns an update_one result."""
    result = {"name": name, "status": "error", "old_ver": "?", "new_ver": "?",
              "old_sha": "", "new_sha": "", "error": ""}
    registry, marketplaces = load_json(REGISTRY), load_json(MARKETPLACES) or {}
    key = _registry_key(registry if isinstance(registry, dict) else {}, marketplaces, name, clone)
    if not key:
        result["error"] = "not installed from this clone"
        return result
    rc, head, err = run(["git", "rev-parse", "HEAD"], 10, cwd=clone)
    if rc != 0 or not head:
        result["error"] = f"rev-parse HEAD: {err or rc}"
        return result
    why = off_release_branch(clone, head)
    if why:
        result["error"] = why
        return result

    def installed() -> dict:
        reg = load_json(REGISTRY)
        entries = (reg.get("plugins") or {}).get(key) if isinstance(reg, dict) else None
        return entries[0] if entries else {}

    def current(entry: dict) -> bool:
        sha = entry.get("gitCommitSha", "")
        # Installed AHEAD of the clone is left alone: never move a plugin backwards.
        return sha == head or _is_ancestor(clone, head, sha)

    entry = installed()
    result.update(old_ver=entry.get("version", "?"), new_ver=entry.get("version", "?"),
                  old_sha=entry.get("gitCommitSha", "")[:8], new_sha=entry.get("gitCommitSha", "")[:8])
    remote = _remote_source(clone, name)
    if remote:
        result["error"] = (f"source is remote ({remote}); this clone holds only the marketplace — "
                           f"`claude plugin update {key}` refreshes it")
        return result
    if current(entry):
        result["status"] = "up-to-date"
        return result
    with plugin_lock(name, wait) as lock:
        if not lock.held:
            result["error"] = f"another update of {name} held the lock for {wait:.0f}s"
            return result
        if current(installed()):                 # built by whoever held the lock
            result["status"] = "up-to-date"
            return result
        plugin_dir = (Path(clone) / _plugin_source_subdir(clone, name)).resolve()
        version = _install_version(plugin_dir, head)
        if not version:
            result["error"] = "unreadable plugin.json version"
            return result
        mkt = key.rpartition("@")[2]
        cache_dir = PLUGINS_DIR / "cache" / mkt / name / version
        err = build_and_swap(name, plugin_dir, clone, cache_dir)
        if err:
            result["error"] = err
            return result
        if not patch_registry(name, mkt, version, str(cache_dir), head):
            result["error"] = "registry patch failed"
            return result
    result.update(status="updated", new_ver=version, new_sha=head[:8])
    return result


def refresh_canopy_cli(clone: str) -> str:
    """The CLI half of `--refresh canopy`, before the plugin: "" when the CLI is at the clone's version (or
    this machine has none), else why not. The plugin's skills name the CLI's options, so a plugin ahead of its
    CLI sends agents to commands that do not exist; a CLI ahead of its plugin does no harm. A runner looks for
    this function's name before it installs canopy at a claim."""
    did = refresh_cli(clone)
    if did.startswith("refreshed"):
        log_run([{"name": "canopy-cli", "status": "cli", "detail": did}])
        return ""
    return "" if did in ("current", "off", "no canopy CLI") else did


def _refresh_from_argv(argv: list[str]) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="fleet_session_start_update.py --refresh")
    ap.add_argument("--refresh", required=True, metavar="NAME", help="installed plugin name")
    ap.add_argument("--clone", required=True, help="the clone it is installed from")
    ap.add_argument("--wait", type=float, default=REFRESH_WAIT,
                    help="seconds to wait for another update of the same plugin")
    args = ap.parse_args(argv)
    clone = str(Path(args.clone).expanduser())
    if args.refresh == "canopy" and (why := refresh_canopy_cli(clone)):
        print(f"canopy error: its CLI was not updated, so neither was the plugin: {why}")
        return 1
    result = refresh_plugin(args.refresh, clone, wait=args.wait)
    if result["status"] != "up-to-date":
        log_run([result])
    print(_fmt(result))
    return 1 if result["status"] == "error" else 0


# ── `--sync-cache`: the /canopy:update skill's Step 2, sharing this module's mirror ─────────
#
# A bash `rsync` in the update SKILL.md would not exist on Windows, and a failure there after
# the git pull but before the cache sync and the registry patch is the worst available state
# and SILENT: the marketplace clone is on the new commit while installed_plugins.json still
# points at the old cache dir, so the plugin is half-updated with nothing to indicate it.
#
# So the skill CALLS this module's `mirror_tree` rather than re-deriving a mirror: there is
# one mirror in the codebase and the hook's tests cover the updater too.

SYNC_RETRIES = 3
SYNC_RETRY_DELAY = 2.0


def _retry_sync(what: str, fn) -> str:
    """Run a mirror step, retrying transient file-locking failures.

    Windows Defender holds freshly-written files open for a moment, so a copy or an unlink
    intermittently fails with `Access is denied. (os error -2147024891)` and then succeeds on a
    plain retry — the same pattern `claude plugin marketplace add` shows.
    Retries are bounded and only for errors that look like contention; anything else returns at
    once, because retrying a real error just delays the message.
    """
    transient = ("access is denied", "permission denied", "being used by another process",
                 "resource busy", "errno 13", "winerror 5", "winerror 32")
    err = ""
    for attempt in range(1, SYNC_RETRIES + 1):
        err = fn()
        if not err:
            return ""
        if not any(t in err.lower() for t in transient) or attempt == SYNC_RETRIES:
            return err
        print(f"  {what}: {err} — retry {attempt}/{SYNC_RETRIES - 1}", file=sys.stderr)
        time.sleep(SYNC_RETRY_DELAY)
    return err


def sync_cache(clone: str, version: str, name: str = "canopy", marketplace: str = "canopy") -> int:
    """Mirror <clone>/plugins/<name> into the versioned cache, sync runtime, patch the registry.

    Prints one line per stage and returns 0 only when ALL of them succeeded — the skill chains on
    that exit code, so a partial sync must never look like a whole one. On Windows the last stage
    (HOOK LAUNCH) puts hooks in exec form; it fails only when they stay on a `sh` that does not run.
    """
    clone_path = Path(clone).expanduser()
    plugin_dir = clone_path / _plugin_source_subdir(str(clone_path), name)
    cache_dir = PLUGINS_DIR / "cache" / marketplace / name / version

    if not plugin_dir.is_dir():
        print(f"SYNC FAILED: plugin source not found at {plugin_dir}", file=sys.stderr)
        return 1
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"SYNC FAILED: mkdir {cache_dir}: {exc}", file=sys.stderr)
        return 1

    # `delete=True` reproduces the skill's `rsync --delete`: the cache dir is keyed by VERSION, so
    # a reused version number finds the directory already populated with the OTHER commit's files
    # and a plain overlay would leave them. `node_modules`/`runtime` are excluded (and so kept, as
    # `mirror_tree` never deletes an excluded name) because the two stages below rebuild them.
    err = _retry_sync("plugin", lambda: mirror_tree(
        plugin_dir, cache_dir, exclude={".git", "node_modules", "runtime"}, delete=True))
    if err:
        print(f"SYNC FAILED: plugin mirror: {err}", file=sys.stderr)
        return 1
    print(f"PLUGIN CACHE: synced -> {cache_dir}")

    manifest = _runtime_manifest(plugin_dir)
    if manifest:
        err = _retry_sync("runtime", lambda: sync_runtime(str(clone_path), manifest, cache_dir))
        if err:
            print(f"SYNC FAILED: runtime bundle: {err}", file=sys.stderr)
            return 1
        print("RUNTIME BUNDLE: synced")

    if (cache_dir / "package.json").exists():
        if shutil.which("npm"):
            rc, _out, _err = run(NPM_INSTALL, NPM_TIMEOUT, cwd=str(cache_dir))
            print(f"GWS DEPS: {'installed' if rc == 0 else 'skipped (npm install failed)'}")
        else:
            print(f"GWS DEPS: skipped (npm missing — canopy-gws MCP needs: cd {cache_dir} && npm install --ignore-scripts)")

    rc, sha, err_txt = run(["git", "rev-parse", "HEAD"], 20, cwd=str(clone_path))
    if rc != 0 or not sha:
        print(f"SYNC FAILED: could not read clone HEAD sha: {err_txt}", file=sys.stderr)
        return 1

    if not patch_registry(name, marketplace, version, str(cache_dir), sha):
        print("SYNC FAILED: registry patch failed", file=sys.stderr)
        return 1
    print(f"VERIFIED: v{version} installed and registered (sha {sha[:8]})")
    return _report_exec_form(name, cache_dir)


def _sh_works() -> bool:
    """Whether `sh` starts here. Mirrored in src/orchestrator/doctor.py; keep the two in step.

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


def _report_exec_form(name: str, plugin_dir: Path) -> int:
    """Rewrite the installed `plugin_dir` to exec form where `sh` does not run, and print the
    stage line. Non-zero when hooks stay on that `sh`: then no hook runs at all, and a caller
    that reports success would hide it."""
    ok, note = windows_exec_form(name, plugin_dir, plugin_dir)
    if note:
        print(f"HOOK LAUNCH: {note}")
    if not ok:
        print("HOOK LAUNCH FAILED: hooks stay on sh, which does not run on this machine, "
              "so no canopy hook runs", file=sys.stderr)
        return 1
    return 0


def _installed_canopy_dir() -> Path | None:
    """Mirror of doctor.py's _installed_plugin_dir (this file cannot import orchestrator)."""
    for key, val in ((load_json(REGISTRY) or {}).get("plugins") or {}).items():
        if key.split("@")[0] == "canopy":
            entries = val if isinstance(val, list) else [val]
            if entries and isinstance(entries[0], dict) and entries[0].get("installPath"):
                return Path(entries[0]["installPath"])
    return None


def _exec_form_from_argv(argv: list[str]) -> int:
    """`--exec-form [--plugin-dir DIR]`: put the installed canopy version's hooks in exec form now.

    The one fix that needs no `sh`: run it from PowerShell with any Python, e.g.
    `py -3 <installPath>\\hooks\\fleet_session_start_update.py --exec-form`. Idempotent; reruns
    re-choose the interpreter (canopy doctor's Hook launch check gives the exact command)."""
    import argparse

    ap = argparse.ArgumentParser(prog="fleet_session_start_update.py --exec-form")
    ap.add_argument("--exec-form", action="store_true")
    ap.add_argument("--plugin-dir", help="installed canopy version dir (default: from installed_plugins.json)")
    args = ap.parse_args(argv)
    if sys.platform != "win32":
        print("HOOK LAUNCH: not Windows — hooks launch through sh")
        return 0
    plugin_dir = Path(args.plugin_dir) if args.plugin_dir else _installed_canopy_dir()
    if not plugin_dir or not (plugin_dir / "hooks" / "hooks.json").is_file():
        print(f"HOOK LAUNCH FAILED: no installed canopy hooks.json ({plugin_dir})", file=sys.stderr)
        return 1
    return _report_exec_form("canopy", plugin_dir)


def _sync_cache_from_argv(argv: list[str]) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="fleet_session_start_update.py --sync-cache")
    ap.add_argument("--sync-cache", action="store_true")
    ap.add_argument("--clone", required=True, help="marketplace clone root")
    ap.add_argument("--version", required=True, help="version to install as")
    ap.add_argument("--name", default="canopy")
    ap.add_argument("--marketplace", default="canopy")
    args = ap.parse_args(argv)
    return sync_cache(args.clone, args.version, args.name, args.marketplace)


if __name__ == "__main__":
    # `--sync-cache` and `--refresh` are real CLIs their callers chain on, so they must FAIL
    # LOUDLY. The bare hook path below must do the opposite — a session-start hook that raises breaks every session —
    # which is why the blanket `except: sys.exit(0)` cannot be allowed to cover both.
    if "--sync-cache" in sys.argv[1:]:
        sys.exit(_sync_cache_from_argv(sys.argv[1:]))
    if "--refresh" in sys.argv[1:]:
        sys.exit(_refresh_from_argv(sys.argv[1:]))
    if "--exec-form" in sys.argv[1:]:
        sys.exit(_exec_form_from_argv(sys.argv[1:]))
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001 — a session-start hook must NEVER fail loudly
        sys.exit(0)
