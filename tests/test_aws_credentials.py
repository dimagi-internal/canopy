"""`canopy aws credentials` / `canopy aws profile`: one hour of a named read-only role.

Pinned: this machine's box broker is asked first, for read-only roles only, and it needs a
person's vouch for the runner; on its refusal the agent's sealed credentials are the only other
source (`aws_sealed.fetch`; canopy-web holds no AWS role of its own); keys are cached 0600 and reused
until 5 minutes before expiry; only credential_process keys are printed; the profile is
added once and an existing one is never edited; and the fleet rail blocks a raw
`canopy aws credentials` statement (it would print keys into a transcript) while the
profile path, `--help` and grep pass.
"""
from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path

import click
import pytest

from orchestrator import aws_cli

GOOD = {"Version": 1, "AccessKeyId": "ASIA", "SecretAccessKey": "s", "SessionToken": "t",
        "Expiration": "2099-01-01T00:00:00Z", "RoleArn": "arn:aws:iam::1:role/labs-jj-observe-readonly"}


def _no_call(*a, **k):
    raise AssertionError("canopy-web must not be called")


def _sealed(doc):
    """A fetch (`aws_sealed.fetch`) that hands back `doc` as the machine opened it, recording asks."""
    asked = []

    def fetch(role, agent, call):
        asked.append((role, agent))
        return doc
    fetch.asked = asked
    return fetch


def test_the_sealed_source_as_the_agent_keeps_only_process_keys(tmp_path):
    fetch = _sealed(GOOD)
    out = aws_cli.aws_credentials("labs-observe", "hal", cache_dir=tmp_path, call=_no_call, fetch=fetch)
    assert fetch.asked == [("labs-observe", "hal")]
    assert set(out) == {"Version", "AccessKeyId", "SecretAccessKey", "SessionToken", "Expiration"}
    assert stat.S_IMODE((tmp_path / "hal--labs-observe.json").stat().st_mode) == 0o600


def test_no_agent_says_so(tmp_path):
    with pytest.raises(click.ClickException, match="no agent"):
        aws_cli.aws_credentials("labs-observe", "",
                                cache_dir=tmp_path, call=_no_call)


def test_cached_keys_are_reused_until_near_expiry(tmp_path):
    (tmp_path / "hal--labs-observe.json").write_text(json.dumps(GOOD))
    out = aws_cli.aws_credentials("labs-observe", "hal",
                                  cache_dir=tmp_path, call=_no_call)
    assert out["AccessKeyId"] == "ASIA"
    stale = dict(GOOD, Expiration="2000-01-01T00:00:00Z")
    (tmp_path / "hal--labs-observe.json").write_text(json.dumps(stale))
    fresh = dict(GOOD, AccessKeyId="ASIANEW")
    out = aws_cli.aws_credentials("labs-observe", "hal", cache_dir=tmp_path, call=_no_call, fetch=_sealed(fresh))
    assert out["AccessKeyId"] == "ASIANEW"


def test_profile_is_added_once_and_never_edited(tmp_path):
    cfg = tmp_path / "config"
    cfg.write_text("[profile labs]\nsso_session = ccc\n")
    assert aws_cli.write_profile("labs-observe", cfg) is True
    assert aws_cli.write_profile("labs-observe", cfg) is False
    text = cfg.read_text()
    assert text.count("[profile labs-observe]") == 1
    assert "credential_process = canopy aws credentials --role labs-observe" in text
    assert text.startswith("[profile labs]\nsso_session = ccc\n")


BASELINE = Path(__file__).parent.parent / "plugins" / "canopy" / "agent-core" / "gating-baseline.json"
RAILS = [r for r in json.loads(BASELINE.read_text())["always"]
         if r.get("tool") == "Bash" and "aws\\s+credentials" in r.get("pattern", "")]
_SPLIT = re.compile(r"[\n;]|&&|\|\||[|&]")


def blocks(cmd: str) -> bool:
    stmts = [s.strip() for s in _SPLIT.split(cmd) if s.strip()]
    return any(re.search(r["pattern"], s) for r in RAILS for s in stmts)


@pytest.mark.parametrize("cmd", [
    "canopy aws credentials --role labs-observe",
    "CANOPY_AGENT=hal canopy aws credentials --role labs-observe",
    "cd /tmp && canopy aws credentials --role labs-observe | jq .",
    "if true; then canopy aws credentials --role labs-observe; fi",
])
def test_rail_blocks_printing_keys(cmd):
    assert len(RAILS) == 1
    assert blocks(cmd)


