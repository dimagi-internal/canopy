"""Who a box will seal a v3 connection to, and whose v3 envelope it will read: ``trust``'s rules
(the owner's signed statement decides, never canopy-web's list; pins only move forward; a
whole read before any use) with connections v3's keys. canopy-web's ``v3`` member says who is
named how; here it only ever NARROWS.

* The owner is known by ``owner_key`` (the jkt of their P-256 person key, sealed in the
  ``refresh`` plaintext). Their RSA key, which signs a v3 statement and their writes and
  receives their entry, counts only once their P-256 key's zk-v3 §4 binding of it verifies
  (:func:`owner_rsa`), and the statement only when its ``by_kid`` is that key.
* A writer (reference §4, canopy-web ``recipients.writer_provable_v3``): the owner's RSA key as
  ``member``; canopy-web under its recipient kid (``canopy_web``) signing with the key
  ``canopy_web_signer`` names, only while the statement names both; or a machine signing with
  the key its target names, that key in ``my_computers`` or vouched for.
* Vouched for (reference §3): an endorsement v3 of exactly that key (``kind`` device,
  ``target`` = ``key_jkt`` = its kid, ``key_alg`` what the key receives), for an agent the
  statement lists, by the owner or a person ``endorsers`` names, each known by their P-256 key
  (an ``rsa-pss-4096`` endorsement through that person's binding: ``vault_zk.v3_endorsement_signer``).
* A recipient: the owner's RSA key; canopy-web's recipient key under ``canopy_web``; a machine
  the statement allows, by the key and alg canopy-web names for it (``rsa-oaep-4096`` to an RSA
  key, ``ecdh-es`` to a P-256 one).

Malformed input admits nobody and does not crash: a writer check answers False, and the rest
raises :class:`trust.TrustError`.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from orchestrator import device_key
from orchestrator import vault_zk as zk
from orchestrator.connections import trust, wire, wire_v3
from orchestrator.connections.trust import TrustError

if TYPE_CHECKING:
    from orchestrator.vault_keeper import KeepResult


def _v3(material) -> dict:
    v3 = material.get("v3") if isinstance(material, dict) else None
    if not isinstance(v3, dict):
        raise TrustError("bad-material", "canopy-web's v3 answer is not an object")
    return v3


def _rows(material) -> list:
    rows = _v3(material).get("recipients")
    return rows if isinstance(rows, list) else []


def owner_rsa(material: dict, owner_jkt: str) -> dict:
    """The owner's RSA public key, once the P-256 key ``owner_jkt`` names (canopy-web's
    ``owner.public_jwk``, which must be that key) binds it for the owner's user id."""
    owner_ec = trust._owner_key(trust._material(material), owner_jkt)
    owner_id = trust._owner_id(material)
    shown = _v3(material).get("owner_rsa")
    if owner_ec is None or not owner_id or not isinstance(shown, dict):
        raise TrustError("bad-owner-key", "canopy-web shows no RSA key for the owner the envelope names")
    try:
        jwk = wire_v3.public_jwk(shown.get("public_jwk"))
    except ValueError:
        raise TrustError("bad-owner-key", "the owner's RSA key is not an RSA-4096 public key") from None
    if jwk["kty"] != "RSA" or shown.get("kid") != zk.kid(jwk) \
            or not zk.verify_rsa_binding(owner_id, owner_ec, jwk, shown.get("binding")):
        raise TrustError("bad-owner-key", "the owner's RSA key is not bound by the P-256 key the envelope names")
    return jwk


def verified_statement(material: dict, *, owner_jkt: str, pins: dict) -> tuple[dict, dict]:
    """``(statement, owner's RSA key)``: the v3 statement in ``material`` once it is signed by
    the owner's bound RSA key, about this connection and account, and no older than ``pins``
    holds (and the binding is this connection's)."""
    owner_key = owner_rsa(material, owner_jkt)
    statement = material.get("statement")
    try:
        wire_v3.check_statement(statement, connection_id=material.get("id"), account_id=material.get("account_id"))
        if material.get("binding") != wire.binding_id(material.get("id")):
            raise wire.WireError("bad-binding", "the binding is not this connection's")
    except wire.WireError as e:
        raise TrustError(e.code, e.detail) from None
    if not wire_v3.verify_statement(statement, material.get("statement_sig"), owner_key):
        raise TrustError("bad-statement-sig", "the statement's signature does not verify against the owner's RSA key")
    cid = statement["connection"]
    if cid in pins:
        trust._check_pin(pins[cid], owner_jkt=owner_jkt, version=statement["version"], v=3)
    return statement, owner_key


