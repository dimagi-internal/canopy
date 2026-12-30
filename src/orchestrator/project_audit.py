"""`canopy agent project-audit` — does the board's project model match the agent's work?

agent-core/task-tracker.md § "Projects — one name, two halves" says a project is a Drive
folder `<agent root>/Projects/<name>/` plus a canopy-web project of the SAME name, with its
tasks filed in, and every turn that advances a task recorded with `canopy agent turn`. That
was prose the agent had to remember, and it decayed: ACE's board once had one
registered project with no folder linked, five `Projects/` folders with no project, and a
six-PR, multi-deliverable piece of work living as a loose task with no turn records. Nothing
checked it. This is the check — read-only, and it never fails (an audit that can crash the
close-out is an audit that gets skipped).

Eight checks, all pure functions over (tasks, projects, turns, Drive folders, GitHub states, mail)
so each is unit testable without a network:

  a. LOOSE  — an open task with no project that looks like project work. A task "looks like
              a project" when ANY of: >= 2 links (it has produced artifacts), >= 1 turn record
              (it has spanned turns), >= 2 appended note entries (it has a multi-turn log).
  b. NOFOLDER — an active project with no Drive folder linked.
  c. DORMANT — `Projects/<name>/` folders with no project pointing at them. INFORMATIONAL
              ONLY, never a finding: the board holds ACTIVE work and Drive is the durable
              archive, so a folder is EXPECTED to outlive its board entry (the owner's
              decision). Reported as a count; the folders are also used to suggest
              re-registering a returning project against its existing folder (same name).
  d. DRIFT  — an ACTIVE project whose linked folder's name differs from the project name, or
              whose linked folder is not under `Projects/` at all.
  e. UNRECORDED — an open task updated in the last N days with no turn record naming it in
              that same window.
  f. SHIPPED — the opposite direction from (a)-(e): an open task the board still shows as
              live whose GitHub work is finished — every issue/PR it references (full URLs
              in its links, source_url or title) is CLOSED or MERGED. Free-text notes are NOT
              read: they cite merged PRs as history, so they would flag live work. A
              dispatched task is created by one session and shipped by another, and nothing
              closes the card; hal's board once had eight such cards, the oldest
              two weeks stale, all still saying "Work this dispatch".
              A card UPDATED AFTER its last ref closed is not flagged: someone touched it
              with the merged state in front of them and kept it open, because its refs
              were prerequisites and its next step is off GitHub (waiting on a person,
              parked, step 3 of 5). All 9 of hal's (f) hits once were that, and
              every turn re-spent the same judgment to leave them open. A ref whose close
              time is unknown keeps the old rule — over-report, never hide.
  g. ANSWERED — an open task naming a mail thread (its links, source_url, next action or
              notes) where someone else wrote AFTER the card was last reported on. A turn
              that answers the mail can leave the card alone, and the card then goes on
              asking for an answer its owner has already given on that very thread. Any
              report on the card (a note, a new next action, closing it) clears it.
  h. OLD    — an open task filed and last reported on over 30 days ago, with no newer mail on
              its thread. Nobody is waiting for it any more: close it, and write to nobody
              about it. An old card left `in_progress` reads as a promise still owed, and an
              agent tidying its board once acted on one, two months late. `backlog` is parked
              on purpose and is left out.

Tasks taken off the agent's queue — a `[MANUAL — …]` or `Parked:` next action, or snoozed
until a time still ahead — are skipped by (a), (e), (f) and (h) (task-tracker.md vocabulary).
(g) skips only `[MANUAL`: new mail is exactly what a parked card is waiting to hear.

A turn that answers ONE conversation (`ONE_THREAD_ORIGINS`) is shown what that conversation left
(`only_this_conversation`); older leftovers are one count, and the whole list is for the other turns.
Listed in every close, they were waved through each time as "not from this turn".
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from orchestrator.agent_email import QUIET_THREAD_DAYS

OPEN_STATUSES = ("suggested", "backlog", "todo", "in_progress")
MANUAL_MARKER = "[MANUAL"
PARKED_RE = re.compile(r"\s*\[?PARKED\b", re.IGNORECASE)
DEFAULT_RECENT_DAYS = 2
DRIVE_LIST_MAX = 1000
OLD_DAYS = QUIET_THREAD_DAYS

_FOLDER_ID_RE = re.compile(r"(?:/folders/|[?&]id=)([A-Za-z0-9_-]{10,})")
_GITHUB_REF_RE = re.compile(r"https://github\.com/([\w.-]+)/([\w.-]+)/(?:issues|pull)/(\d+)")
GITHUB_REFS_MAX = 100  # one GraphQL call; a board with more open refs than this is checked partially
DONE_GITHUB_STATES = ("CLOSED", "MERGED")
# A mail thread, by a Gmail link or by an id the text calls a thread. A bare id is not enough:
# sessions are UUIDs too, and commits and single messages are also hex.
_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_MAIL_REF_RE = re.compile(
    rf"mail\.google\.com/mail/\S*?[#/]([0-9a-f]{{16}})\b"
    rf"|\bthread(?:[ _-]?id)?[\s:=`'\"(]{{1,4}}({_UUID}|[0-9a-f]{{16}})\b", re.IGNORECASE)
MAIL_READ_BUDGET_S = 45  # one read per thread: stop there, and say how many were not read
_NOT_FETCHED = object()  # audit(github_states=...) default — distinct from None ("unreachable")


def folder_id_from(project: dict) -> str:
    """A project's linked Drive folder id — the explicit id, else parsed from the url."""
    fid = str(project.get("drive_folder_id") or "").strip()
    if fid:
        return fid
    m = _FOLDER_ID_RE.search(str(project.get("drive_folder_url") or ""))
    return m.group(1) if m else ""


