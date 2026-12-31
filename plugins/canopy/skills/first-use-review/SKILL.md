---
name: first-use-review
description: "Judge whether a first-time user arriving cold from a link can tell what a live screen is for, what to do next, and whether the first click is safe. Walks each audience (guest, member, phone) read-only, reads the screens cold, then ranks findings S1-S4. Use for \"can X make sense of this?\", \"fresh eyes on this\", \"first look\", \"is it ready for X to look at\", and as the entry-URL lens of a DDD run."
---

# First-use review ("first look")

## Quick start, for the agent calling this

| You give | You get back |
|---|---|
| the URLs the audience will actually open (deployed, not localhost) | `summary.md`: what each audience landed on, risky controls, long passages, figures |
| who opens them, in one sentence per audience | `findings.md`: the cold read, one section per distinct screen |
| fix or report (default: report) | the verdict (step 7): yes/no, the S1/S2 list, what was not walked |

```bash
_CANOPY_PLUGIN="$(python3 -c "import json,os; d=json.load(open(os.path.expanduser('~/.claude/plugins/installed_plugins.json'))); print(d['plugins']['canopy@canopy'][0]['installPath'])")"
CANOPY_ROOT="$(bash "$_CANOPY_PLUGIN/scripts/canopy-runtime.sh")" || { echo "ERROR: canopy runtime not found — run /canopy:update"; exit 1; }
(cd "$CANOPY_ROOT" && uv run --extra browser python -m scripts.first_use.walk --out "$WALK" <url> [<url> ...])
```

`$WALK` is an **absolute** path to a fresh directory in your scratchpad (the command runs
from the runtime root, so a relative path lands there). On a runner whose Playwright browser
is missing (a fresh box, or right after canopy updated Playwright) the walker installs Chromium once
and carries on.
Never write your own Playwright script instead: it will miss inner scrollers and iframes.

## Why this exists

Every other review sees the product from somewhere a stranger never stands. A DDD judge
sees the screens the script films, as a persona who already knows the job. gstack
`/design-review` judges polish, `/qa-only` judges bugs. **None of them sits a stranger down
in front of the page the link opens**, as a guest, on a phone, next to the button the
script never pressed. The case that started this was a DDD review page that an email had to
tell its reader to "ignore the build and approve controls" on. When the email has to explain
the page, the page has failed its first user.

## Reuse, don't re-implement

| Need | Use |
|---|---|
| Capture every view as each audience | the walker (above) |
| Click through a flow interactively | gstack `/browse` |
| Score one screenshot with discipline | `canopy:visual-judge`'s adversarial-list-first method, with this skill's questions |
| The whole product as a persona doing their job (all screens at once) | `canopy:ddd-product-review`; this skill is its complement for the entry pages |
| Spacing, type scale, hierarchy polish | gstack `/design-review`, after this skill |
| A full bug sweep | gstack `/qa-only` |

**Fix mode vs report mode.** If the requester asked for fixes ("fix it", "make it ready")
and the owning repo is in reach, steps 6-7 fix, re-walk and report per fix. Otherwise you
are in report mode and step 6 files issues.

## Procedure

### 1. Name each audience and their one job, in one sentence each

Who will actually open this, how they arrive, and what they came to do. Example: "Sagar, a
domain reviewer who has never used canopy-web, arrives from an email link (logged out, maybe
on a phone) to fix the wording of a demo story." List every audience whose view differs:
guest vs member, owner vs editor, desktop vs phone. **An audience you don't name is one you
won't walk.**

### 2. Capture, read-only

```bash
(cd "$CANOPY_ROOT" && uv run --extra browser python -m scripts.first_use.walk --out "$WALK" <url> ...)            # anon + YOU × 1440 + 390
(cd "$CANOPY_ROOT" && uv run --extra browser python -m scripts.first_use.walk --out "$WALK" --token-env VAR <url>)  # a bearer-token site
(cd "$CANOPY_ROOT" && uv run --extra browser python -m scripts.first_use.walk --out "$WALK" --storage-state FILE <url>)  # a cookie site
```

The member walk runs as **the calling agent**: canopy's identity for this session
(`canopy_web.resolve_token`, agent-strict), never the operator's and never another agent's.
If none resolves, it walks anonymously and `summary.md` says `NO MEMBER IDENTITY`. A
canopy-web identity only works on canopy-web; other sites need `--token-env` or
`--storage-state`. An audience you cannot walk is reported as unwalked, never skipped.

**The walker's identity is an approximation of the real one.** A page that reads a third
party "as the viewer" (Salesforce, Gmail) shows an agent empty states and connection errors
where a real member sees their data. Say so in the verdict. To see what the real person sees,
`canopy:act-as-you` with that person present.

Per URL × identity × width it writes a fold shot, one shot per viewport of the page's real
scroller (inner scroll boxes and scrolling iframes included), the full text and controls of
every frame (a workspace-app page renders inside an iframe), and the committing or destructive
buttons. It never clicks anything on a live page. `--as` and `--token-env`/`--storage-state` combine: every
identity named is walked.

- **Read `summary.md`'s "Read first" block before any shot.** `MEMBER WALK RAN AS GUEST`
  means that identity was not signed in. `WALK FAILED` rows were not seen: re-run them or
  mark them `UNWALKED`. A guest bounced to a sign-in page is a finding, not a gap.
- Pages that poll forever never reach networkidle; the walker settles on a delay and says so.
- **Is it real?** Before you say that a demo or a new page works, add `--controls`. On a live page it lists every
  control and where each leads, and presses nothing. On a copy on this machine (localhost or a file, with test data)
  it presses each one and `controls.md` lists those that did nothing and those that asked the server nothing. Say
  which of the two you did, and what the list says was not pressed.
