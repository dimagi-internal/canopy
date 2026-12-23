"""The one client for ``GET /api/agents/<slug>/credentials/resolve``.

Every canopy caller that reads an agent's credentials from canopy-web goes through
:func:`resolve`, so the Canopy Vault additions to the contract are made
in one place:

* ``?refs=a,b`` — when the caller needs only some values. The server returns only those
  (intersected with what the agent declares). An OLDER server ignores the parameter and
  returns everything, and a newer one may leave out a ref the agent does not declare in
  ``runtime_sources`` — so when any requested ref is missing from the answer this asks
  ONCE more without ``refs`` and filters here. The caller always gets exactly the refs it
  asked for that exist, whichever server answered.
* ``X-Canopy-Turn-Id`` — when a runner turn is known, so the read log names the turn.
* ``DPoP`` — a device proof (`device_key.proof_headers`) when this machine holds a
  registered device key; on an EC2 cloud runner enrolled as ``aws-iam``, an
  ``X-Canopy-Aws-Proof`` instead. canopy-web requires it for every agent.

A 401 ``device_proof_required`` is turned into an error that says how to get this
machine approved. Nothing here prints a value.

**Zero-knowledge agents.** For an agent with ZK on, canopy-web holds only
ciphertext and answers ``{zk: true, kv, values: {name: "zk1:…"}, wrap: {alg: "ecdh-es", …}}``
— the agent's vault key wrapped to THIS device's ECDH key. :func:`resolve` unwraps it here
(the ECDH key hands back Z; ``device_info(agent_id, kv, ecdh_jkt)`` binds the wrap), decrypts
every value, and returns the body with plaintext ``values`` — so ``canopy cred``,
``agent prepare --runner``, ``cred exec`` and ``cred sync`` handle a ZK agent exactly like a
custodial one. ``agent_id`` is canopy-web's Agent primary key: the resolve body's
``agent_id`` when the server sends it, else ``id`` from ``GET /api/agents/<slug>/``. A 409
``zk_wrap_missing`` (this device was never granted the current key version) becomes an error
that says to ask an admin to grant this device. A body without ``zk`` takes the old path,
untouched — unless a value in it is ``zks1:`` (sealed by canopy-web to this device's ECDH
key, a value made before it entered under the vault key), which opens here too
(:func:`open_zk`). Pass ``raw=True`` to get the stored ciphertext instead.
"""
from __future__ import annotations

import os
import sys
from typing import Iterable, Optional
from urllib.parse import quote

from orchestrator import canopy_web, device_key

TURN_HEADER = "X-Canopy-Turn-Id"
#: Why this request carries no device proof (`device_key.proof_or_reason`).
MISSING_PROOF_HEADER = "X-Canopy-Proof-Missing"
#: Why a read outside a turn is happening. canopy-web skips its
#: "read outside a turn" alert for a named box that sends ``runner-refresh``.
PURPOSE_HEADER = "X-Canopy-Read-Purpose"
RUNNER_REFRESH = "runner-refresh"
#: Which command asked (``canopy cred exec``): names only, never arguments. canopy-web keeps
#: it on the refusal, so an alert names the command and not just "canopy-cli".
COMMAND_HEADER = "X-Canopy-Command"


class DeviceProofRequired(canopy_web.CanopyError):
    """canopy-web wants a device proof this machine could not give."""


class ZkWrapMissing(canopy_web.CanopyError):
    """A zero-knowledge agent whose vault key was never wrapped to this device."""


class ZkUnlockError(canopy_web.CanopyError):
    """A zero-knowledge answer this machine could not open (no ECDH key, a wrap for a
    different key, a value that does not authenticate). Never carries a value."""


def current_turn_id() -> str:
    """The runner turn this process belongs to, or "" (a person's session)."""
    env = os.environ.get("CANOPY_TURN_ID", "").strip()
    if env:
        return env
    try:
        from orchestrator import provenance
        return str(provenance.resolve_parent().get("turn_id") or "")
    except Exception:  # noqa: BLE001 — identity lookup must never break a resolve
        return ""


def command_name() -> str:
    """The canopy command running now (``canopy cred exec``), else the program's file name.
    Never an argument: those can hold values."""
    try:
        import click
        ctx = click.get_current_context(silent=True)
        name = ctx.command_path if ctx is not None else os.path.basename(sys.argv[0] or "")
    except Exception:  # noqa: BLE001 — a label must never break a resolve
        return ""
    return "".join(c for c in name if " " <= c <= "~")[:100]


