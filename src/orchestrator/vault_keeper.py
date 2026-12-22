"""`canopy vault zk keep` — this runner passes on the vault keys it holds, with nobody asked
(canopy-web's vault-access-follows-canopy-access design, §1).

Under zero-knowledge only a holder of an agent's vault key can give a copy to someone new.
A runner that holds one is a holder and is online, so on its own clock it asks canopy-web
who is waiting (``GET /api/harness/runners/<id>/vault-keeper``) and wraps the key to each
target that passes the TRUST CHECK here. canopy-web says who is eligible; this box decides
whom it trusts, and it trusts only keys it can check without believing canopy-web, so a
server that lies can delay a grant but never add a reader:

* **a person** (a member of the agent's vault) is trusted only when their key is already
  pinned: in this box's ``~/.canopy/vault-pins.json`` (the pin store ``vault zk set
  --sealed`` uses, keyed by person like ``known_hosts``) or in the vault's own keepers'
  record (below). A keeper never pins anyone on first sight: canopy-web supplies the key
  it would pin, so a first-sight pin would trust whatever canopy-web said. Someone no
  keeper has a record of waits for an owner or admin of the vault to give them access
  from their browser; that grant records their key, and keepers grant them from then on.
  A pinned person whose key CHANGED waits for an admin to confirm it with them;
* **a machine** needs an endorsement (zk-v1 §7) of its exact key, signed for THIS vault,
  by a person pinned the same way — or, for a fleet's machine, a **fleet charter** in the
  vault's own signed record (``vault_record``): one statement by an owner or admin of the
  vault approving that exact ECDH key, written into the record of each vault it covers
  (``_chartered``). The machine's RSA key is used only when such a person vouched for that
  key too: an endorsement v3 of it, or the charter's second signature, which names the
  fleet's RSA key (``_with_rsa_trust``). Approving a machine makes that endorsement (canopy-web
  ``approveAndGrant``). For an agent's vault the endorsement must name the agent itself.
  A workspace vault has no endorsements of its own: canopy-web passes on ones made for
  agents it says the vault serves, which this box cannot check, so the signer must be in
  THIS vault's own keepers' record (a person someone holding this vault's key confirmed),
  not only in this box's pin file.

**The keepers' record.** Who keepers trust is also kept in the vault itself (canopy-web
``Vault.keeper_pins_zk``): a ``zk1`` value under the vault key, which canopy-web stores but
can neither read nor forge. Version 2 is signed by an owner or admin and carries roles and
fleet charters (``vault_record``); a keeper never writes to a signed one, except to carry
it to a new key with withdrawn charters revoked (``rotate_one``). An owner's or admin's browser grant writes the key it granted
to; every keeper reads the record with its work and merges it with its own file, so a
brand-new cloud box knows every key the vault already trusted; where the record and this
box's file disagree about a person, that person waits. People this box had pinned and the
record lacks are written back over the version it read (a stale write is retried on the
next pass).

**Delegated credentials** (a person's own token given to an agent, canopy-web
``accounts``) are sealed to the machines that run the agent, not under the vault key. This
box re-seals one it holds for a waiting machine under the same machine rule — an
endorsement of its exact key, for that agent, by a pinned person, or a fleet charter in the
agent vault's own signed record naming that key — and to nobody else
(``keep_delegated``); if a person it is sealed to now is not pinned, it re-seals nothing.
The record comes from this pass's vault work when there is any for that agent, and
otherwise from the credential's own work, opened with this box's copy of the vault key.

**Connections** (canopy-web's connections zero-knowledge design, §4.1, §4.5)
are the same job under stricter rules, in ``connections.keep``: a box re-seals a connection
it holds for waiting machines the owner's signed statement allows, and revokes one being
disconnected, then confirms. They have their own route, their own pin file and a device
proof on every call, and no person pin plays any part. canopy-web gives this work only to
cloud boxes (a laptop runner's list is empty, and it refuses a laptop's re-seal or
confirmation), so a laptop running this pass does nothing for a connection.

**Vouching for the fleet's RSA key** (``fleet_vouch``). A fleet approved before it had an
RSA-4096 key needs its signer to approve that key too. A fleet's machine proves to them, with
the key they already approved, that the new one is the fleet's own; it grants nothing.

**Refusals are reported.** After each pass the box tells canopy-web which waiting people it
refused and why (``PUT /api/harness/runners/<id>/vault-keeper/refusals``: the full current
set, empty when none, thumbprints only), so canopy-web stops promising them a key a keeper
will not give. The report is best-effort: a failure is one log line and changes nothing.

A target that fails is left waiting and named in the output; nothing is ever wrapped to an
unverified key "to make it work". canopy-web accepts a keeper's wraps only for targets with
no copy yet, so a keeper never replaces one. Nothing here prints a key or a value.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from typing import Optional

from orchestrator import canopy_web, cred_resolve, device_key, fleet_vouch
from orchestrator import vault_record
from orchestrator import vault_zk as zk
from orchestrator.vault_zk_cli import (
    Target,
    ZkCliError,
    fingerprint,
    load_pins,
    target_from_row,
)


@dataclass
class KeepResult:
    agent: str
    granted: list = field(default_factory=list)     # Target.describe()
    skipped: list = field(default_factory=list)     # why each other target waits
    error: str = ""
    kind: str = "agent"                             # what `agent` names: "agent" or "connection"
    done: list = field(default_factory=list)        # what else was finished (a connection's revoke)
    # Waiting people this box refused, structured for canopy-web (`report_refusals`):
    # {"vault", "user_id", "reason": "key_changed" | "pin_conflict" | "not_pinned", "pinned_jkt",
    #  "current_jkt"}.
    # Thumbprints only — never a key or a value.
    refusals: list = field(default_factory=list)
    # {user id: key successions} from the work (``vault_record.reaches``), and the people
    # trusted through one this pass ({user id: their current thumbprint}).
    successions: dict = field(default_factory=dict)
    succeeded: dict = field(default_factory=dict)


log = logging.getLogger(__name__)


def _successions(work: dict) -> dict:
    s = work.get("successions")
    return {str(k): v for k, v in s.items() if isinstance(v, list)} if isinstance(s, dict) else {}


PINS_NAME = "~keeper-pins"


def _refused(res: KeepResult, vault: Optional[str], user_id: str, reason: str,
             pinned_jkt: str, current_jkt: str) -> None:
    """Record a waiting person's refusal for canopy-web — only when ``vault`` names the
    vault they wait on (a waiting member, not an endorser or a delegated reader)."""
    if vault is None:
        return
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return
    res.refusals.append({"vault": vault, "user_id": uid, "reason": reason,
                         "pinned_jkt": pinned_jkt or "", "current_jkt": current_jkt or ""})


def _trust_person(pins: dict, user_id: str, email: str, jkt: str, res: KeepResult,
                  *, vault: Optional[str] = None, earlier: bool = False) -> bool:
    """Trusted only when ``pins`` (this box's file merged with the vault's keepers' record)
    already holds this exact key. Never pinned here: the key came from canopy-web. A
    changed key, a disagreement, or nobody's record of them at all is refused.
    ``vault`` (the work's ``agent``) marks a person waiting for that vault's key: their
    refusal is also recorded in ``res.refusals`` for canopy-web.

    A key the pinned one vouched for (``vault_record.reaches``, the work's successions) is
    theirs. ``earlier``: also a key the pinned one REPLACED, for something it signed that
    the vault's record (signed by their current key) still holds — never for a copy given
    to that key, nor a machine it vouches for now."""
    pin = pins.get(user_id)
    who = (pin.get("email") if isinstance(pin, dict) else "") or email or f"user {user_id}"
    if isinstance(pin, dict) and pin.get("conflict"):
        _refused(res, vault, user_id, "pin_conflict", "", jkt)
        res.skipped.append(f"{who}: this box and the vault's shared record pin different keys for "
                           "them — an admin must confirm which is theirs")
        return False
    if isinstance(pin, dict) and pin.get("jkt"):
        if pin["jkt"] == jkt:
            return True
        links = res.successions.get(str(user_id))
        if vault_record.reaches(pin["jkt"], jkt, user_id, links):
            # Their pinned key signed for this one: the same person, no admin needed.
            res.succeeded[str(user_id)] = jkt
            return True
        if earlier and vault_record.reaches(jkt, pin["jkt"], user_id, links):
            return True
        _refused(res, vault, user_id, "key_changed", str(pin["jkt"]), jkt)
        res.skipped.append(f"{who}: vault key changed since this box pinned it (pinned "
                           f"{fingerprint(pin['jkt'])}, now {fingerprint(jkt)}) — an admin must "
                           f"confirm with them, then remove user {user_id} from the pin file")
        return False
    _refused(res, vault, user_id, "not_pinned", "", jkt)
    res.skipped.append(f"{who}: not in this vault's keepers' record yet (key {fingerprint(jkt)}) — "
                       "an owner or admin of the vault must give them access once from their "
                       "browser, which records their key; keepers grant them from then on")
    return False


def is_workspace_vault(agent_id: str) -> bool:
    """A workspace vault's key is bound to ``vault:<uuid>``; an agent's to the agent's id."""
    return str(agent_id).startswith("vault:")


def plan(work: dict, pins: dict, *, record: Optional[dict] = None,
         charters: Optional[list] = None) -> tuple[list[Target], KeepResult]:
    """Which of ``work["pending"]`` this box will wrap to, and why each other is left.
    Pure: nobody is pinned. ``pins`` is what this pass trusts (this box's file merged with
    the vault's record). ``record`` is the vault's own record as merged, for a workspace
    vault's endorsers, who must be in it; ``None`` means the vault has none. ``charters``:
    the fleet charters the vault's own signed record holds (``vault_record``), already
    verified; canopy-web's list of withdrawn ones is taken off here."""
    res = KeepResult(str(work.get("agent") or ""), successions=_successions(work))
    agent_id = str(work.get("agent_id") or "")
    endorsements = [e for e in work.get("endorsements") or [] if isinstance(e, dict)]
    endorsers = ({uid: pins[uid] for uid in (record or {}) if uid in pins}
                 if is_workspace_vault(agent_id) else pins)
    out: list[Target] = []
    for row in work.get("pending") or []:
        if not isinstance(row, dict):
            continue
        t, why = target_from_row(row)
        if t is None:
            res.skipped.append(why)
            continue
        jkt = zk.jwk_thumbprint(t.public_jwk)
        if t.kind == "member":
            # A trusted person's RSA key is trusted through their P-256 key's binding of it,
            # which `target_from_row` verified.
            if _trust_person(pins, str(t.target), t.label, jkt, res, vault=res.agent):
                out.append(t)
            continue
        if (_endorsed(t, jkt, endorsements, agent_id, endorsers, res)
                or _chartered(jkt, charters or [], work, endorsers, res)):
            out.append(_with_rsa_trust(t, endorsements, agent_id, endorsers, res,
                                       charters=charters or [], work=work))
        else:
            res.skipped.append(unendorsed_reason(t, row, signed=_signed_for(jkt, endorsements)))
    return out, res


def unendorsed_reason(t: Target, row: dict, *, signed: bool) -> str:
    """Why a waiting machine is left waiting, naming who can end it. Nobody signed for
    it: only its OWN person can (Confirm access on Device keys) — no keeper, and no run of
    `canopy vault zk keep` anywhere, will ever grant it. Someone signed whom this box does
    not trust: that person's own line above says what an admin must confirm."""
    machine = str(row.get("runner_name") or t.label or "the machine")
    if signed:
        return (f"{t.describe()}: confirmed only by someone this box does not trust (their line says "
                "why) — an admin confirms that person's key, then a keeper grants it")
    return (f"{t.describe()}: not endorsed — no keeper grants it until its own person confirms it "
            f"(canopy-web Settings → Device keys → {machine} → Confirm access, passkey), or an admin of "
            "the vault gives it access on the vault's page (Machines → Give access). Running "
            "`canopy vault zk keep` elsewhere will not help")


def _signed_for(jkt: str, endorsements: list) -> bool:
    """Does canopy-web list ANY endorsement of this exact device key (trusted or not)?"""
    return any((e.get("kind"), str(e.get("target") or ""), e.get("key_jkt")) == ("device", jkt, jkt)
               for e in endorsements)


def _signed_for_this_vault(e: dict, agent_id: str) -> Optional[str]:
    """The agent id ``e`` must verify under to count for the vault bound to ``agent_id``,
    or None when it cannot count. An agent's vault: the agent itself, whatever the row
    says. A workspace vault: the agent the row names (canopy-web says the vault serves it;
    the signer's pin in this vault's record is what makes it count), never the vault's
    own binding."""
    named = str(e.get("agent_id") or "")
    if not is_workspace_vault(agent_id):
        return agent_id if named in ("", agent_id) else None
    if not named or is_workspace_vault(named):
        return None
    return named


def _endorsed(t: Target, jkt: str, endorsements: list, agent_id: str, pins: dict,
              res: KeepResult) -> bool:
    """Does a person ``pins`` trusts vouch for this exact machine key, for this vault?
    ``pins`` is never added to."""
    for e in endorsements:
        if (e.get("kind"), str(e.get("target") or ""), e.get("key_jkt")) != ("device", jkt, jkt):
            continue
        signed_for = _signed_for_this_vault(e, agent_id)
        if signed_for is None:
            continue
        bjwk = e.get("by_public_jwk")
        try:
            bjkt = zk.jwk_thumbprint(bjwk)
        except (KeyError, TypeError):
            continue
        if e.get("by_jkt") != bjkt or not zk.verify_endorsement(e, signed_for, bjwk):
            continue
        by = str(e.get("by") or "")
        if by and _trust_person(pins, by, str(e.get("by_email") or ""), bjkt, res):
            return True
    return False


def _rsa_endorsed(t: Target, endorsements: list, agent_id: str, pins: dict,
                  res: KeepResult) -> bool:
    """Does a person ``pins`` trusts vouch, by an endorsement v3 for this vault, for this
    machine's exact RSA key (zk-v3 §7)? Only then does a keeper wrap RSA to it."""
    rsa_kid = t.rsa_kid
    if not rsa_kid:
        return False
    for e in endorsements:
        if e.get("v") != 3 or e.get("key_alg") != zk.ALG_RSA_OAEP:
            continue
        if (e.get("kind"), str(e.get("target") or ""), e.get("key_jkt") or e.get("key_kid")) \
                != ("device", rsa_kid, rsa_kid):
            continue
        signed_for = _signed_for_this_vault(e, agent_id)
        if signed_for is None:
            continue
        signer = zk.v3_endorsement_signer(e, signed_for)
        by = str(e.get("by") or "")
        if signer and by and _trust_person(pins, by, str(e.get("by_email") or ""), signer, res):
            return True
    return False


def _with_rsa_trust(t: Target, endorsements: list, agent_id: str, pins: dict, res: KeepResult,
                    *, charters: list, work: dict) -> Target:
    """``t``, a machine this box trusts, with its RSA key usable only when a trusted person
    vouched for that key too: an endorsement v3 of it for this vault, or a fleet charter in
    the vault's own signed record that also names it. Otherwise the copy is P-256, as the
    browser's writers do."""
    # A scratch result: an untrusted RSA endorser is not a reason to hold the machine back,
    # so their refusal is not reported; key successions still count.
    scratch = KeepResult(res.agent, successions=res.successions)
    if (t.rsa_jwk is None or _rsa_endorsed(t, endorsements, agent_id, pins, scratch)
            or _rsa_chartered(t, charters, work, pins, scratch)):
        return t
    return t.without_rsa()


def _charters_of(jkt: str, charters: list, work: dict, trusted: dict, res: KeepResult):
    """The charters of the fleet whose ECDH key is ``jkt`` that count for THIS vault.
    Only a charter in the vault's own signed record does (``vault_record``: it verified
    there, signed by a person the record names as owner or admin, and is not revoked), so
    what canopy-web says about the vault's organisation plays no part. One canopy-web
    says was withdrawn does not count either: taking trust away needs no proof. The signer
    must still be someone this box does not disagree about (``trusted``)."""
    withdrawn = {str(s) for s in work.get("withdrawn") or []}
    for c in charters:
        if c.get("ecdh_jkt") != jkt or str(c.get("sig")) in withdrawn:
            continue
        if _trust_person(trusted, str(c.get("by") or ""), str(c.get("by_email") or ""),
                         str(c.get("by_jkt") or ""), res, earlier=True):
            yield c


def _chartered(jkt: str, charters: list, work: dict, trusted: dict, res: KeepResult) -> bool:
    """Has an owner or admin of THIS vault approved the fleet whose ECDH key is ``jkt``?"""
    return any(True for _ in _charters_of(jkt, charters, work, trusted, res))


def _rsa_chartered(t: Target, charters: list, work: dict, trusted: dict, res: KeepResult) -> bool:
    """Did one of them also sign for this machine's exact RSA key as that fleet's? The
    record's own check (``vault_record``) covers the charter; this second signature is
    checked here."""
    jkt = zk.jwk_thumbprint(t.public_jwk)
    return any(c.get("rsa_kid") == t.rsa_kid and zk.verify_charter_rsa(c, c.get("by_public_jwk"))
               for c in _charters_of(jkt, charters, work, trusted, res))


def _wrap(vk: bytes, agent_id: str, kv, t: Target) -> dict:
    """VK wrapped to ``t`` by its policy list (``Target.wrap``): RSA to a usable RSA key,
    and never a new P-256 copy to one (``vault_zk.ZkDowngradeRefused``)."""
    return {"kind": t.kind, "target": str(t.target), "wrap": t.wrap(vk, agent_id, kv)}


def _wraps(vk: bytes, agent_id: str, kv, targets: list, res: KeepResult) -> tuple[list, list]:
    """(the wraps, the targets they are for): a target whose copy would be a downgrade is
    left waiting, with why — the others are still granted."""
    wraps, done = [], []
    for t in targets:
        try:
            wraps.append(_wrap(vk, agent_id, kv, t))
            done.append(t)
        except zk.ZkError as e:
            res.skipped.append(f"{t.describe()}: {e}")
    return wraps, done


def _read_shared(work: dict, vk: bytes, chain: "vault_record.Chain") -> "vault_record.Record":
    """The vault's own record (``vault_record``); empty when there is none yet, or it was
    made under an older vault key. Raises ZkCliError when it does not open or does not
    verify: canopy-web cannot forge one, so either means someone tried."""
    rec = work.get("pins") or {}
    value = rec.get("value") or ""
    binding = str(work["agent_id"])
    if not value or rec.get("kv") != work["kv"]:
        empty = vault_record.Record()
        try:
            chain.check(binding, empty)
        except vault_record.RecordError as e:
            raise ZkCliError(f"the vault's record is missing: {e} — granting nothing") from None
        return empty
    try:
        data = json.loads(zk.decrypt_value(vk, binding, PINS_NAME, work["kv"], value))
    except Exception:  # noqa: BLE001 — any failure to open is the same answer
        raise ZkCliError("the vault's shared keeper record does not open with the vault key — "
                         "granting nothing until it is looked into") from None
    try:
        out = vault_record.parse(data, binding, _successions(work))
        chain.check(binding, out, _successions(work))
    except vault_record.RecordError as e:
        raise ZkCliError(f"the vault's record cannot be trusted: {e} — granting nothing") from None
    chain.accept(binding, out)
    return out


def _merged(local: dict, shared: dict, successions: Optional[dict] = None) -> dict:
    """What this pass trusts: both lists, with a person the two disagree on marked. When
    one key vouched for the other (a key succession, ``vault_record.reaches``) they do not
    disagree: the later key is the person's."""
    out = {**shared, **local}
    for uid, pin in shared.items():
        mine = local.get(uid)
        if isinstance(mine, dict) and mine.get("jkt") and mine["jkt"] != pin["jkt"]:
            links = (successions or {}).get(str(uid))
            if vault_record.reaches(mine["jkt"], pin["jkt"], uid, links):
                out[uid] = pin
            elif not vault_record.reaches(pin["jkt"], mine["jkt"], uid, links):
                out[uid] = {"conflict": True, "email": pin.get("email") or mine.get("email") or ""}
    return out


def _write_shared(work: dict, vk: bytes, people: dict, call) -> None:
    path = work.get("pins_path")
    if not path:
        return
    body = json.dumps({"v": 1, "people": people}, sort_keys=True)
    value = zk.encrypt_value(vk, str(work["agent_id"]), PINS_NAME, work["kv"], body)
    try:
        call("PUT", path, {"kv": work["kv"], "expected_version": int((work.get("pins") or {}).get("version") or 0),
                           "value": value})
    except canopy_web.CanopyError:
        pass  # another keeper wrote first: the next pass reads theirs and merges


def keep_one(work: dict, *, pins: dict, call, ecdh, records: Optional[dict] = None,
             chain: Optional["vault_record.Chain"] = None,
             charters: Optional[dict] = None) -> KeepResult:
    """Grant what ``work`` (one agent from the keeper read) allows. ``call(method, path,
    body)`` reaches canopy-web as this runner. ``pins`` is this box's own file, read only:
    nobody is pinned here. People that file pins whom an UNSIGNED record lacks are written
    to it; a signed record is changed only by its owners and admins, so it is left as is.
    ``records`` (agent id → the record's people as read) gains this vault's, for the
    delegated credentials of the same agent later in the pass; ``charters`` (agent id → the
    fleet charters that record holds) likewise. ``chain``: what this box
    accepted before (``vault_record.Chain``); default, this call only.

    A vault canopy-web marks for rotation (``work["rotate"]``: a fleet's approval was
    withdrawn, or a rotation campaign is due on it) gets a fresh key here first
    (``rotate_one``), and nothing else this pass. For a campaign each row's ``kem_algs`` is
    already what the campaign allows, so a holder it allows no key for fails its wrap and is
    left out, never downgraded."""
    res = KeepResult(str(work.get("agent") or ""))
    agent_id, kv = str(work["agent_id"]), work["kv"]
    chain = chain or vault_record.Chain(memory=True)
    try:
        vk = cred_resolve.unwrap_device_vk(work["wrap"], agent_id=agent_id, kv=kv, ecdh=ecdh)
    except canopy_web.CanopyError as e:
        res.error = str(e)
        return res
    try:
        rec = _read_shared(work, vk, chain)
    except ZkCliError as e:
        res.error = str(e)
        return res
    shared = rec.people
    if records is not None:
        records[agent_id] = shared
    if charters is not None:
        charters[agent_id] = list(rec.charters)
    view = _merged(pins, shared, _successions(work))
    if work.get("rotate"):
        return rotate_one(work, vk, view, rec, call=call, own_jkt=getattr(ecdh, "jkt", ""))
    targets, res = plan(work, view, record={uid: view[uid] for uid in shared}, charters=rec.charters)
    if not targets:
        return res
    wraps, targets = _wraps(vk, agent_id, kv, targets, res)
    if not wraps:
        return res
    try:
        call("POST", work.get("grant_path") or f"{work['_base']}/{work['agent']}/wraps",
             {"kv": kv, "wraps": wraps})
    except canopy_web.CanopyError as e:
        res.error = f"canopy-web refused the copies: {str(e)[:300]}"
        return res
    res.granted = [t.describe() for t in targets]
    if rec.signed:
        return res
    # The people this vault's work involved (waiting members, endorsers) whom this box
    # had pinned and the record lacks — not every person the box ever pinned for some
    # other vault. An agent's vault only: a workspace vault's endorsers must already be
    # in its record, so this box's file adds nobody there.
    involved = {str(r.get("target")) for r in work.get("pending") or []
                if isinstance(r, dict) and r.get("kind") == "member"}
    if not is_workspace_vault(agent_id):
        involved |= {str(e.get("by")) for e in work.get("endorsements") or [] if isinstance(e, dict)}
    learned = {uid: view[uid] for uid in involved
               if uid in view and not view[uid].get("conflict") and uid not in shared}
    # A person trusted through their key succession: the record now names their new key.
    learned.update({uid: {**(shared.get(uid) or view.get(uid) or {}), "jkt": jkt}
                    for uid, jkt in res.succeeded.items()})
    if learned:
        _write_shared(work, vk, {**shared, **learned}, call)
    vk = b""  # noqa: F841
    return res


def _own_rsa(t: Target) -> Target:
    """This box's own row: its RSA key is usable only if it is the one this box holds."""
    if t.rsa_jwk is None:
        return t
    try:
        mine = device_key.load_rsa()
    except device_key.DeviceKeyError:
        mine = None
    return t if (mine is not None and mine.kid == t.rsa_kid) else t.without_rsa()


def rotate_one(work: dict, vk: bytes, view: dict, rec: "vault_record.Record", *, call,
               own_jkt: str = "") -> KeepResult:
    """Give the vault a fresh key, with no person needed, because canopy-web says a fleet's
    approval for it was withdrawn (``work["rotate"]``). The new key goes only to holders
    this box can vouch for without believing canopy-web: people whose key it trusts, this
    box itself, and machines endorsed or chartered by the vault's own record — never a
    machine of the withdrawn fleet on its charter alone. Anyone else is left out, waits as
    pending, and is let in again the usual way. Every value is re-encrypted; the record is
    carried over with the withdrawn charters marked revoked, so it cannot be replayed."""
    res = KeepResult(str(work.get("agent") or ""), successions=_successions(work))
    r = work["rotate"] or {}
    agent_id, kv = str(work["agent_id"]), int(work["kv"])
    new_kv = kv + 1
    leave_out = {str(j) for j in r.get("leave_out") or []}
    withdrawn = {str(s) for s in work.get("withdrawn") or []}
    endorsements = [e for e in work.get("endorsements") or [] if isinstance(e, dict)]
    endorsers = ({uid: view[uid] for uid in rec.people if uid in view}
                 if is_workspace_vault(agent_id) else view)
    charters = [c for c in rec.charters if str(c.get("sig")) not in withdrawn
                and str(c.get("ecdh_jkt")) not in leave_out]
    nvk = os.urandom(32)
    values = []
    for name, stored in sorted((r.get("values") or {}).items()):
        if not str(stored).startswith("zk1:"):
            res.error = (f"not rotating: {name} is still sealed for its readers, not under the vault "
                         "key — an owner or admin opens the vault once, then a keeper rotates it")
            _report_rotation(r, call, res.error)
            return res
        try:
            plain = zk.decrypt_value(vk, agent_id, name, kv, stored)
        except Exception:  # noqa: BLE001
            res.error = f"not rotating: {name} does not open with the vault key"
            _report_rotation(r, call, res.error)
            return res
        values.append({"name": name, "value_zk": zk.encrypt_value(nvk, agent_id, name, new_kv, plain)})
        plain = ""  # noqa: F841
    wraps, kept = [], []
    for row in r.get("wraps") or []:
        if not isinstance(row, dict) or row.get("kind") not in ("member", "device"):
            continue
        t, why = target_from_row({**row, "public_jwk": row.get("ecdh_public_jwk") or row.get("public_jwk")})
        if t is None:
            res.skipped.append(why)
            continue
        thumb = zk.jwk_thumbprint(t.public_jwk)
        if t.kind == "member":
            ok = _trust_person(view, str(t.target), t.label, thumb, res)
        elif thumb == own_jkt and thumb not in leave_out:
            ok = True
            t = _own_rsa(t)
        else:
            ok = (_endorsed(t, thumb, endorsements, agent_id, endorsers, res)
                  or _chartered(thumb, charters, work, endorsers, res))
            if ok:
                t = _with_rsa_trust(t, endorsements, agent_id, endorsers, res, charters=charters, work=work)
        if ok:
            try:
                wraps.append(_wrap(nvk, agent_id, new_kv, t))
            except zk.ZkError as e:
                res.skipped.append(f"{t.describe()}: left out of the new key: {e}")
                continue
            kept.append(t.describe())
        else:
            res.skipped.append(f"{t.describe()}: left out of the new key; it waits to be let in again")
    body = {"new_kv": new_kv, "wraps": wraps, "values": values}
    if rec.raw is not None:
        carried = (vault_record.with_revoked(rec.raw, [c.get("sig") for c in rec.charters
                                                       if str(c.get("sig")) in withdrawn
                                                       or str(c.get("ecdh_jkt")) in leave_out])
                   if rec.signed else rec.raw)
        body["pins"] = zk.encrypt_value(nvk, agent_id, PINS_NAME, new_kv, json.dumps(carried, sort_keys=True))
    try:
        call("POST", r["path"], body)
    except canopy_web.CanopyError as e:
        res.error = f"canopy-web refused the new key: {str(e)[:300]}"
        _report_rotation(r, call, res.error)
        return res
    res.done = [f"rotated to key version {new_kv}"
                + (f" for rotation campaign {r['campaign']} ({r.get('reason') or ''})" if r.get("campaign") else "")]
    res.granted = kept
    return res


def _report_rotation(r: dict, call, why: str) -> None:
    """A rotation campaign handed this box the rotation (``r["entry"]``): say why it could not
    do it, so the campaign shows it and offers it again. Best effort. The runner is the one
    the rotate path names (``/api/harness/runners/<id>/vault-keeper/…``)."""
    entry, parts = r.get("entry"), str(r.get("path") or "").split("/")
    if not entry or len(parts) < 5 or parts[3] != "runners":
        return
    try:
        call("POST", f"/api/harness/runners/{parts[4]}/vault-keeper/rotation-entries/{entry}/report",
             {"ok": False, "detail": why[:400]})
    except canopy_web.CanopyError:
        pass


def _delegated_record(work: dict, *, ecdh, chain: Optional["vault_record.Chain"],
                      records: Optional[dict], charters: Optional[dict]) -> Optional[str]:
    """Read the agent vault's own signed record for a delegated credential, when this pass
    did not (``keep_one`` reads it only for a vault someone is waiting for a key of).
    canopy-web sends it with the work (``work["record"]``): this box's own copy of the
    vault key, the record's ciphertext, the withdrawn charters and the key successions.
    The record is opened and verified exactly as ``keep_one`` does (``_read_shared``,
    against ``chain``), so a charter counts only from a record signed by an owner or admin
    it names. Fills ``records`` and ``charters`` for the agent. Returns why it could not
    be trusted (grant nothing), or None. A box that holds no copy of the key, or a copy
    that does not open, simply has no record: only an endorsement counts then."""
    agent_id = str(work["agent_id"])
    rec = work.get("record")
    if not isinstance(rec, dict) or not isinstance(rec.get("wrap"), dict) or records is None:
        return None
    sub = {"agent_id": agent_id, "kv": rec.get("kv"), "pins": rec.get("pins") or {},
           "successions": rec.get("successions") or {}}
    try:
        vk = cred_resolve.unwrap_device_vk(rec["wrap"], agent_id=agent_id, kv=rec.get("kv"), ecdh=ecdh)
    except (canopy_web.CanopyError, zk.ZkError):
        return None
    try:
        out = _read_shared(sub, vk, chain or vault_record.Chain(memory=True))
    except ZkCliError as e:
        return str(e)
    finally:
        vk = b""  # noqa: F841
    records[agent_id] = out.people
    if charters is not None:
        charters[agent_id] = list(out.charters)
    return None


def keep_delegated(work: dict, *, pins: dict, call, ecdh, records: Optional[dict] = None,
                   charters: Optional[dict] = None,
                   chain: Optional["vault_record.Chain"] = None) -> KeepResult:
    """Re-seal one credential a person delegated to an agent (canopy-web
    ``accounts.keeper_work``), which this box holds, for the machines that run the agent
    and wait for it. It goes to the readers it is sealed to now, and to each waiting
    machine this box trusts (an endorsement of its exact key, or a fleet charter in the
    agent vault's signed record naming that key, as for the vault key) —
    never to anyone else, and never under the vault key. canopy-web refuses any other
    recipient too (``accounts.reseal``).

    Trust is this box's pin file merged with the agent's keepers' record when this pass
    read it (``records``, from ``keep_one``), or, for a vault this pass had no other work
    for, the record canopy-web sends beside the credential, opened with this box's own
    copy of the vault key and verified the same way (``_delegated_record``). A person it
    is sealed to now whose key is not pinned stops the re-seal: it is not sealed to a key
    canopy-web supplied, and nobody who holds it now is dropped."""
    agent_id, name = str(work["agent_id"]), str(work["name"])
    res = KeepResult(f"{work.get('agent') or ''} ({name})")
    if records is None:
        records = {}
    if charters is None:
        charters = {}
    if agent_id not in records:
        why = _delegated_record(work, ecdh=ecdh, chain=chain, records=records, charters=charters)
        if why:
            res.error = why
            return res
    rec = work.get("record") if isinstance(work.get("record"), dict) else {}
    withdrawn = {"withdrawn": list(work.get("withdrawn") or []) + list(rec.get("withdrawn") or [])}
    stored = str(work.get("value_zk") or "")
    try:
        body = zk.parse_sealed(stored, name)
        plaintext = cred_resolve.open_sealed_for_device(stored, agent_id=agent_id, name=name, ecdh=ecdh)
    except (zk.ZkError, canopy_web.CanopyError) as e:
        res.error = str(e)[:300]
        return res
    trusted = _merged(pins, (records or {}).get(agent_id) or {})
    current = {(str(r.get("kind")), str(r.get("target"))) for r in body["r"] if isinstance(r, dict)}
    waiting = {str(t) for t in work.get("waiting") or []}
    endorsements = [e for e in work.get("endorsements") or [] if isinstance(e, dict)]
    to: list = []
    for row in work.get("recipients") or []:
        if not isinstance(row, dict) or not isinstance(row.get("public_jwk"), dict):
            continue
        kind, target, jwk = str(row.get("kind") or ""), str(row.get("target") or ""), row["public_jwk"]
        try:
            thumb = zk.jwk_thumbprint(jwk)
        except (KeyError, TypeError, zk.ZkError):
            res.skipped.append(f"{kind} {target}: canopy-web sent a malformed key")
            continue
        if kind == "device" and thumb != target:
            res.skipped.append(f"device {target}: its key's thumbprint is {thumb} — not sealing to it")
            continue
        if (kind, target) in current:
            if kind == "member" and not _trust_person(trusted, target, "", thumb, res):
                res.granted = []
                res.skipped.append(f"re-sealing nothing: it is sealed to user {target}, whose key "
                                   "is not pinned (their line says why)")
                return res
            to.append(_delegated_reader(row, kind, target, jwk, endorsements, agent_id, trusted, res,
                                        charters=charters.get(agent_id) or [], work=withdrawn))
        elif kind == "device" and target in waiting:
            t = Target("device", target, {k: jwk[k] for k in ("kty", "crv", "x", "y")},
                       str(row.get("runner_name") or ""), thumb)
            if (_endorsed(t, thumb, endorsements, agent_id, trusted, res)
                    or _chartered(thumb, charters.get(agent_id) or [], withdrawn, trusted, res)):
                to.append(_delegated_reader(row, kind, target, jwk, endorsements, agent_id, trusted, res,
                                        charters=charters.get(agent_id) or [], work=withdrawn))
                res.granted.append(f"{t.label or 'machine'} — ECDH key {thumb[:16]}…")
            else:
                res.skipped.append(unendorsed_reason(t, row, signed=_signed_for(thumb, endorsements)))
    if not res.granted:
        return res
    try:
        value = zk.seal_to(agent_id, name, body["kv"], plaintext, to)
    except zk.ZkError as e:
        res.granted = []
        res.error = f"not re-sealed: {e}"
        return res
    plaintext = ""  # noqa: F841 — drop our only reference
    try:
        call("PUT", work["reseal_path"], {"value_zk": value, "expect": work["expect"]})
    except canopy_web.CanopyError as e:
        res.granted = []
        res.error = f"canopy-web refused the re-seal: {str(e)[:300]}"
    return res


def _delegated_reader(row: dict, kind: str, target: str, jwk: dict, endorsements: list,
                      agent_id: str, trusted: dict, res: KeepResult, *, charters: list,
                      work: dict) -> "zk.SealTo":
    """One reader of a delegated credential, for ``vault_zk.seal_to``: its policy list, and
    its RSA key only when this box trusts it (a machine's by ``_with_rsa_trust``, a
    person's bound by their P-256 key). A canopy-web that lists neither gets zks1."""
    t, _ = target_from_row({**row, "kind": kind, "target": target, "public_jwk": jwk})
    if t is None:
        return zk.SealTo(kind, target, {k: jwk[k] for k in ("kty", "crv", "x", "y")})
    if kind == "device":
        t.bind = target
        t = _with_rsa_trust(t, endorsements, agent_id, trusted, res, charters=charters, work=work)
    return t.seal_to()


def report_refusals(call, runner_id: str, results: list[KeepResult]) -> Optional[int]:
    """Tell canopy-web the people this pass refused (the full current set for this runner,
    so an empty list clears stale ones). Best-effort: canopy-web may not serve the route
    yet, and nothing here may fail the pass — any error is one log line and ``None``.
    Returns how many refusals were reported."""
    refusals = [dict(f) for r in results for f in r.refusals]
    try:
        call("PUT", f"/api/harness/runners/{runner_id}/vault-keeper/refusals", {"refusals": refusals})
    except Exception as e:  # noqa: BLE001 — best-effort by design
        log.warning("vault keeper: could not report %d refusal(s) to canopy-web: %s",
                    len(refusals), str(e).splitlines()[0][:200] if str(e) else type(e).__name__)
        return None
    return len(refusals)


def ensure_rsa_registered(runner_id: str, call) -> None:
    """The fleet's RSA migration, on the keeper's clock: a runner whose machine has no
    RSA-4096 key yet, or has not had it registered, makes and registers it here
    (``device_key.add_rsa``; no canopy-web call once it is registered), so no person has to
    visit each machine — only approve it once. Best effort: never fails the pass."""
    try:
        st = device_key.add_rsa(runner_id=runner_id, call=call)
    except Exception as e:  # noqa: BLE001 — the keeper's own work must still run
        log.warning("vault keeper: could not register this machine's RSA key: %s",
                    str(e).splitlines()[0][:200] if str(e) else type(e).__name__)
        return
    if st.get("rsa_note"):
        log.info("vault keeper: no RSA key registered here — %s", st["rsa_note"])


def run_keep(*, runner_id: Optional[str] = None, base_url: Optional[str] = None,
             transport=None, ecdh=None, pins_file=None, status: Optional[dict] = None) -> list[KeepResult]:
    """One keeper pass over every agent this runner holds a vault key for, then every
    connection canopy-web lists for it (`connections.keep`). The vault work comes first and
    is as it was, including what it raises: the connection work still runs, its results
    are printed since they cannot be returned, and the error is raised again. Failing to
    read the connection work is one line in the results.

    After a vault pass that completed, the people it refused are reported to canopy-web
    (`report_refusals`); ``status["refusals_reported"]`` gets the count, or None when the
    report failed. A pass that raised reports nothing (its set would be incomplete)."""
    if status is None:
        status = {}
    from orchestrator import runner_session
    from orchestrator.connections import keep as connection_keep

    base = canopy_web.resolve_base_url(base_url)
    runner_id = runner_id or (device_key.runner_id_from_config()
                              or str(device_key.read_status().get("runner") or "").strip())
    if not runner_id:
        raise ZkCliError("this machine is not a canopy runner (no runner id) — nothing to keep")
    token = runner_session.token(base, transport=transport)
    if not token:
        raise ZkCliError("no runner token: this machine's device key is not approved yet")

    def call(method, path, body=None):
        return canopy_web.call(method, path, body, token=token, base_url=base, transport=transport)

    ensure_rsa_registered(runner_id, call)
    path = f"/api/harness/runners/{runner_id}/vault-keeper"
    body = call("GET", path) or {}
    work = body.get("agents") or []
    fleet_vouch.answer(body.get("fleet_vouches") or [], call=call, runner_id=runner_id, ecdh=ecdh)
    # Credentials people delegated to an agent, which this box holds and a machine waits for.
    delegated = body.get("delegated") or []
    machine_call = connection_keep.machine_call(token, base, transport)
    connections, trouble = connection_keep.pending_work(machine_call, runner_id)
    if not work and not delegated and not connections:
        status["refusals_reported"] = report_refusals(call, runner_id, [])
        return trouble
    if ecdh is None:
        try:
            ecdh = device_key.load_ecdh()
        except device_key.DeviceKeyError as e:
            raise ZkCliError(str(e)) from None
        if ecdh is None:
            raise ZkCliError(device_key.NO_ECDH_KEY)
    out = []
    try:
        if work or delegated:
            pins = load_pins(pins_file)   # read only: a keeper pins nobody
            records: dict = {}
            charters: dict = {}
            chain = vault_record.Chain()
            for w in work:
                out.append(keep_one({**w, "_base": path}, pins=pins, call=call, ecdh=ecdh,
                                    records=records, chain=chain, charters=charters))
            for d in delegated:
                out.append(keep_delegated(d, pins=pins, call=call, ecdh=ecdh, records=records,
                                          charters=charters, chain=chain))
        status["refusals_reported"] = report_refusals(call, runner_id, out)
    except Exception:
        kept = trouble + connection_keep.keep_all(connections, runner_id=runner_id, call=machine_call, ecdh=ecdh)
        if kept:
            print(render(kept))
        raise
    return out + trouble + connection_keep.keep_all(connections, runner_id=runner_id, call=machine_call, ecdh=ecdh)


def render(results: list[KeepResult]) -> str:
    if not results:
        return "nothing waiting for a vault key this runner holds"
    lines = []
    for r in results:
        lines.append(f"{r.kind} {r.agent}")
        lines += [f"  granted: {g}" for g in r.granted]
        lines += [f"  waiting: {s}" for s in r.skipped]
        lines += [f"  {d}" for d in r.done]
        if r.error:
            lines.append(f"  error: {r.error}")
    return "\n".join(lines)
