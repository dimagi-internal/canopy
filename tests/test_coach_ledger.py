"""`canopy coach ledger`: references only, one person's record, per-agent storage, and the decision
the coaching pass makes for each enrolled person (coach, tell, or skip with a reason — never silence)."""
import json
import re
import stat
from datetime import date, timedelta
from pathlib import Path

import click
import pytest

from orchestrator import coach_canopy, coach_ledger as L, coach_sessions as S
from tests.coach_helpers import AGENT, agent_repo, envelope, invoke, no_backup, out, scrub  # noqa: F401

TODAY = date(2026, 11, 4)
ANA = "ana@dimagi.com"
REF = "c9ffe780-9d68:41"


@pytest.fixture
def ledger(tmp_path, monkeypatch, no_backup):  # noqa: F811
    scrub(monkeypatch, tmp_path)
    monkeypatch.setenv("CANOPY_COACH_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(L, "today", lambda: TODAY)
    monkeypatch.setattr(S, "envelope", lambda: envelope())   # a scheduled run
    monkeypatch.setattr(L, "tell_canopy", lambda *a: None)
    # A new coach holds notes (`dry_run` defaults on) until its owner lifts it. These tests are about
    # what a real run does; a hold's own behaviour is in test_coach_canopy.py.
    agent_repo(monkeypatch, tmp_path, dry_run=False)

    def run(*args, env=None):
        if env is not None:
            monkeypatch.setattr(S, "envelope", lambda: env)
        return invoke("ledger", *args)
    return run


def note(run, capsys, **kw):
    args = ["record-note", "--person", ANA, "--type", kw.get("type", "retrospective")]
    for h in kw.get("habits", ["H3"]):
        args += ["--habit", h]
    for r in kw.get("refs", [REF]):
        args += ["--ref", r]
    if kw.get("thread"):
        args += ["--thread-id", kw["thread"]]
    run(*args)
    return out(capsys)


# ---- the coach is the session's agent, and its files are its own --------------------------------

def test_no_agent_no_coach(monkeypatch, tmp_path):
    scrub(monkeypatch, tmp_path, agent="")
    monkeypatch.setattr(coach_canopy.canopy_web, "agent_context_slug", lambda: "")
    with pytest.raises(SystemExit, match="works for no agent"):
        invoke("ledger", "message", "--reason", "nothing_to_flag")


def test_each_agent_has_its_own_ledger(monkeypatch, tmp_path, no_backup, capsys):  # noqa: F811
    scrub(monkeypatch, tmp_path)
    monkeypatch.setattr(S, "envelope", lambda: envelope())
    monkeypatch.setattr(L, "tell_canopy", lambda *a: None)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    agent_repo(monkeypatch, tmp_path, dry_run=False)
    assert L.ledger_path() == tmp_path / "home" / ".canopy" / "coach" / AGENT / "ledger.json"
    invoke("ledger", "record-note", "--person", ANA, "--type", "explanatory")
    capsys.readouterr()
    monkeypatch.setenv("CANOPY_AGENT", "otherbot")
    invoke("ledger", "show", "--person", ANA)
    assert out(capsys)["notes"] == []
    d = tmp_path / "home" / ".canopy" / "coach"
    assert sorted(p.name for p in d.iterdir()) == ["coachbot", "otherbot"]
    assert stat.S_IMODE((d / AGENT).stat().st_mode) == 0o700


def test_messages_and_refusals_name_the_agent_not_trellis(ledger, capsys):
    assert "You turned on coachbot coaching" in L.render_message("no_readable_sessions")
    with pytest.raises(SystemExit, match="coachbot's owner/admins"):
        ledger("show", "--person", ANA, env=envelope("user", "bo@dimagi.com"))
    import inspect
    for mod in (L, S):
        assert "trellis" not in inspect.getsource(mod).lower(), mod


# ---- references, never text -----------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["she said: fix the thing", "abc", "c9ffe780-9d68", "c9ffe780-9d68:x",
                                 "ana@dimagi.com:4", "c9ffe780 9d68:4"])
