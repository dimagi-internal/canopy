"""A v3 connection's wire format, client side: the RSA grant statement, ``zks3`` envelopes and
the writer signatures that replace v1's writer MACs (connections v3).

The NORMATIVE definition is canopy-web ``docs/vault/connections-v3/connections_v3_reference.py``
and its vectors; ``tests/fixtures/vault_zk/`` holds verbatim copies and
``tests/test_connections_v3_wire.py`` reproduces them byte for byte. It is v1 (``wire.py``) with
zk-v3's registry in place of fixed P-256; what this file does not say is v1's:

* envelopes — zk-v3 §6 ``zks3`` values at kv 0, named ``refresh`` / ``access``, an ``alg`` per
  entry: a machine by its RSA kid (``rsa-oaep-4096``) or, with none yet, its ECDH jkt
  (``ecdh-es``); the owner (``member``, their user id) by their RSA key; canopy-web by its RSA
  recipient kid. The plaintexts are v1's, ``"v": 1`` included.
* grant statement — ``"v": 3``, ``sig_alg`` ``rsa-pss-4096``, ``by_kid`` the owner's RSA kid,
  optionally both ``canopy_web`` and ``canopy_web_signer``; signed over
  ``"canopy-connections/v3/grant|" + canonical(st)`` by the owner's RSA key, which a reader
  trusts only through its zk-v3 §4 binding by the P-256 key ``owner_key`` names.
* writer sig — ``{v: 3, by, sig_alg, expect, entries, sig}``: one signature per write over
  ``"canopy-connections/v3/envelope|" + canonical({binding, by, entries, expect, name, sig_alg,
  v: 3})``, ``entries`` the sorted ``{kind, target, digest}`` of every entry written.

The checks mirror canopy-web ``apps/connections/wire_v3.py``. A reader fails closed: anything
malformed is a :class:`wire.WireError`, never a crash. Whom a writer may be and whom an
envelope may be sealed to is ``trust_v3``'s to judge against the statement.
"""
from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Callable
from dataclasses import dataclass

from orchestrator import device_key
from orchestrator import vault_zk as zk
from orchestrator.connections import wire
from orchestrator.connections.wire import WireError

STATEMENT_PREFIX = "canopy-connections/v3/grant|"
ENVELOPE_PREFIX = "canopy-connections/v3/envelope|"
KV = wire.KV
#: What signs a v3 statement: the owner's RSA person key.
STATEMENT_SIG_ALG = zk.SIG_RSA_PSS
#: The algs a v3 entry is made with, and the key type each needs.
ENTRY_ALGS = {zk.ALG_RSA_OAEP: "RSA", zk.ALG_ECDH_ES: "EC"}
#: The signature each key type makes.
SIG_FOR_KTY = {"RSA": zk.SIG_RSA_PSS, "EC": zk.SIG_ES256}
_SIG_BYTES = {zk.SIG_RSA_PSS: zk.RSA_BYTES, zk.SIG_ES256: 64}

_STATEMENT_KEYS = frozenset({"account_id", "agents", "by_kid", "connection", "endorsers", "my_computers",
                             "sig_alg", "v", "version"})
#: canopy-web's recipient and signing keys: both or neither.
SERVER_KEYS = frozenset({"canopy_web", "canopy_web_signer"})
_SIG_KEYS = frozenset({"v", "by", "sig_alg", "expect", "entries", "sig"})
_BY_KEYS = frozenset({"kind", "target", "public_jwk"})
_SIGNED_ENTRY_KEYS = frozenset({"kind", "target", "digest"})
_RSA_JWK_KEYS = frozenset({"kty", "n", "e"})
_ENTRY_KEYS = {zk.ALG_RSA_OAEP: frozenset({"kind", "target", "alg", "kid", "wk", "n", "ct"}),
               zk.ALG_ECDH_ES: frozenset({"kind", "target", "alg", "epk", "n", "ct"})}
_SEALED_KEYS = frozenset({"v", "kv", "r"})


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def is_v3_material(material) -> bool:
    """Does canopy-web serve ``material`` as a v3 connection? It adds ``v3`` for exactly those
    (and never for v1, whose answer is unchanged)."""
    return isinstance(material, dict) and "v3" in material


# ──────────────────────────────────────────────────────────────────────────────
# keys
# ──────────────────────────────────────────────────────────────────────────────

