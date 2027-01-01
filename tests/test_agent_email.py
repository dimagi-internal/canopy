"""Tests for the shared agent email engine (canopy email — shared-gog-gdrive.md §3)."""
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator import review_receipt as _rr
from orchestrator.agent_email import (
    AgentEmailError,
    gog_data_dir,
    EmailIdentity,
    archive,
    build_send_command,
    collect_thread_attachments,
    forward,
    forward_body,
    forward_subject,
    derive_reply_all,
    fetch_attachment,
    mark_read,
    normalize,
    parse_send_result,
    preflight,
    read_thread,
    unseen_quoted,
    resolve_email_identity,
    send,
    ses_send,
    to_html,
    undeliverable_recipients,
)


# --------------------------------------------------------------------------------------
# identity resolution
# --------------------------------------------------------------------------------------

def _agent_repo(tmp_path, *, email="hal@dimagi-ai.com", gog_client=None, slug="hal"):
    repo = tmp_path / slug
    (repo / ".claude-plugin").mkdir(parents=True)
    (repo / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": slug}))
    agent = {"name": slug.title(), "email": email}
    if gog_client is not None:
        agent["gog_client"] = gog_client
    (repo / "config").mkdir()
    (repo / "config" / "agent.json").write_text(json.dumps(agent))
    return repo


def test_resolve_identity_from_agent_json(tmp_path):
    repo = _agent_repo(tmp_path, gog_client="hal-oauth")
    ident = resolve_email_identity(repo)
    assert ident.slug == "hal"
    assert ident.account == "hal@dimagi-ai.com"
    assert ident.client == "hal-oauth"


def test_resolve_identity_client_defaults_to_the_fleet_client(tmp_path):
    """Not the slug: a client named after the agent exists for nobody."""
    ident = resolve_email_identity(_agent_repo(tmp_path))
    assert ident.client == "canopy"


def test_resolve_identity_requires_mailbox(tmp_path):
    repo = _agent_repo(tmp_path, email="")
    with pytest.raises(AgentEmailError, match="config/agent.json"):
        resolve_email_identity(repo)


def test_resolve_identity_requires_agent_repo(tmp_path):
    with pytest.raises(AgentEmailError):
        resolve_email_identity(tmp_path)  # no .claude-plugin/plugin.json


# --------------------------------------------------------------------------------------
# body shaping (the echo-proven wrapper behavior)
# --------------------------------------------------------------------------------------

def test_normalize_collapses_hard_wrapped_paragraphs():
    # Realistic hard wrap: lines run to the wrap column and resume mid-sentence.
    text = (
        "The consortium call is for the Grand Challenges family planning RFP, which\n"
        "closes on the twenty-fifth and disqualifies anything lacking an existing\n"
        "user base.\n\nsecond para\n"
    )
    assert normalize(text) == (
        "The consortium call is for the Grand Challenges family planning RFP, which "
        "closes on the twenty-fifth and disqualifies anything lacking an existing "
        "user base.\n\nsecond para\n"
    )


def test_normalize_keeps_deliberate_line_breaks():
    # The regression this fixes: a timeline block is structure, not hard-wrapped prose.
    # Joining these into one line is what flattened every briefing for weeks.
    text = (
        "BETH\n"
        "07:00 MT / 09:00 ET  USG G2G MOU listening session\n"
        "08:00 MT / 10:00 ET  Gates Foundation + HKI Senegal\n"
    )
    assert normalize(text) == text.strip() + "\n"


def test_normalize_keeps_short_lines_apart():
    # Neither line reaches the wrap column, so neither break was accidental.
    assert normalize("Regards,\nEva\n") == "Regards,\nEva\n"


def test_normalize_keeps_capitalized_continuation_apart():
    # Long enough to be a wrap point, but the next line opens a new sentence.
    text = (
        "This is a sufficiently long line of prose to reach the wrap column here.\n"
        "Another sentence begins on its own line and must stay there.\n"
    )
    assert normalize(text) == text


def test_normalize_rejoins_wrapped_bullet():
    text = (
        "- a bullet long enough to reach the wrap column before it runs out of room\n"
        "  and continues here\n"
    )
    assert normalize(text) == (
        "- a bullet long enough to reach the wrap column before it runs out of room "
        "and continues here\n"
    )


def test_normalize_keeps_bullets_as_lines():
    text = "intro\n\n- alpha\n- beta\n1. gamma\n"
    assert normalize(text) == "intro\n\n- alpha\n- beta\n1. gamma\n"


def test_to_html_preserves_deliberate_breaks_as_br():
    out = to_html("BETH\n09:00 ET  Gates FP discussion\n")
    assert "<p>BETH<br>09:00 ET  Gates FP discussion</p>" in out


def test_to_html_paragraphs_and_bullets():
    out = to_html("hello there\n\n- one\n- two\n")
    assert "<p>hello there</p>" in out
    assert "<ul><li>one</li><li>two</li></ul>" in out


def test_to_html_numbered_list_becomes_ol_keeping_numbers():
    # `1. `/`2. ` must render as <ol> (auto-numbered), not a number-stripped <ul>.
    out = to_html("1. alpha\n2. beta\n")
    assert "<ol><li>alpha</li><li>beta</li></ol>" in out
    assert "<ul>" not in out


def test_to_html_coalesces_list_run_across_blank_lines():
    # Blank-separated bullets must be ONE <ul>, not several single-item lists.
    out = to_html("- one\n\n- two\n\n- three\n")
    assert "<ul><li>one</li><li>two</li><li>three</li></ul>" in out
    assert out.count("<ul>") == 1


def test_to_html_ace836_repro_ol_then_ul():
    # The exact repro: an ordered list then a bullet list.
    out = to_html("1. alpha\n2. beta\n\n- one\n- two\n")
    assert "<ol><li>alpha</li><li>beta</li></ol>" in out
    assert "<ul><li>one</li><li>two</li></ul>" in out
    assert out.count("<ol>") == 1 and out.count("<ul>") == 1


def test_to_html_numbered_headings_keep_their_numbers():
    """Numbered section HEADINGS must not all render as "1.".

    A numbered line whose body is prose closes its list after one item, so each later
    heading opens a fresh <ol> — and a bare <ol> restarts at 1. The reported symptom was a
    five-section agent reply arriving numbered 1, 1, 1, 1, 1.
    """
    out = to_html(
        "1. First heading\n\nProse under the first.\n\n"
        "2. Second heading\n\nProse under the second.\n\n"
        "3. Third heading\n\nProse under the third.\n"
    )
    assert '<ol><li>First heading</li></ol>' in out
    assert '<ol start="2"><li>Second heading</li></ol>' in out
    assert '<ol start="3"><li>Third heading</li></ol>' in out
    # The prose bodies are what break the run — they must stay paragraphs.
    assert "<p>Prose under the second.</p>" in out


def test_to_html_ordered_list_not_starting_at_one_keeps_its_numbering():
    # Same root cause, plainer shape: an author-numbered run beginning at 3.
    out = to_html("3. gamma\n4. delta\n")
    assert '<ol start="3"><li>gamma</li><li>delta</li></ol>' in out


def test_to_html_ordered_list_starting_at_one_stays_a_bare_ol():
    # start="1" is redundant — don't emit it, and don't churn existing output.
    out = to_html("1. alpha\n2. beta\n")
    assert "<ol><li>alpha</li><li>beta</li></ol>" in out
    assert "start=" not in out


def test_to_html_bullets_never_get_a_start_attribute():
    out = to_html("- one\n\nprose\n\n- two\n")
    assert "start=" not in out


def test_to_html_linkifies_and_escapes():
    out = to_html("see https://example.com/x?a=1 & <tags>\n")
    assert '<a href="https://example.com/x?a=1">' in out
    assert "&lt;tags&gt;" in out
    assert "&amp;" in out


def test_to_html_uses_client_default_font():
    # No font-family/size/color override — render in the client's default font.
    out = to_html("hello\n")
    assert "font-family" not in out
    assert "<html><body>" in out


def test_to_html_markdown_link_gets_clean_anchor_text():
    out = to_html("shipped [PR #867](https://github.com/dimagi-internal/connect-labs/pull/867)\n")
    # anchor text is the label, not the raw URL
    assert '<a href="https://github.com/dimagi-internal/connect-labs/pull/867">PR #867</a>' in out
    # the raw URL must NOT appear as visible text outside the href
    assert ">https://github.com/dimagi-internal/connect-labs/pull/867<" not in out


def test_to_html_markdown_and_bare_url_coexist():
    out = to_html("see [the deck](https://example.com/w/abc) or https://example.com/raw\n")
    assert '<a href="https://example.com/w/abc">the deck</a>' in out
    # the bare URL is still auto-linked (shown as itself)
    assert '<a href="https://example.com/raw">https://example.com/raw</a>' in out


def test_to_html_markdown_link_inside_bullet():
    out = to_html("- [issue #865](https://example.com/i/865)\n")
    assert "<ul>" in out
    assert '<a href="https://example.com/i/865">issue #865</a>' in out


def test_to_html_bare_url_sheds_trailing_sentence_punctuation():
    # A trailing "…/edit." linkified whole would send two broken gdoc
    # links (Google 404s the id + trailing dot). Punctuation stays in the prose.
    out = to_html("guide is at https://docs.google.com/document/d/abc123/edit. Next point.\n")
    assert '<a href="https://docs.google.com/document/d/abc123/edit">' in out
    assert '</a>. Next point.' in out


def test_to_html_bare_url_sheds_trailing_comma_and_question_mark():
    out = to_html("see https://example.com/a, or https://example.com/b?\n")
    assert '<a href="https://example.com/a">https://example.com/a</a>,' in out
    assert '<a href="https://example.com/b">https://example.com/b</a>?' in out


def test_to_html_renders_inline_bold_and_code():
    # Agents write markdown bodies; before this the engine converted only links, so
    # `**bold**` and backticks reached the recipient as literal punctuation.
    out = to_html("the **one** ask: read `compiler.ts:786` first\n")
    assert "<strong>one</strong>" in out
    assert "<code>compiler.ts:786</code>" in out
    assert "**" not in out and "`" not in out


def test_to_html_inline_markdown_applies_in_bullets_and_link_text():
    out = to_html("- **#375** is the [real `parity` ask](https://example.com/i/375)\n")
    assert "<li><strong>#375</strong> is the " in out
    assert '<a href="https://example.com/i/375">real <code>parity</code> ask</a>' in out


def test_to_html_inline_markdown_never_rewrites_a_url():
    # An href must survive verbatim — a stray asterisk pair in a query string would
    # otherwise become a tag and break the link.
    out = to_html("see https://example.com/s?q=**a**b\n")
    assert '<a href="https://example.com/s?q=**a**b">' in out
    assert "<strong>" not in out


def test_to_html_code_span_wins_over_bold_inside_it():
    out = to_html("write `**literal**` when you mean it\n")
    assert "<code>**literal**</code>" in out
    assert "<strong>" not in out


def test_to_html_never_autolinks_a_url_inside_a_code_span():
    # A code span is a thing you COPY AND RUN. Linkifying a URL inside one emits
    # a nested anchor mid-command, which is exactly wrong for it.
    out = to_html('run `curl -X POST https://example.com/api/workspaces/ -H auth`\n')
    assert "<code>curl -X POST https://example.com/api/workspaces/ -H auth</code>" in out
    assert "<a href" not in out


def test_to_html_still_autolinks_around_a_code_span():
    # Skipping code regions must not cost linkification of the prose either side.
    out = to_html("see https://example.com/a then run `git push` then https://example.com/b\n")
    assert '<a href="https://example.com/a">https://example.com/a</a>' in out
    assert '<a href="https://example.com/b">https://example.com/b</a>' in out
    assert "<code>git push</code>" in out


def test_to_html_autolinks_between_two_code_spans_carrying_urls():
    # The regression shape: several commands in one message, each with a URL.
    out = to_html(
        "`curl https://example.com/one` and `curl https://example.com/two`, "
        "docs at https://example.com/docs\n"
    )
    assert "<code>curl https://example.com/one</code>" in out
    assert "<code>curl https://example.com/two</code>" in out
    assert out.count("<a href") == 1
    assert '<a href="https://example.com/docs">' in out


def test_to_html_leaves_unpaired_markers_alone():
    # A lone asterisk or backtick in prose must not swallow the rest of the paragraph.
    out = to_html("2 * 3 is 6 and a lone ` stays put\n")
    assert "2 * 3 is 6 and a lone ` stays put" in out
    assert "<strong>" not in out and "<code>" not in out


def test_to_html_bare_url_keeps_interior_punctuation():
    # Only TRAILING punctuation is shed — query strings and dotted paths survive.
    out = to_html("https://example.com/x?a=1&b=2\n")
    assert '<a href="https://example.com/x?a=1&amp;b=2">' in out


# --------------------------------------------------------------------------------------
# send
# --------------------------------------------------------------------------------------

IDENT = EmailIdentity(slug="hal", account="hal@dimagi-ai.com", client="hal")


def test_build_send_command_full():
    cmd = build_send_command(
        IDENT, to="a@x.com", subject="Re: hi", plain_path="/tmp/p.txt",
        html_body="<html/>", cc="c@x.com", reply_to_message_id="m123",
    )
    assert cmd[:3] == ["gog", "gmail", "send"]
    assert ("--account", "hal@dimagi-ai.com") == (cmd[3], cmd[4])
    assert ("--client", "hal") == (cmd[5], cmd[6])
    assert "--json" in cmd
    assert cmd[cmd.index("--cc") + 1] == "c@x.com"
    assert cmd[cmd.index("--reply-to-message-id") + 1] == "m123"


def test_parse_send_result_normalizes_key_variants():
    assert parse_send_result('{"id": "m1", "threadId": "t1"}') == {
        "message_id": "m1", "thread_id": "t1", "raw": {"id": "m1", "threadId": "t1"}}
    r = parse_send_result('{"message_id": "m2", "thread_id": "t2"}')
    assert (r["message_id"], r["thread_id"]) == ("m2", "t2")
    r = parse_send_result("not json")
    assert (r["message_id"], r["thread_id"]) == ("", "")


def test_send_dry_run_never_invokes_gog():
    def boom(*a, **k):
        raise AssertionError("runner must not be called on dry-run")
    result = send(IDENT, to="a@x.com", subject="s",
                  body_text="hello\nworld\n", dry_run=True, runner=boom)
    assert result["dry_run"] is True
    assert result["account"] == "hal@dimagi-ai.com"
    # two short lines are deliberate structure, so both the plain and HTML keep the break
    assert result["plain"] == "hello\nworld\n"
    assert "<p>hello<br>world</p>" in result["html"]
    # shape parity with a real send: same routing keys, empty — callers never branch
    assert result["message_id"] == "" and result["thread_id"] == ""
    # cc always present (empty string when unset) — recipients are verified from
    # the dry-run, so hiding cc'd people there defeats the verification.
    assert result["cc"] == ""


def test_send_html_override_replaces_derived_html_but_keeps_plain():
    table = "<html><body><table><tr><th>Goal</th></tr></table></body></html>"
    result = send(IDENT, to="a@x.com", subject="s", body_text="Goal list\n",
                  dry_run=True, html_override=table)
    assert result["html"] == table
    assert result["plain"] == "Goal list\n"


def test_send_html_override_reaches_gog(monkeypatch):
    monkeypatch.setattr(_rr, "require", lambda *a, **k: None)
    seen = {}
    def runner(cmd, **k):
        seen["cmd"] = cmd
        return SimpleNamespace(returncode=0, stdout='{"id": "m", "threadId": "t"}', stderr="")
    send(IDENT, to="a@x.com", subject="s", body_text="x\n",
         html_override="<table></table>", runner=runner)
    assert seen["cmd"][seen["cmd"].index("--body-html") + 1] == "<table></table>"


def test_send_dry_run_shows_cc():
    result = send(IDENT, to="a@x.com", cc="boss@x.com", subject="s",
                  body_text="hi\n", dry_run=True)
    assert result["cc"] == "boss@x.com"


# A reply derived from a Google Docs comment notification goes to
# comments-noreply@docs.google.com; the reply after its bounce goes to mailer-daemon@.
# Both "succeed" and reach nobody, so the engine refuses them.

@pytest.mark.parametrize("addr", [
    "comments-noreply@docs.google.com",
    "noreply@github.com",
    "no-reply@sns.amazonaws.com",
    "Mail Delivery Subsystem <mailer-daemon@googlemail.com>",
    "postmaster@example.org",
    "DoNotReply@bank.example",
    "calendar.do-not-reply@x.com",
])
def test_undeliverable_recipients_catches_noreply_and_bounce_addresses(addr):
    assert len(undeliverable_recipients(addr)) == 1


@pytest.mark.parametrize("addr", [
    "noreen@x.com",              # a person whose name starts like "no…"
    "replyto@x.com",
    "noreply.team@x.com",        # the no-reply word is not the end of the local part
    "Jonathan <jjackson@dimagi.com>",
    "noreply-dept@x.com",
])
def test_undeliverable_recipients_leaves_real_people_alone(addr):
    assert undeliverable_recipients(addr) == []


def test_undeliverable_recipients_reads_to_and_cc_and_dedupes():
    assert undeliverable_recipients(
        "a@x.com, comments-noreply@docs.google.com",
        "comments-noreply@docs.google.com, mailer-daemon@googlemail.com, b@x.com",
    ) == ["comments-noreply@docs.google.com", "mailer-daemon@googlemail.com"]


def test_send_refuses_noreply_recipient_on_dry_run_too():
    # dry-run is where recipients are verified, so the refusal must show up there.
    with pytest.raises(AgentEmailError, match="comments-noreply@docs.google.com"):
        send(IDENT, to="comments-noreply@docs.google.com", subject="Re: comment",
             body_text="hi\n", dry_run=True)


def test_send_refuses_bounce_address_in_cc_without_invoking_gog():
    def boom(*a, **k):
        raise AssertionError("gog must not be called for an undeliverable recipient")
    with pytest.raises(AgentEmailError, match="mailer-daemon@googlemail.com"):
        send(IDENT, to="reviewer@x.com", cc="mailer-daemon@googlemail.com",
             subject="Re: x", body_text="hi\n", runner=boom)


def test_ses_send_refuses_noreply_recipient():
    with pytest.raises(AgentEmailError, match="no-reply@sns.amazonaws.com"):
        ses_send(IDENT, {"workspace": "w"}, to="no-reply@sns.amazonaws.com",
                 subject="s", body_text="hi\n", dry_run=True)


# --------------------------------------------------------------------------------------
# attachments (a forward carries its PDFs, not links to them)
# --------------------------------------------------------------------------------------

def test_build_send_command_repeats_attach_per_file():
    cmd = build_send_command(
        IDENT, to="a@x.com", subject="s", plain_path="/tmp/p.txt", html_body="<html/>",
        attachments=["/tmp/one.pdf", "/tmp/two.pdf"],
    )
    assert [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "--attach"] == [
        "/tmp/one.pdf", "/tmp/two.pdf"]


def test_build_send_command_omits_attach_when_none():
    cmd = build_send_command(
        IDENT, to="a@x.com", subject="s", plain_path="/tmp/p.txt", html_body="<html/>",
    )
    assert "--attach" not in cmd


def test_send_rejects_missing_attachment_before_invoking_gog(tmp_path):
    def boom(*a, **k):
        raise AssertionError("runner must not be called when an attachment is missing")

    with pytest.raises(AgentEmailError, match="nope.pdf"):
        send(IDENT, to="a@x.com", subject="s", body_text="x\n",
             attachments=[str(tmp_path / "nope.pdf")], runner=boom)


def test_send_dry_run_shows_attachments(tmp_path):
    """The dry-run is where an agent verifies what will actually ride along — the same
    reason cc is always present. A forward that lost its PDFs is the failure this guards."""
    f = tmp_path / "invoice.pdf"
    f.write_bytes(b"%PDF-")
    result = send(IDENT, to="a@x.com", subject="s", body_text="hi\n",
                  attachments=[str(f)], dry_run=True)
    assert result["attachments"] == [str(f)]


def test_send_dry_run_attachments_key_present_when_empty():
    result = send(IDENT, to="a@x.com", subject="s", body_text="hi\n", dry_run=True)
    assert result["attachments"] == []


def test_send_passes_attachments_through_to_gog(reviewed, tmp_path):
    f = tmp_path / "receipt.pdf"
    f.write_bytes(b"%PDF-")
    seen = {}

    def fake_runner(cmd, capture_output, text, timeout):
        seen["cmd"] = cmd
        return SimpleNamespace(returncode=0, stdout='{"id": "m1", "threadId": "t1"}', stderr="")

    reviewed("x\n")
    send(IDENT, to="a@x.com", subject="s", body_text="x\n",
         attachments=[str(f)], runner=fake_runner)
    assert seen["cmd"][seen["cmd"].index("--attach") + 1] == str(f)


def _thread_runner(attachments_per_message, downloads, cache_dir, headers=None, sent=None):
    """Fake gog: `gmail read` returns a thread, `gmail attachment` writes a cache file
    named the way gog really names it (`<msg>_<att>_attachment.bin`)."""
    def run(cmd, capture_output, text, timeout):
        if cmd[1:3] == ["gmail", "read"]:
            return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(
                {"thread": {"messages": [
                    {"id": mid, "payload": {
                        "headers": (headers or {}).get(mid, []),
                        "parts": [
                            {"filename": a["filename"],
                             "mimeType": a.get("mime_type", "application/pdf"),
                             "body": {"attachmentId": a["attachment_id"], "size": a["size"]}}
                            for a in atts]}}
                    for mid, atts in attachments_per_message
                ]}}))
        if cmd[1:3] == ["gmail", "attachment"]:
            msg_id, att_id = cmd[3], cmd[4]
            downloads.append(att_id)
            path = cache_dir / f"{msg_id}_{att_id}_attachment.bin"
            path.write_bytes(f"%PDF-{att_id}".encode())
            return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(
                {"path": str(path), "bytes": 10, "cached": False}))
        if cmd[1:3] == ["gmail", "send"] and sent is not None:
            sent.append(cmd)
            return SimpleNamespace(returncode=0, stderr="",
                                   stdout='{"id": "m9", "threadId": "t9"}')
        raise AssertionError(f"unexpected gog call: {cmd[:3]}")
    return run