def keyless_turn() -> bool:
    """Is this a runner turn that can never prove its machine? A turn that runs as its own
    OS user is kept away from the box's device key on purpose and is handed its secrets in
    ``$CANOPY_AGENT_ENV_FILE`` instead. Asking canopy-web from there can only be refused,
    and the refusal alerted the agent's owner about the agent's own turn."""
    if not (os.environ.get("CANOPY_AGENT_ENV_FILE", "").strip()
            and os.environ.get("CANOPY_TURN_ID", "").strip()):
        return False
    from orchestrator import private_runner_session

    if private_runner_session.in_local_turn():
        return False
    return str(device_key.read_status().get("status") or "") not in device_key.PROOF_STATUSES


def resolve_path(slug: str, refs: Optional[Iterable[str]] = None) -> str:
    path = f"/api/agents/{slug}/credentials/resolve"
    names = [r for r in (refs or []) if r]
    if names:
        path += "?refs=" + ",".join(quote(n, safe="") for n in names)
    return path


def _headers(path: str, base_url: Optional[str], turn_id: str, purpose: str = "") -> dict:
    headers = {}
    if turn_id:
        headers[TURN_HEADER] = turn_id
    command = command_name()
    if command:
        headers[COMMAND_HEADER] = command
    if purpose:
        headers[PURPOSE_HEADER] = purpose
    url = canopy_web.resolve_base_url(base_url) + path
    proof, missing = device_key.proof_or_reason("GET", url)
    headers.update(proof)
    if missing:
        # canopy-web keeps it on the owner's alert when the agent needs a proof.
        headers[MISSING_PROOF_HEADER] = " ".join(missing.split())[:200]
    return headers


def _explain_401(slug: str, err: Exception) -> Exception:
    text = str(err)
    if "-> 409" in text and "zk_wrap_missing" in text:
        st = device_key.read_status()
        which = (f"device key {str(st.get('jkt'))[:16]}… on runner {st.get('runner') or '?'}"
                 if st.get("jkt") else "this machine's device key")
        # The machine's OWN person ends this first: as a member of the vault they confirm
        # it with their passkey and a keeper wraps the key to it. An admin is the fallback,
        # never the first ask — the owner should not stand in a teammate's onboarding.
        return ZkWrapMissing(
            f"'{slug}' is a zero-knowledge vault and {which} has no wrap of its current vault "
            f"key yet — if this is your machine and you are a member of {slug}'s vault, confirm "
            "it with your passkey in canopy-web (Settings → Device keys → Confirm access) and a "
            f"keeper grants it within minutes; `canopy agent use {slug}` says who can end the "
            f"wait. Otherwise an admin of '{slug}' grants this device ('Grant pending' on the "
            f"agent's page, or `canopy vault zk grant --agent {slug}`)")
    if "-> 401" in text and "device_proof_required" in text:
        st = device_key.read_status()
        if st.get("approve_url") and st.get("status") == "pending":
            how = f"approve this machine's device key in canopy-web: {st['approve_url']}"
        elif st.get("jkt"):
            how = (f"this machine's device key is '{st.get('status') or 'unknown'}' — "
                   "`canopy vault device` shows it; re-enroll with `canopy vault device --reenroll`")
        else:
            how = "enroll this machine: `canopy vault device --enroll`, then approve it in canopy-web"
        return DeviceProofRequired(
            f"canopy-web will hand '{slug}'s credentials only to an approved device "
            f"— {how}")
    return err


