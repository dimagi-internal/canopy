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
3. **Get the person's yes to the access, before creating anything.** Tell them, per advisor: a canopy
   account that is an editor in that workspace, with a login in its vault; read-and-write lines between
   the advisors, so one's reply wakes the others; email replies sent without review; and who can email
   it and read its sessions (the owner, the workspace's owners, its admins). Asking for a board is not that yes.
   Nobody here to ask: prepare the files, ask in your reply, and stop.
   **Put the board in its own small workspace.** Every member of an agent's workspace can read that
   agent's mail threads and download their attachments, whatever its access list says. In a company-wide
   workspace, a deck sent to an advisor is readable by the whole company. The small workspace needs the
   mail domain shared with it (`share_mail_domain`, a canopy superuser).
4. **Create it** (commit first; `--from` takes tracked files):
   ```bash
   canopy create-agent <name>-ai --name "<Name> (AI)" --mailbox <name>-ai@<hosted domain> \
     --mandate "Virtual board advisor modelled on <Name>'s published work. Not <Name>." \
     --stored --workspace <ws> --from <dir>
   ```
   The workspace needs a canopy-hosted mail domain with agent addresses on (Settings → Email).
5. **Wire it up** (its admin, which its creator is). canopy-web takes 10 writes a minute:
   `set_agent_mailbox` (the create does not set it), then `give_agent_canopy_login` (how it sends);
   `add_access_line` kind `person`, role `read_write`, on each advisor for each other advisor's
   address; `set_turn_mode_rule` source `email`, `auto` (the rest of the agent stays `manual`). Its
   only send is reply-all on a thread a person started (`config/gating.json`).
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
