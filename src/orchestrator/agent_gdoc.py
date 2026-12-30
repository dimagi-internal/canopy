r"""Shared Google-Doc authoring engine for the agent fleet — backs `canopy gdoc`.

The sibling of `canopy email` (agent_email.py). Implements the interim doc-authoring
adapter of docs/architecture/shared-gog-gdrive.md: publish a markdown deliverable as a
*rendered* Google Doc **authored as the agent itself** (echo@ / eva@ / hal@ / ada@),
filed into a shared Drive folder, shared, and permission-verified — one place, fixed
once, propagated to the whole fleet.

Why this exists (the friction hal hit): §3's email adapter shipped, but the
doc-authoring capability was parked behind §5's bigger `gws-mcp` extraction. In the gap,
echo / eva / hal each hand-rolled their own gdoc publisher — three different
upload/convert/share implementations of one procedure, drifting on the details that
matter (echo shares by domain via a keychain-authed REST call, eva by `gog drive upload
--convert`, hal by `--convert-to doc`). This collapses them to one engine + per-agent
identity, exactly as email did.

Why gog, not the Drive REST API (echo's route): the shared engine auths the SAME way
`canopy email` does — through gog's own token bucket (`--account` + `--client`), never
the macOS Keychain. echo_gdoc.py minted a bearer token via `security find-generic-password`,
which blocks forever on a GUI prompt in the non-interactive shells turns run in
. gog v0.12+ covers every operation we need — `drive upload
--convert-to doc` (create), the `docs write` + `docs find-replace --format markdown` pair
(in-place body replace of a NATIVE Doc, preserving its id/link/permissions), `drive share`,
and `drive permissions` (the share-verify step both echo and hal hand-rolled).

Why the replace path edits through the Docs API, not a Drive media overwrite (a Drive API restriction):
a `files.update` with media — what `drive upload --replace` does — is **forbidden by the
Drive API on Workspace-native files** (`mimeType=application/vnd.google-apps.document`),
which is exactly the type `--replace` targets. So it always errored, and agents fell back
to publish-fresh + trash-old, churning the doc URL on every revision. The fix routes a
native-Doc replace through the Docs API instead: blank the body to a sentinel (`docs
write`, plain text), then swap that sentinel for the markdown-rendered content (`docs
find-replace --format markdown`, which does the md→Doc conversion). Same id, same link,
same permissions.

**The replace path renders WORSE than the create path, and it is gog's converter, not
ours** (measured). The create path runs our own `md_to_html` and
imports HTML, which Drive renders correctly. `docs find-replace --format markdown` builds
no Docs list structures at all:

| markdown       | create (HTML import) | --replace (gog markdown)          |
|----------------|----------------------|-----------------------------------|
| ordered list   | real `<ol>`          | literal text, marker escaped `1\.`|
| bullet list    | real `<ul>`          | a `•` glyph inside a paragraph    |
| inline `code`  | `<code>`             | formatting dropped                |
| two paragraphs | two paragraphs       | merged with a soft line break     |
| headings/bold  | correct              | correct                           |
| pipe tables    | real `<table>` (real tables) | correct |
| `**bold**` wrapped across a line | correct | literal `**` — so replace unwraps first |

gog exposes only `--format plain|markdown` (no HTML), so we cannot route the replace
through our good renderer, and a Drive media overwrite is forbidden on native Docs — the
degradation is currently unavoidable. What is NOT acceptable is doing it *silently*: this
module must not return `"verified": true` for a doc it never read back. It
exports the doc after **every publish — create as well as replace** — and compares it to the
source (`replace_degradations`), so a mangled deliverable fails loudly instead of being
handed to a stakeholder.

The create path needs that read-back too, even though the HTML→Doc import renders the
constructs in the table above faithfully: it can drop HYPERLINKS, which none of those
signatures can see, and the doc would be reported clean. The general
lesson is in `verify_published_render`: an unexamined path is one whose degradations reach
the reader first.

Why NOT the ace-gdrive MCP: it authenticates as a shared GWS **service account**, so it
cannot author a Doc *as* the agent — the entire point of a fleet deliverable. gog-OAuth
per-mailbox is the identity model the fleet already runs on (§3). The full ~50-atom
Workspace MCP extraction (§5, `drive_*`/`docs_*`/`sheets_*`/`slides_*` batch ops) still
stands and can absorb this later; this adapter deliberately covers only the single
high-frequency operation, in the spirit of §3's "adapter first, small, high leverage."

Identity is resolved exactly as email's is — the agent's Google account (`email`) + gog
client (`gog_client`) from its repo's `config/agent.json`. The account is the same
Workspace identity that sends the agent's mail; here it authors the agent's docs.
"""
from __future__ import annotations

import csv
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from dataclasses import replace as with_fields
from pathlib import Path

import click

# Reuse the shared identity resolution rather than re-deriving it — re-deriving is the
# exact drift this adapter exists to kill. The "email identity" (slug + Google account +
# gog client) IS the agent's Workspace identity; it authors docs as readily as it sends
# mail. The identity-bleed warning in _identity_from_opts applies verbatim to publishing
# as another agent.
from orchestrator.agent_email import (
    AgentEmailError,
    EmailIdentity,
    NoGoogleAccountError,
    _identity_from_opts,
    _with_identity_options,
    agent_env_value,
    resolve_email_identity,
)

UPLOAD_TIMEOUT = 120  # seconds — a hung gog must not hang the whole turn
GOG_NOT_FOUND = "gog CLI not found on PATH (brew install gogcli)"


class AgentGdocError(Exception):
    """Raised for identity/config problems or a failed publish."""


@dataclass
class GdocIdentity:
    slug: str        # agent slug, e.g. "hal"
    account: str     # Google account / mailbox, e.g. hal@dimagi-ai.com — authors the doc
    client: str      # gog client name (credentials-<client>.json), usually == slug
    root_folder: str = ""   # the agent's <Agent> Drive folder — see resolve_gdoc_identity
    share_default: str = "domain"  # default share posture (agent.json `gdrive_share_default`)
    repo: Path | None = None


# The agent's <Agent> Drive folder id. A `GDRIVE_ROOT_FOLDER` credential in the agent's
# Canopy vault, resolved into ~/.<agent>/.env. A Drive folder id is environment-specific — it differs per
# Workspace/tenant — so it is referenced, never committed. See agent-core/agent-runtime.md.
GDRIVE_ROOT_ENV = "GDRIVE_ROOT_FOLDER"


def resolve_gdoc_identity(repo_dir: Path) -> GdocIdentity:
    """Resolve the agent's doc-authoring identity from its repo + the resolved env.

    Account + client come from the same fields email uses. The agent's Drive root is
    read from the environment (`GDRIVE_ROOT_FOLDER`) — the agent's Canopy vault resolves it
    into ~/.<agent>/.env, so the id never lives in git and
    can differ per environment. `config/agent.json`'s `gdrive_root_folder` remains a
    deprecated fallback for un-provisioned boxes. The other OPTIONAL
    carve-out is `gdrive_share_default` (domain | anyone | none).
    """
    try:
        base = resolve_email_identity(Path(repo_dir))
    except AgentEmailError as e:
        raise AgentGdocError(str(e)) from e
    extra = {}
    aj = Path(repo_dir) / "config" / "agent.json"
    if aj.is_file():
        extra = json.loads(aj.read_text(encoding="utf-8"))
    share_default = (extra.get("gdrive_share_default") or "domain").strip()
    root = (os.environ.get(GDRIVE_ROOT_ENV) or extra.get("gdrive_root_folder") or "").strip()
    return GdocIdentity(
        slug=base.slug, account=base.account, client=base.client,
        root_folder=root,
        share_default=share_default if share_default in ("domain", "anyone", "none") else "domain",
        repo=Path(repo_dir),
    )


def _as_lent_account(ident: EmailIdentity) -> EmailIdentity:
    """`ident` working in Google as the account lent to it for this turn. gog takes the staged access
    token from this process's env, in place of a login of its own. Docs, Sheets and Slides only: mail
    never goes through here, so no agent sends as the account it borrows."""
    from orchestrator.cred_cli import CredError, lent_google_token

    try:
        account, path = lent_google_token(ident.slug)
    except CredError as e:
        raise AgentGdocError(str(e)) from e
    os.environ["GOG_ACCESS_TOKEN"] = json.loads(path.read_text(encoding="utf-8"))["access_token"]
    return with_fields(ident, account=account)