def test_collect_thread_attachments_downloads_every_file(tmp_path):
    downloads = []
    runner = _thread_runner([
        ("m1", [{"filename": "Invoice.pdf", "attachment_id": "a1", "size": 10}]),
        ("m2", [{"filename": "Receipt.pdf", "attachment_id": "a2", "size": 20}]),
    ], downloads, tmp_path)
    got = collect_thread_attachments(IDENT, "t1", runner=runner)
    assert [a["filename"] for a in got] == ["Invoice.pdf", "Receipt.pdf"]
    assert downloads == ["a1", "a2"]


def test_collect_thread_attachments_stages_under_original_filename(tmp_path):
    """Attaching gog's cache path would send `*_attachment.bin`; the staged copy
    must carry the sender's filename, since that basename is what the recipient sees."""
    runner = _thread_runner([
        ("m1", [{"filename": "Invoice-KIMYKKKJ-0006.pdf", "attachment_id": "a1", "size": 10},
                {"filename": "Receipt-2083-6317-9370.pdf", "attachment_id": "a2", "size": 11}]),
    ], [], tmp_path)
    got = collect_thread_attachments(IDENT, "t1", out_dir=str(tmp_path / "out"), runner=runner)
    names = [os.path.basename(a["saved_to"]) for a in got]
    assert names == ["Invoice-KIMYKKKJ-0006.pdf", "Receipt-2083-6317-9370.pdf"]
    assert Path(got[0]["saved_to"]).read_bytes() == b"%PDF-a1"


def test_collect_thread_attachments_name_collision_and_traversal(tmp_path):
    runner = _thread_runner([
        ("m1", [{"filename": "../../etc/a.pdf", "attachment_id": "a1", "size": 1},
                {"filename": "a.pdf", "attachment_id": "a2", "size": 2}]),
    ], [], tmp_path)
    out = tmp_path / "out"
    got = collect_thread_attachments(IDENT, "t1", out_dir=str(out), runner=runner)
    assert [os.path.basename(a["saved_to"]) for a in got] == ["a.pdf", "a (2).pdf"]
    assert all(Path(a["saved_to"]).parent == out for a in got)


def test_collect_thread_attachments_dedupes_quoted_forwards(tmp_path):
    """The same file quoted forward and back must not ship three times."""
    downloads = []
    runner = _thread_runner([
        ("m1", [{"filename": "Invoice.pdf", "attachment_id": "a1", "size": 10}]),
        ("m2", [{"filename": "Invoice.pdf", "attachment_id": "a9", "size": 10}]),
    ], downloads, tmp_path)
    got = collect_thread_attachments(IDENT, "t1", runner=runner)
    assert [a["filename"] for a in got] == ["Invoice.pdf"]
    assert downloads == ["a1"]


def test_collect_thread_attachments_empty_thread_is_empty_list(tmp_path):
    runner = _thread_runner([("m1", [])], [], tmp_path)
    assert collect_thread_attachments(IDENT, "t1", runner=runner) == []