def resolve(slug: str, *, token: Optional[str] = None, refs: Optional[Iterable[str]] = None,
            turn_id: Optional[str] = None, base_url: Optional[str] = None,
            transport: Optional[canopy_web.Transport] = None, raw: bool = False,
            purpose: str = "", fallback: bool = True) -> dict:
    """The resolve body (``values``, ``delegated``, …). With ``refs``,
    ``values`` holds exactly those of them that exist. Raises canopy_web.CanopyError
    (DeviceProofRequired for a missing/unapproved device proof).

    A scoped answer missing a named VALUE is re-asked unscoped (an older server, or a
    name the runtime does not declare) — unless ``fallback=False``: a caller that names
    only what it uses, extras included, must get exactly that and never everything
    (the box's refresh)."""
    if keyless_turn():
        raise DeviceProofRequired(
            f"this turn cannot read '{slug}'s vault from canopy-web: it runs apart from the "
            "machine's device key, so the request would only be refused. Its own secrets are "
            "already in its environment (and in $CANOPY_AGENT_ENV_FILE); `canopy cred exec` "
            "passes them to a command")
    wanted = [r for r in dict.fromkeys(refs or []) if r]
    turn = current_turn_id() if turn_id is None else turn_id
    from orchestrator import private_runner_session

    if private_runner_session.in_local_turn():
        # A local session on your private runner reads with the box's own key, under your
        # license, as you (capped only by the turn's own `acts_as`) — not with a PAT.
        token = private_runner_session.token() or token
    agent_ids: dict = {}

    def get(names) -> dict:
        path = resolve_path(slug, names)
        try:
            body = canopy_web.call("GET", path, token=token, base_url=base_url,
                                   transport=transport,
                                   headers=_headers(path, base_url, turn, purpose)) or {}
        except canopy_web.CanopyError as e:
            raise _explain_401(slug, e) from None
        if not raw and isinstance(body, dict) and (body.get("zk") or has_sealed(body)):
            if "id" not in agent_ids:
                agent_ids["id"] = zk_agent_id(slug, body, token=token, base_url=base_url,
                                              transport=transport)
            body = open_zk(slug, body, agent_id=agent_ids["id"])
        if not raw and isinstance(body, dict) and body.get("vaults"):
            body = merge_vault_layers(slug, body)
        return body

    body = get(wanted)
    if not wanted:
        return body
    values = body.get("values") or {}
    if not isinstance(values, dict):
        values = {}
    if fallback and any(n not in values for n in wanted):
        full = get([])
        values = full.get("values") or {}
        body = full if isinstance(values, dict) else body
        values = values if isinstance(values, dict) else {}
    return {**body, "values": {n: values[n] for n in wanted if n in values}}


def runner_resolve_path(runner_id: str) -> str:
    return f"/api/harness/runners/{runner_id}/credential/resolve"


def resolve_runner(runner_id: str, *, token: Optional[str] = None, base_url: Optional[str] = None,
                   transport: Optional[canopy_web.Transport] = None, ecdh=None) -> dict:
    """A cloud runner's OWN Claude credentials, out of the vault that holds them.

    canopy-web answers only the box's own runner token with a proof of its device key,
    and only with ciphertext: ``{vaults: [...]}`` in the shape an agent's resolve gives
    its workspace vault layers. Each opens here under its own key, unwrapped from this
    device's copy, exactly as :func:`merge_vault_layers` opens an agent's. Returns
    ``{values: {name: plaintext}, vault_layers: [...]}``; a vault this device may not
    open is named in ``vault_layers``, never a failed read. Never logs a value."""
    layers = _runner_layers(runner_id, token=token, base_url=base_url, transport=transport)
    merged = merge_vault_layers(f"runner {runner_id}", {"values": {}, "vaults": layers}, ecdh=ecdh)
    return {"values": merged["values"], "vault_layers": merged["vault_layers"]}


def _runner_call(method: str, path: str, runner_id: str, body=None, *, token, base_url, transport) -> dict:
    """One call to a runner's own vault route, with a device proof for THIS method."""
    url = canopy_web.resolve_base_url(base_url) + path
    try:
        return canopy_web.call(method, path, body, token=token, base_url=base_url, transport=transport,
                               headers=device_key.proof_headers(method, url)) or {}
    except canopy_web.CanopyError as e:
        text = str(e)
        if "device_proof_required" in text:
            raise DeviceProofRequired(
                f"canopy-web reaches runner {runner_id}'s credentials only with its own approved device "
                f"key: {text[:300]}") from None
        raise


def _runner_layers(runner_id: str, *, token, base_url, transport) -> list:
    body = _runner_call("GET", runner_resolve_path(runner_id), runner_id, token=token,
                        base_url=base_url, transport=transport)
    return body.get("vaults") or []


