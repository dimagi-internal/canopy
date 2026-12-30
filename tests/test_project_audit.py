"""`canopy agent project-audit` — one test per check, plus the never-fail contract.

Fixtures mirror an ACE board: a registered project with no folder, Projects/ folders
with no project, and a multi-PR task living loose.
"""
import json
import subprocess
from datetime import datetime, timedelta, timezone

import pytest
from click.testing import CliRunner

from orchestrator import project_audit as pa
from orchestrator.cli import main

NOW = datetime(2026, 10, 4, 23, 0, tzinfo=timezone.utc)


def task(ext, *, status="in_progress", project=None, links=0, notes="", updated="2026-09-01T00:00:00Z",
         title=None, next_action="do it", link_urls=None):
    urls = link_urls or [f"https://x/{ext}/{i}" for i in range(links)]
    return {"id": hash(ext) % 1000, "ext_id": ext, "status": status, "project_ext_id": project,
            "title": title or f"Task {ext}", "next_action": next_action, "notes": notes,
            "links": [{"label": "l", "url": u} for u in urls], "updated_at": updated}


def project(ext, name, *, status="active", folder_url="", folder_id=""):
    return {"ext_id": ext, "name": name, "status": status,
            "drive_folder_url": folder_url, "drive_folder_id": folder_id}


def turn(*exts, created="2026-10-04T20:00:00Z"):
    return {"task_ext_ids": list(exts), "created_at": created}


FOLDERS = [{"id": "fold_interviews_01", "name": "Connect Interviews"},
           {"id": "fold_kmc_000000001", "name": "KMC"},
           {"id": "fold_chlorine_0001", "name": "Chlorine Demo"}]


# (a) ------------------------------------------------------------------------------------

def test_loose_task_flagged_on_any_project_signal():
    tasks = [task("T1", links=2), task("T2", notes="a\n\nb"), task("T3"),
             task("T4", links=1, notes="only one")]
    out = pa.check_loose_tasks(tasks, [turn("T3")])
    assert {o["ext_id"]: o["signals"] for o in out} == {
        "T1": ["2 links"], "T2": ["2 note entries"], "T3": ["1 turn record"]}


def test_loose_check_ignores_filed_closed_and_manual_tasks():
    tasks = [task("T1", links=3, project="P1"), task("T2", links=3, status="done"),
             task("T3", links=3, next_action="[MANUAL — Jon handles this] …")]
    assert pa.check_loose_tasks(tasks, []) == []


def test_loose_task_suggests_reregistering_against_its_dormant_folder():
    t = task("T9", links=2, title="KMC topline metrics — weekly audit")
    [hit] = pa.check_loose_tasks([t], [], FOLDERS, projects=[])
    assert hit["matching_folder"] == "KMC" and hit["existing_project"] == ""
    assert hit["matching_folder_url"].endswith("fold_kmc_000000001")


def test_loose_task_points_at_the_active_project_that_already_holds_its_folder():
    t = task("T7", links=2, link_urls=["https://drive.google.com/drive/folders/fold_interviews_01",
                                       "https://x/2"])
    p = project("P2", "Connect Interviews",
                folder_url="https://drive.google.com/drive/folders/fold_interviews_01")
    [hit] = pa.check_loose_tasks([t], [], FOLDERS, projects=[p])
    assert hit["existing_project"] == "P2"


# (b) ------------------------------------------------------------------------------------

def test_active_project_without_folder_is_flagged_and_points_at_a_same_named_folder():
    ps = [project("P1", "UNGA follow-up video"), project("P3", "KMC"),
          project("P4", "Old", status="done"),
          project("P2", "Connect Interviews", folder_url=pa.folder_url("fold_interviews_01"))]
    out = pa.check_projects_without_folder(ps, FOLDERS)
    assert [(o["ext_id"], o["existing_folder_url"]) for o in out] == [
        ("P1", ""), ("P3", pa.folder_url("fold_kmc_000000001"))]


# (c) ------------------------------------------------------------------------------------

def test_dormant_folders_are_counted_but_never_a_finding():
    ps = [project("P2", "Connect Interviews", folder_id="fold_interviews_01")]
    result = pa.audit(slug="ace", tasks=[], projects=ps, turns=[], folders=FOLDERS, now=NOW)
    assert [f["name"] for f in result["dormant_folders"]] == ["KMC", "Chlorine Demo"]
    assert result["closeout"] == "projects: clean"
    assert "expected, not a finding: 2" in pa.render(result)