- **Never click a commit control on a real artifact** to see what it does. Read the code
  path, or reproduce on a throwaway copy. Switching tabs and opening disclosures is fine.

### 3. Read every view cold

Read the fold shot first, then the scroll shots, as the named audience with no other
context, and fill **`$WALK/findings.md`** *before* you look at the code. Views that landed
on the same screen share one section. A phone view asks only question 7: its other answers
are the desktop view's, so add a finding only for what differs. With many audiences, give
each one's shots to its own subagent and keep only the filled sections: the screenshots stay
out of your context.

**Gate:** `--check-findings "$WALK"` must exit 0 before step 4. While it fails, canopy's
`first_use_gate.py` hook denies Read/Grep/Edit/Write outside the walk dir (bounded, fails open).

1. **What is this page for?** Can you tell from the title and first heading alone? A machine
   slug, a truncated sentence or an internal gate name as the title is a fail.
2. **What do they want me to do, and where?** One primary action, visible or signposted from
   the top. Instructions that contradict each other are a fail, and a bad one.
3. **What is the dangerous first click?** From `summary.md`'s risky-control list: which control
   would a newcomer press first, and what does it commit?
4. **Whose words are these?** Jargon and internal vocabulary shown to someone outside the team.
5. **Is the scaffolding meant for this audience?** Controls and panels that belong to another
   role (build plans, delete buttons, prompt editors shown to a reviewer or a rep).
6. **What happens after I act?** Does anything confirm it, notify anyone, say what comes next?
7. **Does it look finished?** Broken or overlapping layout, text overflowing its box, a panel
   styled unlike the rest of the product, big empty or cramped areas, a table a phone has to
   scroll sideways. S3 when the newcomer stops trusting what it says, S4 otherwise.
8. **Is any explanation too long?** `summary.md` lists every passage of 40+ words. Quote the
   worst and name what replaces it: a field, a chip, a count, a table column, or a one-line
   label with the detail behind a disclosure. S3 when they must read it to know what to do.

**Then fill the numbers ledger** at the foot of `findings.md`: each figure two views both show
(or a view and the source of truth) for the same scope and date. Read the source of truth with
a read-only API or MCP call, never another screen. A mismatch is **S2**, even when both numbers
are "correct" but count different things under one label. No repeated figure: `N/A: <why>`.

### 4. Then check the code

Find the component that renders each finding in the owning repo, on `origin/main`. Record
whether it is **UI** (fix in code), **data** (fix the content) or **misread** (you got it
wrong). Data fixes don't fix UI bugs. Cite `file:line`. In the **Fix** column say what the fix
is: `mechanical` (one clear change), `options` (several reasonable fixes, someone picks) or
`redesign` (it changes structure or what something means: the owner decides, step 6).

### 5. Rank by what it does to a newcomer

| Severity | Meaning | Example |
|---|---|---|
| **S1 — Harmful** | The obvious action does something irreversible they didn't intend, or the page tells them to do the opposite of what's safe. | The only submit is "approve & build", pre-selected. |
| **S2 — Misleading** | They come away with a wrong belief about what the page is or what they did. | A banner says they approve nothing, over a pre-selected "Approve & continue". |
| **S3 — Blocking comprehension** | They can't tell what the page is for or what to do without help. | The front page is a panel that only works inside another app. |
| **S4 — Friction** | They get there, at a cost in effort or confidence. | Scaffolding and jargon around the part they need. |

Within a severity, findings that hit more of the named audiences come first. A polish nit is
not S4: send it to `/design-review` or drop it.

### 6. Fix or route

**Fix mode:** fix what you can in the owning repo, S1 first. Redesigning semantics (what a
number means, a contract) or taste is the owner's call: ask, and file an issue instead.

**Report mode:** each root cause becomes one issue (or a small PR) in the repo that owns the
screen, with the audience, a screenshot, the `file:line` and a proposed fix. If someone
planned a workaround ("tell him to ignore the approve button"), walk the workaround as the
recipient and say whether it holds.

### 7. Re-walk and close with the live link

After fixes deploy, re-walk the deployed URL and fill a fresh `findings.md`; report each fix
as S-level before → after, and end with the live link, loaded and checked. The verdict is short:

- **yes/no**: can a newcomer use this today, and under what conditions;
- the **S1/S2 list**;
- the **approximations**, by name: a stand-in identity, data the walker's identity could not
  see, localhost instead of prod, any URL or audience not walked.

## In a DDD run

`ddd-run` runs this as the **entry-URL lens** when the target repo's `.canopy/ddd/config.yaml`
lists `product.entry_urls`: the pages people actually open, walked unscripted, which the scene
judges never see. Findings go into `first_use_findings.json` with `"source": "first_use"`, so in
the product objective an S1/S2 (`high`) or S3 (`medium`) blocks convergence like a product-lens
finding. Severity maps S1/S2 → `high`, S3 → `medium`, S4 → `low`. The **Fix** column becomes
`fix_kind`: `redesign` and `options` go to the DDD decision gate, not the auto-fix batch; a blank
cell counts as `mechanical`, so leave it blank only when one obvious change fixes it.

## What not to do

- Don't review the *content* (is the story good, is the domain logic right). This skill is
  about whether the page lets a newcomer engage with it, including its own wording (question
  8) and whether its figures agree (the ledger).
- Don't count "it loaded" as a pass. A first-use review starts where a link check stops.
- Don't fold a workaround email into the finding. If a page needs instructions to be safe,
  the instructions are the finding.