@pytest.mark.parametrize("cmd", [
    "aws cloudwatch describe-alarms --profile labs-observe",
    "canopy aws profile --role labs-observe",
    "canopy aws credentials --help",
    "canopy aws login --profile labs --reason x",
    'grep -rn "canopy aws credentials" .',
])
def test_rail_lets_the_profile_path_and_mentions_pass(cmd):
    assert not blocks(cmd)


@pytest.mark.parametrize("role", ["labs-read", "labs-readwrite", "labs-config", "labs-observe"])
def test_profiles_for_both_roles_and_the_old_name(tmp_path, role):
    cfg = tmp_path / "config"
    assert aws_cli.write_profile(role, cfg) is True
    assert f"credential_process = canopy aws credentials --role {role}\nregion = us-east-1" in cfg.read_text()


def test_no_grant_says_how_to_ask(tmp_path):
    def no_grant(method, path, body):
        raise aws_cli.canopy_web.CanopyError(
            f'{method} {path} -> 404: {{"error": "no_sealed_source", "request_with": "POST /api/agents/hal/aws-role-requests"}}')

    with pytest.raises(click.ClickException) as exc:
        aws_cli.aws_credentials("labs-readwrite", "hal", cache_dir=tmp_path, call=no_grant)
    msg = exc.value.message
    assert "\n" not in msg
    assert 'canopy aws request --role labs-readwrite --reason' in msg


CARD = {"id": 7, "agent": "hal", "role": "labs-readwrite", "reason": "restore a rehearsal copy", "minutes": 90,
        "status": "pending", "approval_id": 41, "approval_url": "https://canopy.dimagi.com/w/dimagi/approvals/41",
        "created_at": "2026-11-23T01:00:00Z"}


def test_request_posts_the_role_reason_and_minutes():
    calls = []
    card = aws_cli.request_role("labs-readwrite", "  restore a\nrehearsal copy ", 90, "hal",
                                call=lambda *a: calls.append(a) or CARD)
    assert calls == [("POST", "/api/agents/hal/aws-role-requests",
                      {"role": "labs-readwrite", "reason": "restore a rehearsal copy", "minutes": 90})]
    assert card["approval_url"].endswith("/approvals/41")
    with pytest.raises(click.UsageError):
        aws_cli.request_role("labs-readwrite", "   ", 60, "hal", call=_no_call)
    with pytest.raises(click.ClickException, match="no agent"):
        aws_cli.request_role("labs-readwrite", "why", 60, "", call=_no_call)


def test_request_command_prints_the_approval_page(monkeypatch):
    from click.testing import CliRunner

    monkeypatch.setattr(aws_cli.canopy_web, "call", lambda *a, **k: CARD)
    r = CliRunner().invoke(aws_cli.aws_group, ["request", "--role", "labs-readwrite", "--reason", "restore",
                                               "--minutes", "90", "--agent", "hal"])
    assert r.exit_code == 0, r.output
    assert "https://canopy.dimagi.com/w/dimagi/approvals/41" in r.output
    r = CliRunner().invoke(aws_cli.aws_group, ["request", "--role", "labs-readwrite", "--reason", "x",
                                               "--minutes", "481", "--agent", "hal"])
    assert r.exit_code != 0


def test_requests_command_lists_pending_and_live_grants(monkeypatch):
    from click.testing import CliRunner

    live = dict(CARD, id=6, status="approved", expires_at="2026-11-23T03:00:00Z", approved_by="jj@dimagi.com")
    seen = []
    monkeypatch.setattr(aws_cli.canopy_web, "call", lambda m, p, *a, **k: seen.append((m, p)) or [CARD, live])
    r = CliRunner().invoke(aws_cli.aws_group, ["requests", "--agent", "hal", "--role", "labs-readwrite"])
    assert r.exit_code == 0, r.output
    assert seen == [("GET", "/api/agents/hal/aws-role-requests?role=labs-readwrite")]
    lines = r.output.strip().splitlines()
    assert lines[0].startswith("#7 labs-readwrite pending") and "approvals/41" in lines[0]
    assert lines[1].startswith("#6 labs-readwrite approved") and "until 2026-11-23T03:00:00Z" in lines[1]


@pytest.fixture
def broker():
    """A box broker on a real Unix socket: `broker.reply` is its answer, `broker.asked` the requests."""
    import socket
    import tempfile
    import threading

    class Broker:
        reply: object = GOOD
        asked: list = []

    b = Broker()
    b.asked = []
    with tempfile.TemporaryDirectory(dir="/tmp") as d:   # a Unix socket path has a short limit
        b.path = os.path.join(d, "s")
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(b.path)
        server.listen()

        def serve():
            while True:
                try:
                    conn, _ = server.accept()
                except OSError:
                    return
                with conn, conn.makefile("rb") as f:
                    b.asked.append(json.loads(f.readline()))
                    conn.sendall((json.dumps(b.reply) + "\n").encode())

        threading.Thread(target=serve, daemon=True).start()
        yield b
        server.close()