def _alg_for(jwk: dict) -> str:
    return zk.ALG_RSA_OAEP if jwk.get("kty") == "RSA" else zk.ALG_ECDH_ES


def _vouched_for(kid: str, alg: str, material: dict, statement: dict, owner_jkt: str) -> bool:
    """An endorsement v3 of exactly the key ``kid`` receiving ``alg``, for an agent the statement
    lists, by the owner or a person it names as an endorser (known by their P-256 key)."""
    vouchers = {owner_jkt, *statement["endorsers"]}
    for e in trust._listed(material, "endorsements"):
        if not isinstance(e, dict) or e.get("v") != 3 or e.get("key_alg") != alg \
                or (e.get("kind"), e.get("target"), e.get("key_jkt")) != ("device", kid, kid):
            continue
        agent = str(e.get("agent_id") or "")
        if agent in statement["agents"] and zk.v3_endorsement_signer(e, agent) in vouchers:
            return True
    return False


def _device_allowed(kid: str, alg: str, material: dict, statement: dict, owner_jkt: str) -> bool:
    return kid in statement["my_computers"] or _vouched_for(kid, alg, material, statement, owner_jkt)


def _names_canopy_web(statement: dict, target) -> bool:
    return "canopy_web" in statement and target == statement["canopy_web"]


def writer_allowed(by: dict, material: dict, statement: dict, *, owner_jkt: str, owner_key: dict) -> bool:
    """May ``by`` (what ``wire_v3.open_envelope`` returned) have written this envelope? Judged
    from its key and the statement, never from today's recipients. Never raises."""
    try:
        wire_v3.statement_shape(statement)
        kind, target = by.get("kind"), by.get("target")
        key = wire_v3.kid_of(by.get("public_jwk"))
        if not key or not isinstance(target, str):
            return False
        if kind == "member":
            return target == trust._owner_id(material) and key == zk.kid(owner_key)
        if kind != "device":
            return False
        if _names_canopy_web(statement, target):
            return key == statement["canopy_web_signer"]
        return key == target and _device_allowed(target, _alg_for(by["public_jwk"]), material, statement, owner_jkt)
    except (TrustError, wire.WireError, zk.ZkError, AttributeError, KeyError, TypeError, ValueError):
        return False


def _who(row: dict) -> str:
    return trust._who(row)


def allowed(material: dict, statement: dict, *, owner_jkt: str, owner_key: dict,
            res: KeepResult) -> dict[tuple[str, str], tuple[dict, str]]:
    """``{(kind, target): (public_jwk, alg)}``: everyone this box may seal a v3 envelope to, among
    those canopy-web names (``v3.recipients``), plus the owner. Why a named one was left out
    goes in ``res.skipped``."""
    wire_v3.statement_shape(statement)
    owner_id = trust._owner_id(material)
    out: dict[tuple[str, str], tuple[dict, str]] = {}
    if owner_id:
        out[("member", owner_id)] = (owner_key, zk.ALG_RSA_OAEP)
    for row in _rows(material):
        if not isinstance(row, dict):
            res.skipped.append("canopy-web sent a malformed recipient")
            continue
        kind, target, alg = row.get("kind"), row.get("target"), row.get("alg")
        if kind == "member":
            if target != owner_id or alg != zk.ALG_RSA_OAEP or wire_v3.kid_of(row.get("public_jwk")) != zk.kid(owner_key):
                res.skipped.append(f"{_who(row)}: a connection is sealed to no member but its owner, by their RSA key")
            continue
        try:
            jwk = wire_v3.public_jwk(row.get("public_jwk"))
        except ValueError:
            jwk = None
        if kind != "device" or jwk is None or not isinstance(target, str) or zk.kid(jwk) != target \
                or alg != _alg_for(jwk):
            res.skipped.append(f"{_who(row)}: canopy-web sent no key with that kid for that alg")
        elif (_names_canopy_web(statement, target) and alg == zk.ALG_RSA_OAEP) \
                or _device_allowed(target, alg, material, statement, owner_jkt):
            out[("device", target)] = (jwk, alg)
        else:
            res.skipped.append(f"{_who(row)}: neither in the owner's statement nor endorsed (v3) for an "
                               "agent it lists by someone it names")
    return out


