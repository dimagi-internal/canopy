"""`canopy coach ledger` — the coaching agent's memory of its notes: one small ledger per person,
references only.

WHAT IT HOLDS (per person, keyed by email): for each thing the agent sent them — the date, the type
(retrospective | explanatory | status), the habit/rubric ids it was about, REFERENCES to the evidence
(session id + message index, "<session>:<index>"), a hash of those references, the mail thread id,
and how they replied (none | useful | wrong | already_knew | pause). Plus "paused until", their own
coaching approach (`prefs`: daily, weekly or ad hoc) and the habits they said were wrong (never
raised again).

WHAT IT NEVER HOLDS: a quote, a prompt, a tool output, a paraphrase of a session. Every field is an
id, a date or one of a closed set of words, and `record-note` refuses anything else. A reference is
only meaningful to someone who can already read that session through `canopy coach read`, which
has its own checks.

WHERE: one JSON file per agent on the box that runs it, ~/.canopy/coach/<agent>/ledger.json (the
directory overridable with $CANOPY_COACH_HOME, the file with $CANOPY_COACH_LEDGER), directory 0700,
file 0600, written atomically under a lock. Two agents on one box never share a ledger. WHO CAN
READ IT: the OS user the turns run as, on that box; turns reach it only through this command, which
refuses to show or change a person's entry to anyone but that person, the agent's owner/admins or a
scheduled run (the same rule as `canopy coach read`). Whatever a command prints lands in that
turn's log, which the agent's owner and admins can read, so the commands print ids and dates,
never text.

THE BACKUP: after each change the whole file also goes to canopy-web (`coach_canopy`), one
versioned state document per agent, and comes back only when the local file is missing, so a new
box keeps pauses and "wrong" replies. canopy-web's own rule on who may read it: the agent's owner
and admins, or a turn of the agent's login answering to nobody or to one of them. The local file
stays the working copy. A push that fails leaves the change marked (`<ledger>.backup`, 0600) and
every later command tries again, so `forget` and `pause` reach the backup at the first chance;
their output says `"backup": "pushed"` or `"pending"`. If two copies ever diverge (a version
conflict) they are merged towards quiet: notes are unioned, a pause stays, a forgotten person stays
forgotten. With no local file and no way to read the backup, `due` and `gate` answer `skip`
(`backup_unreachable`), because an empty ledger would forget that a person paused.

WHAT `forget` KEEPS: a hash of the address and the date (`forgotten`), so a merge with an older copy
cannot bring the person back. canopy-web's analytics facts about their notes and replies (ids and
closed words, `coaching.*`) also stay; `forget` cannot remove them.

FACTS: `record-note` and `reply` also tell canopy-web a note went out and how they replied, as ids
and closed words, best-effort: a failed call changes nothing here. A dry run tells canopy-web
nothing. Nothing here reads them back.

THE HOLD (dry run): from `--dry-run`, $CANOPY_COACH_DRY_RUN=1, or `dry_run` in the agent's
`config/coach.json` — which is ON by default, so a new coach renders and sends nothing until its
owner turns it off. Under it `record-note` only prints what it would record: no ledger file, no
backup push, no fact. `reply`, `resume` and `forget` still work, because they are a person's own
word, and a pause or a forgetting must not wait for the hold to lift.

CONFIG: `config/coach.json` in the agent's repo: $CANOPY_AGENT_REPO when it is a path to a checkout,
else the agent repo the cwd is in, else the agent's checkout found on this box by its slug (this turn's
worktree `$WORK_DIR/agents/<slug>/<turn>`, the runner clone `$AGENT_ROOT/<slug>`, a laptop's
`~/.canopy/agents/<slug>` or emdash checkout, the installed plugin) — on a runner $CANOPY_AGENT_REPO is
a repo NAME (`owner/name`), whose name is searched too. Else the built-in defaults below (a dry run), with
a warning on stderr naming every place looked. `canopy coach ledger config` prints the effective values
and where they came from.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sys
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import click

from orchestrator import coach_canopy as canopy
from orchestrator import coach_sessions as sessions
from orchestrator.file_lock import lock_exclusive

PROG = "canopy coach ledger"

TYPES = ("retrospective", "explanatory", "status")
STATUS_REASONS = ("no_readable_sessions", "no_new_sessions", "nothing_to_flag")
REPLIES = ("none", "useful", "wrong", "already_knew", "pause")
PAUSE_DAYS = 28
# A person's own coaching approach: `daily` or `weekly` (the pass looks at what is new that often) or
# `adhoc` (only when they ask: "coach me", or the button on a session). Weekly is the house default.
MODES = ("daily", "weekly", "adhoc")
MODE_DAYS = {"daily": 1, "weekly": 7}
LEGACY_MODES = {"scheduled": "weekly"}      # the first cut of this setting, before daily/weekly
SETTINGS = "https://canopy.dimagi.com/settings"

DEFAULTS = {
    # a new coach holds everything until its owner turns this off in config/coach.json
    "dry_run": True,
    # at most one coaching note per person per this many days
    "min_days_between_notes": 7,
    # how far back a person's FIRST look goes, and how many sessions one pass reads
    "first_look_days": 7,
    "max_sessions_per_person": 20,
    # a status message of this reason goes to one person at most once per N days
    "status_gap_days": {"no_readable_sessions": 14, "no_new_sessions": 28, "nothing_to_flag": 14},
}

HABIT_RE = re.compile(r"^[A-Z][A-Z0-9]*(-[A-Z0-9]+)*$")     # H3, R-VERIFY-1, C-RUNNER
REF_RE = re.compile(r"^[A-Za-z0-9_-]{6,64}:\d{1,7}$")        # <session id>:<message index>
THREAD_RE = re.compile(r"^[A-Za-z0-9_.:-]{3,128}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def refuse(msg: str):
    sessions.refuse(msg, PROG)


def coach() -> str:
    return sessions.coach(PROG)


# ---- who is asking: the same rule, and the same envelope reader, as `canopy coach read` ---------

def resolve_person(person: str) -> str:
    """`me` is the person asking this turn; anything else must be an email address."""
    kind, email = sessions.asker(sessions.envelope())
    if person.strip().lower() == "me":
        if kind == "unknown" or not email:
            refuse("`me` needs a verified person asking in this turn (a scheduled run has no `me`).")
        return email
    person = person.strip().lower()
    if not EMAIL_RE.match(person):
        refuse(f"--person must be an email address or `me`, not {person!r}")
    return person


def authorize(person: str) -> str:
    """The person themselves, the agent's owner/admins or a scheduled run — nobody else."""
    email = resolve_person(person)
    kind, asker_email = sessions.asker(sessions.envelope())
    if kind == "privileged" or (kind == "person" and asker_email == email):
        return email
    refuse(f"only the person themselves, or {coach()}'s owner/admins or a scheduled coaching run, "
           f"may use {email}'s coaching record. This turn was asked by {asker_email or 'an unknown caller'}.")