def public_jwk(jwk) -> dict:
    """A fresh copy of ``jwk`` if it is exactly an RSA-4096 (e = 65537) public JWK
    ``{kty, n, e}`` or a P-256 one ``{kty, crv, x, y}``; ValueError otherwise."""
    if isinstance(jwk, dict) and jwk.get("kty") == "RSA":
        if set(jwk) != _RSA_JWK_KEYS or not all(isinstance(jwk[k], str) for k in ("n", "e")):
            raise ValueError("not exactly an RSA public JWK {kty, n, e}")
        try:
            zk.rsa_public_key_from_jwk(jwk)
        except (zk.ZkError, ValueError, binascii.Error) as e:
            raise ValueError(str(e)) from None
        return {"kty": "RSA", "n": jwk["n"], "e": jwk["e"]}
    return dict(wire._public_jwk(jwk))


def kid_of(jwk) -> str:
    """The RFC 7638 thumbprint of an exact RSA-4096 or P-256 public JWK; "" for anything else."""
    try:
        return zk.kid(public_jwk(jwk))
    except (ValueError, zk.ZkError, KeyError, TypeError):
        return ""


def kty_of(jwk) -> str:
    return jwk.get("kty") if isinstance(jwk, dict) else ""


# ──────────────────────────────────────────────────────────────────────────────
# the grant statement (reference §3)
# ──────────────────────────────────────────────────────────────────────────────

def statement_msg(st: dict) -> bytes:
    return (STATEMENT_PREFIX + canonical(st)).encode("utf-8")


def _bad_statement(detail: str) -> WireError:
    return WireError("bad-statement", detail)


def statement_shape(st) -> dict:
    """``st`` if it is shaped as a v3 statement; ``WireError("bad-statement")`` otherwise."""
    if not isinstance(st, dict) or not _STATEMENT_KEYS <= set(st) <= _STATEMENT_KEYS | SERVER_KEYS:
        raise _bad_statement(f"a v3 statement has exactly {sorted(_STATEMENT_KEYS)} and optionally both of "
                             f"{sorted(SERVER_KEYS)}")
    if type(st["v"]) is not int or st["v"] != 3:
        raise _bad_statement("v must be 3")
    if st["sig_alg"] != STATEMENT_SIG_ALG:
        raise _bad_statement(f"sig_alg must be {STATEMENT_SIG_ALG}")
    if not isinstance(st["by_kid"], str) or not wire._B64U_32.fullmatch(st["by_kid"]):
        raise _bad_statement("by_kid must be a 43-character thumbprint")
    present = SERVER_KEYS & set(st)
    if present and present != SERVER_KEYS:
        raise _bad_statement("canopy_web and canopy_web_signer come together")
    for k in sorted(present):
        if not (isinstance(st[k], str) and wire._B64U_32.fullmatch(st[k])):
            raise _bad_statement(f"{k} must be a 43-character thumbprint when present")
    if type(st["version"]) is not int or st["version"] < 1:
        raise _bad_statement("version must be a whole number of at least 1")
    if not isinstance(st["account_id"], str) or not wire._ACCOUNT_ID.fullmatch(st["account_id"]):
        raise _bad_statement("account_id must be 1-255 printable ASCII characters without quotes or backslashes")
    if not isinstance(st["connection"], str) or not wire._CANONICAL_UUID.fullmatch(st["connection"]):
        raise _bad_statement("connection must be a lower-case hyphenated uuid")
    wire._sorted_unique(st["agents"], wire._DECIMAL_ID, "agents")
    wire._sorted_unique(st["my_computers"], wire._B64U_32, "my_computers")
    wire._sorted_unique(st["endorsers"], wire._B64U_32, "endorsers")
    return st


def check_statement(st: dict, *, connection_id: str, account_id: str) -> dict:
    """``st`` if it is a well-formed v3 statement about THIS connection and account."""
    statement_shape(st)
    if st["connection"] != wire.binding_id(connection_id).split(":", 1)[1]:
        raise _bad_statement("it names another connection")
    if st["account_id"] != account_id:
        raise _bad_statement("it names another account")
    return st