@pytest.fixture
def reviewed(tmp_path, monkeypatch):
    """Arrange a passing pre-send review for whatever body a test sends.

    send() now requires a review receipt for the exact body (review_receipt.py). These
    tests are about gog invocation / failure / timeout, so they record the receipt as
    part of arranging a valid send — the rail itself is covered in test_review_receipt.py.
    """
    monkeypatch.setenv("CANOPY_REVIEW_RECEIPTS_DIR", str(tmp_path / "receipts"))

    def _review(body_text):
        _rr.record(IDENT.slug, body_text, caught=[], verdict="clean")
    return _review


def test_send_invokes_gog_and_parses_result(reviewed):
    seen = {}

    def fake_runner(cmd, capture_output, text, timeout):
        seen["cmd"] = cmd
        seen["timeout"] = timeout
        seen["plain"] = Path(cmd[cmd.index("--body-file") + 1]).read_text()
        return SimpleNamespace(returncode=0, stdout='{"id": "m9", "threadId": "t9"}', stderr="")

    # genuinely hard-wrapped, so the body written to gog is the REJOINED normalization
    body = ("a paragraph long enough that it actually reaches the wrap column\n"
            "and wrapped onto this line\n")
    reviewed(body)
    result = send(IDENT, to="a@x.com", subject="s", body_text=body,
                  runner=fake_runner)
    assert result == {"message_id": "m9", "thread_id": "t9",
                      "raw": {"id": "m9", "threadId": "t9"}}
    assert seen["plain"] == ("a paragraph long enough that it actually reaches the wrap "
                             "column and wrapped onto this line\n")
    # the temp plain-text file is cleaned up after the send
    assert not os.path.exists(seen["cmd"][seen["cmd"].index("--body-file") + 1])


def test_send_failure_raises_with_stderr(reviewed):
    def fake_runner(cmd, capture_output, text, timeout):
        return SimpleNamespace(returncode=1, stdout="", stderr="invalid_grant: bad token")

    reviewed("x\n")
    with pytest.raises(AgentEmailError, match="invalid_grant"):
        send(IDENT, to="a@x.com", subject="s", body_text="x\n", runner=fake_runner)


def test_send_timeout_raises_instead_of_hanging_the_turn(reviewed):
    def hung_runner(cmd, capture_output, text, timeout):
        raise subprocess.TimeoutExpired(cmd, timeout)

    reviewed("x\n")
    with pytest.raises(AgentEmailError, match="timed out"):
        send(IDENT, to="a@x.com", subject="s", body_text="x\n", runner=hung_runner)


# --------------------------------------------------------------------------------------
# reply-all derivation (§1b rule 3 — raw reads hide Cc and drop cc'd people)
# --------------------------------------------------------------------------------------

def _thread_json(message_id="m1", frm="Dr. C <c@partner.org>",
                 to="ace@dimagi-ai.com, hal@dimagi-ai.com",
                 cc="ops@partner.org"):
    return json.dumps({"thread": {"messages": [{
        "id": message_id,
        "payload": {"headers": [
            {"name": "From", "value": frm},
            {"name": "To", "value": to},
            {"name": "Cc", "value": cc},
        ]},
    }]}})


def _reply_runner(stdout, returncode=0):
    def runner(cmd, capture_output, text, timeout):
        assert cmd[:3] == ["gog", "gmail", "read"] and "--json" in cmd
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")
    return runner


def test_derive_reply_all_sender_to_and_others_cc_excluding_self():
    to, cc, msg_id = derive_reply_all(IDENT, message_id="m1",
                                      runner=_reply_runner(_thread_json()))
    assert to == "c@partner.org"
    # hal (self) and the sender are excluded; the other To recipient + Cc survive
    assert cc == "ace@dimagi-ai.com, ops@partner.org"
    assert msg_id == "m1"


def test_derive_reply_all_missing_from_header_raises():
    bad = _thread_json(frm="")
    with pytest.raises(AgentEmailError, match="no From header"):
        derive_reply_all(IDENT, message_id="m1", runner=_reply_runner(bad))


def test_derive_reply_all_read_failure_raises():
    with pytest.raises(AgentEmailError, match="could not read"):
        derive_reply_all(IDENT, message_id="m1", runner=_reply_runner("", returncode=1))


def test_derive_reply_all_requires_exactly_one_id():
    with pytest.raises(AgentEmailError, match="exactly one"):
        derive_reply_all(IDENT, runner=_reply_runner(_thread_json()))
    with pytest.raises(AgentEmailError, match="exactly one"):
        derive_reply_all(IDENT, thread_id="t1", message_id="m1",
                         runner=_reply_runner(_thread_json()))


def _multi_message_thread():
    """A thread where the LATEST message is the agent's own send — reply-all must
    target the latest NON-self message (echo's live lesson), not the agent's."""
    def msg(mid, frm, to, cc=""):
        return {"id": mid, "payload": {"headers": [
            {"name": "From", "value": frm},
            {"name": "To", "value": to},
            {"name": "Cc", "value": cc},
        ]}}
    return json.dumps({"thread": {"messages": [
        msg("m1", "Dr. C <c@partner.org>", "hal@dimagi-ai.com", "ops@partner.org"),
        msg("m2", "Colleague <k@partner.org>", "hal@dimagi-ai.com, c@partner.org"),
        msg("m3", "Hal <hal@dimagi-ai.com>", "k@partner.org"),
    ]}})


def test_derive_reply_all_thread_mode_targets_latest_non_self_message():
    to, cc, msg_id = derive_reply_all(IDENT, thread_id="t1",
                                      runner=_reply_runner(_multi_message_thread()))
    assert to == "k@partner.org"          # sender of the latest NON-hal message (m2)
    # m2's other recipient first, then the rest of the WHOLE thread: ops@ was cc'd on m1
    # and must not be silently dropped.
    assert cc == "c@partner.org, ops@partner.org"
    assert msg_id == "m2"                 # threading targets m2, NOT the thread id


def test_derive_reply_all_keeps_the_threads_opener_and_cc_after_a_subset_reply():
    """A person writes to hal cc'ing five people; a second replies to hal + one cc only;
    hal's own reply follows. Reply-all must not derive To=second person, Cc=that one cc,
    dropping the person who ASKED and four of his five cc's."""
    def msg(mid, frm, to, cc=""):
        return {"id": mid, "payload": {"headers": [
            {"name": "From", "value": frm}, {"name": "To", "value": to},
            {"name": "Cc", "value": cc}]}}
    thread = json.dumps({"thread": {"messages": [
        msg("m1", "Jonathan <jj@dimagi.com>", "Hal <hal@dimagi-ai.com>",
            "Amie <a@dimagi.com>, Gillian <g@dimagi.com>, Sarvesh <s@dimagi.com>, "
            "Shayoni <sm@dimagi.com>, Andrea <ak@dimagi.com>"),
        msg("m2", "Gillian <g@dimagi.com>", "hal@dimagi-ai.com", "Amie <a@dimagi.com>"),
        msg("m3", "hal@dimagi-ai.com", "g@dimagi.com", "a@dimagi.com"),
    ]}})
    to, cc, msg_id = derive_reply_all(IDENT, thread_id="t1", runner=_reply_runner(thread))
    assert to == "g@dimagi.com" and msg_id == "m2"
    assert set(cc.split(", ")) == {"a@dimagi.com", "jj@dimagi.com", "s@dimagi.com",
                                   "sm@dimagi.com", "ak@dimagi.com"}
    assert "hal@dimagi-ai.com" not in cc and "g@dimagi.com" not in cc


# --------------------------------------------------------------------------------------
# mark-read (via gog thread modify — NEVER the macOS Keychain)
# --------------------------------------------------------------------------------------

def test_mark_read_shells_gog_thread_modify_per_thread():
    calls = []

    def fake_runner(cmd, capture_output, text, timeout):
        calls.append(cmd)
        if cmd[4] == "bad2":
            return SimpleNamespace(returncode=1, stdout="", stderr="not found")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    results = mark_read(IDENT, ["t1", "bad2"], runner=fake_runner)
    assert results[0] == {"thread_id": "t1", "ok": True, "error": ""}
    assert results[1]["ok"] is False and "not found" in results[1]["error"]
    assert calls[0] == ["gog", "gmail", "thread", "modify", "t1", "--remove", "UNREAD",
                        "--account", "hal@dimagi-ai.com", "--client", "hal"]


def test_mark_read_never_touches_the_keychain():
    """The hang class: `security find-generic-password` blocks forever on a GUI
    prompt in non-interactive shells. The runner must only ever see gog commands."""
    def fake_runner(cmd, capture_output, text, timeout):
        assert cmd[0] == "gog", f"non-gog subprocess in mark_read: {cmd}"
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    mark_read(IDENT, ["t1", "t2"], runner=fake_runner)


def test_mark_read_timeout_is_per_thread_and_keeps_going():
    def flaky_runner(cmd, capture_output, text, timeout):
        if cmd[4] == "slow":
            raise subprocess.TimeoutExpired(cmd, timeout)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    results = mark_read(IDENT, ["slow", "t2"], runner=flaky_runner)
    assert results[0]["ok"] is False and "timed out" in results[0]["error"]
    assert results[1]["ok"] is True


# --------------------------------------------------------------------------------------
# archive (own-mailbox turn housekeeping — INBOX *and* UNREAD)
# --------------------------------------------------------------------------------------

def test_archive_removes_inbox_and_unread_in_one_call():
    """A thread archived but left UNREAD still reads as unread mail and re-surfaces on
    the next poll — which is the whole thing archiving is meant to stop."""
    calls = []

    def fake_runner(cmd, capture_output, text, timeout):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    results = archive(IDENT, ["t1"], runner=fake_runner)
    assert results[0] == {"thread_id": "t1", "ok": True, "error": ""}
    assert calls[0] == ["gog", "gmail", "thread", "modify", "t1", "--remove", "INBOX,UNREAD",
                        "--account", "hal@dimagi-ai.com", "--client", "hal"]


def test_archive_only_ever_touches_the_agents_own_mailbox():
    """The rail: --account is the agent's own box, never a sibling's."""
    def fake_runner(cmd, capture_output, text, timeout):
        assert cmd[0] == "gog", f"non-gog subprocess in archive: {cmd}"
        assert cmd[cmd.index("--account") + 1] == IDENT.account
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    archive(IDENT, ["t1", "t2"], runner=fake_runner)


def test_archive_failure_is_per_thread_and_keeps_going():
    def flaky_runner(cmd, capture_output, text, timeout):
        if cmd[4] == "slow":
            raise subprocess.TimeoutExpired(cmd, timeout)
        if cmd[4] == "bad":
            return SimpleNamespace(returncode=1, stdout="", stderr="not found")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    results = archive(IDENT, ["slow", "bad", "t3"], runner=flaky_runner)
    assert results[0]["ok"] is False and "timed out" in results[0]["error"]
    assert results[1]["ok"] is False and "not found" in results[1]["error"]
    assert results[2]["ok"] is True


# --------------------------------------------------------------------------------------
# preflight
# --------------------------------------------------------------------------------------

def _gog_home(tmp_path, *, creds=True, mapped=True):
    home = tmp_path / "gogcli"
    home.mkdir()
    if creds:
        data = gog_data_dir(str(home))   # where gog reads the client file on this OS
        os.makedirs(data, exist_ok=True)
        with open(os.path.join(data, "credentials-hal.json"), "w") as fh:
            fh.write('{"client_id": "x", "client_secret": "y"}')
    if mapped:
        (home / "config.json").write_text(
            json.dumps({"account_clients": {"hal@dimagi-ai.com": "hal"}}))
    return str(home)


def test_preflight_missing_creds_gives_exact_login_remediation(tmp_path):
    ok, lines = preflight(IDENT, gog_dir=_gog_home(tmp_path, creds=False))
    assert not ok
    joined = "\n".join(lines)
    assert "credentials-hal.json" in joined
    assert "canopy agent bootstrap --slug hal" in joined


def test_a_missing_client_file_is_never_reported_as_a_bad_token(tmp_path):
    # gog's own "OAuth client credentials missing" must not read as
    # "token bad" and send a session to reconnect a mailbox that was Connected.
    def runner(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 1, "", "OAuth client credentials missing "
                                           "(OAuth client ID JSON).")
    ok, lines = preflight(IDENT, gog_dir=_gog_home(tmp_path), runner=runner)
    joined = "\n".join(lines)
    assert not ok and "OAuth client file missing" in joined and "token bad" not in joined


# A licensee's ace turn that aborts on a missing gog client file must not be told
# `canopy agent bootstrap` — an admin's command.