def seal_runner_values(runner_id: str, values: dict, *, token: Optional[str] = None,
                       base_url: Optional[str] = None, transport: Optional[canopy_web.Transport] = None,
                       ecdh=None) -> dict:
    """Seal a cloud runner's own credentials into the vault that serves it: open this
    device's copy of the vault key, encrypt each ``{name: plaintext}`` under it (bound
    to the vault and the name), and write the ciphertext with
    ``PUT /api/harness/runners/<id>/vault/values``. canopy-web never sees a value.
    Returns ``{names, vault_id}``. Raises ZkUnlockError when this device holds no copy
    of a vault key to seal with. Never logs a value."""
    from orchestrator import vault_zk as zk
    layer = next((lay for lay in _runner_layers(runner_id, token=token, base_url=base_url,
                                                transport=transport)
                  if isinstance(lay, dict) and isinstance(lay.get("wrap"), dict)), None)
    if layer is None:
        raise ZkUnlockError(f"runner {runner_id} holds no copy of a vault key to seal with — its "
                            "owner makes the vault's key on the runner's credentials page")
    binding, kv = str(layer["binding_id"]), layer["kv"]
    vk = unwrap_device_vk(layer["wrap"], agent_id=binding, kv=kv, ecdh=_device_ecdh(ecdh))
    sealed = [{"name": str(n), "value_zk": zk.encrypt_value(vk, binding, str(n), kv, str(v))}
              for n, v in values.items()]
    vk = b""  # noqa: F841 — drop our only reference
    out = _runner_call("PUT", f"/api/harness/runners/{runner_id}/vault/values", runner_id,
                       {"vault_id": layer["vault_id"], "kv": kv, "values": sealed},
                       token=token, base_url=base_url, transport=transport)
    return {"names": out.get("names") or [], "vault_id": str(layer["vault_id"])}


# ──────────────────────────────────────────────────────────────────────────────
# zero-knowledge answers
# ──────────────────────────────────────────────────────────────────────────────

def zk_agent_id(slug: str, body: Optional[dict] = None, *, token: Optional[str] = None,
                base_url: Optional[str] = None,
                transport: Optional[canopy_web.Transport] = None) -> str:
    """canopy-web's Agent primary key, as the string the ZK formats bind: the answer's
    own ``agent_id`` when it carries one, else ``GET /api/agents/<slug>/``'s ``id`` (the
    same membership gate as resolve, so any caller that may resolve may read it)."""
    hint = (body or {}).get("agent_id")
    if hint not in (None, ""):
        return str(hint)
    try:
        rec = canopy_web.call("GET", f"/api/agents/{slug}/", token=token, base_url=base_url,
                              transport=transport) or {}
    except canopy_web.CanopyError as e:
        raise ZkUnlockError(f"could not read '{slug}'s canopy-web id, which its "
                            f"zero-knowledge values are bound to: {str(e)[:200]}") from None
    if rec.get("id") in (None, ""):
        raise ZkUnlockError(f"canopy-web's record for '{slug}' carries no id — cannot open "
                            "its zero-knowledge values")
    return str(rec["id"])


def _device_ecdh(ecdh=None):
    """This machine's ECDH key, or ZkUnlockError saying how to get one."""
    try:
        ecdh = ecdh if ecdh is not None else device_key.load_ecdh()
    except device_key.DeviceKeyError as e:
        raise ZkUnlockError(str(e)) from None
    if ecdh is None:
        raise ZkUnlockError(device_key.NO_ECDH_KEY)
    return ecdh


def _ecdh_kind_quietly(ecdh=None) -> str:
    """The kind of this machine's ECDH key, "" when it has none or it will not load."""
    if ecdh is not None:
        return str(getattr(ecdh, "kind", "") or "")
    try:
        found = device_key.load_ecdh()
    except device_key.DeviceKeyError:
        return ""
    return found.kind if found is not None else ""


def _device_rsa(rsa=None, ecdh=None):
    """This machine's RSA-4096 key (zk-v3), or ZkUnlockError saying why there is none —
    on a Secure Enclave or TPM machine, that its key holder is hardware P-256 only."""
    try:
        rsa = rsa if rsa is not None else device_key.load_rsa()
    except device_key.DeviceKeyError as e:
        raise ZkUnlockError(str(e)) from None
    if rsa is None:
        raise ZkUnlockError(device_key.rsa_unavailable(_ecdh_kind_quietly(ecdh)))
    return rsa


def _rsa_quietly(rsa=None):
    """This machine's RSA key, or None (no key, or one that will not load — whoever needs
    it then asks :func:`_device_rsa`, which says why)."""
    if rsa is not None:
        return rsa
    try:
        return device_key.load_rsa()
    except device_key.DeviceKeyError:
        return None


def _reader_keys(ecdh=None, rsa=None) -> tuple:
    """(ECDH key or None, RSA key or None), each loaded once for a pass over many values.
    A machine whose only reader key is RSA-4096 (zk-v3) still opens what is wrapped or
    sealed to that key; with neither, ZkUnlockError says why there is no ECDH key."""
    try:
        ecdh = _device_ecdh(ecdh)
    except ZkUnlockError:
        if _rsa_quietly(rsa) is None:
            raise
        ecdh = None
    return ecdh, _rsa_quietly(rsa)