def folder_url(folder_id: str) -> str:
    return f"https://drive.google.com/drive/folders/{folder_id}"


def _status(task: dict) -> str:
    return str(task.get("status") or "").strip().lower().replace(" ", "_").replace("-", "_")


def _is_open(task: dict) -> bool:
    return _status(task) in OPEN_STATUSES


def _is_manual(task: dict) -> bool:
    return str(task.get("next_action") or "").lstrip().startswith(MANUAL_MARKER)


def _is_off_queue(task: dict, now: datetime | None = None) -> bool:
    """Taken off the agent's queue on purpose: `[MANUAL`, a parked next action (`Parked:` /
    `[PARKED`), or snoozed until a time still ahead. Flagging these every turn trained agents
    to ignore the audit line: the same 15-loose/1-shipped line, three parked
    Supply tasks among them, reported turn after turn and never acted on."""
    if _is_manual(task):
        return True
    if PARKED_RE.match(str(task.get("next_action") or "")):
        return True
    until = _parse_ts(task.get("snoozed_until"))
    return bool(until and until > (now or datetime.now(timezone.utc)))


def _parse_ts(value) -> datetime | None:
    if not value:
        return None
    try:
        ts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def note_entries(notes) -> int:
    """Appended note entries — `agent set --append-notes` joins entries with a blank line."""
    text = str(notes or "").strip()
    return len([b for b in re.split(r"\n\s*\n", text) if b.strip()]) if text else 0


