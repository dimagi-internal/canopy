# Using canopy — read this before you answer a question about how canopy works

> **Fleet-canonical (canopy agent-core).** It ships with the plugin, so a fix reaches every agent
> through `/canopy:update`. An agent's own `CLAUDE.md` carries only a pointer to this file, never a
> copy of it: canopy moves fast, and a copy goes stale in the repo where nobody is looking.

## The rule

A question about how canopy works ("how do my kids get Bailey?", "what do I approve?", "does this
run on a runner?") is answered in three steps:

1. **Read the page** below that covers it.
2. **Verify the specific claim against something that cannot drift** before you assert it:
   - the CLI: `canopy <command> --help` (e.g. `canopy agent use --help`);
   - live state: `who_is_asking`, `canopy agent doctor`, the canopy-web MCP (roles, membership,
     vault members, the agent's record);
   - the code: `canopy` (`src/orchestrator/`) and canopy-web (`apps/`).
3. **Say which it was.** "Docs say X; `--help` confirms it" or "docs say X; the code says Y — the
   doc is stale, filed as <task>". An answer resting on docs alone is labelled as such and is never
   the recommended path.

Two things are not evidence: how **this** session happens to be running (a cloud runner with the
vault open tells you nothing about how a person's own Claude Code works), and your own earlier
answer. If a person pushes back, re-read the page; don't build a new architecture from tool names.
If your recommendation contradicts a page you have just read, say so and reconcile it before sending.

## The two things that get confused

- **Plugin vs instance.** A *plugin* is an agent's code (skills, rails, persona) installed from its
  GitHub repo — or, for a **stored agent**, from a git repo canopy-web hosts, which runners and
  `canopy agent use` clone (`canopy agent definition clone` gives a person a working copy whose
  branches push back as drafts; `export --to-github` moves it to GitHub). It carries whatever a
  GitHub-hosted agent can (scripts, tests, hooks, MCP servers, subagents, binaries), and its tests
  run before a draft goes live. A stored agent changes itself only by proposing a draft
  (`canopy agent definition edit`, or a pushed branch). It publishes that draft itself on a turn
  whose asker holds `agent_edit` (in the envelope's `permissions`: the rule under which a GitHub-hosted
  agent merges in its own repo, [own-repo.md](own-repo.md)), asking first when the turn's mode says
  to; on any other turn its admins are asked to approve it.
  An agent's drafts need a person only for ITSELF on those other turns, or when no agent that administers the target
  publishes them: an agent that administers ANOTHER agent (the agent that created it does) drafts,
  publishes and rolls back that agent's definition signed in as itself, recorded as "<slug> (agent)".
  Convert, export and detach stay a person's. An *instance* is canopy-web's `Agent` record: identity, workspace, vault. A local
  install is bound to exactly ONE instance (`/<plugin>:setup`).
- **Two ways to run an agent, both normal.** *Use it yourself* in your own Claude Code
  (`canopy agent use <slug>`, then `/<slug>:turn`), or *let it run on its own* on a runner
  (schedule, email, dispatch). The marketplace and the canopy-web MCP are how you **set up** the
  first way; they are not an alternative to it. The canopy README says "Agents are used by
  installing their plugin, not remotely."

## Testing as a member: test accounts

An agent tests a workspace as one of its people with a **test account**, set up once and driven
with nobody involved. Never ask an owner to sign in as an account and paste you a token.

- **A made test person** (no Google step, no invite): `canopy test-person create --workspace <ws>
  --email <address> --role <app_member|viewer|editor> [--scope '<json>'] --vault-name <NAME>`, run on
  a machine that runs you (your runner, in a turn). The address is on the workspace's own verified
  mail domain. canopy-web locks the token to that machine and the command stores it in YOUR vault
  under your vault key, in one step (the `create_test_person` tool cannot: it answers
  `cli_required`). Use it for pages, app actions and the app's chat panel. It can never accept an
  invite or sign in with Google.
- **An adopted real account** (to test invites, Google sign-in, "Different address", first landing):
  `canopy test-person adopt --workspace <ws> --email <existing> --vault-name <NAME> --reason "..."`
  (or the `adopt_test_account` tool). It files an approval; a workspace owner who administers you
  approves it once with a passkey (send them the `approval_url`). Then `canopy test-person token
  --workspace <ws> <user_id>` makes its token and stores it in your vault. The account keeps its
  Google sign-in, invites and email.
- **Keep it alive yourself:** `canopy test-person renew --workspace <ws> <user_id>` (or
  `renew_test_person`) before `expires_at` (at most 90 days). `canopy test-person delete` removes a
  made one and only releases an adopted one.
- **A browser as the account:** trade its token for a session cookie
  (`POST /api/debug/mint-session/` with `Authorization: Bearer $<VAULT_NAME>`), set it in Playwright,
  and drive the real UI, the app's chat panel included (a test account's minted session may mint the
  panel token; nobody else's may).
- **Signing in as it with Google** (the real Google sign-in: gate, invites, "Different address",
  first landing), never through Google's page: the owner delegates the account's Google sign-in to
  you once (`/w/<ws>/agents/<you>/connect/google`, account = the test address, signing in to Google
  as it). Then each run: `canopy cred google-token --delegated <address>` gives a file whose
  `id_token` is Google's signed identity for it; POST it to `/accounts/google/login/token/` as form
  fields `credential=<id_token>`, `g_csrf_token=<x>`, `next=<path>` with a cookie `g_csrf_token=<x>`
  (Playwright: `context.request.post`, so the session lands in the browser). canopy-web takes this
  only for an adopted test account; for a person it is refused. Its Drive and Docs: the same file's
  `access_token`, with gog or the REST APIs.

Verify against canopy-web [access.md](https://github.com/dimagi-internal/canopy-web/blob/main/docs/architecture/access.md)
§ Getting into a workspace and `list_test_people` before you claim a rule here.

## Where the truth is

| Question | Read | Then verify with |
|---|---|---|
| How do I use / run an agent? Local vs runner | `docs/running-an-agent.md` | `canopy agent use --help`, `canopy agent runs-as` |
| How does a person get an agent's plugin? The `canopy-agents` catalog | canopy-web [plugin-marketplace.md](https://github.com/dimagi-internal/canopy-web/blob/main/docs/architecture/plugin-marketplace.md) | the catalog (`GET /plugins/marketplace.json`), `canopy agent use` output. A `marketplace update canopy-agents` that 401s while the headers helper gets a 200 by hand means the user-settings entry (the only place Claude Code runs the helper from) is missing: `canopy agents connect` |
| Who can do what; licences; turn modes | canopy-web [access.md](https://github.com/dimagi-internal/canopy-web/blob/main/docs/architecture/access.md), [roles.md](https://github.com/dimagi-internal/canopy-web/blob/main/docs/architecture/roles.md) | `who_is_asking`, `canopy agent read-mode get --slug <slug>`, `canopy agent sites list --slug <slug>` |
| Whose access an agent should use in another system: ask another agent, borrow its owner's, or its own account | `agent-core/whose-access.md` | the agent's `persona.md`, `agent_connections`, its vault's names |
| Runners, schedules, routing | canopy-web [runners.md](https://github.com/dimagi-internal/canopy-web/blob/main/docs/architecture/runners.md) | `canopy agent doctor`, the runner list |
| Which Claude Code / ACP adapter / Node a runner turn runs on; upgrading or rolling them back; Claude artifacts (Slides…) in a turn | canopy-web [upgrading-the-runner-stack.md](https://github.com/dimagi-internal/canopy-web/blob/main/docs/runbooks/upgrading-the-runner-stack.md) | the runner's `claude_cli` health check, `python3 runner/packaging/bump.py` in canopy-web, the agent's `cli_features` (`GET /api/w/<ws>/agents/<slug>/runtime`) |
| Setting up / vaults / device grants | `docs/architecture/agent-setup-lifecycle.md` | `canopy agent doctor`, the agent's vault members |
| Stored agents (repo hosted by canopy-web): create (with files: `--from`), drafts, publish, rollback, clone, convert/export | `docs/architecture/stored-agents.md` | `canopy create-agent <slug> --stored --workspace <ws> --from <dir>`, `canopy agent definition show --slug <slug>`, `canopy agent definition --help` |
| Sessions an agent starts: who owns them (managed vs handoff), closing, handing off, the reaper | `agent-core/turn.md` § Spawning sessions: managed or handoff; canopy-web [session-ownership.md](https://github.com/dimagi-internal/canopy-web/blob/main/docs/architecture/session-ownership.md) | `canopy sessions children`, `canopy agent dispatch --help`; test it: `canopy sessions smoke --agent <slug>`, `sessions doctor`, `sessions reap`, `sessions settle`, `sessions nudge-handoffs` (dry runs unless `--apply`) |
| Handing something to another agent: a question it answers, or work it does | `agent-core/turn.md` § Spawning sessions: managed or handoff | `canopy agent ask --help` (an answer, nothing outbound), `canopy agent dispatch --help` (work), `canopy agent turns --slug <agent>` (how it went) |
| An agent's secrets: where they are declared (its vault, no list in its repo), who stores one, asking for one | `agent-core/agent-runtime.md` § One declaration | `canopy agent doctor`, `canopy agent cred request --help` (a manager sets or deletes it), `request_agent_secret` (a person types a value the vault already names) |
| What the person sees on a canopy page | `current_page`: the page, its `backing_tool` or the `reads` it made | run the tool it names, with your own access |
| Learning and coaching: who may operate a learner, who coaches a workspace, reviewing sessions | `agent-core/learning-and-coaching.md` | `brain_state`, `list_coaches`, `canopy coach whoami` |
| Where a skill belongs: canopy, a specialty or one agent; testing whether guidance helps | `agent-core/where-skills-belong.md`; the `blind-compare` skill | the skill list, `open_project` |
| Words used here (plugin, instance, runner, local turn…) | `docs/GLOSSARY.md` | — |
| How this repo's docs are kept honest | `docs/documentation.md` | — |

Docs are on GitHub (`dimagi-internal/canopy`, `dimagi-internal/canopy-web`); canopy is public, so
`https://github.com/dimagi-internal/canopy/blob/main/docs/<page>` reads without a login. If a page
is missing, wrong, or you had to guess: say so in your answer and file it (a board task or a canopy
issue). That is how the docs improve.