def _keys_for(alg, *, ecdh=None, rsa=None) -> dict:
    """The reader keys an envelope of ``alg`` needs, as ``vault_zk.open_envelope`` takes
    them, loading only that one. The registry refuses an unknown alg (ZkError)."""
    from orchestrator import vault_zk as zk
    entry = zk.kem(alg)
    if entry.kty == "RSA":
        return {"RSA": _device_rsa(rsa, ecdh)}
    return {"EC": _device_ecdh(ecdh)}


def unwrap_device_vk(wrap: dict, *, agent_id: str, kv, ecdh=None, rsa=None) -> bytes:
    """The vault key, from a wrap made to this device — ``ecdh-es`` to its ECDH key, or
    ``rsa-oaep-4096`` to its RSA-4096 key; the wrap's ``alg`` decides, through the
    registry. Raises ZkUnlockError."""
    from orchestrator import vault_zk as zk
    try:
        keys = _keys_for(zk.wrap_alg(wrap), ecdh=ecdh, rsa=rsa)
        return zk.unwrap_device_vk(wrap, agent_id, kv, keys)
    except (zk.ZkError, device_key.DeviceKeyError) as e:
        raise ZkUnlockError(f"this device could not unwrap the vault key ({e}) — its wrap "
                            "may be for another key; re-grant this device") from None


def _open_sealed_v3(stored: str, *, agent_id: str, name: str, ecdh=None, rsa=None) -> str:
    """This device's entry of a ``zks3:`` value: the one whose target is the kid of a key
    it holds. The entry's own alg decides which key opens it."""
    from orchestrator import vault_zk as zk
    body = zk.parse_sealed_v3(stored, name)
    targets = {str(e.get("target")) for e in body["r"] if isinstance(e, dict) and e.get("kind") == "device"}
    keys: dict = {}
    no_ecdh = None
    try:
        ec_key = _device_ecdh(ecdh)
    except ZkUnlockError as e:
        ec_key, no_ecdh = None, e
    rsa_key = _rsa_quietly(rsa)
    if ec_key is not None and zk.reader_kid(ec_key) in targets:
        keys["EC"] = ec_key
    if rsa_key is not None and zk.reader_kid(rsa_key) in targets:
        keys["RSA"] = rsa_key
    if not keys:
        if ec_key is None and rsa_key is None and no_ecdh is not None:
            raise no_ecdh
        raise zk.ZkError(f"{name}: sealed for {len(body['r'])} recipient(s), none of them this device")
    return zk.open_sealed_v3(stored, agent_id, name, "device", keys)


def open_sealed_for_device(stored: str, *, agent_id: str, name: str, ecdh=None, rsa=None) -> str:
    """A sealed value canopy-web sealed to this device (its own entry, ``kind=device``,
    ``target`` = its key's kid). ``zks1:`` entries are ECDH; a ``zks3:`` entry names its
    alg (``ecdh-es`` to the ECDH key, ``rsa-oaep-4096`` to the RSA key). Raises
    ZkUnlockError."""
    from orchestrator import vault_zk as zk
    if zk.is_sealed_v3(stored):
        try:
            return _open_sealed_v3(stored, agent_id=agent_id, name=name, ecdh=ecdh, rsa=rsa)
        except (zk.ZkError, device_key.DeviceKeyError) as e:
            raise ZkUnlockError(f"this device could not open the sealed value ({e}) — "
                                f"{LOCKED_HINT}") from None
    ecdh = _device_ecdh(ecdh)
    try:
        entry, _ = zk.sealed_entry(stored, name, "device", ecdh.jkt)
        z = ecdh.derive(zk.sealed_epk_point(entry))
        return zk.open_sealed_with_z(stored, agent_id, name, "device", ecdh.jkt, z)
    except (zk.ZkError, device_key.DeviceKeyError) as e:
        raise ZkUnlockError(f"this device could not open the sealed value ({e}) — "
                            f"{LOCKED_HINT}") from None