def test_a_ref_is_a_session_and_an_index_not_text(ledger, bad):
    with pytest.raises(SystemExit, match="references"):
        ledger("record-note", "--person", ANA, "--type", "retrospective", "--habit", "H3", "--ref", bad)


def test_a_habit_is_an_id_not_a_sentence(ledger):
    with pytest.raises(SystemExit, match="not a habit"):
        ledger("record-note", "--person", ANA, "--type", "retrospective", "--habit",
               "never paste a token", "--ref", REF)


def test_the_command_has_no_flag_that_accepts_free_text():
    flags = {o for cmd in L.ledger_group.commands.values() for p in cmd.params for o in p.opts}
    assert not flags & {"--note-text", "--text", "--quote", "--body", "--summary", "--comment"}
    # the one --note is the id of an earlier note, validated against the ledger
    assert "--note" in flags


def test_the_stored_file_holds_only_ids_dates_and_closed_words(ledger, capsys, tmp_path):
    note(ledger, capsys, thread="thr_123abc")
    doc = json.loads((tmp_path / "state" / "ledger.json").read_text())
    n = doc["people"][ANA]["notes"][0]
    assert set(n) == {"id", "date", "type", "habits", "refs", "evidence_hash", "reply", "thread_id"}
    assert n["refs"] == [REF] and n["habits"] == ["H3"] and n["reply"] == "none"

    def leaves(x):
        if isinstance(x, dict):
            for v in x.values():
                yield from leaves(v)
        elif isinstance(x, list):
            for v in x:
                yield from leaves(v)
        else:
            yield x
    assert all(" " not in str(v) for v in leaves(doc["people"][ANA]))


def test_the_ledger_is_private_to_the_box_user(ledger, capsys, tmp_path):
    note(ledger, capsys)
    f = tmp_path / "state" / "ledger.json"
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    assert stat.S_IMODE(f.parent.stat().st_mode) == 0o700


def test_the_ledger_file_can_be_moved_by_env(ledger, capsys, tmp_path, monkeypatch):
    monkeypatch.setenv("CANOPY_COACH_LEDGER", str(tmp_path / "elsewhere" / "l.json"))
    note(ledger, capsys)
    assert ANA in (tmp_path / "elsewhere" / "l.json").read_text()


def test_a_corrupt_ledger_is_not_overwritten(ledger, tmp_path):
    p = tmp_path / "state"
    p.mkdir()
    (p / "ledger.json").write_text("{not json")
    with pytest.raises(SystemExit, match="not overwriting"):
        ledger("record-note", "--person", ANA, "--type", "explanatory")
    assert (p / "ledger.json").read_text() == "{not json"


def test_the_same_evidence_is_not_cited_twice(ledger, capsys):
    note(ledger, capsys)
    with pytest.raises(SystemExit, match="already cited"):
        note(ledger, capsys)
    ledger("cited", "--person", ANA, "--ref", REF, "--ref", "zzzzzz-1:2")
    assert out(capsys) == {"already_cited": [REF]}


def test_a_retrospective_needs_a_reference(ledger):
    with pytest.raises(SystemExit, match="no reference, no note"):
        ledger("record-note", "--person", ANA, "--type", "retrospective", "--habit", "H3")


def test_a_status_note_needs_a_known_reason_and_other_notes_may_not_carry_one(ledger):
    with pytest.raises(SystemExit, match="--reason"):
        ledger("record-note", "--person", ANA, "--type", "status", "--reason", "because")
    with pytest.raises(SystemExit, match="only for status"):
        ledger("record-note", "--person", ANA, "--type", "explanatory", "--reason", "no_new_sessions")


def test_dry_run_records_nothing(ledger, capsys, tmp_path):
    ledger("record-note", "--person", ANA, "--type", "retrospective", "--habit", "H3", "--ref", REF, "--dry-run")
    assert out(capsys)["dry_run"] is True
    assert not (tmp_path / "state" / "ledger.json").exists()


# ---- who may use a person's record ----------------------------------------------------------------

