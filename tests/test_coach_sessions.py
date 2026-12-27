"""`canopy coach` reads: who may read whose sessions (canopy-web enforces the coaching grant itself),
the caller envelope comes from canopy's file for this turn and never from a variable, a read is a
whole session, and the step-up path reads only the asker's own sessions through act-as."""
import json

import click
import pytest

from orchestrator import act_as_cli, coach_canopy, coach_cli, coach_sessions as S, provenance
from tests.coach_helpers import envelope as _env_sys, invoke, scrub


def _env(kind="user", email="ana@dimagi.com", relationship="member"):
    return _env_sys(kind, email, relationship)


@pytest.fixture(autouse=True)
def session(monkeypatch, tmp_path):
    scrub(monkeypatch, tmp_path)


@pytest.mark.parametrize("env,person,ok", [
    (_env(email="ana@dimagi.com"), "ana@dimagi.com", True),          # about themselves
    (_env(email="ANA@dimagi.com"), "ana@dimagi.com", True),          # case-insensitive
    (_env(email="bo@dimagi.com"), "ana@dimagi.com", False),          # a colleague asking
    (_env(relationship="owner", email="jj@dimagi.com"), "ana@dimagi.com", True),  # coaching pass
    (_env(relationship="admin", email="jj@dimagi.com"), "ana@dimagi.com", True),
    (_env(kind="system", email=""), "ana@dimagi.com", True),         # the schedule
    ({}, "ana@dimagi.com", False),                                   # nobody established
])
def test_only_the_person_or_the_coaching_pass_may_read(monkeypatch, env, person, ok):
    monkeypatch.setattr(S, "envelope", lambda: env)
    if ok:
        S.may_read(person)
    else:
        with pytest.raises(SystemExit, match="REFUSED.*coachbot's owner/admins"):
            S.may_read(person)


def test_a_person_without_a_grant_is_refused_even_for_the_owner(monkeypatch):
    monkeypatch.setattr(S, "coachees", lambda: [{"email": "ana@dimagi.com", "user_id": 3}])
    assert S.coachee("ANA@dimagi.com")["user_id"] == 3
    with pytest.raises(SystemExit, match="no live coaching grant to coachbot"):
        S.coachee("bo@dimagi.com")


def test_list_and_read_go_through_the_grant_and_the_agents_own_login(monkeypatch, capsys):
    monkeypatch.setattr(S, "envelope", lambda: _env(relationship="owner", email="jj@dimagi.com"))
    monkeypatch.setattr(coach_canopy, "agent_token", lambda: "agent-login")
    seen = []

    def call(method, path, body=None, *, token=None, **kw):
        seen.append((method, path, token))
        if path.endswith("/granted-to-me/"):
            return {"people": [{"email": "ana@dimagi.com", "user_id": 3}]}
        if path.startswith("/api/canopy-sessions/?"):
            return [{"id": "s1", "title": "t", "secret": "x"}]
        return {"id": "s1", "has_more_before": False}
    monkeypatch.setattr(S.canopy_web, "call", call)
    invoke("list", "--person", "ana@dimagi.com", "--since", "2026-10-01")
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["id"] == "s1" and "secret" not in rows[0]
    assert "of_user=3" in seen[1][1] and "since=2026-10-01" in seen[1][1]
    assert {t for _, _, t in seen} == {"agent-login"}
    invoke("read", "s1", "--person", "ana@dimagi.com")
    assert json.loads(capsys.readouterr().out)["id"] == "s1"
    assert seen[-1][1] == "/api/canopy-sessions/s1?full=true"
    with pytest.raises(SystemExit, match="not one of ana@dimagi.com's sessions coachbot may read"):
        invoke("read", "other", "--person", "ana@dimagi.com")


