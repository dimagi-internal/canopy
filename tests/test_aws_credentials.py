"""`canopy aws credentials` / `canopy aws profile`: one hour of a named read-only role.

Pinned: a box broker is asked first, for read-only roles only, and its refusal goes on to
canopy-web; keys are cached 0600 and reused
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
import subprocess
import sys
import time
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from orchestrator import aws_cli

GOOD = {"Version": 1, "AccessKeyId": "ASIA", "SecretAccessKey": "s", "SessionToken": "t",
        "Expiration": "2099-01-01T00:00:00Z", "RoleArn": "arn:aws:iam::1:role/labs-jj-observe-readonly"}


def _no_call(*a, **k):
    raise AssertionError("canopy-web must not be called")


def _unsealed(call):
    """`call` behind a canopy-web with nothing sealed for the role: the sealed route answers
    404 `no_sealed_source`, so `canopy aws credentials` goes on to canopy-web's own route."""
    def wrapped(method, path, body):
        if path.endswith("/aws-credentials/sealed"):
            raise aws_cli.canopy_web.CanopyError(f'{method} {path} -> 404: {{"error": "no_sealed_source"}}')
        return call(method, path, body)
    return wrapped


def test_canopy_web_as_the_agent_keeps_only_process_keys(tmp_path):
    calls = []

    def call(method, path, body):
        calls.append((method, path, body))
        return dict(GOOD, grant=None)

    out = aws_cli.aws_credentials("labs-observe", "hal",
                                  cache_dir=tmp_path, call=_unsealed(call), socket_path=str(tmp_path / "no-broker"))
    assert calls == [("POST", "/api/agents/hal/aws-credentials", {"role": "labs-observe"})]
    assert set(out) == {"Version", "AccessKeyId", "SecretAccessKey", "SessionToken", "Expiration"}
    assert stat.S_IMODE((tmp_path / "hal--labs-observe.json").stat().st_mode) == 0o600


def test_no_agent_says_so(tmp_path):
    with pytest.raises(click.ClickException, match="no agent"):
        aws_cli.aws_credentials("labs-observe", "",
                                cache_dir=tmp_path, call=_no_call)


def test_cached_keys_are_reused_until_near_expiry(tmp_path):
    (tmp_path / "hal--labs-observe.json").write_text(json.dumps(dict(GOOD, Standing=True)))
    out = aws_cli.aws_credentials("labs-observe", "hal",
                                  cache_dir=tmp_path, call=_no_call)
    assert out["AccessKeyId"] == "ASIA"
    stale = dict(GOOD, Standing=True, Expiration="2000-01-01T00:00:00Z")
    (tmp_path / "hal--labs-observe.json").write_text(json.dumps(stale))
    fresh = dict(GOOD, AccessKeyId="ASIANEW")
    out = aws_cli.aws_credentials("labs-observe", "hal",
                                  cache_dir=tmp_path, call=_unsealed(lambda *a: fresh))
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


def test_request_recommends_no_command_the_rail_blocks(monkeypatch):
    monkeypatch.setattr(aws_cli, "request_role", lambda role, *a, **k: {
        "id": 1, "status": "pending", "minutes": 60, "approval_url": "https://canopy.example/approvals/1"})
    out = CliRunner().invoke(aws_cli.aws_group, ["request", "--role", "labs-read", "--reason", "r", "--agent", "hal",
                                                 "--action", "logs:FilterLogEvents"])
    assert out.exit_code == 0, out.output
    commands = re.findall(r"canopy aws [^`\n]+", out.output)
    assert "canopy aws profile --role labs-read" in commands
    assert not [c for c in commands if blocks(c)]


