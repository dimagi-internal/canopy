# Running an agent — the two ways

There are two ways to run an agent. You can use both for the same agent.

1. **Use it yourself in Claude Code.** No runner needed. Run this once on your computer:

   ```bash
   canopy agent use <slug>            # in the project you want to use it from (--dir to name one)
   ```

   Then start a new Claude Code session there and run `/<slug>:turn`.

2. **Let it run on its own.** A runner starts its turns for you: on a schedule, when email
   arrives, or when someone dispatches one. The runner is either your own Mac's runner app (set
   to **Just me (a private runner)**, it does only your work) or a fleet cloud box.

|  | Use it yourself | Let it run on its own |
|---|---|---|
| **Who starts turns** | You, in Claude Code | canopy-web: schedules, email, dispatches |
| **What you install** | Claude Code, the canopy plugin (`/canopy:setup`), the agent's plugin. `canopy agent use` installs the plugin. | The runner app on your Mac, or nothing (a fleet cloud box) |
| **Where secrets come from** | The agent's canopy vault, opened on this computer | The agent's canopy vault, opened on the runner |
| **How it's recorded** | Each session is a *local turn* on canopy-web: yours, with its transcript | Each turn on canopy-web, with its transcript |

Schedules fire from canopy-web, so a schedule does not depend on any one machine being awake.

## What `canopy agent use` does

It checks each step, fixes the ones canopy can, and reports **ok**, **done**, **skip** or **NEEDS YOU** with the
exact URL or person. When this computer's device key is new, it shows a link to approve it with your passkey
and, at a terminal, waits for that (`--wait`). It is safe to re-run until everything is ok. The steps, in order, are listed in the
module docstring of `src/orchestrator/agent_use.py` (sign-in, device key, vault grant, licence, plugin,
env, the agent's Google login). A stored agent (no GitHub repo) is first cloned from canopy-web into
`~/.canopy/agents/<slug>` and installed from there. Two steps are worth knowing before you run it:

- A licence is issued at your first session when the agent's access list gives you the whole agent.
  Otherwise it is a request: an admin raises your role on the access list, then approves it.
- For each credential a person delegated to the agent (their GitHub token), you sign in to your own
  account on this computer (`gh auth status`), because only the machines that run the agent get the
  delegated one. The agent's Google login reaches a licence holder only inside their own turn (imported
  by `canopy agent google-login --if-needed`), and needs `gog` installed; an agent whose mail canopy-web
  hosts skips it.

It ends with one line: start a session and run `/<slug>:turn`, or the list of what still needs you.

## Where your agent's secrets live

In its **canopy vault** on canopy-web. canopy-web stores only ciphertext; values are opened on a
device that holds a grant of the agent's vault key.

- **A recovery code** is shown once; keep it offline. Yours, made when you set up your own vault key in
  canopy-web, gets you back into every vault you hold a key to. `canopy vault zk enable` and
  `canopy vault zk rotate` also print one for that agent alone.
- **A device needs a grant.** A new computer or runner shows as **Grant pending** on the
  agent's page (`/w/<workspace>/agents/<slug>`). Once its person has approved it, a *keeper* (a runner that
  holds the key) grants it by itself while online. With no keeper, an admin who holds a grant presses
  **Give them access** on the agent's Settings → Security tab (or runs `canopy vault zk grant --agent <slug>`
  from a machine that has access). `canopy agent use` says which applies.
- **Changing a value**: the agent's Settings → Security tab, or `canopy vault zk set --agent <slug>
  NAME`. The next session picks it up.

A computer with no runner app holds its device key too: registering it for local use gives it
its own private "computer" runner on canopy-web, which never runs turns. If canopy-web returns no
runner id at registration, `canopy agent use` says "this computer can't hold a vault key yet" and
asks you to re-run it later.