def _direct_canopy(monkeypatch, *, truncated=False):
    """canopy-web with one canopy session and one included direct session for user 3."""
    monkeypatch.setattr(S, "envelope", lambda: _env(relationship="owner", email="jj@dimagi.com"))
    monkeypatch.setattr(coach_canopy, "agent_token", lambda: "agent-login")
    seen = []

    def call(method, path, body=None, *, token=None, **kw):
        seen.append((method, path, token))
        if path.endswith("/granted-to-me/"):
            return {"people": [{"email": "ana@dimagi.com", "user_id": 3}]}
        if path.startswith("/api/canopy-sessions/?"):
            return [{"id": "s1", "title": "old", "created_at": "2026-10-01T09:00:00Z",
                     "last_activity_at": "2026-10-02T09:00:00Z", "agent": "ada"}]
        if path == "/api/people/session-reviewers/granted-to-me/3/direct-sessions/":
            return {"sessions": [{"turn_id": "t-direct", "agent": "ada", "agent_name": "Ada", "workspace": "w",
                                  "started_at": "2026-10-05T09:00:00Z", "last_activity_at": "2026-10-05T10:00:00Z",
                                  "status": "succeeded", "title": "fix a bug", "folder": "repo", "part": 1,
                                  "parts": 1, "included": True}]}
        if path == "/api/harness/turns/t-direct/messages":
            return {"messages": [{"turn_index": 0, "role": "user", "content": {}, "plaintext": "hi"}],
                    "truncated": truncated}
        if path.startswith("/api/canopy-sessions/s1"):
            return {"id": "s1", "has_more_before": False}
        pytest.fail(f"unexpected call {method} {path}")
    monkeypatch.setattr(S.canopy_web, "call", call)
    return seen


def test_list_merges_included_direct_sessions_marked_by_kind(monkeypatch, capsys):
    seen = _direct_canopy(monkeypatch)
    invoke("list", "--person", "ana@dimagi.com")
    rows = json.loads(capsys.readouterr().out)
    assert [(r["kind"], r["id"]) for r in rows] == [("direct", "t-direct"), ("session", "s1")]
    assert set(coach_cli.LIST_KEYS) <= set(rows[1]) and set(coach_cli.LIST_KEYS) <= set(rows[0])
    assert rows[0]["title"] == "fix a bug" and rows[0]["created_at"] == "2026-10-05T09:00:00Z"
    assert rows[0]["agent"] == "ada" and rows[0]["last_activity_at"] == "2026-10-05T10:00:00Z"
    assert {t for _, _, t in seen} == {"agent-login"}
    invoke("list", "--person", "ana@dimagi.com", "--since", "2026-10-06")     # the direct one is older
    assert [r["kind"] for r in json.loads(capsys.readouterr().out)] == ["session"]
    invoke("list", "--person", "ana@dimagi.com", "--limit", "1")
    assert [r["id"] for r in json.loads(capsys.readouterr().out)] == ["t-direct"]


def test_read_of_an_included_direct_session_goes_through_its_messages(monkeypatch, capsys):
    seen = _direct_canopy(monkeypatch)
    invoke("read", "t-direct", "--person", "ana@dimagi.com")
    doc = json.loads(capsys.readouterr().out)
    assert doc["kind"] == "direct" and doc["id"] == "t-direct" and doc["truncated"] is False
    assert doc["messages"][0]["plaintext"] == "hi"
    assert seen[-1][1] == "/api/harness/turns/t-direct/messages"
    invoke("read", "s1", "--person", "ana@dimagi.com")
    assert json.loads(capsys.readouterr().out)["kind"] == "session"


def test_a_turn_id_not_on_the_coachs_list_is_never_read(monkeypatch):
    seen = _direct_canopy(monkeypatch)
    with pytest.raises(SystemExit, match="not one of ana@dimagi.com's sessions coachbot may read"):
        invoke("read", "t-someone-else", "--person", "ana@dimagi.com")
    assert not any("/api/harness/" in p for _, p, _ in seen)


def test_a_cut_short_direct_transcript_is_refused(monkeypatch):
    _direct_canopy(monkeypatch, truncated=True)
    with pytest.raises(SystemExit, match="partial transcript"):
        invoke("read", "t-direct", "--person", "ana@dimagi.com")


