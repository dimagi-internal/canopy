"""`canopy aws login` — get an AWS SSO session approved from the owner's phone.

An agent turn that hits an expired AWS SSO session does not need a person at a
terminal on the box running `aws sso login --profile labs`. This runs the
real CLI in its device-code form instead:

    canopy aws login --profile labs --reason "confirm the 5xx cause in /ecs/labs-jj-canopy-web"

`--reason` is required. The alert reads "<Agent> needs AWS sign-in (labs)" /
"On <runner>: <reason>", so the owner can decide from the lock screen without
opening the session to find out what the approval is for.

`aws sso login --use-device-code --no-browser` prints a URL with the code
already filled in and then waits. This command sends that URL to canopy-web
(`POST /api/harness/runners/<id>/sign-in-request`), which pushes it to the
runner owner's phone and lists it on their supervisor feed, for a phone that
never shows the push. The owner taps it, approves on the AWS page, and the CLI
here finishes by itself. This command then confirms the session with
`aws sts get-caller-identity` and reports the outcome back
(`.../sign-in-requests/<id>/result`), which takes it off the feed.

It speaks AS THE RUNNER, and not as the agent. That is the only identity
canopy-web lets put an approval in front of the runner's owner. An approved
device code grants AWS access to whoever started it, so being able to send one
must already mean being the owner.

"As the runner" means the credential the live runner itself signs in with: the
hour-long runner token its approved device key buys (`runner_session`, cached in
`~/.canopy/runner-session.json`). Only a box with no device key falls back to
the legacy `token` in `~/.canopy/runner.json`. A paired laptop keeps that field
EMPTY, and an empty token falls through to whatever PAT the session held
(the agent's), which owns no runner: canopy-web answers 404 "runner not found"
for a runner that is online, so that case is handled first.

It always prints the link too, pushed or not: a push can land on a phone nobody is
looking at, and the link works from any browser, so the caller puts it in front of
the person in the chat as well. A timeout names the last step reached. Whether a
pushed link was opened is not visible from here.

It blocks for up to `--timeout` seconds (default 600, AWS's own code lifetime).
From an agent's Bash tool, run it in the background and pass the link on as soon as it
prints: a foreground call shows its output only when it ends. A one-shot runner turn has
no background, so there it is a foreground call with a 10-minute timeout, and the push
and the feed carry the link.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
from pathlib import Path
from typing import Callable, Optional

import click

from orchestrator import canopy_web

RUNNER_CONFIG_ENV = "CANOPY_RUNNER_CONFIG"
DEFAULT_RUNNER_CONFIG = Path.home() / ".canopy" / "runner.json"
# The line `aws sso login --use-device-code` prints with the code already in it.
# Two shapes: the older portal URL carries `user_code=`; the newer
# `signin.aws/platform/authorize` URL carries the code inside `request_uri=`. A bare
# portal URL with neither has no code in it and must not be picked.
_DEVICE_URL = re.compile(r"(https://\S*[?&](?:user_code|request_uri)=\S+)")
# How much of the CLI's output a failed login quotes back: the tail is where its error is.
_SEEN_LINES = 12


def parse_device_url(line: str) -> str:
    m = _DEVICE_URL.search(line or "")
    return m.group(1) if m else ""


def load_runner_config(path: Optional[Path] = None) -> Optional[dict]:
    """`{base_url, token, runner_id}` from the runner's own config, or None.

    `token` may be `@<file>`, which is how canopy-runner stores it
    (canopy_runner/config.py), or "" on a box that signs in with its device key.
    """
    path = path or Path(os.environ.get(RUNNER_CONFIG_ENV) or DEFAULT_RUNNER_CONFIG)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        token = str(raw.get("token") or "").strip()
        if token.startswith("@"):
            token = Path(token[1:]).expanduser().read_text(encoding="utf-8").strip()
        return {"base_url": str(raw["base_url"]).rstrip("/"), "token": token,
                "runner_id": str(raw["runner_id"])}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def runner_credential(config: Optional[dict] = None, *,
                      session_token: Optional[Callable[[str], str]] = None,
                      key_runner_id: Optional[Callable[[], str]] = None,
                      ) -> tuple[Optional[dict], str]:
    """`({base_url, token, runner_id, source}, "")`, or `(None, why)`.

    The token is the one the live runner uses: its device key's runner token
    (`source` "runner-session"). Only when the box has none does the legacy
    runner.json token stand in (`source` "runner.json"). Never an empty token,
    which `canopy_web.call` would replace with the session's own PAT.
    """
    if session_token is None:
        from orchestrator import runner_session

        session_token = runner_session.token
    if key_runner_id is None:
        def key_runner_id() -> str:
            from orchestrator import device_key

            return str(device_key.read_status().get("runner") or "").strip()

    cfg = config if config is not None else load_runner_config()
    runner_id = (cfg or {}).get("runner_id") or key_runner_id()
    if not runner_id:
        return None, ("this box is no canopy runner (no ~/.canopy/runner.json and no "
                      "device key registered for a runner)")
    base_url = (cfg or {}).get("base_url") or canopy_web.resolve_base_url(None)
    try:
        tok = session_token(base_url)
    except Exception:  # noqa: BLE001 — runner_session.token never raises; a stub might
        tok = ""
    if tok:
        return {"base_url": base_url, "token": tok, "runner_id": runner_id,
                "source": "runner-session"}, ""
    legacy = (cfg or {}).get("token") or ""
    if legacy:
        return {"base_url": base_url, "token": legacy, "runner_id": runner_id,
                "source": "runner.json"}, ""
    return None, (f"no runner credential for runner {runner_id}: its device key bought no "
                  "runner token (is the key approved? `canopy vault device --refresh` shows its status) "
                  "and ~/.canopy/runner.json has no legacy token")


def explain_push_error(exc: Exception, cfg: dict) -> str:
    """What to do about a refused push, in one line. A 404 on the runner's own
    route means the credential is not the runner owner's, not that the runner
    is gone."""
    text = str(exc)
    if "-> 404" in text and "runner not found" in text:
        return (f"canopy-web answered 404 \"runner not found\" for runner {cfg['runner_id']} "
                f"using the {cfg.get('source', 'runner')} credential: that token does not "
                f"belong to the runner's owner on {cfg['base_url']}. Check the runner is not "
                "retired, then check its device key (`canopy vault device --refresh`; on a "
                "box without one, re-pair the runner)")
    if "-> 401" in text:
        return (f"canopy-web refused the {cfg.get('source', 'runner')} credential (401): "
                f"{text[:200]}. Check the device key with `canopy vault device --refresh`")
    return text


def push_sign_in_request(cfg: dict, *, url: str, label: str, requested_by: str, reason: str,
                         call: Callable = canopy_web.call) -> tuple[int, str]:
    """(devices reached, the stored request's id). The id is "" from a
    canopy-web that stores nothing. Raises CanopyError when canopy-web refused
    or was unreachable."""
    if not cfg.get("token"):
        # canopy_web.call reads "" as "no token given" and sends the session's own
        # PAT, which owns no runner: a 404 that looks like the runner is gone.
        raise canopy_web.CanopyError("no runner token to sign the request with")
    out = call("POST", f"/api/harness/runners/{cfg['runner_id']}/sign-in-request",
               {"provider": "aws", "url": url, "label": label, "requested_by": requested_by,
                "reason": reason},
               base_url=cfg["base_url"], token=cfg["token"])
    return int(out.get("sent", 0)), str(out.get("id") or "")


def report_sign_in_result(cfg: dict, request_id: str, outcome: str,
                          call: Optional[Callable] = None) -> None:
    """Tell canopy-web how the sign-in ended ("approved", "failed", "expired"),
    so the owner's feed stops offering the link. Best effort: a report that
    does not land leaves a row that expires with its code anyway."""
    if not request_id:
        return
    if cfg.get("source") == "runner-session" and call is None:
        # The login waits up to 10 minutes: report with a token that is fresh now.
        cfg = runner_credential()[0] or cfg
    call = call or canopy_web.call
    try:
        call("POST", f"/api/harness/runners/{cfg['runner_id']}/sign-in-requests/{request_id}/result",
             {"outcome": outcome}, base_url=cfg["base_url"], token=cfg["token"])
    except canopy_web.CanopyError as exc:
        click.echo(f"(could not report the sign-in outcome to canopy-web: {exc})", err=True)


def caller_identity(profile: str) -> str:
    """The signed-in ARN, or "" when the profile has no live session."""
    try:
        r = subprocess.run(["aws", "sts", "get-caller-identity", "--profile", profile,
                            "--output", "json"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if r.returncode != 0:
        return ""
    try:
        return str(json.loads(r.stdout).get("Arn", ""))
    except ValueError:
        return ""


def _read_device_url(proc: subprocess.Popen, found: threading.Event, box: list,
                     seen: Optional[list] = None) -> None:
    """Drain the CLI's output (so it can never block on a full pipe), keeping the
    first device URL it prints. Until a URL turns up, every non-blank line also
    goes into ``seen`` (at most ``_SEEN_LINES``), so a login that never gets one
    can say what the CLI printed instead of guessing at a cause."""
    assert proc.stdout is not None
    for line in proc.stdout:
        if not box:
            if seen is not None and line.strip():
                seen.append(line.rstrip())
                del seen[:-_SEEN_LINES]
            url = parse_device_url(line)
            if url:
                box.append(url)
                found.set()
    found.set()  # the CLI exited without printing one: stop waiting for it


@click.group("aws")
def aws_group():
    """AWS sessions an agent can get approved without a terminal."""


@aws_group.command("login")
@click.option("--profile", default="labs", show_default=True, help="AWS profile to sign in.")
@click.option("--reason", required=True,
              help="Why AWS is needed, in one specific line. Shown on the owner's lock screen.")
@click.option("--requested-by", default="",
              help="Who is waiting on it, shown in the notification. Default: this agent's name.")
@click.option("--timeout", default=600, show_default=True, type=int,
              help="Seconds to wait for the approval.")
@click.option("--force", is_flag=True, help="Sign in again even if the session is live.")
def login_cmd(profile: str, reason: str, requested_by: str, timeout: int, force: bool):
    """Push an AWS SSO approval to the runner owner's phone and wait for it."""
    reason = " ".join(reason.split())
    if not reason:
        raise click.UsageError("--reason must say what AWS is needed for; the owner reads it to decide.")
    if not force:
        arn = caller_identity(profile)
        if arn:
            click.echo(f"aws/{profile}: already signed in as {arn}")
            return

    proc = subprocess.Popen(
        ["aws", "sso", "login", "--profile", profile, "--use-device-code", "--no-browser"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    found, box, seen = threading.Event(), [], []
    threading.Thread(target=_read_device_url, args=(proc, found, box, seen), daemon=True).start()
    found.wait(timeout=60)
    if not box:
        exited = proc.poll()
        proc.kill()
        said = ("\n".join(f"  | {line}" for line in seen) if seen else "  (it printed nothing)")
        how = (f"exited {exited}" if exited is not None
               else "was still running after 60s")
        raise click.ClickException(
            f"`aws sso login --use-device-code` {how} without printing an approval URL. "
            f"What it printed:\n{said}\n"
            "If that does not name the cause: is this profile "
            "an IAM Identity Center (SSO) profile, and is the AWS CLI v2.22 or newer?")
    url = box[0]

    who = requested_by or canopy_web.agent_context_slug().capitalize() or "An agent"
    cfg, why = runner_credential()
    sent, request_id = 0, ""
    if cfg is not None:
        try:
            sent, request_id = push_sign_in_request(cfg, url=url, label=profile, requested_by=who,
                                                    reason=reason)
        except canopy_web.CanopyError as exc:
            if "-> 401" in str(exc) and cfg.get("source") == "runner-session":
                from orchestrator import runner_session

                runner_session.forget()  # refused early: the next call buys a fresh one
            why = explain_push_error(exc, cfg)
    feed = " It is on the owner's supervisor feed." if request_id else ""
    if sent:
        reached = (f"the approval was pushed to the runner owner's phone "
                   f"({sent} device{'s' if sent != 1 else ''})")
    else:
        reached = f"the approval could not be pushed ({why or 'no device has notifications on'})"
    click.echo(f"aws/{profile}: {reached}.{feed}\n"
               f"Give this link to the person who signs in, in the chat too. It works from any browser:\n"
               f"  {url}\n"
               f"Waiting up to {timeout}s…")

    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        report_sign_in_result(cfg, request_id, "expired")
        raise click.ClickException(f"aws/{profile}: not approved within {timeout}s. The link has expired. "
                                   f"Last step reached: {reached}; nobody finished the AWS page. "
                                   "Before asking again, check the person is there to open it.")
    arn = caller_identity(profile) if rc == 0 else ""
    if not arn:
        report_sign_in_result(cfg, request_id, "failed")
        raise click.ClickException(f"aws/{profile}: sign-in did not complete (aws exited {rc}).")
    report_sign_in_result(cfg, request_id, "approved")
    click.echo(f"aws/{profile}: signed in as {arn}")


# ──────────────────────────────────────────────────────────────────────────────
# `canopy aws credentials` — at most an hour of a NAMED role, with no SSO
# ──────────────────────────────────────────────────────────────────────────────
#
# For the AWS CLI's `credential_process`, never for a person or a transcript:
#
#     [profile labs-read]
#     credential_process = canopy aws credentials --role labs-read
#     region = us-east-1
#
# Agents get named roles; people keep the `labs` SSO profile. Every role is FENCED: an
# agent gets one only while it holds a grant a person approved, unless canopy-web lists it
# as standing for that role (settings.CANOPY_AWS_ROLE_AGENTS: Ada and Hal for labs-read,
# for devops). `canopy aws request --role <name> --action <service:Action> --reason "..."` files the request and
# prints the approval page, where an owner of the agent's workspace approves it with a
# passkey; `canopy aws requests` lists them. Without a live grant canopy-web answers 403
# `approval_required`, and `canopy aws credentials` says how to ask.
#
# * `labs-read` (old name `labs-observe`, still accepted) is connect-labs'
#   `labs-jj-observe-readonly`: AWS ReadOnlyAccess (raw logs, objects, task definitions,
#   CloudTrail) with denies on secret values, KMS decrypt and exec.
# * `labs-readwrite` (`labs-jj-agent-readwrite`) is the `labs` SSO profile cleaned up:
#   AdministratorAccess minus guardrails (no org/SSO/IAM-user changes, no edits to the
#   access roles, no audit tampering, production DB and backups not deletable).
# * `labs-config` (`labs-jj-agent-config`): create and update labs app secrets, never read one.
#
# Three sources, in order:
# 1. This machine's root-owned broker (canopy-web `runner/ec2/aws_broker.py`), for labs-read on
#    a cloud runner that serves one agent: the kernel tells it which agent asks. On any other
#    runner it refuses, and the next source is asked.
# 2. The agent's SEALED source (`orchestrator/aws_sealed.py`): the session an approver's browser
#    made and sealed to this machine, or, for a standing agent, the role's own key sealed to
#    this machine, with which it asks STS itself. canopy-web carries only ciphertext. A turn that
#    cannot use the machine's key has this machine's broker open the approved session for it.
# 3. When canopy-web has nothing sealed for the role, canopy-web itself,
#    `POST /api/agents/<slug>/aws-credentials`, as this agent's own login (canopy-web's task role
#    assumes the role). A source that predates `labs-read` refuses the name; the request is then
#    repeated as `labs-observe` (same IAM role).
#
# The session is stamped with the agent, so CloudTrail says who made each
# call. Keys of a role the agent STANDS for are cached (0600) until 5 minutes before they expire,
# because the AWS CLI runs credential_process on every invocation. Keys that came under a grant a
# person approved are never written down: the grant is one conversation's, canopy-web decides whose
# on every call, and this cache is every conversation's of the agent on this machine.

AWS_CREDENTIALS_CACHE = Path.home() / ".canopy" / "aws-credentials"
CREDENTIALS_MIN_LIFE = 300
AWS_BROKER_SOCKET = "/run/canopy-aws/sock"
#: The only roles a box broker makes a session of. A write role needs a person's approval, which it cannot check.
BROKER_ROLES = frozenset({"labs-read", "labs-observe"})
#: The roles a profile can be written for, and the region each lives in.
KNOWN_ROLES = {"labs-read": "us-east-1", "labs-readwrite": "us-east-1",
               "labs-config": "us-east-1", "labs-observe": "us-east-1"}
#: Older names a source may know a role by (same IAM role), tried when it refuses the new one.
ROLE_FALLBACKS = {"labs-read": ("labs-observe",)}
_PROCESS_KEYS = ("Version", "AccessKeyId", "SecretAccessKey", "SessionToken", "Expiration")


def _expires_at(expiration: str) -> float:
    import calendar
    import time

    try:
        return float(calendar.timegm(time.strptime(str(expiration)[:19], "%Y-%m-%dT%H:%M:%S")))
    except (TypeError, ValueError):
        return 0.0


def _process_json(doc: dict) -> dict:
    out = {k: doc[k] for k in _PROCESS_KEYS if k in doc}
    out["Version"] = 1
    missing = [k for k in _PROCESS_KEYS if not out.get(k)]
    if missing:
        raise click.ClickException(f"the credential source returned no {', '.join(missing)}")
    return out


def from_canopy_web(role: str, agent: str, call: Callable = canopy_web.call, grant: Optional[int] = None) -> dict:
    if not agent:
        raise click.ClickException(
            "no agent: canopy vends AWS roles to an agent (run inside an agent's session, "
            "or pass --agent <slug>)")
    try:
        doc = call("POST", f"/api/agents/{agent}/aws-credentials",
                   {"role": role, **({"grant": grant} if grant is not None else {})})
    except canopy_web.CanopyError as exc:
        if "approval_required" in str(exc):
            from orchestrator import aws_sealed

            raise aws_sealed.needs_approval(role, agent, grant) from None
        raise click.ClickException(f"canopy-web refused AWS role {role} for {agent}: {exc}")
    if grant is not None:
        from orchestrator import aws_sealed

        aws_sealed.check_grant(role, grant, doc)
    return doc


def _with_fallbacks(role: str, ask: Callable[[str], Optional[dict]]) -> Optional[dict]:
    """`ask(role)`; when the source refuses the name, ask again by each older name."""
    try:
        return ask(role)
    except click.ClickException as first:
        for older in ROLE_FALLBACKS.get(role, ()):
            try:
                return ask(older)
            except click.ClickException:
                continue
        raise first


def broker_proofs(agent: str, call: Callable = canopy_web.call) -> dict:
    """The people's signed vouches for the machines that run `agent`, and their fleet charters
    for its organisation (canopy-web's `GET /api/agents/{slug}/aws-credentials/vouches`), for
    the box's broker to verify itself. Public signatures over public keys; empty lists when
    canopy-web cannot say."""
    try:
        doc = call("GET", f"/api/agents/{agent}/aws-credentials/vouches", None)
    except Exception:  # noqa: BLE001 — no vouches: the broker refuses and says why
        doc = {}

    def rows(name: str, keys: tuple) -> list:
        got = doc.get(name) if isinstance(doc, dict) else None
        return [{k: str(v.get(k) or "") for k in keys}
                for v in (got if isinstance(got, list) else []) if isinstance(v, dict)]

    return {"vouches": rows("vouches", ("key_jkt", "by_jkt", "sig")),
            "charters": rows("charters", ("statement", "by_jkt", "sig"))}


def broker_vouches(agent: str, call: Callable = canopy_web.call) -> list:
    """Just the vouches of `broker_proofs`."""
    return broker_proofs(agent, call)["vouches"]


def from_broker(role: str, agent: str, socket_path: str, call: Callable = canopy_web.call) -> Optional[dict]:
    """The machine's own broker's answer, or None when there is none here or it refuses this
    runner. Raises when it would serve this agent but AWS or the broker failed. The broker
    also needs a person's vouch for this runner's key, which it verifies itself."""
    import socket
    import sys

    if not os.path.exists(socket_path):
        return None
    request = {"role": role, "agent": agent, **broker_proofs(agent, call)}
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(30)
            s.connect(socket_path)
            s.sendall((json.dumps(request) + "\n").encode())
            with s.makefile("rb") as reply:
                doc = json.loads(reply.readline() or b"{}")
    except (OSError, ValueError):
        return None   # nobody serving it: ask the next source
    if isinstance(doc, dict) and doc.get("refused") and "vouched" in str(doc.get("error") or ""):
        print(f"canopy aws: this machine's AWS broker refused: {doc['error']}", file=sys.stderr)
    if not isinstance(doc, dict) or doc.get("refused") or not doc:
        return None
    error = str(doc.get("error") or "")
    if "does not vend" in error:
        return None   # a broker that predates `refused`
    if error:
        raise click.ClickException(f"this machine's AWS broker failed: {error}")
    return doc


def aws_credentials(role: str, agent: str, *, socket_path: str = AWS_BROKER_SOCKET, cache_dir: Optional[Path] = None,
                    now: Optional[float] = None, call: Callable = canopy_web.call, grant: Optional[int] = None) -> dict:
    """credential_process JSON for `role` as `agent`: cached, else this machine's broker, else canopy-web.
    `grant`: only that approved request's keys, from canopy-web.

    Only a STANDING role's keys are cached: a source says so (the box broker vends nothing else; a sealed role key;
    canopy-web's `grant: null`), and a source that does not say is not taken as standing."""
    import time

    now = time.time() if now is None else now
    cache_dir = cache_dir or AWS_CREDENTIALS_CACHE
    cached_path = cache_dir / f"{agent or 'unknown'}--{role}.json"
    if grant is not None:
        from orchestrator import aws_sealed

        # Never a standing role's keys, and never kept.
        doc = aws_sealed.fetch(role, agent, call, socket_path=socket_path, grant=grant) if agent else None
        return _process_json(doc if doc is not None else from_canopy_web(role, agent, call=call, grant=grant))
    try:
        cached = json.loads(cached_path.read_text(encoding="utf-8"))
        if cached.get("Standing") is not True:
            cached_path.unlink()   # not marked as a standing role's
        elif _expires_at(cached.get("Expiration", "")) - now > CREDENTIALS_MIN_LIFE:
            return _process_json(cached)
    except (OSError, ValueError, click.ClickException):
        pass
    from orchestrator import aws_sealed

    doc = from_broker(role, agent, socket_path, call) if agent and role in BROKER_ROLES else None
    standing = doc is not None
    if doc is None and agent:
        doc = aws_sealed.fetch(role, agent, call, socket_path=socket_path)
    if doc is None:
        doc = _with_fallbacks(role, lambda name: from_canopy_web(name, agent, call=call))
    out = _process_json(doc)
    if not standing and doc.get("grant", "unsaid") is not None:
        return out
    cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(cached_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({**out, "Standing": True}, fh)
    return out


@aws_group.command("credentials")
@click.option("--role", required=True, help="The named role: labs-read, labs-readwrite or labs-config.")
@click.option("--agent", "--slug", "agent", default="", help="Which agent is asking. Default: this session's agent.")
@click.option("--grant", type=int, default=None, envvar="CANOPY_AWS_GRANT",
              help="Only this request's keys (its number in `canopy aws requests`), when you hold several for one role. "
                   "Default: the whole-role grant if you hold one, else the one approved last.")
def credentials_cmd(role: str, agent: str, grant: Optional[int]):
    """credential_process JSON for a named role (for the AWS CLI, not people).

    Put it in a profile with `canopy aws profile --role labs-read`, then use
    `aws ... --profile labs-read` (once a person approved `canopy aws request`, unless
    the agent is standing for the role). Holding two grants for one role:
    `CANOPY_AWS_GRANT=<number> aws ... --profile <role>` uses that one.
    Run directly, it prints live AWS keys."""
    agent = agent or canopy_web.agent_context_slug()
    click.echo(json.dumps(aws_credentials(role, agent, grant=grant)))


def profile_block(role: str) -> str:
    region = KNOWN_ROLES[role]
    return (f"[profile {role}]\ncredential_process = canopy aws credentials --role {role}\n"
            f"region = {region}\n")


def write_profile(role: str, config_path: Optional[Path] = None) -> bool:
    """Add `[profile <role>]` to ~/.aws/config unless a profile of that name exists.
    Returns whether it wrote. Never edits an existing profile."""
    config_path = config_path or Path(os.environ.get("AWS_CONFIG_FILE") or Path.home() / ".aws" / "config")
    has_it = re.compile(rf"^\[profile {re.escape(role)}\]\s*$", re.M)
    try:
        if has_it.search(config_path.read_text(encoding="utf-8")):
            return False                    # asked first, so a file that may only be read is no error
    except OSError:
        pass
    config_path.parent.mkdir(parents=True, exist_ok=True)
    # Sessions start together and each adds this. The AWS CLI reads nothing from a file that names a profile twice.
    with open(config_path, "a", encoding="utf-8") as fh:
        try:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX)
        except (ImportError, OSError):      # Windows, or a file system without locks
            pass
        text = config_path.read_text(encoding="utf-8")
        if has_it.search(text):
            return False
        sep = "" if not text or text.endswith("\n\n") else ("\n" if text.endswith("\n") else "\n\n")
        fh.write(sep + profile_block(role))
    return True


@aws_group.command("profile")
@click.option("--role", required=True, type=click.Choice(sorted(KNOWN_ROLES)),
              help="The named role to write a profile for.")
def profile_cmd(role: str):
    """Add an AWS CLI profile that gets its keys from `canopy aws credentials` (idempotent)."""
    wrote = write_profile(role)
    click.echo(f"aws/{role}: {'added' if wrote else 'already in'} ~/.aws/config — "
               f"use `aws ... --profile {role}`")


def parse_action(text: str) -> dict:
    """`ecs:UpdateService=<ARN>` as canopy-web takes it."""
    action, _, on = text.strip().partition("=")
    if not re.fullmatch(r"[A-Za-z0-9-]+:[A-Za-z0-9]+", action):
        raise click.UsageError(f"--action {text!r}: one AWS action by its exact name, and what on when you know it, "
                               "e.g. --action ec2:StopInstances=i-0abc1234def567890")
    return {"action": action, **({"on": on.strip()} if on.strip() else {})}


def request_role(role: str, reason: str, minutes: int, agent: str, call: Optional[Callable] = None,
                 delivery: str = "auto", socket_path: str = AWS_BROKER_SOCKET, actions: tuple = (),
                 long_running: bool = False, stack_has_role: bool = False, advise_first: bool = False) -> dict:
    """File a request for a fenced role (`POST /api/agents/<slug>/aws-role-requests`); the request's card.

    `actions`: the only AWS calls the keys may make, each `service:Action` or `service:Action=<ARN>`; none asks for the
    whole role. canopy-web refuses one the role can never take, before a person is asked.

    `stack_has_role`: the CloudFormation stack to change has its own service role. `advise_first`: refuse, asking nobody,
    when the named calls usually need something not listed. A canopy-web that predates these is asked without them.

    `long_running`: one step of the work runs past an hour, so each set of keys may last up to 2 hours. The approver
    reads it. Sealed delivery only: AWS ends keys canopy-web makes itself after an hour.

    `delivery`: `sealed` (the approver's browser makes the keys and seals them to this machine, so
    canopy-web never holds them), `custodial` (canopy-web makes them), or `auto`: sealed when the
    role has a sealed key, else custodial. A session that could not open a sealed grant never asks
    for one: a person's approval would be wasted."""
    from orchestrator import aws_sealed

    call = call or canopy_web.call
    reason = " ".join((reason or "").split())
    if not reason:
        raise click.UsageError("--reason must say why the agent needs the role now; the approver reads it.")
    if not agent:
        raise click.ClickException("no agent: run inside an agent's session, or pass --agent <slug>")
    if long_running and delivery == "custodial":
        raise click.UsageError("--long-running needs sealed delivery")
    if long_running:
        delivery = "sealed"

    def ask(how: str) -> dict:
        body = {"role": role, "reason": reason, "minutes": minutes, **({"long_running": True} if long_running else {}),
                **({"actions": [parse_action(a) for a in actions]} if actions else {})}
        if how != "custodial":
            body["delivery"] = how
        newer = {**({"stack_has_role": True} if stack_has_role else {}), **({"advise_first": True} if advise_first else {})}
        try:
            return call("POST", f"/api/agents/{agent}/aws-role-requests", {**body, **newer})
        except canopy_web.CanopyError as exc:
            # A canopy-web that predates a field refuses the whole request, and has nothing to say about it.
            if not newer or "-> 422" not in str(exc) or "extra_forbidden" not in str(exc):
                raise
            return call("POST", f"/api/agents/{agent}/aws-role-requests", body)

    closed = "" if delivery == "custodial" else aws_sealed.cannot_open_here(role, agent, socket_path)
    if closed and delivery == "sealed":
        raise click.ClickException(f"not asked: {closed}. Ask from a session on another machine.")
    try:
        if closed:
            try:
                return ask("custodial")
            except canopy_web.CanopyError as exc:
                if "sealed" not in str(exc):
                    raise
                raise click.ClickException(
                    f"not asked: AWS role {role} comes only sealed here ({exc}), and {closed}. "
                    "Ask from a session on another machine.") from None
        if delivery != "auto":
            return ask(delivery)
        try:
            return ask("sealed")
        except canopy_web.CanopyError as exc:
            # No sealed key for the role yet, or a canopy-web that predates sealed delivery.
            if "-> 422" not in str(exc) or ("sealed key" not in str(exc) and "delivery" not in str(exc)):
                raise
            return ask("custodial")
    except canopy_web.CanopyError as exc:
        raise click.ClickException(f"canopy-web refused the request for AWS role {role} for {agent}: {exc}")


def describe_request(card: dict) -> str:
    """One line for a request: id, role, status, duration, and the approval page or the grant's end."""
    status = card.get("status", "")
    line = f"#{card.get('id')} {card.get('role')} {status} ({card.get('minutes')} min)"
    if status == "pending" and card.get("approval_url"):
        line += f" — approve: {card['approval_url']}"
    elif status == "approved" and card.get("expires_at"):
        line += f" — until {card['expires_at']} (approved by {card.get('approved_by') or '?'})"
    if card.get("limits"):
        line += " — only " + ", ".join(dict.fromkeys(each["action"] for each in card["limits"]))
    reason = card.get("reason") or ""
    return line + (f" — {reason}" if reason else "")


@aws_group.command("request")
@click.option("--role", required=True, help="The fenced role to ask for, e.g. labs-readwrite or labs-config.")
@click.option("--reason", required=True, help="Why the agent needs it now, in one specific line. The approver reads it.")
@click.option("--minutes", default=60, show_default=True, type=click.IntRange(15, 480),
              help="How long the grant lasts once approved.")
@click.option("--agent", "--slug", "agent", default="", help="Which agent is asking. Default: this session's agent.")
@click.option("--delivery", default="auto", show_default=True, type=click.Choice(["auto", "sealed", "custodial"]),
              help="sealed: the approver's browser makes the keys and seals them to this machine (canopy-web never "
                   "holds them); custodial: canopy-web makes them; auto: sealed when the role has a sealed key.")
@click.option("--long-running", is_flag=True,
              help="Only when ONE step of the work runs past an hour (a restore, a large deploy): each set of keys then "
                   "lasts up to 2 hours instead of 1. The approver sees it. Ask with --minutes to match.")
@click.option("--action", "actions", multiple=True, metavar="SERVICE:ACTION[=ARN]",
              help="An AWS action you will call, and the ARN (or EC2 instance id) it is for, e.g. "
                   "ec2:StopInstances=i-0abc1234def567890. Repeat for each, reads included: the keys can make ONLY these "
                   "calls, and AWS refuses the rest until a new request is approved. Give several ARNs with commas. A name "
                   "instead of an ARN limits the action but not what it is used on. One the role can never take is refused "
                   "before anybody is asked.")
@click.option("--whole-role", is_flag=True,
              help="Instead of --action: keys that can do everything the role can. The approver is told nothing limits them.")
@click.option("--stack-has-role", is_flag=True,
              help="The CloudFormation stack you will change has its own service role. Without one CloudFormation changes "
                   "everything in the stack with your keys, so name those actions too.")
@click.option("--as-listed", is_flag=True,
              help="Ask with exactly these actions, though canopy said the calls usually need more.")
def request_cmd(role: str, reason: str, minutes: int, agent: str, delivery: str, long_running: bool, actions: tuple,
                whole_role: bool, stack_has_role: bool, as_listed: bool):
    """Ask a person to let this agent take a fenced AWS role; prints the approval page.

    Name every AWS call the work makes with --action: the keys can make only those. When they usually need something
    you did not list (iam:PassRole, a KMS key), nobody is asked: add it, or repeat with --as-listed."""
    if bool(actions) == whole_role:
        raise click.UsageError("name each AWS action you will call with --action (the keys are limited to them), or say "
                               "--whole-role; one or the other")
    agent = agent or canopy_web.agent_context_slug()
    card = request_role(role, reason, minutes, agent, delivery=delivery, actions=actions, long_running=long_running,
                        stack_has_role=stack_has_role, advise_first=bool(actions) and not as_listed)
    if card.get("role_never"):
        click.echo(f"{role} can never: " + "; ".join(card["role_never"]) + ". If the work needs one of these, withdraw "
                   f"this: `canopy aws end {card.get('id')}`.")
    for limit in card.get("limits") or []:
        click.echo(f"  - {limit.get('says')}")
    if card.get("keys_can"):
        click.echo(card["keys_can"])
    click.echo(f"aws/{role}: requested for {agent} (#{card.get('id')}, {card.get('status')}), {card.get('minutes')} minutes once approved. "
               f"An owner of {agent}'s workspace approves it with a passkey at:\n  {card.get('approval_url', '')}\n"
               f"Once approved: `canopy aws profile --role {role}` (once per machine), then "
               f"`aws <service> <command> --profile {role}`. Finished early: `canopy aws end {card.get('id')}`.")


@aws_group.command("end")
@click.argument("request_id", type=int)
@click.option("--agent", "--slug", "agent", default="", help="Whose request. Default: this session's agent.")
def end_cmd(request_id: int, agent: str):
    """Hand an AWS role back before it runs out, or withdraw a request nobody has answered (its number is in `canopy aws requests`)."""
    agent = agent or canopy_web.agent_context_slug()
    if not agent:
        raise click.ClickException("no agent: run inside an agent's session, or pass --agent <slug>")
    try:
        card = canopy_web.call("DELETE", f"/api/agents/{agent}/aws-role-requests/{request_id}")
    except canopy_web.CanopyError as exc:
        raise click.ClickException(f"canopy-web did not end #{request_id}: {exc}")
    by = f" by {card['revoked_by']}" if card.get("revoked_by") else ""
    click.echo(f"#{card.get('id')} {card.get('role')}: {card.get('status')}{by}. Keys already handed out last until "
               "their own expiry, at most an hour.")


@aws_group.command("requests")
@click.option("--role", default="", help="Only this role.")
@click.option("--agent", "--slug", "agent", default="", help="Which agent. Default: this session's agent.")
@click.option("--json", "as_json", is_flag=True, help="Print the requests as JSON.")
def requests_cmd(role: str, agent: str, as_json: bool):
    """This agent's AWS role requests and grants, newest first."""
    agent = agent or canopy_web.agent_context_slug()
    if not agent:
        raise click.ClickException("no agent: run inside an agent's session, or pass --agent <slug>")
    path = f"/api/agents/{agent}/aws-role-requests" + (f"?role={role}" if role else "")
    try:
        rows = canopy_web.call("GET", path)
    except canopy_web.CanopyError as exc:
        raise click.ClickException(f"canopy-web refused {agent}'s AWS role requests: {exc}")
    if as_json:
        click.echo(json.dumps(rows, indent=2))
        return
    if not rows:
        click.echo(f"{agent}: no AWS role requests")
    for card in rows:
        click.echo(describe_request(card))
    click.echo("A role an agent holds for good is not listed here. To see whether you may read the server logs: "
               "`canopy aws profile --role labs-read`, then `aws sts get-caller-identity --profile labs-read`.")