def test_a_done_project_still_claims_its_folder():
    ps = [project("P5", "KMC", status="done", folder_id="fold_kmc_000000001")]
    assert "KMC" not in [f["name"] for f in pa.dormant_folders(ps, FOLDERS)]


# (d) ------------------------------------------------------------------------------------

def test_name_drift_between_project_and_linked_folder():
    ps = [project("P2", "Interviews", folder_url=pa.folder_url("fold_interviews_01")),
          project("P3", "Elsewhere", folder_url=pa.folder_url("fold_not_under_projects")),
          project("P4", "KMC", folder_id="fold_kmc_000000001")]
    out = pa.check_name_drift(ps, FOLDERS)
    assert [(o["ext_id"], o["folder_name"]) for o in out] == [("P2", "Connect Interviews"),
                                                            ("P3", "")]
    assert "not under Projects/" in out[1]["reason"]
    closed = [project("P5", "Old name", status="archived", folder_url=pa.folder_url("fold_x")),
              project("P6", "Done", status="done", folder_id="fold_kmc_000000001")]
    assert pa.check_name_drift(closed, FOLDERS) == []  # an archived project is not flagged on every turn


def test_folder_id_parsed_from_either_url_shape():
    assert pa.folder_id_from({"drive_folder_url":
                              "https://drive.google.com/drive/folders/1l--VapOsnvwzitpVCHRk2F8H?usp=x"}) \
        == "1l--VapOsnvwzitpVCHRk2F8H"
    assert pa.folder_id_from({"drive_folder_url": "https://drive.google.com/open?id=abcdefghijkl"}) \
        == "abcdefghijkl"


# (e) ------------------------------------------------------------------------------------

def test_recently_touched_task_without_a_turn_record_in_window():
    tasks = [task("T1", updated="2026-10-04T10:00:00Z"),
             task("T2", updated="2026-10-04T10:00:00Z"),
             task("T3", updated="2026-09-01T00:00:00Z"),
             task("T4", updated="2026-10-04T10:00:00Z")]
    turns = [turn("T2"), turn("T4", created="2026-09-20T00:00:00Z")]
    out = pa.check_unrecorded_tasks(tasks, turns, now=NOW, days=2)
    assert [o["ext_id"] for o in out] == ["T1", "T4"]


# audit / closeout / CLI ------------------------------------------------------------------

def test_closeout_counts_findings_and_says_when_drive_was_skipped():
    result = pa.audit(slug="ace", tasks=[task("T1", links=2)],
                      projects=[project("P1", "UNGA follow-up video")], turns=[],
                      folders=None, drive_note="no Drive root", now=NOW)
    assert result["closeout"] == "projects: 1 loose task, 1 project without folder, Drive unchecked"
    assert result["dormant_folders"] is None and result["name_drift"] is None
    assert "skipped (Drive unchecked)" in pa.render(result)