def require_privileged():
    kind, email = sessions.asker(sessions.envelope())
    if kind != "privileged":
        refuse(f"only {coach()}'s owner/admins or a scheduled run may do this "
               f"(this turn was asked by {email or 'an unknown caller'}).")


# ---- storage -------------------------------------------------------------------------------------

def coach_home() -> Path:
    """This agent's coaching directory on this box: never shared with another agent."""
    override = os.environ.get("CANOPY_COACH_HOME", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".canopy" / "coach" / coach()


def ledger_path() -> Path:
    override = os.environ.get("CANOPY_COACH_LEDGER", "").strip()
    return Path(override) if override else coach_home() / "ledger.json"


def today() -> date:
    return datetime.now(timezone.utc).date()


def empty() -> dict:
    return {"version": 1, "people": {}}


def load() -> dict:
    try:
        db = json.loads(ledger_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return empty()
    except (OSError, ValueError):
        refuse(f"{ledger_path()} is unreadable or not JSON — not overwriting it. Move it aside to start fresh.")
    if not isinstance(db, dict) or not isinstance(db.get("people"), dict):
        refuse(f"{ledger_path()} is not a coach ledger — not overwriting it.")
    return db


@contextlib.contextmanager
def locked():
    """Hold the ledger for one read-modify-write: dispatched turns for different people can overlap."""
    p = ledger_path()
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(p.with_name(p.name + ".lock"), "a", encoding="utf-8") as lock, lock_exclusive(lock):
        yield


def _write_private(p: Path, text: str) -> None:
    tmp = p.with_name(p.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.chmod(tmp, 0o600)
    tmp.replace(p)


def save(db: dict) -> None:
    _write_private(ledger_path(), json.dumps(db, indent=2, sort_keys=True))


# ---- the backup on canopy-web --------------------------------------------------------------------
# Always called with the lock held, so one box's overlapping turns push one at a time. The calls have
# a short timeout. A 409 therefore means another copy exists (another box, or a push whose answer was
# lost), which `merge` reconciles.

def state_path() -> Path:
    p = ledger_path()
    return p.with_name(p.name + ".backup")


def load_state() -> dict:
    """version: what canopy-web last acknowledged. dirty: a local change it has not got.
    unreconciled: this copy started while the backup could not be read, so it may be missing a pause."""
    state = {"version": 0, "dirty": False, "unreconciled": False}
    try:
        stored = json.loads(state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return state
    if isinstance(stored, dict):
        state.update({k: stored[k] for k in state if k in stored})
    return state


def save_state(state: dict) -> None:
    _write_private(state_path(), json.dumps(state))


def forgotten_key(email: str) -> str:
    return "sha256:" + hashlib.sha256(email.lower().encode()).hexdigest()[:24]


REPLY_WEIGHT = {r: i for i, r in enumerate(("none", "useful", "already_knew", "wrong", "pause"))}


def _merge_person(a: dict, b: dict) -> dict:
    notes = {n["id"]: n for n in b.get("notes", [])}
    for n in a.get("notes", []):
        other = notes.get(n["id"])
        if other is None or REPLY_WEIGHT.get(n.get("reply"), 0) >= REPLY_WEIGHT.get(other.get("reply"), 0):
            notes[n["id"]] = n
    pauses = [p for p in (a.get("paused_until"), b.get("paused_until")) if p]
    out = {"notes": sorted(notes.values(), key=lambda n: (n["date"], n["id"])),
           "paused_until": max(pauses) if pauses else None,
           "suppressed": {**b.get("suppressed", {}), **a.get("suppressed", {})}}
    prefs = [p for p in (a.get("prefs"), b.get("prefs")) if p]
    if prefs:
        out["prefs"] = max(prefs, key=lambda p: p.get("on", ""))
    return out


def merge(local: dict, remote: dict) -> dict:
    """Two copies into one, always towards quiet: every note, the later pause (so a `resume` that
    only one copy saw can lose, and the person stays paused until the date), every retired habit. A
    forgotten person loses whatever is dated on or before the forgetting, in either copy."""
    forgotten = dict(remote.get("forgotten") or {})
    for key, on in (local.get("forgotten") or {}).items():
        forgotten[key] = max(on, forgotten.get(key, on))
    people = {}
    for email in set(local.get("people", {})) | set(remote.get("people", {})):
        person = _merge_person(local.get("people", {}).get(email, {}), remote.get("people", {}).get(email, {}))
        gone = forgotten.get(forgotten_key(email))
        if gone:
            person["notes"] = [n for n in person["notes"] if n["date"] > gone]
            person["suppressed"] = {h: v for h, v in person["suppressed"].items() if v.get("on", "") > gone}
            if not person["notes"]:
                continue
        people[email] = person
    out = {**remote, **local, "people": people}
    if forgotten:
        out["forgotten"] = forgotten
    return out


def push(db: dict, state: dict) -> str:
    """Send this copy to canopy-web. 'pushed', or 'pending' with the change still marked."""
    state["dirty"] = True
    for _ in range(2):
        status, body = canopy.write_state(state["version"], db)
        if status == 200 and body:
            state.update(version=body.get("version", state["version"] + 1), dirty=False, unreconciled=False)
            break
        if status != 409:
            break
        status, body = canopy.read_state()
        if status != 200 or not body or not isinstance(body.get("document"), dict):
            break  # this turn may not read it (a colleague's): a later turn reconciles
        db = merge(db, body["document"])
        save(db)
        state["version"] = body.get("version", state["version"])
    save_state(state)
    return "pending" if state["dirty"] else "pushed"


def prepare() -> bool:
    """Before a command uses the ledger: restore a missing file, and retry a change that has not
    reached the backup. False when the local copy may be missing what the backup holds."""
    with locked():
        state = load_state()
        if not ledger_path().exists():
            status, body = canopy.read_state()
            if status == 200 and body is not None:
                document = body.get("document")
                # Saved even when there is no backup yet: the answer "nothing to restore" is known now,
                # and a later turn that may not read the backup must not have to ask again.
                save(document if isinstance(document, dict) and isinstance(document.get("people"), dict)
                     else empty())
                state.update(version=body.get("version", 0), dirty=False, unreconciled=False)
            else:
                state.update(version=0, unreconciled=True)
            save_state(state)
        elif state["dirty"] or state["unreconciled"] or not state_path().exists():
            # No marker beside an existing file: a ledger from before the backup, not yet sent.
            push(load(), state)
        return not state["unreconciled"]


def tell_canopy(fact, *args) -> None:
    """A fact is worth less than the note: nothing it does can stop the command."""
    try:
        fact(*args)
    except Exception:  # noqa: BLE001
        pass


def entry(db: dict, email: str, create: bool = False) -> dict:
    if email not in db["people"]:
        if not create:
            return {"notes": [], "paused_until": None, "suppressed": {}}
        db["people"][email] = {"notes": [], "paused_until": None, "suppressed": {}}
    return db["people"][email]


# ---- config --------------------------------------------------------------------------------------

def _repo_agent(repo: Path) -> str:
    try:
        return (json.loads((repo / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8")) or {}).get("name") or ""
    except (OSError, ValueError, AttributeError):
        return ""


def _slug_candidates(slug: str, named: str) -> "list[Path]":
    """Where the agent's checkout can be on this box, best first. The same places canopy itself
    puts one: the turn's worktree (`<work>/agents/<slug>/<turn>`, what a cloud runner checks out),
    the runner clone `agent prepare --runner` makes (`$AGENT_ROOT/<slug>`), a laptop's
    materialized `~/.canopy/agents/<slug>`, an emdash checkout (`repo_paths`), and the installed
    plugin. `named` (a runner's `owner/name`) adds its NAME to the slug."""
    from orchestrator import agent_materialize, repo_paths
    from orchestrator.agent_email import installed_plugin_root

    names = [n for n in dict.fromkeys([slug, named.rstrip("/").rsplit("/", 1)[-1] if named else ""]) if n]
    out: list[Path] = []
    work = os.environ.get("WORK_DIR", "").strip()
    turn = os.environ.get("CANOPY_TURN_ID", "").strip()
    for n in names:
        if work and turn:
            for t in dict.fromkeys([turn, turn[:8]]):
                out.append(Path(work).expanduser() / "agents" / n / t)
        out.append(agent_materialize.default_dest(n, runner=True))
        out.append(agent_materialize.default_dest(n, runner=False))
        found = repo_paths.resolve_repo_path(n)
        if found is not None:
            out.append(found)
        plugin = installed_plugin_root(n)
        if plugin is not None:
            out.append(plugin)
    return list(dict.fromkeys(out))


#: Warn once per process when the config falls back to the defaults.
_WARNED: list = []


def config_file() -> "tuple[Path | None, str]":
    """(path, source) of the agent's `config/coach.json`: $CANOPY_AGENT_REPO's, else the one in the
    agent repo the cwd is in (walking up to the repo root), else the agent's checkout located by its
    slug (`_slug_candidates`). A repo that declares a DIFFERENT agent is not this agent's config.
    (None, "defaults") when there is none — with one loud line on stderr naming where it looked,
    because the defaults are a dry run and a coach silently holding everything looks like a bug."""
    named = os.environ.get("CANOPY_AGENT_REPO", "").strip()
    looked: list[str] = []
    # A runner may set it to the repo's NAME (owner/name), not a checkout: only a path counts here.
    if named and Path(named).expanduser().is_absolute():
        f = Path(named).expanduser() / "config" / "coach.json"
        if f.is_file():
            return f, "agent_repo"
        looked.append(str(f))
    try:
        slug = canopy.agent_slug()
    except canopy.NoAgent:
        slug = ""
    here = Path.cwd().resolve()
    for d in (here, *here.parents):
        f = d / "config" / "coach.json"
        if f.is_file():
            declared = _repo_agent(d)
            if not (declared and slug and declared != slug):
                return f, "cwd_repo"
        if (d / ".git").exists() or (d / ".claude-plugin").is_dir():
            break
    looked.append(f"the repo around {here}")
    if slug:
        repo_name = "" if (not named or Path(named).expanduser().is_absolute()) else named
        for d in _slug_candidates(slug, repo_name):
            f = d / "config" / "coach.json"
            if f.is_file():
                declared = _repo_agent(d)
                if not (declared and declared != slug):
                    return f, "agent_checkout"
            looked.append(str(f))
    if not _WARNED:
        _WARNED.append(True)
        who = f"agent {slug!r}" if slug else "no agent (CANOPY_AGENT unset)"
        print(f"canopy coach: WARNING — no config/coach.json found for {who}; using the built-in "
              f"defaults, which are a DRY RUN (nothing is recorded or sent). Looked in: "
              f"{'; '.join(looked)}. Set $CANOPY_AGENT_REPO to the agent's checkout path, or run "
              f"from inside it.", file=sys.stderr)
    return None, "defaults"


def config(dry_run_flag: bool = False) -> dict:
    cfg = json.loads(json.dumps(DEFAULTS))
    path, source = config_file()
    user = {}
    if path is not None:
        try:
            user = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            user = {}
        if not isinstance(user, dict):
            user = {}
    for k, v in user.items():
        if k.startswith("_"):
            continue
        if isinstance(v, dict) and isinstance(cfg.get(k), dict):
            cfg[k].update(v)
        else:
            cfg[k] = v
    why = ("config" if "dry_run" in user else "default") if cfg["dry_run"] else None
    env = os.environ.get("CANOPY_COACH_DRY_RUN", "").strip().lower()
    if env in ("1", "true", "yes"):
        cfg["dry_run"], why = True, "env"
    if dry_run_flag:
        cfg["dry_run"], why = True, "flag"
    cfg["dry_run_why"] = why
    cfg["source"] = source
    cfg["source_path"] = str(path) if path is not None else None
    return cfg


# ---- the decision --------------------------------------------------------------------------------

def _d(s: str) -> date:
    return date.fromisoformat(s)


def last_contact(person: dict) -> dict | None:
    return person["notes"][-1] if person["notes"] else None


def last_real_note(person: dict) -> dict | None:
    real = [n for n in person["notes"] if n["type"] != "status"]
    return real[-1] if real else None


def told_recently(person: dict, reason: str, cfg: dict) -> str | None:
    """The date a status message of `reason` last went to them, if inside its quiet period."""
    gap = int(cfg["status_gap_days"].get(reason, 14))
    for n in reversed(person["notes"]):
        if n["type"] == "status" and n.get("reason") == reason and (today() - _d(n["date"])).days < gap:
            return n["date"]
    return None


def decide(person: dict, readable: int, new: int, cfg: dict, requested: bool = False) -> dict:
    """What this person's turn does. Never 'nothing': a person is coached, told why not, or skipped
    for a reason that is recorded (they paused, or they heard from the agent this week)."""
    until = person.get("paused_until")
    if until and _d(until) >= today():
        return {"action": "skip", "reason": "paused", "until": until}
    mode = _mode(person)
    if not requested and mode == "adhoc":
        return {"action": "skip", "reason": "adhoc_only"}
    last = last_contact(person)
    gap = _gap_days(mode, cfg)
    if not requested and last and (today() - _d(last["date"])).days < gap:
        return {"action": "skip", "reason": "contacted_this_week", "last": last["date"]}
    if readable <= 0:
        return _tell_or_skip("no_readable_sessions", person, cfg)
    if requested:
        return {"action": "coach", "reason": "requested", "suppressed": sorted(person.get("suppressed", {}))}
    if new <= 0:
        return _tell_or_skip("no_new_sessions", person, cfg,
                             since=(last_real_note(person) or {}).get("date"))
    return {"action": "coach", "reason": "due" if last_real_note(person) else "never_coached",
            "suppressed": sorted(person.get("suppressed", {}))}


def _mode(person: dict) -> str:
    mode = (person.get("prefs") or {}).get("mode", "weekly")
    mode = LEGACY_MODES.get(mode, mode)
    return mode if mode in MODES else "weekly"


def _gap_days(mode: str, cfg: dict) -> int:
    """Days between notes: a daily person's own choice, else the house gap (`min_days_between_notes`)."""
    return MODE_DAYS["daily"] if mode == "daily" else int(cfg["min_days_between_notes"])


def effective_prefs(person: dict, cfg: dict) -> dict:
    mode = _mode(person)
    return {"mode": mode, "every_days": None if mode == "adhoc" else _gap_days(mode, cfg),
            "set_on": (person.get("prefs") or {}).get("on"), "default": not person.get("prefs")}


def _tell_or_skip(reason: str, person: dict, cfg: dict, since: str | None = None) -> dict:
    when = told_recently(person, reason, cfg)
    if when:
        return {"action": "skip", "reason": "already_told", "told_reason": reason, "told_on": when}
    out = {"action": "tell", "reason": reason}
    if since:
        out["since"] = since
    return out


# ---- the fixed text of a status message ----------------------------------------------------------
# Plain, short, and honest about what the agent cannot see: every cause is "usually because", never
# a finding. The links were checked against canopy-web's frontend (SettingsPage: the Account
# section holds "Who can review your sessions"; the Runners section holds "Opted-in repos").

FOOTER = (
    "Reply \"wrong\" or \"already knew\" if this missed, or reply \"pause\" and I will stay quiet for "
    f"four weeks. You can turn coaching off any time: {SETTINGS}/account (Who can review your sessions)."
)

MESSAGES = {
    "no_readable_sessions": (
        "Hi,\n\n"
        "You turned on {agent} coaching, so I looked for your canopy sessions this week and found "
        "none I can read yet. That is usually because:\n"
        f"- your computer's canopy runner has not uploaded anything yet (it has to be paired and "
        f"running; check {SETTINGS}/runners),\n"
        f"- the repo you work in is not switched on under \"Opted-in repos\" on that same page "
        "(canopy only copies sessions from repos you opted in), or\n"
        "- the sessions were in a conversation or on a machine set up as sensitive, which I never "
        "read.\n\n"
        "I cannot see from my side which of these it is. If you use Claude Code through canopy and "
        "this looks right, reply and tell me. I check every Monday and will not repeat this for two "
        "weeks.\n\n" + FOOTER
    ),
    "no_new_sessions": (
        "Hi,\n\n"
        "I have not found new canopy sessions of yours to read{since_clause}. That is usually "
        "because there are no new ones yet, or a new one is in a repo that is not switched on under "
        f"\"Opted-in repos\" ({SETTINGS}/runners), or has not uploaded yet. I cannot see which from "
        "my side. Nothing is wrong on your end if you have simply been away.\n\n"
        "I check every Monday and will write when there is something new to say.\n\n" + FOOTER
    ),
    "nothing_to_flag": (
        "Hi,\n\n"
        "I read {readable} of your recent canopy sessions and nothing stood out that I would suggest "
        "changing this time. That is a good result, not a gap. I write when I have something specific "
        "and quoted, and I check every Monday.\n\n" + FOOTER
    ),
}


def render_message(reason: str, since: str = "", readable: int = 0, agent: str = "") -> str:
    if reason not in MESSAGES:
        refuse(f"unknown status reason {reason!r}; one of {', '.join(STATUS_REASONS)}")
    if since and not DATE_RE.match(since):
        refuse("--since must be YYYY-MM-DD")
    return MESSAGES[reason].format(since_clause=f" since {since}" if since else "", readable=int(readable),
                                   agent=agent or coach())


# ---- recording -----------------------------------------------------------------------------------

def evidence_hash(habits: list, refs: list) -> str:
    raw = "|".join(sorted(set(refs))) + "#" + ",".join(sorted(set(habits)))
    return "sha256:" + hashlib.sha256(raw.encode()).hexdigest()[:24]


def build_note(note_type: str, habit=(), ref=(), reason: str = "", thread_id: str = "") -> dict:
    habits = sorted(set(habit or []))
    refs = sorted(set(ref or []))
    for h in habits:
        if not HABIT_RE.match(h):
            refuse(f"--habit {h!r} is not a habit/rubric id (like H3 or R-VERIFY-1)")
    for r in refs:
        if not REF_RE.match(r):
            refuse(f"--ref {r!r} is not <session id>:<message index>. The ledger holds references, "
                   "never quoted text.")
    if thread_id and not THREAD_RE.match(thread_id):
        refuse("--thread-id is not a mail thread id")
    note = {"id": "n-" + uuid.uuid4().hex[:8], "date": today().isoformat(), "type": note_type,
            "habits": habits, "refs": refs, "evidence_hash": evidence_hash(habits, refs),
            "reply": "none", "thread_id": thread_id or ""}
    if note_type == "status":
        if reason not in STATUS_REASONS:
            refuse(f"a status note needs --reason, one of {', '.join(STATUS_REASONS)}")
        note["reason"] = reason
    elif reason:
        refuse("--reason is only for status notes")
    elif note_type == "retrospective" and not refs:
        refuse("a retrospective note needs at least one --ref (the moment it is about, or the thing "
               "done well): no reference, no note")
    return note


def all_refs(person: dict) -> set:
    return {r for n in person["notes"] for r in n.get("refs", [])}


def _emit(doc, **kw) -> None:
    click.echo(json.dumps(doc, **kw))


def _begin(person: str, *, needs_ledger: bool = True, dry_run: bool = False, held: bool = False):
    """(email, cfg, backup_known) for a per-person command, after the who-may check."""
    coach()
    email = authorize(person)
    cfg = config(dry_run)
    held = held and cfg["dry_run"]
    backup_known = (not needs_ledger) or held or prepare()
    return email, cfg, backup_known, held


# ---- the commands --------------------------------------------------------------------------------

def caller_option(f):
    return click.option("--caller", default="", expose_value=False, metavar="PATH",
                        callback=lambda ctx, p, v: sessions.set_caller(v) if v else None,
                        help="The caller envelope a slash-command prompt names (must be under "
                             "~/.canopy/caller/).")(f)


def person_option(f):
    return click.option("--person", required=True, metavar="EMAIL|me",
                        help="Whose record: an email address, or `me` (the person asking).")(f)


@click.group("ledger")
@caller_option
def ledger_group():
    """The coaching agent's memory of its notes: ids, dates and closed words per person, never text.

    \b
    Per agent: ~/.canopy/coach/<agent>/ledger.json (0600; $CANOPY_COACH_HOME moves the directory,
    $CANOPY_COACH_LEDGER the file), backed up to canopy-web as the agent's state document. Only the
    person themselves, the agent's owner/admins or a scheduled run may use a person's record.
    A dry run (--dry-run, $CANOPY_COACH_DRY_RUN=1, or `dry_run` in config/coach.json, on by
    default) makes `record-note` print what it would record and change nothing."""


@ledger_group.command("due")
@caller_option
@person_option
@click.option("--readable", type=int, required=True, help="Sessions of theirs the agent can list, any age.")
@click.option("--new", type=int, required=True, help="Of those, since the last note (or the first look).")
@click.option("--requested", is_flag=True,
              help="The owner/admin or the person asked for this look: skips the weekly cooldown and the "
                   "new-sessions test, never a pause or an empty read.")
def due_cmd(person, readable, new, requested):
    """coach | tell | skip for one person, and why (JSON)."""
    email, cfg, known, _ = _begin(person)
    if not known:
        # An empty ledger would say "coach" to someone who paused. Nothing goes out until it is read.
        _emit({"action": "skip", "dispatch": False, "reason": "backup_unreachable"})
        return 0
    _emit(decide(entry(load(), email), readable, new, cfg, requested))
    return 0


@ledger_group.command("gate")
@caller_option
@person_option
def gate_cmd(person):
    """Sweep only: dispatch a turn for this person, or skip — from the ledger alone (JSON)."""
    email, cfg, known, _ = _begin(person)
    if not known:
        _emit({"action": "skip", "dispatch": False, "reason": "backup_unreachable"})
        return 0
    why = sessions.cannot_hand_off()
    if why:
        _emit({"dispatch": False, "reason": "not_a_scheduled_pass", "why": why})
        return 0
    d = decide(entry(load(), email), readable=1, new=1, cfg=cfg)
    _emit({"dispatch": d["action"] != "skip", "reason": d["reason"]})
    return 0


@ledger_group.command("record-note")
@caller_option
@person_option
@click.option("--type", "note_type", required=True, type=click.Choice(TYPES))
@click.option("--habit", multiple=True, metavar="ID", help="A habit/rubric id (H3, R-VERIFY-1). Repeatable.")
@click.option("--ref", multiple=True, metavar="SESSION:INDEX", help="Evidence reference. Repeatable.")
@click.option("--reason", default="", help="Status notes only: " + " | ".join(STATUS_REASONS) + ".")
@click.option("--thread-id", default="", help="The mail thread the note went out on.")
@click.option("--dry-run", is_flag=True, help="Print what would be recorded; write and send nothing.")
def record_note_cmd(person, note_type, habit, ref, reason, thread_id, dry_run):
    """Record a note that went out (ids, dates and closed words only)."""
    email, cfg, _, held = _begin(person, dry_run=dry_run, held=True)
    if held:
        _emit({"dry_run": True, "would_record": build_note(note_type, habit, ref, reason, thread_id)}, indent=2)
        return 0
    with locked():
        db = load()
        pe = entry(db, email, create=True)
        note = build_note(note_type, habit, ref, reason, thread_id)
        if note["refs"] and any(n["evidence_hash"] == note["evidence_hash"] for n in pe["notes"]):
            refuse("an earlier note already cited exactly this evidence for these habits — "
                   "pick something new or send nothing.")
        pe["notes"].append(note)
        out = {"id": note["id"], "evidence_hash": note["evidence_hash"], "date": note["date"]}
        save(db)
        out["backup"] = push(db, load_state())
        _emit(out)
    if not cfg["dry_run"]:
        tell_canopy(canopy.note_sent, email, note["id"], note["type"])
    return 0


@ledger_group.command("cited")
@caller_option
@person_option
@click.option("--ref", multiple=True, required=True, metavar="SESSION:INDEX")
def cited_cmd(person, ref):
    """Which of these references an earlier note already used (JSON)."""
    email, _, _, _ = _begin(person)
    used = all_refs(entry(load(), email))
    _emit({"already_cited": sorted(r for r in ref if r in used)})
    return 0


@ledger_group.command("reply")
@caller_option
@person_option
@click.option("--note", required=True, help="The id of an earlier note (n-xxxxxxxx).")
@click.option("--status", required=True, type=click.Choice([r for r in REPLIES if r != "none"]))
def reply_cmd(person, note, status):
    """Record how they replied; `pause` holds them for four weeks, `wrong`/`already_knew` retire the habits."""
    email, cfg, _, _ = _begin(person)
    with locked():
        db = load()
        pe = entry(db, email, create=True)
        n = next((x for x in pe["notes"] if x["id"] == note), None)
        if n is None:
            refuse(f"no note {note} for that person")
        n["reply"] = status
        if status in ("wrong", "already_knew"):
            for h in n["habits"]:
                pe["suppressed"][h] = {"status": status, "on": today().isoformat()}
        if status == "pause":
            pe["paused_until"] = (today() + timedelta(days=PAUSE_DAYS)).isoformat()
        out = {"note": n["id"], "reply": n["reply"], "paused_until": pe["paused_until"],
               "suppressed": sorted(pe["suppressed"])}
        save(db)
        out["backup"] = push(db, load_state())
        _emit(out)
    if not cfg["dry_run"]:
        tell_canopy(canopy.reply, email, n["id"], status)
    return 0


@ledger_group.command("resume")
@caller_option
@person_option
def resume_cmd(person):
    """They asked to start again: clear the pause."""
    email, _, _, _ = _begin(person)
    with locked():
        db = load()
        pe = entry(db, email, create=True)
        pe["paused_until"] = None
        out = {"paused_until": None}
        save(db)
        out["backup"] = push(db, load_state())
        _emit(out)
    return 0


@ledger_group.command("prefs")
@caller_option
@person_option
@click.option("--mode", type=click.Choice(MODES), default=None,
              help="daily or weekly: the pass looks at what is new that often; adhoc: only when asked. "
                   "Omit to print the current approach.")
def prefs_cmd(person, mode):
    """Their own coaching approach (daily | weekly | adhoc); prints it, or sets it with --mode."""
    email, cfg, _, _ = _begin(person)
    if mode is None:
        _emit(effective_prefs(entry(load(), email), cfg))
        return 0
    with locked():
        db = load()
        pe = entry(db, email, create=True)
        pe["prefs"] = {"mode": mode, "on": today().isoformat()}
        out = effective_prefs(pe, cfg)
        save(db)
        out["backup"] = push(db, load_state())
        _emit(out)
    return 0


@ledger_group.command("show")
@caller_option
@person_option
def show_cmd(person):
    """Their record: ids, dates, statuses (no text exists)."""
    email, _, _, _ = _begin(person)
    _emit(entry(load(), email), indent=2, sort_keys=True)
    return 0


@ledger_group.command("forget")
@caller_option
@person_option
def forget_cmd(person):
    """Delete everything held about them (a hash of the address and the date stay, so a merge cannot
    bring them back)."""
    email, _, _, _ = _begin(person)
    with locked():
        db = load()
        gone = len(db["people"].get(email, {}).get("notes", []))
        db["people"].pop(email, None)
        db.setdefault("forgotten", {})[forgotten_key(email)] = today().isoformat()
        save(db)
        _emit({"forgotten": True, "notes_deleted": gone, "backup": push(db, load_state())})
    return 0


@ledger_group.command("scratch")
@caller_option
@person_option
def scratch_cmd(person):
    """A private path (0700 dir) for a dry-run draft for this person."""
    email = authorize(person)
    d = coach_home() / "dry-run"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    slug = re.sub(r"[^a-z0-9]+", "-", email.split("@")[0]) or "person"
    click.echo(str(d / f"{slug}-{today().isoformat()}.md"))
    return 0


@ledger_group.command("message")
@caller_option
@click.option("--reason", required=True, help=" | ".join(STATUS_REASONS))
@click.option("--since", default="", help="YYYY-MM-DD (no_new_sessions).")
@click.option("--readable", type=int, default=0, help="How many sessions were read (nothing_to_flag).")
def message_cmd(reason, since, readable):
    """The fixed text of a status message, naming the coaching agent."""
    click.echo(render_message(reason, since, readable))
    return 0


@ledger_group.command("config")
@caller_option
@click.option("--dry-run", is_flag=True, help="Show the config as a --dry-run turn would see it.")
def config_cmd(dry_run):
    """The effective coaching settings, where they came from, whether this is a dry run, and why this turn's
    pass can hand nobody off ("" when it can) (JSON)."""
    _emit({**config(dry_run), "cannot_hand_off": sessions.cannot_hand_off()}, indent=2)
    return 0


@ledger_group.command("summary")
@caller_option
def summary_cmd():
    """Counts by note type, habit and reply — no people (owner/admins or a scheduled run)."""
    coach()
    require_privileged()
    prepare()
    db = load()
    by_type, by_habit, by_reply = {}, {}, {}
    for pe in db["people"].values():
        for n in pe["notes"]:
            by_type[n["type"]] = by_type.get(n["type"], 0) + 1
            by_reply[n["reply"]] = by_reply.get(n["reply"], 0) + 1
            for h in n["habits"]:
                by_habit[h] = by_habit.get(h, 0) + 1
    _emit({"people": len(db["people"]), "notes_by_type": by_type,
           "notes_by_habit": by_habit, "notes_by_reply": by_reply}, indent=2)
    return 0
