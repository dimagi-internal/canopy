"""`canopy agent set --waiting-on-email` puts a card on a person's "Waiting on you" page.

turn-board.md and task-tracker.md tell every agent to "set waiting_on_email" on a card
whose next step is a person's, because a name in the next action (or `--assigned`) reaches
nobody's page. `agent set` had no way to do it, so an agent either dropped to the MCP
PATCH or, more often, left the ask in text where the owner never saw it.
"""
import shlex

from click.testing import CliRunner

import orchestrator.agent_cli as agent_cli
from orchestrator.agent_cli import agent


class RecordingClient:
    def __init__(self):
        self.patched = []

    def get_task(self, task_id):
        return {"ext_id": task_id}

    def patch_task(self, task_id, **fields):
        fields = {k: v for k, v in fields.items() if v is not None}
        self.patched.append((task_id, fields))
        return {"ext_id": task_id, **fields}


def _run(monkeypatch, *args):
    c = RecordingClient()
    monkeypatch.setattr(agent_cli, "_client", lambda slug: c)
    result = CliRunner().invoke(agent, ["set", "--slug", "hal", "--task-id", "T9", *args])
    return c, result


def test_sets_waiting_on_email(monkeypatch):
    c, result = _run(monkeypatch, "--waiting-on-email", " jj@example.org ")
    assert result.exit_code == 0, result.output
    assert c.patched == [("T9", {"waiting_on_email": "jj@example.org"})]


def test_empty_string_clears_it(monkeypatch):
    c, result = _run(monkeypatch, "--waiting-on-email", "")
    assert result.exit_code == 0, result.output
    assert c.patched == [("T9", {"waiting_on_email": ""})]


def test_omitted_leaves_it_alone(monkeypatch):
    c, result = _run(monkeypatch, "--status", "todo")
    assert result.exit_code == 0, result.output
    assert "waiting_on_email" not in c.patched[0][1]


def test_over_length_is_rejected_before_writing(monkeypatch):
    c, result = _run(monkeypatch, "--waiting-on-email", "a" * 250 + "@x.org")
    assert result.exit_code != 0
    assert "--waiting-on-email" in result.output
    assert c.patched == []


def test_an_edit_that_ended_the_wait_says_so_and_how_to_restore_it(monkeypatch):
    monkeypatch.setattr(RecordingClient, "patch_task", lambda self, task_id, **fields: {
        "ext_id": task_id, "waiting_on_email": None, "stopped_waiting_on": "jj@example.org"})
    _c, result = _run(monkeypatch, "--next-action", "Approve both keys")
    assert result.exit_code == 0, result.output
    assert "T9 no longer waits on jj@example.org" in result.stderr
    assert "canopy agent set --slug hal --task-id T9 --waiting-on-email jj@example.org --ask" in result.stderr
    assert result.stdout.startswith("{") and "no longer" not in result.stdout


def test_an_edit_that_ended_no_wait_says_nothing(monkeypatch):
    _c, result = _run(monkeypatch, "--next-action", "Approve both keys")
    assert result.stderr == ""


def test_the_ask_goes_with_the_wait(monkeypatch):
    c, result = _run(monkeypatch, "--waiting-on-email", "jj@example.org", "--ask", "Send it today?",
                     "--ask-kind", "review")
    assert result.exit_code == 0, result.output
    assert c.patched == [("T9", {"waiting_on_email": "jj@example.org", "ask_body": "Send it today?",
                                 "ask_kind": "review"})]


class CardClient(RecordingClient):
    """A client whose card already has an ask."""
    card = {"ext_id": "T9", "ask_kind": "review", "ask_body": "Deploy it?", "ask_open": True, "notes": "Built."}

    def get_task(self, task_id):
        return dict(self.card)


def _on_card(monkeypatch, *args, **card):
    c = CardClient()
    c.card = {**CardClient.card, **card}
    monkeypatch.setattr(agent_cli, "_client", lambda slug: c)
    return c, CliRunner().invoke(agent, ["set", "--slug", "hal", "--task-id", "T9", *args])


def test_an_outdated_ask_is_withdrawn_with_its_reason(monkeypatch):
    c, result = _on_card(monkeypatch, "--withdraw-ask", "already deployed on Monday")
    assert result.exit_code == 0, result.output
    assert c.patched == [("T9", {"ask_kind": "", "waiting_on_email": "",
                                 "notes": 'Built.\n\nAsk withdrawn ("Deploy it?"): already deployed on Monday'})]


