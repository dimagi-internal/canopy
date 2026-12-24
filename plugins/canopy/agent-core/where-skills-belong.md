# Where a skill belongs

> **Fleet-canonical (canopy agent-core).** The one place this rule is written. Other docs link here.

Read this before you add, move or copy a skill.

## Sort by what it is

| Layer | What belongs there | Examples |
|---|---|---|
| **canopy** (this plugin) | Tools and procedures: how to run, capture, compare, record, share, or work with canopy itself | `first-use-review`, `visual-judge`, the `review-*` set, `blind-compare` |
| **A specialty** (a canopy-web project several agents adopt) | Judgment about a craft: what a good test, screen or spec is, and which tool to reach for | Programmer, Designer, Product manager |
| **An agent** (its own definition) | What only that agent does, and how it is bound to its own access, voice and stakeholders | an agent's access rules, its reports |
| **A command** (`canopy …`, or a script a skill calls) | Steps a script can get right, above all where a mistake gives a wrong answer and not an error | `scripts/compare/blind.py` |

"Every agent could use it" does not make it canopy's: nearly everything passes that test. Ask instead:

1. **Would it still be true if canopy did not exist?** Then it is craft, and belongs in a specialty.
2. **Does it need canopy's runtime, records or access rules to work?** Then it is canopy's.
3. **Both?** Split it. The procedure stays in canopy and says how; the specialty says when to use it
   and what good looks like, and links to it.
4. **Does it name one agent's people, accounts or voice?** Then it is that agent's.

## One home, and links

- A skill has **one** home. The other layers name it and link to it, and never restate it.
- An agent that needs a shared skill bound to its own access keeps a short wrapper: what is
  different for it, then the shared skill to load.
- Before adding one, search all three layers: the plugin's skills, the specialties (`projects`,
  `open_project`), and your own.

## Who it reaches

A canopy skill is offered in every session with the plugin, people's included. A specialty reaches only
the agents that adopted it, on full turns. So before moving a skill from canopy to a specialty, find out
who uses it, and leave nobody without it: they adopt the specialty, or canopy keeps a pointer.

## A new specialty

Add one only when several agents do the same craft and no specialty covers it. Reviewing AI work is not
one: the procedures are canopy's (`review-*` for past sessions, `blind-compare` for whether guidance
helps), and what good work looks like is already each specialty's to say.

## Does it earn its place

A skill costs every agent that reads it. When you change guidance that others follow, or doubt that it
helps, run `canopy:blind-compare` on real work. Take out what makes no difference.