def _hours_ago(h):
    return (datetime.now(timezone.utc) - timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def fake_http(monkeypatch):
    responses = {
        # Relative to NOW: the CLI's default --recent-days window is measured from the
        # wall clock, so a fixed date ages out of it and fails the test two days later.
        "agents/ace/tasks/": [task("T7", links=4, updated=_hours_ago(1))],
        "agents/ace/projects/": [project("P1", "UNGA follow-up video")],
    }

    def transport(method, url, headers, body):
        path = url.split("/api/")[1]
        if path.startswith("agents/ace/turns/"):
            return 200, json.dumps({"items": [turn("T1")], "total": 1, "offset": 0, "limit": 200})
        return 200, json.dumps(responses[path])

    monkeypatch.setenv("CANOPY_WEB_PAT", "t")
    monkeypatch.setenv("CANOPY_WEB_API_URL", "https://x.test")
    monkeypatch.setattr("orchestrator.canopy_web.urllib_transport", transport)


def test_cli_runs_without_drive_and_exits_zero(fake_http, monkeypatch):
    monkeypatch.setattr(pa, "list_project_folders", lambda repo, slug: (None, "no Drive root"))
    r = CliRunner().invoke(main, ["agent", "project-audit", "--slug", "ace"])
    assert r.exit_code == 0, r.output
    assert r.output.strip().splitlines()[-1] == (
        "projects: 1 loose task, 1 project without folder, 1 unrecorded task, Drive unchecked")


def test_cli_json(fake_http, monkeypatch):
    monkeypatch.setattr(pa, "list_project_folders", lambda repo, slug: (FOLDERS, ""))
    r = CliRunner().invoke(main, ["agent", "project-audit", "--slug", "ace", "--json"])
    body = json.loads(r.output)
    assert [t["ext_id"] for t in body["loose_tasks"]] == ["T7"]
    assert len(body["dormant_folders"]) == 3


def test_cli_exits_zero_when_canopy_web_is_down(monkeypatch):
    def boom(method, url, headers, body):
        return 503, "down"
    monkeypatch.setenv("CANOPY_WEB_PAT", "t")
    monkeypatch.setenv("CANOPY_WEB_API_URL", "https://x.test")
    monkeypatch.setattr("orchestrator.canopy_web.urllib_transport", boom)
    r = CliRunner().invoke(main, ["agent", "project-audit", "--slug", "ace"])
    assert r.exit_code == 0
    assert r.output.startswith("projects: audit failed")


# Drive listing ---------------------------------------------------------------------------

def _gog(listings):
    def runner(cmd, **kw):
        parent = cmd[cmd.index("--parent") + 1]
        assert "--max" in cmd  # gog's default page is 20 children
        if parent not in listings:
            return subprocess.CompletedProcess(cmd, 1, "", "boom")
        files = [{"id": i, "name": n, "mimeType": m} for i, n, m in listings[parent]]
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"files": files}), "")
    return runner


def _identity(monkeypatch, root="ROOT"):
    from orchestrator import agent_gdoc
    monkeypatch.setattr(agent_gdoc, "_gdoc_identity_from_opts", lambda *a: agent_gdoc.GdocIdentity(
        slug="ace", account="ace@x", client="canopy", root_folder=root))


def test_drive_listing_reads_folders_under_projects_only(monkeypatch):
    _identity(monkeypatch)
    folders, note = pa.list_project_folders(None, "ace", runner=_gog({
        "ROOT": [("PROJ", "Projects", pa_folder()), ("x", "Process State", pa_folder())],
        "PROJ": [("k", "KMC", pa_folder()), ("d", "stray.pdf", "application/pdf")],
    }))
    assert (folders, note) == ([{"id": "k", "name": "KMC"}], "")


def test_drive_failure_is_reported_not_raised(monkeypatch):
    _identity(monkeypatch)
    folders, note = pa.list_project_folders(None, "ace", runner=_gog({}))
    assert folders is None and "gog drive ls failed" in note


def test_no_drive_root_is_reported(monkeypatch):
    _identity(monkeypatch, root="")
    folders, note = pa.list_project_folders(None, "ace", runner=_gog({}))
    assert folders is None and "GDRIVE_ROOT_FOLDER" in note


def pa_folder():
    from orchestrator.agent_gdoc import FOLDER_MIME
    return FOLDER_MIME


# (f) ------------------------------------------------------------------------------------

GH = "https://github.com/dimagi-internal"


def test_shipped_task_flagged_only_when_every_github_ref_is_done():
    tasks = [
        task("T1", link_urls=[f"{GH}/canopy-web/issues/1255", f"{GH}/canopy-web/pull/1256"]),
        task("T2", link_urls=[f"{GH}/canopy-web/issues/1"], title=f"x {GH}/hal/pull/9"),
        task("T3", links=2),                                    # no GitHub refs at all
        task("T4", link_urls=[f"{GH}/hal/issues/5"]),           # state unknown (no access)
    ]
    states = {"dimagi-internal/canopy-web#1255": "CLOSED",
              "dimagi-internal/canopy-web#1256": "MERGED",
              "dimagi-internal/canopy-web#1": "CLOSED", "dimagi-internal/hal#9": "OPEN"}
    [hit] = pa.check_shipped_tasks(tasks, states)
    assert hit["ext_id"] == "T1"
    assert hit["refs"] == ["dimagi-internal/canopy-web#1255 CLOSED",
                           "dimagi-internal/canopy-web#1256 MERGED"]


