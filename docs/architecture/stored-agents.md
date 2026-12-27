# Stored agents — the canopy side

A **stored agent** has no GitHub repo. Its whole definition (everything a GitHub-hosted agent's repo
holds) is a git
repository hosted by canopy-web: a draft is proposed, an agent-admin publishes it (a person, or ANOTHER agent that administers it), there is a
live revision and rollback. canopy-web's half (models, file policy, API, UI) is its
`docs/architecture/stored-agents.md`. This page is what canopy does with it.

**Rule: a stored agent's definition is a real git repository hosted by canopy-web, and its dir on a machine is
an ordinary clone of it.** Everything downstream of "a clone at `AGENT_ROOT/<slug>`" stays as it is:
worktrees, `claude plugin marketplace add <dir>`, the fleet updater's `refresh_plugin` / `off_release_branch` /
`build_and_swap`, `agents_unprepared` all see a repo. A change is a draft, through canopy-web's API or by
`git push` to a branch; only a publish moves `main`.

## The repo

Served over smart HTTP at `<canopy base>/git/<workspace>/<slug>.git`. Whoever may draft may push a branch; a
push to `main` or a tag is refused for everyone, as to a protected branch. canopy-web reports it as `definition.git_url` on the agent
detail, `/runtime` and `credentials/resolve`.

| Ref | Is |
|---|---|
| `refs/heads/main` | the LIVE published definition |
| `refs/heads/<branch>` | an open draft; `draft` when nobody names a branch |
| `refs/tags/r<N>` | published revision N |
| `refs/heads/imported` | history imported from GitHub by `convert --with-history` (people only) |

`revision` and `root_sha256` keep their API meaning: N is the `r<N>` tag on a commit, and the root is
`agent_definition.manifest_root` over that commit's tree (canopy recomputes it locally from the checkout).

**Auth.** `Authorization: Bearer <token>`, or Basic with the token as the password: a runner's token for an
agent it may hold, a person's with read on the agent, or the agent's own login. canopy passes the token for ONE
git command at a time, as the command-scoped config `http.<scheme://host>/.extraHeader` (git's
`GIT_CONFIG_COUNT`/`GIT_CONFIG_KEY_n`/`GIT_CONFIG_VALUE_n` environment, the env form of `git -c`, so it is not in
`ps` either), with credential helpers and the terminal prompt off. **The token is never written to
`.git/config` or put in the remote url** (pinned in `tests/test_agent_materialize.py`). The header is scoped to
canopy's host, so a redirect elsewhere never carries it. Needs git >= 2.31.

## Materialize / sync (`src/orchestrator/agent_materialize.py`)

`canopy agent materialize --slug S --dest D [--revision N|live] [--runner]`:

