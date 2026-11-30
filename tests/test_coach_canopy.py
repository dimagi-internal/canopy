"""`canopy coach` against a stand-in canopy-web over real HTTP: the coach acts as the session's agent,
facts are best-effort and absent from a dry run, and the ledger's backup survives a box change,
overlapping copies and a dead network. The stand-in keeps canopy-web's contract: versioned writes,
409 on a stale one."""
import inspect
import json
import os
import re
import subprocess
import sys
import threading
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from orchestrator import canopy_web, coach_canopy as C, coach_ledger as L, coach_sessions as S
from tests.coach_helpers import AGENT, agent_repo, envelope, invoke, out, scrub

TODAY = date(2026, 11, 4)
ANA, BO = "ana@dimagi.com", "bo@dimagi.com"
REF = "c9ffe780-9d68:41"
PATTERN = "People expect a dispatched agent to remember what the last run did"
STATE = f"/api/agents/{AGENT}/state-document"


class Canopy:
    """What the coach sees of canopy-web."""

    def __init__(self):
        self.version, self.document = 0, None
        self.facts, self.calls, self.tokens = [], [], []
        self.people = [{"user_id": 7, "email": ANA}, {"user_id": 8, "email": BO}]
        self.refuse = {}          # (method, path) -> status

    def handle(self, method, path, body, token):
        self.calls.append((method, path))
        self.tokens.append(token)
        if (method, path) in self.refuse:
            return self.refuse[(method, path)], {"detail": "refused"}
        if path == "/api/coaching/facts/":
            self.facts.append(body)
            return 200, {"recorded": True}
        if path.endswith("/granted-to-me/"):
            return 200, {"people": self.people}
        if path != STATE:
            return 404, {"detail": "no such route"}
        if method == "GET":
            return 200, {"version": self.version, "document": self.document, "updated_at": None}
        if body["expected_version"] != self.version:
            return 409, {"current_version": self.version}
        self.version, self.document = self.version + 1, body["document"]
        return 200, {"version": self.version, "updated_at": "2026-11-04T00:00:00Z"}

    @property
    def writes(self):
        return [c for c in self.calls if c[0] == "PUT"]


@pytest.fixture
def canopy(monkeypatch, tmp_path):
    scrub(monkeypatch, tmp_path)
    state = Canopy()

    class Handler(BaseHTTPRequestHandler):
        def _serve(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length)) if length else None
            status, payload = state.handle(self.command, self.path, body, self.headers.get("Authorization"))
            raw = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        do_GET = do_PUT = do_POST = _serve

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state.url = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setenv("CANOPY_WEB_API_URL", state.url)
    # The turn's own login, as a cloud runner exports it; canopy_web.resolve_token answers with it.
    monkeypatch.setenv("CANOPY_WEB_PAT", "turn-login")
    yield state
    server.shutdown()
    server.server_close()