def test_only_the_person_or_the_pass_may_use_their_record(ledger, capsys):
    note(ledger, capsys)
    colleague = envelope("user", "bo@dimagi.com")
    for cmd in ("show", "forget", "gate"):
        with pytest.raises(SystemExit, match="REFUSED"):
            ledger(cmd, "--person", ANA, env=colleague)
    ledger("show", "--person", ANA, env=envelope("user", ANA))               # themselves
    ledger("show", "--person", ANA, env=envelope("user", "jj@dimagi.com", "owner"))
    with pytest.raises(SystemExit, match="REFUSED"):
        ledger("show", "--person", ANA, env={})                                # nobody established


def test_me_is_the_asker_and_a_schedule_has_no_me(ledger, capsys):
    ledger("show", "--person", "me", env=envelope("user", ANA))
    assert out(capsys)["notes"] == []
    with pytest.raises(SystemExit, match="needs a verified person"):
        ledger("show", "--person", "me", env=envelope())


def test_summary_names_no_one_and_is_for_admins(ledger, capsys):
    note(ledger, capsys)
    ledger("summary")
    s = capsys.readouterr().out
    assert ANA not in s and json.loads(s)["notes_by_habit"] == {"H3": 1}
    with pytest.raises(SystemExit, match="REFUSED"):
        ledger("summary", env=envelope("user", ANA))


def test_forget_deletes_the_person(ledger, capsys, tmp_path):
    note(ledger, capsys)
    ledger("forget", "--person", ANA, env=envelope("user", ANA))
    assert out(capsys) == {"forgotten": True, "notes_deleted": 1, "backup": "pushed"}
    assert ANA not in (tmp_path / "state" / "ledger.json").read_text()


# ---- the decision: coach, tell, or skip with a reason ---------------------------------------------

def due(ledger, capsys, readable, new, who=ANA):
    ledger("due", "--person", who, "--readable", str(readable), "--new", str(new))
    return out(capsys)


def age(tmp_path, days, person=ANA):
    """Move every note of `person` `days` into the past."""
    f = tmp_path / "state" / "ledger.json"
    doc = json.loads(f.read_text())
    for n in doc["people"][person]["notes"]:
        n["date"] = (TODAY - timedelta(days=days)).isoformat()
    f.write_text(json.dumps(doc))


def test_an_enrolled_person_with_nothing_readable_is_told_never_skipped_silently(ledger, capsys):
    assert due(ledger, capsys, readable=0, new=0) == {"action": "tell", "reason": "no_readable_sessions"}


def test_the_no_readable_message_is_not_repeated_inside_its_quiet_period(ledger, capsys, tmp_path):
    ledger("record-note", "--person", ANA, "--type", "status", "--reason", "no_readable_sessions")
    capsys.readouterr()
    assert due(ledger, capsys, 0, 0)["reason"] == "contacted_this_week"
    age(tmp_path, 8)
    d = due(ledger, capsys, 0, 0)
    assert d["action"] == "skip" and d["reason"] == "already_told" and d["told_on"]
    age(tmp_path, 15)
    assert due(ledger, capsys, 0, 0)["action"] == "tell"


def test_first_note_when_there_are_new_sessions(ledger, capsys):
    d = due(ledger, capsys, readable=5, new=3)
    assert d["action"] == "coach" and d["reason"] == "never_coached"


def test_a_note_this_week_means_wait_and_says_so(ledger, capsys):
    note(ledger, capsys)
    d = due(ledger, capsys, 5, 3)
    assert d["action"] == "skip" and d["reason"] == "contacted_this_week"


def test_due_again_after_a_week_with_new_sessions(ledger, capsys, tmp_path):
    note(ledger, capsys)
    age(tmp_path, 7)
    d = due(ledger, capsys, 5, 2)
    assert d["action"] == "coach" and d["reason"] == "due"


def test_no_new_sessions_since_the_last_note_is_said_once_with_the_date(ledger, capsys, tmp_path):
    note(ledger, capsys)
    age(tmp_path, 9)
    d = due(ledger, capsys, 5, 0)
    assert d == {"action": "tell", "reason": "no_new_sessions", "since": (TODAY - timedelta(days=9)).isoformat()}


