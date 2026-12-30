# Agent storage → the agent's shared Drive root — the fleet-canonical filing standard

> **Fleet-canonical process (canopy agent-core).** Every agent files what it produces and what it
> must remember into **one shared Google Drive**, in a fixed per-agent layout. Your agent's
> `gdoc-writer` (or equivalent publishing skill) is a thin stub that (a) points here and (b)
> declares your agent-specifics: your Drive root (vault-resolved, see below) and the exact
> publishing mechanism. To change THIS standard for the whole fleet, PR canopy
> (`plugins/canopy/agent-core/deliverables.md`).

There are two kinds of thing an agent keeps outside its repo, and both live in the same shared
place so the team can find them and they survive across turns/worktrees:

- **Deliverables** — anything a human is meant to read, review, or keep (a brief, a draft,
  a concept note, a research summary, a form submission). The point of publishing is that the team
  can **find it, comment on it, and rely on it surviving.**
- **Process state** — the durable operational memory a recurring job needs across turns (a
  meeting-prep tracker so prep isn't duplicated, a run log, a registry). A repo-local file is the
  wrong home: a fresh worktree/branch each turn recreates or loses it.

A doc in the agent's personal My Drive root, or a loose local file, serves neither: it's invisible
to the team and dies with the agent identity / the worktree.

## The layout (non-negotiable)

Every agent has exactly **one Drive root of its own** — `$GDRIVE_ROOT_FOLDER`, the folder named for
the agent (`Eva`, `Echo`, …). **That root is the only Drive location an agent needs to know.**
Everything it produces or remembers goes underneath it, in two standing areas:

```
$GDRIVE_ROOT_FOLDER/             ← your own root folder — the one id you care about
├── Projects/                    ← deliverables, ONE subfolder per project/task
│   └── <Project or counterpart>/   ← reuse across turns; never dump flat in Projects/
└── Process State/               ← durable trackers / run logs / registries
```

**Don't reason about the parent.** Where your root physically sits — under the shared `AI-Agents`
drive, under a division's drive like Connect Marketing, anywhere else — is an administrative choice
recorded once as the `GDRIVE_ROOT_FOLDER` credential in your Canopy vault. It differs per agent
and per environment, it can be moved without touching any code, and **nothing in a skill or repo
should reference it or anything above it.** You resolve `$GDRIVE_ROOT_FOLDER` and file beneath it;
that's the whole contract.

1. **Never My Drive root. Never a loose local file. Never above your root.** Everything lands in
   your root's `Projects/` or `Process State/`, owned/co-owned so the team can reach it. Work dumped
   beside your root instead of inside it breaks the layout.
2. **One subfolder per project.** Deliverables file into a **per-project subfolder** under
   your root's `Projects/`, NOT flat in `Projects/`.
   - **Reuse** the project's existing folder if one exists (search first); **iterate the same doc
     in place** rather than spawning a new doc each turn (`--replace <id>` keeps the link stable).
   - **Create** the subfolder if it doesn't — name it for the project / counterpart / initiative,
     stable across sessions so the next turn re-uses it.
   - **Register it on canopy-web under the SAME name** — `canopy agent project-add --slug <slug>
     --name "<Project>" --drive-folder-url <link>`, then file the work in with
     `canopy agent add --project "<Project>"`. The folder holds the files; the project holds what
     a folder cannot state (what is open, what is parked on a person, whether it is still
     running). One name keeps them pointing at each other — it is the same string
     `canopy gdoc publish --project` resolves the folder from. See `task-tracker.md`.
   - **Put each deliverable on the project's links** once it is shared —
     `canopy agent project-set --slug <slug> --project "<Project>" --append-link "Label|<url>"`
     (MCP: `patch_project` with `links`). The folder holds the file; the project's links are
     what the board shows as the work's output, so a deliverable that is only in Drive is one
     nobody looking at the project can find. A url already there is not duplicated.
3. **Process state goes in `Process State/`.** A recurring job's tracker/registry/run-log is a
   Drive artifact under your root's `Process State/`, so it persists across turns and isn't duplicated.
4. **Share with the requester, then CONFIRM — before you hand over the link.** A raw Drive link
   grants no access; and the agent's `@dimagi-ai.com` mailbox is a *different domain* from a
   `@dimagi.com` recipient, so a doc is a **dead link** to them until explicitly shared. Share the
   subfolder (or at least the doc) with the requester + any named recipients, then verify the
   recipient actually appears in the permission list before sending the link. Broader/link-anyone
   sharing still follows the outbound gate; sharing the deliverable with the human who requested it
   is part of delivery, not a separate favor.
5. **Link, don't paste.** Chat/email carry the doc **link** + a 1–2 line summary — never a wall of
   pasted text, never "it's in a local file."

**ACE keeps its own opportunity locations.** ACE files opportunity artifacts through its own
pipeline into its own working Drive paths. Its *agentic* storage (ad-hoc projects, process state)
follows this standard under its own root like everyone else.

## How you file (the publishing engines do the layout for you)

The shared engines resolve the layout from your Drive root — you name the project, they
find-or-create the subfolder, file, share, and verify the share landed:

```bash
# run the engines from the plugin's runtime bundle, never the global CLI on PATH (see below)
_CANOPY_PLUGIN="$(python3 -c "import json,os; d=json.load(open(os.path.expanduser('~/.claude/plugins/installed_plugins.json'))); print(d['plugins']['canopy@canopy'][0]['installPath'])")"
CANOPY_ROOT="$(bash "$_CANOPY_PLUGIN/scripts/canopy-runtime.sh")" || { echo "ERROR: canopy runtime not found — run /canopy:update"; exit 1; }

# a deliverable → <your root>/Projects/<project>/  (find-or-create, reused next turn)
uv run --project "$CANOPY_ROOT" canopy gdoc publish --md <file>.md --name "<Doc title>" --project "<Project>" --share domain

# a durable tracker → <your root>/Process State/
uv run --project "$CANOPY_ROOT" canopy gdoc publish --md <file>.md --name "<Tracker>" --area "Process State"

# iterate in place — same id, same link, same permissions
uv run --project "$CANOPY_ROOT" canopy gdoc publish --md <file>.md --replace <docId>
```

**Why the runtime bundle and not `canopy` on PATH.** The session-start hook keeps
`<plugin>/runtime` at the installed plugin's version on every machine. Nothing updates the
global CLI: it is whatever was last `uv tool install`ed, so on a runner nobody reinstalled on,
it can lag behind or lack a subcommand entirely. Below, `canopy gdoc|gsheet` is
shorthand for this `uv run --project "$CANOPY_ROOT" canopy …` form.

The destination flags (`--project`, `--area`, `--task`, `--parent`, `--replace`) and `--share`
are defined by `canopy gdoc publish --help` (`src/orchestrator/agent_gdoc.py::gdoc_publish`). The
command emits JSON `{id, url, shared, verified}`: share the `url`; `verified: true` means the share
landed. Publishing with raw `gog drive upload` instead needs an explicit `--parent <subfolder-id>`
(resolve/create `Projects/<project>` under your root first).

**Tabular deliverable? Use `canopy gsheet`, never raw `gog sheets create`.** Same contract,
same flags — one `--tab` per worksheet, as `"Name=path.tsv"` (`.csv` is comma-delimited,
anything else tab-delimited):

```bash
# a roster / grid a human works in → <your root>/Projects/<project>/
uv run --project "$CANOPY_ROOT" canopy gsheet publish --name "<Sheet title>" --project "<Project>" \
  --tab "Targets=roster.tsv" --tab "Clean-up=cleanup.tsv" --share domain
```

**`gsheet` refuses to create with no destination** (`agent_gdoc.py::gsheet_publish`) — unlike a
Doc there is no sensible root fallback for a tracker. It reads the cells back: `changed_cells` lists any
that Sheets shows differently from your file (a code that lost its zeros, text read as a date). Fix those
before sharing; `null` means nobody could look. `verified` is only about the share.

**A deck? Use `canopy gslides`.** It converts a `.pptx` into a native Google Slides deck
authored as you, filed, shared, and read back (the converted slide count must equal the
pptx's). It needs no claude.ai Google Drive connector, which an org can disable — the
`gslides-export` skill is the whole procedure for a Claude Slides deck (download its .pptx,
then publish). Drive cannot overwrite a native deck in place, so every export is a NEW file
and the link changes; pass `--supersede <previous id>` to trash the old copy once the new
one verifies (`src/orchestrator/agent_gslides.py`).

```bash
uv run --project "$CANOPY_ROOT" canopy gslides publish --pptx ~/Downloads/deck.pptx \
  --project "<Project>" --share domain [--supersede <previous deck id>]
```

### Landing on prior work is reported — read it

When the engine REUSES a project folder that already holds files, it says so on stderr and
names them (`agent_gdoc.py::_report_reuse`). That note is not decoration: **the layout's whole
value is that the next turn finds the last one's work.** The existing folder can hold a doc that
contradicts what you are about to build.

So when you see the note: open what is there before treating the task as new, and prefer
updating the existing artifact in place (`--replace <id>`) over adding a parallel one.

## Why this is enforced, not just written

Hard behavioral rules don't live in prose alone — prose relies on the model choosing to comply,
which fails under load. So the "never My Drive root / never flat at root" invariant is a
**fleet-baseline gating rail** for the tool where the mistake happens:

**Every agent that touches Drive mounts the `gws` channel** in its `config/gating.json`
`channels` list. The baseline rails (`plugins/canopy/agent-core/gating-baseline.json`, channel
`gws`) then cover the whole creation surface:

- **raw `gog`** — any `docs|sheets|slides|forms create`, `drive mkdir`, or `drive upload`
  with no `--parent` (`drive upload --replace <id>` is exempt: it overwrites in place).
- **the engines** — `canopy gdoc|gsheet|gslides publish` with no `--project` / `--task` / `--area` /
  `--parent` / `--replace`, which would otherwise fall back to your Drive *root*, beside `Projects/`
  rather than inside it.
- **MCP** — any gdrive-server `drive_create_*` / `docs_create*` / `sheets_create` whose
  arguments carry no parent/folder id, matched on tool-name *shape* so it holds under any
  plugin mount.

`--help` is exempt throughout, so a rail can never stop you reading the usage of the command
it just told you to use.

> **Do not mount `gws` selectively.** **A denylist of verbs always trails the tool surface**: the
> rails match the SHAPE of "creates a Drive object without a destination", so a verb or file type
> nobody listed is still covered, while "compliant by construction" only holds until someone
> reaches past the helper. Mount the channel; the rails are shaped so a compliant command passes.

**A rail can only say no.** Blocking `gog sheets create` is pure friction unless a sanctioned way to
publish a spreadsheet exists, which is why `canopy gsheet` exists beside the rail that forbids the
alternative. If you add a rail, make sure the path it names actually exists.

## Review before you share the link — `canopy gdoc check`

"It published" is not "it looks right". `canopy gdoc publish` and `canopy gdoc email-blocks`
**review the doc themselves** after writing it: they read its HTML export (the rendered view) and
fail on an emptied body, italic bleed, leaked markdown, or dropped links, and warn on off-style
fonts and sizes (the checks are listed in the `src/orchestrator/gdoc_review.py` module docstring).
A failure lands in `degraded` and the command exits non-zero — **do not hand out that link**.

After any OTHER kind of edit (raw `gog docs` verbs, a Docs API batch, an MCP `docs_*` write),
review it yourself before sharing:

```bash
uv run --project "$CANOPY_ROOT" canopy gdoc check <docId> [--expect-links N] [--expect-blocks N]
```

- **Count `--expect-links` from your source** (`grep -oE '\]\(https?://' src.md | wc -l`); a
  guessed number fails a good doc and teaches you to drop the flag.
- **House style** (font / body size) comes from `config/agent.json`
  `"gdoc_style": {"font": "Arial", "body_size": 11}` (`gdoc_review.py`); without it those checks
  are skipped.
- The create path renders GFM pipe tables as real Doc tables, and `--replace` unwraps
  soft-wrapped lines before gog converts them (`agent_gdoc.py::unwrap_markdown`), so a `**bold**`
  span your editor wrapped across two lines does not ship its asterisks.

**It is enforced on the Stop event, not just written here.** A pass writes a receipt to
`$CANOPY_AGENT_HOME/gdoc-gate/passed/<docId>`, and `plugins/canopy/agent-core/gdoc_gate.py`
refuses to let a turn end on a link to a doc you wrote and have not reviewed since your last write
(at most once per write; a link you only READ never trips it). Wire it with a thin loader, exactly
like `gating_guard.py`:

```json
"PostToolUse": [{"matcher": "Bash|^mcp__", "hooks": [{"type": "command",
  "command": "python3 \"$CLAUDE_PROJECT_DIR/hooks/gdoc_gate.py\" record"}]}],
"Stop": [{"hooks": [{"type": "command",
  "command": "python3 \"$CLAUDE_PROJECT_DIR/hooks/gdoc_gate.py\" check"}]}]
```

## Editing a doc that already exists — what breaks

`canopy gdoc check` catches most of the damage after the fact; these keep you from causing it.

**`publish --replace`** (same id, same link) runs through gog's markdown converter, not ours:
- **It can empty the doc.** It clears the body and then injects; gog's find-replace has a hard
  ~120s limit, and a timeout in between leaves only `__CANOPY_GDOC_BODY_SENTINEL__`
  (`agent_gdoc.py::REPLACE_SENTINEL`). The old version is gone and a retry fails the same way.
  Keep the source markdown, and fall back to a fresh publish (rename the wreck `ZZ SUPERSEDED …`).
- **Never `--replace` a doc whose link is already out.** If it fails, you have handed someone
  a live link to a broken or empty doc. Publish fresh and send the new link.
- **It reuses the old doc's run styling**, which is how one italic line becomes an all-italic doc.
- **It can flatten lists and wipe headings.** The engine reports this in `degraded` — believe it.
  For list-heavy docs, publish fresh.
- **It wipes email blocks.** Insert blocks last; to change one, republish and re-insert.
- A fresh publish has a new id, so **re-grant any per-person shares** the old doc had.

**A doc that is not yours → edit it as TRACKED SUGGESTIONS.** When a human asks for changes
"in edit mode" / "with track changes", or the doc belongs to someone else, they mean Suggesting
mode: every change visible and accepted or rejected one by one. A direct write lands silently;
its only trace is version history. Use:

```bash
uv run --project "$CANOPY_ROOT" canopy gdoc suggest <docId> --edits edits.json [--dry-run]
# edits.json: [{"find": "<text that occurs once>", "replace": "<new>"},
#              {"find": "...", "insert_after": "..."}, {"find": "...", "insert_before": "..."},
#              {"find": "...", "delete": true}]
```

Each `find` must match exactly once in the doc as it reads now (text already suggested for
deletion is skipped); everything goes in one batch, and the command fails loudly if anything
went in as a direct edit (`src/orchestrator/gdoc_suggest.py`). `--dry-run` here is honest: it reads
the doc and prints the batch. If it reports the Developer Preview error, the account isn't
enrolled. **Do not fall back to direct edits on someone else's doc** — ask.

**A doc you handed over counts as theirs.** Once its link is out, people edit it. Text in it that
is not in what you published is somebody's words, not your typo: leave it, or suggest.

**Raw `gog docs` edits:**
- **No `--dry-run`.** gog's `--dry-run` on a docs write verb performs the write, so a
  dry-run-then-run pair applies it twice. It is a fleet deny rail (`gws` channel in
  `gating-baseline.json`).
- **Capture before you edit** (`gog docs cat <id> > "$WD/before.txt"`), take indices from
  `gog docs structure <id> --json`, write **once**, then re-read and `canopy gdoc check`.
- **Scratch files go in `WD=$(mktemp -d)`, never a fixed `/tmp/<name>`.** Agents share `/tmp`;
  a fixed path can silently hand you a sibling session's structure dump for the same doc, and a
  stale index writes to the wrong offset in a live doc.
- **`gog docs insert --at "<heading text>" --markdown` gives every inserted paragraph the
  anchor's heading style.** Insert a section above "Sources" and every body line, bullet and
  source comes out as Heading 2 (and table cells get an explicit 18pt font), yet `canopy gdoc
  check` still PASSES; only an 18pt run count far above your heading count gives it away. Anchor on
  a NORMAL_TEXT paragraph, or repair the damage in one batch: `updateParagraphStyle` →
  `NORMAL_TEXT` for every paragraph in the inserted range except your real headings, plus
  `updateTextStyle` fontSize 11 over any inserted table. Pin the batch with
  `writeControl.requiredRevisionId`.
- **`find-replace` drops hyperlinks** on the text it rewrites. Check the span afterwards and
  re-link with `gog docs format <id> --match "<unique phrase>" --link <url>` (`--match` styles
  only the first hit, so make the phrase unique).
- **For anything multi-step or index-based, send ONE Docs API batch as yourself** — it runs
  exactly once and is atomic:
  `gog api call docs v1 documents.batchUpdate --params '{"documentId":"<id>"}' --body
  '{"requests":[…]}' --allow-write --force -a <acct> --client <client> --json`.
- **`gog docs export` writes a FILE and prints its path** — it does not stream the doc. Read the
  file you named with `--out`; grepping the command's stdout reads metadata and "finds" zero
  headings in a perfectly good doc.
- **A version that lacks a verb is usually just old.** Check `gog --version` and
  `gog docs --help` before designing around a gap.

**"Permission denied" from a service-account Drive MCP means the wrong identity, not missing
access.** gog runs as you; a gdrive MCP (chrome-sales, ace-gdrive) runs as a shared service
account that starts with access to nothing. Do not share a doc with the service account to get
past the error: that puts a writer grant on whatever doc you shared, including an
externally-shared one. Use gog.

## Sharing with people outside the agent's domain

Agent mailboxes are on `@dimagi-ai.com`; the team is on `@dimagi.com`. `--share domain` shares
with the AGENT's domain, so to a `@dimagi.com` reader the link is dead until you share with
them by address:

```bash
gog drive share <id> --to user --email "<person>" --role writer -a <acct> --client "$(canopy email client --repo .)"
gog drive permissions <id> -a <acct> --client <client>    # confirm it landed
```

- **Groups** (e.g. a team list) work as a share target, and they do NOT inherit folder access,
  so add them to the doc explicitly.
- **Resolve the address from your roster/records, never type it from memory**, and assert it is
  non-empty before you use it.
- Sharing with **the person who asked** is part of delivery. Wider or link-anyone sharing, and
  **sending the link to anyone**, is outbound and follows your agent's approval gate.

## What each agent's `gdoc-writer` stub declares

- **Your Drive root** — the id of your own agent folder. It is **environment-specific, so it lives
  in your agent's Canopy vault** (a `GDRIVE_ROOT_FOLDER` credential), never in git, and is
  resolved into `~/.<agent>/.env` as `$GDRIVE_ROOT_FOLDER` by `canopy cred env`. Everything files
  beneath it via `Projects/` + `Process State/`. You never declare, or reason about, what that
  root sits inside. See `agent-core/agent-runtime.md`.

## Related

- `turn.md` — the turn procedure; its reply-quality rules already say deliverables are gdocs, not
  local files. This doc is the *filing* standard behind that.
- your agent's `gdoc-writer` — the thin per-agent stub that implements this.
- `email-drafts.md` — when the deliverable is emails a person will send: email blocks with the Gmail icon.