@pytest.fixture
def ledger(tmp_path, monkeypatch, canopy):
    monkeypatch.setenv("CANOPY_COACH_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(L, "today", lambda: TODAY)
    monkeypatch.setattr(S, "envelope", lambda: {"who": {"kind": "system"}, "relationship": "member"})
    agent_repo(monkeypatch, tmp_path, dry_run=False)
    return lambda *args: invoke("ledger", *args)


@pytest.fixture
def friction(tmp_path, monkeypatch, canopy):
    monkeypatch.setenv("CANOPY_COACH_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(S, "envelope", lambda: {"who": {"kind": "system"}, "relationship": "member"})
    agent_repo(monkeypatch, tmp_path, dry_run=False)
    return lambda *args: invoke("friction", *args)


def note(run, who=ANA, *extra):
    return run("record-note", "--person", who, "--type", "retrospective", "--habit", "H3", "--ref", REF, *extra)


def wipe_box(tmp_path):
    for p in (tmp_path / "state").iterdir():
        p.unlink()


# ---- identity: the session's agent, through canopy's own rule ------------------------------------

def test_the_coach_signs_in_as_the_turns_login_and_names_its_own_state_document(ledger, canopy, capsys):
    note(ledger)
    assert set(canopy.tokens) == {"Bearer turn-login"}
    assert ("PUT", STATE) in canopy.calls


def _code(mod):
    """A module's source without its docstrings and comments: what it does, not what it says."""
    import ast
    tree = ast.parse(Path(mod.__file__).read_text())
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if isinstance(body, list) and body and isinstance(body[0], ast.Expr) \
                and isinstance(getattr(body[0], "value", None), ast.Constant) and isinstance(body[0].value.value, str):
            body[0].value.value = ""
    return ast.unparse(tree)


def test_the_token_is_canopys_strict_answer_asked_once(monkeypatch, tmp_path):
    scrub(monkeypatch, tmp_path)
    asked = []
    monkeypatch.setattr(canopy_web, "resolve_token",
                        lambda token, agent_strict=False: asked.append(agent_strict) or "tok")
    assert C.agent_token() == C.agent_token() == "tok"
    assert asked == [True]


def test_a_refusal_is_final_and_never_the_operators_token(monkeypatch, tmp_path):
    scrub(monkeypatch, tmp_path)
    asked = []

    def refuse(token, agent_strict=False):
        asked.append(1)
        raise canopy_web.AgentIdentityError("canopy-web gives this turn no canopy login")
    monkeypatch.setattr(canopy_web, "resolve_token", refuse)
    for _ in range(2):
        with pytest.raises(C.NoIdentity, match="no canopy login"):
            C.agent_token()
    assert asked == [1]


def test_no_agent_is_no_identity_and_no_route(monkeypatch, tmp_path):
    scrub(monkeypatch, tmp_path, agent="")
    monkeypatch.setattr(canopy_web, "agent_context_slug", lambda: "")
    with pytest.raises(C.NoIdentity, match="no agent"):
        C.agent_token()
    assert C.read_state() == (C.UNREACHED, None)


def test_identity_has_no_stored_pat_fallback_of_its_own():
    code = _code(C)
    assert "resolve_token(None, agent_strict=True)" in code
    for banned in ("CANOPY_WEB_PAT", ".env", "workbench-token", "TOKEN_FILE", "subprocess"):
        assert banned not in code, banned


# ---- facts ----------------------------------------------------------------------------------------

def test_a_note_and_a_reply_become_id_only_facts(ledger, canopy, capsys):
    note(ledger)
    note_id = out(capsys)["id"]
    assert canopy.facts == [{"kind": "coaching.note_sent", "ref": note_id, "person_id": 7,
                             "note_type": "retrospective"}]
    ledger("reply", "--person", ANA, "--note", note_id, "--status", "pause")
    assert canopy.facts[-1] == {"kind": "coaching.reply", "ref": note_id, "person_id": 7, "reply": "pause"}


def test_a_finding_names_no_person_and_no_words(friction, canopy, capsys):
    friction("record", "--type", "system-defect", "--pattern-id", "dispatch-has-no-memory", "--pattern", PATTERN,
             "--area", "dispatch", "--person", ANA, "--ref", REF)
    fid = out(capsys)["id"]
    assert canopy.facts == [{"kind": "coaching.finding_routed", "ref": fid, "finding_type": "system-defect"}]
    assert ("GET", "/api/people/session-reviewers/granted-to-me/") not in canopy.calls


@pytest.mark.parametrize("status", [403, 404, 422, 500, 503])
def test_a_refused_fact_blocks_nothing(ledger, canopy, capsys, status):
    canopy.refuse[("POST", "/api/coaching/facts/")] = status
    assert note(ledger) == 0
    assert out(capsys)["backup"] == "pushed"
    assert len(L.load()["people"][ANA]["notes"]) == 1


def test_a_dead_network_blocks_no_note(ledger, monkeypatch, capsys):
    note(ledger)
    capsys.readouterr()
    monkeypatch.setenv("CANOPY_WEB_API_URL", "http://127.0.0.1:9")     # nothing listens
    assert ledger("record-note", "--person", BO, "--type", "status", "--reason", "nothing_to_flag") == 0
    assert out(capsys)["backup"] == "pending"
    assert BO in L.load()["people"]


def test_no_login_on_the_box_blocks_no_note(ledger, canopy, monkeypatch, capsys):
    note(ledger)
    capsys.readouterr()
    C.reset_identity()
    monkeypatch.delenv("CANOPY_WEB_PAT")
    monkeypatch.setattr(canopy_web, "_slug_env_pat", lambda slug: "")
    monkeypatch.setattr(canopy_web, "_agent_env_pat", lambda start=None: "")
    assert ledger("record-note", "--person", BO, "--type", "status", "--reason", "nothing_to_flag") == 0
    assert out(capsys)["backup"] == "pending"


def test_someone_with_no_grant_gets_a_note_but_no_fact(ledger, canopy):
    canopy.people = []
    assert note(ledger) == 0
    assert canopy.facts == []


def test_the_flag_tells_canopy_nothing(ledger, canopy):
    note(ledger, ANA, "--dry-run")
    assert canopy.facts == [] and not [c for c in canopy.calls if c[1] == "/api/coaching/facts/"]


def test_the_config_tells_canopy_nothing_even_without_the_flag(ledger, canopy, monkeypatch, tmp_path, capsys):
    note(ledger)
    note_id = out(capsys)["id"]
    canopy.facts.clear()
    agent_repo(monkeypatch, tmp_path, dry_run=True)
    note(ledger)
    assert out(capsys)["dry_run"] is True
    ledger("reply", "--person", ANA, "--note", note_id, "--status", "useful")
    assert canopy.facts == []


def test_with_no_config_at_all_a_new_coach_tells_canopy_nothing(ledger, canopy, monkeypatch, capsys):
    monkeypatch.delenv("CANOPY_AGENT_REPO")
    note(ledger)
    assert out(capsys)["dry_run"] is True and canopy.calls == []


def test_a_persons_own_word_still_lands_under_the_hold(ledger, canopy, monkeypatch, tmp_path, capsys):
    note(ledger)
    note_id = out(capsys)["id"]
    agent_repo(monkeypatch, tmp_path, dry_run=True)
    ledger("reply", "--person", ANA, "--note", note_id, "--status", "pause")
    assert out(capsys)["backup"] == "pushed"
    assert canopy.document["people"][ANA]["paused_until"] == "2026-12-02"
    ledger("forget", "--person", ANA)
    assert ANA not in canopy.document["people"]


def test_the_env_tells_canopy_nothing(ledger, canopy, monkeypatch):
    monkeypatch.setenv("CANOPY_COACH_DRY_RUN", "1")
    note(ledger)
    assert not [c for c in canopy.calls if c[1] == "/api/coaching/facts/"]


def test_friction_dry_runs_tell_canopy_nothing_and_keep_nothing(friction, canopy, monkeypatch, tmp_path, capsys):
    args = ("record", "--type", "knowledge-gap", "--pattern-id", "dispatch-has-no-memory", "--pattern", PATTERN,
            "--area", "dispatch", "--person", ANA)
    friction(*args, "--dry-run")
    assert out(capsys)["would_record"]["pattern_id"] == "dispatch-has-no-memory"
    agent_repo(monkeypatch, tmp_path, dry_run=True)
    friction(*args)
    assert out(capsys)["dry_run"] is True
    assert canopy.facts == [] and not (tmp_path / "state").exists()


def test_a_friction_dry_run_still_refuses_what_a_real_one_would(friction, monkeypatch, tmp_path):
    agent_repo(monkeypatch, tmp_path, dry_run=True)
    with pytest.raises(SystemExit):
        friction("record", "--type", "knowledge-gap", "--pattern-id", "dispatch-has-no-memory", "--pattern",
                 "ana@dimagi.com pasted something odd here", "--area", "dispatch", "--person", ANA)


# ---- the hold, through the real CLI ---------------------------------------------------------------

TURN = "11111111-2222-3333-4444-555555555555"


def real_cli(tmp_path, canopy, *args, dry_run=True):
    """As a turn runs it: a separate `canopy coach` process, with the config, envelope and login a box
    would have."""
    repo = tmp_path / "proc-repo"
    (repo / "config").mkdir(parents=True, exist_ok=True)
    (repo / "config" / "coach.json").write_text(json.dumps({"dry_run": dry_run}))
    home = tmp_path / "home"
    caller = home / ".canopy" / "caller"
    caller.mkdir(parents=True, exist_ok=True)
    (caller / f"{TURN}.json").write_text(json.dumps({"turn_id": TURN, "who": {"kind": "system"},
                                                     "relationship": "member"}))
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home), "CANOPY_TURN_ID": TURN,
           "CANOPY_AGENT": AGENT, "CANOPY_WEB_PAT": "turn-login", "CANOPY_WEB_API_URL": canopy.url,
           "CANOPY_TURN_AGENT_TOKEN": "0", "CANOPY_AGENT_REPO": str(repo),
           "CANOPY_COACH_HOME": str(tmp_path / "box")}
    work = tmp_path / "proc-cwd"
    work.mkdir(exist_ok=True)
    return subprocess.run([sys.executable, "-c", "import sys; from orchestrator.cli import main; "
                           "sys.argv[0] = 'canopy'; main()", "coach", *args],
                          capture_output=True, text=True, env=env, cwd=work, timeout=120)