VOUCH = {"key_jkt": "runner-key", "by_jkt": "jj", "sig": "c2ln"}


def _vouches_only(method, path, body):
    """canopy-web as the box's broker needs it: the agent's vouches, and nothing else."""
    assert (method, path) == ("GET", "/api/agents/hal/aws-credentials/vouches"), path
    return {"agent": "hal", "agent_id": "3", "vouches": [dict(VOUCH, by_email="jj@dimagi.com")]}


def test_the_box_broker_answers_for_an_agents_own_runner_with_its_vouches(tmp_path, broker):
    out = aws_cli.aws_credentials("labs-read", "hal", cache_dir=tmp_path, call=_vouches_only,
                                  socket_path=broker.path)
    assert out["AccessKeyId"] == "ASIA"
    assert broker.asked == [{"role": "labs-read", "agent": "hal", "vouches": [VOUCH], "charters": []}]


def test_no_vouches_from_canopy_web_still_asks_the_broker_which_says_why(tmp_path, broker, capsys):
    def down(method, path, body):
        raise aws_cli.canopy_web.CanopyError("GET -> 503")

    broker.reply = {"error": "nobody this machine trusts has vouched for hal on this runner", "refused": True}
    fetch = _sealed(dict(GOOD, AccessKeyId="ASIASEALED"))
    out = aws_cli.aws_credentials("labs-read", "hal", cache_dir=tmp_path, call=down, socket_path=broker.path,
                                  fetch=fetch)
    assert broker.asked[0]["vouches"] == [] and out["AccessKeyId"] == "ASIASEALED"
    assert "vouched for hal" in capsys.readouterr().err


def test_no_broker_here_asks_canopy_web_for_no_vouches(tmp_path):
    fetch = _sealed(GOOD)
    aws_cli.aws_credentials("labs-read", "hal", cache_dir=tmp_path, socket_path=str(tmp_path / "none"),
                            call=_no_call, fetch=fetch)
    assert fetch.asked == [("labs-read", "hal")]


@pytest.mark.parametrize("reply", [
    {"error": "this runner serves several agents", "refused": True},
    {"error": "this broker does not vend a role named 'labs-read' (it vends: nothing)"},
])
def test_a_broker_that_refuses_this_runner_goes_on_to_the_sealed_source(tmp_path, broker, reply):
    broker.reply = reply
    fetch = _sealed(dict(GOOD, AccessKeyId="ASIASEALED"))
    out = aws_cli.aws_credentials("labs-read", "hal", cache_dir=tmp_path, call=_vouches_only,
                                  socket_path=broker.path, fetch=fetch)
    assert out["AccessKeyId"] == "ASIASEALED" and fetch.asked == [("labs-read", "hal")]


def test_a_broker_failure_is_said_not_hidden(tmp_path, broker):
    broker.reply = {"error": "STS AssumeRole answered 403 AccessDenied"}
    with pytest.raises(click.ClickException, match="AccessDenied"):
        aws_cli.aws_credentials("labs-read", "hal", cache_dir=tmp_path, call=_vouches_only, socket_path=broker.path,
                                fetch=_sealed(None))


@pytest.mark.parametrize("role", ["labs-readwrite", "labs-config"])
def test_a_write_role_never_asks_the_box_broker(tmp_path, broker, role):
    aws_cli.aws_credentials(role, "hal", cache_dir=tmp_path, call=_no_call, socket_path=broker.path,
                            fetch=_sealed(GOOD))
    assert broker.asked == []


CHARTER = {"statement": "canopy-vault/v1/charter|dimagi|f|jkt|1|arn|o|scope=tree|t", "by_jkt": "jj", "sig": "s"}


def test_the_box_broker_also_gets_the_organisations_fleet_charters(tmp_path, broker):
    def web(method, path, body):
        assert path == "/api/agents/hal/aws-credentials/vouches"
        return {"agent": "hal", "agent_id": "3", "vouches": [VOUCH],
                "charters": [dict(CHARTER, by_email="jj@dimagi.com"), "junk"]}

    aws_cli.aws_credentials("labs-read", "hal", cache_dir=tmp_path, call=web, socket_path=broker.path)
    assert broker.asked[0]["charters"] == [CHARTER]
