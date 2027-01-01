# Releasing and updating canopy

Canopy is one versioned artifact: the plugin and the CLI ship together from `main`. There is no
`CHANGELOG.md`: release history lives in `git log` and the GitHub PRs.

## Never patch the installed plugin

There are three copies of canopy on a machine; only the first is editable:

| Location | What it is | May I edit it? |
|----------|------------|----------------|
| `plugins/canopy/` in **this repo** | Source of truth | Yes: all changes start here |
| `~/.claude/plugins/cache/canopy/canopy/<version>/` | The **installed** plugin Claude Code runs | Never hand-edit |
| `~/.claude/plugins/marketplaces/canopy/` | The update **channel** `/canopy:update` pulls from | Never develop here, and never leave it on a branch |

**The channel clone stays on `main`.** Both updaters act on whatever ref is checked out: the skill's
pull would merge main into a parked branch, and the fleet hook's `git reset --hard origin/main` would
rewrite that branch's ref. The skill checks out `main` first; the hook switches to `main` and refuses
when that would strand uncommitted work. If an update looks wrong, check first:
`git -C ~/.claude/plugins/marketplaces/canopy rev-parse --abbrev-ref HEAD`.

**Never copy, rsync or write files into `~/.claude/plugins/cache/`, or edit
`~/.claude/plugins/installed_plugins.json` by hand.** That bypasses the plugin system, creates version
mismatches and makes bugs hard to diagnose. Use `/canopy:update`. Enforced by
`hooks/pre_tool_use_plugin_cache_guard.py`.

## The version is bumped after each merge

A PR does not touch the version. `.github/workflows/auto-version-bump.yml` runs on every push to
`main`, runs `uv run canopy version bump` there and pushes `chore: bump version to <v> [skip bump]`
straight to `main`; the `[skip bump]` marker is how it skips its own commit. Concurrent PRs therefore
never conflict on the version files.

- **How it pushes.** With the repository's write deploy key (secret `AUTO_BUMP_DEPLOY_KEY`). The
  `main protection` ruleset lists deploy keys as its only bypass actor; people and every other token
  still go through a PR, the merge queue and the required checks. A deploy-key push is an ordinary push
  event, so the required checks, `release.yml` and `fleet-stable.yml` all run on the bump commit.
- **Races.** Runs are serialized (concurrency group `auto-version-bump`). When the merge queue lands
  another PR between the fetch and the push, the push is rejected and the job starts again from the new
  tip (five attempts). Two merges close together can share one bump.
- **Between a merge and its bump** `main` carries the previous version. The updaters compare commit
  SHAs, so that commit still reaches installs; the bump restores the label.
- **`uv run canopy version bump`** (`src/orchestrator/version_bump.py::bump`) also runs by hand:
  `max(local, origin/main) + patch+1`, written to every version file (`VERSION`, `plugin.json`,
  `marketplace.json`, `pyproject.toml`). A PR that bumps by hand is bumped once more after it merges.
  Don't hand-edit a subset of the files.
- **`canopy version verify`** confirms they agree (`version_bump.py::verify`). CI `check-version`
  (`.github/workflows/version-check.yml`, a required check) fails when any version file disagrees.

## Update workflow

1. Change `plugins/canopy/` or `src/orchestrator/`.
2. Commit, push, PR, `gh pr merge <n> --auto` (no strategy flag: the merge queue sets it). The
   maintainer does not review; merge it yourself.
3. **Immediately after merging, run `/canopy:update` in the current session.** It pulls from GitHub,
   creates a new cache dir, updates `installed_plugins.json`, and rebuilds the `canopy` CLI from the
   marketplace clone. The CLI is non-editable: never an editable install of a checkout, which couples
   `canopy` to your dev branch; for CLI dev use `uv run` from a worktree. Without this step the session
   runs a stale plugin and a stale CLI. A cloud session cannot install (`ERROR read_only`): skip this step
   there, the machine updates itself.
4. `/reload-plugins` to activate the new version in the current session. It only reloads skills from the
   existing cache; it does not detect version changes or re-install, which is why `/canopy:update` runs
   first.