RECORD_NOTE = ("ledger", "record-note", "--person", ANA, "--type", "retrospective", "--habit", "H3", "--ref", REF)
RECORD_FINDING = ("friction", "record", "--type", "system-defect", "--pattern-id", "dispatch-has-no-memory",
                  "--pattern", PATTERN, "--area", "dispatch", "--person", ANA)


def snapshot(box):
    return {p.name: p.read_bytes() for p in box.iterdir()} if box.exists() else None


@pytest.mark.parametrize("flag", [(), ("--dry-run",)], ids=["no-flag", "flag"])
def test_the_hold_leaves_an_empty_box_empty_and_tells_canopy_nothing(canopy, tmp_path, flag):
    r = real_cli(tmp_path, canopy, *RECORD_NOTE, *flag)
    assert r.returncode == 0, r.stderr
    printed = json.loads(r.stdout)
    assert printed["dry_run"] is True and printed["would_record"]["refs"] == [REF]
    assert not (tmp_path / "box").exists()
    assert canopy.calls == []


def test_the_hold_leaves_an_existing_ledger_and_the_backup_untouched(canopy, tmp_path):
    """Even a change still waiting to be pushed stays waiting: `record-note` touches nothing at all."""
    r = real_cli(tmp_path, canopy, *RECORD_NOTE, dry_run=False)
    assert r.returncode == 0, r.stderr
    box = tmp_path / "box"
    marker = box / "ledger.json.backup"
    marker.write_text(json.dumps({**json.loads(marker.read_text()), "dirty": True}))
    before, document, version = snapshot(box), json.loads(json.dumps(canopy.document)), canopy.version
    canopy.calls.clear()
    canopy.facts.clear()
    r = real_cli(tmp_path, canopy, *RECORD_NOTE[:-1], "c9ffe780-9d68:99")
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["dry_run"] is True
    assert snapshot(box) == before
    assert canopy.calls == [] and canopy.document == document and canopy.version == version