@pytest.mark.parametrize("mode,want,never", [
    ("license", "canopy agent google-login --slug hal", "canopy agent bootstrap"),
    ("admin", "canopy agent bootstrap --slug hal", "Refresh"),
    ("runner", "Refresh the runner", "google-login"),
    ("unknown", "canopy agent bootstrap --slug hal   (a laptop) — or Refresh", "google-login"),
])
def test_the_missing_client_fix_follows_how_this_machine_runs_the_agent(
        tmp_path, monkeypatch, mode, want, never):
    from orchestrator import agent_email
    monkeypatch.setattr(agent_email, "machine_mode", lambda slug: mode)
    ok, lines = preflight(IDENT, gog_dir=_gog_home(tmp_path, creds=False))
    joined = "\n".join(lines)
    assert not ok and want in joined and never not in joined
    if mode == "license":
        assert "canopy agent use hal" in joined


def test_gogs_own_client_missing_error_gets_the_licence_fix_too(tmp_path, monkeypatch):
    from orchestrator import agent_email
    monkeypatch.setattr(agent_email, "machine_mode", lambda slug: "license")

    def runner(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 1, "", "OAuth client credentials missing "
                                           "(OAuth client ID JSON) — expected at C:\\x")
    ok, lines = preflight(IDENT, gog_dir=_gog_home(tmp_path), runner=runner)
    joined = "\n".join(lines)
    assert "canopy agent google-login --slug hal" in joined and "bootstrap" not in joined


def test_a_licence_holders_bad_token_never_says_sign_in_as_the_agent(tmp_path, monkeypatch):
    from orchestrator import agent_email
    monkeypatch.setattr(agent_email, "machine_mode", lambda slug: "license")

    def runner(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 1, "", "token expired or revoked")
    ok, lines = preflight(IDENT, gog_dir=_gog_home(tmp_path), runner=runner)
    joined = "\n".join(lines)
    assert not ok and "canopy agent google-login --slug hal" in joined
    assert "gog login" not in joined and "Connect Google" not in joined


@pytest.mark.parametrize("plat,want,never", [
    ("darwin", "brew install gogcli", "windows"),
    ("win32", "gogcli_<version>_windows_amd64.zip", "brew"),
    ("linux", "gogcli_<version>_linux_amd64.tar.gz", "windows"),
])
def test_the_gog_install_line_suits_the_os(plat, want, never):
    from orchestrator.agent_email import gog_install_hint
    hint = gog_install_hint(plat)
    assert want in hint and never not in hint


@pytest.mark.parametrize("config", [None, {"account_clients": {"hal@dimagi-ai.com": "canopy-web"}}])
def test_preflight_ignores_gogs_default_client_map(tmp_path, config):
    # A send names its client, so a map that is absent or names another client is no fault.
    home = _gog_home(tmp_path, mapped=False)
    if config:
        with open(os.path.join(home, "config.json"), "w") as fh:
            json.dump(config, fh)
    seen = []

    def fake_runner(cmd, **kw):
        seen.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    ok, lines = preflight(IDENT, gog_dir=home, runner=fake_runner)
    assert ok, lines
    assert seen[0][seen[0].index("--client") + 1] == "hal"


def test_preflight_live_check_passes(tmp_path):
    def fake_runner(cmd, capture_output, text, timeout):
        assert cmd[:3] == ["gog", "gmail", "search"]
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    ok, lines = preflight(IDENT, gog_dir=_gog_home(tmp_path), runner=fake_runner)
    assert ok
    assert "gog Gmail ready" in lines[0]


def test_preflight_bad_token_names_login_fix(tmp_path):
    def fake_runner(cmd, capture_output, text, timeout):
        return SimpleNamespace(returncode=1, stdout="", stderr="token expired or revoked")

    ok, lines = preflight(IDENT, gog_dir=_gog_home(tmp_path), runner=fake_runner)
    assert not ok
    assert any("gog login hal@dimagi-ai.com --client hal" in ln for ln in lines)


def test_preflight_api_not_enabled_self_heal(tmp_path):
    stderr = ("Error: Gmail API has not been used in project 123 before or it is disabled. "
              "Enable it by visiting https://console.developers.google.com/apis/api/gmail/overview?project=123 "
              "then retry.")

    def fake_runner(cmd, capture_output, text, timeout):
        return SimpleNamespace(returncode=1, stdout="", stderr=stderr)

    ok, lines = preflight(IDENT, gog_dir=_gog_home(tmp_path), runner=fake_runner)
    assert not ok
    joined = "\n".join(lines)
    assert "NOT a token problem" in joined
    assert "https://console.developers.google.com" in joined


# --- engine staleness guard (regression guard: the Arial-email case) ---------

from orchestrator.agent_email import _version_tuple, engine_staleness_error


def _write_clone(tmp_path, version):
    clone = tmp_path / "marketplace-canopy"
    clone.mkdir()
    (clone / "pyproject.toml").write_text(
        f'[project]\nname = "canopy"\nversion = "{version}"\n'
    )
    return clone


def _running_version():
    from importlib.metadata import version

    return version("canopy")


def test_version_tuple_handles_plain_and_suffixed_parts():
    assert _version_tuple("0.2.270") == (0, 2, 270)
    assert _version_tuple("1.0.0rc1") == (1, 0, 0)
    assert _version_tuple("0.2.270") < _version_tuple("0.2.271")


def test_staleness_fires_when_clone_is_ahead(tmp_path, monkeypatch):
    monkeypatch.delenv("CANOPY_EMAIL_SKIP_ENGINE_CHECK", raising=False)
    clone = _write_clone(tmp_path, "999.0.0")
    err = engine_staleness_error(clone_dir=clone)
    assert err is not None
    assert "999.0.0" in err
    assert _running_version() in err
    assert "uv tool install --reinstall" in err


def test_staleness_quiet_when_running_matches_clone(tmp_path, monkeypatch):
    monkeypatch.delenv("CANOPY_EMAIL_SKIP_ENGINE_CHECK", raising=False)
    clone = _write_clone(tmp_path, _running_version())
    assert engine_staleness_error(clone_dir=clone) is None


def test_staleness_quiet_when_running_is_ahead_of_clone(tmp_path, monkeypatch):
    monkeypatch.delenv("CANOPY_EMAIL_SKIP_ENGINE_CHECK", raising=False)
    clone = _write_clone(tmp_path, "0.0.1")
    assert engine_staleness_error(clone_dir=clone) is None


def test_staleness_quiet_when_clone_missing(tmp_path, monkeypatch):
    monkeypatch.delenv("CANOPY_EMAIL_SKIP_ENGINE_CHECK", raising=False)
    assert engine_staleness_error(clone_dir=tmp_path / "nope") is None


def test_staleness_env_bypass(tmp_path, monkeypatch):
    clone = _write_clone(tmp_path, "999.0.0")
    monkeypatch.setenv("CANOPY_EMAIL_SKIP_ENGINE_CHECK", "1")
    assert engine_staleness_error(clone_dir=clone) is None


# --------------------------------------------------------------------------------------
# narrow-reply guard (dropped_participants: a reply on a 4-person
# thread must not go to one person only, or the item's owner never sees the answer)
# --------------------------------------------------------------------------------------

from orchestrator.agent_email import dropped_participants


def _guard_runner(thread_json, get_ok=True):
    """Answers `gog gmail get <msg> --json` with a threadId, then
    `gog gmail read <thread> --json` with the thread fixture."""
    def runner(cmd, capture_output, text, timeout):
        if cmd[:3] == ["gog", "gmail", "get"]:
            if not get_ok:
                return SimpleNamespace(returncode=1, stdout="", stderr="404")
            return SimpleNamespace(returncode=0, stdout=json.dumps(
                {"message": {"threadId": "T1"}}), stderr="")
        assert cmd[:3] == ["gog", "gmail", "read"]
        return SimpleNamespace(returncode=0, stdout=thread_json, stderr="")
    return runner


def test_narrow_reply_lists_dropped_thread_participants():
    # thread audience: c@partner.org (sender) + ops@partner.org + ace (self excluded)
    dropped = dropped_participants(
        IDENT, message_id="m1", to="c@partner.org", cc=None,
        runner=_guard_runner(_thread_json()))
    assert dropped == ["ace@dimagi-ai.com", "ops@partner.org"]


def test_narrow_reply_quiet_when_everyone_is_covered():
    dropped = dropped_participants(
        IDENT, message_id="m1",
        to="c@partner.org", cc="ops@partner.org, ace@dimagi-ai.com",
        runner=_guard_runner(_thread_json()))
    assert dropped == []


def test_narrow_reply_guard_is_best_effort_on_read_failure():
    dropped = dropped_participants(
        IDENT, message_id="m1", to="c@partner.org", cc=None,
        runner=_guard_runner(_thread_json(), get_ok=False))
    assert dropped == []


def test_narrow_reply_accepts_thread_id_directly():
    dropped = dropped_participants(
        IDENT, thread_id="T1", to="c@partner.org", cc="ops@partner.org",
        runner=_guard_runner(_thread_json()))
    assert dropped == ["ace@dimagi-ai.com"]


def test_login_services_includes_appscript():
    """Apps Script must be in the standard login set — some agents drive Drive via it."""
    from orchestrator.agent_email import LOGIN_SERVICES
    assert "appscript" in {s.strip() for s in LOGIN_SERVICES.split(",")}


def test_granted_services_parses_matching_account():
    import json
    from types import SimpleNamespace
    from orchestrator.agent_email import EmailIdentity, granted_services
    payload = json.dumps({"accounts": [
        {"email": "hal@dimagi-ai.com", "client": "hal", "services": ["gmail", "appscript"]},
        {"email": "echo@dimagi-ai.com", "client": "echo", "services": ["gmail"]}]})
    ident = EmailIdentity(slug="hal", account="hal@dimagi-ai.com", client="hal")
    got = granted_services(ident, runner=lambda *a, **k: SimpleNamespace(
        returncode=0, stdout=payload, stderr=""))
    assert got == {"gmail", "appscript"}


def test_granted_services_none_when_account_absent_or_gog_fails():
    from types import SimpleNamespace
    from orchestrator.agent_email import EmailIdentity, granted_services
    ident = EmailIdentity(slug="nope", account="nope@dimagi-ai.com", client="nope")
    # gog returns other accounts but not this one -> None
    assert granted_services(ident, runner=lambda *a, **k: SimpleNamespace(
        returncode=0, stdout='{"accounts": []}', stderr="")) is None
    # gog fails -> None
    assert granted_services(ident, runner=lambda *a, **k: SimpleNamespace(
        returncode=1, stdout="", stderr="boom")) is None


# --- inbound read + attachment (canopy email read / fetch-attachment) --------------

_ACE = EmailIdentity(slug="ace", account="ace@dimagi-ai.com", client="ace")


def _runner_ok(stdout):
    return lambda *a, **k: SimpleNamespace(returncode=0, stdout=stdout, stderr="")


def _inbound_thread_json(parts):
    return json.dumps({"thread": {"messages": [{
        "id": "msg-123", "snippet": "hi",
        "payload": {"headers": [
            {"name": "From", "value": "Enock <e@spark.org>"},
            {"name": "To", "value": "ace@dimagi-ai.com"},
            {"name": "Cc", "value": "sam@dimagi-associate.com"},
            {"name": "Subject", "value": "FCAP"},
            {"name": "Date", "value": "Fri, 24 Jul 2026 02:47:00 -0000"},
        ], "parts": parts},
    }]}})


def test_read_thread_normalizes_headers_and_finds_attachment():
    parts = [
        {"mimeType": "text/plain", "body": {"size": 5, "data": "aGk="}},
        {"filename": "fcap.xlsx", "mimeType": "application/xlsx",
         "body": {"attachmentId": "ATT_1", "size": 444892}},
    ]
    res = read_thread(_ACE, "thr-1", runner=_runner_ok(_inbound_thread_json(parts)))
    assert res["thread_id"] == "thr-1"
    m = res["messages"][0]
    assert m["from"] == "Enock <e@spark.org>" and m["cc"] == "sam@dimagi-associate.com"
    assert m["subject"] == "FCAP" and m["message_id"] == "msg-123"
    assert m["attachments"] == [{"attachment_id": "ATT_1", "filename": "fcap.xlsx",
                                 "mime_type": "application/xlsx", "size": 444892}]


def test_read_thread_finds_nested_attachment():
    parts = [{"mimeType": "multipart/mixed", "parts": [
        {"filename": "deep.pdf", "mimeType": "application/pdf",
         "body": {"attachmentId": "ATT_D", "size": 10}},
    ]}]
    res = read_thread(_ACE, "thr-1", runner=_runner_ok(_inbound_thread_json(parts)))
    assert res["messages"][0]["attachments"][0]["attachment_id"] == "ATT_D"


def test_read_thread_no_attachments_when_only_body():
    parts = [{"mimeType": "text/plain", "body": {"size": 5, "data": "aGk="}}]
    res = read_thread(_ACE, "thr-1", runner=_runner_ok(_inbound_thread_json(parts)))
    assert res["messages"][0]["attachments"] == []


def test_read_thread_raises_on_gog_failure():
    bad = lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="404 not found")
    with pytest.raises(AgentEmailError) as e:
        read_thread(_ACE, "bad", runner=bad)
    assert "THREAD id" in str(e.value)


