---
name: sign-in
description: |
  `canopy sign-in` has no live provider: its only one, Claude Design, is retired (Claude Code
  v2.1.349 removed `/design-login`). Use when a tool asks for a Claude Design sign-in, e.g.
  "DesignSync needs design-system authorization" or a pointer to `/design-login`: there is
  nothing to sign in to. `/design-sync` uses the session's ordinary claude.ai `/login` and only
  works in a LOCAL session, so on a cloud runner or remote-control session say it can't sync
  here and what the person can do instead. Also to clean up a sign-in made before the retirement
  (`canopy sign-in status` / `stop`).
---

# Sign in — no live provider

`canopy sign-in` let a person approve a third-party sign-in for an agent's session, for that
session only. Its one provider was Claude Design, and that provider is **retired**:

- Standalone Claude Design (claude.ai/design) closed and is now an artifact type inside Claude.
- Claude Code removed `/design-login`, `/design consent` and `/design revoke` in v2.1.349. That
  process was what `canopy sign-in start design` drove.
- `/design-sync` now uses the session's ordinary claude.ai `/login`, and **only a local session
  can sync**. Cloud sessions and `claude remote-control` sessions cannot sync to an artifact,
  whatever is signed in.

So `canopy sign-in start design` and `canopy sign-in code design` fail at once and print this.
No other provider exists today.

## When a tool asks for a Claude Design sign-in

- **On a cloud runner or a remote-control session:** you cannot sync from here, and no sign-in
  will change that. Tell the person to run `/design-sync` in their own **local** Claude Code
  session, logged in with `/login` to a claude.ai account that owns or can edit the
  design-system artifact. Hand over what they need (the repo and branch, which components).
- **In a local session:** you need no extra sign-in. If `/design-sync` refuses, check that the
  session's `/login` account owns or can edit the artifact. Never send anyone to
  `/design-login`: it no longer exists.

## Cleaning up an old sign-in

A sign-in started before the retirement can still be on a box: `canopy sign-in status` shows it,
and `canopy sign-in stop` ends it and removes the credential it wrote. The SessionEnd hook removes
any whose 30 minutes have passed. Removing it locally does not revoke it at the provider.

Backed by `src/orchestrator/sign_in_cli.py`; cleanup by `hooks/sign_in_cleanup.py`.
