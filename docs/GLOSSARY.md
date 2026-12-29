# Canopy glossary

One meaning per word. Use these terms in docs, skills and answers; each has an _Avoid_ line for the
wrong word people reach for. Where a term is defined by code, the code is named: if this page and
the code disagree, the code is right and this page is the bug.

**Plugin**: an agent's code — persona, skills, rails — installed into Claude Code from the agent's GitHub repo (`/plugin install <name>@canopy-agents`), or, for a *stored agent*, from the git repo canopy-web hosts (`canopy agent use <slug>` clones it and installs the clone). Code: `apps/plugins/` in canopy-web.
_Avoid_: "the agent" when you mean the installed code.

**Instance**: canopy-web's `Agent` record for an agent running in one workspace: identity, workspace, vault, runner settings. A local install is bound to exactly one instance.
_Avoid_: "plugin", "the agent's account".

**Catalog**: the marketplace `canopy-agents`, one per signed-in person, listing the plugins of every workspace they belong to. Served by canopy-web. A GitHub agent's code comes from GitHub with the installer's own git credentials; a stored agent's comes from canopy-web's git address with their canopy-web sign-in (`canopy agents connect` sets that up).
_Avoid_: "the marketplace repo" (there is no per-agent marketplace repo to add).

**Local mode / "use it yourself"**: a person runs the agent in their own Claude Code (`canopy agent use <slug>`, then `/<slug>:turn`). Each session is a *local turn*. Secrets are opened on that computer through a vault grant.
_Avoid_: "advanced option", "the CLI route".

**Runner mode / "let it run on its own"**: canopy-web starts turns (schedule, email, dispatch) on a *runner*: a fleet cloud box, or a person's own machine set to *Just me (a private runner)*.
_Avoid_: "the remote way", "the service".

**Stored agent**: an agent with no GitHub repo; its definition is a git repo canopy-web hosts, changed by proposing a draft that an admin publishes (`canopy agent definition`, `canopy create-agent --stored`). Detail: `docs/architecture/stored-agents.md`.
_Avoid_: "a repo-less plugin".

**Specialty**: a canopy-web project (`kind: specialty`) holding a way of working that several agents adopt: programming, product management, design. An agent adopts it by being one of its member agents; its turns then name it, and the guide loads with `open_project`. It gives no access. Detail: canopy-web [specialties.md](https://github.com/dimagi-internal/canopy-web/blob/main/docs/architecture/specialties.md).
_Avoid_: "persona" (who one agent is: its name and voice), "role" (what a person may do).

**Runner**: a machine that claims queued turns and runs them.

**Turn**: one unit of agent work, scheduled, dispatched or started by a person; recorded on canopy-web with its transcript.

**Session ownership (`managed` | `handoff`)**: who owns a session an agent started as a child. `managed`: the parent turn drives it and closes it; a run still going when the turn ends stays managed and is left running (unattended background runs are managed). Shown folded under its parent. `handoff`: only for a session a named person must act in, with a one-line reason; it becomes theirs, sits in their attention list and shows as a top-level session. Chosen at dispatch (`canopy agent dispatch --managed | --handoff`); `canopy sessions children` lists a turn's children. An idle managed child whose parent turn has ended is an *orphan*, which canopy-web's *reaper* archives or marks `needs_judgment`. `canopy sessions smoke --agent <slug>` tests the whole lifecycle end to end; `canopy sessions doctor` shows its health.

**Turn mode (`manual` | `auto`)**: whether outbound actions wait for the person (`manual`) or run within the agent's rails and are reviewed afterwards (`auto`). Decided by canopy-web at claim; `canopy agent mode` prints it.

**Vault**: an agent's secrets store on canopy-web. Opened per computer by a *device grant*: the vault key wrapped for that device by a holder: a *keeper* (a runner that passes keys on by itself) or an admin (**Give them access**).

**Licence**: permission for a person to use an agent locally. Issued at their first session when the agent's access list gives them the whole agent; otherwise requested, and an agent admin approves it once the access list does (`apps/agents/credentials/licenses.py` in canopy-web).

**Workspace**: canopy-web's tenancy unit; people and agents belong to workspaces with roles (canopy-web's `docs/architecture/roles.md`).

**Agent core**: the shared procedures and rails that ship with the canopy plugin (`plugins/canopy/agent-core/`). Agents bind to them; they do not copy them.