def test_labs_read_falls_back_to_the_old_name_where_a_source_predates_it(tmp_path):
    asked = []

    def old_canopy_web(method, path, body):
        asked.append(body["role"])
        if body["role"] != "labs-observe":
            raise aws_cli.canopy_web.CanopyError("404 canopy does not vend an AWS role named 'labs-read'")
        return dict(GOOD, grant=None)

    out = aws_cli.aws_credentials("labs-read", "hal",
                                  cache_dir=tmp_path, call=_unsealed(old_canopy_web))
    assert asked == ["labs-read", "labs-observe"]
    assert out["AccessKeyId"] == "ASIA"
    assert (tmp_path / "hal--labs-read.json").exists()


def test_a_refusal_of_every_name_reports_the_new_one(tmp_path):
    def refuse(method, path, body):
        raise aws_cli.canopy_web.CanopyError(f"403 not for {body['role']}")

    with pytest.raises(click.ClickException, match="labs-read for hal"):
        aws_cli.aws_credentials("labs-read", "hal",
                                cache_dir=tmp_path, call=_unsealed(refuse))


@pytest.mark.parametrize("role", ["labs-read", "labs-readwrite", "labs-config", "labs-observe"])
def test_profiles_for_both_roles_and_the_old_name(tmp_path, role):
    cfg = tmp_path / "config"
    assert aws_cli.write_profile(role, cfg) is True
    assert f"credential_process = canopy aws credentials --role {role}\nregion = us-east-1" in cfg.read_text()


def test_approval_required_says_how_to_ask(tmp_path):
    def refuse(method, path, body):
        raise aws_cli.canopy_web.CanopyError(
            'POST /api/agents/hal/aws-credentials -> 403: {"error": "approval_required", '
            '"request_with": "POST /api/agents/hal/aws-role-requests"}')

    with pytest.raises(click.ClickException) as exc:
        aws_cli.aws_credentials("labs-readwrite", "hal",
                                cache_dir=tmp_path, call=_unsealed(refuse))
    msg = exc.value.message
    assert "\n" not in msg
    assert 'canopy aws request --role labs-readwrite --action' in msg


CARD = {"id": 7, "agent": "hal", "role": "labs-readwrite", "reason": "restore a rehearsal copy", "minutes": 90,
        "status": "pending", "approval_id": 41, "approval_url": "https://canopy.dimagi.com/w/dimagi/approvals/41",
        "created_at": "2026-11-23T01:00:00Z"}


def test_request_posts_the_role_reason_and_minutes():
    calls = []
    card = aws_cli.request_role("labs-readwrite", "  restore a\nrehearsal copy ", 90, "hal",
                                call=lambda *a: calls.append(a) or CARD, delivery="custodial")
    assert calls == [("POST", "/api/agents/hal/aws-role-requests",
                      {"role": "labs-readwrite", "reason": "restore a rehearsal copy", "minutes": 90})]
    assert card["approval_url"].endswith("/approvals/41")
    with pytest.raises(click.UsageError):
        aws_cli.request_role("labs-readwrite", "   ", 60, "hal", call=_no_call)
    with pytest.raises(click.ClickException, match="no agent"):
        aws_cli.request_role("labs-readwrite", "why", 60, "", call=_no_call)


def test_long_running_work_is_said_and_only_asked_for_sealed(monkeypatch):
    from orchestrator import aws_sealed

    monkeypatch.setattr(aws_sealed, "cannot_open_here", lambda *a: "")
    seen = []
    call = lambda method, path, body: seen.append(body) or {"id": 1}  # noqa: E731
    aws_cli.request_role("labs-readwrite", "restore a snapshot", 120, "hal", call=call, long_running=True)
    aws_cli.request_role("labs-readwrite", "restart a service", 60, "hal", call=call)
    assert (seen[0]["long_running"], seen[0]["delivery"]) == (True, "sealed")
    assert "long_running" not in seen[1]
    with pytest.raises(click.UsageError):
        aws_cli.request_role("labs-readwrite", "why", 120, "hal", call=call, delivery="custodial", long_running=True)