def _msgid_runner(rows, calls):
    """Fake gog: `gmail search` finds `rows`; `gmail read` only knows the thread id `thr-9`."""
    thread = _inbound_thread_json([{"mimeType": "text/plain", "body": {"size": 5, "data": "aGk="}}])

    def run(cmd, **kw):
        calls.append(cmd)
        if cmd[1:3] == ["gmail", "search"]:
            return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps({"threads": rows}))
        if cmd[3] != "thr-9":
            return SimpleNamespace(returncode=1, stdout="", stderr="Invalid id value")
        return SimpleNamespace(returncode=0, stderr="", stdout=thread)
    return run


def test_read_thread_resolves_an_ses_message_id_to_its_gmail_thread():
    """The resend-to-canopy-mailbox retry hands a turn `<...@email.amazonses.com>` as
    trigger.message_id; gog read answered "Invalid id value" (Eva turn 3712)."""
    calls = []
    ref = "<0100019a@email.amazonses.com>"
    res = read_thread(_ACE, ref, runner=_msgid_runner([{"id": "thr-9"}], calls))
    assert res["thread_id"] == "thr-9"
    assert calls[0][1:3] == ["gmail", "search"] and calls[0][-1] == "rfc822msgid:0100019a@email.amazonses.com"


def test_read_thread_with_a_real_thread_id_does_not_search():
    calls = []
    read_thread(_ACE, "thr-9", runner=_msgid_runner([], calls))
    assert [c[2] for c in calls] == ["read"]


def test_read_thread_says_so_when_the_message_id_is_not_in_the_mailbox():
    with pytest.raises(AgentEmailError) as e:
        read_thread(_ACE, "<nope@email.amazonses.com>", runner=_msgid_runner([], []))
    assert "Message-ID" in str(e.value) and "no message" in str(e.value)


def test_fetch_attachment_returns_path_not_data():
    out = _runner_ok('{"bytes": 444892, "cached": false, "path": "/cache/fcap.xlsx"}')
    res = fetch_attachment(_ACE, "msg-123", "ATT_1", runner=out)
    assert res["path"] == "/cache/fcap.xlsx" and res["bytes"] == 444892
    assert res["saved_to"] is None


def test_fetch_attachment_copies_to_out_dir(tmp_path):
    src = tmp_path / "src.xlsx"
    src.write_bytes(b"xlsxdata")
    out = _runner_ok(json.dumps({"bytes": 8, "cached": True, "path": str(src)}))
    dest = tmp_path / "landing"
    res = fetch_attachment(_ACE, "m", "a", out_dir=str(dest), runner=out)
    assert res["saved_to"] == str(dest / "src.xlsx")
    assert (dest / "src.xlsx").read_bytes() == b"xlsxdata"


def test_fetch_attachment_raises_when_no_path():
    out = _runner_ok('{"bytes": 5, "cached": false}')
    with pytest.raises(AgentEmailError) as e:
        fetch_attachment(_ACE, "m", "a", runner=out)
    assert "no path" in str(e.value)


def test_read_thread_decodes_and_trims_body_text():
    # base64url of: "Hello team, please review.\n\n> quoted old line\nOn Mon someone wrote:\nold"
    b64 = ("SGVsbG8gdGVhbSwgcGxlYXNlIHJldmlldy4KCj4gcXVvdGVkIG9sZCBsaW5lCk9u"
           "IE1vbiBzb21lb25lIHdyb3RlOgpvbGQ=")
    parts = [{"mimeType": "text/plain", "body": {"size": 10, "data": b64}}]
    res = read_thread(_ACE, "t", runner=_runner_ok(_inbound_thread_json(parts)))
    assert res["messages"][0]["body_text"] == "Hello team, please review."


_ASK = ("Questions only you can answer:\n\n"
        "   - May Echo close its three tasks for the IDM talk, which is done?\n"
        "   - What are Connect's 'bucket 1 and 2' priorities? No agent can find a\n"
        "   definition.\n\nAda\n")
# As Gmail's plain part delivers it: the attribution line first,
# each answer's FIRST line carrying the same "> " as the quote around it, wrapped lines
# bare. The reader must not return body_text == "" for this.
_INLINE = ("On Fri, Oct 16, 2026 at 8:38 AM <ada@dimagi-ai.com> wrote:\n\n"
           "> Questions only you can answer:\n>\n"
           ">    - May Echo close its three tasks for the IDM talk, which is done?\n>\n"
           "> yes\n\n>\n"
           ">    - What are Connect's 'bucket 1 and 2' priorities? No agent can find a\n"
           ">    definition.\n>\n"
           "> Bucket 1 is Capital EA (Givewell and Coeffiicient given, 100% aligned to\n"
           "EA), bucket 2 is lower-case ea aligned.  bucket 3 is everyone else.\n\n"
           "> Ada\n>\n")


def _two_message_thread(first, second):
    def msg(mid, frm, text):
        return {"id": mid, "snippet": "", "payload": {"headers": [
            {"name": "From", "value": frm}, {"name": "To", "value": "x@y.com"},
            {"name": "Subject", "value": "huddle"}, {"name": "Date", "value": "d"}],
            "parts": [{"mimeType": "text/plain", "body": {"size": 1, "data": _b64(text)}}]}}
    return json.dumps({"thread": {"messages": [
        msg("m1", "ada@dimagi-ai.com", first), msg("m2", "jj@dimagi.com", second)]}})


def test_read_thread_surfaces_inline_replies_when_body_is_empty():
    res = read_thread(_ACE, "t", runner=_runner_ok(_two_message_thread(_ASK, _INLINE)))
    reply = res["messages"][1]
    body = reply["body_text"]
    assert reply["inline_replies"] == body
    assert "yes" in body.splitlines()                      # a "> "-prefixed answer
    assert "> May Echo close its three tasks" in body or "May Echo close" in body
    assert "Bucket 1 is Capital EA" in body and "bucket 3 is everyone else." in body
    assert "Questions only you can answer" not in body.split("yes")[1]  # no stray quote
    assert res["messages"][0]["inline_replies"] == ""


def test_inline_replies_ignores_a_pure_quote():
    from orchestrator.agent_email import inline_replies
    assert inline_replies("On Mon x wrote:\n> " + _ASK.replace("\n", "\n> "), [_ASK]) == ""


def test_top_posted_reply_body_unchanged():
    top = "Sounds good.\n\n" + _INLINE
    res = read_thread(_ACE, "t", runner=_runner_ok(_two_message_thread(_ASK, top)))
    assert res["messages"][1]["body_text"] == "Sounds good."
    assert res["messages"][1]["inline_replies"] == ""


def test_read_thread_computes_reply_all():
    parts = [{"mimeType": "text/plain", "body": {"size": 2, "data": "aGk="}}]
    res = read_thread(_ACE, "t", runner=_runner_ok(_inbound_thread_json(parts)))
    ra = res["reply_all"]
    # latest (only) sender is e@spark.org; self (ace@) dropped from Cc; sam@ kept
    assert ra["to"] == "e@spark.org"
    assert ra["cc"] == "sam@dimagi-associate.com"
    assert ra["reply_to_message_id"] == "msg-123"


def test_read_thread_survives_a_header_with_no_value():
    """An empty Subject comes back from gog as {"name": "Subject"} with no "value" key.

    read_thread and derive_reply_all must not KeyError on it, or a mail with a blank
    subject could be neither read nor replied to through canopy.
    """
    raw = json.loads(_inbound_thread_json([{"mimeType": "text/plain", "body": {"size": 2, "data": "aGk="}}]))
    for m in (raw.get("thread") or raw)["messages"]:
        m["payload"]["headers"].append({"name": "Subject"})
    res = read_thread(_ACE, "t", runner=_runner_ok(json.dumps(raw)))
    assert res["messages"][0]["subject"] == ""
    assert res["reply_all"]["to"] == "e@spark.org"


# --------------------------------------------------------------------------------------
# reconcile_client — the OAuth client follows the token, because identity is the MAILBOX
#
# The fleet uses the shared `canopy` client, but the migration onto it is
# per-MACHINE (re-login each mailbox on each box) while `gog_client` is one repo-global
# value. A laptop can be migrated while the cloud box is not. Whichever value is pinned,
# one box is broken, and which one only surfaces when a turn happens to land on it.
# --------------------------------------------------------------------------------------

def _auth_accounts_runner(accounts, *, returncode=0, token_keys=(), tokens_rc=None):
    """Stub both halves of gog's auth introspection.

    `clients_for_account` reads the token store (`gog auth tokens list`) for the authoritative
    (client, mailbox) pairs and the account listing (`gog auth list`) for scopes, so a stub
    that answers only one of them does not describe a real box. `token_keys` defaults to
    empty, which keeps every pre-existing caller's meaning exactly: nothing extra in the
    token store, so the account listing alone decides.
    """
    payload = json.dumps({"accounts": accounts})
    tokens_payload = json.dumps({"keys": list(token_keys)})

    def run(cmd, capture_output, text, timeout):
        if cmd[:4] == ["gog", "auth", "tokens", "list"]:
            return SimpleNamespace(
                returncode=returncode if tokens_rc is None else tokens_rc,
                stdout=tokens_payload, stderr="")
        assert cmd[:3] == ["gog", "auth", "list"]
        return SimpleNamespace(returncode=returncode, stdout=payload, stderr="")
    return run


def _echo(client="canopy"):
    return EmailIdentity(slug="echo", account="echo@dimagi-ai.com", client=client)


def test_reconcile_client_leaves_a_matching_pin_alone():
    """The fast path must not touch a correctly-configured box."""
    from orchestrator.agent_email import reconcile_client
    runner = _auth_accounts_runner([
        {"email": "echo@dimagi-ai.com", "client": "canopy", "services": ["gmail"]}])
    ident = _echo()
    out = reconcile_client(ident, runner=runner)
    assert out.client == "canopy" and not out.changed and ident.client == "canopy"


def test_reconcile_client_follows_the_only_token_the_mailbox_has():
    """The cloud box: config pins `canopy`, the only echo@ token is under `echo`.

    gog looks credentials up by (mailbox, client) as a PAIR, so the configured pair has no
    token and every read and send dies with `No auth for gmail echo@dimagi-ai.com` — while a
    working token sits right there under another client."""
    from orchestrator.agent_email import reconcile_client
    runner = _auth_accounts_runner([
        {"email": "echo@dimagi-ai.com", "client": "echo", "services": ["gmail", "drive"]}])
    out = reconcile_client(_echo(), runner=runner)
    assert out.client == "echo" and out.changed
    assert out.declared == "canopy"
    assert "echo@dimagi-ai.com" in out.note and "canopy" in out.note


def test_reconcile_client_never_changes_the_mailbox():
    """Identity is the MAILBOX; the client is plumbing. A sibling's token must never be
    borrowed — identity bleed is the fleet's one hard rule."""
    from orchestrator.agent_email import reconcile_client
    runner = _auth_accounts_runner([
        {"email": "eva@dimagi-ai.com", "client": "canopy", "services": ["gmail"]}])
    out = reconcile_client(_echo(), runner=runner)
    assert out.account == "echo@dimagi-ai.com"
    assert out.client == "canopy" and not out.changed   # unchanged: no echo@ token at all


def test_reconcile_client_refuses_to_guess_between_two_candidates():
    """Two clients hold a token for this mailbox — picking one is a coin flip, so keep the
    declared value and hand the caller the candidates to report."""
    from orchestrator.agent_email import reconcile_client
    runner = _auth_accounts_runner([
        {"email": "echo@dimagi-ai.com", "client": "echo", "services": ["gmail"]},
        {"email": "echo@dimagi-ai.com", "client": "legacy", "services": ["gmail"]}])
    out = reconcile_client(_echo(), runner=runner)
    assert not out.changed and out.client == "canopy"
    assert out.ambiguous == ["echo", "legacy"]


def test_reconcile_client_is_a_noop_when_gog_cannot_be_read():
    """No introspection means no evidence; behave exactly as before rather than guessing."""
    from orchestrator.agent_email import reconcile_client
    out = reconcile_client(_echo(), runner=_auth_accounts_runner([], returncode=1))
    assert out.client == "canopy" and not out.changed and out.candidates is None


def test_reconcile_client_mutates_in_place_when_asked():
    """The runtime path wants the identity itself corrected before any gog command is built."""
    from orchestrator.agent_email import reconcile_client
    runner = _auth_accounts_runner([
        {"email": "echo@dimagi-ai.com", "client": "echo", "services": ["gmail"]}])
    ident = _echo()
    reconcile_client(ident, runner=runner, apply=True)
    assert ident.client == "echo" and ident.account == "echo@dimagi-ai.com"