1. Where: `git_url` from the caller (`agent prepare` passes the resolve payload's), else `GET /api/agents/S/runtime`,
   then the agent detail. With no `git_url` in either, `<base>/git/<workspace>/S.git` from the detail's workspace
   (or the workspace in a legacy `canopy://` origin). `--runner` reads with the runner's token (`$CANOPY_TOKEN`,
   then this box's runner session); otherwise the person's login (in a turn, the agent's). A 401/403 as a
   person's token on a runner box retries as the box's runner session.
2. Fetch with the token and `git reset --hard origin/main` (or `r<N>`): tracked files are replaced exactly,
   untracked and ignored files (`.env`, `node_modules`, state) stay, and nothing in the working tree moves when
   the fetch fails. The exact steps, the JSON line it prints and its `changed` flag: the module docstring and
   `canopy agent materialize --help`.
3. `canopy.slug`, `canopy.revision`, `canopy.root-sha256` are recorded in the repo's git config. One
   materialize per dest at a time (`.<dest dir name>.materialize.lock` beside it, `src/orchestrator/agent_materialize.py::_DestLock`).

**A `canopy://` origin.** A dir whose origin is `canopy://<ws>/<slug>` (one orphan commit per revision) is
converted in place by the same steps: origin is set to the git url, fetched, reset; untracked files stay. Its
first sync reports `changed: true` (HEAD moves from the orphan commit to the real one), so the fleet updater
reinstalls once.

**Exported agents.** When canopy-web says `source: repo` (the agent moved to GitHub), a stored dir at the dest is
repointed: origin becomes `https://github.com/<o>/<n>.git`, the `canopy.*` config goes, and the line says
`"source": "repo", "repo_url": …`; the caller's ordinary repo path (pull / fetch + reset) takes over. Export
pushes main with its whole history, so the local HEAD is an ancestor and the pull is a fast-forward. With no dir
at the dest it is an error naming the repo.

`canopy agent sync --slug S [--runner] [--dest D]` is the stored agent's `git pull`: the same thing into
`$AGENT_ROOT/S` (`--runner`) or `~/.canopy/agents/S`, creating it when missing, refusing a dir that is a GitHub
clone. Same JSON line, exit 0. With `--doc-url` it is the manager-sync post instead
(`canopy agent sync --help`).

A stored dir is recognised by its origin: under `<canopy base>/git/` (base = `$CANOPY_WEB_API_URL`, default
`https://canopy.dimagi.com`), the legacy `canopy://`, or (another canopy-web, e.g. staging) the shape
`…/git/<ws>/<slug>.git` together with a recorded `canopy.slug`.

## Where it is called

| Caller | What it does for a stored agent |
|---|---|
| `canopy agent prepare --runner` (`agent_prepare.py::step_repo`) | the resolve payload's `definition.source == "stored"` (or no repo and a stored dir) → materialize from `definition.git_url` into the clone dest instead of cloning GitHub. A stored dir whose agent is now `source: repo` is repointed at the GitHub repo and pulled. Later steps are unchanged. |
| canopy-web's runner (`cloud_runner.py`, the laptop runner) | `agent prepare --runner` to stage; `agent sync --runner` where a repo agent is `git pull`ed. Runner code that inspects an origin must accept `<base>/git/` as well as `canopy://`. |
| `fleet_session_start_update.py::update_one` | a stored origin → no bare `git fetch` (it would carry no token); `canopy agent sync --slug S --dest <clone>`, then the usual `build_and_swap` + `patch_registry` when HEAD moved (the cache dir is keyed by plugin.json's version, `0.<revision>.0`). If the sync repointed the dir at GitHub (exported), the ordinary fetch path runs. |
| `canopy agent use S` (`agent_use.py`) | agent detail says `definition.source == "stored"` → materialize into `~/.canopy/agents/S`, `claude plugin marketplace add` that dir and install `S@<its marketplace name>`; it needs no catalog |
| `canopy agents connect` (`workspace_cli.py`) | the person's `canopy-agents` catalog lists stored agents as `url` sources on `<canopy base>/git/…`; when it lists one, connect registers `canopy agent definition credential` in the person's global git config for canopy's host only (`register_git_helper`), so Claude Code's own clone signs in. A helper they already set for that host is left alone. |
| `canopy agent-publish register` / `skills` (`agent_web.py`) | refused, pointing at `canopy agent definition edit`; the sync/tasks verbs skip their implicit register |

## Changing one

- `canopy agent definition show|files|cat <path>|diff` read it; `edit --set <path> <file> --delete <path> -m <msg>`
  (text or binary; an executable file stays one)
  (`--branch B`) creates or replaces the draft on that branch, on the live base; drafts on other branches stay.
  A draft this turn did not save is replaced only when `--replaces N` names it.
  `publish <n|branch>` and `rollback <n>` are an admin's:
  a person, or ANOTHER agent that administers the target, signed in as itself (its PAT, OAuth or turn
  login); `discard <n|branch>`. A stored agent edits ITSELF only by proposing a draft (canopy-web files an
  approval to its owner and admins). On a turn whose asker holds `agent_edit` (the
  envelope's `permissions`: its owner, admins and editors, its own schedules; the turns on which a repo agent may
  merge in its own repo) its turn login publishes and rolls back itself, its tests passing, and no approval is
  filed; on every other turn it is refused. The turn's mode still says whether to ask first, and a `ship_grant`
  (repo `canopy:<ws>/<slug>`) says it need not. An agent's
  draft of an agent it administers files no approval: it publishes it. A draft needs a person only when it
  is the agent's own on any other turn, or when the drafting agent does not administer the target. An agent that creates an
  agent (`create-agent --stored`, or registering one) administers it, also after its ownership moves.
  Convert, export and detach stay a person's. canopy-web's rule: its `docs/architecture/stored-agents.md`.
- `canopy agent definition clone` makes a working copy (main, drafts, tags) with the token sent on that
  command only. Its credential helper (`canopy agent definition credential`, hidden) answers git's `get` with the
  canopy-web login, for canopy's host only, so a later `git pull` or `git push origin <branch>` works with nothing stored (`--help`).
- `canopy create-agent <slug> --stored` creates one in canopy-web and writes nothing locally; `--from <dir>`
  lays a local repo's tracked files (the ones `convert` would upload) over the scaffold as revision 1 in the
  same `POST /api/agents/stored`; `--mailbox` and `--google-account` go with it, and the reply says whether
  canopy routed the address (flags: `canopy create-agent --help`). Each refusal is said as what to do next
  (`src/orchestrator/agent_definition_cli.py::stored_create_error`).

## Moving between canopy and GitHub

- **In:** `canopy agent definition convert --from <dir> [--with-history]` turns a repo agent into a stored one: its
  tracked files become revision 1, each with its executable bit. Paths canopy-web generates
  (`.claude-plugin/marketplace.json`, `bin/<slug>-email`) are not uploaded; refused ones (links, submodules) stop
  it unless `--drop-refused`. `--with-history` adds `bundle_b64` = `git bundle create - main`
  (the repo must have `main`); canopy-web imports it to `refs/heads/imported` and makes revision 1's parent its
  tip. A body above `src/orchestrator/agent_definition_cli.py::MAX_CONVERT_BODY` (canopy-web's request cap less
  slack) is refused client-side, and a server 413 likewise, both with the files-only hint. `--dry-run` prints the plan (with the bundle's size).
- **Out:** `canopy agent definition export --to-github OWNER/NAME [--ref main]` calls
  `POST /definition/export {repo, ref, github_token}`: canopy-web pushes main + the `r<N>` tags to the EMPTY repo
  with the person's own GitHub token (from `GH_TOKEN`, `GITHUB_TOKEN` or `gh auth token`; used for that one push, never
  stored or printed; canopy-web holds no readable copy of the agent's delegation) and switches the agent to
  `source=repo`. `--push-myself` does the push from here instead: it
  checks the repo is empty (`git ls-remote` with your git credentials), bare-clones the canopy repo (token on that
  command only), pushes `main` + tags with YOUR git credentials (no canopy header), then calls
  `POST /definition/detach {repo_url}`. Either way the canopy repo stays as a read-only archive; runners and the
  fleet updater move to GitHub on their next pass (above).

## The policy shared with canopy-web

`src/orchestrator/agent_definition.py` is `canopy_sdk/agent_definition.py` from canopy-web's SDK, copied
unchanged (canopy does not depend on the SDK): change it there, then copy the file.

- `manifest_root(files)`: a revision's root. It MUST match the server byte for byte; the shared test vector is
  in `tests/test_agent_definition.py`.
- `check_tree(files, slug=…)`: the file policy as a pre-check, so `edit`/`convert` name the refused file before
  uploading. A definition holds what a GitHub repository may: scripts, tests, hooks, MCP servers, subagents,
  commands, binaries. The refusals and limits are canopy-web's `docs/architecture/stored-agents.md`; canopy-web is
  the authority on every write.
