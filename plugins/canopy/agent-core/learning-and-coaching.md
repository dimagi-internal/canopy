# Learning and coaching are roles, not agents

Reading how people and agents work, and helping them do it better, is canopy's capability. An agent
takes it on by holding a role in a workspace; it needs no skills of its own and no second instance.
The procedures ship in this plugin, which every agent loads, so any agent in any organisation can hold
any of them.

| Role | Granted on canopy-web | What it runs | Reads with |
|---|---|---|---|
| **Learning operator** | the learner's `operators` on the brain page (`/w/<ws>/brain`), for agents of that workspace and below; each target names which operator runs it | `/canopy:brain-learn` (the learner's entry), started by the target's schedule | `brain_read` only: what everyone in a session agreed to |
| **Findings keeper** | an admin agent of the workspace, in a turn of someone who manages learning there | `/canopy:brain-recheck`: looks again at findings a month old and closes the ones no longer true | `list_outputs`: the findings, never the sessions |
| **Coach** | the workspace's coach list (`GET /api/coaching/workspaces/<slug>/coaches/`, kept by its owners) | `/canopy:coach` (the weekly pass, one person, one asked session, an explanation) | `canopy coach …`: only people who opted in to coaching, and of their direct sessions only those they ticked in Settings → Learning |
| **Reviewer** (an asked, one-off look) | nothing new: its own login, a coaching grant, or a step-up as the person asking | the `canopy:review-*` skills | the access path `canopy:review-who-may-read` picks |

**An operator works only where it lives.** It runs a learner for its own workspace and those below
it, never a sibling's or another organisation's. Whoever fixes a finding is an operator of the
finding's own organisation. So one learner has an operator in each organisation, and none holds
another's words.

**Voice is the agent's, policy is canopy's.** A coach writes in its own persona; `skills/coach/policy.md`
(who may be read about and told, and the coaching style) binds every coach and no persona overrides it.
What to coach on is data: the plugin's `skills/coach/rubric.yaml`, `habits.md` and `concepts.yaml`,
replaced for one agent by its repo's `config/coach/` files. A new coach starts held (`dry_run`), and
its owner lifts the hold in the agent's `config/coach.json`.

**An organisation refines the method; it does not fork it.** Its own signal catalog or admin skills
live in its own project (Dimagi: `dimagi/canopy-support`) and point at the `canopy:review-*` skills,
never copy them.

**Fixes go where they belong.** An operator or coach fixes what lives in its own organisation's repos.
A finding about canopy itself is visible to canopy's admins on the brain page; it is not filed into
another organisation's repo from inside a learning or coaching turn.