def turns_by_task(turns: list[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for turn in turns or []:
        for ext in turn.get("task_ext_ids") or []:
            out.setdefault(str(ext), []).append(turn)
    return out


def _suggest_name(task: dict) -> str:
    """A project name from a task title: the part before an em-dash / colon, trimmed."""
    title = str(task.get("title") or "").strip()
    head = re.split(r"\s+[—–-]\s+|:\s", title, maxsplit=1)[0].strip()
    return (head or title)[:200]


def _matching_folder(task: dict, folders: list[dict]) -> dict | None:
    """A Projects/ folder this task plausibly belongs to: one of its links points INTO the
    folder (by id), or the folder's name appears in the task title."""
    urls = " ".join(str(l.get("url") or "") for l in task.get("links") or [])
    title = str(task.get("title") or "").casefold()
    for f in folders:
        if f.get("id") and f["id"] in urls:
            return f
    for f in folders:
        name = str(f.get("name") or "").strip().casefold()
        if name and len(name) >= 3 and name in title:
            return f
    return None


def check_loose_tasks(tasks, turns, folders=None, projects=None) -> list[dict]:
    """(a) open, unfiled tasks that look like project work."""
    by_task = turns_by_task(turns)
    out = []
    for t in tasks or []:
        if not _is_open(t) or _is_off_queue(t) or t.get("project_ext_id"):
            continue
        ext = str(t.get("ext_id") or t.get("id"))
        signals = []
        n_links = len(t.get("links") or [])
        n_turns = len(by_task.get(ext, []))
        n_notes = note_entries(t.get("notes"))
        if n_links >= 2:
            signals.append(f"{n_links} links")
        if n_turns >= 1:
            signals.append(f"{n_turns} turn record{'s' if n_turns != 1 else ''}")
        if n_notes >= 2:
            signals.append(f"{n_notes} note entries")
        if not signals:
            continue
        match = _matching_folder(t, folders or [])
        project = _project_for_folder(match, projects) if match else None
        out.append({"ext_id": ext, "title": t.get("title") or "", "signals": signals,
                    "matching_folder": (match or {}).get("name") or "",
                    "matching_folder_url": folder_url(match["id"]) if match else "",
                    "existing_project": (project or {}).get("ext_id") or "",
                    "suggested_project": ((project or {}).get("name")
                                          or (match or {}).get("name") or _suggest_name(t))})
    return out


def _project_for_folder(folder: dict, projects) -> dict | None:
    """The ACTIVE project already standing for `folder` (linked by id, or same name)."""
    for p in projects or []:
        if (p.get("status") or "active") != "active":
            continue
        if folder_id_from(p) == folder.get("id") or (
                str(p.get("name") or "").strip().casefold()
                == str(folder.get("name") or "").strip().casefold()):
            return p
    return None


def check_projects_without_folder(projects, folders=None) -> list[dict]:
    """(b) active projects with no Drive folder linked."""
    by_name = {str(f.get("name") or "").strip().casefold(): f for f in folders or []}
    out = []
    for p in projects or []:
        if (p.get("status") or "active") != "active" or folder_id_from(p):
            continue
        match = by_name.get(str(p.get("name") or "").strip().casefold())
        out.append({"ext_id": p.get("ext_id") or "", "name": p.get("name") or "",
                    "existing_folder_url": folder_url(match["id"]) if match else ""})
    return out


def dormant_folders(projects, folders) -> list[dict]:
    """(c, informational) Projects/<name>/ folders no project points at by id or name.

    Not a defect — a folder is the archive and outlives its board entry."""
    linked = {folder_id_from(p) for p in projects or []} - {""}
    names = {str(p.get("name") or "").strip().casefold() for p in projects or []}
    return [{"id": f.get("id") or "", "name": f.get("name") or "",
             "url": folder_url(f.get("id") or "")}
            for f in folders or []
            if f.get("id") not in linked
            and str(f.get("name") or "").strip().casefold() not in names]


def check_name_drift(projects, folders) -> list[dict]:
    """(d) a linked folder whose name differs from the project's, or that is not under
    Projects/ at all (so `gdoc publish --project "<name>"` would file somewhere else)."""
    by_id = {f.get("id"): f for f in folders or []}
    out = []
    for p in projects or []:
        fid = folder_id_from(p)
        if not fid or (p.get("status") or "active") != "active":
            continue  # a closed project's folder is the archive; nothing will file into it
        f = by_id.get(fid)
        if f is None:
            out.append({"ext_id": p.get("ext_id") or "", "name": p.get("name") or "",
                        "folder_name": "", "reason": "linked folder is not under Projects/"})
        elif str(f.get("name") or "") != str(p.get("name") or ""):
            out.append({"ext_id": p.get("ext_id") or "", "name": p.get("name") or "",
                        "folder_name": f.get("name") or "",
                        "reason": "folder name differs from project name"})
    return out


def check_unrecorded_tasks(tasks, turns, *, now: datetime, days: int = DEFAULT_RECENT_DAYS):
    """(e) open tasks touched in the last `days` days with no turn record naming them in
    that window."""
    since = now - timedelta(days=days)
    recent_turn_tasks = set()
    for turn in turns or []:
        ts = _parse_ts(turn.get("created_at") or turn.get("reported_at"))
        if ts and ts >= since:
            recent_turn_tasks.update(str(e) for e in turn.get("task_ext_ids") or [])
    out = []
    for t in tasks or []:
        if not _is_open(t) or _is_off_queue(t):
            continue
        updated = _parse_ts(t.get("updated_at"))
        ext = str(t.get("ext_id") or t.get("id"))
        if updated and updated >= since and ext not in recent_turn_tasks:
            out.append({"ext_id": ext, "title": t.get("title") or "",
                        "updated_at": t.get("updated_at") or ""})
    return out


def github_refs(task: dict) -> list[str]:
    """`owner/repo#N` for each GitHub issue/PR URL in the task's links, source_url or title."""
    texts = [str((link or {}).get("url") or "") for link in task.get("links") or []]
    texts += [str(task.get("source_url") or ""), str(task.get("title") or "")]
    refs: list[str] = []
    for text in texts:
        for owner, repo, num in _GITHUB_REF_RE.findall(text):
            ref = f"{owner}/{repo}#{num}"
            if ref not in refs:
                refs.append(ref)
    return refs


def open_task_github_refs(tasks) -> list[str]:
    """Every ref check (f) needs a state for, de-duplicated, capped at GITHUB_REFS_MAX."""
    refs: list[str] = []
    for t in tasks or []:
        if _is_open(t) and not _is_off_queue(t):
            refs.extend(r for r in github_refs(t) if r not in refs)
    return refs[:GITHUB_REFS_MAX]


def fetch_github_states(refs, runner=None) -> "tuple[dict | None, str]":
    """{ref: {"state": OPEN|CLOSED|MERGED, "closed_at": iso|None}} for `refs`, in ONE
    `gh api graphql` call. (A merged PR's `closedAt` is its merge time.)

    A ref the caller cannot see (no access, deleted) is simply absent, which (f) reads as
    "not known to be done". Returns (None, why) on any failure: the audit must never fail
    on GitHub, exactly as it never fails on Drive."""
    import json
    import subprocess

    if not refs:
        return {}, ""
    runner = runner or subprocess.run
    fields = []
    for i, ref in enumerate(refs):
        owner_repo, num = ref.split("#")
        owner, repo = owner_repo.split("/")
        fields.append(f'r{i}: repository(owner: "{owner}", name: "{repo}") '
                      f'{{ issueOrPullRequest(number: {num}) '
                      f'{{ ... on Issue {{ state closedAt }} '
                      f'... on PullRequest {{ state closedAt }} }} }}')
    query = "query { " + " ".join(fields) + " }"
    try:
        r = runner(["gh", "api", "graphql", "-f", f"query={query}"],
                   capture_output=True, text=True, timeout=60)
        # gh exits non-zero when ANY alias errors (e.g. one private repo), but still prints
        # the partial data — so parse stdout before deciding the call failed.
        data = (json.loads(r.stdout or "{}") or {}).get("data")
    except Exception as e:  # noqa: BLE001 — gh missing, timeout, bad JSON → skip, never fail
        return None, f"GitHub unreachable: {str(e)[:160]}"
    if not data:
        return None, f"GitHub unreachable: {(r.stderr or r.stdout or '').strip()[:160]}"
    states = {}
    for i, ref in enumerate(refs):
        item = ((data.get(f"r{i}") or {}).get("issueOrPullRequest") or {})
        if item.get("state"):
            states[ref] = {"state": item["state"], "closed_at": item.get("closedAt")}
    return states, ""


def _ref_state(value) -> str | None:
    """A github_states value's state — a bare string (callers/tests) or fetch's dict."""
    return value.get("state") if isinstance(value, dict) else value


def _last_closed(refs, github_states) -> datetime | None:
    """The latest close time across `refs`, or None if ANY of them is unknown."""
    times = [_parse_ts(v.get("closed_at")) if isinstance(v, dict) else None
             for v in (github_states.get(r) for r in refs)]
    return None if not times or None in times else max(times)


def _last_report(task: dict) -> datetime | None:
    """When someone last said where the card stands: canopy-web's `reported_at`.

    Not `updated_at`, which a rank move, a label or a snooze bumps: with it, any such touch
    after the PRs merged exempted a finished card from (f) for good. A server that does not
    send `reported_at` yet (the key is absent) falls back to `updated_at`; a card nobody has
    reported on since it was filed (`null`) has no report to exempt it."""
    if "reported_at" in task:
        return _parse_ts(task.get("reported_at"))
    return _parse_ts(task.get("updated_at"))


def check_shipped_tasks(tasks, github_states) -> list[dict]:
    """(f) open tasks whose every referenced GitHub issue/PR is CLOSED or MERGED, and
    that nobody has touched since the last of them closed."""
    out = []
    for t in tasks or []:
        if not _is_open(t) or _is_off_queue(t):
            continue
        refs = github_refs(t)
        if not refs or not all(_ref_state(github_states.get(r)) in DONE_GITHUB_STATES
                               for r in refs):
            continue
        last_closed, updated = _last_closed(refs, github_states), _last_report(t)
        if last_closed and updated and updated > last_closed:
            continue  # card was reported on after its work closed and deliberately kept open
        out.append({"ext_id": str(t.get("ext_id") or t.get("id")),
                    "title": t.get("title") or "",
                    "refs": [f"{r} {_ref_state(github_states[r])}" for r in refs]})
    return out


def mail_thread_refs(task: dict) -> list[str]:
    """The mail thread ids the task names, in its links, source_url, next action and notes."""
    texts = [str((link or {}).get("url") or "") for link in task.get("links") or []]
    texts += [str(task.get(k) or "") for k in ("source_url", "next_action", "notes")]
    refs: list[str] = []
    for text in texts:
        for gmail, named in _MAIL_REF_RE.findall(text):
            ref = (gmail or named).lower()
            if ref not in refs:
                refs.append(ref)
    return refs


def open_task_mail_refs(tasks) -> list[str]:
    """Every thread check (g) needs read, once each, those of cards waiting on a person first."""
    live = [t for t in tasks or [] if _is_open(t) and not _is_manual(t)]
    refs: list[str] = []
    for t in sorted(live, key=lambda t: not t.get("waiting_on_email")):
        refs.extend(r for r in mail_thread_refs(t) if r not in refs)
    return refs


def own_checkout(slug: str, cwd: Path | None = None) -> str | None:
    """The directory we stand in, when it is this agent's own repo. A runner gives each turn
    a checkout under no name `find_agent_repo` knows, so by slug alone it is not found."""
    from orchestrator.agent_web import resolve_identity
    here = Path(cwd or Path.cwd())
    try:
        return str(here) if resolve_identity(here)["slug"] == slug else None
    except Exception:  # noqa: BLE001 — not an agent repo
        return None


def fetch_mail_activity(refs, repo, slug, clock=time.monotonic) -> "tuple[dict | None, str]":
    """{thread id: {"at": iso, "from": address} of the last message a person other than the
    agent wrote, or None when there is none}, read from whichever mailbox holds the thread.

    A thread that cannot be read is absent and counted in the note. (None, why) when none
    could be: like Drive and GitHub, mail must never fail the audit."""
    from email.utils import parsedate_to_datetime

    from orchestrator import agent_email as ae

    if not refs:
        return {}, ""
    out: dict = {}
    why = ""
    gmail_ident = None
    deadline = clock() + MAIL_READ_BUDGET_S
    for ref in refs:
        if clock() > deadline:
            why = why or f"stopped after {MAIL_READ_BUDGET_S}s"
            break
        try:
            if "-" in ref:
                ident = ae._identity_from_opts(repo, slug, None, None, gog=False)
                own = [ident.email] + sorted(ident.addresses - {ident.email.lower()})
                route = ae._ses_thread_route(ref, own)
                if route is None:
                    raise ae.AgentEmailError(ae._no_thread_route_message(ref, own))
                heard = [(_parse_ts(m.get("created_at")), m.get("from_addr") or "")
                         for m in ae.ses_read_thread(route, ref).get("messages") or []
                         if m.get("direction") != "out"
                         and not ae._is_self(m.get("from_addr") or "", ident)]
            else:
                ident = gmail_ident = gmail_ident or ae._identity_from_opts(repo, slug, None, None)
                heard = [(_parse_ts(parsedate_to_datetime(m["date"]).isoformat()), m["from"])
                         for m in ae.read_thread(ident, ref)["messages"]
                         if m.get("date") and not m.get("is_automated")
                         and not ae._is_self(m["from"], ident)]
        except Exception as e:  # noqa: BLE001 — another mailbox's thread, no login, no gog
            why = why or str(e)[:160]
            continue
        heard = [h for h in heard if h[0]]
        last = max(heard, key=lambda h: h[0]) if heard else None
        out[ref] = {"at": last[0].isoformat(), "from": last[1]} if last else None
    if not out:
        return None, f"mail unreadable: {why}"
    missed = len(refs) - len(out)
    return out, f"{missed} of {len(refs)} threads not read: {why}" if missed else ""


def check_answered_tasks(tasks, mail_activity) -> list[dict]:
    """(g) open tasks naming a thread where someone wrote after the task was last reported on."""
    out = []
    for t in tasks or []:
        if not _is_open(t) or _is_manual(t):
            continue
        reported = _last_report(t) or _parse_ts(t.get("created_at"))
        news = [(_parse_ts(mail_activity[r]["at"]), r) for r in mail_thread_refs(t)
                if mail_activity.get(r)]
        news = [n for n in news if n[0] and reported and n[0] > reported]
        if not news:
            continue
        at, ref = max(news)
        out.append({"ext_id": str(t.get("ext_id") or t.get("id")), "title": t.get("title") or "",
                    "thread": ref, "from": mail_activity[ref]["from"], "at": at.isoformat()})
    return out


def check_old_tasks(tasks, mail_activity=None, *, now: datetime) -> list[dict]:
    """(h) open tasks nobody has touched, or written about, for over OLD_DAYS days."""
    since = now - timedelta(days=OLD_DAYS)
    out = []
    for t in tasks or []:
        filed = _parse_ts(t.get("created_at"))
        if not filed or not _is_open(t) or _status(t) == "backlog" or _is_off_queue(t, now):
            continue
        heard = [_parse_ts(a["at"]) for r in mail_thread_refs(t)
                 if (a := (mail_activity or {}).get(r))]
        last = max(x for x in (filed, _last_report(t), *heard) if x)
        if last < since:
            out.append({"ext_id": str(t.get("ext_id") or t.get("id")),
                        "title": t.get("title") or "", "last": last.isoformat()})
    return out


def list_project_folders(repo, slug, runner=None) -> "tuple[list[dict] | None, str]":
    """The FOLDERS under `<agent root>/Projects/`, read-only.

    The agent root is resolved exactly as `canopy gdoc publish --project` resolves it
    (`_gdoc_identity_from_opts`: $GDRIVE_ROOT_FOLDER, else the repo's agent.json). Unlike
    publish this never creates anything — a missing `Projects/` folder is reported, not made.
    Returns (None, why) on ANY failure: the audit must never fail on Drive."""
    import subprocess

    from orchestrator.agent_gdoc import (FOLDER_MIME, _gdoc_identity_from_opts, _run_gog,
                                         build_list_command, parse_list_result)
    runner = runner or subprocess.run
    try:
        ident = _gdoc_identity_from_opts(repo, slug, None, None)
    except Exception as e:  # noqa: BLE001 — any resolution failure → skip, never fail
        return None, f"agent identity unresolved: {str(e)[:160]}"
    if not ident.root_folder:
        return None, "no Drive root ($GDRIVE_ROOT_FOLDER unset — source the agent's .env)"
    def child_folders(parent):
        # `gog drive ls` returns 20 children by default — far fewer than a busy Projects/.
        r = _run_gog(build_list_command(ident, parent) + ["--max", str(DRIVE_LIST_MAX)], runner)
        if r.returncode != 0:
            raise RuntimeError(f"gog drive ls failed: {(r.stderr or r.stdout or '').strip()[:160]}")
        return [{"id": str(f.get("id") or ""), "name": str(f.get("name") or "")}
                for f in parse_list_result(r.stdout) if f.get("mimeType") == FOLDER_MIME]

    try:
        projects_id = next((f["id"] for f in child_folders(ident.root_folder)
                            if f["name"] == "Projects"), "")
        if not projects_id:
            return [], "no Projects/ folder under the agent root"
        return child_folders(projects_id), ""
    except Exception as e:  # noqa: BLE001
        return None, f"Drive unreachable: {str(e)[:160]}"


def audit(*, slug: str, tasks, projects, turns, folders, drive_note: str = "",
          now: datetime | None = None, recent_days: int = DEFAULT_RECENT_DAYS,
          github_states: "dict | None" = _NOT_FETCHED, github_note: str = "",
          mail_activity: "dict | None" = _NOT_FETCHED, mail_note: str = "") -> dict:
    """Run all eight checks. `folders=None` means Drive was not readable: (c) and (d) are
    skipped and `drive_note` says why; (a)/(b) then run without folder matching.
    `github_states=None` means GitHub was not readable: (f) is skipped and `github_note`
    says why. Pass `{}` when no open task references GitHub. `mail_activity` and `mail_note`
    work the same way for (g)."""
    now = now or datetime.now(timezone.utc)
    drive_ok = folders is not None
    if github_states is _NOT_FETCHED:  # caller did not ask for (f): nothing to report
        github_states = {}
    github_ok = github_states is not None
    if mail_activity is _NOT_FETCHED:
        mail_activity = {}
    mail_ok = mail_activity is not None
    result = {
        "slug": slug,
        "open_tasks": sum(1 for t in tasks or [] if _is_open(t)),
        "projects": len(projects or []),
        "drive": {"ok": drive_ok, "folders": len(folders or []), "note": drive_note},
        "recent_days": recent_days,
        "loose_tasks": check_loose_tasks(tasks, turns, folders or [], projects),
        "projects_without_folder": check_projects_without_folder(projects, folders or []),
        "dormant_folders": dormant_folders(projects, folders) if drive_ok else None,
        "name_drift": check_name_drift(projects, folders) if drive_ok else None,
        "unrecorded_tasks": check_unrecorded_tasks(tasks, turns, now=now, days=recent_days),
        "github": {"ok": github_ok, "note": github_note},
        "shipped_tasks": check_shipped_tasks(tasks, github_states) if github_ok else None,
        "mail": {"ok": mail_ok, "note": mail_note},
        "answered_tasks": check_answered_tasks(tasks, mail_activity) if mail_ok else None,
        "old_tasks": check_old_tasks(tasks, mail_activity, now=now),
    }
    result["closeout"] = closeout_line(result)
    return result


#: Turns a person's message started: a chat (here or on ace-web), a mail, a Slack thread, a message on a host site.
ONE_THREAD_ORIGINS = ("canopy_web_chat", "ace_web", "email", "slack", "site_message")


def conversation_start(slug: str, turn_id: str, read) -> datetime | None:
    """When the conversation turn `turn_id` answers began, when the turn is `slug`'s own; else None, also when it
    cannot be read: then the audit shows the whole board, as outside a turn. A chat runs one turn per message, so
    the turn's own start would call what the message before it left somebody else's."""
    from orchestrator.session_ownership import conversation_ids

    if not turn_id:
        return None
    try:
        turn = read("GET", f"/api/harness/turns/{turn_id}") or {}
        if turn.get("agent_slug") != slug or turn.get("origin") not in ONE_THREAD_ORIGINS:
            return None
        starts = [_parse_ts(turn.get("created_at"))]
        for sid in conversation_ids(turn_id, turn, read):
            starts.append(_parse_ts(read("GET", f"/api/canopy-sessions/{sid}/info")["session"]["created_at"]))
        return min(starts)
    except Exception:  # noqa: BLE001 — the audit never fails
        return None


def only_this_conversation(result: dict, *, since: datetime, tasks, projects, github_states) -> dict:
    """`result` with the findings the conversation that began at `since` left, and how many older ones there are.

    Its own: a card or project written since then, and a card whose last issue or PR closed since
    then, written or not. (g) stays whole: the mail it answers came in before it began."""
    def ref(row):
        return str(row.get("ext_id") or row.get("id"))

    def fresh(rows):
        return {ref(r) for r in rows or []
                if any((at := _parse_ts(r.get(k))) and at >= since for k in ("created_at", "updated_at"))}

    cards, own_projects = fresh(tasks), fresh(projects)
    shipped = {ref(t) for t in tasks or []
               if (closed := _last_closed(github_refs(t), github_states or {})) and closed >= since}
    keep = {"loose_tasks": cards, "unrecorded_tasks": cards, "shipped_tasks": cards | shipped,
            "projects_without_folder": own_projects, "name_drift": own_projects, "old_tasks": set()}
    older = 0
    for key, own in keep.items():
        if found := result.get(key):
            result[key] = [it for it in found if it["ext_id"] in own]
            older += len(found) - len(result[key])
    result["this_conversation"] = {"since": since.isoformat(), "older": older}
    result["closeout"] = closeout_line(result)
    return result


_LABELS = (
    ("loose_tasks", "loose task", "loose tasks"),
    ("projects_without_folder", "project without folder", "projects without folder"),
    ("name_drift", "name drift", "name drifts"),
    ("unrecorded_tasks", "unrecorded task", "unrecorded tasks"),
    ("shipped_tasks", "shipped task still open", "shipped tasks still open"),
    ("answered_tasks", "card with newer mail", "cards with newer mail"),
    ("old_tasks", "card over 30 days old to close", "cards over 30 days old to close"),
)


def closeout_line(result: dict) -> str:
    """The REQUIRED turn close-out line (turn.md Step 4): `projects: clean` or a count list."""
    line, turn = _counts_line(result), result.get("this_conversation")
    return f"{line}; {turn['older']} older on the board" if turn and turn["older"] else line


def _counts_line(result: dict) -> str:
    parts = []
    for key, one, many in _LABELS:
        items = result.get(key)
        if items:
            parts.append(f"{len(items)} {one if len(items) == 1 else many}")
    unchecked = []
    if not result.get("drive", {}).get("ok"):
        unchecked.append("Drive unchecked")
    if not result.get("github", {"ok": True}).get("ok"):
        unchecked.append("GitHub unchecked")
    if not result.get("mail", {"ok": True}).get("ok"):
        unchecked.append("mail unchecked")
    if not parts and not unchecked:
        return "projects: clean"
    if not parts:
        return f"projects: clean ({', '.join(unchecked)})"
    return "projects: " + ", ".join(parts + unchecked)


def render(result: dict) -> str:
    """Short human summary, one suggested command per finding, close-out line last."""
    s = result["slug"]
    drive = result["drive"]
    lines = [f"project-audit {s} — {result['open_tasks']} open tasks, "
             f"{result['projects']} projects, "
             + (f"Drive: {drive['folders']} folders under Projects/"
                if drive["ok"] else f"Drive: unchecked ({drive['note']})")]

    def section(title, items, fmt):
        if items is None:
            lines.append(f"\n{title}: skipped (Drive unchecked)")
            return
        if not items:
            return
        lines.append(f"\n{title} ({len(items)}):")
        for it in items:
            lines.extend("  " + ln for ln in fmt(it))

    section("(a) Open tasks with no project that look like project work "
            "(file each, or say why it is a one-off; pick a real project name)",
            result["loose_tasks"],
            lambda it: [f"{it['ext_id']} {it['title'][:80]}  [{', '.join(it['signals'])}]",
                        (f"  → canopy agent set --slug {s} --task-id {it['ext_id']} "
                         f"--project {it['existing_project']}"
                         if it["existing_project"] else
                         f"  → re-register against its existing folder: canopy agent project-add "
                         f"--slug {s} --name \"{it['matching_folder']}\" --outcome \"…\" "
                         f"--drive-folder-url {it['matching_folder_url']}; then canopy agent set "
                         f"--slug {s} --task-id {it['ext_id']} --project \"{it['matching_folder']}\""
                         if it["matching_folder"] else
                         f"  → canopy agent project-add --slug {s} --name "
                         f"\"{it['suggested_project']}\" --outcome \"…\" --drive-folder-url <url>; "
                         f"then canopy agent set --slug {s} --task-id {it['ext_id']} "
                         f"--project \"{it['suggested_project']}\"")])
    section("(b) Active projects with no Drive folder linked",
            result["projects_without_folder"],
            lambda it: [f"{it['ext_id']} {it['name']}",
                        f"  → canopy agent project-set --slug {s} --project {it['ext_id']} "
                        f"--drive-folder-url "
                        + (it["existing_folder_url"] + "   (Projects/ folder of that name exists)"
                           if it["existing_folder_url"] else
                           "<url>   (create it: canopy gdoc publish --project \""
                           + it["name"] + "\" …)")])
    if result["dormant_folders"] is not None:
        lines.append(f"\n(c) Dormant Projects/ folders — no active board entry; expected, "
                     f"not a finding: {len(result['dormant_folders'])}")
    section("(d) Project name differs from its folder",
            result["name_drift"],
            lambda it: [f"{it['ext_id']} {it['name']!r} vs folder {it['folder_name']!r} "
                        f"— {it['reason']}",
                        f"  → rename one so they match (canopy agent project-set --slug {s} "
                        f"--project {it['ext_id']} --name \"<folder name>\")"
                        if it["folder_name"] else
                        "  → point it at its Projects/<name> folder, or move the folder there"])
    section(f"(e) Open tasks touched in the last {result['recent_days']}d with no turn record",
            result["unrecorded_tasks"],
            lambda it: [f"{it['ext_id']} {it['title'][:80]}  (updated {it['updated_at'][:16]})",
                        f"  → canopy agent turn --slug {s} --task {it['ext_id']} "
                        f"--session-id <id> --title \"…\""])
    if result.get("shipped_tasks") is None and not result.get("github", {"ok": True}).get("ok"):
        lines.append(f"\n(f) Open tasks whose GitHub work is finished: skipped "
                     f"({result['github']['note']})")
    else:
        section("(f) Open tasks whose GitHub work is finished — every referenced issue/PR is "
                "closed (confirm nothing is left, then close the card)",
                result.get("shipped_tasks") or [],
                lambda it: [f"{it['ext_id']} {it['title'][:80]}  [{', '.join(it['refs'])}]",
                            f"  → canopy agent set --slug {s} --task-id {it['ext_id']} "
                            f"--status done --review \"…\""])
    mail_note = (result.get("mail") or {}).get("note")
    if result.get("answered_tasks") is None and mail_note:
        lines.append(f"\n(g) Open tasks with newer mail on their thread: skipped ({mail_note})")
    else:
        section("(g) Open tasks whose mail thread has a message newer than the card — it may hold "
                "the answer the card waits for (read it, then update or close the card)",
                result.get("answered_tasks") or [],
                lambda it: [f"{it['ext_id']} {it['title'][:80]}  [{it['from']} wrote {it['at'][:16]}, "
                            f"thread {it['thread']}]",
                            f"  → canopy agent set --slug {s} --task-id {it['ext_id']} "
                            f"--append-notes \"…\"   (or --status done|declined --review \"…\")"])
        if mail_note:
            lines.append(f"\n(g) {mail_note}")
    section(f"(h) Open tasks untouched for over {OLD_DAYS} days — close each and write to nobody "
            "about it, unless a person asked for it since",
            result.get("old_tasks") or [],
            lambda it: [f"{it['ext_id']} {it['title'][:80]}  (last touched {it['last'][:10]})",
                        f"  → canopy agent set --slug {s} --task-id {it['ext_id']} "
                        f"--status declined --review \"No activity for over {OLD_DAYS} days\""])
    if turn := result.get("this_conversation"):
        lines.append(f"\nOnly what this conversation left (since {turn['since'][:16]}). {turn['older']} older finding(s) are not "
                     "its work: `--whole-board` lists them.")
    lines.append("")
    lines.append(result["closeout"])
    return "\n".join(lines)