def test_the_same_note_with_no_hold_does_write_push_and_tell(canopy, tmp_path):
    """So the two tests above can fail."""
    r = real_cli(tmp_path, canopy, *RECORD_NOTE, dry_run=False)
    assert json.loads(r.stdout)["backup"] == "pushed", r.stderr
    assert ANA in json.loads((tmp_path / "box" / "ledger.json").read_text())["people"]
    assert ANA in canopy.document["people"] and canopy.facts[0]["kind"] == "coaching.note_sent"


def test_the_hold_keeps_friction_from_writing_anything(canopy, tmp_path):
    r = real_cli(tmp_path, canopy, *RECORD_FINDING)
    assert r.returncode == 0, r.stderr
    would = json.loads(r.stdout)["would_record"]
    assert "person_key" not in would and "ref_keys" not in would
    assert not (tmp_path / "box").exists()       # no records, and no salt file either
    assert canopy.calls == []


def test_the_hold_leaves_existing_friction_records_untouched(canopy, tmp_path):
    r = real_cli(tmp_path, canopy, *RECORD_FINDING, dry_run=False)
    assert r.returncode == 0, r.stderr
    before = snapshot(tmp_path / "box")
    assert "friction.jsonl" in before and "friction-salt" in before
    canopy.calls.clear()
    real_cli(tmp_path, canopy, *RECORD_FINDING)
    assert snapshot(tmp_path / "box") == before and canopy.calls == []


