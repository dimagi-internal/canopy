"""`canopy coach friction` — anonymous friction records: patterns of trouble many people hit, with no
one in them.

The third kind of coaching (system-fixing) starts here and, for now, ENDS here: this records and
reports; it never opens a pull request, pushes, files an issue or posts to a board. `report` prints
text a human reads and decides about. (`tests/test_coach_friction.py` pins that this module has no
way to reach GitHub or the network itself. `record` tells canopy-web a finding was recorded, through
`coach_canopy`: its id and type, best-effort.)

IN A DRY RUN (`--dry-run`, $CANOPY_COACH_DRY_RUN or `dry_run` in the agent's config/coach.json, on
by default) `record` checks what it was given and prints what it would record: no record, no salt
file, no call to canopy-web.

WHAT A RECORD IS: a type (knowledge-gap | session-mistake | system-defect), a `pattern-id` slug that
names the pattern across people, a short paraphrase of the PATTERN (never of a person's words), a
product area, a severity, an optional concept or rubric id, and two pseudonymous keys: one for the
person and one per evidence reference. No email, no name, no session id, no quote.

HOW ANONYMOUS: the keys are HMAC-SHA256 under a random salt kept per agent in
~/.canopy/coach/<agent>/friction-salt (0600, never printed). Without that file a key cannot be tied
to a person or a session; with it, someone who already knows an email address can check that it
appears. So the records are pseudonymous, not anonymous in the strict sense, and they are readable
only by the OS user the turns run as, through this command. `forget --person` deletes every record
of one person (it recomputes their key).

WHY A KEY AT ALL: "seen by at least three different people" needs to count distinct people. The
count is all `report` prints about people.
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

import click

from orchestrator import coach_canopy as canopy
from orchestrator import coach_ledger as ledger
from orchestrator import coach_sessions as sessions
from orchestrator.file_lock import lock_exclusive

PROG = "canopy coach friction"

TYPES = ("knowledge-gap", "session-mistake", "system-defect")
SEVERITIES = ("low", "medium", "high")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,60}$")
ID_RE = re.compile(r"^[A-Z][A-Z0-9]*(-[A-Z0-9]+)*$")
REF_RE = re.compile(r"^[A-Za-z0-9_-]{6,64}:\d{1,7}$")
# a paraphrase is plain prose: no markup, no commands, no addresses, no links
PATTERN_OK = re.compile(r"^[A-Za-z0-9 .,;:'()/-]{12,200}$")
UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-")
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{24,}")
DIGITS_RE = re.compile(r"\d{6,}")


def refuse(msg: str):
    sessions.refuse(msg, PROG)


def coach() -> str:
    return sessions.coach(PROG)


def home() -> Path:
    """This agent's coaching directory (the ledger's): never shared with another agent."""
    return ledger.coach_home()


def records_path() -> Path:
    return home() / "friction.jsonl"


def today() -> date:
    return datetime.now(timezone.utc).date()


def salt() -> bytes:
    p = home() / "friction-salt"
    try:
        return bytes.fromhex(p.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        pass
    home().mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    raw = secrets.token_bytes(32)
    with os.fdopen(fd, "w") as fh:
        fh.write(raw.hex())
    return raw


def key(kind: str, value: str) -> str:
    return hmac.new(salt(), f"{kind}:{value}".encode(), hashlib.sha256).hexdigest()[:12]


@contextlib.contextmanager
def locked():
    home().mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(home() / "friction.lock", "a", encoding="utf-8") as lock, lock_exclusive(lock):
        yield


def load() -> list:
    try:
        lines = records_path().read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    out = []
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            refuse(f"{records_path()} line {n} is not JSON — not touching the file.")
    return out


def write_all(rows: list) -> None:
    p = records_path()
    tmp = p.with_name(p.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, sort_keys=True) + "\n")
    os.chmod(tmp, 0o600)
    tmp.replace(p)


def check_pattern(text: str, email: str) -> str:
    text = " ".join(text.split())
    if not PATTERN_OK.match(text):
        refuse("--pattern must be 12-200 characters of plain prose (letters, digits, spaces and . , ; : ' ( ) / -): "
               "no quotes, links, markup, commands or addresses.")
    if "@" in text or "http" in text.lower() or UUID_RE.search(text) or TOKEN_RE.search(text) or DIGITS_RE.search(text):
        refuse("--pattern looks like it carries an address, link, id or token. Say what KIND of trouble it is, "
               "in your own words, not what anyone wrote or which session it was.")
    local = email.split("@")[0].lower()
    if len(local) >= 3 and local in text.lower():
        refuse("--pattern names the person. A friction record has no one in it.")
    return text


def build(rec: dict, email: str, *, keyed: bool = True) -> dict:
    """`rec`: the `record` options. `keyed=False` leaves out the two keys, whose first use writes the
    salt file."""
    if not SLUG_RE.match(rec["pattern_id"]):
        refuse("--pattern-id is a lowercase slug (letters, digits, hyphens), reused for the same pattern — "
               "run `patterns` first and reuse an existing one if it is the same.")
    if not SLUG_RE.match(rec["area"]):
        refuse("--area is a lowercase slug naming the part of canopy or the agent (for example runner-setup).")
    for flag, val in (("--concept", rec["concept"]), ("--rubric", rec["rubric"])):
        if val and not ID_RE.match(val):
            refuse(f"{flag} is an id like C-RUNNER or H3, not text")
    for r in rec["ref"] or []:
        if not REF_RE.match(r):
            refuse(f"--ref {r!r} is not <session id>:<message index>")
    row = {
        "id": "f-" + uuid.uuid4().hex[:8], "seen_at": today().isoformat(), "type": rec["type"],
        "pattern_id": rec["pattern_id"], "pattern": check_pattern(rec["pattern"], email), "area": rec["area"],
        "severity": rec["severity"], "concept": rec["concept"] or "", "rubric": rec["rubric"] or "",
    }
    if keyed:
        row["person_key"] = key("person", email)
        row["ref_keys"] = sorted({key("ref", r) for r in (rec["ref"] or [])})
    return row


def clusters(rows: list, min_people: int, since: str = "") -> list:
    by: dict = {}
    for r in rows:
        if since and r["seen_at"] < since:
            continue
        by.setdefault((r["type"], r["pattern_id"]), []).append(r)
    out = []
    for (typ, pid), rs in by.items():
        people = {r["person_key"] for r in rs}
        if len(people) < min_people:
            continue
        rs.sort(key=lambda r: r["seen_at"])
        seen = []
        for r in reversed(rs):
            if r["pattern"] not in seen:
                seen.append(r["pattern"])
        out.append({"type": typ, "pattern_id": pid, "people": len(people), "records": len(rs),
                    "first": rs[0]["seen_at"], "last": rs[-1]["seen_at"],
                    "areas": sorted({r["area"] for r in rs}),
                    "concepts": sorted({r["concept"] for r in rs if r["concept"]}),
                    "rubrics": sorted({r["rubric"] for r in rs if r["rubric"]}),
                    "severity": max((r["severity"] for r in rs), key=SEVERITIES.index),
                    "paraphrases": seen[:3], "ids": [r["id"] for r in rs]})
    return sorted(out, key=lambda c: (-c["people"], c["pattern_id"]))


def draft_banner(agent: str) -> str:
    return (f"DRAFT FOR A HUMAN. {agent} does not file, push or open anything from this. "
            "No person is named and no session or quote is in it.")


DESTINATIONS = {
    "knowledge-gap": ("A doc or skill that explains it badly or not at all. Options: a task for the owner of "
                      "dimagi/canopy-support's skills, or a change to the agent's own concept map "
                      "(skills/coach/concepts.yaml) or explain-canopy; a human opens either."),
    "system-defect": ("A canopy or canopy-web behaviour a reasonable person would not expect. Options: an issue "
                      "draft below for a human to file on dimagi-internal/canopy-web or dimagi-internal/canopy "
                      "(after checking it is not already fixed at origin/main)."),
}


def human_only(agent: str) -> str:
    return ("Anything that touches a rail (config/gating.json), bin/, tests/, the access list or the consent "
            f"copy is a task for the owner, never a change {agent} makes.")


def render(cl: list, total: int, min_people: int, agent: str = "") -> str:
    agent = agent or coach()
    lines = [draft_banner(agent), "", f"{len(cl)} pattern(s) seen by at least {min_people} different people "
                                      f"(of {total} records)."]
    for c in cl:
        lines += ["", f"## {c['pattern_id']} ({c['type']}): {c['people']} people, {c['records']} records, "
                      f"{c['first']} to {c['last']}, severity {c['severity']}",
                  f"Area: {', '.join(c['areas'])}"
                  + (f"; concept {', '.join(c['concepts'])}" if c["concepts"] else "")
                  + (f"; rubric {', '.join(c['rubrics'])}" if c["rubrics"] else "")]
        lines.append("Pattern, in the recorders' paraphrase:")
        lines += [f"  - {p}" for p in c["paraphrases"]]
        if c["type"] == "session-mistake":
            lines += ["Proposal: none to file. This is about how people use canopy, so it feeds the rubric "
                      "review only (rubric.yaml: narrow, reword or retire an item), decided by its maintainer. "
                      "Counts only; no ticket, nothing per person."]
            continue
        lines += ["Proposal: " + DESTINATIONS[c["type"]], human_only(agent)]
        if c["type"] == "system-defect":
            lines += ["", "Issue draft:",
                      f"  Title: {c['areas'][0]}: {c['pattern_id'].replace('-', ' ')}",
                      f"  Body: Seen by {c['people']} different people between {c['first']} and {c['last']} "
                      f"({c['records']} records, ids {', '.join(c['ids'][:6])}). Pattern: {c['paraphrases'][0]} "
                      "Expected: (a human fills this in after reproducing it). No names, sessions or quotes "
                      "are attached; the records hold none."]
    if not cl:
        lines += ["", "Nothing has reached the threshold. That is the normal state early on; do not lower it."]
    return "\n".join(lines)


# ---- the commands --------------------------------------------------------------------------------

@click.group("friction")
@ledger.caller_option
def friction_group():
    """Anonymous friction records: patterns many people hit, with no one in them. Records and reports;
    never files, pushes or opens anything.

    \b
    Per agent: ~/.canopy/coach/<agent>/friction.jsonl and friction-salt (0600). A dry run
    (--dry-run, $CANOPY_COACH_DRY_RUN=1, or `dry_run` in config/coach.json, on by default) makes
    `record` print what it would record and write or send nothing."""


@friction_group.command("record")
@ledger.caller_option
@click.option("--type", "rtype", required=True, type=click.Choice(TYPES))
@click.option("--pattern-id", required=True, help="A lowercase slug naming the pattern across people.")
@click.option("--pattern", required=True, help="A 12-200 character paraphrase of the PATTERN, never of anyone's words.")
@click.option("--area", required=True, help="A lowercase slug: the part of canopy or the agent.")
@ledger.person_option
@click.option("--severity", default="low", show_default=True, type=click.Choice(SEVERITIES))
@click.option("--concept", default="", help="A concept id (C-RUNNER).")
@click.option("--rubric", default="", help="A rubric id (H3).")
@click.option("--ref", multiple=True, metavar="SESSION:INDEX", help="Evidence reference (only its key is kept). Repeatable.")
@click.option("--dry-run", is_flag=True, help="Print what would be recorded; write and send nothing.")
def record_cmd(rtype, pattern_id, pattern, area, person, severity, concept, rubric, ref, dry_run):
    """Record one person's brush with a pattern (pseudonymous keys only)."""
    coach()
    email = ledger.authorize(person)
    rec = {"type": rtype, "pattern_id": pattern_id, "pattern": pattern, "area": area, "severity": severity,
           "concept": concept, "rubric": rubric, "ref": list(ref)}
    if ledger.config(dry_run)["dry_run"]:
        click.echo(json.dumps({"dry_run": True, "would_record": build(rec, email, keyed=False)}, indent=2))
        return 0
    row = build(rec, email)
    with locked():
        rows = load()
        rows.append(row)
        write_all(rows)
    click.echo(json.dumps({"id": row["id"], "pattern_id": row["pattern_id"], "seen_at": row["seen_at"]}))
    ledger.tell_canopy(canopy.finding_routed, row["id"], row["type"])
    return 0


