"""A chartered fleet's machine vouches for the fleet's RSA-4096 key.

A person approved the fleet's ECDH key once (a fleet charter, ``vault_zk.charter_msg``).
When the fleet later gets an RSA key, that person must approve it too, and must know it is
really the fleet's and not one canopy-web made up. The machines can tell them: this box
holds the approved key, so it says "this RSA key is ours too" under a secret only the
fleet's key and that person's vault key can agree on (``vault_zk.charter_vouch_mac``), and
their browser checks it before it signs. Nobody types a command or compares a fingerprint.

canopy-web lists the charters that want a vouch with the keeper's work (``fleet_vouches``).
Nothing it says is taken on trust. This box vouches only when:

* the charter is signed by the key canopy-web names as the signer's, so the answer is only
  ever made with a key whose owner approved this fleet;
* the charter names THIS box's ECDH key;
* the RSA key is THIS box's own, held in AWS KMS (directly or behind the root-only broker):
  read here, never from canopy-web, and shown to be held by opening a fresh secret with it.

A vouch grants nothing: without the person's own signature no keeper uses the RSA key.
"""
from __future__ import annotations

import logging
import secrets
from typing import Callable, Optional

from orchestrator import device_key
from orchestrator import vault_zk as zk

log = logging.getLogger(__name__)

#: Where a fleet's RSA key lives. A key in a file is no fleet's.
FLEET_STORES = (device_key.RSA_STORE_KMS, device_key.RSA_STORE_BROKER)


def _holds(rsa) -> bool:
    """This box can really open what is sealed to ``rsa``'s public key."""
    secret = secrets.token_bytes(32)
    return rsa.decrypt(zk.rsa_public_key_from_jwk(rsa.public_jwk).encrypt(secret, zk.oaep_padding())) == secret


def vouch(c: dict, *, ecdh, rsa) -> str:
    """The vouch for charter row ``c``, or ``ZkError`` saying why this box makes none."""
    signer = c.get("by_public_jwk")
    if not zk.verify_charter(c, signer):
        raise zk.ZkError("the charter is not signed by the key named as its signer's")
    if c["ecdh_jkt"] != ecdh.jkt:
        raise zk.ZkError("the charter names another machine's key")
    signer_point = zk.point(zk.public_key_from_jwk(signer))
    return zk.charter_vouch_mac(ecdh.derive(signer_point), ecdh.point, signer_point, c, rsa.kid)


def answer(rows: list, *, call: Callable, runner_id: str, ecdh=None, load_rsa: Optional[Callable] = None) -> int:
    """Vouch for this box's RSA key to the signer of each charter in ``rows``. Returns how
    many were sent. Best effort: a failure is one log line and never costs the keeper's pass."""
    if not rows:
        return 0
    sent = 0
    try:
        ecdh = ecdh or device_key.load_ecdh()
        rsa = (load_rsa or device_key.load_rsa)()
        if ecdh is None or rsa is None or rsa.store not in FLEET_STORES:
            log.info("fleet vouch: this machine holds no fleet RSA key; nothing to vouch for")
            return 0
        if not _holds(rsa):
            log.warning("fleet vouch: this machine cannot open what is sealed to its own RSA key; not vouching")
            return 0
    except Exception as e:  # noqa: BLE001 — the keeper's own work must still run
        log.warning("fleet vouch: could not use this machine's keys: %s", type(e).__name__)
        return 0
    for c in rows:
        try:
            if c.get("rsa_kid") != rsa.kid:
                raise zk.ZkError("the RSA key canopy-web shows for the fleet is not this machine's")
            mac = vouch(c, ecdh=ecdh, rsa=rsa)
            call("PUT", f"/api/harness/runners/{runner_id}/vault-keeper/fleet-vouches/{c['id']}",
                 {"rsa_kid": rsa.kid, "mac": mac})
            sent += 1
        except Exception as e:  # noqa: BLE001 — as above
            log.warning("fleet vouch: not made for one charter: %s",
                        str(e).splitlines()[0][:200] if str(e) else type(e).__name__)
    return sent
