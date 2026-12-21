"""``canopy test-person …`` and ``canopy agent rotate-own-login`` — values canopy-web makes for an
agent, stored by the agent's own machine under its vault key in the same command.

Run from a machine that runs the agent (in a turn, its runner), as the agent's own login (a
person who administers the agent may make a test person for it, from such a machine). The engine
is :mod:`orchestrator.vault_mint`; canopy-web's side is ``apps/agents/credentials/agent_mints.py``.
Nothing here prints a token or any value.
"""
from __future__ import annotations

import json

import click

from orchestrator import canopy_web, vault_mint


def _fail(e: Exception) -> None:
    raise click.ClickException(str(e)[:900]) from None


def _show(body: dict, as_json: bool, lines: list[str]) -> None:
    if as_json:
        click.echo(json.dumps(body, indent=2, default=str))
        return
    for line in lines:
        click.echo(line)


def _people(workspace: str) -> str:
    return f"/api/workspaces/{workspace}/test-people/"


@click.group("test-person")
def test_person_group():
    """Test people: logins to test a workspace as one of its people would, whose tokens the agent
    stores in its own vault (canopy-web: docs/architecture/access.md § Getting into a workspace)."""


@test_person_group.command("create")
@click.option("--workspace", required=True, help="The workspace to test (its slug).")
@click.option("--email", required=True, help="An address on one of the workspace's verified canopy-hosted mail domains.")
@click.option("--role", required=True, type=click.Choice(["app_member", "viewer", "editor"]))
@click.option("--scope", default="", help='For app_member: JSON, e.g. \'{"apps": {"home": "household"}}\'.')
@click.option("--vault-name", required=True, help="The name its token is stored under in the agent's vault.")
@click.option("--agent", "agent", default="", help="Only for a person: the agent (one you administer) whose vault gets it.")
@click.option("--days", type=click.IntRange(1, 90), default=None, help="Days until it lapses (default 30).")
@click.option("--json-output", "as_json", is_flag=True)
def create_cmd(workspace, email, role, scope, vault_name, agent, days, as_json):
    """Make a test person and store its token in the agent's vault, in one step.

    canopy-web makes the account and its token, locked to THIS machine; this command opens it,
    encrypts it under the agent's vault key and stores it. If storing fails the test person is
    removed again. Exit non-zero with the reason on any refusal; the token is never printed."""
    body = {"email": email, "role": role, "vault_name": vault_name}
    if scope:
        try:
            body["scope"] = json.loads(scope)
        except ValueError as e:
            raise click.BadParameter(f"not JSON: {e}", param_hint="--scope") from None
    if agent:
        body["agent"] = agent
    if days:
        body["expires_in_days"] = days
    try:
        out = vault_mint.ask_and_store("POST", _people(workspace), body)
    except canopy_web.CanopyError as e:
        _fail(e)
    _show(out, as_json, [
        f"made test person {out.get('email')} (user {out.get('user_id')}, {out.get('role')}) in {workspace}",
        f"its token is in {out.get('agent')}'s vault as {out.get('vault_name')}, under the vault key",
        (f"lapses {out.get('expires_at')} unless renewed (`canopy test-person renew --workspace {workspace} "
         f"{out.get('user_id')}`)")])


@test_person_group.command("token")
@click.option("--workspace", required=True)
@click.argument("user_id", type=int)
@click.option("--json-output", "as_json", is_flag=True)
def token_cmd(workspace, user_id, as_json):
    """Make a test person's token and store it in its agent's vault: an ADOPTED account once its
    adoption was approved, or one whose first token was never stored."""
    try:
        out = vault_mint.ask_and_store("POST", f"{_people(workspace)}{user_id}/token")
    except canopy_web.CanopyError as e:
        _fail(e)
    _show(out, as_json, [(f"{out.get('email')}'s token is in {out.get('agent')}'s vault as "
                          f"{out.get('vault_name')}, under the vault key")])