def _gdoc_identity_from_opts(repo, agent, account, client) -> GdocIdentity:
    """Mirror email's identity resolution, then layer on the gdoc carve-outs.

    Reuses _identity_from_opts so the --repo/--agent/--account/--client semantics and the
    identity-bleed warning stay identical to `canopy email`; the share default comes from
    agent.json only when a repo is resolvable (explicit --account has none). The Drive
    root comes from the provisioned env either way, so a bare --account still files
    correctly on a provisioned box.

    An explicit --agent means "act as that agent from wherever I am": its Drive root comes
    from ITS provisioned .env first, because the process env belongs to whoever this session
    is (unset in a project repo, another agent's root in an agent's turn). Without --agent
    the process env wins and the agent's .env is the fallback.

    Identity failures surface as AgentGdocError, so every gdoc command prints one line
    naming --agent instead of a traceback (a session outside an agent repo running
    `canopy gdoc publish` would otherwise get `AgentEmailError: no
    .claude-plugin/plugin.json …` as an uncaught exception)."""
    try:
        base: EmailIdentity = _identity_from_opts(repo, agent, account, client)
    except NoGoogleAccountError as e:
        base = _as_lent_account(e.ident)
    except AgentEmailError as e:
        hint = "" if "--agent" in str(e) else (
            ". To write as an agent from outside its repo, pass --agent <slug>")
        raise AgentGdocError(
            f"{e}{hint} (e.g. `canopy gdoc publish --agent hal --project P1 …`)") from e
    own_root = agent_env_value(base.slug, GDRIVE_ROOT_ENV)
    env_root = (os.environ.get(GDRIVE_ROOT_ENV) or "").strip()
    ident = GdocIdentity(slug=base.slug, account=base.account, client=base.client,
                         repo=base.repo,
                         root_folder=(own_root or env_root) if agent else (env_root or own_root))
    if base.repo:
        try:
            resolved = resolve_gdoc_identity(base.repo)
            ident.share_default = resolved.share_default
            if not ident.root_folder:
                ident.root_folder = resolved.root_folder
        except AgentGdocError:
            pass
    return ident


# --------------------------------------------------------------------------------------
# markdown -> html  (ported verbatim from echo's proven bin/echo_gdoc.py — good rendering,
# deterministic, and independent of Google's own markdown importer quality)
# --------------------------------------------------------------------------------------

def _inline(t: str) -> str:
    # protect code spans
    codes: list[str] = []

    def stash(m):
        codes.append(m.group(1))
        return f"\x00{len(codes)-1}\x00"

    t = re.sub(r"`([^`]+)`", stash, t)
    t = html.escape(t, quote=False)
    t = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r'<a href="\2">\1</a>', t)
    t = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", t)
    t = re.sub(r"__([^_]+)__", r"<strong>\1</strong>", t)
    t = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<em>\1</em>", t)
    t = re.sub(r"(?<!\w)_([^_]+)_(?!\w)", r"<em>\1</em>", t)
    for i, c in enumerate(codes):
        t = t.replace(f"\x00{i}\x00", f"<code>{html.escape(c, quote=False)}</code>")
    return t


_TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")


def _table_cells(row: str) -> list[str]:
    return [c.strip() for c in row.strip().strip("|").split("|")]


_FENCE = re.compile(r"^(\s*)```[^`]*$")
_LIST_MARKER = {"ul": re.compile(r"^\s*[-*+]\s+"), "ol": re.compile(r"^\s*\d+\.\s+")}
#: A line that starts a block of its own, so it never continues a list item's text.
_BLOCK = re.compile(r"^\s*([-*+]|\d+\.)\s+|^\s*(#{1,6}\s|>)|^(-{3,}|\*{3,}|_{3,})\s*$")


def _code_block(lines: list[str], i: int) -> tuple[str, int]:
    """The fenced block opening at `lines[i]` as HTML, its own indent taken off, and the index after it."""
    indent = len(_FENCE.match(lines[i]).group(1))
    i += 1
    code: list[str] = []
    while i < len(lines) and not re.match(r"^\s*```", lines[i]):
        lead = len(lines[i]) - len(lines[i].lstrip())
        code.append(lines[i][min(indent, lead):])
        i += 1
    return "<pre><code>" + html.escape("\n".join(code)) + "</code></pre>", i + 1


def _list_item(lines: list[str], i: int, marker: re.Pattern) -> tuple[str, int]:
    """The item at `lines[i]` as HTML, with the code blocks indented under it, and the index of what follows.
    A blank line ends the list unless its next item, or a code block of this one, comes after it."""
    parts, text = [], [marker.sub("", lines[i])]
    i += 1
    while i < len(lines):
        fence = _FENCE.match(lines[i])
        if fence and fence.group(1):
            code, i = _code_block(lines, i)
            parts += [_inline(" ".join(text)), code]
            text = []
        elif not lines[i].strip():
            j = next((k for k in range(i, len(lines)) if lines[k].strip()), len(lines))
            after = _FENCE.match(lines[j]) if j < len(lines) else None
            if j == len(lines) or not (marker.match(lines[j]) or (after and after.group(1))):
                break
            i = j
        elif fence or _BLOCK.match(lines[i]):
            break
        else:
            text.append(lines[i].strip())
            i += 1
    return "".join([*parts, _inline(" ".join(text))]), i


def md_to_html(md: str) -> str:
    out: list[str] = []
    i = 0
    lines = md.split("\n")

    def flush_p(buf: list[str]):
        if buf:
            out.append("<p>" + _inline(" ".join(buf)) + "</p>")
            buf.clear()

    para: list[str] = []
    while i < len(lines):
        ln = lines[i]
        if _FENCE.match(ln):
            flush_p(para)
            code, i = _code_block(lines, i)
            out.append(code)
            continue
        if not ln.strip():
            flush_p(para)
            i += 1
            continue
        h = re.match(r"^(#{1,6})\s+(.*)$", ln)
        if h:
            flush_p(para)
            lvl = len(h.group(1))
            out.append(f"<h{lvl}>{_inline(h.group(2).strip())}</h{lvl}>")
            i += 1
            continue
        if re.match(r"^(-{3,}|\*{3,}|_{3,})\s*$", ln):
            flush_p(para)
            # NOT <hr/>: Drive's HTML→Doc import merges the rule into a FOLLOWING heading,
            # producing a heading whose text is "---" and demoting the real heading text to
            # a bold paragraph. A plain divider paragraph imports cleanly (round-trip
            # verified).
            out.append("<p>—&nbsp;&nbsp;—&nbsp;&nbsp;—</p>")
            i += 1
            continue
        if _TABLE_ROW.match(ln) and i + 1 < len(lines) and _TABLE_SEP.match(lines[i + 1]):
            # A GFM pipe table. Drive's HTML import renders <table> as a real Doc table;
            # before this the rows fell through to paragraph text and shipped as literal
            # `| a | b | |---|` — the single most common converter leak across the fleet
            # (eva + echo each documented "never write a table" as a standing rule).
            flush_p(para)
            head = _table_cells(ln)
            i += 2
            rows: list[list[str]] = []
            while i < len(lines) and _TABLE_ROW.match(lines[i]):
                rows.append(_table_cells(lines[i]))
                i += 1
            out.append("<table><tr>" + "".join(f"<th>{_inline(c)}</th>" for c in head) + "</tr>"
                       + "".join("<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in r) + "</tr>"
                                 for r in rows)
                       + "</table>")
            continue
        if re.match(r"^>\s?", ln):
            flush_p(para)
            quote: list[str] = []
            while i < len(lines) and re.match(r"^>\s?", lines[i]):
                quote.append(re.sub(r"^>\s?", "", lines[i]))
                i += 1
            out.append("<blockquote>")
            qbuf: list[str] = []
            for q in quote + [""]:
                if q.strip():
                    qbuf.append(q)
                elif qbuf:
                    out.append("<p>" + _inline(" ".join(qbuf)) + "</p>")
                    qbuf = []
            out.append("</blockquote>")
            continue
        marker = next((m for m in _LIST_MARKER.values() if m.match(ln)), None)
        if marker:
            flush_p(para)
            tag = "ul" if marker is _LIST_MARKER["ul"] else "ol"
            items: list[str] = []
            while i < len(lines) and marker.match(lines[i]):
                item, i = _list_item(lines, i, marker)
                items.append(item)
            out.append(f"<{tag}>" + "".join(f"<li>{x}</li>" for x in items) + f"</{tag}>")
            continue
        para.append(ln)
        i += 1
    flush_p(para)
    return "<html><body>" + "\n".join(out) + "</body></html>"


# --------------------------------------------------------------------------------------
# gog command construction (pure — unit-testable without a subprocess)
# --------------------------------------------------------------------------------------

# Sentinel that briefly holds the whole doc body between the plain-text blank (docs write)
# and the markdown re-insert (docs find-replace). Distinctive enough never to collide with
# real content; it exists in the doc only for the microsecond between the two gog calls.
REPLACE_SENTINEL = "__CANOPY_GDOC_BODY_SENTINEL__"