def test_pause_keeps_them_quiet_for_four_weeks_then_ends(ledger, capsys, tmp_path):
    n = note(ledger, capsys)["id"]
    ledger("reply", "--person", ANA, "--note", n, "--status", "pause")
    assert out(capsys)["paused_until"] == (TODAY + timedelta(days=28)).isoformat()
    age(tmp_path, 30)
    assert due(ledger, capsys, 5, 3)["reason"] == "paused"
    ledger("gate", "--person", ANA)
    assert out(capsys) == {"dispatch": False, "reason": "paused"}
    ledger("resume", "--person", ANA)
    capsys.readouterr()
    assert due(ledger, capsys, 5, 3)["action"] == "coach"


def test_a_wrong_reply_retires_that_note_s_habits_for_that_person_only(ledger, capsys):
    n = note(ledger, capsys, habits=["H3", "H5"])["id"]
    ledger("reply", "--person", ANA, "--note", n, "--status", "wrong")
    assert out(capsys)["suppressed"] == ["H3", "H5"]
    ledger("show", "--person", "bo@dimagi.com")
    assert out(capsys)["suppressed"] == {}
    with pytest.raises(SystemExit, match="no note"):
        ledger("reply", "--person", ANA, "--note", "n-nope", "--status", "useful")


def test_gate_reads_only_the_ledger(ledger, capsys):
    ledger("gate", "--person", "new@dimagi.com")
    assert out(capsys) == {"dispatch": True, "reason": "never_coached"}


@pytest.mark.parametrize("env, may", [
    (envelope(), True),                                                     # its schedule
    ({**envelope("user", "boss@dimagi.com"), "relationship": "owner"}, False),
    (envelope("system", "boss@dimagi.com"), False),                         # its schedule, which a person set up
    ({**envelope("user", "ada@dimagi-ai.com", "admin"), "unattended": True}, True),  # an agent's dispatch nobody is behind
    ({**envelope(), "unattended": False}, False),                           # canopy-web's word comes first
])
def test_a_pass_somebody_asked_for_hands_nobody_off_and_says_why(ledger, capsys, env, may):
    ledger("gate", "--person", "new@dimagi.com", env=env)
    gate = out(capsys)
    ledger("config", env=env)
    why = out(capsys)["cannot_hand_off"]
    assert gate["dispatch"] is may and bool(why) is not may
    assert may or (gate["reason"] == "not_a_scheduled_pass" and "nobody was handed off" in why)


def test_a_pass_the_ledger_would_refuse_for_everyone_says_so_first(ledger, capsys):
    ledger("config", env={**envelope("user", "ada@dimagi-ai.com", "member"), "unattended": True})
    assert "nobody was handed off" in out(capsys)["cannot_hand_off"]


def test_every_person_gets_exactly_one_of_coach_tell_or_skip_with_a_reason(ledger, capsys):
    for readable, new in [(0, 0), (3, 0), (3, 2), (1, 1)]:
        d = due(ledger, capsys, readable, new, who=f"p{readable}{new}@dimagi.com")
        assert d["action"] in ("coach", "tell", "skip") and d["reason"]


def test_a_requested_look_skips_the_cooldown_but_never_a_pause(ledger, capsys):
    note(ledger, capsys)
    assert due(ledger, capsys, 5, 0)["reason"] == "contacted_this_week"
    ledger("due", "--person", ANA, "--readable", "5", "--new", "0", "--requested")
    d = out(capsys)
    assert d["action"] == "coach" and d["reason"] == "requested"
    ledger("due", "--person", ANA, "--readable", "0", "--new", "0", "--requested")
    assert out(capsys)["reason"] != "requested"


# ---- the fixed messages ---------------------------------------------------------------------------

@pytest.mark.parametrize("reason", L.STATUS_REASONS)
def test_status_messages_are_short_hedged_and_end_with_the_way_out(reason):
    text = L.render_message(reason, since="2026-10-27", readable=4, agent=AGENT)
    assert len(text.split()) < 190
    assert "already knew" in text and "pause" in text
    assert "https://canopy.dimagi.com/settings/account" in text
    assert "{" not in text