def verify_statement(st: dict, sig: str, owner_rsa_jwk: dict) -> bool:
    """Is ``sig`` the ``rsa-pss-4096`` signature over the v3 statement ``st`` by
    ``owner_rsa_jwk``, the key this READER trusts for the owner (never one from ``st``), and is
    ``st`` its ``by_kid``'s? Never raises."""
    try:
        statement_shape(st)
        jwk = public_jwk(owner_rsa_jwk)
        if jwk["kty"] != "RSA" or st["by_kid"] != zk.kid(jwk):
            return False
        raw = wire._b64u_strict(sig, zk.RSA_BYTES)
        return zk.sig_alg(STATEMENT_SIG_ALG).verify(jwk, statement_msg(st).decode("utf-8"), raw)
    except (WireError, zk.ZkError, ValueError, TypeError, KeyError):
        return False


# ──────────────────────────────────────────────────────────────────────────────
# envelopes (reference §2)
# ──────────────────────────────────────────────────────────────────────────────

def entry_digest(entry: dict) -> str:
    return wire.entry_digest(entry)


def sealed_entries(value) -> list[dict]:
    """The recipient entries of a well-formed ``zks3`` value at kv 0, each recipient once and
    each entry exactly its alg's fields; ``WireError("bad-envelope")`` otherwise."""
    bad = WireError("bad-envelope", "not a zks3 value at kv 0 with well-formed recipients")
    if not isinstance(value, str) or not value.startswith(zk.SEALED_V3_PREFIX):
        raise bad
    payload = value[len(zk.SEALED_V3_PREFIX):]
    if not wire._B64U.fullmatch(payload) or len(payload) % 4 == 1:
        raise bad
    try:
        body = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)).decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeDecodeError):
        raise bad from None
    if not isinstance(body, dict) or set(body) != _SEALED_KEYS or type(body["v"]) is not int or body["v"] != 3 \
            or type(body["kv"]) is not int or body["kv"] != KV or not isinstance(body["r"], list) \
            or not 1 <= len(body["r"]) <= wire.MAX_LISTED:
        raise bad
    seen = set()
    for e in body["r"]:
        if not isinstance(e, dict) or e.get("alg") not in _ENTRY_KEYS or set(e) != _ENTRY_KEYS[e["alg"]] \
                or not all(isinstance(e[k], str) for k in e):
            raise bad
        seen.add((e["kind"], e["target"]))
    if len(seen) != len(body["r"]):
        raise bad
    return body["r"]


def signed_entries(value: str) -> list[dict]:
    """``[{kind, target, digest}]`` of every entry of ``value``, sorted: what a writer signs."""
    return sorted(({"kind": e["kind"], "target": e["target"], "digest": entry_digest(e)}
                   for e in sealed_entries(value)), key=lambda e: (e["kind"], e["target"]))


def envelope_msg(binding: str, name: str, by: dict, sig_alg: str, expect: str, entries: list) -> bytes:
    return (ENVELOPE_PREFIX + canonical({"binding": binding, "by": by, "entries": entries, "expect": expect,
                                         "name": name, "sig_alg": sig_alg, "v": 3})).encode("utf-8")


def _bad_sig(detail: str) -> WireError:
    return WireError("bad-sig", detail)