def build_upload_command(identity: GdocIdentity, *, html_path: str, name: str | None,
                         parent: str | None) -> list[str]:
    """`gog drive upload` for a fresh create — convert HTML→Doc into --parent.

    Create-only. An in-place --replace of an existing native Doc does NOT go through
    `drive upload` (a Drive media overwrite is forbidden on Workspace-native Docs)
    — see build_replace_commands for the Docs-API path."""
    cmd = ["gog", "drive", "upload", html_path,
           "--account", identity.account, "--client", identity.client, "--json",
           "--convert-to", "doc"]
    if name:
        cmd += ["--name", name]
    if parent:
        cmd += ["--parent", parent]
    return cmd


def unwrap_markdown(md: str) -> str:
    """Join soft-wrapped lines so every paragraph and list item sits on ONE line.

    For the replace path only. gog's `find-replace --format markdown` matches inline
    markup within a line, so a `**bold span**` that a text editor wrapped across two
    source lines ships with both `**` visible — and it turns the continuation of a list
    item into a separate paragraph. Authors wrap at ~90 columns by habit, so this was a
    recurring leak that a careful read of the markup could not catch.
    Our own create-path renderer already joins wrapped lines, so this makes the two paths
    agree. Fenced code, headings, tables, blockquotes and rules are left untouched."""
    out: list[str] = []
    in_fence = False
    block = re.compile(r"^\s*(#{1,6}\s|>|\||(-{3,}|\*{3,}|_{3,})\s*$)")
    item = re.compile(r"^\s*([-*+]|\d+\.)\s+")
    for ln in md.split("\n"):
        if ln.lstrip().startswith("```"):
            in_fence = not in_fence
            out.append(ln)
            continue
        joinable = (not in_fence and ln.strip() and out and out[-1].strip()
                    and not block.match(ln) and not item.match(ln)
                    and not block.match(out[-1]) and not out[-1].lstrip().startswith("```"))
        if joinable:
            out[-1] = out[-1].rstrip() + " " + ln.strip()
        else:
            out.append(ln)
    return "\n".join(out)


def build_replace_commands(identity: GdocIdentity, *, doc_id: str, md_path: str,
                           name: str | None = None) -> list[list[str]]:
    """The ordered gog calls that replace a NATIVE Doc's body in place, keeping its
    id/link/permissions (a Drive API restriction).

    A Drive media overwrite (`files.update` with media) is forbidden on Workspace-native
    Docs, so we edit through the Docs API instead:
      1. `docs write` — blank the whole body down to a single sentinel (plain text).
      2. `docs find-replace --format markdown` — swap the sentinel for the markdown-rendered
         content (gog does the md→Doc conversion: headings, lists, tables, inline images).
      3. `drive rename` — only if a new --name was given (docs write/find-replace can't rename).
    Returns a list of argv lists to run in sequence; a non-zero exit on any aborts publish."""
    ident = ["--account", identity.account, "--client", identity.client, "--json"]
    cmds = [
        ["gog", "docs", "write", doc_id, *ident, "--text", REPLACE_SENTINEL],
        ["gog", "docs", "find-replace", doc_id, REPLACE_SENTINEL,
         "--content-file", md_path, "--format", "markdown", *ident],
    ]
    if name:
        cmds.append(["gog", "drive", "rename", doc_id, name, *ident])
    return cmds


def build_export_command(identity: GdocIdentity, doc_id: str, out_path: str) -> list[str]:
    """`gog docs export --format md` — read a Doc back as markdown, for round-trip checking.

    `--out` is passed explicitly: gog otherwise writes into its own config dir under a name
    built from the doc TITLE, which is neither predictable nor cleanable."""
    return ["gog", "docs", "export", doc_id, "--format", "md", "--out", out_path,
            "--account", identity.account, "--client", identity.client, "--json"]


# ---- Round-trip render verification (pure — unit-testable without a subprocess) ----------
#
# Detects the replace-path degradation documented in the module docstring. Two independent
# signals, because each alone has a blind spot:
#   1. Degradation signatures in the export. A Doc that really holds a list exports its
#      items as `1.` / `*` markers; an ESCAPED marker (`1\.`, `\-`) or a literal `•` glyph
#      means the "list" is plain paragraph text wearing a list's clothes. High precision.
#   2. A census: source has list items, export has none. Catches a future gog that degrades
#      lists without leaving an escape behind.

# `1\. item` — the marker survived as literal text, so Docs never made it a list.
_ESCAPED_ORDERED = re.compile(r"^\s*>?\s*\d+\\\.\s", re.M)
# `\- item` / `\* item` — same, for bullets.
_ESCAPED_BULLET = re.compile(r"^\s*>?\s*\\[-*+]\s", re.M)
# `• item` — Drive exports a REAL bullet list as `*`/`-`; a literal `•` is a glyph in a
# paragraph, which is what find-replace leaves behind.
_GLYPH_BULLET = re.compile(r"^\s*>?\s*•\s", re.M)

_SRC_ORDERED = re.compile(r"^\s*\d+\.\s+\S", re.M)
_SRC_BULLET = re.compile(r"^\s*[-*+]\s+\S", re.M)
# A real list item in a Drive markdown export (it prefixes list blocks with `> `).
_EXP_LIST = re.compile(r"^\s*>?\s*(?:\d+\.|[-*+])\s+\S", re.M)

# ---- Hyperlinks -------------------------------------------------------------
#
# A dropped hyperlink is the degradation a READER notices first and the check was blindest
# to: the anchor text survives, so the doc looks and reads perfectly, and every citation
# behind it is dead. The list signatures above cannot see it at all — a linkless doc has
# textbook-clean lists.
#
# It is checked by CENSUS (source URL present in the export?) rather than by signature,
# because a lost link leaves NO artefact behind — unlike a flattened list, which at least
# leaves an escaped `1\.`. There is nothing to pattern-match; only the absence is evidence.
#
# WHY THIS IS A STANDING GUARD AND NOT A ONE-OFF FIX: the import's link handling lives
# server-side in Docs, with no release to pin. A behaviour that can flip without a
# version bump is exactly the thing that needs a live check rather than a fix: we
# cannot pin it, so we must be able to SEE it.
_MD_LINK = re.compile(r"\[[^\]]*\]\((https?://[^)\s]+)\)")
# Inline code spans: `[x](y)` inside backticks is content being shown, not a live link.
_INLINE_CODE = re.compile(r"`[^`\n]+`")


def _strip_code_fences(md: str) -> str:
    """Drop fenced code blocks — a `1. x` inside one is content, not a list."""
    return re.sub(r"^```.*?^```", "", md, flags=re.M | re.S)


def _link_targets(md: str) -> list[str]:
    """The URLs of every real markdown link, ignoring fenced and inline code."""
    return _MD_LINK.findall(_INLINE_CODE.sub("", _strip_code_fences(md)))


def _line_at(text: str, match: re.Match) -> str:
    """The line a line-start pattern matched on (it may begin on blank lines above), cut to a readable length."""
    return text[match.start():].lstrip().split("\n", 1)[0][:80]


def replace_degradations(source_md: str, exported_md: str) -> list[str]:
    """Compare a doc's exported markdown to the source it was published from.

    Returns one human-readable finding per construct that did not survive, empty when the
    render is faithful. Pure: the caller does the export."""
    src = _strip_code_fences(source_md)
    exp = exported_md
    findings: list[str] = []

    if raw := _ESCAPED_ORDERED.search(exp):
        findings.append(
            "numbered lists were flattened to plain text (export contains escaped `1\\.` "
            "markers): these are paragraphs that look like a list. "
            f"First: {_line_at(exp, raw)!r}"
        )
    if raw := _ESCAPED_BULLET.search(exp) or _GLYPH_BULLET.search(exp):
        findings.append(
            "bullet lists were flattened to plain text (export contains escaped `\\-` "
            "markers or literal `•` glyphs), though other lists in the Doc may be fine. "
            f"First: {_line_at(exp, raw)!r}"
        )

    # Census fallback: the source had lists and the export has no list items at all.
    src_items = len(_SRC_ORDERED.findall(src)) + len(_SRC_BULLET.findall(src))
    if src_items and not _EXP_LIST.search(exp) and not findings:
        findings.append(
            f"source has {src_items} list item(s) but the published Doc has none — "
            "the list structure was lost in conversion"
        )

    # Literal markup. Drive's markdown export ESCAPES markup characters that are plain
    # text in the Doc, so a `**` the converter failed to turn into bold comes back as
    # `\*\*`, and a pipe-table row that stayed a paragraph as `\|`. Count beyond what
    # the source itself escaped, so a deliberately escaped asterisk is not a finding.
    for token, what in (("\\*\\*", "bold markup (`**`) shipped as literal asterisks — "
                                     "usually a bold span the converter could not close"),
                        ("\\|", "table markup (`|`) shipped as literal pipe text — the "
                                 "table was not converted")):
        if exp.count(token) > src.count(token):
            findings.append(what)

    # Hyperlinks. Compare URL sets, not counts: the export legitimately gains links
    # (Drive auto-links a bare URL), so only a source URL MISSING from the export is a loss.
    src_urls = _link_targets(source_md)
    if src_urls:
        exp_urls = set(_link_targets(exp))
        missing = [u for u in dict.fromkeys(src_urls) if u not in exp_urls]
        if missing:
            total = len(set(src_urls))
            lost = len(missing)
            scope = ("every hyperlink was lost" if lost == total
                     else f"{lost} of {total} hyperlinks were lost")
            findings.append(
                f"{scope} — the anchor text survived but the URL behind it did not, so the "
                f"doc reads fine and every citation is dead (first missing: {missing[0]})"
            )
    return findings