def test_shipped_check_ignores_notes_closed_and_manual_tasks():
    tasks = [task("T1", notes=f"history: {GH}/canopy-web/pull/1751 merged"),
             task("T2", status="done", link_urls=[f"{GH}/x/issues/1"]),
             task("T3", next_action="[MANUAL — Jon] …", link_urls=[f"{GH}/x/issues/1"])]
    assert pa.open_task_github_refs(tasks) == []
    assert pa.check_shipped_tasks(tasks, {"dimagi-internal/x#1": "CLOSED"}) == []


def test_parked_and_snoozed_tasks_are_off_queue_for_every_check():
    """Parked Supply tasks must not be re-flagged every turn until the line is noise."""
    later = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
    parked = [task("T1", links=3, next_action="Parked: Jon doesn't want Supply now.",
                   link_urls=[f"{GH}/x/issues/1", f"{GH}/x/issues/2"]),
              task("T2", links=3, next_action="[PARKED until the lab replies] …",
                   updated="2026-10-04T20:00:00Z")]
    snoozed = task("T3", links=3, updated="2026-10-04T20:00:00Z")
    snoozed["snoozed_until"] = later
    lapsed = task("T4", links=3)
    lapsed["snoozed_until"] = "2026-01-01T00:00:00Z"
    tasks = parked + [snoozed, lapsed]
    assert [o["ext_id"] for o in pa.check_loose_tasks(tasks, [])] == ["T4"]
    assert pa.check_unrecorded_tasks(tasks, [], now=NOW) == []
    assert pa.check_shipped_tasks(tasks, {"dimagi-internal/x#1": "CLOSED",
                                          "dimagi-internal/x#2": "CLOSED"}) == []
    assert not pa._is_off_queue(task("T5", next_action="Park the car, then ship"))


def _gh(stdout, rc=0, stderr=""):
    calls = []

    def runner(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, rc, stdout, stderr)
    runner.calls = calls
    return runner


def test_fetch_github_states_one_call_and_partial_data_survives_errors():
    out = json.dumps({"data": {"r0": {"issueOrPullRequest": {"state": "MERGED",
                                                             "closedAt": "2026-10-19T23:51:31Z"}},
                               "r1": None},
                      "errors": [{"message": "Could not resolve to a Repository"}]})
    runner = _gh(out, rc=1)
    states, note = pa.fetch_github_states(["o/a#1", "o/private#2"], runner=runner)
    assert (states, note) == ({"o/a#1": {"state": "MERGED",
                                         "closed_at": "2026-10-19T23:51:31Z"}}, "")
    assert len(runner.calls) == 1 and runner.calls[0][:3] == ["gh", "api", "graphql"]
    assert "closedAt" in runner.calls[0][-1]


def test_shipped_check_skips_a_card_touched_after_its_last_ref_closed():
    # A card updated after its PRs merged is not a shipped-but-open hit: the
    # prerequisites shipped and the card's own next step is off GitHub. T132 is the real
    # hit: filed 22:19, both PRs merged after it, card never touched again.
    refs = {"dimagi-internal/canopy-web#1712": {"state": "MERGED", "closed_at": "2026-10-19T22:57:15Z"},
            "dimagi-internal/canopy-web#1724": {"state": "MERGED", "closed_at": "2026-10-19T23:51:31Z"}}
    urls = [f"{GH}/canopy-web/pull/1712", f"{GH}/canopy-web/pull/1724"]
    tasks = [task("T132", link_urls=urls, updated="2026-10-19T22:19:58Z"),   # before → flag
             task("T22", link_urls=urls, updated="2026-10-20T10:00:00Z"),    # after → kept open
             task("T5", link_urls=urls, updated="2026-10-19T23:00:00Z")]     # between → flag
    assert [h["ext_id"] for h in pa.check_shipped_tasks(tasks, refs)] == ["T132", "T5"]
    # an unknown close time on ANY ref falls back to flagging — over-report, never hide
    refs["dimagi-internal/canopy-web#1712"] = {"state": "MERGED", "closed_at": None}
    assert [h["ext_id"] for h in pa.check_shipped_tasks(tasks, refs)] == ["T132", "T22", "T5"]


