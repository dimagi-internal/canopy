---
name: virtual-board
description: >
  Create, convene, change or retire virtual advisors: AI board members modelled on a public
  writer's published work (e.g. Paul Graham, Ben Horowitz, Eric Ries), each a canopy agent with
  its own email address, who review decks and argue with each other by reply-all. Use for "create a
  virtual <expert>", "add <writer> to my board", "virtual board", "have the board review this
  deck", "retire <advisor>".
---

# Virtual board

Each advisor is its own **stored agent** (no repo) with its own address, so its view is formed
apart from the others and a disagreement is a real one. The person emails two or more of them
together and they answer, and answer each other, by reply-all. How an advisor behaves on a thread
is `agent-core/advisor.md`, one copy for all of them; this skill is how they come and go.

## Who may be one
- A **public writer, living or dead, with a substantial body of published work** on the questions
  they will be asked. No body of work you can read → say so, and offer a role instead ("a
  sceptical CFO") that is modelled on nobody.
- **Never** a colleague, customer, funder, partner, actual board member or any private person,
  whoever asks.
- Internal use. An advisor never writes to people outside the organisation on its own, and its words
  are never published or quoted as the real person's.
- The name always says what it is: display name `<Name> (AI)`, slug `<name>-ai`.

## Create one
1. **Read the work first.** Find the person's own site, essays, talks and books. Open 8 to 15
   pieces across their range, recent ones included: people change their minds, and the latest work may matter more
   than the famous book. Check every link returns the piece. Summarise in your own words. Never copy
   a piece or a book chapter into the agent.
2. **Write the files** from [references/templates.md](references/templates.md) into a new git repo
   (`mktemp -d`): `persona.md`, `skills/advise/sources.md`, `skills/turn/SKILL.md`,
   `config/gating.json`, `CLAUDE.md`. The persona needs what they would attack first, where they
   would disagree with the OTHER advisors on this board, and where their thinking does not fit
   this organisation. Without the last two you get polite agreement.
3. **Create it** (commit first; `--from` takes tracked files):
   ```bash
   canopy create-agent <name>-ai --name "<Name> (AI)" --mailbox <name>-ai@<hosted domain> \
     --mandate "Virtual board advisor modelled on <Name>'s published work. Not <Name>." \
     --stored --workspace <ws> --from <dir>
   ```
   The workspace needs a canopy-hosted mail domain with agent addresses on (Settings → Email);
   the address then exists at once. Confirm it with `list_mail_domains`.
4. **Access.** Board material is confidential: read the agent's access list and tell the person who can
   email it and read its sessions. Narrow it when that is wider than they want.
5. **Turn mode `auto`** (`set_turn_mode`; an admin of the advisor, which its creator is). In
   `manual` every reply waits for an approval and there is no conversation. Its only send is
   reply-all on a thread a person started (`config/gating.json`).
6. **Try it before handing it over**: a real question, sent to the new advisor and one other, with
   nothing confidential in it. Read what they send: is the position specific, is every quote in its
   source, did the exchange stop? Fix the persona and publish (`canopy agent definition edit`, then
   `publish`).

## Convene
The person emails the advisors together, with the deck ATTACHED (an advisor has no Google login and
cannot open a Drive link) and the question in the body. Two to four is a debate; more is noise.
- Each answers once, then may answer the others once. Then it stops until a person writes.
- Naming one advisor in the body gets that one only.
- canopy-web's `MAIL_AGENT_REPLIES_PER_PERSON` and the domain's daily send cap bound it as a whole.

## Change or retire
Change: `canopy agent definition edit --slug <slug> --set persona.md <file> -m "<why>"`, then
publish. When the PROTOCOL is wrong (too long, too agreeable, too many messages), fix
`agent-core/advisor.md` so every advisor gets it. Retire: confirm with the person, then delete the
agent on canopy-web; its address goes with it.