FOLDER_MIME = "application/vnd.google-apps.folder"


def build_list_command(identity: GdocIdentity, parent: str) -> list[str]:
    """`gog drive ls` a folder's children (used to find an existing area/project subfolder)."""
    return ["gog", "drive", "ls", "--parent", parent,
            "--account", identity.account, "--client", identity.client, "--json"]


def build_mkdir_command(identity: GdocIdentity, name: str, parent: str) -> list[str]:
    """`gog drive mkdir` a subfolder under `parent` (used to create a missing area/project folder)."""
    return ["gog", "drive", "mkdir", name, "--parent", parent,
            "--account", identity.account, "--client", identity.client, "--json"]


def parse_list_result(stdout: str) -> list[dict]:
    """Normalize `gog drive ls --json` to a list of file dicts ({id, name, mimeType, …}).

    gog wraps children under a `files` key ({"files": [ … ]}); tolerate a bare list too."""
    try:
        raw = json.loads(stdout)
    except (ValueError, TypeError):
        return []
    files = raw.get("files") if isinstance(raw, dict) else raw
    return [f for f in files if isinstance(f, dict)] if isinstance(files, list) else []


def parse_mkdir_result(stdout: str) -> str:
    """Extract the new folder id from `gog drive mkdir --json` ({"folder": {"id", …}})."""
    try:
        raw = json.loads(stdout)
    except (ValueError, TypeError):
        return ""
    obj = raw if isinstance(raw, dict) else {}
    if isinstance(obj.get("folder"), dict):  # unwrap gog's {"folder": {...}} envelope
        obj = obj["folder"]
    return str(obj.get("id") or obj.get("fileId") or obj.get("file_id") or "")


def find_child_folder(identity: GdocIdentity, parent: str, name: str,
                      runner=subprocess.run) -> str:
    """Return the id of the child FOLDER named `name` under `parent`, or "" if absent.

    Name match is exact + folder-typed, so a same-named file never shadows the folder."""
    r = _run_gog(build_list_command(identity, parent), runner)
    if r.returncode != 0:
        raise AgentGdocError(
            f"gog drive ls failed listing {parent} as {identity.account}: "
            f"{(r.stderr or r.stdout or '').strip()[:300]}"
        )
    for f in parse_list_result(r.stdout):
        if f.get("mimeType") == FOLDER_MIME and (f.get("name") or "") == name:
            return str(f.get("id") or "")
    return ""


def folder_contents(identity: GdocIdentity, folder_id: str, runner=subprocess.run) -> list[dict]:
    """Non-folder children of `folder_id` — what already lives in a project folder.

    Used to REPORT reuse (see `resolve_subfolder`'s `trace`). Best-effort by design: this
    is advisory context, so a listing failure must never fail a publish."""
    try:
        r = _run_gog(build_list_command(identity, folder_id), runner)
    except Exception:
        return []
    if r.returncode != 0:
        return []
    return [f for f in parse_list_result(r.stdout) if f.get("mimeType") != FOLDER_MIME]


def _find_or_create_folder(identity: GdocIdentity, parent: str, name: str, runner,
                           trace: list | None = None, create: bool = True) -> str:
    fid = find_child_folder(identity, parent, name, runner) if parent else ""
    if fid:
        if trace is not None:
            trace.append({"name": name, "id": fid, "created": False})
        return fid
    if not create:
        return ""
    r = _run_gog(build_mkdir_command(identity, name, parent), runner)
    if r.returncode != 0:
        raise AgentGdocError(
            f"gog drive mkdir {name!r} under {parent} failed as {identity.account}: "
            f"{(r.stderr or r.stdout or '').strip()[:300]}"
        )
    fid = parse_mkdir_result(r.stdout)
    if not fid:
        raise AgentGdocError(f"gog drive mkdir {name!r} returned no folder id: {r.stdout!r}")
    if trace is not None:
        trace.append({"name": name, "id": fid, "created": True})
    return fid


def resolve_subfolder(identity: GdocIdentity, *, area: str = "Projects",
                      project: str | None = None, runner=subprocess.run,
                      trace: list | None = None, create: bool = True) -> str:
    """Find-or-create `<agent root>/<area>[/<project>]` and return its folder id.

    Implements the fleet filing layout (agent-core/deliverables.md): every agent's
    Drive root (`GDRIVE_ROOT_FOLDER`) is its `<Agent>` folder under the shared root; deliverables land
    in `Projects/<project>` and durable trackers in `Process State`. Reuse-then-create by
    exact name keeps the same folder stable across turns, so the next turn re-files there
    instead of spawning a duplicate. Requires a resolved Drive root; pass --parent to bypass.

    Pass `trace` (a list) to learn which folders were REUSED vs CREATED. Reuse is silent
    otherwise, and silence is the problem: Eva built a trip roster while a
    project folder for that same trip already existed holding a doc that contradicted her
    assumptions — she never saw it, and the deliverable was wrong as a result. The layout is
    only worth having if the agent notices when it is landing on top of prior work."""
    if not identity.root_folder:
        raise AgentGdocError(
            f"no Drive root resolved (${GDRIVE_ROOT_ENV}) — it comes from "
            "the agent's GDRIVE_ROOT_FOLDER credential; run `canopy agent env` (the agent's setup) and "
            "re-source "
            "~/.<agent>/.env, or pass --parent explicitly")
    area_id = _find_or_create_folder(identity, identity.root_folder, (area or "Projects").strip(),
                                     runner, trace, create)
    if not project or not project.strip():
        return area_id
    return _find_or_create_folder(identity, area_id, project.strip(), runner, trace, create)


def build_share_command(identity: GdocIdentity, file_id: str, *, share: str,
                        email: str | None) -> list[str]:
    """`gog drive share` for domain (dimagi.com reader), anyone-with-link reader, or a
    specific user. `none` never calls this."""
    cmd = ["gog", "drive", "share", file_id,
           "--account", identity.account, "--client", identity.client, "--json"]
    if share == "domain":
        cmd += ["--to", "domain", "--domain", "dimagi.com", "--role", "reader"]
    elif share == "anyone":
        cmd += ["--to", "anyone", "--role", "reader"]
    elif share == "user":
        if not email:
            raise AgentGdocError("--share user requires --share-email <addr>")
        cmd += ["--to", "user", "--email", email, "--role", "reader"]
    else:
        raise AgentGdocError(f"unknown share posture {share!r} (domain|anyone|user|none)")
    return cmd


def parse_upload_result(stdout: str) -> dict:
    """Normalize gog's --json upload output to {id, url, raw}.

    gog wraps the created file under a `file` envelope: {"file": {"id", "webViewLink", …}}
    (confirmed live, gog v0.12) — unwrap it. Liberal on the inner key names too, so a gog
    version bump doesn't silently drop the id/link callers record into their state."""
    try:
        raw = json.loads(stdout)
    except (ValueError, TypeError):
        return {"id": "", "url": "", "raw": (stdout or "").strip()}
    obj = raw if isinstance(raw, dict) else {}
    if isinstance(obj.get("file"), dict):  # unwrap gog's {"file": {...}} envelope
        obj = obj["file"]
    file_id = obj.get("id") or obj.get("fileId") or obj.get("file_id") or ""
    url = (obj.get("webViewLink") or obj.get("webviewlink") or obj.get("link")
           or obj.get("url") or "")
    if not url and file_id:
        url = f"https://docs.google.com/document/d/{file_id}/edit"
    return {"id": str(file_id), "url": url, "raw": raw}


def _run_gog(cmd: list[str], runner) -> subprocess.CompletedProcess:
    try:
        return runner(cmd, capture_output=True, text=True, timeout=UPLOAD_TIMEOUT)
    except FileNotFoundError:
        raise AgentGdocError(GOG_NOT_FOUND)
    except subprocess.TimeoutExpired:
        raise AgentGdocError(
            f"gog {cmd[1]} {cmd[2]} timed out after {UPLOAD_TIMEOUT}s as {cmd[cmd.index('--account')+1]}"
        )