def test_clients_for_account_lists_every_stored_client():
    from orchestrator.agent_email import clients_for_account
    runner = _auth_accounts_runner([
        {"email": "echo@dimagi-ai.com", "client": "echo", "services": ["gmail", "drive"]},
        {"email": "eva@dimagi-ai.com", "client": "canopy", "services": ["gmail"]}])
    got = clients_for_account("echo@dimagi-ai.com", runner=runner)
    assert got == [{"client": "echo", "services": {"drive", "gmail"}}]


def test_clients_for_account_distinguishes_unreadable_from_absent():
    """None means 'could not look'; [] means 'looked, this mailbox has no token'. Collapsing
    the two is what let the doctor skip the check in exactly the broken case."""
    from orchestrator.agent_email import clients_for_account
    assert clients_for_account("echo@dimagi-ai.com",
                               runner=_auth_accounts_runner([], returncode=1)) is None
    assert clients_for_account("echo@dimagi-ai.com",
                               runner=_auth_accounts_runner([])) == []


# --------------------------------------------------------------------------------------
# The client set must come from the TOKEN STORE, not the account listing.
# `gog auth list` collapses to one row per ACCOUNT, so a mailbox holding two credentials
# shows only one. reconcile_client then judged the configured client absent and "self-healed"
# onto the stale one — with the working token sitting right beside it.
# --------------------------------------------------------------------------------------

def test_token_pairs_parses_client_and_mailbox_from_keys():
    from orchestrator.agent_email import token_pairs
    runner = _auth_accounts_runner([], token_keys=[
        "token:canopy:echo@dimagi-ai.com", "token:echo:echo@dimagi-ai.com",
        "token:canopy:hal@dimagi-ai.com"])
    assert token_pairs(runner=runner) == {
        ("canopy", "echo@dimagi-ai.com"), ("echo", "echo@dimagi-ai.com"),
        ("canopy", "hal@dimagi-ai.com")}


def test_token_pairs_ignores_malformed_keys_and_reports_unreadable_as_none():
    from orchestrator.agent_email import token_pairs
    ok = _auth_accounts_runner([], token_keys=["nonsense", "token::x", "token:c:", "x:y:z",
                                               "token:canopy:hal@dimagi-ai.com"])
    assert token_pairs(runner=ok) == {("canopy", "hal@dimagi-ai.com")}
    # An older gog with no `auth tokens list` must read as "cannot look", NOT as "no tokens" —
    # the latter would delete every candidate and strand the caller with no evidence at all.
    assert token_pairs(runner=_auth_accounts_runner([], tokens_rc=1)) is None


def test_clients_for_account_surfaces_a_client_only_the_token_store_knows():
    """The regression guard for the client set. The account listing collapses echo onto `echo`; the token
    store proves `canopy` holds it too. Scopes are unknowable per-pair, so `services` is
    None — UNKNOWN, never an empty grant set."""
    from orchestrator.agent_email import clients_for_account
    runner = _auth_accounts_runner(
        [{"email": "echo@dimagi-ai.com", "client": "echo", "services": ["gmail", "drive"]}],
        token_keys=["token:echo:echo@dimagi-ai.com", "token:canopy:echo@dimagi-ai.com"])
    got = clients_for_account("echo@dimagi-ai.com", runner=runner)
    assert got == [{"client": "echo", "services": {"gmail", "drive"}},
                   {"client": "canopy", "services": None}]


def test_reconcile_client_keeps_a_valid_pin_the_account_listing_hides():
    """Repo pinned `canopy`, `token:canopy:ace@` was valid, and the listing
    showed only the REVOKED `ace` row — so the self-heal moved onto the revoked credential
    and every read/send died with invalid_grant. The pin must now survive untouched."""
    from orchestrator.agent_email import reconcile_client
    runner = _auth_accounts_runner(
        [{"email": "echo@dimagi-ai.com", "client": "echo", "services": ["gmail"]}],
        token_keys=["token:echo:echo@dimagi-ai.com", "token:canopy:echo@dimagi-ai.com"])
    ident = _echo(client="canopy")
    out = reconcile_client(ident, runner=runner, apply=True)
    assert out.client == "canopy" and not out.changed and ident.client == "canopy"
    assert out.note == ""


def test_reconcile_client_ambiguity_guard_is_reachable_via_the_token_store():
    """The `len(others) > 1` branch could never fire before: the listing can only ever
    surface one client per account, so the guard written for the multi-token state was
    unreachable in exactly that state."""
    from orchestrator.agent_email import reconcile_client
    # Two NON-fleet clients: the fleet pair (canopy / canopy-web) is not ambiguity,
    # see test_a_fleet_client_is_used_when_the_declared_one_has_no_token.
    runner = _auth_accounts_runner(
        [{"email": "echo@dimagi-ai.com", "client": "echo", "services": ["gmail"]}],
        token_keys=["token:echo:echo@dimagi-ai.com", "token:legacy:echo@dimagi-ai.com"])
    ident = _echo(client="unmigrated")
    out = reconcile_client(ident, runner=runner, apply=True)
    assert out.ambiguous == ["echo", "legacy"]
    assert not out.changed and ident.client == "unmigrated"
    assert "refusing to guess" in out.note


@pytest.mark.parametrize("declared, tokens, expected", [
    # A browser mint (canopy-web) serves an agent that declares canopy.
    ("canopy", ["canopy-web"], "canopy-web"),
    # And a CLI login (canopy) serves one that declares canopy-web.
    ("canopy-web", ["canopy"], "canopy"),
    # Holding both, plus a stale non-fleet client, is not a coin flip: the fleet
    # client wins, `canopy` first.
    ("unmigrated", ["echo", "canopy-web", "canopy"], "canopy"),
    ("unmigrated", ["echo", "canopy-web"], "canopy-web"),
    # The declared client still wins whenever it has a token.
    ("canopy-web", ["canopy", "canopy-web"], "canopy-web"),
])
def test_a_fleet_client_is_used_when_the_declared_one_has_no_token(declared, tokens, expected):
    """The "Connect Google" button can only mint under
    `canopy-web` (Google allows a browser redirect on a Web client only), while
    every agent declares `canopy`. Both are the fleet's one app, so either works."""
    from orchestrator.agent_email import reconcile_client
    runner = _auth_accounts_runner(
        [{"email": "echo@dimagi-ai.com", "client": tokens[0], "services": ["gmail"]}],
        token_keys=[f"token:{c}:echo@dimagi-ai.com" for c in tokens])
    ident = _echo(client=declared)
    out = reconcile_client(ident, runner=runner, apply=True)
    assert out.client == expected and ident.client == expected
    assert out.changed == (expected != declared)


def test_clients_for_account_falls_back_when_gog_has_no_tokens_subcommand():
    """Older gog: `auth tokens list` fails, the account listing still answers. Degrade to the
    old view rather than losing the mailbox entirely."""
    from orchestrator.agent_email import clients_for_account
    runner = _auth_accounts_runner(
        [{"email": "echo@dimagi-ai.com", "client": "echo", "services": ["gmail"]}],
        tokens_rc=1)
    assert clients_for_account("echo@dimagi-ai.com", runner=runner) == [
        {"client": "echo", "services": {"gmail"}}]


def test_clients_for_account_uses_the_token_store_when_the_listing_fails():
    """The listing failing is not "cannot look" if the token store answered — we know
    which clients hold the mailbox, just not what they were granted."""
    from orchestrator.agent_email import clients_for_account

    def runner(cmd, capture_output, text, timeout):
        if cmd[:4] == ["gog", "auth", "tokens", "list"]:
            return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(
                {"keys": ["token:canopy:echo@dimagi-ai.com", "token:echo:echo@dimagi-ai.com"]}))
        return SimpleNamespace(returncode=1, stdout="", stderr="boom")

    assert clients_for_account("echo@dimagi-ai.com", runner=runner) == [
        {"client": "canopy", "services": None}, {"client": "echo", "services": None}]


def test_granted_services_reports_unknown_scopes_as_none_not_empty():
    """A token-store-only client has no readable grant set. Returning set() would let the
    doctor report a fully-authorized mailbox as missing every scope."""
    from orchestrator.agent_email import granted_services
    runner = _auth_accounts_runner(
        [{"email": "echo@dimagi-ai.com", "client": "echo", "services": ["gmail"]}],
        token_keys=["token:echo:echo@dimagi-ai.com", "token:canopy:echo@dimagi-ai.com"])
    assert granted_services(_echo(client="canopy"), runner=runner) is None


# --- HTML-only inbound mail + automation headers -------------------------
# Case: an echo turn handed a Gmail thread whose ONLY body part was `text/html`
# (an out-of-office auto-reply: top-level mimeType text/html, no `parts`). The fleet's
# sanctioned reader decoded it to "" and every agent rendered it as "(no plain-text
# body)" — so the turn could not satisfy the core rule "display the inbound message
# verbatim before working on it" without hand-rolling a raw gog + base64 decode.

def _inbound_thread_json_payload(payload):
    """Thread JSON whose single message carries an arbitrary payload (headers included)."""
    return json.dumps({"thread": {"messages": [{
        "id": "msg-html", "snippet": "hi", "payload": payload,
    }]}})


_OOO_HTML = (
    '<div dir="ltr"><div>Hello,</div><div><br></div><div>I am on personal leave till '
    'Thursday, August 20.</div><div><p></p>\r\n<p>Thank you for your understanding.</p>\r\n'
    '<p>Best regards,<br>Sarvesh Tewari</p></div></div>'
)


def _b64(s):
    import base64
    return base64.urlsafe_b64encode(s.encode()).decode()


def test_read_thread_decodes_html_only_body():
    """An HTML-only message (no text/plain part anywhere) must still yield readable text."""
    payload = {
        "mimeType": "text/html",
        "headers": [{"name": "From", "value": "Sarvesh <s@dimagi.com>"},
                    {"name": "Subject", "value": "OOO"}],
        "body": {"size": 378, "data": _b64(_OOO_HTML)},
    }
    res = read_thread(_ACE, "t", runner=_runner_ok(_inbound_thread_json_payload(payload)))
    body = res["messages"][0]["body_text"]
    assert body, "HTML-only body decoded to empty — the fleet reader goes blind"
    assert "I am on personal leave till Thursday, August 20." in body
    assert "Thank you for your understanding." in body
    assert "Best regards," in body and "Sarvesh Tewari" in body
    # tags and entities must not leak through
    assert "<div" not in body and "<p>" not in body and "<br" not in body
    # <br> is a line break, not a word-joiner
    assert "Best regards,\nSarvesh Tewari" in body


def test_read_thread_html_entities_unescaped():
    payload = {"mimeType": "text/html", "headers": [],
               "body": {"data": _b64("<p>Tom &amp; Jerry &lt;3 &quot;quotes&quot;&nbsp;here</p>")}}
    res = read_thread(_ACE, "t", runner=_runner_ok(_inbound_thread_json_payload(payload)))
    body = res["messages"][0]["body_text"]
    assert 'Tom & Jerry <3 "quotes" here' in body


def test_read_thread_prefers_plain_when_both_parts_present():
    """multipart/alternative: use text/plain and do NOT also append the html twin."""
    payload = {"mimeType": "multipart/alternative", "headers": [], "parts": [
        {"mimeType": "text/plain", "body": {"data": _b64("the plain one")}},
        {"mimeType": "text/html", "body": {"data": _b64("<p>the html twin</p>")}},
    ]}
    res = read_thread(_ACE, "t", runner=_runner_ok(_inbound_thread_json_payload(payload)))
    body = res["messages"][0]["body_text"]
    assert body == "the plain one"
    assert "html twin" not in body


def test_read_thread_nested_html_only_body():
    """HTML buried under multipart/mixed with no plain sibling still decodes."""
    payload = {"mimeType": "multipart/mixed", "headers": [], "parts": [
        {"mimeType": "multipart/alternative", "parts": [
            {"mimeType": "text/html", "body": {"data": _b64("<div>nested html</div>")}},
        ]},
    ]}
    res = read_thread(_ACE, "t", runner=_runner_ok(_inbound_thread_json_payload(payload)))
    assert "nested html" in res["messages"][0]["body_text"]


def test_read_thread_surfaces_automation_headers():
    """turn.md mandates classifying auto-generated mail FIRST — from headers the reader
    already parses. Carry them so agents need no raw-gog side trip."""
    payload = {"mimeType": "text/html",
               "headers": [{"name": "From", "value": "Sarvesh <s@dimagi.com>"},
                           {"name": "Auto-Submitted", "value": "auto-replied"},
                           {"name": "Precedence", "value": "bulk"},
                           {"name": "X-Autoreply", "value": "yes"}],
               "body": {"data": _b64("<p>ooo</p>")}}
    res = read_thread(_ACE, "t", runner=_runner_ok(_inbound_thread_json_payload(payload)))
    m = res["messages"][0]
    assert m["auto_submitted"] == "auto-replied"
    assert m["precedence"] == "bulk"
    assert m["is_automated"] is True


