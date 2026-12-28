"""`canopy coach status`: can this agent coach now, and the first thing stopping it. An agent asked why
coaching is not running gave three reasons in turn, two of them wrong."""
import pytest

from orchestrator import coach_canopy, coach_ledger
from orchestrator import coach_sessions as S
from tests.coach_helpers import agent_repo, envelope, invoke, no_backup, out, scrub  # noqa: F401

ANA, BO = "ana@dimagi.com", "bo@dimagi.com"
BOT = "coachbot@dimagi-ai.com"
PASS = {"prompt": "/canopy:coach", "enabled": True, "paused_until": None}


@pytest.fixture
def web(monkeypatch, tmp_path, no_backup):  # noqa: F811
    scrub(monkeypatch, tmp_path)
    monkeypatch.setenv("CANOPY_COACH_HOME", str(tmp_path / "coach"))
    state = {"people": [{"email": ANA, "user_id": 3}], "schedules": [PASS]}
    monkeypatch.setattr(coach_canopy, "agent_token", lambda: "agent-login")
    monkeypatch.setattr(S, "envelope", lambda: envelope(relationship="owner", email="jj@dimagi.com"))

    def call(method, path, body=None, *, token=None, **kw):
        assert method == "GET"
        if path == "/api/me/":
            return {"email": BOT}
        return {"items": state["schedules"]} if path.endswith("/schedules/") else {"people": state["people"]}
    monkeypatch.setattr(S.canopy_web, "call", call)
    return state


def status(capsys, *args):
    invoke("status", *args)
    return out(capsys)


def test_no_settings_is_named_first_though_people_have_said_yes(web, capsys):
    web["schedules"] = []
    doc = status(capsys)
    assert not doc["on_request"]["can_run"] and "no live settings" in doc["on_request"]["stopped_by"]
    assert doc["weekly"]["stopped_by"] == doc["on_request"]["stopped_by"] and doc["people_with_permission"] == 1


def test_live_settings_without_a_schedule_stop_only_the_weekly_pass(web, monkeypatch, tmp_path, capsys):
    agent_repo(monkeypatch, tmp_path, dry_run=False)
    web["schedules"] = [{**PASS, "prompt": "/coachbot:turn"}]
    doc = status(capsys)
    assert doc["on_request"]["can_run"] and "no schedule" in doc["weekly"]["stopped_by"]
    web["schedules"] = [{**PASS, "enabled": False}]
    assert "switched off" in status(capsys)["weekly"]["stopped_by"]
    web["schedules"] = [PASS]
    assert status(capsys)["weekly"] == {"can_run": True, "stopped_by": None}


def test_one_person_the_missing_permission_and_a_pause(web, monkeypatch, tmp_path, capsys):
    agent_repo(monkeypatch, tmp_path, dry_run=False)
    assert status(capsys, "--person", ANA)["weekly"]["can_run"]
    assert "Only they can turn it on" in status(capsys, "--person", BO)["on_request"]["stopped_by"]
    coach_ledger.save({"people": {ANA: {"notes": [], "paused_until": "2999-01-01", "suppressed": {}}}})
    assert "quiet until 2999-01-01" in status(capsys, "--person", ANA)["weekly"]["stopped_by"]


def test_a_colleague_learns_nothing_about_somebody_else(web, monkeypatch, capsys):
    monkeypatch.setattr(S, "envelope", lambda: envelope(kind="user", email=BO))
    with pytest.raises(SystemExit, match="only the person themselves"):
        invoke("status", "--person", ANA)
    assert "people_with_permission" not in status(capsys)


def test_the_list_says_when_nobody_on_it_is_being_coached(web, monkeypatch, tmp_path, capsys):
    invoke("coachees")
    assert "nobody listed is being coached" in capsys.readouterr().err
    agent_repo(monkeypatch, tmp_path, dry_run=False)
    invoke("coachees")
    assert capsys.readouterr().err == ""


def test_a_schedule_the_agents_own_login_set_up_can_coach_nobody(web, monkeypatch, tmp_path, capsys):
    agent_repo(monkeypatch, tmp_path, dry_run=False)
    web["schedules"] = [{**PASS, "created_by_email": BOT}]
    doc = status(capsys, "--person", ANA)
    assert doc["on_request"]["can_run"] and "agent's own login" in doc["weekly"]["stopped_by"]
    web["schedules"].append({**PASS, "created_by_email": ANA})
    assert status(capsys, "--person", ANA)["weekly"]["can_run"]


def test_such_a_run_blames_the_schedule_not_the_persons_permission(web, monkeypatch, tmp_path, capsys):
    agent_repo(monkeypatch, tmp_path, dry_run=False)
    web["people"] = []
    monkeypatch.setattr(S, "envelope", lambda: envelope(relationship="system", email=BOT))
    with pytest.raises(SystemExit, match="agent's own login") as refused:
        invoke("list", "--person", ANA)
    assert "no live coaching grant" not in str(refused.value)
    assert "agent's own login" in status(capsys, "--person", ANA)["on_request"]["stopped_by"]
    monkeypatch.setattr(S, "envelope", lambda: envelope(relationship="system", email="jj@dimagi.com"))
    with pytest.raises(SystemExit, match="no live coaching grant"):
        invoke("list", "--person", ANA)
