"""`canopy coach friction`: patterns without people, a report only for the owner, per-agent files,
and nothing that reaches GitHub."""
import json
import re
import stat
from datetime import date
from pathlib import Path

import pytest

from orchestrator import coach_friction as F, coach_ledger as L, coach_sessions as S
from tests.coach_helpers import agent_repo, envelope, invoke, scrub


@pytest.fixture
def friction(tmp_path, monkeypatch):
    scrub(monkeypatch, tmp_path)
    monkeypatch.setenv("CANOPY_COACH_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(F, "today", lambda: date(2026, 11, 4))
    monkeypatch.setattr(S, "envelope", lambda: envelope())
    monkeypatch.setattr(L, "tell_canopy", lambda *a: None)
    # A new coach holds records (`dry_run` defaults on) until its owner lifts it. These tests are about
    # what a real run does; a hold's own behaviour is in test_coach_canopy.py.
    agent_repo(monkeypatch, tmp_path, dry_run=False)

    def run(*args, env=None):
        if env is not None:
            monkeypatch.setattr(S, "envelope", lambda: env)
        return invoke("friction", *args)
    return run


PATTERN = "People expect a dispatched agent to remember what the last run did"


def rec(run, who, pid="dispatch-has-no-memory", typ="knowledge-gap", pattern=PATTERN, **kw):
    args = ["record", "--type", typ, "--pattern-id", pid, "--pattern", pattern, "--area", "dispatch",
            "--person", who]
    for r in kw.get("refs", []):
        args += ["--ref", r]
    if kw.get("concept"):
        args += ["--concept", kw["concept"]]
    return run(*args, env=kw.get("env"))


# ---- no person in a record ------------------------------------------------------------------------

def test_a_record_holds_no_email_no_session_id_and_no_text_but_the_pattern(friction, tmp_path):
    rec(friction, "ana.example@dimagi.com", refs=["c9ffe780-9d68:41"], concept="C-NO-MEMORY")
    raw = (tmp_path / "state" / "friction.jsonl").read_text()
    row = json.loads(raw)
    assert set(row) == {"id", "seen_at", "type", "pattern_id", "pattern", "area", "severity", "concept",
                        "rubric", "person_key", "ref_keys"}
    for forbidden in ("ana", "dimagi.com", "c9ffe780", "@"):
        assert forbidden not in raw
    assert re.fullmatch(r"[0-9a-f]{12}", row["person_key"]) and len(row["ref_keys"]) == 1


def test_the_same_person_is_one_key_and_a_different_person_another(friction, tmp_path):
    rec(friction, "ana@dimagi.com")
    rec(friction, "Ana@dimagi.com", pid="other-pattern-one")
    rec(friction, "bo@dimagi.com")
    rows = [json.loads(x) for x in (tmp_path / "state" / "friction.jsonl").read_text().splitlines()]
    assert rows[0]["person_key"] == rows[1]["person_key"] != rows[2]["person_key"]


def test_the_keys_depend_on_a_secret_salt_that_is_private(friction, tmp_path):
    rec(friction, "ana@dimagi.com")
    salt = tmp_path / "state" / "friction-salt"
    assert stat.S_IMODE(salt.stat().st_mode) == 0o600
    assert stat.S_IMODE((tmp_path / "state" / "friction.jsonl").stat().st_mode) == 0o600
    key1 = json.loads((tmp_path / "state" / "friction.jsonl").read_text())["person_key"]
    salt.write_text("00" * 32)
    assert F.key("person", "ana@dimagi.com") != key1


def test_each_agent_keeps_its_own_records_and_salt(friction, tmp_path, monkeypatch):
    monkeypatch.delenv("CANOPY_COACH_HOME")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    rec(friction, "ana@dimagi.com")
    monkeypatch.setenv("CANOPY_AGENT", "otherbot")
    rec(friction, "ana@dimagi.com")
    base = tmp_path / "home" / ".canopy" / "coach"
    for agent in ("coachbot", "otherbot"):
        assert len((base / agent / "friction.jsonl").read_text().splitlines()) == 1
        assert (base / agent / "friction-salt").exists()
    assert (base / "coachbot" / "friction-salt").read_text() != (base / "otherbot" / "friction-salt").read_text()


@pytest.mark.parametrize("bad", [
    "She wrote: please fix the thing from yesterday, see ana@dimagi.com",           # an address
    "See https://canopy.dimagi.com/w/dimagi/sessions/abc for what happened",         # a link
    "Session c9ffe780-9d68-41f4-87f6-3b5958c58e79 stalled before the first message",  # an id
    "The token " + "sk_" + "live_" + "abcdefghijklmnopqrstuvwxyz" + " was pasted into the chat",          # a secret
    "Call 5551234567 about the runner problem they had earlier",                      # digits
    "People run `rm -rf` when the runner will not start up for them",                 # a command
    "ana.example had trouble with the runner pairing page again today",               # the person's name
    "too short",
    "x" * 201,
])
def test_a_pattern_that_carries_a_person_a_link_an_id_or_a_command_is_refused(friction, bad):
    with pytest.raises(SystemExit, match="REFUSED"):
        rec(friction, "ana.example@dimagi.com", pattern=bad)


def test_ids_are_slugs_not_text(friction):
    for kw in ({"pid": "Dispatch Has No Memory"}, {"pid": "x"}):
        with pytest.raises(SystemExit, match="REFUSED"):
            rec(friction, "ana@dimagi.com", **kw)
    with pytest.raises(SystemExit, match="REFUSED"):
        friction("record", "--type", "knowledge-gap", "--pattern-id", "dispatch-memory", "--pattern", PATTERN,
                 "--area", "dispatch", "--person", "ana@dimagi.com", "--concept", "not an id")
    with pytest.raises(SystemExit, match="REFUSED"):
        rec(friction, "ana@dimagi.com", refs=["a quote of what she said"])


def test_only_the_person_or_the_pass_records_for_a_person(friction):
    with pytest.raises(SystemExit, match="REFUSED"):
        rec(friction, "ana@dimagi.com", env=envelope("user", "bo@dimagi.com"))
    rec(friction, "ana@dimagi.com", env=envelope("user", "ana@dimagi.com"))
    rec(friction, "me", pid="again-my-own-pattern", env=envelope("user", "ana@dimagi.com"))


# ---- the report -----------------------------------------------------------------------------------

def test_a_pattern_needs_three_different_people_not_three_records(friction, capsys):
    for _ in range(5):
        rec(friction, "ana@dimagi.com")
    rec(friction, "bo@dimagi.com")
    friction("report")
    assert "Nothing has reached the threshold" in capsys.readouterr().out
    rec(friction, "cy@dimagi.com")
    friction("report")
    assert "## dispatch-has-no-memory (knowledge-gap): 3 people, 7 records" in capsys.readouterr().out


def test_the_threshold_cannot_be_lowered(friction):
    with pytest.raises(SystemExit, match="below 3"):
        friction("report", "--min-people", "2")


def test_the_report_names_nobody_and_is_a_draft_for_a_human(friction, capsys):
    for who in ("ana@dimagi.com", "bo@dimagi.com", "cy@dimagi.com"):
        rec(friction, who, typ="system-defect", pid="refusal-names-no-next-step",
            pattern="A refusal message names no next step for the person", refs=["c9ffe780-9d68:41"])
    capsys.readouterr()
    friction("report")
    out = capsys.readouterr().out
    assert out.startswith("DRAFT FOR A HUMAN. coachbot does not file, push or open anything")
    assert "Issue draft:" in out and "Seen by 3 different people" in out
    for forbidden in ("ana", "bo@", "cy@", "dimagi.com", "c9ffe780", "Trellis"):
        assert forbidden not in out
    assert "config/gating.json" in out and "never a change coachbot makes" in out


def test_a_session_mistake_is_counted_never_proposed_as_a_ticket(friction, capsys):
    for who in ("ana@dimagi.com", "bo@dimagi.com", "cy@dimagi.com"):
        rec(friction, who, typ="session-mistake", pid="secrets-pasted-in-chat",
            pattern="People paste a secret into a chat instead of using the vault")
    capsys.readouterr()
    friction("report")
    out = capsys.readouterr().out
    assert "secrets-pasted-in-chat (session-mistake): 3 people" in out
    assert "none to file" in out and "Issue draft" not in out


def test_only_owner_admins_or_the_pass_get_the_report(friction):
    with pytest.raises(SystemExit, match="REFUSED"):
        friction("report", env=envelope("user", "ana@dimagi.com"))
    with pytest.raises(SystemExit, match="REFUSED"):
        friction("report", env={})
    friction("report", env=envelope("user", "jj@dimagi.com", "owner"))


def test_patterns_lists_ids_and_counts_only(friction, capsys):
    rec(friction, "ana@dimagi.com")
    rec(friction, "bo@dimagi.com")
    capsys.readouterr()
    friction("patterns")
    assert json.loads(capsys.readouterr().out) == {"dispatch-has-no-memory": {"type": "knowledge-gap", "people": 2}}


def test_forget_deletes_one_person_s_records_and_only_theirs(friction, capsys, tmp_path):
    rec(friction, "ana@dimagi.com")
    rec(friction, "ana@dimagi.com", pid="another-pattern-here")
    rec(friction, "bo@dimagi.com")
    capsys.readouterr()
    friction("forget", "--person", "me", env=envelope("user", "ana@dimagi.com"))
    assert json.loads(capsys.readouterr().out) == {"forgotten": True, "records_deleted": 2}
    assert len((tmp_path / "state" / "friction.jsonl").read_text().splitlines()) == 1


def test_a_corrupt_file_is_not_overwritten(friction, tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "friction.jsonl").write_text("{broken\n")
    with pytest.raises(SystemExit, match="not touching"):
        rec(friction, "ana@dimagi.com")


# ---- it cannot act --------------------------------------------------------------------------------

WRITES = re.compile(
    r"\bgh\s+(?:pr|issue|release|workflow|repo|label|gist)\b"
    r"|\bgit\s+(?:push|commit|remote\s+add|tag|merge|rebase)\b"
    r"|\bcanopy\s+(?:task|tasks|issue)s?\s+(?:create|add)\b"
    r"|\bpost_project_update|\bcreate_task|\bupsert_issue|\bcreate_issue|\bpropose_task\b"
    r"|api\.github\.com")


def test_the_friction_module_has_no_way_of_its_own_to_reach_github_or_the_network():
    # Its one call out, the id-only fact, goes through coach_canopy (tests/test_coach_canopy.py).
    src = Path(F.__file__).read_text()
    code = "\n".join(line for line in src.splitlines() if not line.lstrip().startswith("#"))
    for banned in ("subprocess", "urllib", "requests", "socket", "http.client", "os.system", "os.exec",
                   "os.popen", "webbrowser", "smtplib", "canopy_web"):
        assert banned not in code, banned
    imported = set(re.findall(r"^from orchestrator import (\w+)", src, re.M))
    assert imported == {"coach_canopy", "coach_ledger", "coach_sessions"}


def test_no_coaching_module_names_a_command_that_writes_to_github_or_files_a_ticket():
    from orchestrator import coach_canopy, coach_cli
    for mod in (F, L, S, coach_canopy, coach_cli):
        text = Path(mod.__file__).read_text()
        for m in WRITES.finditer(text):
            line = text[:m.start()].count("\n") + 1
            ctx = text.splitlines()[line - 1]
            # prose that FORBIDS the act is allowed; a command is not
            assert re.search(r"\b(not|never|no|cannot)\b", ctx, re.I), f"{mod.__name__}:{line}: {m.group(0)!r}"