def test_the_real_cli_refuses_with_no_agent(canopy, tmp_path):
    home = tmp_path / "home2"
    home.mkdir()
    r = subprocess.run([sys.executable, "-c", "import sys; from orchestrator.cli import main; "
                        "sys.argv[0] = 'canopy'; main()", "coach", "ledger", "message", "--reason",
                        "nothing_to_flag"],
                       capture_output=True, text=True, cwd=home, timeout=120,
                       env={"PATH": os.environ.get("PATH", ""), "HOME": str(home)})
    assert r.returncode == 1 and "works for no agent" in r.stderr


# ---- what the backup holds ------------------------------------------------------------------------

def test_the_backup_holds_ids_dates_and_closed_words_only(ledger, canopy, capsys):
    note(ledger, ANA, "--thread-id", "thread-123")
    note_id = out(capsys)["id"]
    ledger("reply", "--person", ANA, "--note", note_id, "--status", "wrong")
    person = canopy.document["people"][ANA]
    assert set(person) == {"notes", "paused_until", "suppressed"}
    assert set(person["notes"][0]) == {"id", "date", "type", "habits", "refs", "evidence_hash", "reply", "thread_id"}

    def leaves(v):
        if isinstance(v, dict):
            for k, x in v.items():
                yield k
                yield from leaves(x)
        elif isinstance(v, list):
            for x in v:
                yield from leaves(x)
        else:
            yield v
    # a sentence has spaces; no value in it does
    assert not [v for v in leaves(canopy.document) if isinstance(v, str) and " " in v]


def test_a_refused_quote_never_reaches_the_backup(ledger, canopy):
    with pytest.raises(SystemExit):
        ledger("record-note", "--person", ANA, "--type", "retrospective", "--ref", "they typed this in the chat:1")
    assert canopy.document is None and canopy.writes == []


# ---- a box change ---------------------------------------------------------------------------------

def test_every_write_is_pushed_and_a_new_box_pulls_it_back(ledger, canopy, capsys, tmp_path):
    note(ledger)
    note_id = out(capsys)["id"]
    ledger("reply", "--person", ANA, "--note", note_id, "--status", "pause")
    capsys.readouterr()
    assert canopy.version == 2
    wipe_box(tmp_path)
    ledger("due", "--person", ANA, "--readable", "3", "--new", "2")
    assert out(capsys) == {"action": "skip", "reason": "paused", "until": "2026-12-02"}
    assert L.load()["people"][ANA]["notes"][0]["id"] == note_id
    assert L.load_state() == {"version": 2, "dirty": False, "unreconciled": False}


def test_a_pause_is_not_forgotten_when_the_backup_cannot_be_read(ledger, canopy, capsys, tmp_path, monkeypatch):
    note(ledger)
    note_id = out(capsys)["id"]
    ledger("reply", "--person", ANA, "--note", note_id, "--status", "pause")
    capsys.readouterr()
    wipe_box(tmp_path)
    monkeypatch.setenv("CANOPY_WEB_API_URL", "http://127.0.0.1:9")
    ledger("due", "--person", ANA, "--readable", "3", "--new", "2")
    assert out(capsys)["reason"] == "backup_unreachable"
    ledger("gate", "--person", ANA)
    d = out(capsys)
    assert d["dispatch"] is False and d["reason"] == "backup_unreachable"
    monkeypatch.setenv("CANOPY_WEB_API_URL", canopy.url)
    ledger("due", "--person", ANA, "--readable", "3", "--new", "2")
    assert out(capsys)["reason"] == "paused"


def test_a_note_written_while_the_backup_was_unreadable_is_merged_not_lost(ledger, canopy, capsys, tmp_path,
                                                                           monkeypatch):
    note(ledger)
    note_id = out(capsys)["id"]
    ledger("reply", "--person", ANA, "--note", note_id, "--status", "pause")
    capsys.readouterr()
    wipe_box(tmp_path)
    monkeypatch.setenv("CANOPY_WEB_API_URL", "http://127.0.0.1:9")
    ledger("record-note", "--person", BO, "--type", "status", "--reason", "nothing_to_flag")
    assert out(capsys)["backup"] == "pending"
    monkeypatch.setenv("CANOPY_WEB_API_URL", canopy.url)
    ledger("due", "--person", ANA, "--readable", "3", "--new", "2")
    assert out(capsys)["reason"] == "paused"
    assert set(canopy.document["people"]) == {ANA, BO}