def test_request_command_prints_the_approval_page(monkeypatch):
    from click.testing import CliRunner

    monkeypatch.setattr(aws_cli.canopy_web, "call", lambda *a, **k: CARD)
    r = CliRunner().invoke(aws_cli.aws_group, ["request", "--role", "labs-readwrite", "--reason", "restore",
                                               "--minutes", "90", "--agent", "hal", "--action", "rds:CreateDBSnapshot"])
    assert r.exit_code == 0, r.output
    assert "https://canopy.dimagi.com/w/dimagi/approvals/41" in r.output
    r = CliRunner().invoke(aws_cli.aws_group, ["request", "--role", "labs-readwrite", "--reason", "x",
                                               "--minutes", "481", "--agent", "hal", "--action", "s3:GetObject"])
    assert r.exit_code != 0


def test_a_request_names_the_actions_it_is_for(monkeypatch):
    """canopy-web refuses one the role can never take before a person is asked, so it has to be told."""
    sent = []
    monkeypatch.setattr(aws_cli.canopy_web, "call", lambda m, p, b=None, **k: sent.append(b) or dict(
        CARD, role_never=["read or write IAM"]))
    ask = ["request", "--role", "labs-readwrite", "--reason", "restore", "--agent", "hal"]
    r = CliRunner().invoke(aws_cli.aws_group, [*ask, "--action", "ssm:SendCommand=labs-jj-web", "--action", "ecs:UpdateService"])
    assert r.exit_code == 0, r.output
    assert sent[-1]["actions"] == [{"action": "ssm:SendCommand", "on": "labs-jj-web"}, {"action": "ecs:UpdateService"}]
    assert "can never: read or write IAM" in r.output
    n = len(sent)
    for wrong in ([], ["--action", "look at the logs"], ["--action", "ssm:*"], ["--whole-role", "--action", "s3:GetObject"]):
        assert CliRunner().invoke(aws_cli.aws_group, [*ask, *wrong]).exit_code != 0
    assert len(sent) == n


def test_a_role_is_handed_back(monkeypatch):
    seen = []
    monkeypatch.setattr(aws_cli.canopy_web, "call", lambda m, p, *a, **k: seen.append((m, p)) or dict(
        CARD, status="revoked", revoked_by="hal"))
    r = CliRunner().invoke(aws_cli.aws_group, ["end", "7", "--agent", "hal"])
    assert r.exit_code == 0 and seen == [("DELETE", "/api/agents/hal/aws-role-requests/7")]
    assert "revoked by hal" in r.output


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


@pytest.mark.parametrize("command", ["credentials", "request", "requests"])
def test_every_agent_option_also_answers_to_slug(command):
    """The `canopy agent` commands call it --slug, so an agent types that here too."""
    (option,) = [p for p in aws_cli.aws_group.commands[command].params if p.name == "agent"]
    assert {"--agent", "--slug"} <= set(option.opts)


def test_requests_takes_the_agent_as_slug(monkeypatch):
    from click.testing import CliRunner

    seen = []
    monkeypatch.setattr(aws_cli.canopy_web, "call", lambda m, p, *a, **k: seen.append((m, p)) or [CARD])
    r = CliRunner().invoke(aws_cli.aws_group, ["requests", "--slug", "hal"])
    assert r.exit_code == 0, r.output
    assert seen[0][1].startswith("/api/agents/hal/aws-role-requests")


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
        if path.endswith("/vouches"):
            raise aws_cli.canopy_web.CanopyError("GET -> 503")
        return _unsealed(lambda *a: dict(GOOD, AccessKeyId="ASIAWEB"))(method, path, body)

    broker.reply = {"error": "nobody this machine trusts has vouched for hal on this runner", "refused": True}
    out = aws_cli.aws_credentials("labs-read", "hal", cache_dir=tmp_path, call=down, socket_path=broker.path)
    assert broker.asked[0]["vouches"] == [] and out["AccessKeyId"] == "ASIAWEB"
    assert "vouched for hal" in capsys.readouterr().err