def test_a_colleague_cannot_list_someone_elses_sessions(monkeypatch):
    monkeypatch.setattr(S, "envelope", lambda: _env(email="bo@dimagi.com"))
    monkeypatch.setattr(S, "_call", lambda *a: pytest.fail("no call before the check"))
    with pytest.raises(SystemExit, match="REFUSED"):
        invoke("list", "--person", "ana@dimagi.com")


def test_channel_sessions_are_the_sweeps_not_a_colleagues(monkeypatch):
    monkeypatch.setattr(S, "envelope", lambda: _env(email="bo@dimagi.com"))
    with pytest.raises(SystemExit, match="REFUSED"):
        S.may_review_channel()
    monkeypatch.setattr(S, "envelope", lambda: _env(relationship="owner", email="jj@dimagi.com"))
    S.may_review_channel()
    monkeypatch.setattr(S, "envelope", lambda: _env(kind="system", email=""))
    S.may_review_channel()


def test_channel_read_is_limited_to_what_canopy_lists(monkeypatch, capsys):
    monkeypatch.setattr(S, "envelope", lambda: _env(relationship="owner", email="jj@dimagi.com"))
    monkeypatch.setattr(S, "_call", lambda m, p: [{"id": "s1", "title": "t"}] if "slack_channel=C1" in p else {})
    invoke("channel", "list", "--channel", "C1")
    assert '"s1"' in capsys.readouterr().out
    with pytest.raises(SystemExit, match="not one of the sessions"):
        invoke("channel", "read", "other", "--channel", "C1")


def test_step_up_reads_are_the_askers_own(monkeypatch):
    monkeypatch.setattr(S, "envelope", lambda: _env(email="jeremy@dimagi.com"))
    assert S.may_act_as_asker() == "jeremy@dimagi.com"
    monkeypatch.setattr(S, "envelope", lambda: _env(kind="system", email=""))
    with pytest.raises(SystemExit, match="no verified person"):
        S.may_act_as_asker()
    with pytest.raises(SystemExit, match="sessions only"):
        S.act_as_get("/api/me/")


def test_mine_goes_through_act_as_get_and_only_to_session_paths(monkeypatch, capsys):
    monkeypatch.setattr(S, "envelope", lambda: _env(email="jeremy@dimagi.com"))
    seen = []

    def get_as_person(path, workspace=None):
        seen.append(path)
        return [{"id": "s1", "title": "t"}] if "?" in path else {"id": "s1", "has_more_before": False}
    monkeypatch.setattr(act_as_cli, "get_as_person", get_as_person)
    invoke("mine", "list", "--since", "2026-10-01")
    assert "since=2026-10-01" in seen[0] and '"s1"' in capsys.readouterr().out
    invoke("mine", "read", "s1")
    assert seen[-1] == "/api/canopy-sessions/s1?full=true"
    assert all(p.startswith("/api/canopy-sessions/") for p in seen)
    with pytest.raises(SystemExit, match="not in your recent"):
        invoke("mine", "read", "other")


def test_mine_without_an_approved_grant_is_refused_with_act_as_s_reason(monkeypatch):
    monkeypatch.setattr(S, "envelope", lambda: _env(email="jeremy@dimagi.com"))
    monkeypatch.setattr(act_as_cli, "read_grant", lambda key: None)
    monkeypatch.setattr(act_as_cli, "_recover", lambda key: None)
    monkeypatch.setattr(act_as_cli, "grant_key", lambda: "k")
    with pytest.raises(SystemExit, match="REFUSED — no live act-as grant"):
        invoke("mine", "list")


def test_get_as_person_is_what_act_as_get_prints(monkeypatch, capsys):
    monkeypatch.setattr(act_as_cli, "_held_token", lambda: ("k", {"token": "t", "scope": "read",
                                                                   "base_url": "http://x"}))
    monkeypatch.setattr(act_as_cli, "TRANSPORT", lambda m, u, h, b: (200, '[{"id": "s1"}]'))
    assert act_as_cli.get_as_person("/api/canopy-sessions/") == [{"id": "s1"}]
    act_as_cli.get_cmd.main(["/api/canopy-sessions/"], standalone_mode=False)
    assert json.loads(capsys.readouterr().out) == [{"id": "s1"}]