New sessions pick up the new version on startup with no manual step.

`.github/workflows/release.yml` publishes a versioned artifact for each push to `main` that changes
`VERSION` (each bump commit); "released" means merged to `main` and bumped.

## Guards

### Claude Code PreToolUse guards (auto-active; the primary defense)

Canopy commits come through Claude Code, so the reliable guard is a `PreToolUse` hook checked into
`.claude/settings.json`: no `git config` step, and it works whatever emdash sets `core.hooksPath` to.
Each guard's docstring names its override variable.

- `hooks/pre_tool_use_plugin_cache_guard.py` blocks local-patching of the plugin cache.
- `hooks/pre_tool_use_main_branch_guard.py` keeps any non-worktree checkout on `main` (it keys off
  `/worktrees/` in the git-dir): it blocks switching to a non-main branch and creating one there. Feature
  work goes in a worktree. It only sees `git` run as a Bash tool call; branch switches made by emdash
  itself bypass it.

### Git hooks

`scripts/hooks/` holds `pre-push` (refuses direct pushes to `main`, changed rails that `scripts/sweep_rails.py` has
not tried, and a changed test with a bare time limit, going by the commit pushed, not the files in the folder), which the first test run in a clone has its `.git/hooks` start (`scripts/install_pre_push.py`: each worktree runs its own version; not where a
hook or a `core.hooksPath` is set already), and `pre-commit` (refuses a half-bump), inert until
`git config core.hooksPath scripts/hooks`. In emdash
worktrees they don't fire, so the guards above are what covers that flow. `--no-verify` bypasses
either, and is almost always the wrong call: they catch earlier what the ruleset and the required checks
enforce server-side anyway.

## Fleet auto-update

Fleet agents run from a **versioned plugin cache**, not their repo, so a merge to an agent's `main` is
invisible to the running harness until the cache moves. Two pieces, both shipped by canopy, keep it moving.

**A. Session-start auto-updater** (`plugins/canopy/hooks/fleet_session_start_update.py`; its module
docstring lists the opt-out and tuning variables). Registered `async` in `plugins/canopy/hooks/hooks.json`,
so on every session it discovers the fleet (canopy plus any plugin shipping `config/agent.json`) and for
each one pulls the marketplace clone, builds the new version in `~/.claude/plugins/canopy-update-staging/`
(`build_and_swap`), runs `preflight`, renames it over the version-keyed cache dir, and patches
`installed_plugins.json`. It also reinstalls the `canopy` CLI when it is behind the marketplace clone.

- **Not in a cloud runner's session.** The plugins are read-only there, so it logs one line and stops, and
  running it by hand does nothing. The runner updates the machine itself (canopy-web `cloud_runner.py`,
  `maybe_self_refresh`); `canopy wait plugin <version>` says when a version is installed.
- **What is copied.** The plugin's working tree, untracked files included (a provisioner stages
  `.gws-sa-key.json` / `.env` into an agent clone, and a directory-source plugin reads them from its
  root), minus `.git`, `node_modules`, Claude Code's ephemeral worktrees (`EPHEMERAL_PATHS`) and any
  dangling symlink. An agent's directory marketplace is its working clone, so a subagent worktree there is
  a stale whole-repo checkout, and one dangling link in one would abort every update. `node_modules` is
  hard-linked, never copied: the version keeps its own, or links the clone's, and the plugin's installer
  (`bin/<name>-install-deps`, else `npm install --ignore-scripts`) brings it to the lockfile. A cloud runner reports
  a plugin that lags its clone in its `plugins` health check.
- **At once, for one plugin: `--refresh <name> --clone <path>`.** The session-start run is `async`, so a
  session loads the version installed before it began. `--refresh` installs the clone's HEAD now, without
  fetching, and is one `git rev-parse` when nothing changed. A cloud runner calls it right after pulling
  an agent's clone at claim, so the turn runs what was pulled; `canopy agent prepare` calls it for an
  installed directory plugin, the agent's own and each `required_plugins` entry. A per-plugin lock keeps
  it and the session-start run from building the same plugin at once; the registry write has its own.
