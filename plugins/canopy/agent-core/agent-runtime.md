# Agent config + secrets — where every value lives

> **Fleet-canonical process (canopy agent-core).** Where an agent's configuration values live and
> how they reach a turn. Read this before adding ANY new id, key, folder, or account to an agent.

## Sibling rule: CODE lives in canopy, CONFIG lives in the agent

The rule above governs *values*. This one governs *files*, and it is the same idea one level up:

| Belongs to the agent repo | Belongs to canopy |
|---|---|
| `config/agent.json`, `config/gating.json` (its own rails + `channels`) | the gating **engine** (`agent-core/gating_guard.py`) |
| persona, domain skills, its own `bin/` capabilities | the publishing engines (`canopy gdoc` / `canopy gsheet`) |
| anything genuinely specific to what this agent *is* | anything every agent would want identically |

**If a file would be byte-identical in every agent repo, it does not belong in an agent repo.**
Ship it with the plugin and have the agent load it, so a fix reaches the fleet via
`/canopy:update` instead of N pull requests.

Do not fork the engine into an agent: a copy stops receiving fixes and rails silently stop working.
The engine ships with the plugin (`gating_guard.py`); each agent's `hooks/gating_guard.py`, if one
exists, is only a loader.

**Hook registration is canopy's, not the agent's.** Agent plugins install at user scope, so a hook an
agent plugin registers fires in EVERY session on the machine. canopy registers the one gating hook
(`agent-core/gating_guard.py --session`); it works out whose session it is and applies the fleet
baseline plus that agent's `deny` list (resolution order: `gating_guard.py` module docstring
§ Whose rails). An agent repo keeps `config/gating.json`, sets `CANOPY_AGENT` in
`.claude/settings.json` `env`, registers **no** PreToolUse gating hook and ships no
`hooks/gating_guard.py`. A leftover loader is harmless (the engine stands down outside its own
agent's session); `canopy agent doctor` / `canopy fleet-align` flag it.

## The one rule

**No environment-varying value is committed to git.** Not a password or API key — and *also not* a
Drive folder id, doc id, sheet id, or script id. The fleet runs in **multiple environments** (your
laptop, the cloud runner, a fresh box) and those values differ per environment/Workspace. A literal
in a repo can't vary; a **credential in the agent's Canopy vault** can.

> **The test is NOT "is it sensitive?" — it is "does this differ between environments?"**
> If yes → it goes in the vault. "An id isn't a secret" is true and irrelevant.

## One declaration — the agent's Canopy vault

**An agent's secrets are named in exactly one place: its Canopy vault on canopy-web** (the
agent's Settings → Security tab). Each stored name is one env
var: `canopy cred env --agent <slug>` (laptop, `/<agent>:setup`) and a runner's prepare write
`~/.<slug>/.env` straight from it — no template is read. The vault's names are also what
canopy-web hands a runner and what its undeclared-read alert checks.

A value **every agent in a workspace** uses — the fleet's gog OAuth clients `gog-oauth-client`
and `gog-oauth-client-web` — lives ONCE in that workspace's vault (dimagi: `dimagi/Shared`),
layered under each agent's own; no agent repeats it.

So an agent repo names **no secret and no vault**:
- **No secrets list in the repo.** A template or manifest naming the agent's secrets is a second
  list that drifts. The vault is the list.
- **No `runtime.yaml`.** Nothing reads one; capabilities publish from their `capability.yaml`
  (see § No agent ships a `runtime.yaml` below).
- **`config/agent.json`** keeps identity (mailbox, `gog_client`) — facts, not secrets.

## Your own scripts are checked too: `"smoke"`

A service that answers does not prove your script works: the script finds its own sign-in and
files. List in `config/agent.json` the commands that show it, each one that changes nothing:

```json
"smoke": [{"name": "Weekly report", "run": ["bin/weekly-report", "--dry-run"], "timeout": 60}]
```

`canopy agent doctor`, and so every readiness check, runs each once from the repo's root. `run`
starts with a file of the repo and there is no shell. A command with an argument that plainly
writes (`--send`, `--apply`, `--publish`, `--delete`, `--fix` and the like) is not run, and is
reported. One that fails is a problem to fix; it never makes the agent count as unable to run.
The report says its exit code and the type of exception, never what it printed, which may hold
a secret: run it yourself to read that. At its timeout (60 seconds unless given, 300 at most)
it is ended with everything it started.

## The gog client — never type one

Every raw `gog` call names the mailbox (`-a <mailbox>`) and takes its client from
**`canopy email client`**, the one rule every gog caller follows — the canopy engine, the
runners, MCP servers, agent scripts and the lines in these procedures:

```bash
gog gmail search "is:unread" -a <your-mailbox> --client "$(canopy email client --repo .)"
```

It prints the client this machine should use for the agent's mailbox: the declared
`gog_client` when this machine holds a token under it; else the fleet client it does hold —
`canopy`, then `canopy-web`; else the single other client holding the mailbox. `canopy` and
`canopy-web` are ONE Google app with two ways to sign in (a laptop's `gog login`, and
canopy-web's "Connect Google" button, which can only mint under the Web client), so
a mailbox signed in either way works. Hardcoding `--client canopy` breaks the second
way; omitting `--client` leans on gog's `account_clients` map, which nothing keeps in step.
Code calls the same rule directly: `agent_email.reconcile_client` (Python) or
`canopy email client --json` (anything else).

## How a value reaches a turn

Every env var an agent needs is resolved from its Canopy vault into a **worktree-clean global env
home** (`~/.<agent>/.env`, mode 0600). emdash runs each turn in a fresh worktree, so a repo-local
`.env` would vanish; the global home is read by every worktree via `bin/_env.py`.

### Setup: `canopy agent env` — bind ONE instance, fill the env

Every agent's `/<agent>:setup` calls `canopy agent env --plugin <plugin>`: it binds this install to
one instance of the plugin (canopy-web's Agent record) and fills `~/.<plugin>/.env` from that
instance's vault. An install never switches instance by accident (re-binding needs `--force`) and
the command never prompts. Contract and flags: `src/orchestrator/agent_instance.py` module docstring
and `canopy agent env --help`. A refusal names its own fix; `canopy agent use <slug>` says what this
computer still needs (sign-in, device key, a grant, your licence).

**Non-env credential FILES** (something an SDK/CLI wants as a JSON file on disk, e.g. a gog
OAuth-client json, a service-account key) are credentials in the vault like any other; code that
needs the file writes it from the value (`canopy cred exec --agent <slug> --ref NAME -- <cmd>`
puts one value in a child's environment without writing a file).

**A value with line breaks** (a PEM private key, a licence file) is stored as it is and read the same
way on every runner: `canopy cred exec --ref NAME -- <cmd>`, where `<cmd>` finds it in `$NAME`. For a
tool that wants a file: `canopy cred exec --ref NAME -- bash -c 'tool --key <(printf "%s\n" "$NAME")'`
(storing trims the last line break, which some key readers need back). Don't parse
`$CANOPY_AGENT_ENV_FILE` for it: there it sits on one encoded comment line, which
`bin/_env.py` and shells skip (`src/orchestrator/agent_env_file.py`).

**A stored value a turn cannot be handed** (a name that is no variable name, such as `signing.pem`; a
NUL byte; over 128 KB; a vault this runner cannot open) is named at the start of the turn, in
`$CANOPY_VAULT_GAPS`, in the runner's `env.<slug>` check, and by `canopy cred exec --ref`, each with what
to do. Read that before asking a person to store it again.

## Session identity — resolve through `canopy cred`

**Recommendation for every agent and every agent-identity MCP server:** don't resolve
secrets by hand and don't read a key bundled in plugin data. Ask the broker:

```bash
canopy cred check --agent <slug>   # exit 0 = this session may act as <slug>; 3 = refused (stderr says why)
canopy cred env|refresh|sync|exec --agent <slug> ...   # `canopy cred --help`
# sync is what the SessionStart hook runs (hooks/agent_session_start.py); exec puts the env in <cmd>'s process ONLY
```

- A **runner turn** may act only as its own agent; a **human** session may act as an agent when
  canopy-web says they are its runner operator / owner / admin (or hold a licence and are in their
  own local turn). Details: `docs/architecture/session-identity.md` § Canopy Vault.
- `~/.<slug>/.env` is the file `canopy cred env` writes, so `bin/_env.py` and every `bin/` script
  keep working unchanged.
- An MCP server that acts as an agent (ace-gdrive, chrome-sales gdrive; canopy-gws when registered) calls
  `canopy cred check --agent <its agent>` before acting and, on non-zero, returns the stderr as
  its refusal — **never** falls back to a bundled key.
- **A script's canopy-web token comes from `canopy agent token --slug <slug>`** (piped, never a
  terminal), not from reading `CANOPY_WEB_PAT` or `~/.<slug>/.env` itself. It answers exactly as
  the canopy CLI does: a person's local turn acts as that person, a runner turn with the login
  canopy-web issued for it, else the stored PAT while one exists; never the operator's
  workbench-token. Non-zero exit = no identity, with the reason on stderr. A script that reads
  the stored PAT directly acts as the agent inside someone's local turn, and stops working when
  the stored PAT is retired. `canopy agent doctor` enforces
  this (check *canopy-web token source*, `agent_doctor.py::TOKEN_SOURCE_MARKER`): it fails an agent whose script reads `CANOPY_WEB_PAT`
  without asking canopy first, or names the workbench-token. A script that must act as someone
  else on purpose (a runner-owner tool) says so with a `canopy-token: allow (<why>)` comment.

Contract and exit codes: `docs/architecture/session-identity.md` in the canopy repo.

## A credential you leaked — rotate it yourself, now

**The moment you learn a secret of yours went somewhere it does not belong, rotate it in the same
turn — before you finish what you were doing, and without asking first.** "Somewhere it does not
belong" means: sent to a host that is not the service it is for (a third-party CDN, a tracker, an
analytics endpoint), pasted into a chat, an email, an issue, a PR or a log, committed, or written to
a file another agent or person can read. Do not weigh the odds that anyone saw it — the CDN that
"surely doesn't log auth headers" is the reasoning a leak hides behind. Rotating your own credential
can only shorten the old one's life, so it is never a decision that needs a human; waiting for one
is the failure.

- **The canopy token this session holds** (an env dump, a printed header): `canopy cred revoke-current`. It
  ends exactly that token at once, says whether it was your turn's, your session's or your stored login, and
  checks it is dead. It makes no new one, so your canopy access may end with it: save what must be saved first
  only if that takes seconds. If it was a turn's or session's login, you are done: nothing else needs rotating.
- **Your stored canopy login (`CANOPY_WEB_PAT` in your vault)** — rotate it yourself, on a machine that runs you (your
  runner, in a turn): `canopy agent rotate-own-login --reason "<where it went>"`. canopy-web locks
  the new token to that machine and the command stores it as your `CANOPY_WEB_PAT` under your vault
  key (the `rotate_own_pat` tool cannot store it: it answers `cli_required` and changes nothing).
  Once stored, the old one keeps working 24 h so your other boxes don't break, then is revoked; if
  the command fails, nothing changed, so run it again. Then `canopy cred sync` (or `canopy agent
  env`) on this box, and confirm a call with the new token works.
  **A rotation is not done until the LEAKED token is dead or dying — check, don't assume.** Read
  your rotation history (`GET /api/agents/<slug>/pat-rotation`, as an admin, or ask your owner): a
  `self` row whose detail says "nothing revoked" means no revocation was scheduled. Then list your tokens
  (`GET /api/tokens/`), find the leaked one (the long-lived one, not the new `<slug> agent
  (rotated …)`), revoke it (`DELETE /api/tokens/<id>/`), and confirm the leaked value now gets
  401. canopy-web retires the token you called with, but verify either way.
- **The GitHub token a person lent you** — it is not in your vault, so `request_agent_secret` refuses
  it, and only the person who lent it can replace it. In your FIRST message about the leak, give them
  the steps with their links, in this order: (1) make a new token at the `create_url` from your GitHub
  record (`get_agent_github`; its `token_steps` say what to pick); (2) paste it on your settings page,
  `<canopy-web>/w/<workspace>/agents/<slug>/settings/accounts#cred-github`, never in the chat; (3) delete
  the leaked one at https://github.com/settings/personal-access-tokens. Record the same steps as a board
  task waiting on them. It is not over until the leaked token is deleted.
- **Any other secret** (a gog token, an API key, a vault credential) — you cannot mint a replacement,
  so the request IS the action: ask your owner right away with `request_agent_secret` (it puts a
  card in front of them) naming the secret and where it went, and record it as a board task. Never
  leave it in a closing summary as something for them to notice.
- **Close the hole, then say so.** Fix what leaked it in the same turn, and tell the people you are
  reporting to that it leaked, where, and that it has been rotated — in the summary and in any email
  about the work. A leak you fixed silently is a leak nobody can audit.

## Adding a new value — the recipe

A credential for another system comes after the decision that the agent should have its own access
there: [whose-access.md](whose-access.md).

Store it in the agent's Settings → Security tab on
canopy-web (or `canopy vault zk set --agent <slug> <NAME>`, value on stdin), named as the env var
it becomes; a value every agent in the workspace needs goes in the workspace vault instead
(`canopy vault zk set --vault <id> <NAME>`; ids from `canopy vault ws list`). Then
`/<agent>:setup` or the next runner prepare materializes it, and code reads the env var. Nothing
in the agent repo changes.

## No agent ships a `runtime.yaml` — capabilities publish from `capability.yaml`

There is no repo-root `runtime.yaml`: nothing reads one, and its secret names would be a second copy
of what the vault holds. An agent is prepared by `canopy agent prepare` and its env filled by
`canopy cred sync` from the vault (`docs/architecture/agent-setup-lifecycle.md`).

- **Adding a value → store it in the agent's Canopy vault** (§ One declaration). Nothing in the
  repo reaches an agent's env.
- **Publishing a capability** (a machine or pool the agent leases from canopy-web) → ship a
  `capability.yaml` per capability in the agent's repo (ACE: `infra/capabilities/*/capability.yaml`)
  and run `canopy-runtime publish-capabilities --dir infra/capabilities --agent <slug>`.
  The list is the agent's complete set: canopy-web retires any capability it leaves out and
  releases its live leases, so use `--dir`, which refuses an empty directory.
- **Do not add one back.** A file that nothing reads drifts, and an agent that adds it has
  declared something no one will ever act on.

## Related

- `deliverables.md` — the Drive filing standard; its `<Agent>` root is `$GDRIVE_ROOT_FOLDER`,
  a vault-resolved value under this standard.
- `turn.md` — the turn procedure these values make possible.