def test_a_fresh_start_with_no_backup_is_a_fresh_start(ledger, canopy, capsys):
    ledger("due", "--person", ANA, "--readable", "3", "--new", "2")
    assert out(capsys)["action"] == "coach"


def test_once_a_turn_knows_there_is_no_backup_a_turn_that_cannot_read_still_coaches(ledger, canopy, capsys):
    ledger("gate", "--person", ANA)
    capsys.readouterr()
    canopy.refuse[("GET", STATE)] = 403
    ledger("due", "--person", ANA, "--readable", "3", "--new", "2")
    assert out(capsys)["action"] == "coach"


def test_a_turn_that_cannot_read_on_a_box_with_no_file_skips(ledger, canopy, capsys):
    canopy.refuse[("GET", STATE)] = 403
    ledger("due", "--person", ANA, "--readable", "3", "--new", "2")
    assert out(capsys)["reason"] == "backup_unreachable"


def test_a_ledger_from_before_the_backup_is_sent_on_first_use(ledger, canopy, tmp_path):
    p = tmp_path / "state" / "ledger.json"
    p.parent.mkdir()
    p.write_text(json.dumps({"version": 1, "people": {ANA: {"notes": [], "paused_until": "2026-12-01",
                                                             "suppressed": {}}}}))
    ledger("gate", "--person", ANA)
    assert canopy.document["people"][ANA]["paused_until"] == "2026-12-01"


def test_a_local_file_is_never_overwritten_by_a_pull(ledger, canopy):
    note(ledger)
    canopy.document = {"version": 1, "people": {}}
    canopy.calls.clear()
    ledger("show", "--person", ANA)
    assert ANA in L.load()["people"] and ("GET", STATE) not in canopy.calls


# ---- forget and pause reach it --------------------------------------------------------------------

def test_forget_reaches_the_backup_and_says_so(ledger, canopy, capsys, tmp_path):
    note(ledger)
    capsys.readouterr()
    assert ANA in canopy.document["people"]
    ledger("forget", "--person", ANA)
    assert out(capsys) == {"forgotten": True, "notes_deleted": 1, "backup": "pushed"}
    assert ANA not in canopy.document["people"]
    wipe_box(tmp_path)
    ledger("show", "--person", ANA)
    assert out(capsys)["notes"] == []


def test_a_forget_the_backup_refused_is_retried_until_it_lands(ledger, canopy, capsys):
    note(ledger)
    capsys.readouterr()
    canopy.refuse[("PUT", STATE)] = 503
    ledger("forget", "--person", ANA)
    assert out(capsys)["backup"] == "pending"
    assert ANA in canopy.document["people"] and L.load_state()["dirty"] is True
    del canopy.refuse[("PUT", STATE)]
    ledger("gate", "--person", BO)      # any later command
    assert ANA not in canopy.document["people"] and L.load_state()["dirty"] is False


def test_a_pause_the_backup_refused_is_retried_and_says_so(ledger, canopy, capsys):
    note(ledger)
    note_id = out(capsys)["id"]
    canopy.refuse[("PUT", STATE)] = 403                 # a turn that is not allowed to write
    ledger("reply", "--person", ANA, "--note", note_id, "--status", "pause")
    assert out(capsys)["backup"] == "pending"
    del canopy.refuse[("PUT", STATE)]
    ledger("gate", "--person", BO)
    assert canopy.document["people"][ANA]["paused_until"] == "2026-12-02"


def test_a_colleagues_turn_that_cannot_read_leaves_the_conflict_for_a_later_turn(ledger, canopy, capsys):
    note(ledger)
    capsys.readouterr()
    canopy.version += 1                       # another copy moved on
    canopy.refuse[("GET", STATE)] = 403
    ledger("forget", "--person", ANA)
    assert out(capsys)["backup"] == "pending"
    del canopy.refuse[("GET", STATE)]
    ledger("gate", "--person", BO)
    assert ANA not in canopy.document["people"] and L.load_state()["dirty"] is False