def check_writer_sig(value: str, sig) -> dict:
    """``sig`` if its structure fits the ``zks3`` envelope ``value``: a writer named by a key, the
    registry signature that key makes, every entry of ``value`` listed with its digest (more may
    be: a recipient dropped since). Whether it verifies, and whether the writer may write, is the
    caller's."""
    if not isinstance(sig, dict) or set(sig) != _SIG_KEYS or type(sig["v"]) is not int or sig["v"] != 3:
        raise _bad_sig(f"a v3 writer sig is exactly {sorted(_SIG_KEYS)}, v 3")
    by = sig["by"]
    if not isinstance(by, dict) or set(by) != _BY_KEYS:
        raise _bad_sig("by must be an object with exactly ['kind', 'public_jwk', 'target']")
    try:
        jwk = public_jwk(by["public_jwk"])
    except ValueError as e:
        raise _bad_sig(f"by.public_jwk: {e}") from None
    if sig["sig_alg"] != SIG_FOR_KTY[jwk["kty"]]:
        raise _bad_sig(f"by.public_jwk is not a key that makes {str(sig['sig_alg'])[:40]}")
    try:
        wire._b64u_strict(sig["sig"], _SIG_BYTES[sig["sig_alg"]])
    except ValueError:
        raise _bad_sig("sig is not the length its alg makes") from None
    if by["kind"] == "member":
        if not isinstance(by["target"], str) or not wire._DECIMAL_ID.fullmatch(by["target"]):
            raise _bad_sig("a member writer's target must be a user id")
    elif by["kind"] == "device":
        if not isinstance(by["target"], str) or not wire._B64U_32.fullmatch(by["target"]):
            raise _bad_sig("a device writer's target must be a key thumbprint")
    else:
        raise _bad_sig("by.kind must be device or member")
    if not isinstance(sig["expect"], str) or not (sig["expect"] == "" or wire._DIGEST.fullmatch(sig["expect"])):
        raise _bad_sig("expect must be a sealed digest (64 lower-case hex) or empty")
    entries = sig["entries"]
    if not isinstance(entries, list) or len(entries) > wire.MAX_LISTED:
        raise _bad_sig(f"entries must be a list of at most {wire.MAX_LISTED}")
    for i, e in enumerate(entries):
        if not isinstance(e, dict) or set(e) != _SIGNED_ENTRY_KEYS or not all(isinstance(e[k], str) for k in e) \
                or not wire._DIGEST.fullmatch(e["digest"]):
            raise _bad_sig(f"entries[{i}] must be exactly {{kind, target, digest}}")
    keys = [(e["kind"], e["target"]) for e in entries]
    if keys != sorted(set(keys)):
        raise _bad_sig("entries must be sorted by (kind, target), once each")
    if any(e not in entries for e in signed_entries(value)):
        raise _bad_sig("entries must list every recipient of the envelope with its digest")
    return sig


def signature_verifies(sig: dict, *, binding: str, name: str) -> bool:
    """A shape-checked sig's signature over what it lists. Never raises."""
    try:
        msg = envelope_msg(binding, name, sig["by"], sig["sig_alg"], sig["expect"], sig["entries"])
        return zk.sig_alg(sig["sig_alg"]).verify(public_jwk(sig["by"]["public_jwk"]), msg.decode("utf-8"),
                                                 zk.unb64u(sig["sig"]))
    except (KeyError, TypeError, ValueError, zk.ZkError):
        return False


@dataclass(frozen=True)
class Signer:
    """This machine as a v3 writer: ``target`` and ``public_jwk`` go in ``by``, ``sign(msg)``
    makes ``sig_alg`` (``rsa-pss-4096`` by its RSA key, or ``es256`` by its P-256 key while it
    has none)."""

    target: str
    public_jwk: dict
    sig_alg: str
    sign: Callable[[bytes], bytes]


def _check_recipients(recipients) -> list[tuple[str, str, dict, str]]:
    bad = WireError("bad-recipient", "a recipient is (kind, target, public JWK, alg): a device named by the kid of "
                                     "the key its alg needs, a member by a user id, each once")
    if not isinstance(recipients, list) or not 1 <= len(recipients) <= wire.MAX_LISTED:
        raise WireError("bad-recipient", f"an envelope has 1-{wire.MAX_LISTED} recipients")
    out, seen = [], set()
    for r in recipients:
        try:
            kind, target, jwk, alg = r
            jwk = public_jwk(jwk)
        except (ValueError, TypeError):
            raise bad from None
        if alg not in ENTRY_ALGS or jwk["kty"] != ENTRY_ALGS[alg] or (kind, target) in seen:
            raise bad
        if kind == "device":
            ok = isinstance(target, str) and target == zk.kid(jwk)
        elif kind == "member":
            ok = isinstance(target, str) and bool(wire._DECIMAL_ID.fullmatch(target))
        else:
            ok = False
        if not ok:
            raise bad
        seen.add((kind, target))
        out.append((kind, target, jwk, alg))
    return out