#: What fixes a sealed value a device is not a recipient of, with its price: re-locking it under
#: the vault key (canopy-web's /settings/vault-grants, one passkey touch) makes it readable by
#: EVERY member of the vault and machine they approve, not just its first readers.
LOCKED_HINT = ("an admin of the vault it was sealed to re-locks it under the vault key in canopy-web "
               "(Settings → /settings/vault-grants), which makes it readable by every member of the "
               "vault and their machines, not just this device")


def sealed_for_device(stored: str, *kids: str) -> bool:
    """Is this ``zks1:`` / ``zks3:`` value sealed to a device key named by one of
    ``kids`` (its ECDH jkt, its RSA kid)? A malformed value answers True, so opening it
    raises rather than skips quietly."""
    from orchestrator import vault_zk as zk
    try:
        body = zk.parse_any_sealed(stored)
    except zk.ZkError:
        return True
    mine = {str(k) for k in kids}
    return any(isinstance(e, dict) and e.get("kind") == "device" and str(e.get("target")) in mine
               for e in body["r"])


def skipped_why(stored: str, name: str) -> str:
    """Why a sealed value was left out on this device — names it, never carries it."""
    from orchestrator import vault_zk as zk
    try:
        n = len(zk.parse_any_sealed(stored, name)["r"])
    except zk.ZkError:
        n = 0
    return (f"{name} is sealed to {n} other device(s), not this one — {LOCKED_HINT}")


def require_opened(body: dict, name: str) -> None:
    """Raise ZkUnlockError, saying why, when ``name`` was skipped by :func:`open_zk` (a
    caller that needs exactly that one value)."""
    for skip in body.get("sealed_skipped") or []:
        if isinstance(skip, dict) and skip.get("name") == name:
            raise ZkUnlockError(f"this device could not open {skip.get('why') or name}")


def has_sealed(body) -> bool:
    """Does this answer carry anything only this device can open — a sealed value, or a
    credential a person delegated to the agent? The latter comes whatever the vault's
    mode: a custodial agent's delegated GitHub token is sealed all the same, and left
    unopened it reached git as the text of its envelope."""
    from orchestrator import vault_zk as zk
    if not isinstance(body, dict):
        return False
    if body.get("delegated"):
        return True
    values = body.get("values")
    return isinstance(values, dict) and any(zk.is_sealed_value(v) for v in values.values())


#: Said when canopy-web gives no reason (an older canopy-web). Never offers
#: `canopy vault zk keep` as the reader's fix: a keeper runs it every couple of minutes
#: already, and it cannot grant a machine nobody confirmed.
NO_COPY_WHY = ("this device holds no copy of its key — an admin of the vault gives it access on "
               "the vault's page on canopy-web (Machines → Give access), or its person confirms it "
               "under Settings → Device keys")


def no_copy_why(layer: dict) -> dict:
    """``{why, reason?, fix?}`` for a vault layer this device holds no copy of: canopy-web's
    own diagnosis (``waiting``: unendorsed / waiting_for_keeper / key_not_approved /
    not_a_member, and the sentence that says who fixes it) when it sends one."""
    waiting = layer.get("waiting") if isinstance(layer.get("waiting"), dict) else None
    if not waiting or not waiting.get("fix"):
        return {"why": NO_COPY_WHY}
    out = {"why": f"this device holds no copy of its key: {waiting['fix']}", "fix": str(waiting["fix"])}
    if waiting.get("reason"):
        out["reason"] = str(waiting["reason"])
    return out


def shut_vaults_note(body) -> str:
    """For a message about a missing value: the vaults this device could not open and,
    from canopy-web's diagnosis, who can fix each — "" when every layer opened. A turn
    that only learns "no copy" improvises a remedy (such as asking a key holder to
    run `canopy vault zk keep`, which cannot grant an unconfirmed machine); this is the
    real one, to print as is."""
    shut = [lay for lay in (body.get("vault_layers") if isinstance(body, dict) else None) or []
            if isinstance(lay, dict) and not lay.get("opened")]
    skipped = [s for s in (body.get("sealed_skipped") if isinstance(body, dict) else None) or []
               if isinstance(s, dict)]
    parts = [f"the {lay.get('vault')} vault ({lay.get('fix') or lay.get('why') or NO_COPY_WHY})"
             for lay in shut]
    parts += [str(s.get("why") or s.get("name")) for s in skipped]
    if not parts:
        return ""
    return " — this device cannot open " + "; ".join(parts)


