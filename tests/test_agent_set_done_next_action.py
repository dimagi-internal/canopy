"""`canopy agent set --status done` ends the dispatch's placeholder next step.

`agent dispatch` files a card on "Work this dispatch" and tells the agent to close it with
`--status done`. That left a finished card telling its reader to start the work, and each agent
made a second call to clear it.
"""
import pytest
from click.testing import CliRunner

from orchestrator import agent_cli
from orchestrator.agent_cli import DISPATCH_NEXT_ACTION, agent


class Board:
    def __init__(self, **card):
        self.card = card
        self.patches = []

    def get_task(self, ref):
        return dict(self.card)

    def patch_task(self, ref, **fields):
        self.patches.append({k: v for k, v in fields.items() if v is not None})
        return {"ext_id": ref}


@pytest.fixture
def close(monkeypatch):
    def run(board, *args):
        monkeypatch.setattr(agent_cli, "_client", lambda slug: board)
        result = CliRunner().invoke(agent, ["set", "--slug", "x", "--task-id", "T7", *args])
        assert result.exit_code == 0, result.output
        assert len(board.patches) == 1, "one write, not two"
        return board.patches[0]
    return run


def test_done_clears_the_dispatch_placeholder(close):
    assert close(Board(next_action=DISPATCH_NEXT_ACTION), "--status", "done")["next_action"] == ""


def test_done_keeps_a_step_somebody_wrote(close):
    assert "next_action" not in close(Board(next_action="Check the numbers on Monday"), "--status", "done")


def test_done_keeps_a_step_given_in_the_same_call(close):
    patch = close(Board(next_action=DISPATCH_NEXT_ACTION), "--status", "done", "--next-action", "None: live")
    assert patch["next_action"] == "None: live"


def test_other_statuses_leave_the_placeholder(close):
    assert "next_action" not in close(Board(next_action=DISPATCH_NEXT_ACTION), "--status", "in_progress")