def test_the_causes_are_hypotheses_not_findings():
    for reason in ("no_readable_sessions", "no_new_sessions"):
        text = L.render_message(reason, agent=AGENT)
        assert "usually because" in text and "cannot see" in text
        assert not re.search(r"\b(because you|your fault|you forgot|you did not)\b", text)


def test_the_no_readable_message_names_the_real_reasons_and_pages():
    t = L.render_message("no_readable_sessions", agent=AGENT)
    assert "https://canopy.dimagi.com/settings/runners" in t       # runners + Opted-in repos panel
    assert "Opted-in repos" in t and "sensitive" in t and "uploaded" in t


def test_an_unknown_reason_or_bad_date_is_refused():
    with pytest.raises(SystemExit):
        L.render_message("you_are_bad", agent=AGENT)
    with pytest.raises(SystemExit):
        L.render_message("no_new_sessions", since="last tuesday", agent=AGENT)


def test_message_command_prints_the_text(ledger, capsys):
    ledger("message", "--reason", "nothing_to_flag", "--readable", "3")
    assert "I read 3 of your recent canopy sessions" in capsys.readouterr().out


# ---- config and dry run ---------------------------------------------------------------------------

def test_with_no_config_a_new_coach_is_a_dry_run(monkeypatch, tmp_path):
    scrub(monkeypatch, tmp_path)
    cfg = L.config()
    assert cfg["dry_run"] is True and cfg["dry_run_why"] == "default" and cfg["source"] == "defaults"
    assert cfg["min_days_between_notes"] == 7 and set(cfg["status_gap_days"]) == set(L.STATUS_REASONS)


def test_dry_run_comes_from_the_flag_the_env_or_the_config(ledger, monkeypatch):
    assert L.config()["dry_run"] is False and L.config()["source"] == "agent_repo"
    assert L.config(dry_run_flag=True)["dry_run_why"] == "flag"
    monkeypatch.setenv("CANOPY_COACH_DRY_RUN", "1")
    assert L.config()["dry_run_why"] == "env"


def test_config_file_can_switch_the_whole_pass_to_dry_run(ledger, monkeypatch, tmp_path):
    agent_repo(monkeypatch, tmp_path, dry_run=True, status_gap_days={"no_new_sessions": 3})
    cfg = L.config()
    assert cfg["dry_run"] is True and cfg["dry_run_why"] == "config"
    assert cfg["status_gap_days"]["no_new_sessions"] == 3 and cfg["status_gap_days"]["nothing_to_flag"] == 14