def merge_vault_layers(slug: str, body: dict, *, ecdh=None, rsa=None) -> dict:
    """Layer the workspace vaults canopy-web lists under the agent's own values.

    ``body["vaults"]`` is in order — root workspace first, vaults attached to the agent
    last — and a later layer wins a name clash; the agent's own ``values`` win over all.
    Each layer's ``zk1:`` values open under ITS key, unwrapped from this device's copy and
    bound to its ``binding_id``. A layer this device may not open (``wrap: null``), or
    cannot, is skipped and named in ``vault_layers`` — never a failed resolve: the
    agent's own secrets still arrive. Never logs or returns a key."""
    from orchestrator import vault_zk as zk
    layered: dict = {}
    report = []
    ecdh_key = rsa_key = None
    for layer in body.get("vaults") or []:
        if not isinstance(layer, dict):
            continue
        name = str(layer.get("name") or layer.get("vault_id") or "?")
        wrap, binding, kv = layer.get("wrap"), str(layer.get("binding_id") or ""), layer.get("kv")
        raw = layer.get("values") or {}
        if not isinstance(wrap, dict) or not binding or not isinstance(raw, dict):
            report.append({"vault": name, "opened": False, **no_copy_why(layer)})
            continue
        try:
            # Load (once) only the key this layer's wrap alg needs.
            if zk.kem(zk.wrap_alg(wrap)).kty == "RSA":
                rsa_key = rsa_key or _device_rsa(rsa, ecdh_key or ecdh)
            else:
                ecdh_key = ecdh_key or _device_ecdh(ecdh)
            vk = unwrap_device_vk(wrap, agent_id=binding, kv=kv, ecdh=ecdh_key, rsa=rsa_key)
            opened = {n: zk.decrypt_value(vk, binding, str(n), kv, str(v)) for n, v in raw.items()
                      if zk.is_zk_value(v)}
            vk = b""  # noqa: F841 — drop our only reference
        except (ZkUnlockError, zk.ZkError, device_key.DeviceKeyError) as e:
            report.append({"vault": name, "opened": False, "why": str(e)[:200]})
            continue
        layered.update(opened)
        entry = {"vault": name, "opened": True, "names": sorted(opened)}
        # A value this layer holds that is not `zk1:` (a shared vault serves only those)
        # is left out — say so by name, or it vanishes with no trace.
        left_out = sorted(str(n) for n in raw if str(n) not in opened)
        if left_out:
            entry["left_out"] = left_out
        report.append(entry)
    own = body.get("values") if isinstance(body.get("values"), dict) else {}
    out = {k: v for k, v in body.items() if k != "vaults"}
    out["values"] = {**layered, **own}
    out["vault_layers"] = report
    return out


def open_zk(slug: str, body: dict, *, agent_id: str, ecdh=None, rsa=None) -> dict:
    """A ZK resolve answer → the same body with plaintext ``values`` (``wrap`` dropped).
    ``zk1:`` values open under the vault key (unwrapped from this device's wrap);
    ``zks1:`` values — sealed to named devices rather than under the vault key (before the
    vault had a key, or locked to their first readers) — open with this device's own ECDH key; zk-v3's ``zks3:`` with
    whichever of its keys (ECDH or RSA-4096) its entry names, and the wrap with the key its
    ``alg`` needs. A custodial answer that carries a sealed value is opened the same way. A
    sealed value with no entry for this device is left out of ``values`` and named in
    ``sealed_skipped`` (``[{name, why}]``), never a failed resolve. Never logs or returns
    a key."""
    from orchestrator import vault_zk as zk
    kv = body.get("kv")
    wrap = body.get("wrap")
    raw = body.get("values") or {}
    if not isinstance(raw, dict):
        raise ZkUnlockError(f"canopy-web sent '{slug}' zero-knowledge values that are not a map")
    needs_vk = any(zk.is_zk_value(v) for v in raw.values())
    if body.get("zk") and needs_vk and (kv in (None, "") or not isinstance(wrap, dict)):
        raise ZkUnlockError(f"canopy-web marked '{slug}' zero-knowledge but sent no kv/wrap")
    ecdh, rsa = _reader_keys(ecdh, rsa)
    kids = [zk.reader_kid(k) for k in (ecdh, rsa) if k is not None]
    vk = (unwrap_device_vk(wrap, agent_id=agent_id, kv=kv, ecdh=ecdh, rsa=rsa)
          if needs_vk and isinstance(wrap, dict) else None)
    values, skipped = {}, []
    for name, stored in raw.items():
        if stored in (None, ""):
            values[name] = stored
        elif zk.is_sealed_value(stored) and not sealed_for_device(str(stored), *kids):
            # Sealed to a fixed list of devices before this one existed. Leave it out and
            # say so: one value this device never needed must not cost it every other one.
            skipped.append({"name": str(name), "why": skipped_why(str(stored), str(name))})
        elif zk.is_sealed_value(stored):
            values[name] = open_sealed_for_device(str(stored), agent_id=agent_id,
                                                  name=str(name), ecdh=ecdh, rsa=rsa)
        elif zk.is_zk_value(stored) and vk is not None:
            try:
                values[name] = zk.decrypt_value(vk, agent_id, str(name), kv, str(stored))
            except zk.ZkError as e:
                raise ZkUnlockError(f"'{slug}': {e}") from None
        elif zk.is_zk_value(stored):
            raise ZkUnlockError(f"'{slug}': {name} is zero-knowledge but canopy-web sent no "
                                "wrap of the vault key for this device")
        else:
            values[name] = stored
    vk = b""  # noqa: F841 — drop our only reference
    out = {k: v for k, v in body.items() if k != "wrap"}
    out["values"] = values
    out["sealed_skipped"] = skipped
    if isinstance(body.get("delegated"), dict):
        out["delegated"], out["delegated_errors"] = open_delegated(body["delegated"], agent_id=agent_id,
                                                                   ecdh=ecdh, rsa=rsa)
    return out


