"""`canopy fleet approve <fleet>` — approve a runner fleet for your organisation's vaults
from your own laptop, with no fingerprint to compare by eye.

A fleet charter (canopy-web ``fleet_charters``) lets a fleet's machines open every vault of
an organisation whose signed record holds it. What an admin must be sure of is that the
fleet key they sign for is the one in the fleet's KMS key, which only the fleet's role can
use. canopy-web names that key; this command checks it instead of a person:

1. reads the fleet and its offer from canopy-web (your own login);
2. with YOUR AWS sign-in (``--profile``), checks you are in the fleet's AWS account, that
   the fleet's stack names the role the offer names, and reads the fleet key from KMS
   (the fleet's own tree: the ``<stack>-ecdh`` stack's ``EcdhKeyArn``; another tree:
   ``alias/canopy-runner-ecdh/<stack>/<workspace>``, as ``fleet.sh`` makes them), and the
   fleet's RSA-4096 key when the offer names one (``RsaKeyArn``, or
   ``alias/canopy-runner-rsa/<stack>/<workspace>``);
3. refuses when either of canopy-web's keys is not that key;
4. opens the fleet's page with the keys' thumbprints (``?kms=&tree=&kmsrsa=``): the page
   approves only those keys, signed with your passkey, and writes the approval into every vault you
   hold (the passkey never reaches a terminal);
5. waits for the stored approval and checks its signatures against your vault key.

A fleet approved before it had an RSA key is approved again the same way: the page then
signs only for the RSA key, and the approval you already gave stays as it is.

Run it yourself: an agent never approves a fleet for anyone.
"""
from __future__ import annotations

import base64
import json
import subprocess
import time
import urllib.parse
from dataclasses import dataclass
from typing import Callable, Optional

import click

from orchestrator import canopy_web
from orchestrator import vault_zk as zk

FLEETS = "/api/harness/runner-fleets"
Runner = Callable[..., subprocess.CompletedProcess]


class ApproveError(Exception):
    """Nothing was approved; the message says why."""