@test_person_group.command("adopt")
@click.option("--workspace", required=True)
@click.option("--email", required=True, help="The existing account to adopt.")
@click.option("--vault-name", required=True)
@click.option("--reason", required=True, help="Why: what the test needs a real account for.")
@click.option("--agent", "agent", default="", help="Only for a person: the agent (one you administer).")
@click.option("--days", type=click.IntRange(1, 90), default=None)
@click.option("--json-output", "as_json", is_flag=True)
def adopt_cmd(workspace, email, vault_name, reason, agent, days, as_json):
    """Ask to adopt an existing account as the agent's test account. A workspace owner approves it
    with a passkey; then run `canopy test-person token` for its token."""
    body = {"email": email, "vault_name": vault_name, "reason": reason}
    if agent:
        body["agent"] = agent
    if days:
        body["expires_in_days"] = days
    try:
        out = canopy_web.call("POST", f"{_people(workspace)}adopt", body)
    except canopy_web.CanopyError as e:
        _fail(e)
    _show(out, as_json, [
        f"asked to adopt {email}: {out.get('status')} — an owner approves it at {out.get('approval_url')}",
        f"once approved: `canopy test-person token --workspace {workspace} {out.get('user_id', '<user id>')}`"])


@test_person_group.command("renew")
@click.option("--workspace", required=True)
@click.argument("user_id", type=int)
@click.option("--days", type=click.IntRange(1, 90), default=None)
@click.option("--json-output", "as_json", is_flag=True)
def renew_cmd(workspace, user_id, days, as_json):
    """Push a test person's expiry (and its token's) out. Makes no new value."""
    body = {"expires_in_days": days} if days else {}
    try:
        out = canopy_web.call("POST", f"{_people(workspace)}{user_id}/renew", body)
    except canopy_web.CanopyError as e:
        _fail(e)
    _show(out, as_json, [f"{out.get('email')} now lapses {out.get('expires_at')}"])


@test_person_group.command("list")
@click.option("--workspace", required=True)
@click.option("--json-output", "as_json", is_flag=True)
def list_cmd(workspace, as_json):
    """The workspace's test people, soonest to lapse first."""
    try:
        rows = canopy_web.call("GET", _people(workspace))
    except canopy_web.CanopyError as e:
        _fail(e)
    rows = rows if isinstance(rows, list) else []
    if as_json:
        click.echo(json.dumps(rows, indent=2, default=str))
        return
    for r in rows:
        click.echo(f"{r.get('user_id')}\t{r.get('email')}\t{r.get('role')}\t{r.get('agent')}:{r.get('vault_name')}"
                   f"\t{'adopted' if r.get('adopted') else 'made'}\tlapses {r.get('expires_at')}")


@test_person_group.command("delete")
@click.option("--workspace", required=True)
@click.argument("user_id", type=int)
def delete_cmd(workspace, user_id):
    """Delete a test person (an adopted account is released, never deleted)."""
    try:
        canopy_web.call("DELETE", f"{_people(workspace)}{user_id}")
    except canopy_web.CanopyError as e:
        _fail(e)
    click.echo(f"deleted test person {user_id} in {workspace}")


@click.command("rotate-own-login")
@click.option("--reason", required=True, help="Where the token went, or why you think it is exposed (10+ chars).")
@click.option("--agent", "slug", default="", help="The agent (default: this session's).")
@click.option("--json-output", "as_json", is_flag=True)
def rotate_own_login_cmd(reason, slug, as_json):
    """Rotate this agent's own canopy login (CANOPY_WEB_PAT) because it may have leaked.

    canopy-web makes a new token locked to THIS machine; this command stores it as the agent's
    CANOPY_WEB_PAT under its vault key. Only then does the rotation take effect: the old token
    keeps working 24 h so the agent's other boxes catch up at their next `canopy cred sync`. If
    storing fails, the new token is revoked and the current one stays."""
    slug = slug or canopy_web.agent_context_slug()
    if not slug:
        raise click.ClickException("no agent: run it in the agent's session, or pass --agent")
    try:
        out = vault_mint.ask_and_store("POST", f"/api/agents/{slug}/pat-rotation/own", {"reason": reason})
    except canopy_web.CanopyError as e:
        _fail(e)
    detail = (out.get("stored") or {}).get("detail") or "the old token works for 24 h more, then is revoked"
    _show(out, as_json, [
        f"{slug}'s new canopy login is stored as CANOPY_WEB_PAT under its vault key",
        detail,
        "run `canopy cred sync` here to use the new one now"])