def test_withdrawing_goes_with_other_changes_to_the_card(monkeypatch):
    c, result = _on_card(monkeypatch, "--withdraw-ask", "it shipped", "--status", "done", "--append-notes", "Live.")
    assert result.exit_code == 0, result.output
    [(_, sent)] = c.patched
    assert sent["status"] == "done" and sent["ask_kind"] == ""
    assert sent["notes"] == 'Built.\n\nAsk withdrawn ("Deploy it?"): it shipped\n\nLive.'


def test_a_withdrawal_that_makes_no_sense_writes_nothing(monkeypatch):
    for args, card in [(["--withdraw-ask", " "], {}), (["--withdraw-ask", "x", "--ask", "y"], {}),
                       (["--withdraw-ask", "x", "--ask-kind", "review"], {}),
                       (["--withdraw-ask", "x", "--waiting-on-email", "a@example.org"], {}),
                       (["--withdraw-ask", "x", "--notes", "all new"], {}),
                       (["--withdraw-ask", "x"], {"ask_open": False})]:
        c, result = _on_card(monkeypatch, *args, **card)
        assert result.exit_code != 0 and c.patched == [], args
    assert "no open ask" in result.output



class WaitingClient(CardClient):
    """A client whose card waits on somebody, and whose edit ends that as canopy-web's does."""
    card = {**CardClient.card, "ask_kind": "question", "waiting_on_email": "jj@example.org",
            "ask_body": "Which day suits you?\nIt's $5 either way."}

    def patch_task(self, task_id, **fields):
        super().patch_task(task_id, **fields)
        if fields.get("waiting_on_email") is not None:
            return {**self.card, "stopped_waiting_on": None}
        closed = self.card["ask_kind"] == "question" and not fields.get("ask_body")
        return {**self.card, "waiting_on_email": None, "stopped_waiting_on": self.card["waiting_on_email"],
                "ask_open": self.card["ask_open"] and not closed}


def _on_waiting_card(monkeypatch, *args, **card):
    c = WaitingClient()
    c.card = {**WaitingClient.card, **card}
    monkeypatch.setattr(agent_cli, "_client", lambda slug: c)
    return c, CliRunner().invoke(agent, ["set", "--slug", "hal", "--task-id", "T9", *args])


def _restoring_command(result):
    [line] = [part for part in result.stderr.split("Still their move? ") if part.startswith("canopy agent set")]
    return shlex.split(line)


def test_the_notice_restores_the_very_question_the_edit_took_off(monkeypatch):
    for how in (["--next-action", "Step 2"], ["--assigned", "hal"]):
        _c, result = _on_waiting_card(monkeypatch, *how)
        assert result.exit_code == 0, result.output
        restore = _restoring_command(result)
        assert restore[restore.index("--ask") + 1] == WaitingClient.card["ask_body"]
        assert restore[restore.index("--waiting-on-email") + 1] == "jj@example.org"
        c, again = _on_waiting_card(monkeypatch, *restore[restore.index("T9") + 1:])
        assert again.exit_code == 0 and c.patched[0][1]["ask_body"] == WaitingClient.card["ask_body"]


def test_the_notice_brings_back_no_question_that_was_not_open(monkeypatch):
    _c, result = _on_waiting_card(monkeypatch, "--next-action", "Step 2", ask_open=False)    # answered already
    assert _restoring_command(result)[-1] == "<what they should answer>" and "Which day" not in result.stderr
    _c, result = _on_waiting_card(monkeypatch, "--next-action", "Step 2", ask_kind="review")   # stays open by itself
    assert "--ask" not in _restoring_command(result)


def test_keep_waiting_changes_the_next_step_and_nothing_about_the_wait(monkeypatch):
    c, result = _on_waiting_card(monkeypatch, "--next-action", "Step 2", "--keep-waiting")
    assert result.exit_code == 0, result.output
    assert c.patched == [("T9", {"next_action": "Step 2", "waiting_on_email": "jj@example.org"})]
    assert result.stderr == ""


def test_keep_waiting_that_makes_no_sense_writes_nothing(monkeypatch):
    for args, card in [(["--waiting-on-email", "a@example.org"], {}), (["--waiting-on-email", ""], {}),
                       (["--withdraw-ask", "x"], {}), (["--status", "done"], {}), (["--status", "declined"], {}),
                       ([], {"waiting_on_email": None})]:
        c, result = _on_waiting_card(monkeypatch, "--next-action", "Step 2", "--keep-waiting", *args, **card)
        assert result.exit_code != 0 and c.patched == [], args
    assert "waits on nobody" in result.output
