# Whose access an agent uses

> **Fleet-canonical (canopy agent-core).** The one place this rule is written. Other docs link here.

Read this before an agent starts reading or changing another system (Connect, Salesforce, a mailbox,
a Drive), and when one is refused there.

## The rule

**The owner's intent for the agent decides, not which tools happen to work.** There are three ways in:

| What the owner wants | Whose access | How | What the other system sees |
|---|---|---|---|
| **An answer or a result** from a system another agent already works in | that agent's: **ask it** | `canopy agent ask --slug <agent>`; for work that changes something, `canopy agent dispatch` | the agent that owns the work |
| **An assistant** that does what the owner would do there themselves | the owner's: **borrow it** | the owner lends their connection to the agent, read-only and for a set time where they can | the owner |
| **A worker with its own job** in that system | the agent's own: **give it an account** | an account in the agent's name with the least that job needs; its credential goes in the agent's vault | the agent |

**Asking is the default.** Move off it only for a reason the owner would recognise:

- **Borrow** when the answer should depend on what the owner can see, or the result should be theirs.
- **Own account** when the job is in the agent's mandate, it goes on, and asking can't do it: it needs
  many calls, it changes things there, or it must be told apart from everyone else in that system's records.

"It would be quicker", "the tool is already in my session" and "it runs every day" are not reasons.
An ask can run on a schedule. Ask for the finished answer (the counts), not the raw records.

## Never: another agent's login

An agent never signs in as another agent. Every agent's plugin is installed beside the others, so you
will see tools that belong to a sibling (`mcp__plugin_<agent>_…`) and skills that expect its login. That a
call works does not make it yours to make: check that it runs on your own credential or one lent to you.
If it doesn't, ask that agent.

**A sibling's tool that says it needs signing in is not a login to fix.** `mcp__plugin_<agent>_…` answering
"needs authentication", or missing because its server does, means you have no access there, which is
correct. Don't send the person to `/mcp` and don't ask for a token: `canopy agent ask --slug <agent>`.
If the job was already running that way, switch it to the ask and tell the owner what changed.

So an agent's plugin must never fall back to its own stored credential in another agent's session. It
says there is no access, and whom to ask.

## Recommend one, don't offer a menu

When access is missing, or a new job needs some:

1. Read the intent where it is written: the agent's mandate, its `persona.md`, and the job as the owner asked for it.
2. Match it to one row above, and check that way works (send the ask; look at what is lent).
3. Tell the owner **one** recommendation and the reason in their terms: "You want a daily count, and
   <agent> already works in that system, so I'll ask it."
4. Ask only when the intent isn't written and two rows would give different results. Ask about the intent
   ("Should this act as you, or have its own job there?"), never about tokens.
5. Write the choice in the agent's `persona.md` or the job's skill: which system, whose access, why. The
   next session then doesn't decide it again.

The owner chooses among the three, and whoever runs the other system still decides what that account may
do. Borrowing or a new account widens access, so it waits for their yes. Asking doesn't: the agent you
ask applies its own rules on who may know what.
