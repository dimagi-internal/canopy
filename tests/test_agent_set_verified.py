"""A card is a claim: `agent set --done-when / --verified / --verified-note` record how to
check it and what the last check found, and `agent tasks --stale` lists the cards whose own
account is behind the work done for them (canopy-web's `stale_reason`)."""
from click.testing import CliRunner

import orchestrator.agent_cli as agent_cli
from orchestrator.agent_cli import agent


class RecordingClient:
    def __init__(self, tasks=()):
        self.patched = []
        self.tasks = list(tasks)

    def patch_task(self, task_id, **fields):
        fields = {k: v for k, v in fields.items() if v is not None}
        self.patched.append((task_id, fields))
        return {"ext_id": task_id, **fields}

    def list_tasks(self):
        return self.tasks


def _run(monkeypatch, *args, client=None):
    c = client or RecordingClient()
    monkeypatch.setattr(agent_cli, "_client", lambda slug: c)
    return c, CliRunner().invoke(agent, list(args))


def test_records_the_check_and_its_result(monkeypatch):
    c, r = _run(monkeypatch, "set", "--slug", "hal", "--task-id", "T9",
                "--done-when", "curl -fsS https://x/health is 200",
                "--verified", "fail", "--verified-note", "503 at 14:02Z")
    assert r.exit_code == 0, r.output
    assert c.patched == [("T9", {"done_when": "curl -fsS https://x/health is 200",
                                 "verified_state": "fail", "verified_note": "503 at 14:02Z"})]


def test_verified_takes_only_known_results(monkeypatch):
    c, r = _run(monkeypatch, "set", "--slug", "hal", "--task-id", "T9", "--verified", "probably")
    assert r.exit_code != 0 and c.patched == []


def test_omitted_leaves_them_alone(monkeypatch):
    c, r = _run(monkeypatch, "set", "--slug", "hal", "--task-id", "T9", "--status", "todo")
    assert r.exit_code == 0, r.output
    assert {"done_when", "verified_state", "verified_note"}.isdisjoint(c.patched[0][1])


def test_tasks_stale_lists_only_cards_that_are_behind(monkeypatch):
    c = RecordingClient([{"ext_id": "T1", "status": "in_progress", "stale_reason": "newer_work"},
                         {"ext_id": "T2", "status": "in_progress", "stale_reason": ""},
                         {"ext_id": "T3", "status": "todo"}])
    _c, r = _run(monkeypatch, "tasks", "--slug", "hal", "--stale", client=c)
    assert r.exit_code == 0, r.output
    assert '"T1"' in r.output and '"T2"' not in r.output and '"T3"' not in r.output