# ---- overlapping copies ---------------------------------------------------------------------------

def test_a_conflict_merges_and_loses_nobodys_note(ledger, canopy, capsys):
    note(ledger)
    capsys.readouterr()
    other = json.loads(json.dumps(canopy.document))
    other["people"][BO] = {"notes": [{"id": "n-bbbbbbbb", "date": "2026-11-03", "type": "status", "habits": [],
                                      "refs": [], "evidence_hash": "x", "reply": "none", "thread_id": ""}],
                           "paused_until": "2026-12-09", "suppressed": {}}
    canopy.document, canopy.version = other, canopy.version + 1
    ledger("record-note", "--person", ANA, "--type", "status", "--reason", "nothing_to_flag")
    assert out(capsys)["backup"] == "pushed"
    assert canopy.document["people"][BO]["paused_until"] == "2026-12-09"
    assert len(canopy.document["people"][ANA]["notes"]) == 2
    assert L.load()["people"][BO]["paused_until"] == "2026-12-09"


def test_merging_keeps_the_quiet_choice():
    n = {"id": "n-1", "date": "2026-11-01", "type": "status", "reply": "none"}
    local = {"people": {ANA: {"notes": [n], "paused_until": None, "suppressed": {}}}}
    remote = {"people": {ANA: {"notes": [{**n, "reply": "pause"}], "paused_until": "2026-12-01",
                               "suppressed": {"H3": {"status": "wrong", "on": "2026-11-01"}}}}}
    merged = L.merge(local, remote)["people"][ANA]
    assert merged["paused_until"] == "2026-12-01" and merged["notes"][0]["reply"] == "pause"
    assert merged["suppressed"]["H3"]["status"] == "wrong"


def test_a_stale_copy_cannot_bring_a_forgotten_person_back():
    stale = {"people": {ANA: {"notes": [{"id": "n-1", "date": "2026-11-01", "reply": "none"}],
                              "paused_until": None, "suppressed": {}}}}
    forgot = {"people": {}, "forgotten": {L.forgotten_key(ANA): "2026-11-02"}}
    assert ANA not in L.merge(forgot, stale)["people"]
    assert ANA not in L.merge(stale, forgot)["people"]
    later = {"people": {ANA: {"notes": [{"id": "n-2", "date": "2026-11-03", "reply": "none"}],
                              "paused_until": None, "suppressed": {}}}}
    assert [n["id"] for n in L.merge(forgot, later)["people"][ANA]["notes"]] == ["n-2"]


def test_forget_keeps_only_a_hash_of_the_address(ledger, canopy):
    note(ledger)
    ledger("forget", "--person", ANA)
    assert ANA not in json.dumps(canopy.document)
    assert re.fullmatch(r"sha256:[0-9a-f]{24}", next(iter(canopy.document["forgotten"])))


def test_the_backup_marker_is_private(ledger, canopy, tmp_path):
    note(ledger)
    assert (tmp_path / "state" / "ledger.json.backup").stat().st_mode & 0o777 == 0o600


# ---- its reach ------------------------------------------------------------------------------------

def test_the_client_refuses_any_other_route(monkeypatch, tmp_path):
    scrub(monkeypatch, tmp_path)
    for method, path in (("GET", "/api/canopy-sessions/"), ("POST", "/api/mail/send/x"),
                         ("DELETE", STATE), ("GET", "/api/agents/trellis/state-document")):
        with pytest.raises(ValueError):
            C._call(method, path)


def test_the_client_has_one_way_out_and_it_is_not_github():
    code = _code(C)
    for banned in ("subprocess", "socket", "urllib", "os.system", "os.exec", "os.popen", "api.github",
                   "smtplib", "webbrowser"):
        assert banned not in code, banned
    assert "canopy_web.timed_transport(TIMEOUT_SECONDS)" in code


def test_the_fact_helpers_have_no_text_parameter():
    for fn, params in ((C.note_sent, ["email", "note_id", "note_type"]),
                       (C.reply, ["email", "note_id", "status"]),
                       (C.finding_routed, ["finding_id", "finding_type"])):
        assert list(inspect.signature(fn).parameters) == params