def test_the_config_is_found_in_the_agent_repo_the_cwd_is_in(monkeypatch, tmp_path):
    scrub(monkeypatch, tmp_path)
    repo = tmp_path / "coachbot-repo"
    (repo / ".claude-plugin").mkdir(parents=True)
    (repo / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": AGENT}))
    (repo / "config").mkdir()
    (repo / "config" / "coach.json").write_text(json.dumps({"dry_run": False}))
    (repo / "skills").mkdir()
    monkeypatch.chdir(repo / "skills")
    cfg = L.config()
    assert cfg["source"] == "cwd_repo" and cfg["dry_run"] is False
    monkeypatch.setenv("CANOPY_AGENT", "otherbot")          # another agent's repo is not its config
    assert L.config()["source"] == "defaults"


def test_a_repo_name_in_canopy_agent_repo_is_not_a_path(monkeypatch, tmp_path):
    scrub(monkeypatch, tmp_path)
    (tmp_path / "cwd" / "dimagi-internal" / "x" / "config").mkdir(parents=True)
    (tmp_path / "cwd" / "dimagi-internal" / "x" / "config" / "coach.json").write_text('{"dry_run": false}')
    monkeypatch.setenv("CANOPY_AGENT_REPO", "dimagi-internal/x")
    assert L.config()["source"] == "defaults"


def _box(monkeypatch, tmp_path):
    """A box with nothing on it: no runner clones, no turn worktrees, no checkouts, no plugins."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AGENT_ROOT", str(tmp_path / "agents"))
    monkeypatch.setenv("WORK_DIR", str(tmp_path / "work"))
    monkeypatch.delenv("CANOPY_TURN_ID", raising=False)
    L._WARNED.clear()
    return home


def _coach_json(d, **cfg):
    (d / "config").mkdir(parents=True, exist_ok=True)
    (d / "config" / "coach.json").write_text(json.dumps(cfg))
    return d / "config" / "coach.json"


def test_a_runner_finds_the_config_in_the_agent_clone_from_a_repo_name(monkeypatch, tmp_path):
    # a runner sets CANOPY_AGENT_REPO to owner/name and the cwd is not the agent's checkout
    scrub(monkeypatch, tmp_path)
    _box(monkeypatch, tmp_path)
    monkeypatch.setenv("CANOPY_AGENT_REPO", "dimagi-internal/" + AGENT)
    f = _coach_json(tmp_path / "agents" / AGENT, dry_run=False)
    cfg = L.config()
    assert cfg["source"] == "agent_checkout" and cfg["source_path"] == str(f) and cfg["dry_run"] is False


def test_the_turn_worktree_wins_over_the_runner_clone(monkeypatch, tmp_path):
    scrub(monkeypatch, tmp_path)
    _box(monkeypatch, tmp_path)
    monkeypatch.setenv("CANOPY_TURN_ID", "1562f271-aaaa-bbbb-cccc-000000000000")
    _coach_json(tmp_path / "agents" / AGENT, dry_run=True)
    f = _coach_json(tmp_path / "work" / "agents" / AGENT / "1562f271", dry_run=False)
    assert L.config()["source_path"] == str(f)


def test_a_laptop_finds_the_materialized_agent(monkeypatch, tmp_path):
    scrub(monkeypatch, tmp_path)
    home = _box(monkeypatch, tmp_path)
    f = _coach_json(home / ".canopy" / "agents" / AGENT, dry_run=False)
    assert L.config()["source_path"] == str(f)


def test_a_checkout_that_declares_another_agent_is_not_its_config(monkeypatch, tmp_path):
    scrub(monkeypatch, tmp_path)
    _box(monkeypatch, tmp_path)
    d = tmp_path / "agents" / AGENT
    _coach_json(d, dry_run=False)
    (d / ".claude-plugin").mkdir()
    (d / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "otherbot"}))
    assert L.config()["source"] == "defaults"


def test_the_dry_run_default_warns_and_names_where_it_looked(monkeypatch, tmp_path, capsys):
    scrub(monkeypatch, tmp_path)
    _box(monkeypatch, tmp_path)
    monkeypatch.setenv("CANOPY_AGENT_REPO", "dimagi-internal/" + AGENT)
    cfg = L.config()
    assert cfg["source"] == "defaults" and cfg["dry_run"] is True
    err = capsys.readouterr().err
    assert "WARNING" in err and "DRY RUN" in err
    assert str(tmp_path / "agents" / AGENT / "config" / "coach.json") in err
    L.config()
    assert capsys.readouterr().err == ""            # once per process, not on every call


def test_config_command_prints_the_effective_config_and_its_source(ledger, capsys):
    ledger("config", "--dry-run")
    cfg = out(capsys)
    assert cfg["dry_run"] is True and cfg["dry_run_why"] == "flag" and cfg["source"] == "agent_repo"


def test_scratch_is_a_private_path_named_from_a_sanitised_local_part(ledger, capsys, tmp_path):
    ledger("scratch", "--person", "A.na+x@dimagi.com")
    p = Path(capsys.readouterr().out.strip())
    assert p.parent == tmp_path / "state" / "dry-run" and p.name == "a-na-x-2026-11-04.md"
    assert stat.S_IMODE(p.parent.stat().st_mode) == 0o700


# ---- a person's own coaching approach -------------------------------------------------------------

def test_prefs_default_is_the_weekly_pass(ledger, capsys):
    ledger("prefs", "--person", ANA)
    assert out(capsys) == {"mode": "weekly", "every_days": 7, "set_on": None, "default": True}


def test_only_daily_weekly_or_adhoc_are_offered(ledger):
    for bad in ("scheduled", "monthly", "biweekly"):
        with pytest.raises((SystemExit, click.UsageError)):
            ledger("prefs", "--person", ANA, "--mode", bad)


def test_adhoc_is_never_dispatched_by_the_pass_but_a_request_still_works(ledger, capsys):
    ledger("prefs", "--person", ANA, "--mode", "adhoc")
    assert out(capsys)["mode"] == "adhoc"
    ledger("gate", "--person", ANA)
    assert out(capsys) == {"dispatch": False, "reason": "adhoc_only"}
    assert due(ledger, capsys, 5, 3)["reason"] == "adhoc_only"
    ledger("due", "--person", ANA, "--readable", "5", "--new", "0", "--requested")
    assert out(capsys)["action"] == "coach"


def test_adhoc_still_cannot_get_around_an_empty_read(ledger, capsys):
    ledger("prefs", "--person", ANA, "--mode", "adhoc")
    capsys.readouterr()
    ledger("due", "--person", ANA, "--readable", "0", "--new", "0", "--requested")
    assert out(capsys)["reason"] != "requested"


def test_daily_is_due_the_next_day_and_weekly_waits_a_week(ledger, capsys, tmp_path):
    ledger("prefs", "--person", ANA, "--mode", "daily")
    assert out(capsys)["every_days"] == 1
    note(ledger, capsys)
    assert due(ledger, capsys, 5, 3)["reason"] == "contacted_this_week"      # same day: once a day at most
    age(tmp_path, 1)
    assert due(ledger, capsys, 5, 3)["action"] == "coach"
    ledger("prefs", "--person", ANA, "--mode", "weekly")
    capsys.readouterr()
    assert due(ledger, capsys, 5, 3)["reason"] == "contacted_this_week"
    age(tmp_path, 7)
    assert due(ledger, capsys, 5, 3)["action"] == "coach"


def test_a_pause_still_holds_a_daily_person(ledger, capsys, tmp_path):
    ledger("prefs", "--person", ANA, "--mode", "daily")
    capsys.readouterr()
    n = note(ledger, capsys)["id"]
    ledger("reply", "--person", ANA, "--note", n, "--status", "pause")
    capsys.readouterr()
    age(tmp_path, 3)
    assert due(ledger, capsys, 5, 3)["reason"] == "paused"


def test_the_first_cut_value_reads_as_weekly(ledger, capsys, tmp_path):
    ledger("prefs", "--person", ANA, "--mode", "adhoc")
    capsys.readouterr()
    f = tmp_path / "state" / "ledger.json"
    doc = json.loads(f.read_text())
    doc["people"][ANA]["prefs"] = {"mode": "scheduled", "every_days": 14, "on": "2026-11-01"}
    f.write_text(json.dumps(doc))
    ledger("prefs", "--person", ANA)
    assert out(capsys)["mode"] == "weekly"


def test_the_later_choice_wins_when_two_copies_merge():
    a = {"notes": [], "paused_until": None, "suppressed": {}, "prefs": {"mode": "adhoc", "on": "2026-11-01"}}
    b = {"notes": [], "paused_until": None, "suppressed": {}, "prefs": {"mode": "daily", "on": "2026-11-03"}}
    assert L._merge_person(a, b)["prefs"]["mode"] == "daily"
    assert L._merge_person(b, a)["prefs"]["mode"] == "daily"
    assert "prefs" not in L._merge_person({"notes": []}, {"notes": []})


def test_forget_takes_the_preference_with_the_record(ledger, capsys):
    ledger("prefs", "--person", ANA, "--mode", "adhoc")
    capsys.readouterr()
    ledger("forget", "--person", ANA)
    capsys.readouterr()
    ledger("prefs", "--person", ANA)
    assert out(capsys)["default"] is True


def test_the_ledger_cannot_reach_the_network_itself():
    src = Path(L.__file__).read_text()
    for banned in ("urllib", "requests", "socket", "os.system", "os.popen", "subprocess"):
        assert banned not in src, banned
