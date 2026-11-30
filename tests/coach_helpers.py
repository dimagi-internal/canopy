"""Shared set-up for the `canopy coach` tests: an agent session with no real turn around it."""
import json

import pytest

from orchestrator import coach_canopy, coach_cli, coach_sessions

AGENT = "coachbot"

SCRUB = ("CANOPY_AGENT", "CANOPY_AGENT_SLUG", "CANOPY_AGENT_REPO", "CANOPY_TURN_ID", "CANOPY_SESSION_ID",
         "CANOPY_CALLER", "CANOPY_LOCAL_TURN", "CANOPY_SCOPED_TURN", "CANOPY_WEB_PAT",
         "CANOPY_COACH_HOME", "CANOPY_COACH_LEDGER", "CANOPY_COACH_DRY_RUN", "CANOPY_ALLOW_OPERATOR_IDENTITY",
         "CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID")


def envelope(kind="system", email="", relationship="member"):
    return {"who": {"kind": kind, "user": {"email": email}}, "relationship": relationship}


def scrub(monkeypatch, tmp_path, agent=AGENT):
    """A session working for `agent`, in an empty cwd, with no turn, login or config around it."""
    for var in SCRUB:
        monkeypatch.delenv(var, raising=False)
    if agent:
        monkeypatch.setenv("CANOPY_AGENT", agent)
    monkeypatch.setenv("CANOPY_TURN_AGENT_TOKEN", "0")
    work = tmp_path / "cwd"
    work.mkdir(exist_ok=True)
    monkeypatch.chdir(work)
    coach_canopy.reset_identity()
    coach_sessions.set_caller("")


def agent_repo(monkeypatch, tmp_path, **cfg):
    """An agent repo whose config/coach.json holds `cfg`, named by $CANOPY_AGENT_REPO."""
    repo = tmp_path / "agent-repo"
    (repo / "config").mkdir(parents=True, exist_ok=True)
    (repo / "config" / "coach.json").write_text(json.dumps(cfg))
    monkeypatch.setenv("CANOPY_AGENT_REPO", str(repo))
    return repo


def invoke(*args):
    """`canopy coach ARGS`, in-process, through the real click group."""
    coach_sessions.set_caller("")
    rv = coach_cli.coach_group.main(list(args), prog_name="canopy coach", standalone_mode=False)
    return 0 if rv is None else rv


def out(capsys):
    return json.loads(capsys.readouterr().out)


@pytest.fixture
def no_backup(monkeypatch):
    """canopy-web has nothing for this box: the backup's own behaviour is in test_coach_canopy.py."""
    monkeypatch.setattr(coach_canopy, "read_state", lambda: (200, {"version": 0, "document": None}))
    monkeypatch.setattr(coach_canopy, "write_state", lambda version, doc: (200, {"version": version + 1}))
