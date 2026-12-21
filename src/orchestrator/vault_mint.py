"""Store what canopy-web makes for an agent, from the machine that asked, in one step.

canopy-web never holds an agent's vault key, so a value it makes at the agent's own request —
a test person's token, the agent's own login rotated after a leak — is locked to the ONE machine
that asked (its device key) and kept a few minutes as a mint record. This module is the client
half (canopy-web: ``apps/agents/credentials/agent_mints.py``):

1. ask, with this machine's device proof (``DPoP`` or ``X-Canopy-Aws-Proof``, the proof a
   credential resolve sends: :func:`device_key.proof_or_reason`);
2. open the value with this machine's own key (:func:`cred_resolve.open_sealed_for_device`),
   unwrap the vault key from the machine's copy that came with it
   (:func:`cred_resolve.unwrap_device_vk`) and encrypt the value ``zk1`` under it, bound to the
   agent, name and kv (:func:`vault_zk.encrypt_value`);
3. store it: ``PUT /api/agents/<slug>/vault/mints/<id>`` with a fresh proof.

If 2 or 3 fails the record is given up (``DELETE``), which makes canopy-web undo what it made
(the token revoked, a test person made for it removed), so nothing is left half-written. The
value never leaves memory: nothing here prints, logs or returns it.
"""
from __future__ import annotations

from orchestrator import canopy_web, cred_resolve, device_key


class MintError(canopy_web.CanopyError):
    """The value was not stored; the message says why and what was undone. Never a value."""


def _proof(method: str, path: str, base_url: str | None) -> dict:
    url = canopy_web.resolve_base_url(base_url) + path
    headers, missing = device_key.proof_or_reason(method, url)
    if not headers:
        raise MintError(
            "this needs a machine that runs the agent and can prove it with its device key, and "
            f"this one cannot ({missing or 'no device key'}): run it on one of the agent's runners, "
            "or enroll this machine (`canopy vault device --enroll`) and have it approved")
    turn = cred_resolve.current_turn_id()
    if turn:
        headers[cred_resolve.TURN_HEADER] = turn
    return headers


def _mint_of(body: dict) -> dict:
    mint = body.get("mint") if isinstance(body, dict) else None
    need = ("id", "agent", "agent_id", "name", "kv", "value_sealed", "wrap")
    if not isinstance(mint, dict) or any(k not in mint for k in need):
        raise MintError("canopy-web made nothing to store (no `mint` in its answer) — an older "
                        "canopy-web; nothing was written")
    return mint


def encrypt_for_vault(mint: dict, *, ecdh=None, rsa=None) -> str:
    """The minted value as ``zk1`` under the vault key: opened with this machine's own key,
    re-encrypted under the key unwrapped from this machine's copy. Raises CanopyError."""
    from orchestrator import vault_zk as zk

    agent_id, name, kv = str(mint["agent_id"]), str(mint["name"]), mint["kv"]
    plaintext = cred_resolve.open_sealed_for_device(str(mint["value_sealed"]), agent_id=agent_id, name=name,
                                                    ecdh=ecdh, rsa=rsa)
    vk = cred_resolve.unwrap_device_vk(mint["wrap"], agent_id=agent_id, kv=kv, ecdh=ecdh, rsa=rsa)
    try:
        return zk.encrypt_value(vk, agent_id, name, kv, plaintext)
    except zk.ZkError as e:
        raise MintError(f"could not encrypt {name} under the vault key: {e}") from None
    finally:
        plaintext = vk = None


def ask_and_store(method: str, path: str, body=None, *, token: str | None = None,
                  base_url: str | None = None, transport: canopy_web.Transport | None = None) -> dict:
    """Ask canopy-web to make a value (``method path body``, with this machine's proof), then store
    it under the agent's vault key. Returns canopy-web's answer to the ask (without the sealed
    value or the wrap) plus ``stored`` (the store's answer). Raises MintError having given the
    value up, so canopy-web undoes what it made."""
    answer = canopy_web.call(method, path, body, token=token, base_url=base_url, transport=transport,
                             headers=_proof(method, path, base_url))
    mint = _mint_of(answer)
    store = f"/api/agents/{mint['agent']}/vault/mints/{mint['id']}"
    try:
        value_zk = encrypt_for_vault(mint)
        stored = canopy_web.call("PUT", store, {"kv": mint["kv"], "value_zk": value_zk}, token=token,
                                 base_url=base_url, transport=transport, headers=_proof("PUT", store, base_url))
    except Exception as e:  # noqa: BLE001 — whatever failed, give the value up before saying so
        undone = _give_up(mint["agent"], mint["id"], token=token, base_url=base_url, transport=transport)
        raise MintError(f"{mint['name']} was not stored ({str(e)[:300]}); {undone}") from None
    public = {k: v for k, v in mint.items() if k not in ("value_sealed", "wrap")}
    out = {k: v for k, v in answer.items() if k != "mint"}
    return {**out, "mint": public, "stored": stored}


def _give_up(agent: str, mint_id: str, *, token, base_url, transport) -> str:
    try:
        canopy_web.call("DELETE", f"/api/agents/{agent}/vault/mints/{mint_id}", token=token, base_url=base_url,
                        transport=transport)
    except canopy_web.CanopyError as e:
        return (f"giving it up failed too ({str(e)[:160]}); canopy-web undoes it by itself when the "
                "record expires in a few minutes")
    return "it was given up, so canopy-web undid what it made"