def test_no_broker_here_asks_canopy_web_for_no_vouches(tmp_path):
    seen = []
    aws_cli.aws_credentials("labs-read", "hal", cache_dir=tmp_path, socket_path=str(tmp_path / "none"),
                            call=_unsealed(lambda m, p, b: seen.append(p) or GOOD))
    assert not any(p.endswith("/vouches") for p in seen)


@pytest.mark.parametrize("reply", [
    {"error": "this runner serves several agents", "refused": True},
    {"error": "this broker does not vend a role named 'labs-read' (it vends: nothing)"},
])
def test_a_broker_that_refuses_this_runner_goes_on_to_canopy_web(tmp_path, broker, reply):
    broker.reply = reply
    web = dict(GOOD, AccessKeyId="ASIAWEB")
    out = aws_cli.aws_credentials("labs-read", "hal", cache_dir=tmp_path,
                                  call=_unsealed(lambda m, p, b: _vouches_only(m, p, b) if p.endswith("/vouches") else web),
                                  socket_path=broker.path)
    assert out["AccessKeyId"] == "ASIAWEB"


def test_a_broker_failure_is_said_not_hidden(tmp_path, broker):
    broker.reply = {"error": "STS AssumeRole answered 403 AccessDenied"}
    with pytest.raises(click.ClickException, match="AccessDenied"):
        aws_cli.aws_credentials("labs-read", "hal", cache_dir=tmp_path, call=_vouches_only, socket_path=broker.path)


@pytest.mark.parametrize("role", ["labs-readwrite", "labs-config"])
def test_a_write_role_never_asks_the_box_broker(tmp_path, broker, role):
    aws_cli.aws_credentials(role, "hal", cache_dir=tmp_path, call=_unsealed(lambda *a: GOOD),
                            socket_path=broker.path)
    assert broker.asked == []


CHARTER = {"statement": "canopy-vault/v1/charter|dimagi|f|jkt|1|arn|o|scope=tree|t", "by_jkt": "jj", "sig": "s"}


def test_the_box_broker_also_gets_the_organisations_fleet_charters(tmp_path, broker):
    def web(method, path, body):
        assert path == "/api/agents/hal/aws-credentials/vouches"
        return {"agent": "hal", "agent_id": "3", "vouches": [VOUCH],
                "charters": [dict(CHARTER, by_email="jj@dimagi.com"), "junk"]}

    aws_cli.aws_credentials("labs-read", "hal", cache_dir=tmp_path, call=web, socket_path=broker.path)
    assert broker.asked[0]["charters"] == [CHARTER]


# ── only a standing role's keys are kept ─────────────────────────────────────────────────────


@pytest.mark.parametrize("grant", [{"grant": 7}, {}])
def test_only_standing_keys_are_kept_on_disk(tmp_path, grant):
    """canopy-web says which grant the keys came under; one that does not say is not taken as standing."""
    asked, no_broker = [], str(tmp_path.parent / "no-broker")
    call = _unsealed(lambda *a: asked.append(a) or dict(GOOD, **grant))
    for _ in range(2):
        out = aws_cli.aws_credentials("labs-readwrite", "eva", cache_dir=tmp_path, call=call, socket_path=no_broker)
        assert "grant" not in out
    assert len(asked) == 2 and list(tmp_path.iterdir()) == []
    call = _unsealed(lambda *a: asked.append(a) or dict(GOOD, grant=None))
    for _ in range(2):
        aws_cli.aws_credentials("labs-read", "eva", cache_dir=tmp_path, call=call, socket_path=no_broker)
    assert len(asked) == 3


def test_a_sealed_grants_session_is_not_kept_on_disk(tmp_path, monkeypatch):
    from orchestrator import aws_sealed

    monkeypatch.setattr(aws_sealed, "fetch", lambda *a, **k: dict(GOOD, grant=7))
    aws_cli.aws_credentials("labs-readwrite", "eva", cache_dir=tmp_path, call=_no_call)
    assert list(tmp_path.iterdir()) == []