def seal_envelope(binding: str, name: str, plaintext: dict, recipients: list, *, signer: Signer,
                  expect: str) -> tuple[str, dict]:
    """``(value, sig)``: ``plaintext`` sealed as ``zks3`` to ``recipients`` (``(kind, target,
    public_jwk, alg)`` each, the alg canopy-web names for it) and ``signer``'s v3 writer
    signature over every entry. ``expect`` is the digest of the envelope this write replaces, or
    "". Whether a recipient is allowed is the caller's to judge."""
    wire._check_binding(binding)
    wire._check_name(name)
    wire._check_expect(expect)
    if not isinstance(plaintext, dict):
        raise WireError("bad-plaintext", "an envelope's plaintext is a JSON object")
    try:
        by_jwk = public_jwk(signer.public_jwk)
    except ValueError:
        raise WireError("bad-writer", "a writer signs with an RSA-4096 or P-256 key") from None
    if signer.sig_alg != SIG_FOR_KTY[by_jwk["kty"]] or signer.target != zk.kid(by_jwk):
        raise WireError("bad-writer", "a machine signs with the key its target names, by the alg that key makes")
    rows = _check_recipients(recipients)
    text = json.dumps(plaintext, separators=(",", ":")).encode("utf-8")
    aad = zk.value_aad(binding, name, KV)
    try:
        entries = [{"kind": kind, "target": target,
                    **zk.seal_envelope(alg, text, jwk, zk.v3_info(zk.seal_info(binding, name, KV, kind, target), alg),
                                       aad)}
                   for kind, target, jwk, alg in rows]
    except zk.ZkError as e:
        raise WireError("bad-recipient", str(e)) from None
    value = zk.SEALED_V3_PREFIX + zk.b64u(json.dumps({"v": 3, "kv": KV, "r": entries},
                                                     separators=(",", ":")).encode("utf-8"))
    by = {"kind": "device", "target": signer.target, "public_jwk": by_jwk}
    listed = signed_entries(value)
    try:
        raw = signer.sign(envelope_msg(binding, name, by, signer.sig_alg, expect, listed))
    except device_key.DeviceKeyError as e:
        raise WireError("device-key", str(e)) from None
    return value, {"v": 3, "by": by, "sig_alg": signer.sig_alg, "expect": expect, "entries": listed,
                   "sig": zk.b64u(raw)}


def own_entry(value: str, keys: dict) -> dict | None:
    """This machine's device entry of ``value``: the one named by the kid of a key it holds
    (``keys``: ``{"RSA": rsa, "EC": ecdh}``, either may be None) and made with the alg that key
    receives. The RSA one first."""
    entries = sealed_entries(value)
    for kty in ("RSA", "EC"):
        key = keys.get(kty)
        if key is None:
            continue
        mine = zk.reader_kid(key)
        for e in entries:
            if e["kind"] == "device" and e["target"] == mine and ENTRY_ALGS[e["alg"]] == kty:
                return e
    return None


def open_envelope(value: str, sig, *, binding: str, name: str, keys: dict) -> tuple[dict, dict]:
    """``(plaintext, by)``: this machine's entry of ``value`` (:func:`own_entry`), once ``sig``
    lists it as stored and its signature verifies under ``by.public_jwk``. The caller judges
    whether ``by`` may write. Refuses an unsigned envelope, a v1 sig, a signature that does not
    verify (``bad-sig``) and anything malformed, always as a :class:`WireError`."""
    wire._check_binding(binding)
    wire._check_name(name)
    if sig is None:
        raise WireError("unsigned", "a machine accepts only an envelope a writer signed")
    entries = sealed_entries(value)
    check_writer_sig(value, sig)
    entry = own_entry(value, keys)
    if entry is None:
        raise WireError("not-for-me", f"sealed for {len(entries)} recipient(s), not this machine")
    if {"kind": "device", "target": entry["target"], "digest": entry_digest(entry)} not in sig["entries"]:
        raise _bad_sig("the writer's signature does not list this machine's entry as it is stored")
    if not signature_verifies(sig, binding=binding, name=name):
        raise _bad_sig("the writer's signature does not verify")
    kty = ENTRY_ALGS[entry["alg"]]
    try:
        info = zk.v3_info(zk.seal_info(binding, name, KV, "device", entry["target"]), entry["alg"])
        text = zk.open_envelope(entry, info, zk.value_aad(binding, name, KV), {kty: keys[kty]},
                                what=f"sealed value {name}").decode("utf-8")
    except (zk.ZkError, device_key.DeviceKeyError, ValueError, UnicodeDecodeError) as e:
        raise WireError("cannot-open", str(e)) from None
    try:
        plain = json.loads(text)
    except ValueError:
        raise WireError("bad-plaintext", "the plaintext is not JSON") from None
    if not isinstance(plain, dict) or type(plain.get("v")) is not int or plain["v"] != 1:
        raise WireError("bad-plaintext", "the plaintext is not a v1 object")
    by = sig["by"]
    return plain, {"kind": by["kind"], "target": by["target"], "public_jwk": public_jwk(by["public_jwk"])}

