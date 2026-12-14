"""`canopy vault zk` — run an agent's zero-knowledge vault from THIS device.

For an agent with zero-knowledge on, canopy-web stores only ciphertext and wrapped keys.
This command acts as this machine's device, which is a member of the vault through its
device wrap (the vault key VK wrapped to its ECDH key — `device_key.load_ecdh`):

    canopy vault zk status --agent X              state, wraps, pending targets
    canopy vault zk enable --agent X [--yes]      custodial -> zero-knowledge (prints the
                                                  recovery code ONCE)
    canopy vault zk set    --agent X NAME         one value, read from stdin / a hidden prompt
    canopy vault zk set    --agent X NAME --sealed [--request ID] [--yes]
                                                  seal it (zks1) to the recipients a PINNED
                                                  person endorsed — no vault key needed
    canopy vault zk grant  --agent X [--yes]      wrap VK for every pending target
    canopy vault zk rotate --agent X [--drop K:T] new VK + kv, re-wrap the rest, re-encrypt,
                                                  new recovery code
    canopy vault zk settle --agent X              re-encrypt canopy-web's sealed (zks1) values
                                                  under the vault key
    canopy vault zk status|enable|set|grant --vault ID   the same, for a workspace vault
    canopy vault zk keep                          pass on every vault key this runner holds to
                                                  whoever waits and is trusted (`vault_keeper`)

The endpoints (owner/admin only) are canopy-web's: ``GET /api/agents/<slug>/vault/zk``,
``POST …/vault/zk/enable``, ``PUT …/vault/zk/values``, ``POST …/vault/zk/wraps``,
``POST …/vault/zk/rotate`` and ``GET /api/vault/keyset`` (the caller's own keyset). The byte
formats are `orchestrator.vault_zk`'s, which reproduce the normative vectors.

What the server is trusted for: availability and the PUBLIC keys it lists as targets. A
grant wraps VK to whatever public key canopy-web names, so ``grant``/``enable``/``rotate``
list every target (label + thumbprint) and ask before wrapping; ``--yes`` skips the
question for unattended use. Nothing here prints, logs or sends a value, the vault key or
a recovery code — except the recovery code, printed exactly once on the terminal.

``set --sealed`` (give an agent a secret) trusts the server for even
less: it seals only to recipients carrying a zk-v1 §7 endorsement by a person pinned in
``~/.canopy/vault-pins.json`` (keyed by person, like ``known_hosts``). Every thumbprint
is recomputed here; a first-seen endorser is shown (email + fingerprint) and confirmed
before pinning, and a pinned person whose key CHANGED stops the command.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

import click

from orchestrator import canopy_web, cred_resolve, device_key
from orchestrator import vault_zk as zk

Confirm = Callable[[list], bool]


class ZkCliError(click.ClickException):
    pass


# ──────────────────────────────────────────────────────────────────────────────
# the server's rows, normalised (one place to adjust if the contract moves)
# ──────────────────────────────────────────────────────────────────────────────

def _ident(v) -> object:
    """A target id that may arrive bare or as a nested object ``{"id": …}``."""
    if isinstance(v, dict):
        return v.get("id")
    return v


def _row_target(row: dict, kind: str) -> object:
    keys = (("target", "device_key", "device_key_id", "id") if kind == "device"
            else ("target", "user", "user_id", "id"))
    for k in keys:
        v = _ident(row.get(k))
        if v not in (None, ""):
            return v
    return None


@dataclass
class Target:
    kind: str                   # "device" | "member"
    target: object              # device key id | user id
    public_jwk: dict
    label: str = ""
    #: device: the ECDH key's RFC 7638 thumbprint; member: the user id — what HKDF binds
    bind: str = ""
    #: Its RSA-4096 key (zk-v3) as canopy-web lists it: a machine's once a person approved
    #: it, a person's with their P-256 key's binding of it. None when it has none.
    rsa_jwk: Optional[dict] = None
    rsa_binding: Optional[dict] = None
    #: Its policy list, preferred first (None: a canopy-web that sends none, so P-256).
    kem_algs: Optional[tuple] = None
    #: A machine's CLI reads zks3 (None: unknown).
    reads_v3: Optional[bool] = None
    #: Whether the writer may use ``rsa_jwk`` (a person's: their binding verified; a
    #: machine's: listed approved, or — for writers that trust only endorsements — endorsed).
    rsa_ok: bool = False

    @property
    def rsa_kid(self) -> str:
        return zk.kid(self.rsa_jwk) if self.rsa_jwk else ""

    def info(self, agent_id: str, kv) -> str:
        return (zk.device_info(agent_id, kv, self.bind) if self.kind == "device"
                else zk.member_info(agent_id, kv, self.bind))

    def alg(self) -> str:
        """The alg a write to it uses (``vault_zk.kem_for``); refuses a downgrade."""
        return zk.kem_for(self.kem_algs, self.rsa_ok and self.rsa_jwk is not None,
                          f"{self.kind} {self.target}")

    def wrap(self, vk: bytes, agent_id: str, kv) -> dict:
        """VK wrapped to it, by its alg: RSA to its RSA key, bound to that key's kid (a
        machine) or its user id (a person); else ecdh-es exactly as zk-v1."""
        alg = self.alg()
        if alg == zk.ALG_RSA_OAEP:
            v1 = (zk.device_info(agent_id, kv, self.rsa_kid) if self.kind == "device"
                  else zk.member_info(agent_id, kv, self.bind))
            return zk.wrap_vk_v3(vk, alg, self.rsa_jwk, v1)
        return zk.wrap_ecdh_es(vk, self.public_jwk, self.info(agent_id, kv))

    def seal_to(self) -> "zk.SealTo":
        """It as a reader of a sealed value (``vault_zk.seal_to``)."""
        return zk.SealTo(self.kind, str(self.bind), self.public_jwk,
                         self.rsa_jwk if self.rsa_ok else None, self.kem_algs, self.reads_v3)

    def without_rsa(self) -> "Target":
        from dataclasses import replace
        return replace(self, rsa_ok=False)

    def key(self) -> tuple:
        return (self.kind, str(self.target))

    def describe(self) -> str:
        what = f"device key {self.target}" if self.kind == "device" else f"user {self.target}"
        thumb = zk.jwk_thumbprint(self.public_jwk)[:16]
        rsa = f", RSA key {self.rsa_kid[:16]}…" if self.rsa_jwk and self.rsa_ok else ""
        return f"{what}{' (' + self.label + ')' if self.label else ''} — ECDH key {thumb}…{rsa}"


def _kem_algs(row: dict) -> Optional[tuple]:
    algs = row.get("kem_algs")
    if not isinstance(algs, list):
        return None
    return tuple(str(a) for a in algs)


def rsa_of_row(row: dict, kind: str, target, ec_jwk: dict) -> tuple[Optional[dict], Optional[dict], str]:
    """(the row's RSA public key, its binding, "") or (None, None, why it is not used).
    The kid is recomputed here; a member's key must be bound by their P-256 key."""
    jwk = row.get("rsa_public_jwk")
    if not jwk:
        return None, None, ""
    try:
        zk.rsa_public_key_from_jwk(jwk)
        jwk = {"kty": "RSA", "n": jwk["n"], "e": jwk["e"]}
        real = zk.kid(jwk)
    except (zk.ZkError, KeyError, TypeError):
        return None, None, f"{kind} {target}: canopy-web sent an RSA key that is not RSA-4096"
    if row.get("rsa_kid") and row["rsa_kid"] != real:
        return None, None, (f"{kind} {target}: canopy-web's rsa_kid is not its RSA key's "
                            "thumbprint — not using it")
    binding = row.get("rsa_binding") if isinstance(row.get("rsa_binding"), dict) else None
    if kind == "member" and not zk.verify_rsa_binding(target, ec_jwk, jwk, binding):
        return None, None, f"{kind} {target}: their RSA key is not bound by their vault key — not using it"
    return jwk, binding, ""


def target_from_row(row: dict) -> tuple[Optional[Target], str]:
    """(target, "") or (None, why it cannot be wrapped for)."""
    kind = str(row.get("kind") or "")
    if kind not in ("device", "member"):
        return None, f"unknown target kind {kind!r}"
    tgt = _row_target(row, kind)
    jwk = row.get("ecdh_public_jwk") if kind == "device" else None
    jwk = jwk or row.get("public_jwk")
    label = str(row.get("label") or row.get("name") or row.get("email") or "")
    if tgt in (None, "") or not isinstance(jwk, dict):
        return None, f"{kind} {tgt or '?'}: canopy-web sent no public key"
    try:
        zk.public_key_from_jwk(jwk)
    except zk.ZkError as e:
        return None, f"{kind} {tgt}: {e}"
    if kind == "device":
        bind = zk.jwk_thumbprint(jwk)
        claimed = row.get("ecdh_jkt")
        if claimed and claimed != bind:
            return None, (f"device {tgt}: canopy-web's ecdh_jkt {claimed} is not its key's "
                          f"thumbprint {bind} — not wrapping")
    else:
        bind = str(tgt)
    ec_jwk = {k: jwk[k] for k in ("kty", "crv", "x", "y")}
    # An RSA key that does not check out is not used (the browser's writers do the same):
    # the target keeps its P-256 key, and no RSA copy is made to a key nobody vouched for.
    rsa_jwk, rsa_binding, _why = rsa_of_row(row, kind, tgt, ec_jwk)
    reads_v3 = row.get("reads_v3") if isinstance(row.get("reads_v3"), bool) else None
    return Target(kind, tgt, ec_jwk, label, bind, rsa_jwk=rsa_jwk, rsa_binding=rsa_binding,
                  kem_algs=_kem_algs(row), reads_v3=reads_v3, rsa_ok=rsa_jwk is not None), ""


def _row_inactive(row: dict) -> bool:
    if row.get("active") is False or row.get("revoked") or row.get("stale"):
        return True
    status = row.get("status")
    return bool(status) and status not in ("active", "current")


# ──────────────────────────────────────────────────────────────────────────────
# a session against one agent
# ──────────────────────────────────────────────────────────────────────────────

class ZkVault:
    """One vault, as this device: an agent's (``slug``), or a workspace vault
    (``vault_id``, canopy-web's ``/api/vaults/<id>/zk`` — the same shapes, its binding id
    in ``agent_id``)."""

    def __init__(self, slug: str, *, token: str, transport=None,
                 ecdh: Optional[device_key.EcdhKey] = None, status: Optional[dict] = None,
                 vault_id: str = ""):
        self.slug, self.token, self.transport = slug, token, transport
        self.vault_id = vault_id
        self._ecdh = ecdh
        self._status = status
        self._agent_id: Optional[str] = None
        self._state: Optional[dict] = None

    # -- transport --
    def web(self, method: str, path: str, body=None):
        try:
            return canopy_web.call(method, path, body, token=self.token,
                                   transport=self.transport)
        except canopy_web.CanopyError as e:
            raise ZkCliError(f"canopy-web refused {method} {path}: {str(e)[:300]}") from None

    @property
    def base(self) -> str:
        if self.vault_id:
            return f"/api/vaults/{self.vault_id}/zk"
        return f"/api/agents/{self.slug}/vault/zk"

    def state(self, refresh: bool = False) -> dict:
        if self._state is None or refresh:
            self._state = self.web("GET", self.base) or {}
        return self._state

    def agent_id(self) -> str:
        if self._agent_id is None:
            try:
                self._agent_id = cred_resolve.zk_agent_id(self.slug, self.state(),
                                                          token=self.token,
                                                          transport=self.transport)
            except canopy_web.CanopyError as e:
                raise ZkCliError(str(e)) from None
        return self._agent_id

    # -- this device --
    def ecdh(self) -> device_key.EcdhKey:
        if self._ecdh is None:
            try:
                self._ecdh = device_key.load_ecdh()
            except device_key.DeviceKeyError as e:
                raise ZkCliError(str(e)) from None
            if self._ecdh is None:
                raise ZkCliError(device_key.NO_ECDH_KEY)
        return self._ecdh

    def device_status(self) -> dict:
        if self._status is None:
            self._status = device_key.read_status()
        return self._status

    def self_target(self) -> Target:
        st = self.device_status()
        if not st.get("id"):
            raise ZkCliError("this machine's device key is not registered with canopy-web — "
                             "`canopy vault device --enroll`")
        if st.get("ecdh_jkt") and st["ecdh_jkt"] != self.ecdh().jkt:
            raise ZkCliError("the enrolled ECDH key is not the one on disk — "
                             "`canopy vault device --enroll` to re-register it")
        listed = self._listed_self(str(st["id"]))
        if listed is not None:
            return listed
        return Target("device", st["id"], self.ecdh().public_jwk, "this device", self.ecdh().jkt)

    def _listed_self(self, key_id: str) -> Optional[Target]:
        """This device as canopy-web lists it (its policy list, its approved RSA key) — only
        when that row names THIS machine's own ECDH key, and an RSA key only if it is the one
        this machine holds (a copy to any other RSA key would lock this device out)."""
        st = self.state()
        for row in list(st.get("pending") or []) + list(st.get("wraps") or []):
            if not (isinstance(row, dict) and row.get("kind") == "device"
                    and str(_row_target(row, "device")) == key_id):
                continue
            t, _ = target_from_row(row)
            if t is None or t.bind != self.ecdh().jkt:
                return None
            t.label = "this device"
            if t.rsa_jwk is not None:
                try:
                    mine = device_key.load_rsa(ecdh_loader=self.ecdh)
                except device_key.DeviceKeyError:
                    mine = None
                if mine is None or mine.kid != t.rsa_kid:
                    t.rsa_jwk, t.rsa_ok = None, False
            return t
        return None

    def my_wrap(self) -> tuple[dict, object]:
        """(this device's wrap at the current kv, kv)."""
        st = self.state()
        kv = st.get("kv")
        mine_id = str(self.device_status().get("id") or "")
        jkt = self.ecdh().jkt
        for row in st.get("wraps") or []:
            if not isinstance(row, dict) or row.get("kind") != "device":
                continue
            if row.get("kv") not in (None, kv) or not isinstance(row.get("wrap"), dict):
                continue
            if row.get("ecdh_jkt") == jkt or (mine_id and str(_row_target(row, "device")) == mine_id):
                return row["wrap"], kv
        if kv == 0:
            raise ZkCliError(f"'{self.slug}' has no vault key yet (kv 0) — nothing to set up by "
                             "hand: values written to it are sealed to its readers, and its key "
                             "is made when its owner approves a machine for it")
        raise ZkCliError(f"this device holds no wrap of '{self.slug}'s vault key at kv {kv} — "
                         "it is not a member yet; ask an admin to grant it")

    def vk(self) -> tuple[bytes, object]:
        wrap, kv = self.my_wrap()
        try:
            return cred_resolve.unwrap_device_vk(wrap, agent_id=self.agent_id(), kv=kv,
                                                 ecdh=self.ecdh()), kv
        except canopy_web.CanopyError as e:
            raise ZkCliError(str(e)) from None

    # -- targets --
    def pending(self) -> tuple[list[Target], list[str]]:
        out, notes = [], []
        for row in self.state().get("pending") or self.state().get("pending_targets") or []:
            t, why = target_from_row(row) if isinstance(row, dict) else (None, "not an object")
            if t is not None and row.get("blocked"):
                notes.append(f"waits: {t.describe()} — {row['blocked']}")
                continue
            (out.append(t) if t else notes.append(f"skipped: {why}"))
        return out, notes

    def current(self, drop: set) -> tuple[list[Target], list[str]]:
        """The members at the current kv that keep access across a rotation."""
        kv = self.state().get("kv")
        out, notes = [], []
        for row in self.state().get("wraps") or []:
            if not isinstance(row, dict) or row.get("kind") not in ("device", "member"):
                continue
            if row.get("kv") not in (None, kv):
                continue
            t, why = target_from_row(row)
            if t is None:
                notes.append(f"NOT re-wrapped: {why}")
                continue
            if _row_inactive(row) or t.key() in drop:
                notes.append(f"dropped: {t.describe()}")
                continue
            # A rotation campaign (or the vault's floor after one) allows no alg this holder's
            # keys take: it is left out, never given an older kind of copy.
            if row.get("blocked"):
                notes.append(f"left out of the new key: {t.describe()} — {row['blocked']}")
                continue
            out.append(t)
        return out, notes

    def keyset_target(self) -> tuple[Optional[Target], str]:
        try:
            ks = canopy_web.call("GET", "/api/vault/keyset", token=self.token,
                                 transport=self.transport) or {}
        except canopy_web.CanopyError as e:
            if "-> 404" in str(e):
                return None, "you have no vault keyset (set one up in canopy-web with a passkey)"
            return None, f"could not read your vault keyset ({str(e)[:160]})"
        jwk = ks.get("public_jwk")
        uid = _ident(ks.get("user_id") or ks.get("user") or ks.get("id"))
        if not isinstance(jwk, dict) or uid in (None, ""):
            return None, "you have no vault keyset (set one up in canopy-web with a passkey)"
        # Your own copy follows the policy for a person too: RSA once you have a bound RSA key.
        t, why = target_from_row({"kind": "member", "target": uid, "public_jwk": jwk,
                                  "label": "you", "rsa_public_jwk": ks.get("rsa_public_jwk"),
                                  "rsa_kid": ks.get("rsa_kid"), "rsa_binding": ks.get("rsa_binding"),
                                  "kem_algs": ks.get("kem_algs")})
        return t, why

    def wrap_for(self, vk: bytes, kv, t: Target) -> dict:
        """VK wrapped to ``t`` by the alg its policy and keys choose (``Target.wrap``)."""
        try:
            return {"kind": t.kind, "target": t.target, "wrap": t.wrap(vk, self.agent_id(), kv)}
        except zk.ZkError as e:
            raise ZkCliError(f"{t.describe()}: {e}") from None

    def recovery(self, vk: bytes, kv) -> tuple[dict, str]:
        r = zk.random_recovery_secret()
        return ({"kind": "recovery", "target": None,
                 "wrap": zk.wrap_recovery(vk, self.agent_id(), kv, r)}, zk.recovery_code(r))

    def encrypt(self, vk: bytes, kv, values: dict) -> list[dict]:
        aid = self.agent_id()
        return [{"name": n, "value_zk": zk.encrypt_value(vk, aid, n, kv, str(v))}
                for n, v in sorted(values.items())]


def _dedupe(targets: list[Target]) -> list[Target]:
    seen, out = set(), []
    for t in targets:
        if t.key() not in seen:
            seen.add(t.key())
            out.append(t)
    return out


def _confirmed(confirm: Optional[Confirm], targets: list[Target]) -> None:
    if confirm is not None and not confirm(targets):
        raise ZkCliError("nothing done — not confirmed")


@dataclass
class ZkResult:
    slug: str
    actions: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    wrapped: list[str] = field(default_factory=list)
    #: shown once by the CLI, never logged or serialised
    recovery_code: str = field(default="", repr=False)
    kv: object = None


# ──────────────────────────────────────────────────────────────────────────────
# the operations
# ──────────────────────────────────────────────────────────────────────────────

def run_status(v: ZkVault) -> dict:
    st = v.state()
    pending, notes = v.pending()
    mine = ""
    try:
        v.my_wrap()
        mine = "holds a wrap at the current kv"
    except ZkCliError as e:
        mine = str(e)
    wraps = [{"kind": r.get("kind"), "target": _row_target(r, str(r.get("kind")))
              if r.get("kind") in ("device", "member") else None,
              "kv": r.get("kv"), "label": r.get("label") or ""}
             for r in st.get("wraps") or [] if isinstance(r, dict)]
    return {"agent": v.slug, "enabled": bool(st.get("enabled")), "kv": st.get("kv"),
            "wraps": wraps, "pending": [t.describe() for t in pending], "notes": notes,
            "this_device": mine}


def run_enable(v: ZkVault, *, confirm: Optional[Confirm] = None) -> ZkResult:
    st = v.state()
    # kv 0 is "zero-knowledge from birth, no vault key yet": enabling creates its first key.
    if st.get("enabled") and str(st.get("kv")) != "0":
        raise ZkCliError(f"'{v.slug}' is already zero-knowledge (kv {st.get('kv')}) — "
                         "use `grant`, `set` or `rotate`")
    res = ZkResult(v.slug, kv=1)
    targets = [v.self_target()]
    me, why = v.keyset_target()
    if me is not None:
        targets.append(me)
    else:
        res.notes.append(f"no member wrap for you: {why}")
    pending, notes = v.pending()
    res.notes += notes
    targets = _dedupe(targets + pending)
    if v.vault_id:
        values = {}  # a workspace vault starts empty: nothing custodial to carry over
    else:
        try:
            body = cred_resolve.resolve(v.slug, token=v.token, transport=v.transport)
        except canopy_web.CanopyError as e:
            raise ZkCliError(f"could not read '{v.slug}'s current values: {str(e)[:300]}") from None
        values = {n: val for n, val in (body.get("values") or {}).items()
                  if val is not None and str(val) != ""}
    _confirmed(confirm, targets)
    vk = zk.random_vk()
    kv = 1
    wraps = [v.wrap_for(vk, kv, t) for t in targets]
    rwrap, code = v.recovery(vk, kv)
    payload = {"kv": kv, "wraps": wraps + [rwrap], "values": v.encrypt(vk, kv, values)}
    vk = b""  # noqa: F841
    values = {}  # noqa: F841
    v.web("POST", f"{v.base}/enable", payload)
    res.actions.append(f"zero-knowledge ON for {v.slug}: {len(payload['values'])} value(s) "
                       f"encrypted here, vault key wrapped for {len(targets)} target(s) + recovery")
    res.wrapped = [t.describe() for t in targets]
    res.recovery_code = code
    return res


def run_seal_to_readers(v: ZkVault, values: dict) -> ZkResult:
    """Store ``values`` on an agent that has no vault key yet (kv 0 — every new agent
    until a machine is approved for it — or a legacy agent that never stored one): each
    is sealed HERE (``zks1``) to every reader canopy-web lists as pending, and only the
    ciphertext is sent: canopy-web never receives a value it can read. The first holder
    of the vault key settles them into ``zk1``.

    The readers are the server's list, as for a grant: each key's thumbprint is
    recomputed here (``target_from_row``), and a key that does not parse is skipped. Each
    reader's entry follows its policy list (``vault_zk.seal_to``: ``zks3`` once any entry
    is RSA and every machine reads it)."""
    blank = sorted(n for n, val in values.items() if not str(val or "").strip())
    if blank:
        raise ZkCliError(f"refusing to store an empty value: {', '.join(blank)}")
    readers, notes = v.pending()
    if not readers:
        raise ZkCliError(f"nobody can read '{v.slug}' yet — approve a machine for it, or set up "
                         "your vault key in canopy-web; nothing was sent")
    aid = v.agent_id()
    to = [t.seal_to() for t in readers]
    try:
        payload = {"kv": 0, "values": [{"name": n, "value_zk": zk.seal_to(aid, n, 0, str(val), to)}
                                       for n, val in sorted(values.items())]}
    except zk.ZkError as e:
        raise ZkCliError(f"nothing sent: {e}") from None
    values = {}  # noqa: F841 — drop our only references
    v.web("PUT", f"/api/agents/{v.slug}/vault/zk/values", payload)  # an agent's vault (run_set)
    return ZkResult(v.slug, kv=0, notes=notes,
                    actions=[f"stored {len(payload['values'])} value(s), sealed here to "
                             f"{len(readers)} reader(s) (no vault key yet): "
                             f"{', '.join(sorted(x['name'] for x in payload['values']))}"])


def run_set(v: ZkVault, values: dict) -> ZkResult:
    st = v.state()
    if not v.vault_id and (not st.get("enabled") or str(st.get("kv")) == "0"):
        return run_seal_to_readers(v, values)
    if not st.get("enabled"):
        raise ZkCliError(f"'{v.slug}' is not zero-knowledge — `canopy vault zk enable` first")
    vk, kv = v.vk()
    payload = {"kv": kv, "values": v.encrypt(vk, kv, values)}
    vk = b""  # noqa: F841
    v.web("PUT", f"{v.base}/values", payload)
    return ZkResult(v.slug, kv=kv, actions=[f"stored {len(payload['values'])} value(s) "
                                            f"encrypted at kv {kv}: "
                                            f"{', '.join(sorted(values))}"])


def run_grant(v: ZkVault, *, confirm: Optional[Confirm] = None) -> ZkResult:
    if not v.state().get("enabled"):
        raise ZkCliError(f"'{v.slug}' is not zero-knowledge — nothing to grant")
    pending, notes = v.pending()
    res = ZkResult(v.slug, notes=notes)
    if not pending:
        res.actions.append("nothing pending — every target holds a wrap at the current kv")
        return res
    _confirmed(confirm, pending)
    vk, kv = v.vk()
    wraps = [v.wrap_for(vk, kv, t) for t in pending]
    vk = b""  # noqa: F841
    v.web("POST", f"{v.base}/wraps", {"kv": kv, "wraps": wraps})
    res.kv = kv
    res.wrapped = [t.describe() for t in pending]
    res.actions.append(f"granted {len(wraps)} target(s) at kv {kv}")
    return res


def _campaign_entry(st: dict, campaign: Optional[str]) -> Optional[str]:
    """The rotation campaign's entry this rotation is for (``state.rotation``), or None. With
    ``campaign`` named, the vault must be due for exactly that campaign."""
    rot = st.get("rotation") if isinstance(st.get("rotation"), dict) else None
    if campaign:
        if not rot or str(rot.get("campaign")) != str(campaign):
            raise ZkCliError(f"no rotation campaign {campaign} covers this vault now")
        if not rot.get("due"):
            raise ZkCliError(f"rotation campaign {campaign} is waiting for this vault's holders: "
                             + "; ".join(f"{x.get('label')}: {x.get('detail')}" for x in rot.get("lacking") or []))
    return str(rot["entry"]) if rot and rot.get("due") and rot.get("entry") else None


def _report(v: "ZkVault", entry: Optional[str], outcome: str, detail: str = "") -> None:
    """Best effort: tell the campaign this client is rotating its entry, or could not."""
    if not entry:
        return
    try:
        v.web("POST", f"/api/crypto/rotation-entries/{entry}/report", {"outcome": outcome, "detail": detail[:400]})
    except (canopy_web.CanopyError, ZkCliError):
        pass


def run_rotate(v: ZkVault, *, drop: Optional[set] = None,
               confirm: Optional[Confirm] = None, campaign: Optional[str] = None) -> ZkResult:
    st = v.state()
    if not st.get("enabled"):
        raise ZkCliError(f"'{v.slug}' is not zero-knowledge — nothing to rotate")
    entry = _campaign_entry(st, campaign)
    if entry is None:
        return _run_rotate(v, st, drop=drop, confirm=confirm)
    _report(v, entry, "started")
    try:
        res = _run_rotate(v, st, drop=drop, confirm=confirm)
    except ZkCliError as e:
        _report(v, entry, "failed", str(e))
        raise
    res.actions.append(f"for rotation campaign {(st.get('rotation') or {}).get('campaign')}: "
                       f"{(st.get('rotation') or {}).get('reason')}")
    return res


def _run_rotate(v: ZkVault, st: dict, *, drop: Optional[set] = None,
                confirm: Optional[Confirm] = None) -> ZkResult:
    kv = st.get("kv")
    try:
        new_kv = int(kv) + 1
    except (TypeError, ValueError):
        raise ZkCliError(f"canopy-web reports kv {kv!r} — cannot rotate") from None
    v.vk()                                     # prove this device is a member first
    current, notes = v.current(drop or set())
    pending, pnotes = v.pending()
    targets = _dedupe(current + pending)
    res = ZkResult(v.slug, notes=notes + pnotes, kv=new_kv)
    if v.self_target().key() not in {t.key() for t in targets}:
        res.notes.append("this device is not among the remaining targets — after the "
                         "rotation it can no longer read the vault")
    if not targets:
        raise ZkCliError("no remaining target to wrap the new key for — refusing to rotate "
                         "into a vault only the recovery code opens")
    try:
        body = cred_resolve.resolve(v.slug, token=v.token, transport=v.transport)
    except canopy_web.CanopyError as e:
        raise ZkCliError(f"could not read '{v.slug}'s current values: {str(e)[:300]}") from None
    values = {n: val for n, val in (body.get("values") or {}).items()
              if val is not None and str(val) != ""}
    _confirmed(confirm, targets)
    vk = zk.random_vk()
    wraps = [v.wrap_for(vk, new_kv, t) for t in targets]
    rwrap, code = v.recovery(vk, new_kv)
    payload = {"new_kv": new_kv, "wraps": wraps + [rwrap],
               "values": v.encrypt(vk, new_kv, values)}
    vk = b""  # noqa: F841
    values = {}  # noqa: F841
    v.web("POST", f"{v.base}/rotate", payload)
    res.wrapped = [t.describe() for t in targets]
    res.recovery_code = code
    res.actions.append(f"rotated {v.slug} to kv {new_kv}: {len(payload['values'])} value(s) "
                       f"re-encrypted, {len(targets)} target(s) re-wrapped + a new recovery code")
    return res


def run_settle(v: ZkVault) -> ZkResult:
    """Re-encrypt every ``zks1:`` value — sealed by canopy-web to the devices it knew when
    it minted the value — as ``zk1:`` under the vault key, so every member can read it.
    Opens each with THIS device's entry; a value not sealed to this device is reported,
    not touched."""
    if not v.state().get("enabled"):
        raise ZkCliError(f"'{v.slug}' is not zero-knowledge — nothing to settle")
    res = ZkResult(v.slug)
    try:
        body = cred_resolve.resolve(v.slug, token=v.token, transport=v.transport, raw=True)
    except canopy_web.CanopyError as e:
        raise ZkCliError(f"could not read '{v.slug}'s stored values: {str(e)[:300]}") from None
    sealed = {str(n): str(s) for n, s in (body.get("values") or {}).items()
              if zk.is_sealed_value(s)}
    if not sealed:
        res.actions.append("nothing to settle — no sealed (zks1) values")
        return res
    plain = {}
    for name, stored in sorted(sealed.items()):
        try:
            plain[name] = cred_resolve.open_sealed_for_device(
                stored, agent_id=v.agent_id(), name=name, ecdh=v.ecdh())
        except canopy_web.CanopyError as e:
            res.notes.append(f"{name}: left sealed — {str(e)[:200]}")
    if not plain:
        return res
    vk, kv = v.vk()
    payload = {"kv": kv, "values": v.encrypt(vk, kv, plain)}
    vk = b""  # noqa: F841
    plain = {}  # noqa: F841
    v.web("PUT", f"{v.base}/values", payload)
    res.kv = kv
    names = ", ".join(p["name"] for p in payload["values"])
    res.actions.append(f"settled {len(payload['values'])} sealed value(s) under the vault key "
                       f"at kv {kv}: {names}")
    return res


def settle_quietly(slug: str, *, token: str, transport=None,
                   vault: Optional[ZkVault] = None) -> list[str]:
    """`run_settle` as a side step of import/switch: never raises, returns lines to report.
    Silent when the agent is not zero-knowledge or has nothing sealed."""
    v = vault or ZkVault(slug, token=token, transport=transport)
    try:
        if not v.state().get("enabled"):
            return []
    except Exception:  # noqa: BLE001 — cannot even tell whether it is ZK: nothing to say
        return []
    try:
        res = run_settle(v)
    except Exception as e:  # noqa: BLE001 — opportunistic: the caller's job already succeeded
        return [f"settle skipped: {str(e)[:200]}"]
    return [a for a in res.actions if not a.startswith("nothing to settle")] + res.notes


# ──────────────────────────────────────────────────────────────────────────────
# set --sealed: give an agent a secret without its vault key (zk-v1 §6 + §7)
# ──────────────────────────────────────────────────────────────────────────────
# canopy-web lists the recipients; the ENDORSEMENTS are what is trusted, and only those by
# a person pinned here. The server can still drop recipients (fails safe) but cannot add
# one: a key needs a pinned person's signature over (agent, kind, target, key thumbprint).

def pins_path() -> Path:
    return Path.home() / ".canopy" / "vault-pins.json"


def load_pins(path: Optional[Path] = None) -> dict:
    """``{user_id: {jkt, email, pinned_at}}`` — endorsers this person has accepted."""
    p = path or pins_path()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise ZkCliError(f"{p} is unreadable ({e}) — fix or remove it; refusing to guess "
                         "who you trust") from None
    if not isinstance(data, dict):
        raise ZkCliError(f"{p} is not a JSON object — refusing to guess who you trust")
    return data


def save_pins(pins: dict, path: Optional[Path] = None) -> None:
    p = path or pins_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    # A temp name of its own: two processes on one box save at once (two turns staging one
    # connection), and sharing one would let a half-written file become the pins.
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=f".{p.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(pins, indent=1, sort_keys=True) + "\n")
        os.replace(tmp, p)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def fingerprint(jkt: str) -> str:
    """A key thumbprint in groups of four, the way the card shows it."""
    return " ".join(jkt[i:i + 4] for i in range(0, len(jkt), 4))


@dataclass
class Reader:
    kind: str
    target: str
    public_jwk: dict
    key_jkt: str          # recomputed here, never the server's
    label: str = ""
    rsa_jwk: Optional[dict] = None       # its RSA key as listed (kid checked; a person's bound)
    kem_algs: Optional[tuple] = None
    reads_v3: Optional[bool] = None
    rsa_trusted: bool = False            # endorsed (v3) by a trusted person, or bound (a person)

    def key(self) -> tuple:
        return (self.kind, self.target, self.key_jkt)

    def rsa_name(self) -> tuple:
        """What an endorsement v3 of its RSA key names: (kind, a machine's RSA kid / a
        person's id, the RSA kid)."""
        k = zk.kid(self.rsa_jwk) if self.rsa_jwk else ""
        return (self.kind, k if self.kind == "device" else self.target, k)

    def seal_to(self) -> "zk.SealTo":
        return zk.SealTo(self.kind, self.target, self.public_jwk,
                         self.rsa_jwk if self.rsa_trusted else None, self.kem_algs, self.reads_v3)

    def describe(self) -> str:
        what = "device" if self.kind == "device" else f"member {self.target}"
        return f"{what}{' (' + self.label + ')' if self.label else ''} — key {self.key_jkt[:16]}…"


@dataclass
class Endorser:
    user_id: str
    email: str
    jkt: str              # thumbprint of by_public_jwk, recomputed here
    endorses: list = field(default_factory=list)    # Reader keys

    def describe(self) -> str:
        return f"{self.email or 'user ' + self.user_id} — key fingerprint {fingerprint(self.jkt)}"


@dataclass
class SealPlan:
    agent: str
    agent_id: str
    kv: object
    readers: list = field(default_factory=list)     # Reader, verified-endorsed by an anchor
    skipped: list = field(default_factory=list)     # why each other recipient is left out
    pinned: list = field(default_factory=list)      # Endorser newly pinned by this run


ConfirmEndorsers = Callable[[list, dict], bool]


def _readers(rows) -> tuple[dict, list]:
    """The recipients canopy-web listed whose key is a real P-256 key and whose thumbprint
    (recomputed) is the one the server claims — keyed by (kind, target, key_jkt)."""
    out, skipped = {}, []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        kind, target = str(row.get("kind") or ""), str(row.get("target") or "")
        label = str(row.get("label") or "")
        name = f"{kind} {label or target[:16]}"
        if kind not in ("device", "member") or not target:
            skipped.append(f"{name}: not a device or member recipient")
            continue
        jwk = row.get("public_jwk")
        try:
            zk.public_key_from_jwk(jwk)
            real = zk.jwk_thumbprint(jwk)
        except (zk.ZkError, KeyError, TypeError):
            skipped.append(f"{name}: canopy-web sent no valid public key")
            continue
        if row.get("key_jkt") != real or (kind == "device" and target != real):
            skipped.append(f"{name}: canopy-web's thumbprint does not match the key it sent")
            continue
        jwk = {k: jwk[k] for k in ("kty", "crv", "x", "y")}
        rsa_jwk, _binding, _why = rsa_of_row(row, kind, target, jwk)
        reads_v3 = row.get("reads_v3") if isinstance(row.get("reads_v3"), bool) else None
        out[(kind, target, real)] = Reader(kind, target, jwk, real, label, rsa_jwk=rsa_jwk,
                                           kem_algs=_kem_algs(row), reads_v3=reads_v3)
    return out, skipped


def plan_sealed(body: dict, *, pins: dict,
                confirm: Optional[ConfirmEndorsers] = None) -> SealPlan:
    """Decide who a sealed value goes to. Pure apart from ``confirm`` (asked about every
    endorser seen for the first time; None = refuse them). Raises when a pinned person's
    key changed, and when no recipient is endorsed by anyone trusted — it never falls
    back to an unverified key."""
    agent_id = str(body.get("agent_id") or "")
    kv = body.get("kv")
    if not agent_id or kv in (None, ""):
        raise ZkCliError("canopy-web's recipients answer has no agent_id or kv")
    plan = SealPlan(str(body.get("agent") or ""), agent_id, kv)
    readers, plan.skipped = _readers(body.get("recipients"))

    # every endorser key that actually signed a current recipient's current key
    seen: dict = {}                                    # (by, jkt) -> Endorser
    rsa_names = {r.rsa_name(): rk for rk, r in readers.items() if r.rsa_jwk is not None}
    rsa_covered: dict = {}                             # (by, jkt) -> reader keys whose RSA key they vouch for
    for e in body.get("endorsements") or []:
        if not isinstance(e, dict):
            continue
        if e.get("v") == 3:
            # An endorsement v3 of a reader's RSA key (zk-v3 §7): it makes that key usable,
            # never the reader itself — that takes a v1 endorsement of its P-256 key.
            hit = rsa_names.get((str(e.get("kind") or ""), str(e.get("target") or ""),
                                 str(e.get("key_jkt") or e.get("key_kid") or "")))
            signer = zk.v3_endorsement_signer(e, agent_id) if hit else None
            if hit and e.get("key_alg") == zk.ALG_RSA_OAEP and signer and e.get("by"):
                rsa_covered.setdefault((str(e["by"]), signer), set()).add(hit)
            continue
        rk = (str(e.get("kind") or ""), str(e.get("target") or ""), str(e.get("key_jkt") or ""))
        if rk not in readers:
            continue
        bjwk = e.get("by_public_jwk")
        try:
            bjkt = zk.jwk_thumbprint(bjwk)
        except (KeyError, TypeError):
            continue
        if e.get("by_jkt") != bjkt or not zk.verify_endorsement(e, agent_id, bjwk):
            continue
        by = str(e.get("by") or "")
        if not by:
            continue
        en = seen.setdefault((by, bjkt), Endorser(by, str(e.get("by_email") or ""), bjkt))
        if rk not in en.endorses:
            en.endorses.append(rk)

    anchors: set = set()                               # (by, jkt) trusted for this run
    fresh: list = []
    keys_of: dict = {}
    for (by, bjkt) in seen:
        keys_of.setdefault(by, set()).add(bjkt)
    for (by, bjkt), en in seen.items():
        pin = pins.get(by)
        if isinstance(pin, dict) and pin.get("jkt"):
            if pin["jkt"] != bjkt:
                who = pin.get("email") or en.email or f"user {by}"
                raise ZkCliError(
                    f"{who}'s vault key changed since you pinned it (pinned "
                    f"{fingerprint(pin['jkt'])}, now {fingerprint(bjkt)}) — confirm with them "
                    f"before continuing. Nothing sealed. (Re-pin only once they confirm: remove "
                    f"user {by} from {pins_path()}.)")
            anchors.add((by, bjkt))
        elif len(keys_of[by]) > 1:
            raise ZkCliError(f"{en.email or 'user ' + by} appears with {len(keys_of[by])} "
                             "different vault keys — refusing to pin either. Nothing sealed.")
        else:
            fresh.append(en)

    if fresh:
        if confirm is not None and confirm(fresh, readers):
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            for en in fresh:
                pins[en.user_id] = {"jkt": en.jkt, "email": en.email, "pinned_at": now}
                anchors.add((en.user_id, en.jkt))
                plan.pinned.append(en)
        else:
            plan.skipped.append("not trusted (declined): "
                                + ", ".join(en.describe() for en in fresh))

    trusted = {rk for (by, bjkt), en in seen.items() if (by, bjkt) in anchors
               for rk in en.endorses}
    # Who an RSA endorsement counts from: a person trusted for this run by the same key.
    rsa_ok = {rk for anchor, rks in rsa_covered.items()
              if anchor in anchors or (pins.get(anchor[0]) or {}).get("jkt") == anchor[1]
              for rk in rks}
    for rk, r in readers.items():
        if r.rsa_jwk is not None:
            # A machine's RSA key: endorsed by someone trusted. A person's: bound by the P-256
            # key that is itself trusted here (checked when the row was read).
            r.rsa_trusted = (rk in rsa_ok) if r.kind == "device" else True
        if rk in trusted:
            plan.readers.append(r)
        else:
            plan.skipped.append(f"{r.describe()}: not confirmed by a person you trust yet — "
                                "it gets the value when an admin next settles the vault")
    if not plan.readers:
        raise ZkCliError("no recipient is endorsed by a person you trust — nothing sealed "
                         "(an admin can confirm who can read this agent in canopy-web, "
                         "then run this again)")
    return plan


def run_set_sealed(v: ZkVault, name: str, read_value: Callable[[], str], *,
                   request_id: str = "", confirm: Optional[ConfirmEndorsers] = None,
                   pins_file: Optional[Path] = None) -> tuple[SealPlan, str]:
    """Seal ``name``'s value (from ``read_value``, called only once the readers are
    settled) to the endorsed recipients and store it — through the secret request when
    ``request_id`` is given. Returns (plan, the one line to print). Never the value."""
    agent_base = f"/api/agents/{v.slug}"
    if request_id:
        req = v.web("GET", f"{agent_base}/secret-requests/{request_id}") or {}
        if name and req.get("name") and req["name"] != name:
            raise ZkCliError(f"request {request_id} asks for {req['name']}, not {name}")
        name = name or str(req.get("name") or "")
        if req.get("status") not in (None, "open"):
            raise ZkCliError(f"request {request_id} is {req.get('status')} — nothing to answer")
    if not name:
        raise ZkCliError("which secret? give NAME (or --request ID)")
    path = f"{v.base}/recipients" + (f"?secret_request={request_id}" if request_id else "")
    body = v.web("GET", path) or {}
    pins = load_pins(pins_file)
    plan = plan_sealed(body, pins=pins, confirm=confirm)
    if plan.pinned:
        save_pins(pins, pins_file)
    value = read_value()
    if not value:
        raise ZkCliError("refusing to store an empty value")
    try:
        sealed = zk.seal_to(plan.agent_id, name, plan.kv, value, [r.seal_to() for r in plan.readers])
    except zk.ZkError as e:
        raise ZkCliError(f"nothing stored: {e}") from None
    value = ""  # noqa: F841
    if request_id:
        v.web("PUT", f"{agent_base}/secret-requests/{request_id}/value",
              {"kv": plan.kv, "value_zk": sealed})
    else:
        v.web("PUT", f"{v.base}/values", {"kv": plan.kv,
                                          "values": [{"name": name, "value_zk": sealed}]})
    n = len(plan.readers)
    return plan, f"{name} stored for {plan.agent or v.slug} (sealed to {n} reader{'s' if n != 1 else ''})"


# ──────────────────────────────────────────────────────────────────────────────
# rendering
# ──────────────────────────────────────────────────────────────────────────────

def render_status(st: dict) -> str:
    lines = [f"agent {st['agent']}: zero-knowledge {'ON' if st['enabled'] else 'off'}"
             + (f" (kv {st['kv']})" if st["enabled"] else "")]
    for w in st["wraps"]:
        lines.append(f"  wrap  {w['kind']:<8} {w['target'] if w['target'] is not None else '-'}"
                     f"  kv {w['kv']}  {w['label']}")
    for p in st["pending"]:
        lines.append(f"  PENDING  {p}")
    lines += [f"  note: {n}" for n in st["notes"]]
    lines.append(f"  this device: {st['this_device']}")
    return "\n".join(lines)


def render(res: ZkResult) -> str:
    lines = [f"agent {res.slug}"]
    lines += [f"  wrapped for: {w}" for w in res.wrapped]
    lines += [f"  done: {a}" for a in res.actions]
    lines += [f"  note: {n}" for n in res.notes]
    return "\n".join(lines)


def show_recovery_code(res: ZkResult, echo=click.echo, to_file: str = "") -> None:
    """The one place a recovery code is ever shown — on the terminal, once. With
    ``to_file`` it goes to a NEW 0600 file instead and only the path is shown, so an
    unattended run never puts the code in a transcript or log."""
    if not res.recovery_code:
        return
    if to_file:
        path = Path(to_file).expanduser()
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(res.recovery_code + "\n")
        echo(f"RECOVERY CODE for {res.slug} (kv {res.kv}) written to {path} (0600) — "
             "canopy keeps no copy. Move it somewhere offline, then delete the file.")
        return
    echo("")
    echo(f"RECOVERY CODE for {res.slug} (kv {res.kv}) — shown ONCE; canopy keeps no copy.")
    echo("Store it offline. It opens the vault if every device and passkey is lost.")
    echo(f"    {res.recovery_code}")
    echo("")


def _ask(targets: list) -> bool:
    click.echo("The vault key will be wrapped to these PUBLIC keys, as canopy-web lists them:")
    for t in targets:
        click.echo(f"  - {t.describe()}")
    return click.confirm("Proceed?", default=False)


# ──────────────────────────────────────────────────────────────────────────────
# CLI
# ──────────────────────────────────────────────────────────────────────────────

AGENT_OPT = click.option("--agent", "slug", default="", help="The agent's canopy-web slug.")
VAULT_OPT = click.option("--vault", "vault_id", default="",
                         help="A workspace vault's id, instead of --agent (`canopy vault ws list`).")
YES_OPT = click.option("--yes", is_flag=True,
                       help="Do not ask before wrapping to the listed targets.")
RECOVERY_FILE_OPT = click.option(
    "--recovery-file", "recovery_file", default="", metavar="PATH",
    help="Write the recovery code to this NEW file (0600) instead of the terminal.")


def _refuse_existing(recovery_file: str) -> None:
    """Checked BEFORE the vault changes: a code that cannot be written is a code lost."""
    if recovery_file and Path(recovery_file).expanduser().exists():
        raise ZkCliError(f"--recovery-file {recovery_file} already exists — name a new file")


def _vault(slug: str, vault_id: str = "") -> ZkVault:
    from orchestrator.vault_cli import _token
    if bool(slug) == bool(vault_id):
        raise ZkCliError("name exactly one of --agent or --vault")
    return ZkVault(slug or f"vault {vault_id}", token=_token(), vault_id=vault_id)


@click.group("zk")
def zk_group():
    """Zero-knowledge vault: this device as a member of an agent's vault.

    canopy-web stores only ciphertext and wrapped keys; values are encrypted and the vault
    key wrapped HERE. Never prints a value or a key (a recovery code is shown once)."""


@zk_group.command("status")
@AGENT_OPT
@VAULT_OPT
@click.option("--json", "as_json", is_flag=True)
def status_cmd(slug, vault_id, as_json):
    """Whether the agent is zero-knowledge, its kv, wraps, pending targets, and whether
    this device holds a wrap."""
    st = run_status(_vault(slug, vault_id))
    click.echo(json.dumps(st, indent=1, sort_keys=True, default=str) if as_json
               else render_status(st))


@zk_group.command("enable")
@AGENT_OPT
@VAULT_OPT
@YES_OPT
@RECOVERY_FILE_OPT
def enable_cmd(slug, vault_id, yes, recovery_file):
    """Turn zero-knowledge on: a new vault key, every current value encrypted here, the
    key wrapped for this device, your keyset, each pending target and a recovery code."""
    _refuse_existing(recovery_file)
    res = run_enable(_vault(slug, vault_id), confirm=None if yes else _ask)
    click.echo(render(res))
    show_recovery_code(res, to_file=recovery_file)


def _ask_endorsers(fresh: list, readers: dict) -> bool:
    click.echo("First contact: these people vouch for who can read this agent, and you have "
               "not pinned them yet. Check each fingerprint with them out of band.", err=True)
    for en in fresh:
        click.echo(f"  - {en.describe()}", err=True)
        for rk in en.endorses:
            click.echo(f"      endorses {readers[rk].describe()}", err=True)
    return click.confirm("Trust (pin) them and seal to what they endorse?", default=False,
                         err=True)


@zk_group.command("set")
@AGENT_OPT
@VAULT_OPT
@click.argument("name", required=False, default="")
@click.option("--from-env", "from_env", default="",
              help="Read the value from this environment variable instead of stdin.")
@click.option("--sealed", is_flag=True,
              help="Seal the value (zks1) to the agent's readers that a person you trust "
                   "endorsed — no vault key needed. Endorsers are pinned in "
                   "~/.canopy/vault-pins.json.")
@click.option("--request", "request_id", default="", metavar="ID",
              help="Answer the agent's secret request ID (implies --sealed; NAME optional).")
@click.option("--yes", is_flag=True,
              help="With --sealed: pin first-seen endorsers without asking.")
def set_cmd(slug, vault_id, name, from_env, sealed, request_id, yes):
    """Store one value. The value is read from stdin (or a hidden prompt on a terminal, or
    --from-env) — never from argv. Default: encrypted here under the vault key (this
    device must hold a wrap). --sealed / --request: sealed to endorsed readers instead."""
    import os

    def read_value() -> str:
        if from_env:
            if from_env not in os.environ:
                raise ZkCliError(f"${from_env} is not set")
            return os.environ[from_env]
        if sys.stdin.isatty():
            return click.prompt(f"{name or 'value'}", hide_input=True)
        return sys.stdin.read().rstrip("\n")

    if sealed or request_id:
        if yes:
            confirm = lambda fresh, readers: True  # noqa: E731
        elif from_env or sys.stdin.isatty():
            confirm = _ask_endorsers
        else:
            def confirm(fresh, readers):     # the value is on stdin: never read it as a "y"
                raise ZkCliError(
                    "first contact with " + ", ".join(en.describe() for en in fresh)
                    + " needs a confirmation, and stdin carries the value — run it on a "
                      "terminal or with --from-env, or pass --yes once you have checked the "
                      "fingerprint")
        if vault_id:
            raise ZkCliError("--sealed is for an agent's secret requests; a workspace vault value is "
                             "set encrypted (drop --sealed)")
        plan, line = run_set_sealed(_vault(slug), name, read_value, request_id=request_id,
                                    confirm=confirm)
        for en in plan.pinned:
            click.echo(f"pinned {en.describe()}", err=True)
        for s in plan.skipped:
            click.echo(f"not sealed to: {s}", err=True)
        click.echo(line)
        return
    if not name:
        raise ZkCliError("which secret? give NAME")
    value = read_value()
    if not value:
        raise ZkCliError("refusing to store an empty value")
    click.echo(render(run_set(_vault(slug, vault_id), {name: value})))


@zk_group.command("grant")
@AGENT_OPT
@VAULT_OPT
@YES_OPT
def grant_cmd(slug, vault_id, yes):
    """Wrap the vault key for every pending target (approved devices of routed runners,
    agent admins with a keyset) — unwrapped with this device's own wrap."""
    click.echo(render(run_grant(_vault(slug, vault_id), confirm=None if yes else _ask)))


@zk_group.command("rotate")
@AGENT_OPT
@YES_OPT
@click.option("--drop", "drops", multiple=True, metavar="KIND:ID",
              help="Leave a member out of the new key, e.g. device:12 or member:7 "
                   "(revoked devices and removed admins canopy-web marks inactive are "
                   "left out already).")
@RECOVERY_FILE_OPT
@click.option("--campaign", "campaign", default=None, metavar="ID",
              help="Rotate for this rotation campaign (canopy-web names it on the vault); refused "
                   "unless the campaign is due here. Holders it allows no key for are left out.")
def rotate_cmd(slug, yes, drops, recovery_file, campaign):
    """A new vault key and kv: re-wrap for every remaining member, re-encrypt every value,
    and a new recovery code. How access is REMOVED. A rotation campaign due on the vault is
    reported to it (``--campaign`` to insist on one)."""
    drop = set()
    for d in drops:
        kind, _, ident = d.partition(":")
        if kind not in ("device", "member") or not ident:
            raise ZkCliError(f"--drop {d!r}: use device:<key id> or member:<user id>")
        drop.add((kind, ident))
    _refuse_existing(recovery_file)
    res = run_rotate(_vault(slug), drop=drop, confirm=None if yes else _ask, campaign=campaign)
    click.echo(render(res))
    show_recovery_code(res, to_file=recovery_file)


@zk_group.command("settle")
@AGENT_OPT
def settle_cmd(slug):
    """Re-encrypt values canopy-web sealed to this device (``zks1:`` — a Gmail token from
    Connect Google, a rotated canopy-pat) under the vault key, so every member and
    device can read them. Import and switch do this on their own."""
    click.echo(render(run_settle(_vault(slug))))


@zk_group.command("keep")
@click.option("--json", "as_json", is_flag=True)
def keep_cmd(as_json):
    """Pass on every vault key this runner holds to whoever is waiting and trusted: a
    member of the agent's vault whose key is already pinned (this box's pin file or the
    vault's keepers' record), or a machine such a person endorsed for that vault. A cloud
    box also re-seals the connections it holds for machines their owner's signed statement
    allows, and revokes those being disconnected. The runner runs this on its own clock;
    safe to run by hand any time."""
    # vault_keeper imports this module's helpers, so it is imported here, at the call.
    from orchestrator import vault_keeper

    status: dict = {}
    results = vault_keeper.run_keep(status=status)
    if as_json:
        click.echo(json.dumps([r.__dict__ for r in results], indent=2))
    else:
        click.echo(vault_keeper.render(results))
        n = status.get("refusals_reported")
        if n is not None:
            click.echo(f"refused people: {n} reported to canopy-web")
        elif "refusals_reported" in status:
            click.echo("refused people: not reported to canopy-web (see the log line above)")


# ──────────────────────────────────────────────────────────────────────────────
# `canopy vault ws` — a workspace's vaults: make one, say what it serves, add people. Its values and key
# copies go through `canopy vault zk … --vault <id>`, exactly as an agent's do.
# ──────────────────────────────────────────────────────────────────────────────

def _ws_call(method: str, path: str, body=None):
    from orchestrator.vault_cli import _token
    try:
        return canopy_web.call(method, path, body, token=_token())
    except canopy_web.CanopyError as e:
        raise ZkCliError(f"canopy-web refused {method} {path}: {str(e)[:300]}") from None


def _serves(a: dict) -> str:
    """What one attachment of a workspace vault serves: an agent, a whole workspace and
    below, or a runner (the Claude-credentials vaults attach to the machine that uses them)."""
    if a.get("agent"):
        return f"agent {a['agent']}"
    if a.get("runner"):
        return f"runner {a.get('runner_name') or a['runner']}"
    if a.get("workspace"):
        return f"{a['workspace']} and below"
    return "(unknown)"


def render_ws_vault(v: dict) -> str:
    lines = [f"{v.get('workspace')}/{v.get('name')}  (id {v.get('vault_id')}, kv {v.get('kv')})"]
    for a in v.get("attachments") or []:
        lines.append(f"  serves: {_serves(a)}")
    for m in v.get("members") or []:
        lines.append(f"  member: {m.get('email')} ({m.get('role')}; {', '.join(m.get('sources') or [])})"
                     + ("" if m.get("has_vault_key") else " — no vault key yet"))
    if v.get("secrets"):
        lines.append(f"  secrets: {', '.join(v['secrets'])}")
    return "\n".join(lines)


@click.group("ws")
def ws_group():
    """A workspace's vaults: shared secrets its agents read, layered under each agent's own."""


@ws_group.command("list")
@click.option("--workspace", required=True)
@click.option("--json", "as_json", is_flag=True)
def ws_list_cmd(workspace, as_json):
    """Every vault in WORKSPACE: what it serves, who is in it and why, its secret names."""
    rows = _ws_call("GET", f"/api/workspaces/{workspace}/vaults") or []
    click.echo(json.dumps(rows, indent=1) if as_json
               else ("\n".join(render_ws_vault(v) for v in rows) or f"{workspace} has no vaults"))


@ws_group.command("create")
@click.option("--workspace", required=True)
@click.option("--name", required=True)
def ws_create_cmd(workspace, name):
    """Make a vault (workspace owners only). Then `attach` it and `canopy vault zk enable --vault`."""
    click.echo(render_ws_vault(_ws_call("POST", f"/api/workspaces/{workspace}/vaults", {"name": name})))


@ws_group.command("attach")
@click.option("--vault", "vault_id", required=True)
@click.option("--agent", default="", help="Serve this one agent.")
@click.option("--workspace", default="", help="Serve every agent in this workspace and below.")
def ws_attach_cmd(vault_id, agent, workspace):
    if bool(agent) == bool(workspace):
        raise ZkCliError("name exactly one of --agent or --workspace")
    body = {"agent": agent} if agent else {"workspace": workspace}
    click.echo(render_ws_vault(_ws_call("POST", f"/api/vaults/{vault_id}/attachments", body)))


@ws_group.command("add-member")
@click.option("--vault", "vault_id", required=True)
@click.option("--email", required=True)
# A vault's roles are the agent's (canopy-web): admin or member; owner comes from owning
# the agent or workspace. use / manage, the earlier words, are still accepted.
@click.option("--role", type=click.Choice(["member", "admin", "use", "manage"]), default="member",
              help="member (opens the values) or admin (also changes who is in the vault).")
def ws_add_member_cmd(vault_id, email, role):
    click.echo(render_ws_vault(_ws_call("POST", f"/api/vaults/{vault_id}/members",
                                        {"email": email, "role": role})))