- **Never in place.** Running sessions execute from the version dir, and a commit without a bump lands in the
  same one, so the swap is two renames; the old tree is kept under `retired-*` for a day. A failed build,
  preflight or swap (Windows refuses to rename a dir in use) leaves the installed version untouched and the
  registry unpatched; the next session retries.
- **Channel:** a repo that publishes a `fleet-stable` tag is followed at that tag; without one, at `main`.
  `.github/workflows/fleet-stable.yml` moves the tag to the newest main commit that passed every required
  check. There is no soak or canary stage: a bad change is fixed forward. A machine follows `main` with
  `CANOPY_FLEET_CHANNEL=main` or `main` in `~/.claude/canopy/fleet-channel`. A tag that is not on main is
  ignored, and a machine already ahead of the channel is never moved back, so a rollback is a revert on
  main promoted by hand (run the workflow with `sha`). Repo variable `FLEET_HOLD=1` freezes the tag.
  `/canopy:update` installs `main`.
- **Preflight:** the staged `hooks/hooks.json`, `plugin.json`, `config/gating.json` and gating baseline must
  parse, and for canopy each PreToolUse guard must run under this machine's python, allowing a plain
  command, with the gating guard blocking a raw send. Guards fail closed, so one that cannot start would
  block every tool call. Detection is **SHA-driven** (installed `gitCommitSha` vs the channel ref), so it
  self-heals when a version bump was forgotten. The version bump is for label honesty, not for delivery.
- **Windows exec form** (`windows_exec_form`, canopy only, and only where `sh` cannot start a child
  process — the probe forks, because MSYS sh can start and still fail every fork; once a box needed it,
  `~/.claude/canopy/hooks-exec-form` keeps every later install in exec form): after the
  mirror and runtime sync, before preflight (and in `--sync-cache`, which `/canopy:update` runs), the staged
  `hooks/hooks.json` is rewritten from `sh python.sh …` to
  `<System32 cmd.exe> /d /c if exist <launcher> <python> <launcher> [--guard] <script> [args]`, where the
  launcher is the version's own `hooks/hook_launch.py` (the sh form is kept beside it as `hooks.json.sh`, the
  source for reruns until a fresh sync brings a new one). No token has a quote or a space (components that
  need it use 8.3 names), because quotes inside an exec-form argv reach Python intact and split the path,
  which blocks every tool call. `hook_launch.py` keeps python.sh's rules; `if exist` lets a session that
  outlives its version dir exit 0. The interpreter is `py -3`, then `python3`, then `python`, from the
  registry PATH (no venvs, no WindowsApps stubs). Every guard is spawned through cmd.exe against the staged
  files first. If that fails, the version is not swapped in: hooks left on an `sh` that does not run would
  include the updater itself. A box whose hooks are still on sh cannot run the session-start updater, so
  from PowerShell run `py -3 '<installPath>\hooks\fleet_session_start_update.py' --exec-form` (or the
  marketplace's `--sync-cache` when the installed version predates it); `canopy doctor`'s Hook launch check
  prints the exact command. All of this rewrites the cached copy only. A relative-path plugin in a directory
  marketplace loads in place from that checkout, so its tracked `hooks.json` stays on sh: the doctor checks
  that file and says to install canopy from its GitHub marketplace instead.
- **High blast radius, so built to be inert:** `async` (never blocks startup), non-blocking locks,
  timeout-bounded subprocesses, all errors swallowed, one line per run to
  `~/.claude/canopy/fleet-update.log`, nothing on stdout.

**B. Bump-on-every-merge (per-agent repo; canopy owns the template).** An `auto-version-bump.yml` workflow in
each agent repo bumps the PATCH version in `plugin.json` + `marketplace.json` on every merge to `main`, which
keeps the label and `claude plugin list` honest. The agent factory (`canopy create-agent`) stamps it into new
agents (`packages/canopy_agent_factory/canopy_agent_factory/_factory.py`, `_AUTO_BUMP_WORKFLOW`). GITHUB_TOKEN
pushes don't retrigger workflows and the bump commit carries `[skip bump]`, so it doesn't loop.
