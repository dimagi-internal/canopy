"""The vault's signed record (zk-v1 record v2): who a vault trusts, kept inside the vault.

canopy-web stores it as ``Vault.keeper_pins_zk``: a ``zk1`` value under the vault key, bound
to the name ``~keeper-pins`` and the vault's kv, so canopy-web can neither read nor change it.
Version 2 is also SIGNED by an owner or admin of the vault, so a holder of the vault key who
is not one (a member, a machine) cannot change it either:

    {"v": 2,
     "body": {"binding": <agent id | "vault:<uuid>">, "seq": <int>,
              "people":   {<user id>: {"jkt", "email", "role": "owner"|"admin"|"member",
                                       "jwk": <public JWK, required for owner/admin>}},
              "charters": [<fleet charter, as canopy-web's fleet_charters signs it>]},
     "by": <user id>, "by_jkt": <thumbprint>, "sig": <P-256 P1363, b64u>,
     "revoked": [<charter sig>, ...]}

The signature is over ``canopy-vault/v1/record|<binding>|<seq>|<b64u(sha256(canon(body)))>``,
``canon`` being JSON with sorted keys, no spaces, non-ASCII as is (the browser's
``vault/record.ts`` makes the same bytes). ``revoked`` sits outside the signature: it only
ever takes trust away (a keeper adds a withdrawn charter there when it rotates the vault),
so anyone holding the vault key may add to it, and nobody can use it to add a reader.

**What a keeper checks** (``read``): the body names this vault; the signer is an owner or
admin IN the body, whose JWK has the thumbprint it claims; the signature verifies. And, per
box (``Chain``, ``~/.canopy/vault-records.json``): the sequence never goes back, the same
sequence never names two different bodies, and a later one is signed by someone who was an
owner or admin of the last one this box accepted. A box that has never seen the vault takes
the first valid record it reads: only a holder of the vault key could have made one.

A charter counts for a vault only when it is IN that vault's record, signed by a person the
record names as owner or admin, and not revoked: the record is what binds it to this vault,
so canopy-web's word on which organisation a vault is in plays no part.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from orchestrator import vault_zk as zk

ADMIN_ROLES = ("owner", "admin")


class RecordError(Exception):
    """The record cannot be trusted. A keeper grants nothing from it."""


def canon(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(body: dict) -> str:
    return zk.b64u(hashlib.sha256(canon(body).encode("utf-8")).digest())


def record_msg(binding: str, seq: int, body: dict) -> str:
    return f"canopy-vault/v1/record|{binding}|{seq}|{digest(body)}"


def verify_p1363(public_jwk, sig: str, message: str) -> bool:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

    try:
        pub = zk.public_key_from_jwk(public_jwk)
        raw = zk.unb64u(str(sig))
        if len(raw) != 64:
            return False
        der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
        pub.verify(der, message.encode("utf-8"), ec.ECDSA(hashes.SHA256()))
    except (InvalidSignature, zk.ZkError, KeyError, TypeError, ValueError):
        return False
    return True


@dataclass
class Record:
    """A record as a keeper reads it. ``signed`` is False for a v1 record (people only)."""
    people: dict = field(default_factory=dict)       # {uid: {"jkt", "email", "role"?}}
    charters: list = field(default_factory=list)     # verified, not revoked
    revoked: list = field(default_factory=list)
    signed: bool = False
    seq: int = 0
    admins: list = field(default_factory=list)       # owner/admin thumbprints
    digest: str = ""
    raw: Optional[dict] = None


def _admin_entry(people: dict, uid: str, jkt: str) -> bool:
    p = people.get(str(uid))
    return isinstance(p, dict) and p.get("role") in ADMIN_ROLES and p.get("jkt") == jkt


def _charter_ok(c: dict, people: dict) -> bool:
    if not isinstance(c, dict) or c.get("scope", "tree") != "tree":
        return False
    bjwk = c.get("by_public_jwk")
    try:
        bjkt = zk.jwk_thumbprint(bjwk)
    except (KeyError, TypeError, zk.ZkError):
        return False
    return (c.get("by_jkt") == bjkt and _admin_entry(people, str(c.get("by") or ""), bjkt)
            and zk.verify_charter(c, bjwk))


def parse(data, binding: str) -> Record:
    """A decrypted record. Raises RecordError for a v2 record that does not verify."""
    if not isinstance(data, dict):
        raise RecordError("the record is not an object")
    if data.get("v") != 2:
        people = data.get("people") or {}
        return Record(people={str(k): v for k, v in people.items() if isinstance(v, dict) and v.get("jkt")},
                      raw=data)
    body = data.get("body")
    if not isinstance(body, dict) or str(body.get("binding")) != str(binding):
        raise RecordError("the record names another vault")
    seq = body.get("seq")
    if not isinstance(seq, int) or seq < 1:
        raise RecordError("the record has no sequence number")
    people = {str(k): v for k, v in (body.get("people") or {}).items() if isinstance(v, dict) and v.get("jkt")}
    by, by_jkt = str(data.get("by") or ""), str(data.get("by_jkt") or "")
    signer = people.get(by) or {}
    try:
        signer_jkt = zk.jwk_thumbprint(signer.get("jwk"))
    except (KeyError, TypeError, zk.ZkError):
        raise RecordError("the record's signer has no key in it") from None
    if not (signer_jkt == by_jkt and _admin_entry(people, by, by_jkt)):
        raise RecordError("the record is not signed by an owner or admin it names")
    if not verify_p1363(signer["jwk"], str(data.get("sig") or ""), record_msg(binding, seq, body)):
        raise RecordError("the record's signature does not verify")
    revoked = [str(s) for s in data.get("revoked") or [] if isinstance(s, str)]
    charters = [c for c in body.get("charters") or []
                if _charter_ok(c, people) and str(c.get("sig")) not in revoked]
    admins = sorted(p["jkt"] for p in people.values() if p.get("role") in ADMIN_ROLES)
    return Record(people=people, charters=charters, revoked=revoked, signed=True, seq=seq,
                  admins=admins, digest=digest(body), raw=data)


class Chain:
    """What this box last accepted for each vault, so canopy-web cannot hand it an older
    record, or one signed by someone the vault's admins never named."""

    def __init__(self, path: Optional[Path] = None, *, memory: bool = False):
        """``memory``: remember for this process only (tests, a one-off read)."""
        self.path = None if memory else (path or Path.home() / ".canopy" / "vault-records.json")
        if self.path is None:
            self.data = {}
            return
        try:
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}
        if not isinstance(self.data, dict):
            self.data = {}

    def check(self, binding: str, rec: Record) -> None:
        if not rec.signed:
            last = self.data.get(str(binding))
            if last:
                raise RecordError("the vault had a signed record; an unsigned one does not replace it")
            return
        last = self.data.get(str(binding))
        if not isinstance(last, dict):
            return
        if rec.seq < int(last.get("seq") or 0):
            raise RecordError(f"the record went back from version {last.get('seq')} to {rec.seq}")
        if rec.seq == int(last.get("seq") or 0):
            if rec.digest != last.get("digest"):
                raise RecordError("two different records carry the same version")
            return
        signer = str((rec.raw or {}).get("by_jkt") or "")
        if signer not in (last.get("admins") or []):
            raise RecordError("the record was signed by someone who was not an owner or admin of it")

    def accept(self, binding: str, rec: Record) -> None:
        if not rec.signed:
            return
        self.data[str(binding)] = {"seq": rec.seq, "digest": rec.digest, "admins": rec.admins}
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, sort_keys=True), encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            pass  # the check still held for this pass; the next one checks against less


def with_revoked(data: dict, sigs) -> dict:
    """``data`` with ``sigs`` added to ``revoked`` (the signed body unchanged)."""
    out = dict(data)
    out["revoked"] = sorted(set(out.get("revoked") or []) | {str(s) for s in sigs})
    return out