@friction_group.command("patterns")
@ledger.caller_option
def patterns_cmd():
    """The pattern ids already in use, with their type and distinct-people count (JSON)."""
    coach()
    out: dict = {}
    for row in load():
        d = out.setdefault(row["pattern_id"], {"type": row["type"], "people": set()})
        d["people"].add(row["person_key"])
    click.echo(json.dumps({p: {"type": d["type"], "people": len(d["people"])} for p, d in sorted(out.items())},
                          indent=2))
    return 0


@friction_group.command("report")
@ledger.caller_option
@click.option("--min-people", type=int, default=3, show_default=True, help="Never below 3.")
@click.option("--since", default="", help="YYYY-MM-DD.")
def report_cmd(min_people, since):
    """Drafts for a human, of patterns seen by at least N different people (owner/admins or a scheduled run)."""
    agent = coach()
    ledger.require_privileged()
    if min_people < 3:
        refuse("--min-people cannot go below 3: nothing is proposed from fewer than three different people.")
    if since and not re.match(r"^\d{4}-\d{2}-\d{2}$", since):
        refuse("--since must be YYYY-MM-DD")
    rows = load()
    click.echo(render(clusters(rows, min_people, since), len(rows), min_people, agent))
    return 0


@friction_group.command("forget")
@ledger.caller_option
@ledger.person_option
def forget_cmd(person):
    """Delete every record of that person."""
    coach()
    email = ledger.authorize(person)
    with locked():
        rows = load()
        k = key("person", email)
        keep = [x for x in rows if x["person_key"] != k]
        write_all(keep)
    click.echo(json.dumps({"forgotten": True, "records_deleted": len(rows) - len(keep)}))
    return 0