def test_a_file_not_marked_standing_is_not_used_and_goes(tmp_path):
    old = tmp_path / "eva--labs-readwrite.json"
    old.write_text(json.dumps(GOOD))
    out = aws_cli.aws_credentials("labs-readwrite", "eva", cache_dir=tmp_path,
                                  call=_unsealed(lambda *a: dict(GOOD, AccessKeyId="ASIANEW", grant=7)))
    assert out["AccessKeyId"] == "ASIANEW" and not old.exists()


def test_an_unmarked_file_goes_when_this_conversation_holds_no_grant(tmp_path):
    old = tmp_path / "eva--labs-readwrite.json"
    old.write_text(json.dumps(GOOD))

    def refuse(method, path, body):
        raise aws_cli.canopy_web.CanopyError(f'{method} {path} -> 403: {{"error": "approval_required"}}')

    with pytest.raises(click.ClickException, match="this conversation"):
        aws_cli.aws_credentials("labs-readwrite", "eva", cache_dir=tmp_path, call=refuse)
    assert not old.exists()


# ── keys limited to the actions a request names ──────────────────────────────────────────────


def test_the_request_says_what_its_keys_can_do(monkeypatch):
    sent = []
    limits = [{"action": "ssm:SendCommand", "says": "ssm:SendCommand, only on i-0abc"}]
    monkeypatch.setattr(aws_cli.canopy_web, "call", lambda m, p, b=None, **k: sent.append(b) or dict(
        CARD, limits=limits, keys_can="AWS refuses every other call. Make a new request."))
    ask = ["request", "--role", "labs-readwrite", "--reason", "restore", "--agent", "hal"]
    r = CliRunner().invoke(aws_cli.aws_group, [*ask, "--action", "ssm:SendCommand=i-0abc"])
    assert r.exit_code == 0 and "only on i-0abc" in r.output and "AWS refuses every other call" in r.output
    r = CliRunner().invoke(aws_cli.aws_group, [*ask, "--whole-role"])
    assert r.exit_code == 0 and "actions" not in sent[-1]
    assert "only ssm:SendCommand" in aws_cli.describe_request(dict(CARD, limits=limits))


@pytest.mark.parametrize("answered", [7, None, 8])
def test_keys_of_a_named_grant_are_that_grants_or_none(tmp_path, answered):
    """A canopy-web that predates `grant` would hand out another grant's keys."""
    kept = tmp_path / "eva--labs-readwrite.json"
    kept.write_text(json.dumps(dict(GOOD, Standing=True, AccessKeyId="ASIASTANDING")))
    asked = []
    call = _unsealed(lambda m, p, body: asked.append(body) or dict(GOOD, grant=answered))
    go = lambda: aws_cli.aws_credentials("labs-readwrite", "eva", cache_dir=tmp_path, call=call, grant=7)  # noqa: E731
    if answered == 7:
        assert go()["AccessKeyId"] == GOOD["AccessKeyId"]
    else:
        with pytest.raises(click.ClickException, match="did not give the keys of grant #7"):
            go()
    assert asked[-1] == {"role": "labs-readwrite", "grant": 7}
    assert "ASIASTANDING" in kept.read_text()


ASK = ["request", "--role", "labs-readwrite", "--reason", "restore", "--agent", "hal"]