def verify_permissions(identity: GdocIdentity, file_id: str, *, share: str,
                       email: str | None, runner=subprocess.run) -> bool:
    """Read back the file's permissions and confirm the intended grant is actually there.

    The share-verify step echo and hal both hand-rolled: a create-then-share flow can
    silently leave a doc unshared (share call swallowed, wrong drive), and the agent then
    hands out a link nobody can open. `none` is trivially verified true."""
    if share == "none":
        return True
    r = _run_gog(["gog", "drive", "permissions", file_id, "--account", identity.account,
                  "--client", identity.client, "--json"], runner)
    if r.returncode != 0:
        return False
    try:
        perms = json.loads(r.stdout)
    except (ValueError, TypeError):
        return False
    # gog may wrap the list under a key or return it bare — normalize to a list of dicts.
    if isinstance(perms, dict):
        perms = perms.get("permissions") or perms.get("results") or list(perms.values())
    if not isinstance(perms, list):
        return False

    def _t(p):
        return (p.get("type") or "").lower()

    for p in perms:
        if not isinstance(p, dict):
            continue
        if share == "domain" and _t(p) == "domain" and (p.get("domain") or "").lower() == "dimagi.com":
            return True
        if share == "anyone" and _t(p) == "anyone":
            return True
        if share == "user" and _t(p) == "user" and email and \
                (p.get("emailAddress") or p.get("email") or "").lower() == email.lower():
            return True
    return False


def verify_published_render(identity: GdocIdentity, doc_id: str, *, md_path: str,
                            runner=subprocess.run) -> list[str]:
    """Export a just-published Doc and report what the conversion destroyed.

    Runs on BOTH paths. Create (HTML→Doc import) renders LISTS faithfully while gog's
    markdown find-replace does not, but that does not make create safe in general: a
    create path with no read-back could return `verified: true` for a doc whose every
    citation had been stripped. A path we never look at is a path whose
    degradations we learn about from the reader.

    Returns [] when the render is faithful. **A failed export returns [] (treated as
    verified), deliberately**: this check exists to catch a mangled body, and turning a
    transient export blip into a publish failure would make a working deliverable look
    broken. A false clean beats a false alarm here — the loud signal is the mangled body,
    which is deterministic, not the export, which is a network call.

    **But it SAYS SO on stderr, because a check that can silently never run is worse than
    no check at all.** `gog docs export --out <path>` refuses to write a file
    that already exists (`open <path>: file exists`, exit 1), so handing it a
    `NamedTemporaryFile(delete=False)` path — which exists by construction — would make
    the export return 1 on every call, the fail-open would swallow it, and every
    `"degraded": []` would mean "we did not look", indistinguishable from "we
    looked and it was fine".

    The output path is a fresh name inside a private `mkdtemp()` directory — nothing
    creates it, so gog writes it. Deliberately NOT gog's `--overwrite` flag: that couples
    this to a gog version (the module targets v0.12+, the flag is newer), and not creating
    the file is correct against every version."""
    out_dir = ""
    try:
        out_dir = tempfile.mkdtemp(prefix="canopy-gdoc-verify-")
        # The file must NOT exist when gog opens it — see the docstring.
        out_path = os.path.join(out_dir, "export.md")
        r = _run_gog(build_export_command(identity, doc_id, out_path), runner)
        if r.returncode != 0:
            sys.stderr.write(
                "note: could not read the doc back to verify its render "
                f"(gog docs export exit {r.returncode}): "
                f"{(r.stderr or r.stdout or '').strip()[:200]}\n"
                "      publishing anyway — but nothing checked this body.\n")
            return []
        exported = Path(out_path).read_text(encoding="utf-8", errors="replace")
        if not exported.strip():
            sys.stderr.write("note: the doc read back EMPTY, so its render was not "
                             "verified — open it before sharing the link.\n")
            return []
        return replace_degradations(Path(md_path).read_text(encoding="utf-8"), exported)
    except (AgentGdocError, OSError):
        return []
    finally:
        if out_dir:
            try:
                shutil.rmtree(out_dir, ignore_errors=True)
            except OSError:
                pass


def publish(identity: GdocIdentity, *, name: str | None, parent: str | None, md_path: str,
            share: str, share_email: str | None = None, replace: str | None = None,
            dry_run: bool = False, runner=subprocess.run) -> dict:
    """Publish a markdown file as a rendered Google Doc authored as the agent.

    Create: convert HTML→Doc into `parent`, share, and verify the share landed.
    Replace: update an existing native Doc's body in place via the Docs API — same
    id/link/permissions (a Drive API restriction). dry_run reports the commands without touching Drive."""
    if not replace and not (name and parent):
        raise AgentGdocError("--name and --parent are required for a new doc "
                             f"(set --parent, or provision ${GDRIVE_ROOT_ENV}); "
                             "use --replace <fileId> to update an existing doc")

    # ---- Replace: in-place Docs-API edit (native-Doc safe, keeps id/link/permissions) ----
    if replace:
        # gog's converter needs every paragraph on one line — see unwrap_markdown.
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False,
                                         encoding="utf-8") as tf:
            tf.write(unwrap_markdown(Path(md_path).read_text(encoding="utf-8")))
            unwrapped_path = tf.name
        try:
            return _publish_replace(identity, replace=replace, name=name, md_path=md_path,
                                    content_path=unwrapped_path, dry_run=dry_run,
                                    runner=runner)
        finally:
            os.unlink(unwrapped_path)

    # ---- Create: convert HTML→Doc into `parent`, share, verify ----
    return _publish_create(identity, name=name, parent=parent, md_path=md_path, share=share,
                           share_email=share_email, dry_run=dry_run, runner=runner)


def _publish_replace(identity: GdocIdentity, *, replace: str, name: str | None, md_path: str,
                     content_path: str, dry_run: bool, runner) -> dict:
    replace_cmds = build_replace_commands(identity, doc_id=replace, md_path=content_path,
                                          name=name)
    url = f"https://docs.google.com/document/d/{replace}/edit"
    if dry_run:
        return {"dry_run": True, "account": identity.account, "client": identity.client,
                "replace": replace, "name": name, "url": url, "share": "preserved",
                "replace_cmds": replace_cmds}
    for c in replace_cmds:
        r = _run_gog(c, runner)
        if r.returncode != 0:
            raise AgentGdocError(
                f"gog {c[1]} {c[2]} failed (exit {r.returncode}) as {identity.account}: "
                f"{(r.stderr or r.stdout or '').strip()[:400]}"
            )
    # Read the doc back and confirm it actually renders what we published. gog's
    # markdown find-replace silently flattens lists (see module docstring), so
    # "verified": true must not be handed out for a body nobody looked at.
    degraded = verify_published_render(identity, replace, md_path=md_path, runner=runner)
    # Replace preserves the doc's existing sharing — never re-share (posture would drift).
    return {"id": replace, "url": url, "raw": "", "replaced": True,
            "shared": "preserved", "verified": not degraded, "degraded": degraded}


def _publish_create(identity: GdocIdentity, *, name: str | None, parent: str | None,
                    md_path: str, share: str, share_email: str | None, dry_run: bool,
                    runner) -> dict:
    body_html = md_to_html(Path(md_path).read_text(encoding="utf-8"))
    with tempfile.NamedTemporaryFile("w", suffix=".html", delete=False, encoding="utf-8") as tf:
        tf.write(body_html)
        html_path = tf.name
    try:
        upload_cmd = build_upload_command(identity, html_path=html_path, name=name,
                                          parent=parent)
        share_cmd = (build_share_command(identity, "<file_id>", share=share, email=share_email)
                     if share != "none" else None)
        if dry_run:
            return {"dry_run": True, "account": identity.account, "client": identity.client,
                    "name": name, "parent": parent, "replace": "",
                    "share": share, "share_email": share_email or "",
                    "upload_cmd": upload_cmd, "share_cmd": share_cmd, "html": body_html}

        r = _run_gog(upload_cmd, runner)
        if r.returncode != 0:
            raise AgentGdocError(
                f"gog drive upload failed (exit {r.returncode}) as {identity.account}: "
                f"{(r.stderr or r.stdout or '').strip()[:400]}"
            )
        result = parse_upload_result(r.stdout)
        file_id = result["id"]
        if not file_id:
            raise AgentGdocError(f"gog drive upload returned no file id: {result['raw']!r}")

        result["shared"] = share if share != "none" else "none"
        result["verified"] = True
        # Read the created doc back too. `verified` keeps meaning "the share landed";
        # a mangled body reports through `degraded`, which the CLI checks first.
        result["degraded"] = verify_published_render(identity, file_id, md_path=md_path,
                                                     runner=runner)
        if share != "none":
            s = _run_gog(build_share_command(identity, file_id, share=share, email=share_email), runner)
            if s.returncode != 0:
                raise AgentGdocError(
                    f"doc created ({result['url']}) but share failed (exit {s.returncode}): "
                    f"{(s.stderr or s.stdout or '').strip()[:300]}"
                )
            result["verified"] = verify_permissions(identity, file_id, share=share,
                                                     email=share_email, runner=runner)
        return result
    finally:
        os.unlink(html_path)


