"""`canopy agent cred request|requests|withdraw`: an agent asks someone who manages its vault to
change values in it (canopy-web's `POST /api/agents/<slug>/credential-requests`).

Pinned: secrets go in `values`, `--config` values too but named in `show`; `KEY=-` reads stdin; a
blank reason, no change, or a name given twice is refused before canopy-web is called; the request
prints the approval page and never echoes a hidden value.
"""
from __future__ import annotations

import io

import click
import pytest
from click.testing import CliRunner

from orchestrator import agent_cred_cli as acc

CARD = {"id": 3, "agent": "ace", "reason": "CommCare 2.65.0 is the pinned APK", "status": "pending",
        "changes": [{"name": "ACE_CONNECT_APK_VERSION", "change": "changed", "length": 6, "fingerprint": "abc",
                     "value": "2.65.0"},
                    {"name": "NEW_KEY", "change": "new", "length": 9, "fingerprint": "7fb106e74747", "value": None},
                    {"name": "OLD_TOKEN", "change": "deleted", "length": None, "fingerprint": "", "value": None}],
        "approval_id": 41, "approval_url": "https://canopy.dimagi.com/w/dimagi/approvals/41"}


def _no_call(*a, **k):
    raise AssertionError("canopy-web must not be called")


def test_request_posts_values_show_and_deletes():
    calls = []
    card = acc.request_change("ace", values={"NEW_KEY": "s3cret"}, config={"ACE_CONNECT_APK_VERSION": "2.65.0"},
                              delete=["OLD_TOKEN"], reason="  CommCare 2.65.0\nis the pinned APK ",
                              call=lambda *a: calls.append(a) or CARD)
    assert calls == [("POST", "/api/agents/ace/credential-requests",
                      {"values": {"NEW_KEY": "s3cret", "ACE_CONNECT_APK_VERSION": "2.65.0"},
                       "delete": ["OLD_TOKEN"], "show": ["ACE_CONNECT_APK_VERSION"],
                       "reason": "CommCare 2.65.0 is the pinned APK"})]
    assert card["approval_url"].endswith("/approvals/41")


@pytest.mark.parametrize("kw, err", [
    ({"reason": "  "}, click.UsageError),
    ({"agent": ""}, click.ClickException),
    ({"values": {}, "config": {}, "delete": []}, click.UsageError),
    ({"values": {"A": "x"}, "config": {"A": "y"}}, click.UsageError),
])
def test_refused_before_calling(kw, err):
    args = {"agent": "ace", "values": {"A": "x"}, "config": {}, "delete": [], "reason": "why"} | kw
    agent = args.pop("agent")
    with pytest.raises(err):
        acc.request_change(agent, call=_no_call, **args)


def test_a_value_too_long_to_store_is_refused_before_calling_and_never_shown():
    """canopy-web's MAX_VALUE_LEN, `>` as there: 8192 characters fit."""
    longest = {"BUNDLE": "x" * acc.MAX_VALUE_LEN}
    acc.request_change("ace", values=longest, config={}, delete=[], reason="why", call=lambda *a: CARD)
    with pytest.raises(click.ClickException) as e:
        acc.request_change("ace", values={"OK": "x"}, config={"BUNDLE": longest["BUNDLE"] + "x"}, delete=[],
                           reason="why", call=_no_call)
    said = e.value.message
    assert "BUNDLE (8193)" in said and "8192 characters" in said and "one secret per name" in said
    assert "OK" not in said and "xxxx" not in said


def test_pairs_read_one_value_from_stdin():
    assert acc._pairs(("A=1", "B=-"), "--set", stdin=io.StringIO("from-stdin\n")) == {"A": "1", "B": "from-stdin"}
    with pytest.raises(click.UsageError):
        acc._pairs(("A",), "--set")
    with pytest.raises(click.UsageError):
        acc._pairs(("A=1", "A=2"), "--set")
    with pytest.raises(click.UsageError):
        acc._pairs(("A=-", "B=-"), "--set", stdin=io.StringIO("x"))


def test_request_command_prints_the_approval_page_and_no_hidden_value(monkeypatch):
    seen = []
    monkeypatch.setattr(acc.canopy_web, "call", lambda *a, **k: seen.append(a) or CARD)
    r = CliRunner().invoke(acc.agent_cred_group, [
        "request", "--set", "NEW_KEY=-", "--config", "ACE_CONNECT_APK_VERSION=2.65.0", "--delete", "OLD_TOKEN",
        "--reason", "CommCare 2.65.0 is the pinned APK", "--agent", "ace"], input="s3cret-value\n")
    assert r.exit_code == 0, r.output
    assert seen[0][2]["values"]["NEW_KEY"] == "s3cret-value"
    assert "https://canopy.dimagi.com/w/dimagi/approvals/41" in r.output
    assert "NEW_KEY: new (hidden; 9 chars, fingerprint 7fb106e74747)" in r.output
    assert "ACE_CONNECT_APK_VERSION: changed = '2.65.0'" in r.output
    assert "s3cret-value" not in r.output


def test_requests_and_withdraw(monkeypatch):
    seen = []
    done = dict(CARD, status="applied", decided_by="jj@dimagi.com")
    monkeypatch.setattr(acc.canopy_web, "call", lambda m, p, *a, **k: seen.append((m, p)) or (
        [done] if m == "GET" else dict(CARD, status="cancelled")))
    r = CliRunner().invoke(acc.agent_cred_group, ["requests", "--agent", "ace", "--status", "applied"])
    assert r.exit_code == 0, r.output
    assert "#3 applied" in r.output and "decided by jj@dimagi.com" in r.output
    r = CliRunner().invoke(acc.agent_cred_group, ["withdraw", "3", "--agent", "ace"])
    assert r.exit_code == 0, r.output
    assert seen == [("GET", "/api/agents/ace/credential-requests?status=applied"),
                    ("DELETE", "/api/agents/ace/credential-requests/3")]
    assert "#3 cancelled" in r.output


def test_it_is_under_canopy_agent():
    from orchestrator.cli import main

    r = CliRunner().invoke(main, ["agent", "cred", "--help"])
    assert r.exit_code == 0 and "request" in r.output and "withdraw" in r.output