def test_read_thread_human_mail_not_flagged_automated():
    payload = {"mimeType": "text/plain",
               "headers": [{"name": "From", "value": "Amie <a@dimagi.com>"}],
               "body": {"data": _b64("a real human wrote this")}}
    res = read_thread(_ACE, "t", runner=_runner_ok(_inbound_thread_json_payload(payload)))
    m = res["messages"][0]
    assert m["is_automated"] is False
    assert m["auto_submitted"] == "" and m["sender"] == ""


def test_read_thread_flags_a_noreply_from_with_no_sender_header():
    """SES event receipts: From is SNS's no-reply, and nothing else says 'machine' — no
    Auto-Submitted, no Precedence, no Sender. They read as human and started 14 read-mode
    sessions on one ace@ thread (1a0d0a1632cfde4f)."""
    payload = {"mimeType": "text/plain",
               "headers": [{"name": "From",
                            "value": "Labs email events <no-reply@sns.amazonaws.com>"}],
               "body": {"data": _b64('{"eventType":"Bounce"}')}}
    res = read_thread(_ACE, "t", runner=_runner_ok(_inbound_thread_json_payload(payload)))
    assert res["messages"][0]["is_automated"] is True


def test_read_thread_a_person_whose_address_merely_contains_noreply_is_human():
    payload = {"mimeType": "text/plain",
               "headers": [{"name": "From", "value": "Fan <reply-noreply-fan@llo-foo.org>"}],
               "body": {"data": _b64("hello")}}
    res = read_thread(_ACE, "t", runner=_runner_ok(_inbound_thread_json_payload(payload)))
    assert res["messages"][0]["is_automated"] is False


def test_read_thread_flags_machine_sender_despite_human_from():
    """The spoof turn.md warns about: From is a real person, Sender is a machine."""
    payload = {"mimeType": "text/plain",
               "headers": [{"name": "From", "value": "Beth <beth@dimagi.com>"},
                           {"name": "Sender", "value": "calendar-notification@google.com"}],
               "body": {"data": _b64("invite")}}
    res = read_thread(_ACE, "t", runner=_runner_ok(_inbound_thread_json_payload(payload)))
    assert res["messages"][0]["is_automated"] is True


# --------------------------------------------------------------------------------------
# quoted tails that carry mail the agent was NEVER SENT (the add-back case)
#
# A quoted tail is normally pure duplication, which is why body_text sheds it. It stops
# being duplication the moment a human takes a thread off-list and later adds the agent
# back: the messages exchanged meanwhile were never delivered to this mailbox and exist
# ONLY inside the tail of whatever message re-added it. Trimming then deletes the entire
# reason the agent was brought back, and the read still looks complete because every
# message the agent HAS is present and intact.
#
# Case: a turn told "see Neal's email" finds no such mail in the mailbox and drafts a
# reply asking for it to be forwarded, when that message — and further off-list
# exchanges — sit in the quoted tail of the very message that triggered the turn.
# --------------------------------------------------------------------------------------

def _addback_thread_json(bodies_b64):
    """A thread of N messages, each carrying one base64url text/plain part."""
    import base64 as _b
    msgs = []
    for i, raw in enumerate(bodies_b64):
        data = _b.urlsafe_b64encode(raw.encode()).decode().rstrip("=")
        msgs.append({
            "id": f"m{i}", "snippet": "",
            "payload": {"headers": [
                {"name": "From", "value": "Neal <nlesh@dimagi.com>"},
                {"name": "To", "value": "ace@dimagi-ai.com"},
                {"name": "Subject", "value": "KMC metrics"},
                {"name": "Date", "value": "Fri, 05 Sep 2026 07:40:00 -0000"},
            ], "parts": [{"mimeType": "text/plain",
                          "body": {"size": len(raw), "data": data}}]},
        })
    return json.dumps({"thread": {"messages": msgs}})


def test_unseen_quoted_is_empty_when_the_tail_only_repeats_the_thread():
    """The ordinary reply chain. Everything quoted is already its own message here, so
    there is nothing to surface and the field must stay quiet — a check that cried wolf
    on every reply would be turned off within a day."""
    sibling = "I dumped a ton of stuff into this gdoc. Let me know if there is a better way to share this with you or if you need other material."
    tail = (
        "On Mon, Aug 3, 2026 at 6:42 AM Neal Lesh <nlesh@dimagi.com> wrote:\n"
        "> I dumped a ton of stuff into this gdoc. Let me know if there is a\n"
        "> better way to share this with you or if you need other material.\n"
    )
    assert unseen_quoted(tail, [sibling]) == ""


def test_unseen_quoted_survives_requoting_that_REWRAPS_the_lines():
    """The design rests on this. Quoting re-wraps lines but does not rewrite words, so
    matching normalizes whitespace away. If line breaks counted, every quote would look
    unseen and the signal would be worthless."""
    sibling = ("I dumped a ton of stuff into this gdoc.\n"
               "Let me know if there is a better way to share this with you.")
    tail = ("On Mon, Aug 3, 2026 at 6:42 AM Neal Lesh <nlesh@dimagi.com> wrote:\n"
            "> I dumped a ton of stuff into this gdoc. Let me know if there is a better\n"
            "> way to share this with you.\n")
    assert unseen_quoted(tail, [sibling]) == ""


def test_unseen_quoted_surfaces_an_off_list_message_the_mailbox_never_received():
    """The failure this exists for. Nothing in the thread accounts for Neal's note, so it
    must come back — it is inbound mail that reached the agent by no other route."""
    tail = (
        "On Sat, Sep 5, 2026 at 7:29 AM Neal Lesh <nlesh@dimagi.com> wrote:\n"
        "> one thing that is not covered is the Scale-photo weight agreement\n"
        "> which seems like it could be a winner. Here is the set of metrics we\n"
        "> chose and definitions, similar to the proposal but drops peak-month.\n"
    )
    out = unseen_quoted(tail, ["Thanks ACE, when you read this don't take any action."])
    assert "Scale-photo weight agreement" in out
    assert "could be a winner" in out


def test_unseen_quoted_matches_the_agents_own_MARKDOWN_body_against_its_rendered_quote():
    """The commonest thread there is: the agent sends, a person replies. The
    agent's stored body is the markdown it sent; the reply quotes the RENDERED mail, where
    `[text](url)` became `text <url>` and `**bold**` became `*bold*`. Matching on raw
    words reported the agent's own message as mail it was never sent."""
    sibling = (
        "Hi Jonathan, Braxton,\n\nThe doc is here: [Nova × ACE — build efficiency audit "
        "(Oct 2026)](https://docs.google.com/document/d/1zsAv/edit). Braxton, it's written "
        "so you can paste the whole thing into an AI session.\n\n**What I audited:** every "
        "ACE session from the last 120 days."
    )
    tail = (
        "On Sat, Oct 17, 2026 at 7:44 PM <hal@dimagi-ai.com> wrote:\n"
        "> Hi Jonathan, Braxton,\n>\n"
        "> The doc is here: Nova × ACE — build efficiency audit (Oct 2026)\n"
        "> <https://docs.google.com/document/d/1zsAv/edit>.\n"
        "> Braxton, it's written so you can paste the whole thing into an AI session.\n>\n"
        "> *What I audited:* every ACE session from the last 120 days.\n"
    )
    assert unseen_quoted(tail, [sibling]) == ""


def test_unseen_quoted_ignores_a_signature_sized_fragment():
    """Short blocks are signatures and stray lines, not messages. Surfacing them would
    bury the one block that matters."""
    tail = "On Sat, Sep 5, 2026 at 7:29 AM Neal Lesh <nlesh@dimagi.com> wrote:\n> -n\n"
    assert unseen_quoted(tail, ["unrelated body text here"]) == ""


def test_unseen_quoted_handles_nested_quote_depth():
    """An off-list exchange arrives at depth >>, >>> — the deeper it is quoted the older
    it is, and age is not seen-ness."""
    tail = (
        "On Sat, Sep 5, 2026 at 6:50 AM Jonathan <jjackson@dimagi.com> wrote:\n"
        ">> Yeah the semantic stuff is ready to go, we need to pick a set of KPIs\n"
        ">> to get it fully operational - are the ones we used in the OpenAI\n"
        ">> proposal a good first set for now?\n"
    )
    out = unseen_quoted(tail, ["something else entirely in the thread"])
    assert "semantic stuff is ready to go" in out


def test_read_thread_exposes_quoted_unseen_and_the_thread_flag():
    """End to end through the sanctioned read path — the field has to reach the caller,
    not merely exist."""
    mine = "Neal, you said hold, so to be clear about what this is."
    trigger = (
        "Ace - see Neal's email and lets come back with a complete working demo.\n"
        "\n"
        "On Sat, Sep 5, 2026 at 7:29 AM Neal Lesh <nlesh@dimagi.com> wrote:\n"
        "> one thing that is not covered is the Scale-photo weight agreement\n"
        "> which seems like it could be a winner, and there are more things not\n"
        "> yet considered like a rolling three month indicator.\n"
    )
    res = read_thread(_ACE, "t", runner=_runner_ok(_addback_thread_json([mine, trigger])))

    assert res["messages"][1]["body_text"].startswith("Ace - see Neal's email")
    assert "Scale-photo weight agreement" in res["messages"][1]["quoted_unseen"]
    assert res["messages"][0]["quoted_unseen"] == ""
    assert res["has_unseen_quoted"] is True


def test_read_thread_reports_no_unseen_quoted_on_an_ordinary_chain():
    """The quiet case, through the same path: a reply quoting the message above it."""
    first = "I dumped a ton of stuff into this gdoc and would like your read on it."
    second = ("Thanks - reading it now.\n"
              "\n"
              "On Mon, Aug 3, 2026 at 6:42 AM Neal Lesh <nlesh@dimagi.com> wrote:\n"
              "> I dumped a ton of stuff into this gdoc and would like your read on it.\n")
    res = read_thread(_ACE, "t", runner=_runner_ok(_addback_thread_json([first, second])))
    assert res["has_unseen_quoted"] is False
    assert all(m["quoted_unseen"] == "" for m in res["messages"])


# ── fenced code blocks ─────────────────────────────────────────────────────────
#
# A ``` block is the one construct whose SOURCE is the content. Through the paragraph
# path, the literal fences would ship as text, inline markdown would chew on the
# code, indentation would be stripped by normalize(), and _autolink would turn a URL inside a shell
# command into an <a href>, which breaks a reply whose whole point is a curl command the
# recipient has to copy and run.


CURL_BLOCK = """Jon, this is one call:

```
curl -s -X POST "https://labs.connect.dimagi.com/canopy/api/workspaces/connect/invites/" \\
  -H "Authorization: Bearer $tok" \\
  -d '{"email":"a@b.com","role":"viewer"}'
```

That's it.
"""


def test_fenced_block_renders_as_pre_code_not_literal_backticks():
    html_out = to_html(normalize(CURL_BLOCK))
    assert "<pre" in html_out and "<code>" in html_out
    assert "```" not in html_out, "the fence markers leaked into the rendered mail"


def test_url_inside_a_fenced_command_is_not_linkified():
    """The failure that motivated this: a copyable command with an <a> in the middle."""
    html_out = to_html(normalize(CURL_BLOCK))
    code = html_out[html_out.index("<pre"):html_out.index("</pre>")]
    assert "<a href" not in code, "autolinked a URL inside a shell command"
    assert "labs.connect.dimagi.com/canopy/api/workspaces/connect/invites/" in code


def test_fenced_block_keeps_indentation_and_line_breaks():
    """normalize() strips and re-joins; both are wrong inside code."""
    normalized = normalize(CURL_BLOCK)
    assert '\n  -H "Authorization: Bearer $tok" \\' in normalized, "indentation was stripped"
    assert "curl -s -X POST" in normalized
    # the continuation must NOT have been welded onto the curl line
    curl_line = [l for l in normalized.split("\n") if l.startswith("curl ")][0]
    assert "-H" not in curl_line


def test_prose_around_a_fence_still_renders_normally():
    html_out = to_html(normalize(CURL_BLOCK))
    assert "<p>Jon, this is one call:</p>" in html_out
    assert "<p>That's it.</p>" in html_out


def test_info_string_fence_is_recognised_and_closed():
    body = "before\n\n```bash\necho hi\n```\n\nafter\n"
    html_out = to_html(normalize(body))
    assert "<pre" in html_out and "echo hi" in html_out
    assert "bash" not in html_out, "the info string leaked into the output"
    assert "<p>after</p>" in html_out


def test_tilde_fence_is_supported_and_does_not_close_a_backtick_fence():
    body = "~~~\nkeep ``` this\n~~~\n"
    html_out = to_html(normalize(body))
    assert "<pre" in html_out
    assert "keep ``` this" in html_out