# --------------------------------------------------------------------------------------
# Sheets — the same filing contract for tabular deliverables
#
# WHY THIS EXISTS. `publish` above renders markdown into a Doc, files it under
# the agent's root, shares it and verifies. There was no equivalent for a SPREADSHEET, so a
# skill that legitimately needs one — a target roster, a tracker, any grid a human works in
# — had nothing to call and fell through to raw `gog sheets create`, which lands in My Drive
# root, unshared. That is exactly what happened.
#
# The filing rails can only ever say "no". Adding a rail without adding this would just have
# blocked the work with nowhere to send it: a rail can be right about the risk and wrong
# about the remedy.
# --------------------------------------------------------------------------------------

def read_table(path: str) -> list[list[str]]:
    """Read a TSV/CSV file into a grid. Delimiter is inferred from the extension (.csv →
    comma, anything else → tab), because roster/tracker data is far likelier to contain a
    comma than a tab."""
    delim = "," if Path(path).suffix.lower() == ".csv" else "\t"
    with open(path, newline="", encoding="utf-8") as fh:
        return [row for row in csv.reader(fh, delimiter=delim)]


def parse_tab_spec(spec: str) -> tuple[str, str]:
    """`"Name=path.tsv"` → ("Name", "path.tsv"); a bare path → (stem, path).

    Split on the FIRST `=` only, so a path containing `=` survives."""
    if "=" in spec:
        name, _, path = spec.partition("=")
        name, path = name.strip(), path.strip()
        if not name or not path:
            raise AgentGdocError(f"bad --tab {spec!r} — expected \"Name=path.tsv\"")
        return name, path
    return Path(spec).stem, spec


def build_sheet_create_command(identity: GdocIdentity, *, name: str, parent: str,
                               tab_names: list[str]) -> list[str]:
    """`gog sheets create` INTO `parent`, with every tab named up front.

    `--parent` is the whole point: it is what keeps the new spreadsheet out of My Drive root."""
    cmd = ["gog", "sheets", "create", name, "--parent", parent,
           "--account", identity.account, "--client", identity.client, "--json"]
    if tab_names:
        cmd += ["--sheets", ",".join(tab_names)]
    return cmd


_MONTH = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
          r"sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?")
_YEARLESS_DATE = re.compile(rf"\b(?:\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH}|{_MONTH}\s+\d{{1,2}}(?:st|nd|rd|th)?)(?!\w)",
                            re.IGNORECASE)
_YEAR = re.compile(r"\b\d{4}\b")


def _keep_yearless_date(cell: str) -> str:
    """Quote a date that names no year, so Sheets keeps it as the text we wrote.

    `gog sheets update` writes USER_ENTERED (formulas and numbers must work), and Sheets
    reads "Mon 11 Jan, 4:00 PM" as a date in the CURRENT year: written in December for
    January, it comes back as "Sun 11 Jan". A leading apostrophe is Sheets' own "this is
    text" mark and is not displayed. Formulas, numbers and dates with a year are untouched."""
    if (isinstance(cell, str) and not cell.startswith(("=", "'"))
            and _YEARLESS_DATE.search(cell) and not _YEAR.search(cell)):
        return "'" + cell
    return cell


def build_sheet_update_command(identity: GdocIdentity, sheet_id: str, *, tab: str,
                               rows: list[list[str]]) -> list[str]:
    """`gog sheets update` a tab's values. The A1 range is sized to the grid so the write
    covers exactly what we hold and never trails stale cells from a wider prior range."""
    return ["gog", "sheets", "update", sheet_id, _grid_range(tab, rows),
            "--values-json", json.dumps([[_keep_yearless_date(c) for c in r] for r in rows]),
            "--account", identity.account, "--client", identity.client, "--json"]


def _grid_range(tab: str, rows: list[list[str]]) -> str:
    width = max(1, max((len(r) for r in rows), default=1))
    return f"{tab}!A1:{_a1_col(width)}{max(1, len(rows))}"


def _number(text: str) -> float | None:
    """The number a cell plainly is, else None. "007" and "+4412" are codes, not numbers."""
    bare = text.replace(",", "")
    return float(bare) if re.fullmatch(r"-?(?:0|[1-9]\d*)?(?:\.\d+)?", bare) and re.search(r"\d", bare) else None


def _shows_as_written(wrote: str, shows: str) -> bool:
    """Whether a cell displays what we wrote, allowing a formula's result and number formatting."""
    if wrote.startswith("="):
        return True
    wrote, shows = " ".join(wrote.removeprefix("'").split()), " ".join(shows.split())
    if wrote.casefold() == shows.casefold():
        return True
    number = _number(wrote)
    return number is not None and number == _number(shows)


def changed_cells(identity: GdocIdentity, sheet_id: str, grids: list[tuple[str, list[list[str]]]],
                  runner=subprocess.run) -> list[dict] | None:
    """Read every tab back and list the cells Sheets shows differently from what we wrote.

    Cells go in as USER_ENTERED, so Sheets may turn "3-4" into a date or "007" into 7 and
    still report a good write. None means a tab could not be read, which is not "no changes"."""
    changed = []
    for tab, rows in grids:
        r = _run_gog(["gog", "sheets", "get", sheet_id, _grid_range(tab, rows),
                      "--account", identity.account, "--client", identity.client, "--json"], runner)
        try:
            shown = json.loads(r.stdout).get("values") or [] if r.returncode == 0 else None
        except (ValueError, TypeError, AttributeError):
            shown = None
        if shown is None:
            sys.stderr.write(f"note: could not read tab {tab!r} back (exit {r.returncode}), so nothing "
                             "checked its cells. Open the sheet before sharing the link.\n")
            return None
        for i, row in enumerate(rows):
            for j, wrote in enumerate(row):
                shows = str(shown[i][j]) if i < len(shown) and j < len(shown[i]) else ""
                if not _shows_as_written(str(wrote), shows):
                    changed.append({"tab": tab, "cell": f"{_a1_col(j + 1)}{i + 1}",
                                    "wrote": wrote, "shows": shows})
    if changed:
        sys.stderr.write(
            f"WARNING: Sheets shows {len(changed)} cell(s) differently from what was written. Fix them "
            "before sharing the link (a leading ' keeps a cell as text):\n"
            + "".join(f"  - {c['tab']}!{c['cell']}: wrote {c['wrote']!r}, shows {c['shows']!r}\n"
                      for c in changed[:20]))
    return changed


def _a1_col(n: int) -> str:
    """1 → A, 26 → Z, 27 → AA. Sheets columns are bijective base-26, not plain base-26."""
    out = ""
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


def parse_sheet_create_result(stdout: str) -> dict:
    """Normalize `gog sheets create --json` to {id, url, raw}, tolerating gog's envelopes."""
    raw = stdout or ""
    try:
        obj = json.loads(raw)
    except (ValueError, TypeError):
        return {"id": "", "url": "", "raw": raw}
    if isinstance(obj, dict):
        for key in ("spreadsheet", "file"):
            if isinstance(obj.get(key), dict):
                obj = obj[key]
                break
    if not isinstance(obj, dict):
        return {"id": "", "url": "", "raw": raw}
    sid = str(obj.get("spreadsheetId") or obj.get("id") or "")
    url = str(obj.get("spreadsheetUrl") or obj.get("webViewLink") or obj.get("url") or "")
    if sid and not url:
        url = f"https://docs.google.com/spreadsheets/d/{sid}/edit"
    return {"id": sid, "url": url, "raw": raw}


def publish_sheet(identity: GdocIdentity, *, name: str, parent: str | None,
                  tabs: list[tuple[str, str]], share: str, share_email: str | None = None,
                  dry_run: bool = False, runner=subprocess.run) -> dict:
    """Publish TSV/CSV files as a Google Sheet authored as the agent — filed, shared, verified.

    One `--tab` per worksheet. Mirrors `publish`'s contract exactly, including refusing to
    create without a destination: a Sheet in My Drive root is the defect this closes."""
    if not name:
        raise AgentGdocError("--name is required for a new sheet")
    if not tabs:
        raise AgentGdocError("at least one --tab/--tsv is required")
    if not parent:
        raise AgentGdocError(
            f"--parent is required for a new sheet (set --project/--area, or provision "
            f"${GDRIVE_ROOT_ENV}) — a Sheet with no destination lands in My Drive root, "
            "which is the one thing agent-core/deliverables.md forbids")

    grids = [(tab, read_table(path)) for tab, path in tabs]
    create_cmd = build_sheet_create_command(identity, name=name, parent=parent,
                                            tab_names=[t for t, _ in grids])
    if dry_run:
        return {"dry_run": True, "account": identity.account, "client": identity.client,
                "name": name, "parent": parent, "share": share,
                "share_email": share_email or "",
                "tabs": [{"tab": t, "rows": len(g)} for t, g in grids],
                "create_cmd": create_cmd}

    r = _run_gog(create_cmd, runner)
    if r.returncode != 0:
        raise AgentGdocError(
            f"gog sheets create failed (exit {r.returncode}) as {identity.account}: "
            f"{(r.stderr or r.stdout or '').strip()[:400]}"
        )
    result = parse_sheet_create_result(r.stdout)
    sheet_id = result["id"]
    if not sheet_id:
        raise AgentGdocError(f"gog sheets create returned no spreadsheet id: {result['raw']!r}")

    for tab, rows in grids:
        u = _run_gog(build_sheet_update_command(identity, sheet_id, tab=tab, rows=rows), runner)
        if u.returncode != 0:
            raise AgentGdocError(
                f"sheet created ({result['url']}) but writing tab {tab!r} failed "
                f"(exit {u.returncode}): {(u.stderr or u.stdout or '').strip()[:300]}"
            )

    result["tabs"] = [{"tab": t, "rows": len(g)} for t, g in grids]
    # `verified` means the share landed; what Sheets did to the cells is reported apart.
    result["changed_cells"] = changed_cells(identity, sheet_id, grids, runner)
    result["shared"] = share if share != "none" else "none"
    result["verified"] = True
    if share != "none":
        s = _run_gog(build_share_command(identity, sheet_id, share=share, email=share_email), runner)
        if s.returncode != 0:
            raise AgentGdocError(
                f"sheet created ({result['url']}) but share failed (exit {s.returncode}): "
                f"{(s.stderr or s.stdout or '').strip()[:300]}"
            )
        result["verified"] = verify_permissions(identity, sheet_id, share=share,
                                                email=share_email, runner=runner)
    return result