def test_what_a_call_usually_needs_is_said_before_anybody_is_asked(monkeypatch):
    sent = []
    long = "nobody was asked: often needed too, and not listed: " + "x" * 900 + " iam:PassRole. Ask again with --as-listed"

    def web(m, p, body=None, **k):
        sent.append(body)
        if body.get("advise_first"):
            raise aws_cli.canopy_web.CanopyError(f"{m} {p} -> 422: "
                                                 + aws_cli.canopy_web.said(json.dumps({"detail": long, "error": "also_needs"})))
        return CARD
    monkeypatch.setattr(aws_cli.canopy_web, "call", web)
    r = CliRunner().invoke(aws_cli.aws_group, [*ASK, "--action", "ecs:RunTask"])
    assert r.exit_code != 0 and "iam:PassRole" in r.output and "--as-listed" in r.output and len(sent) == 1
    r = CliRunner().invoke(aws_cli.aws_group, [*ASK, "--action", "ecs:RunTask", "--as-listed"])
    assert r.exit_code == 0 and "advise_first" not in sent[-1]
    CliRunner().invoke(aws_cli.aws_group, [*ASK, "--whole-role"])
    assert "advise_first" not in sent[-1]


def test_a_canopy_web_that_predates_the_new_fields_is_asked_without_them(monkeypatch):
    """Its own words for a field it does not know."""
    sent = []

    def web(m, p, body=None, **k):
        sent.append(body)
        if extra := [each for each in body if each in ("stack_has_role", "advise_first")]:
            raise aws_cli.canopy_web.CanopyError(f"{m} {p} -> 422: " + json.dumps({"detail": [
                {"type": "extra_forbidden", "loc": ["body", "payload", each]} for each in extra]}))
        return CARD
    monkeypatch.setattr(aws_cli.canopy_web, "call", web)
    r = CliRunner().invoke(aws_cli.aws_group, [*ASK, "--action", "cloudformation:UpdateStack=labs-web", "--stack-has-role"])
    assert r.exit_code == 0 and "approvals/41" in r.output, r.output
    assert sent[0]["stack_has_role"] is True and len(sent) == 2
    assert sent[1]["actions"] == [{"action": "cloudformation:UpdateStack", "on": "labs-web"}]


def test_a_refusal_is_shown_whole_and_a_proxys_page_is_not():
    assert len(aws_cli.canopy_web.said('{"detail": "' + "x" * 1500)) > 1500
    assert len(aws_cli.canopy_web.said("<html>" + "x" * 1500)) == 400


def test_requests_says_where_a_standing_role_is_seen(monkeypatch):
    """A role held for good is no request, so an empty list read as "no access"."""
    for rows in ([], [{"id": 1}]):
        monkeypatch.setattr(aws_cli.canopy_web, "call", lambda *a, **k: rows)
        monkeypatch.setattr(aws_cli, "describe_request", lambda card: "one request")
        r = CliRunner().invoke(aws_cli.aws_group, ["requests", "--agent", "hal"])
        assert r.exit_code == 0 and "aws sts get-caller-identity --profile labs-read" in r.output
        assert "canopy aws profile --role labs-read" in r.output
        r = CliRunner().invoke(aws_cli.aws_group, ["requests", "--agent", "hal", "--json"])
        assert json.loads(r.output) == rows


def test_many_sessions_starting_at_once_add_one_profile(tmp_path):
    """Two sections of one name stop the AWS CLI from reading the file at all."""
    pytest.importorskip("fcntl")
    cfg, go = tmp_path / "config", tmp_path / "go"
    code = ("import pathlib, sys, time\nfrom orchestrator import aws_cli\nread = pathlib.Path.read_text\n"
            "def slow(self, *a, **k):\n    t = read(self, *a, **k)\n    time.sleep(0.2)\n    return t\n"
            "pathlib.Path.read_text = slow\n"
            f"while not pathlib.Path({str(go)!r}).exists(): time.sleep(0.01)\n"
            f"aws_cli.write_profile('labs-read', pathlib.Path({str(cfg)!r}))\n")
    cfg.write_text("[default]\n")
    env = {**os.environ, "PYTHONPATH": str(Path(aws_cli.__file__).parents[1])}
    runs = [subprocess.Popen([sys.executable, "-c", code], env=env) for _ in range(3)]
    time.sleep(1.5)
    go.touch()
    assert [r.wait(30) for r in runs] == [0, 0, 0]
    assert cfg.read_text().count("[profile labs-read]") == 1