def test_fetch_github_states_never_fails():
    assert pa.fetch_github_states([], runner=_gh("")) == ({}, "")
    states, note = pa.fetch_github_states(["o/a#1"], runner=_gh("", rc=1, stderr="auth"))
    assert states is None and "GitHub unreachable" in note

    def boom(cmd, **kw):
        raise FileNotFoundError("gh")
    states, note = pa.fetch_github_states(["o/a#1"], runner=boom)
    assert states is None and "gh" in note


def test_audit_reports_shipped_and_github_unchecked_in_closeout():
    t = task("T1", link_urls=[f"{GH}/hal/pull/286"])
    r = pa.audit(slug="hal", tasks=[t], projects=[], turns=[], folders=[], now=NOW,
                 github_states={"dimagi-internal/hal#286": "MERGED"})
    assert r["closeout"] == "projects: 1 shipped task still open"
    assert "--task-id T1 --status done" in pa.render(r)
    r = pa.audit(slug="hal", tasks=[t], projects=[], turns=[], folders=[], now=NOW,
                 github_states=None, github_note="GitHub unreachable: auth")
    assert r["shipped_tasks"] is None
    assert r["closeout"] == "projects: clean (GitHub unchecked)"
    assert "(f) Open tasks whose GitHub work is finished: skipped" in pa.render(r)


def test_shipped_check_reads_the_last_report_not_any_touch():
    """A rank move after the PRs merged bumps `updated_at` but says nothing about the card:
    only `reported_at` (a status, next step, notes or check written) keeps it off (f)."""
    refs = {"dimagi-internal/canopy-web#1712": {"state": "MERGED", "closed_at": "2026-10-19T22:57:15Z"}}
    urls = [f"{GH}/canopy-web/pull/1712"]
    moved = task("T7", link_urls=urls, updated="2026-10-20T10:00:00Z") | {"reported_at": "2026-10-19T20:00:00Z"}
    reported = task("T8", link_urls=urls, updated="2026-10-20T10:00:00Z") | {"reported_at": "2026-10-20T09:00:00Z"}
    never = task("T9", link_urls=urls, updated="2026-10-20T10:00:00Z") | {"reported_at": None}
    assert [h["ext_id"] for h in pa.check_shipped_tasks([moved, reported, never], refs)] == ["T7", "T9"]


# (g) ------------------------------------------------------------------------------------

UUID = "11111111-2222-4333-8444-555555555555"
GMAIL = "18c0ffee18c0ffee"


def mail_card(ext="T1", notes=f"Mail thread {UUID}. Costs are in the sheet.", reported="2026-10-01T10:00:00Z", **kw):
    return {**task(ext, notes=notes, **kw), "reported_at": reported,
            "created_at": "2026-09-30T10:00:00Z"}


def heard(at, who="pat@example.com"):
    return {"at": at, "from": who}


def test_mail_threads_are_read_from_every_way_a_card_names_one():
    def refs(**kw):
        return pa.mail_thread_refs({**task("T1"), **kw})
    assert refs(notes=f"Mail thread {UUID}.") == [UUID]
    assert refs(next_action=f"wait for a yes (thread {GMAIL})") == [GMAIL]
    assert refs(notes=f"gog --thread-id {GMAIL}\n\nThread:  {GMAIL}") == [GMAIL]
    assert refs(source_url=f"https://mail.google.com/mail/u/0/#inbox/{GMAIL}") == [GMAIL]
    assert refs(links=[{"url": f"https://mail.google.com/mail/u/0/#all/{GMAIL}"}]) == [GMAIL]
    # An id that is not said to be a thread is something else: a session, a commit, a message.
    assert refs(notes=f"session {UUID}, commit {GMAIL}, message {GMAIL}") == []


def test_open_card_is_flagged_when_its_thread_was_answered_after_its_last_report():
    [hit] = pa.check_answered_tasks([mail_card()], {UUID: heard("2026-10-02T09:00:00Z")})
    assert (hit["ext_id"], hit["thread"], hit["from"]) == ("T1", UUID, "pat@example.com")


def test_answered_check_leaves_a_card_reported_on_since_the_mail():
    assert pa.check_answered_tasks([mail_card(reported="2026-10-02T10:00:00Z")],
                                   {UUID: heard("2026-10-02T09:00:00Z")}) == []
    # Nobody else has written, or the thread could not be read: nothing is known.
    assert pa.check_answered_tasks([mail_card()], {UUID: None}) == []
    assert pa.check_answered_tasks([mail_card()], {}) == []