# --------------------------------------------------------------------------------------
# CLI  (`canopy gdoc …`)
# --------------------------------------------------------------------------------------

def _report_reuse(identity: GdocIdentity, trace: list, parent: str | None, *,
                  dry_run: bool = False) -> None:
    """Say out loud when we landed in a folder that ALREADY holds work.

    Silent reuse costs real deliverables: an agent can build a trip roster while a
    project folder for that same trip already exists, holding
    a doc that contradicted the window the roster was built on. The
    filing layout's whole value is that the next turn finds the last one's work — so when
    it does, it has to be visible. Advisory only: never fails the publish."""
    if dry_run or not trace:
        return
    reused = [t for t in trace if not t.get("created")]
    created = [t for t in trace if t.get("created")]
    for t in created:
        sys.stderr.write(f"note: created folder {t['name']!r}\n")
    if not reused or not parent:
        return
    existing = folder_contents(identity, parent)
    leaf = reused[-1]["name"]
    if not existing:
        sys.stderr.write(f"note: reusing existing folder {leaf!r} (empty)\n")
        return
    sys.stderr.write(
        f"note: reusing existing folder {leaf!r} — it ALREADY holds {len(existing)} file(s):\n"
        + "".join(f"    - {f.get('name', '?')}\n" for f in existing[:10])
        + ("    …\n" if len(existing) > 10 else "")
        + "  Read what is there before treating this as new work, and prefer updating an\n"
          "  existing artifact in place (--replace <id>) over adding a parallel one.\n"
    )


def _review_after_write(ident: GdocIdentity, doc_id: str, **expect) -> dict:
    """Record that the agent wrote DOC_ID, then review it (gdoc_review.py).

    Both markers land here, in order, so a clean review clears the fleet Stop hook
    (agent-core/gdoc_gate.py) without the agent having to remember a second command."""
    from orchestrator import gdoc_review
    gdoc_review.mark(gdoc_review.agent_home(ident.slug), "published", doc_id)
    review = gdoc_review.review_doc(slug=ident.slug, account=ident.account,
                                    client=ident.client, doc_id=doc_id, repo=ident.repo,
                                    **expect)
    if review.get("error"):
        sys.stderr.write(f"note: the doc was written but NOT reviewed ({review['error']}). "
                         f"Run `canopy gdoc check {doc_id}` before sharing the link.\n")
    for w in review.get("warns", []):
        sys.stderr.write(f"note: {w}\n")
    return review


def _destination(ident: GdocIdentity, area: str | None, project: str | None, trace: list,
                 dry_run: bool) -> str:
    """The folder a --project/--area publish files into.

    A project deliverable resolves THROUGH the agent's canopy-web project (`--project P1` or
    its name): the folder the project links, linked on first use when it has none — so the
    folder is a property of the project rather than a name two systems must keep agreeing
    on. A dry run reads the board and Drive but never writes either: a folder it would
    create comes back as a "(would create …)" placeholder."""
    area = (area or "Projects").strip()
    if project and area == "Projects":
        from orchestrator.project_folder import resolve_project_destination
        return resolve_project_destination(ident, project, trace=trace, dry_run=dry_run)
    found = resolve_subfolder(ident, area=area, project=project, trace=trace, create=not dry_run)
    return found or f"(would create {'/'.join(x for x in (area, project) if x)})"


def _task_destination(ident: GdocIdentity, task_ref: str, project: str | None, area: str | None,
                      trace: list, dry_run: bool) -> str:
    """The folder a --task publish files into (orchestrator.task_folder). A task already
    names its project, so --project/--area beside it could only disagree with it."""
    if project or area:
        raise AgentGdocError("--task already names its project and folder; drop --project/--area")
    from orchestrator.task_folder import resolve_task_destination
    return resolve_task_destination(ident, task_ref, trace=trace, dry_run=dry_run)


@click.group("gdoc")
def gdoc_group():
    """Author Google Docs as the agent — shared engine, per-agent identity
    (shared-gog-gdrive.md §5, interim doc adapter)."""


@gdoc_group.command("publish")
@_with_identity_options
@click.option("--md", "md_file", required=True, type=click.Path(exists=True, dir_okay=False),
              help="Markdown file to render into a Google Doc.")
@click.option("--name", help="Doc title (required for a new doc).")
@click.option("--parent", help="Destination Drive folder id (bypasses --project/--area resolution).")
@click.option("--project", help="The agent's canopy-web project (P<N> or its name): file into the "
              "Drive folder it links, creating <agent root>/Projects/<name> and linking it "
              "when it has none. A name with no project files into Projects/<name>.")
@click.option("--area", help="Top-level area under the agent root when resolving a destination: "
              "'Projects' (deliverables, default) or 'Process State' (durable trackers).")
@click.option("--task", "task_ref", help="The agent's canopy-web task (T<N>): file into the Drive "
              "folder it links, else find-or-create Projects/<project>/<ext_id title> (inside its "
              "parent task's folder, for a subtask) and record it on the task.")
@click.option("--replace", help="File id of an existing Doc to update IN PLACE (keeps the link).")
@click.option("--share", type=click.Choice(["domain", "anyone", "user", "none"]), default=None,
              help="Share posture (default: agent.json `gdrive_share_default`, else domain).")
@click.option("--share-email", help="Recipient for --share user.")
@click.option("--dry-run", is_flag=True, help="Render + print the commands without touching Drive.")
def gdoc_publish(repo, agent, account, client, md_file, name, parent, project, area, task_ref,
                 replace, share, share_email, dry_run):
    """Publish MD as a rendered Google Doc authored as the agent, filed + shared + verified.

    Destination (create only): explicit --parent wins; else --project/--area resolve a
    per-project subfolder under the agent's resolved Drive root (the fleet filing layout,
    agent-core/deliverables.md); else it falls back to the root folder. Emits JSON with the
    doc id + url + whether the share verified — link the url as a deliverable (never paste
    the doc body inline).
    """
    try:
        ident = _gdoc_identity_from_opts(repo, agent, account, client)
        trace: list = []
        if not replace and not parent:
            if task_ref:
                parent = _task_destination(ident, task_ref, project, area, trace, dry_run)
            elif project or area:
                parent = _destination(ident, area, project, trace, dry_run)
            else:
                parent = ident.root_folder or None
        share = share or ident.share_default
        result = publish(ident, name=name, parent=parent, md_path=md_file, share=share,
                         share_email=share_email, replace=replace, dry_run=dry_run)
        _report_reuse(ident, trace, parent, dry_run=dry_run)
    except AgentGdocError as e:
        raise click.ClickException(str(e))
    if not dry_run and result.get("id"):
        review = _review_after_write(ident, result["id"])
        result["review"] = review
        result["degraded"] = (result.get("degraded") or []) + review.get("fails", [])
    click.echo(json.dumps(result, indent=2))
    if dry_run:
        return
    degraded = result.get("degraded") or []
    if degraded:
        # The remedy differs by path, and the replace-path advice ("publish a new doc
        # instead") is nonsense on a create — it already IS a new doc.
        remedy = (
            "  gog's markdown find-replace builds no Doc lists. "
            "Publish a NEW doc instead (drop --replace), which renders correctly, or "
            "rewrite the affected sections without list syntax.\n"
            if result.get("replaced") else
            "  Drive's HTML→Doc import dropped this. Check the doc "
            "before sharing it; for lost hyperlinks, writing the URLs out in full survives "
            "the import because they are just text.\n"
        )
        sys.stderr.write(
            "WARNING: the doc published, but the conversion mangled it — do NOT hand out "
            "this link yet:\n"
            + "".join(f"  - {d}\n" for d in degraded)
            + remedy
        )
        sys.exit(1)
    if not result.get("verified", True):
        sys.stderr.write("WARNING: could not verify the share landed — open the url and "
                         "check access before handing out the link.\n")
        sys.exit(1)