def refuse_unallowed(rows, allowed: dict) -> list[tuple[str, str, dict, str]]:
    """``(kind, target, public_jwk, alg)`` for each of ``rows`` (``v3.recipients``), each once.
    Any row ``allowed`` does not hold by that target, key and alg refuses the whole seal with
    ``zk_unendorsed_recipient``."""
    if not isinstance(rows, list):
        raise TrustError(trust.UNENDORSED, "the recipients are not a list")
    out: dict[tuple[str, str], tuple[str, str, dict, str]] = {}
    for row in rows:
        kind, target = (row.get("kind"), row.get("target")) if isinstance(row, dict) else (None, None)
        want = allowed.get((kind, target)) if isinstance(kind, str) and isinstance(target, str) else None
        if want is None or wire_v3.kid_of(row.get("public_jwk")) != zk.kid(want[0]) or row.get("alg") != want[1]:
            raise TrustError(trust.UNENDORSED, f"{_who(row) if isinstance(row, dict) else 'a recipient'} is not "
                                               "one the owner's statement allows")
        out[(kind, target)] = (kind, target, want[0], want[1])
    return list(out.values())


def held(material: dict) -> set:
    """Who holds the stored ``refresh`` envelope now: ``(kind, target)`` of each entry."""
    return {(e["kind"], e["target"]) for e in wire_v3.sealed_entries(material.get("sealed"))}


def listed_holders(material: dict) -> list:
    """The ``v3.recipients`` rows canopy-web names that hold the envelope now."""
    have = held(material)
    return [r for r in _rows(material)
            if isinstance(r, dict) and isinstance(r.get("kind"), str) and isinstance(r.get("target"), str)
            and (r["kind"], r["target"]) in have]


def signer(material: dict, *, ecdh, rsa) -> wire_v3.Signer:
    """This machine as a v3 writer, by canopy-web's ``v3.you`` and the keys it holds: its RSA key
    signing ``rsa-pss-4096`` when ``you`` names it, else its P-256 key signing ``es256`` (a
    machine with no approved RSA key yet). Refuses (``cannot-sign``) a key store that cannot
    sign: a KMS ``ENCRYPT_DECRYPT`` key, the broker, hardware P-256."""
    you = _v3(material).get("you")
    if not isinstance(you, dict):
        raise TrustError("bad-material", "canopy-web did not say how this machine is named in a v3 connection")
    target, jwk = you.get("target"), you.get("public_jwk")
    if rsa is not None and target == rsa.kid:
        if wire_v3.kid_of(jwk) != rsa.kid or you.get("sig_alg") != zk.SIG_RSA_PSS:
            raise TrustError("bad-material", "canopy-web names this machine's RSA key with another key or alg")
        if not rsa.can_sign:
            raise TrustError("cannot-sign", f"this machine's RSA key ({rsa.store or rsa.kind}) decrypts only, so "
                                            "it cannot sign a connections v3 write")
        return wire_v3.Signer(rsa.kid, wire_v3.public_jwk(rsa.public_jwk), zk.SIG_RSA_PSS, rsa.sign)
    if ecdh is not None and target == ecdh.jkt:
        if wire_v3.kid_of(jwk) != ecdh.jkt or you.get("sig_alg") != zk.SIG_ES256:
            raise TrustError("bad-material", "canopy-web names this machine's P-256 key with another key or alg")
        if not getattr(ecdh, "can_sign", False):
            raise TrustError("cannot-sign", f"this machine's {ecdh.kind} P-256 key cannot sign, and it has no RSA "
                                            "key canopy-web names: it cannot write a connections v3 envelope")
        return wire_v3.Signer(ecdh.jkt, wire_v3.public_jwk(ecdh.public_jwk), zk.SIG_ES256, ecdh.sign)
    raise TrustError("not-for-me", "canopy-web names this machine by a key it does not hold")


def reader_keys(ecdh, rsa) -> dict:
    return {"EC": ecdh, "RSA": rsa}


def load_rsa(ecdh):
    """This machine's RSA key, or None (none here, or one that will not load: whatever it would
    have opened then refuses as ``not-for-me``)."""
    try:
        return device_key.load_rsa(ecdh_loader=lambda: ecdh)
    except device_key.DeviceKeyError:
        return None
