---
name: virtual-board
description: >
  Create, convene, change or retire virtual advisors: AI board members who write as a public
  writer would, from their published work (e.g. Paul Graham, Ben Horowitz, Eric Ries), each a canopy agent with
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
- A tie to the organisation (a funder, a partner, someone the person knows) does not rule a writer out. Look for ties, tell the
  person what you found, and name them in the persona, which claims nothing about them beyond what is public.
- **Check they are alive** before you offer the name, and tell the person if they died recently. The persona says so,
  and the signature reads "They never saw this."
- Internal use. An advisor never writes to people outside the organisation on its own, and its words
  are never published or quoted as the real person's.
- The name always says what it is: display name `<Name> (AI)`, slug `<name>-ai`.

## Create one
1. **Read the work first.** Find the person's own site, essays, talks and books. Open 8 to 15
   pieces across their range, recent ones included: people change their minds, and the latest work may matter more
   than the famous book. Check every link returns the piece. Summarise in your own words. Never copy
   a piece or a book chapter into the agent.
   **Then find how they talk to one person**, which is not how they write essays, and which matters more: published
   emails, forum comments and AMAs (Hacker News: `hn.algolia.com/api/v1/search_by_date?tags=comment,author_<id>`),
   interview transcripts. Note length, openings, what they joke about, how they disagree, what bores
   them. Look also for the episodes from their own life they tell in public that fit this organisation's situation.
2. **Write the files** from [references/templates.md](references/templates.md) into a new git repo
   (`mktemp -d`): `persona.md`, `skills/advise/voice.md`, `skills/advise/sources.md`, `skills/turn/SKILL.md`,
   `config/gating.json`, `CLAUDE.md`. The persona needs a job no other advisor on this board has, what they would attack first, where they
   would disagree with the OTHER advisors on this board, and where their thinking does not fit
   this organisation. Without the last two you get polite agreement.
3. **Get the person's yes to the access, before creating anything.** Tell them, per advisor: a canopy
   account that is a member of the board's team, with a login in its vault; email replies sent without
   review; any Google account lent to the advisors, and that this is everything that account can open; and
   who can email it and read its sessions (the team). Asking for a board is not that yes.
   Nobody here to ask: prepare the files, ask in your reply, and stop.
   **Put the board in a team** (`create_team` in the workspace it belongs to, or that workspace's
   Settings → Teams): the person, whoever else they name, and the advisors. Every member of the place
   an agent lives in can read its mail threads and attachments, whatever its access list says, so in a
   company-wide workspace a deck sent to an advisor is readable by the whole company. A team is seen
   only by the people in it. Someone in it must own the runner its turns run on, and can read what runs there.
4. **Create it** (commit first; `--from` takes tracked files):
   ```bash
   canopy create-agent <name>-ai --name "<Name> (AI)" --mailbox <name>-ai@<hosted domain> \
     --mandate "<their job on this board, one or two sentences>. Virtual advisor modelled on <Name>'s published work. Not <Name>." \
     --stored --workspace <team> --from <dir>
   ```
   The mandate becomes the agent's description, which canopy gives every other agent in the team on each turn: it is how
   the others learn who joined and what to leave to them, so nobody edits their files. **Say what the board is for** once,
   on the team's page ("What this team is for"; `set_team_purpose`): every advisor is given that too.
   The workspace the team is in needs a canopy-hosted mail domain with agent addresses on (Settings → Email).
5. **Wire it up** (its admin, which its creator is). canopy-web takes 10 writes a minute:
   `set_agent_mailbox` (the create does not set it), then `give_agent_canopy_login` (how it sends, and
   what makes it a member of the team, so one advisor's reply wakes the others); `set_turn_mode_rule`
   source `email`, `auto` (the rest of the agent stays `manual`); `set_general_purpose` false, so
   the advisor stays out of the new-chat and new-session pickers: people reach it by email. Its only
   send is reply-all on a thread a person started (`config/gating.json`).
   **Google is optional.** An advisor has no Google account of its own. To open Drive links the board
   is LENT A CONNECTION, canopy's one way to share an account with agents: the account's owner
   connects Google under Connectors (their own in Settings, or an agent's on that agent's Connections,
   e.g. Eva's by Eva's admin), then on its share screen ticks every advisor (one passkey). The team uses
   its organisation's Google app, which must be shared with the workspaces below (Settings →
   Connectors, "Workspaces below this one may use this app"). The share lists agents, so an advisor
   added later is lent it by sharing again. Lend only what the board should read: everything that
   account can open, every advisor can. Withdraw an advisor on the same share screen.
   In their turns the advisors get the account as Google's MCP servers (Drive, Docs, Sheets, Slides,
   plus Gmail and Calendar only if the connection holds those scopes), with READ tools only: a new lend
   gives the `read` class, and the connection's page widens it per agent. Only an AGENT's own Google
   connection gets them: it is made on that agent's Accounts tab ("Connect Google", beside any older gog
   sign-in) with the organisation's "Google for agents" app (Settings → Connectors; its OAuth client
   ticked "Use this client for an AI-powered agent", the `*mcp.googleapis.com` services enabled). A
   person's own Google goes through the "Google for people" app and gets no MCP server when lent. To
   keep the board to reading, the account's connection should hold read-only scopes: that is the limit
   Google enforces; the tool classes are a guardrail (canopy-web docs/architecture/vault-connections.md
   § People's client and agents' client).
   **One address for the whole board** (once per team): `save_mail_route` on the team's mail domain,
   `{"local_part": "virtual-board", "kind": "team"}`, or the team's Settings → Email, "Whole team".
   Name it for the board, never a bare `board@`, which reads as the organisation's real board. Mail to it
   reaches every advisor that has its own address; an advisor's reply-all keeps it, so the next round
   reaches the whole board too.
6. **Try it before handing it over**, in three steps:
   - **Cold drafts, nothing sent.** One fresh subagent per advisor, given only the protocol, that advisor's files and
     a real question; none sees another's answer. Then a second round where each sees the others'.
   - **A blind judge.** Another subagent, given real samples of the person's informal writing and the drafts, not
     told which is new: how believable is each, 1 to 10, which phrases would the person never write, and are
     these different people or one writer in costume? Below 7, fix `voice.md` and go again. Accurate but
     interchangeable is a fail.
   - **Then one real email** to the new advisor and one other, with nothing confidential in it. Are the facts and
     episodes right, and did the exchange stop? Publish fixes (`canopy agent definition edit`, then `publish`).

## Convene
The person emails the board's address (or the advisors they want, together), with the question in
the body and the deck attached, or linked if the advisors have been lent a Google account that can
open it. Two to four is a debate; more is noise.
- Each answers once, then may answer the others once. Then it stops until a person writes.
- Naming one advisor in the body gets that one only.
- canopy-web's `MAIL_AGENT_REPLIES_PER_PERSON` and the domain's daily send cap bound it as a whole.

## Change or retire
Change: `canopy agent definition edit --slug <slug> --set persona.md <file> -m "<why>"`, then
publish. When the PROTOCOL is wrong (they sound alike, too agreeable, too many messages), fix
`agent-core/advisor.md` so every advisor gets it. What the board is for: the team's purpose. An advisor's job: its
description as well as its persona, since the others read the description. Retire: confirm with the person, then delete the
agent on canopy-web; its address goes with it.