def test_a_read_asks_for_the_whole_session_and_refuses_a_partial_one():
    """canopy-web returns only the last 60 messages unless full=true."""
    seen = []
    S.whole(lambda p: seen.append(p) or {"id": "s", "has_more_before": False}, "s")
    assert seen == ["/api/canopy-sessions/s?full=true"]
    with pytest.raises(SystemExit, match="partial transcript"):
        S.whole(lambda p: {"id": "s", "has_more_before": True}, "s")


def test_coachees_lists_everyone_only_for_the_privileged(monkeypatch, capsys):
    monkeypatch.setattr(S, "coachees", lambda: [{"email": "ana@dimagi.com", "user_id": 3, "display_name": "A",
                                                 "granted_at": "2026-10-01"}])
    monkeypatch.setattr(S, "envelope", lambda: _env(relationship="owner", email="jj@dimagi.com"))
    invoke("coachees")
    assert json.loads(capsys.readouterr().out) == [{"email": "ana@dimagi.com", "display_name": "A",
                                                    "granted_at": "2026-10-01"}]
    invoke("coachees", "--me")
    assert json.loads(capsys.readouterr().out) == {"email": "jj@dimagi.com", "coaching": False}
    monkeypatch.setattr(S, "envelope", lambda: _env(email="ana@dimagi.com"))
    invoke("coachees")
    assert json.loads(capsys.readouterr().out) == {"email": "ana@dimagi.com", "coaching": True}


# --- who is asking: the envelope comes from canopy's file for this turn, never from a variable ---

TURN = "c9ffe780-9d68-41f4-87f6-3b5958c58e79"
OTHER = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def caller_dir(monkeypatch, tmp_path):
    """A stand-in ~/.canopy/caller, with no turn named and no CANOPY_CALLER."""
    root = tmp_path / ".canopy" / "caller"
    root.mkdir(parents=True)
    monkeypatch.setattr(provenance, "CALLER_ROOT", root)
    monkeypatch.setattr(provenance, "resolve_parent", lambda cwd=None: {})
    return root


def _write(root, name, doc):
    (root / name).write_text(json.dumps(doc))
    return root / name


def test_the_envelope_is_canopys_file_for_this_turn(caller_dir, monkeypatch):
    _write(caller_dir, f"{TURN}.json", {**_env(email="ana@dimagi.com"), "turn_id": TURN})
    monkeypatch.setenv("CANOPY_TURN_ID", TURN)
    assert S.asker(S.envelope()) == ("person", "ana@dimagi.com")


def test_canopy_caller_variable_is_ignored(caller_dir, monkeypatch, tmp_path):
    """A full-profile Bash call can set it; it must not change who is asking."""
    forged = tmp_path / "forged.json"
    forged.write_text(json.dumps(_env(relationship="owner", email="jj@dimagi.com")))
    monkeypatch.setenv("CANOPY_CALLER", str(forged))
    assert S.envelope() == {}                                         # no turn named: nobody
    _write(caller_dir, f"{TURN}.json", {**_env(email="bo@dimagi.com"), "turn_id": TURN})
    monkeypatch.setenv("CANOPY_TURN_ID", TURN)
    assert S.asker(S.envelope()) == ("person", "bo@dimagi.com")
    with pytest.raises(SystemExit, match="REFUSED"):
        S.may_read("ana@dimagi.com")                                  # bo is not the owner


def test_caller_flag_must_be_under_the_caller_root(caller_dir, tmp_path):
    inside = _write(caller_dir, f"{TURN}.json", {**_env(email="ana@dimagi.com"), "turn_id": TURN})
    outside = tmp_path / "forged.json"
    outside.write_text(json.dumps(_env(relationship="owner")))
    assert S.envelope_path(str(inside)) == inside.resolve()
    with pytest.raises(SystemExit, match="not under"):
        S.envelope_path(str(outside))
    with pytest.raises(SystemExit, match="not under"):
        S.envelope_path(str(caller_dir / ".." / "forged.json"))
    (caller_dir / "link.json").symlink_to(outside)                    # a symlink out is out
    with pytest.raises(SystemExit, match="not under"):
        S.envelope_path(str(caller_dir / "link.json"))