def open_delegated(entries: dict, *, agent_id: str, ecdh=None, rsa=None) -> tuple[dict, dict]:
    """``({name: plaintext}, {name: why})`` for the credentials people delegated to the agent
    (canopy-web ``accounts``): each sealed to the machines that run it, opened here with
    this device's own key. One that is not sealed to this device yet is reported, never a
    failed resolve — a keeper that holds it re-seals it once this machine's person has
    confirmed the machine (canopy-web Settings → Device keys → Confirm access)."""
    from orchestrator import vault_zk as zk
    opened, errors = {}, {}
    for name, entry in entries.items():
        stored = entry.get("value_zk") if isinstance(entry, dict) else None
        if not zk.is_sealed_value(stored):
            errors[str(name)] = "not a sealed value"
            continue
        try:
            opened[str(name)] = open_sealed_for_device(str(stored), agent_id=agent_id, name=str(name),
                                                       ecdh=ecdh, rsa=rsa)
        except ZkUnlockError as e:
            errors[str(name)] = str(e)[:300]
    return opened, errors


# ──────────────────────────────────────────────────────────────────────────────
# a pool lease's slot data (canopy-web: capabilities.md § 6, "Slot data")
# ──────────────────────────────────────────────────────────────────────────────

def slot_sealed_name(capability: str, slot: str, key: str) -> str:
    """The name canopy-web seals a pool slot's secret under (its AAD and HKDF info)."""
    return f"capability-slot:{capability}/{slot}/{key}"


def open_slot_data(slot_data: dict, *, capability: str, slot: str, ecdh=None, rsa=None) -> dict:
    """A ready pool lease's ``slot_data`` → ``{"public": {...}, "secret": {key: plaintext}}``.

    canopy-web delivers the secret half SEALED (``sealed: {key: "zks1:…"}`` plus the
    ``agent_id`` it is bound to) to the agent's readers; this opens each value with this
    device's ECDH key. An older canopy-web that still sends ``secret`` in clear is passed
    through as is, so a caller works across the rollout. Raises ZkUnlockError (never
    carrying a value) when a sealed value is not for this device."""
    if not isinstance(slot_data, dict):
        raise ZkUnlockError("slot_data is not an object")
    public = slot_data.get("public") or {}
    secret = slot_data.get("secret") or {}
    sealed = slot_data.get("sealed") or {}
    if not all(isinstance(m, dict) for m in (public, secret, sealed)):
        raise ZkUnlockError("slot_data's public, secret and sealed must be maps")
    secret = dict(secret)
    if sealed:
        agent_id = str(slot_data.get("agent_id") or "")
        if not agent_id or not capability or not slot:
            raise ZkUnlockError("sealed slot data needs its agent_id, capability and slot to open")
        ecdh, rsa = _reader_keys(ecdh, rsa)
        for key, stored in sealed.items():
            secret[str(key)] = open_sealed_for_device(
                str(stored), agent_id=agent_id, name=slot_sealed_name(capability, slot, str(key)),
                ecdh=ecdh, rsa=rsa)
    return {"public": dict(public), "secret": secret}