@dataclass
class Aws:
    profile: str = ""
    region: str = ""
    run: Runner = subprocess.run

    def __call__(self, *args: str) -> str:
        argv = ["aws", *args, "--output", "text"]
        if self.profile:
            argv += ["--profile", self.profile]
        if self.region:
            argv += ["--region", self.region]
        try:
            r = self.run(argv, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise ApproveError(f"could not run the AWS CLI: {e}") from None
        if r.returncode != 0:
            raise ApproveError(f"aws {' '.join(args[:2])} failed: {(r.stderr or r.stdout).strip()[:300]}"
                               " — sign in with `aws sso login` for the fleet's account and retry")
        return (r.stdout or "").strip()


def _key_of_der(der_b64: str):
    """A KMS ``PublicKey`` (base64 DER SubjectPublicKeyInfo)."""
    from cryptography.hazmat.primitives.serialization import load_der_public_key

    try:
        return load_der_public_key(base64.b64decode(der_b64.strip()))
    except ValueError as e:
        raise ApproveError(f"KMS returned a key that does not read: {e}") from None


def jwk_of_der(der_b64: str) -> dict:
    """A KMS ``PublicKey`` as a P-256 public JWK."""
    from cryptography.hazmat.primitives.asymmetric import ec

    key = _key_of_der(der_b64)
    if not isinstance(key, ec.EllipticCurvePublicKey) or key.curve.name != "secp256r1":
        raise ApproveError("the fleet's KMS key is not a P-256 key")
    return zk.jwk(key)


def rsa_kid_of_der(der_b64: str) -> str:
    """The name of the RSA-4096 key in a KMS ``PublicKey``."""
    key = _key_of_der(der_b64)
    try:
        zk.check_rsa_key(key)
    except zk.ZkError as e:
        raise ApproveError(f"the fleet's KMS RSA key: {e}") from None
    return zk.kid(zk.rsa_jwk(key))


def stack_output(aws: Aws, stack: str, key: str) -> str:
    out = aws("cloudformation", "describe-stacks", "--stack-name", stack,
              "--query", f"Stacks[0].Outputs[?OutputKey=='{key}'].OutputValue")
    if not out or out == "None":
        raise ApproveError(f"stack {stack} has no {key} output")
    return out


def kms_key_jwk(aws: Aws, stack: str, workspace: Optional[str]) -> dict:
    """The fleet key for its own tree (``workspace`` None) or another tree, from KMS."""
    key_id = (stack_output(aws, f"{stack}-ecdh", "EcdhKeyArn") if workspace is None
              else f"alias/canopy-runner-ecdh/{stack}/{workspace}")
    return jwk_of_der(aws("kms", "get-public-key", "--key-id", key_id, "--query", "PublicKey"))


def kms_rsa_kid(aws: Aws, stack: str, workspace: Optional[str]) -> str:
    """The fleet's RSA key beside that one, from KMS, by its name."""
    key_id = (stack_output(aws, f"{stack}-ecdh", "RsaKeyArn") if workspace is None
              else f"alias/canopy-runner-rsa/{stack}/{workspace}")
    return rsa_kid_of_der(aws("kms", "get-public-key", "--key-id", key_id, "--query", "PublicKey"))


def _fleet(name_or_id: str, call) -> dict:
    fleets = call("GET", f"{FLEETS}/") or []
    match = [f for f in fleets if name_or_id in (str(f.get("id")), f.get("name"))]
    if not match:
        raise ApproveError(f"no fleet named {name_or_id} that you can see")
    live = [f for f in match if f.get("status") == "active"] or match
    return live[0]


def _offer(fleet_id: str, tree: Optional[str], call) -> dict:
    offers = call("GET", f"{FLEETS}/{fleet_id}/charter") or []
    if tree:
        offers = [o for o in offers if o.get("tree_root") == tree or str(o.get("tree") or "") == tree]
    else:
        offers = [o for o in offers if o.get("can_sign")] or offers
    if not offers:
        raise ApproveError("this fleet offers no organisation by that name" if tree else
                           "this fleet offers no organisation you can approve")
    if len(offers) > 1:
        roots = ", ".join(sorted(str(o.get("tree_root")) for o in offers))
        raise ApproveError(f"this fleet serves several organisations ({roots}): name one with --tree")
    o = offers[0]
    if not o.get("can_sign"):
        raise ApproveError(f"only an admin of {o.get('tree_root')} with a vault key can approve it")
    return o


@dataclass
class Checked:
    fleet: dict
    offer: dict
    kms_jkt: str
    url: str
    kms_rsa: str = ""  # "" = the offer names no RSA key


def check(name_or_id: str, *, tree: Optional[str], aws: Aws, stack: str = "", call=None,
          base_url: Optional[str] = None) -> Checked:
    """Steps 1–3: the fleet, its offer, and the key KMS holds; raises ApproveError on any
    disagreement. Returns the page to approve on."""
    call = call or (lambda m, p, b=None: canopy_web.call(m, p, b))
    fleet = _fleet(name_or_id, call)
    offer = _offer(str(fleet["id"]), tree, call)
    aws.region = aws.region or str(fleet.get("region") or "")
    account = aws("sts", "get-caller-identity", "--query", "Account")
    if account != str(offer.get("aws_account") or ""):
        raise ApproveError(f"your AWS sign-in is account {account}, but canopy-web says the fleet is in "
                           f"{offer.get('aws_account') or 'no account'} — sign in to the fleet's account")
    stack = stack or f"canopy-fleet-{fleet['name']}"
    role = stack_output(aws, stack, "RoleArn")
    if role != offer.get("role_arn"):
        raise ApproveError(f"the fleet's stack {stack} names role {role}, but canopy-web's offer names "
                           f"{offer.get('role_arn')} — nothing was approved")
    workspace = None
    if offer.get("tree"):
        workspace = str((call("GET", f"{FLEETS}/trees/{offer['tree']}") or {}).get("workspace") or "")
        if not workspace:
            raise ApproveError("canopy-web did not say which workspace the tree is")
    kms_jkt = zk.jwk_thumbprint(kms_key_jwk(aws, stack, workspace))
    if kms_jkt != offer.get("ecdh_jkt"):
        raise ApproveError("canopy-web's key for this fleet is NOT the key in the fleet's KMS key. Do not "
                           f"approve it; tell the fleet's owner (KMS {kms_jkt}, canopy-web {offer.get('ecdh_jkt')})")
    kms_rsa = kms_rsa_kid(aws, stack, workspace) if offer.get("rsa_kid") else ""
    if kms_rsa and kms_rsa != offer["rsa_kid"]:
        raise ApproveError("canopy-web's RSA key for this fleet is NOT the key in the fleet's KMS key. Do not "
                           f"approve it; tell the fleet's owner (KMS {kms_rsa}, canopy-web {offer['rsa_kid']})")
    base = canopy_web.resolve_base_url(base_url).rstrip("/")
    query = urllib.parse.urlencode({"kms": kms_jkt, "tree": str(offer.get("tree") or "own"),
                                    **({"kmsrsa": kms_rsa} if kms_rsa else {})})
    url = f"{base}/w/{fleet['workspace']}/settings/topology/fleets/{fleet['id']}?{query}"
    return Checked(fleet, offer, kms_jkt, url, kms_rsa)


def stored_approval(c: Checked, call, my_jwk: dict) -> Optional[dict]:
    """Step 5: my stored approval of exactly the KMS keys, with signatures my vault key made
    over the offer's statements; None until there is one."""
    offers = call("GET", f"{FLEETS}/{c.fleet['id']}/charter") or []
    for o in offers:
        if str(o.get("tree") or "") != str(c.offer.get("tree") or ""):
            continue
        mine = o.get("mine") or {}
        if mine.get("ecdh_jkt") != c.kms_jkt or not mine.get("sig"):
            continue
        charter = {**{k: o.get(k) for k in ("tree_root", "fleet_id", "aws_account", "role_arn", "owner")},
                   "ecdh_jkt": c.kms_jkt, "issued_at": mine.get("issued_at"), "by_jkt": mine.get("by_jkt"),
                   "sig": mine.get("sig"), "rsa_kid": mine.get("rsa_kid"), "rsa_sig": mine.get("rsa_sig")}
        if zk.verify_charter(charter, my_jwk):
            if not c.kms_rsa:
                return mine
            if mine.get("rsa_kid") != c.kms_rsa or not mine.get("rsa_sig"):
                continue
            if zk.verify_charter_rsa(charter, my_jwk):
                return mine
        raise ApproveError("the stored approval's signature is not your vault key's — withdraw it on the "
                           "fleet's page and tell an admin")
    return None


@click.group("fleet")
def fleet_group():
    """Runner fleets, from your own laptop."""


@fleet_group.command("approve")
@click.argument("fleet")
@click.option("--tree", default=None, help="The organisation (its root workspace) when the fleet serves several.")
@click.option("--profile", default="", help="AWS profile signed in to the fleet's account.")
@click.option("--region", default="", help="AWS region (default: the fleet's).")
@click.option("--stack", default="", help="The fleet's CloudFormation stack (default canopy-fleet-<name>).")
@click.option("--no-browser", is_flag=True, help="Print the page instead of opening it.")
@click.option("--wait", "wait_s", default=600, show_default=True, help="Seconds to wait for your approval.")
def approve_cmd(fleet, tree, profile, region, stack, no_browser, wait_s):
    """Check a fleet's key against KMS with your AWS sign-in, then approve exactly that key
    for your organisation's vaults with your passkey, on the page this opens."""
    from orchestrator import act_as_cli  # noqa: PLC0415 — the browser helpers, only for this command

    if canopy_web.agent_context_slug():
        raise click.ClickException("approve a fleet yourself: run this in your own terminal, outside an agent's "
                                   "folder and session")
    call = lambda m, p, b=None: canopy_web.call(m, p, b)  # noqa: E731
    try:
        c = check(fleet, tree=tree, aws=Aws(profile=profile, region=region), stack=stack, call=call)
    except (ApproveError, canopy_web.CanopyError) as e:
        raise click.ClickException(str(e)) from None
    fp = lambda key: " ".join(key[i:i + 4] for i in range(0, 32, 4))  # noqa: E731
    click.echo(f"KMS holds the key canopy-web names for {c.fleet['name']} ({c.offer['tree_root']}): {fp(c.kms_jkt)}")
    if c.kms_rsa:
        click.echo(f"KMS holds the RSA key it names too: {fp(c.kms_rsa)}")
    click.echo(f"Approve it with your passkey here: {c.url}")
    if not no_browser and act_as_cli.on_a_desktop():
        act_as_cli.open_for_person(c.url)
    ks = call("GET", "/api/vault/keyset") or {}
    if not ks.get("public_jwk"):
        raise click.ClickException("you have no vault key: set one up in canopy-web first")
    deadline = time.monotonic() + max(0, int(wait_s))
    while True:
        try:
            mine = stored_approval(c, call, ks["public_jwk"])
        except ApproveError as e:
            raise click.ClickException(str(e)) from None
        if mine:
            click.echo(json.dumps({"approved": True, "fleet": c.fleet["name"], "tree_root": c.offer["tree_root"],
                                   "ecdh_jkt": c.kms_jkt, "rsa_kid": c.kms_rsa,
                                   "issued_at": mine.get("issued_at")}))
            click.echo("The page listed any vault it could not write the approval into.")
            return
        if time.monotonic() >= deadline:
            raise click.ClickException("no approval yet — approve on the page, then run this again to check it")
        time.sleep(5)