def test_code_inside_a_fence_is_escaped_not_interpreted():
    body = "```\n<script>alert(1)</script> **not bold** `not code`\n```\n"
    html_out = to_html(normalize(body))
    assert "&lt;script&gt;" in html_out
    assert "<strong>" not in html_out and "<code>not code</code>" not in html_out


def test_unterminated_fence_does_not_swallow_the_rest_silently():
    """An author who forgets the closing fence should still get their text, as code."""
    body = "intro\n\n```\ncmd one\ncmd two\n"
    html_out = to_html(normalize(body))
    assert "<p>intro</p>" in html_out
    assert "cmd one" in html_out and "cmd two" in html_out


# ── where gog keeps things (gog >= 0.40, Windows) ────────────────────────────

def test_gog_client_credentials_finds_the_data_dir_copy(tmp_path):
    from orchestrator.agent_email import gog_client_credentials
    home = tmp_path / "gogcli"
    (home / "data").mkdir(parents=True)
    assert gog_client_credentials(str(home), "canopy") is None
    (home / "data" / "credentials-canopy.json").write_text("{}")
    assert gog_client_credentials(str(home), "canopy") == str(home / "data" / "credentials-canopy.json")


def test_gog_client_credentials_split_home_config_to_sibling_data(tmp_path):
    from orchestrator.agent_email import gog_client_credentials
    (tmp_path / "config").mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "credentials-canopy.json").write_text("{}")
    assert gog_client_credentials(str(tmp_path / "config"), "canopy")


def test_gog_client_credentials_ignores_an_empty_file(tmp_path):
    from orchestrator.agent_email import gog_client_credentials
    (tmp_path / "credentials-canopy.json").write_text("")
    assert gog_client_credentials(str(tmp_path), "canopy") is None


def test_default_gog_dir_follows_gog_home_split_layout(tmp_path, monkeypatch):
    from orchestrator import agent_email
    monkeypatch.setenv("GOG_HOME", str(tmp_path))
    assert agent_email._default_gog_config_dir() == str(tmp_path)          # gog <= 0.39: flat
    (tmp_path / "config").mkdir()
    assert agent_email._default_gog_config_dir() == str(tmp_path / "config")  # gog >= 0.40


def test_default_gog_dir_on_windows_is_appdata(tmp_path, monkeypatch):
    from orchestrator import agent_email
    monkeypatch.delenv("GOG_HOME", raising=False)
    monkeypatch.setattr(agent_email.sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", str(tmp_path))
    assert agent_email._default_gog_config_dir() == str(tmp_path / "gogcli")


def test_email_client_prints_the_resolved_client(tmp_path, monkeypatch):
    """`canopy email client` is the one place every gog caller asks."""
    import json as _json

    from click.testing import CliRunner

    from orchestrator import agent_email as ae
    repo = _agent_repo(tmp_path, gog_client="canopy")
    runner = _auth_accounts_runner(
        [{"email": "hal@dimagi-ai.com", "client": "canopy-web", "services": ["gmail"]}],
        token_keys=["token:canopy-web:hal@dimagi-ai.com"])
    monkeypatch.setattr(ae.subprocess, "run", runner)
    out = CliRunner().invoke(ae.email_group, ["client", "--repo", str(repo)])
    assert out.exit_code == 0, out.output
    assert out.output.strip() == "canopy-web"
    out = CliRunner().invoke(ae.email_group, ["client", "--repo", str(repo), "--json"])
    body = _json.loads(out.output)
    assert body == {**body, "account": "hal@dimagi-ai.com", "client": "canopy-web",
                    "declared": "canopy", "changed": True}
    # An explicit --client is honoured verbatim.
    out = CliRunner().invoke(ae.email_group, ["client", "--repo", str(repo), "--client", "x"])
    assert out.output.strip() == "x"


# --------------------------------------------------------------------------------------
# forward
# --------------------------------------------------------------------------------------

def test_forward_subject_does_not_stack_prefixes():
    assert forward_subject("Your receipt") == "Fwd: Your receipt"
    assert forward_subject("Fwd: Your receipt") == "Fwd: Your receipt"
    assert forward_subject("FW: x") == "FW: x"


def test_forward_body_carries_original_headers_and_text():
    body = forward_body("FYI.", {"from": "Anthropic <i@a.com>", "date": "Thu, 1 Oct 2026",
                                 "subject": "Receipt", "to": "ace@x.com", "cc": "",
                                 "body_text": "Total $210.30\r\nPaid"})
    assert body.startswith("FYI.\n\n---------- Forwarded message ---------\n")
    assert "From: Anthropic <i@a.com>\nDate: Thu, 1 Oct 2026\nSubject: Receipt\nTo: ace@x.com" in body
    assert "Cc:" not in body
    assert body.rstrip().endswith("Total $210.30\nPaid")


def _fwd_thread(tmp_path, sent):
    hdr = lambda subj: [{"name": "From", "value": "Anthropic <i@a.com>"},
                        {"name": "To", "value": "hal@dimagi-ai.com"},
                        {"name": "Subject", "value": subj},
                        {"name": "Date", "value": "Thu, 1 Oct 2026"}]
    return _thread_runner([
        ("m1", [{"filename": "Old.pdf", "attachment_id": "a0", "size": 5}]),
        ("m2", [{"filename": "Receipt.pdf", "attachment_id": "a1", "size": 10}]),
    ], [], tmp_path, headers={"m1": hdr("Older"), "m2": hdr("Your receipt")}, sent=sent)


def test_forward_sends_latest_message_with_its_named_attachments(reviewed, tmp_path):
    sent = []
    reviewed("FYI — October receipt.\n")
    result = forward(IDENT, "t1", to="j@dimagi.com", note="FYI — October receipt.\n",
                     runner=_fwd_thread(tmp_path, sent))
    assert result["thread_id"] == "t9"
    cmd = sent[0]
    assert cmd[cmd.index("--subject") + 1] == "Fwd: Your receipt"
    attached = [cmd[i + 1] for i, c in enumerate(cmd) if c == "--attach"]
    assert [os.path.basename(a) for a in attached] == ["Receipt.pdf"]


def test_forward_review_is_keyed_to_the_note_not_the_quoted_original(reviewed, tmp_path):
    """Only the agent's note needs a receipt; reviewing someone else's mail is not the ask."""
    reviewed("note\n")
    forward(IDENT, "t1", to="j@dimagi.com", note="note\n",
            runner=_fwd_thread(tmp_path, []))  # no BLOCKED: the note was reviewed


def test_forward_unreviewed_note_is_blocked(reviewed, tmp_path):
    reviewed("something else\n")
    with pytest.raises(Exception, match="(?i)review"):
        forward(IDENT, "t1", to="j@dimagi.com", note="unreviewed\n",
                runner=_fwd_thread(tmp_path, []))


def test_forward_dry_run_shows_named_attachments(tmp_path):
    r = forward(IDENT, "t1", to="j@dimagi.com", message_id="m1", dry_run=True,
                runner=_fwd_thread(tmp_path, []))
    assert r["subject"] == "Fwd: Older"
    assert [os.path.basename(a) for a in r["attachments"]] == ["Old.pdf"]
    assert "---------- Forwarded message ---------" in r["plain"]


def test_gog_client_credentials_ignores_a_legacy_home_copy(tmp_path, monkeypatch):
    from orchestrator.agent_email import gog_client_credentials
    monkeypatch.setenv("GOG_HOME", str(tmp_path))
    (tmp_path / "credentials-canopy.json").write_text("{}")
    assert gog_client_credentials(str(tmp_path), "canopy") is None   # gog reads <home>/data only


# --------------------------------------------------------------------------------------
# Naming the agent's own address resolves the client as naming none does.
# --------------------------------------------------------------------------------------

def _agent_checkout(tmp_path, **cfg):
    repo = tmp_path / "hal-repo"
    (repo / ".claude-plugin").mkdir(parents=True)
    (repo / "config").mkdir()
    (repo / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "hal"}))
    (repo / "config" / "agent.json").write_text(json.dumps({"email": "hal@example.org", **cfg}))
    return repo


@pytest.fixture
def held_under(monkeypatch):
    """The machine's token store: `held_under("canopy-web")` signs hal's mailbox in under that client."""
    from orchestrator import agent_email as E

    def hold(*clients, account="hal@example.org"):
        monkeypatch.setattr(E, "clients_for_account", lambda a, runner=None: (
            [{"client": c, "services": None} for c in clients] if a.lower() == account else []))
    return hold


@pytest.mark.parametrize("clients, declared, want", [
    (["canopy-web"], None, "canopy-web"),
    (["canopy"], None, "canopy"),
    (["hal"], "hal", "hal"),
    (["hal"], None, "hal"),
    (["canopy-web", "canopy"], "canopy-web", "canopy-web"),
])
def test_an_account_named_without_a_client_gets_the_one_the_mailbox_is_signed_in_under(
        tmp_path, held_under, clients, declared, want):
    from orchestrator.agent_email import _identity_from_opts

    held_under(*clients)
    repo = str(_agent_checkout(tmp_path, **({"gog_client": declared} if declared else {})))
    for account in ("hal@example.org", "Hal@Example.org"):
        assert _identity_from_opts(repo, None, account, None).client == want
    assert _identity_from_opts(repo, None, "hal@example.org", "other").client == "other"   # an explicit one stands


def test_an_account_named_outside_any_agents_repo_still_gets_its_client(tmp_path, monkeypatch, held_under):
    from orchestrator.agent_email import _identity_from_opts

    monkeypatch.chdir(tmp_path)
    held_under("canopy-web")
    ident = _identity_from_opts(None, None, "hal@example.org", None)
    assert (ident.slug, ident.client) == ("hal", "canopy-web")


@pytest.mark.parametrize("hosted", [True, False])
@pytest.mark.parametrize("token_ok", [True, False])
def test_preflight_says_the_same_with_the_agents_own_address_as_without(
        tmp_path, monkeypatch, held_under, hosted, token_ok):
    from click.testing import CliRunner

    from orchestrator import agent_email as E

    held_under("canopy-web")
    monkeypatch.setattr(E, "hosted_only", lambda i: hosted)
    monkeypatch.setattr(E, "require_google_account", lambda i: None)
    monkeypatch.setattr(E, "engine_staleness_error", lambda: "")
    monkeypatch.setattr(E, "preflight", lambda i: (token_ok and i.client == "canopy-web", [i.client]))
    repo = str(_agent_checkout(tmp_path))
    plain = CliRunner().invoke(E.email_group, ["preflight", "--repo", repo])
    named = CliRunner().invoke(E.email_group, ["preflight", "--repo", repo, "--account", "HAL@example.org"])
    assert (named.exit_code, named.output) == (plain.exit_code, plain.output)
    assert plain.exit_code == (0 if hosted or token_ok else 1)


# A thread that went quiet long ago ---------------------------------------------------------

def _dated_thread(*msgs):
    return _reply_runner(json.dumps({"thread": {"messages": [
        {"id": f"m{i}", "payload": {"headers": [
            {"name": "From", "value": frm}, {"name": "To", "value": "hal@dimagi-ai.com"},
            {"name": "Date", "value": date}, *({"name": k, "value": v} for k, v in more.items())]}}
        for i, (frm, date, more) in enumerate(msgs)]}}))


def test_only_a_persons_message_keeps_an_old_thread_open(monkeypatch):
    """The agent's own later note and an out-of-office reply do not make the thread young."""
    from datetime import datetime, timezone

    from orchestrator import agent_email
    monkeypatch.setattr(agent_email, "_now", lambda: datetime(2026, 12, 29, tzinfo=timezone.utc))
    asked = ("Pat <pat@partner.org>", "Fri, 30 Oct 2026 08:04:08 -0600", {})
    own = ("Hal <hal@dimagi-ai.com>", "Tue, 1 Dec 2026 11:05:34 -0600", {})
    away = ("Pat <pat@partner.org>", "Tue, 1 Dec 2026 11:06:00 -0600", {"Auto-Submitted": "auto-replied"})
    old = _dated_thread(asked, own, away)
    with pytest.raises(AgentEmailError, match=r"59 days .*pat@partner\.org>, 2026-10-30"):
        derive_reply_all(IDENT, thread_id="t1", check_quiet=True, runner=old)
    assert derive_reply_all(IDENT, thread_id="t1", check_quiet=True, old_thread="Pat, chat, 28 Dec",
                            runner=old)[0] == "pat@partner.org"
    back = ("Pat <pat@partner.org>", "Mon, 28 Dec 2026 09:00:00 -0600", {})
    assert derive_reply_all(IDENT, thread_id="t1", check_quiet=True,
                            runner=_dated_thread(asked, own, back))[0] == "pat@partner.org"