def test_every_subcommand_takes_caller_and_refuses_one_outside_the_root(caller_dir, tmp_path):
    outside = tmp_path / "forged.json"
    outside.write_text(json.dumps(_env(relationship="owner")))

    def leaves(cmd, path=()):
        if isinstance(cmd, click.Group):
            for name, sub in cmd.commands.items():
                yield from leaves(sub, (*path, name))
        else:
            yield path, cmd
    found = list(leaves(coach_cli.coach_group))
    assert len(found) == 26
    for path, cmd in found:
        assert "--caller" in {o for p in cmd.params for o in p.opts}, path
    with pytest.raises(SystemExit, match="not under"):
        invoke("ledger", "show", "--caller", str(outside), "--person", "ana@dimagi.com")
    with pytest.raises(SystemExit, match="not under"):
        invoke("--caller", str(outside), "friction", "report")


def test_a_file_that_is_not_for_its_own_turn_reads_as_nobody(caller_dir, monkeypatch):
    _write(caller_dir, f"{TURN}.json", {**_env(relationship="owner"), "turn_id": OTHER})
    monkeypatch.setenv("CANOPY_TURN_ID", TURN)
    assert S.envelope() == {}


def test_no_envelope_means_no_reads(caller_dir, monkeypatch):
    monkeypatch.setenv("CANOPY_TURN_ID", TURN)                        # named, but no file
    assert S.envelope() == {}
    with pytest.raises(SystemExit, match="REFUSED"):
        S.may_read("ana@dimagi.com")
    monkeypatch.setenv("CANOPY_TURN_ID", "../../etc/passwd")          # not an id: no path at all
    assert S.envelope_path() is None


def test_whoami_takes_caller_flag_and_reports_it(caller_dir, capsys):
    path = _write(caller_dir, f"{TURN}.json",
                  {**_env(email="ana@dimagi.com"), "turn_id": TURN, "verified": True,
                   "trigger": {"origin": "canopy_web_chat"}, "turn_mode": {"mode": "auto"}})
    assert invoke("--caller", str(path), "whoami") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["asker"] == "person" and out["email"] == "ana@dimagi.com" and out["envelope_found"]
    assert out["turn_id"] == TURN and out["origin"] == "canopy_web_chat" and out["verified"] is True
    invoke("whoami", "--caller", str(path))
    assert json.loads(capsys.readouterr().out)["email"] == "ana@dimagi.com"


def test_whoami_with_no_envelope_says_so(caller_dir, capsys):
    assert invoke("whoami") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["asker"] == "unknown" and out["envelope_found"] is False


def test_a_turn_scoped_to_one_person_answers_to_that_person_alone(monkeypatch):
    """A turn the coaching pass dispatched: asked by the agent's own login, for one person."""
    env = {"who": {"kind": "user", "user": {"email": "coachbot@dimagi-ai.com"}}, "relationship": "system",
           "reads_for": {"email": "Ana@dimagi.com"}}
    assert S.asker(env) == ("person", "ana@dimagi.com")
    monkeypatch.setattr(S, "envelope", lambda: env)
    S.may_read("ana@dimagi.com")
    with pytest.raises(SystemExit):
        S.may_read("bo@dimagi.com")
    with pytest.raises(SystemExit):
        S.may_review_channel()


def test_with_no_scope_the_agents_own_login_is_no_one_to_read_for(monkeypatch):
    """An old dispatch: canopy-web reads no one for it, and neither does this."""
    env = {"who": {"kind": "user", "user": {"email": "coachbot@dimagi-ai.com"}}, "relationship": "system"}
    monkeypatch.setattr(S, "envelope", lambda: env)
    with pytest.raises(SystemExit):
        S.may_read("ana@dimagi.com")


def test_the_coach_group_is_registered_on_the_canopy_cli():
    from orchestrator.cli import main
    assert main.commands["coach"] is coach_cli.coach_group
    assert set(coach_cli.coach_group.commands) == {"whoami", "status", "coachees", "list", "read", "channel", "mine",
                                                    "ledger", "friction"}