@gdoc_group.command("email-blocks")
@_with_identity_options
@click.argument("doc_id")
@click.option("--blocks", "blocks_file", required=True, type=click.Path(exists=True, dir_okay=False),
              help='JSON list of {"anchor", "to", "cc", "bcc", "subject", "body"} — one per block.')
def gdoc_email_blocks(repo, agent, account, client, doc_id, blocks_file):
    """Turn @@EMAIL_<key>@@ anchor paragraphs in DOC_ID into email draft blocks.

    Each block is the To/Cc/Bcc/Subject/Body table Docs renders with a Gmail icon in the
    margin — click it for a pre-filled Gmail draft. Publish the doc first (anchors alone on
    Normal-text lines), then run this ONCE, last: a later `publish --replace` wipes the
    blocks. Every anchor is validated before anything is written. Procedure:
    agent-core/email-drafts.md.
    """
    from orchestrator.gdoc_email_blocks import EmailBlockError, GogDocs, insert_email_blocks
    try:
        ident = _gdoc_identity_from_opts(repo, agent, account, client)
        blocks = json.loads(Path(blocks_file).read_text(encoding="utf-8"))
        if not isinstance(blocks, list) or not blocks:
            raise click.ClickException("--blocks must be a non-empty JSON list")
        result = insert_email_blocks(GogDocs(ident.account, ident.client), doc_id, blocks)
    except (AgentGdocError, EmailBlockError, json.JSONDecodeError) as e:
        raise click.ClickException(str(e))
    review = _review_after_write(ident, doc_id)
    result["review"] = review
    click.echo(json.dumps(result, indent=2))
    if result["unusedAnchors"]:
        sys.stderr.write("WARNING: anchors left in the doc with no block: "
                         + ", ".join(result["unusedAnchors"]) + "\n")
    if review.get("fails"):
        sys.stderr.write("WARNING: the blocks went in, but the doc fails review — do NOT "
                         "hand out this link yet:\n"
                         + "".join(f"  - {f}\n" for f in review["fails"]))
        sys.exit(1)


@gdoc_group.command("suggest")
@_with_identity_options
@click.argument("doc_id")
@click.option("--edits", "edits_file", required=True,
              type=click.Path(exists=True, dir_okay=False),
              help='JSON list of {"find": <unique text>, and one of "replace" / "insert_after" '
                   '/ "insert_before" / "delete": true}.')
@click.option("--dry-run", is_flag=True,
              help="Resolve every edit against the doc and print the batch; write nothing.")
def gdoc_suggest(repo, agent, account, client, doc_id, edits_file, dry_run):
    """Edit a doc as TRACKED SUGGESTIONS (Suggesting mode), not direct writes.

    Use this whenever the doc is not the agent's own, or a human asked for changes "in edit
    mode" / "with track changes". Each `find` must match exactly once in the doc as it reads
    now (pending suggestions included); everything goes in one batch, and a response without
    suggestion ids is an error, because it means a direct edit."""
    from orchestrator.gdoc_suggest import SuggestError, suggest
    try:
        ident = _gdoc_identity_from_opts(repo, agent, account, client)
        edits = json.loads(Path(edits_file).read_text(encoding="utf-8"))
        if not isinstance(edits, list) or not edits:
            raise click.ClickException("--edits must be a non-empty JSON list")
        result = suggest(account=ident.account, client=ident.client, doc_id=doc_id,
                         edits=edits, dry_run=dry_run)
    except (AgentGdocError, SuggestError, json.JSONDecodeError) as e:
        raise click.ClickException(str(e))
    click.echo(json.dumps(result, indent=2))


@gdoc_group.command("check")
@_with_identity_options
@click.argument("doc_id")
@click.option("--font", help="Expected body font (default: agent.json gdoc_style.font).")
@click.option("--body-size", help="Expected body size in pt (default: gdoc_style.body_size).")
@click.option("--expect-blocks", type=int, help="Exact number of email-block tables.")
@click.option("--expect-links", type=int,
              help="Minimum hyperlinks — COUNT from the source, never guess.")
def gdoc_check(repo, agent, account, client, doc_id, font, body_size, expect_blocks,
               expect_links):
    """Visually QA a Google Doc the agent wrote, before its link is shared.

    Reads the HTML export (the rendered view) and fails on an empty body, italic bleed,
    leaked markdown, dropped links or email blocks; warns on off-style fonts and sizes.
    A PASS writes the receipt the fleet Stop hook (agent-core/gdoc_gate.py) looks for.
    `publish` and `email-blocks` already run this — use it after any other kind of edit.
    Exit 0 = pass, 1 = fail, 2 = could not export."""
    from orchestrator import gdoc_review
    try:
        ident = _gdoc_identity_from_opts(repo, agent, account, client)
    except AgentGdocError as e:
        raise click.ClickException(str(e))
    result = gdoc_review.review_doc(slug=ident.slug, account=ident.account,
                                    client=ident.client, doc_id=doc_id, repo=ident.repo,
                                    font=font, body_size=body_size,
                                    expect_blocks=expect_blocks, expect_links=expect_links)
    click.echo(gdoc_review.format_report(doc_id, result))
    sys.exit(2 if result["passed"] is None else (0 if result["passed"] else 1))


# --------------------------------------------------------------------------------------
# CLI  (`canopy gsheet …`)
# --------------------------------------------------------------------------------------

@click.group("gsheet")
def gsheet_group():
    """Author Google Sheets as the agent — the tabular sibling of `canopy gdoc`, same
    filing contract (agent-core/deliverables.md)."""


@gsheet_group.command("publish")
@_with_identity_options
@click.option("--tab", "tabs", multiple=True, required=True,
              help='A worksheet, as "Name=path.tsv" (repeatable). A bare path names the tab '
                   'after the file stem. .csv is comma-delimited; anything else is tab-delimited.')
@click.option("--name", required=True, help="Spreadsheet title.")
@click.option("--parent", help="Destination Drive folder id (bypasses --project/--area resolution).")
@click.option("--project", help="The agent's canopy-web project (P<N> or its name): file into the "
              "Drive folder it links, creating <agent root>/Projects/<name> and linking it "
              "when it has none. A name with no project files into Projects/<name>.")
@click.option("--area", help="Top-level area under the agent root when resolving a destination: "
              "'Projects' (deliverables, default) or 'Process State' (durable trackers).")
@click.option("--task", "task_ref", help="The agent's canopy-web task (T<N>): file into the Drive "
              "folder it links, else find-or-create Projects/<project>/<ext_id title> (inside its "
              "parent task's folder, for a subtask) and record it on the task.")
@click.option("--share", type=click.Choice(["domain", "anyone", "user", "none"]), default=None,
              help="Share posture (default: agent.json `gdrive_share_default`, else domain).")
@click.option("--share-email", help="Recipient for --share user.")
@click.option("--dry-run", is_flag=True, help="Print the commands without touching Drive.")
def gsheet_publish(repo, agent, account, client, tabs, name, parent, project, area, task_ref,
                   share, share_email, dry_run):
    """Publish TSV/CSV as a Google Sheet authored as the agent, filed + shared + verified.

    The tabular counterpart of `canopy gdoc publish`, and it exists for the same reason:
    without it a skill that needs a spreadsheet has no compliant path and falls back to raw
    `gog sheets create`, which lands the file in the agent's My Drive root — invisible to
    the team and a dead link to @dimagi.com recipients.
    """
    try:
        ident = _gdoc_identity_from_opts(repo, agent, account, client)
        trace: list = []
        if not parent:
            if task_ref:
                parent = _task_destination(ident, task_ref, project, area, trace, dry_run)
            elif project or area:
                parent = _destination(ident, area, project, trace, dry_run)
            else:
                raise AgentGdocError(
                    "no destination: pass --project \"<Project>\" (or --area / --parent). "
                    "Unlike a Doc there is no sensible root fallback for a tracker — see "
                    "agent-core/deliverables.md rule 1.")
        share = share or ident.share_default
        result = publish_sheet(ident, name=name, parent=parent,
                               tabs=[parse_tab_spec(t) for t in tabs],
                               share=share, share_email=share_email, dry_run=dry_run)
        _report_reuse(ident, trace, parent, dry_run=dry_run)
    except AgentGdocError as e:
        raise click.ClickException(str(e))
    click.echo(json.dumps(result, indent=2))
    if dry_run:
        return
    if not result.get("verified", True):
        sys.stderr.write("WARNING: could not verify the share landed — open the url and "
                         "check access before handing out the link.\n")
        sys.exit(1)