def test_answered_check_uses_the_filing_date_of_a_card_never_reported_on():
    card = mail_card(reported=None)
    assert pa.check_answered_tasks([card], {UUID: heard("2026-09-30T09:00:00Z")}) == []
    assert pa.check_answered_tasks([card], {UUID: heard("2026-09-30T11:00:00Z")})


def test_an_answer_is_news_on_a_parked_card_but_not_on_a_closed_or_manual_one():
    news = {UUID: heard("2026-10-02T09:00:00Z")}
    assert pa.check_answered_tasks([mail_card(next_action="Parked: until Pat answers")], news)
    assert pa.check_answered_tasks([mail_card(status="declined"),
                                    mail_card(next_action="[MANUAL — Pat has it]")], news) == []


def test_threads_of_cards_waiting_on_a_person_are_read_first_and_once():
    waiting = {**mail_card("T2", notes=f"thread {GMAIL}"), "waiting_on_email": "pat@example.com"}
    assert pa.open_task_mail_refs([mail_card("T1"), mail_card("T3"), waiting]) == [GMAIL, UUID]


def _mail_identity(monkeypatch):
    from orchestrator import agent_email as ae
    ident = ae.EmailIdentity(slug="hal", account="hal@example.org", client="canopy",
                             addresses=frozenset({"hal@hosted.example"}))
    monkeypatch.setattr(ae, "_identity_from_opts", lambda *a, **k: ident)
    return ae


def test_fetch_takes_the_last_message_someone_else_wrote_from_either_mailbox(monkeypatch):
    ae = _mail_identity(monkeypatch)
    monkeypatch.setattr(ae, "_ses_thread_route", lambda tid, own: {"workspace": "w"})
    monkeypatch.setattr(ae, "ses_read_thread", lambda route, tid: {"messages": [
        {"direction": "in", "from_addr": "pat@example.com", "created_at": "2026-10-02T09:00:00Z"},
        {"direction": "out", "from_addr": "hal@hosted.example", "created_at": "2026-10-02T09:05:00Z"}]})
    monkeypatch.setattr(ae, "read_thread", lambda ident, tid: {"messages": [
        {"from": "Sam <sam@example.com>", "date": "Fri, 02 Oct 2026 12:00:00 +0200", "is_automated": False},
        {"from": "Hal <hal@example.org>", "date": "Fri, 02 Oct 2026 13:00:00 +0200", "is_automated": False},
        {"from": "noreply@example.com", "date": "Fri, 02 Oct 2026 14:00:00 +0200", "is_automated": True}]})
    activity, note = pa.fetch_mail_activity([UUID, GMAIL], None, "hal")
    assert note == ""
    assert activity[UUID]["from"] == "pat@example.com"
    assert pa._parse_ts(activity[GMAIL]["at"]) == datetime(2026, 10, 2, 10, tzinfo=timezone.utc)


def test_fetch_mail_activity_never_fails(monkeypatch):
    ae = _mail_identity(monkeypatch)
    assert pa.fetch_mail_activity([], None, "hal") == ({}, "")

    def boom(ident, tid):
        if tid == GMAIL:
            raise ae.AgentEmailError("another mailbox's thread")
        return {"messages": []}
    monkeypatch.setattr(ae, "read_thread", boom)
    # One unreadable thread leaves the others checked; none readable is "unchecked".
    activity, note = pa.fetch_mail_activity([GMAIL, "18c0ffee18c0fff0"], None, "hal")
    assert activity == {"18c0ffee18c0fff0": None} and "1 of 2" in note
    activity, note = pa.fetch_mail_activity([GMAIL], None, "hal")
    assert activity is None and "another mailbox" in note
    monkeypatch.setattr(ae, "_identity_from_opts",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no repo")))
    assert pa.fetch_mail_activity([GMAIL], None, "hal")[0] is None


def test_audit_reports_answered_cards_and_mail_unchecked_in_closeout():
    base = dict(slug="hal", tasks=[mail_card()], projects=[], turns=[], folders=[], now=NOW)
    result = pa.audit(**base, mail_activity={UUID: heard("2026-10-02T09:00:00Z")})
    assert result["closeout"] == "projects: 1 card with newer mail"
    assert f"thread {UUID}" in pa.render(result)
    result = pa.audit(**base, mail_activity=None, mail_note="no mailbox")
    assert result["closeout"] == "projects: clean (mail unchecked)"
    assert "no mailbox" in pa.render(result)


def test_cli_reads_the_threads_open_cards_name(fake_http, monkeypatch):
    monkeypatch.setattr(pa, "list_project_folders", lambda repo, slug: (FOLDERS, ""))
    seen = []
    monkeypatch.setattr(pa, "fetch_mail_activity",
                        lambda refs, repo, slug: seen.append((refs, slug)) or ({}, ""))
    r = CliRunner().invoke(main, ["agent", "project-audit", "--slug", "ace"])
    assert r.exit_code == 0 and seen == [([], "ace")]


def test_repo_of_slug_is_the_checkout_we_stand_in_only_when_it_is_that_agents(tmp_path):
    (tmp_path / ".claude-plugin").mkdir()
    (tmp_path / ".claude-plugin" / "plugin.json").write_text('{"name": "hal"}')
    assert pa.own_checkout("hal", tmp_path) == str(tmp_path)
    assert pa.own_checkout("eva", tmp_path) is None
    assert pa.own_checkout("hal", tmp_path / "nowhere") is None


# (h) ------------------------------------------------------------------------------------

def test_a_card_untouched_for_over_30_days_is_listed_to_close():
    def card(ext, last, **kw):
        return {**task(ext, **kw), "created_at": "2026-08-01T00:00:00Z", "reported_at": last}
    edge, past = "2026-09-04T23:00:00Z", "2026-09-04T22:59:00Z"
    cards = [card("T1", past), card("T2", edge), card("T3", None), card("T4", past, status="backlog"),
             card("T5", past, status="done"), card("T6", past, next_action="[MANUAL — Pat] x"),
             card("T7", past, notes=f"Mail thread {UUID}")]
    out = pa.check_old_tasks(cards, {UUID: heard("2026-10-01T00:00:00Z")}, now=NOW)
    assert [o["ext_id"] for o in out] == ["T1", "T3"]
    result = pa.audit(slug="hal", tasks=[card("T1", past)], projects=[], turns=[], folders=[], now=NOW)
    assert result["closeout"] == "projects: 1 card over 30 days old to close"
    assert "--task-id T1 --status declined" in pa.render(result)


# only what this turn left --------------------------------------------------------------

SINCE = datetime(2026, 10, 4, 22, 0, tzinfo=timezone.utc)
FRESH, STALE = "2026-10-04T22:30:00Z", "2026-10-04T09:00:00Z"


def _board():
    pr = "https://github.com/o/r/pull/"
    tasks = [task("OLD", links=2, updated=STALE), task("NEW", links=2, updated=FRESH),
             task("MERGED", updated=STALE, link_urls=[pr + "1"]), task("LONG", updated=STALE, link_urls=[pr + "2"]),
             {**task("AGED", updated="2026-07-01T00:00:00Z"), "created_at": "2026-07-01T00:00:00Z"}]
    projects = [{**project("P1", "Before"), "updated_at": STALE}, {**project("P2", "Now"), "created_at": FRESH}]
    states = {"o/r#1": {"state": "MERGED", "closed_at": FRESH}, "o/r#2": {"state": "MERGED", "closed_at": STALE}}
    return tasks, projects, states


def _audit_board():
    tasks, projects, states = _board()
    return pa.audit(slug="ada", tasks=tasks, projects=projects, turns=[], folders=[], now=NOW, github_states=states)


def test_a_one_conversation_turn_is_shown_only_what_the_conversation_left():
    tasks, projects, states = _board()
    whole = _audit_board()
    out = pa.only_this_conversation(_audit_board(), since=SINCE, tasks=tasks, projects=projects, github_states=states)

    def ids(result, key):
        return [i["ext_id"] for i in result[key]]
    assert ids(out, "loose_tasks") == ["NEW"] and ids(out, "unrecorded_tasks") == ["NEW"]
    # Merged during this turn, its card not touched: this turn's to close.
    assert ids(whole, "shipped_tasks") == ["MERGED", "LONG"] and ids(out, "shipped_tasks") == ["MERGED"]
    assert ids(out, "projects_without_folder") == ["P2"] and out["old_tasks"] == []
    gone = sum(len(whole[k] or []) - len(out[k] or []) for k, _, _ in pa._LABELS)
    assert out["this_conversation"]["older"] == gone > 0
    assert out["closeout"].endswith(f"; {gone} older on the board") and "--whole-board" in pa.render(out)


def test_a_turn_that_left_nothing_closes_clean():
    tasks, projects, states = _board()
    out = pa.only_this_conversation(_audit_board(), since=NOW, tasks=tasks, projects=projects, github_states=states)
    assert out["closeout"].startswith("projects: clean; ")


@pytest.mark.parametrize("turn_row, scoped", [
    ({"agent_slug": "ada", "origin": "email"}, True), ({"agent_slug": "ada", "origin": "canopy_web_chat"}, True),
    ({"agent_slug": "ada", "origin": "ace_web"}, True),
    ({"agent_slug": "ada", "origin": "canopy_scheduler"}, False), ({"agent_slug": "ada", "origin": "api"}, False),
    ({"agent_slug": "hal", "origin": "email"}, False)])
def test_only_this_agents_turn_for_one_conversation_is_scoped(turn_row, scoped):
    at = pa.conversation_start("ada", "t1", lambda method, path: {**turn_row, "created_at": FRESH})
    assert (at == datetime(2026, 10, 4, 22, 30, tzinfo=timezone.utc)) is scoped


def test_a_turn_that_cannot_be_read_shows_the_whole_board():
    def down(method, path):
        raise RuntimeError("down")
    assert pa.conversation_start("ada", "t1", down) is None and pa.conversation_start("ada", "", down) is None


def test_the_command_scopes_a_chat_turn_unless_asked_for_the_whole_board(monkeypatch):
    from orchestrator import agent_cli, canopy_web, session_ownership
    tasks, projects, states = _board()

    class Client:
        list_tasks, list_projects, list_turns = lambda s: tasks, lambda s: projects, lambda s: []
    monkeypatch.setattr(agent_cli, "_client", lambda slug: Client())
    monkeypatch.setattr(pa, "own_checkout", lambda slug: None)
    monkeypatch.setattr(pa, "list_project_folders", lambda repo, slug: ([], ""))
    monkeypatch.setattr(pa, "fetch_mail_activity", lambda *a: ({}, ""))
    monkeypatch.setattr(pa, "fetch_github_states", lambda refs: (states, ""))
    monkeypatch.setattr(session_ownership, "current_turn_id", lambda: "t1")
    monkeypatch.setattr(canopy_web, "call", lambda *a: {"agent_slug": "ada", "origin": "email", "created_at": FRESH})
    args = ["agent", "project-audit", "--slug", "ada"]
    assert "older on the board" in CliRunner().invoke(main, args).output
    assert "older on the board" not in CliRunner().invoke(main, [*args, "--whole-board"]).output


@pytest.mark.parametrize("origin, start", [("canopy_web_chat", "2026-10-04T21:00:00Z"), ("email", "2026-10-03T08:00:00Z")])
def test_it_counts_from_the_start_of_the_conversation_not_of_the_message(origin, start):
    """What the message before this one left is this conversation's; a mail's goes back to its thread's start."""
    answers = {
        "/api/harness/turns/t1": {"agent_slug": "ada", "origin": origin, "created_at": FRESH, "canopy_session_id": "ran-in"},
        "/api/harness/turns/t1/caller-context": {"envelope": {"conversation": {"session_id": "thread"}}},
        "/api/canopy-sessions/ran-in/info": {"session": {"created_at": "2026-10-04T21:00:00Z"}},
        "/api/canopy-sessions/thread/info": {"session": {"created_at": "2026-10-03T08:00:00Z"}}}
    assert pa.conversation_start("ada", "t1", lambda method, path: answers[path]) == pa._parse_ts(start)


def test_a_conversation_whose_start_cannot_be_read_shows_the_whole_board():
    def read(method, path):
        if "canopy-sessions" in path:
            raise RuntimeError("404")
        return {"agent_slug": "ada", "origin": "slack", "created_at": FRESH, "canopy_session_id": "s"}
    assert pa.conversation_start("ada", "t1", read) is None
