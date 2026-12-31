"""sleep_cap_guard `slept_again`: several plain sleeps in a row, each under the limit of one call, are one long wait. An
agent has a wake-up for that (`canopy wait time`). Run through the hook's own main(), with a transcript."""
import io
import json
from datetime import datetime, timedelta, timezone

import pytest

from tests.test_sleep_cap_guard import g

LONG = {"timeout": 270_000}


@pytest.fixture
def ask(tmp_path, monkeypatch, capsys):
    def run(cmd, earlier, *, turn=True, helper=False, later=(), tool_input=LONG):
        """The hook's exit code and words for `cmd`, after `earlier`: (minutes ago, command[, what it answered]). `later`
        are commands of the same message, already in the transcript behind this one."""
        now, lines = datetime.now(timezone.utc), []
        for k, (ago, past, *answer) in enumerate([*earlier, (0, cmd), *((0, c) for c in later)]):
            at = (now - timedelta(minutes=ago)).isoformat().replace("+00:00", "Z")
            name = "this" if k == len(earlier) else f"t{k}"
            lines.append({"timestamp": at, "message": {"content": [
                {"type": "tool_use", "name": "Bash", "id": name, "input": {"command": past}}]}})
            if answer:
                lines.append({"timestamp": at, "message": {"content": [
                    {"type": "tool_result", "tool_use_id": name, "is_error": True, "content": answer[0]}]}})
        path = tmp_path / "t.jsonl"
        own = tmp_path / "t/subagents/agent-a1.jsonl" if helper else path
        own.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
        own.write_text("".join(json.dumps(line) + "\n" for line in lines))
        monkeypatch.delenv("CANOPY_REQUESTED_BY", raising=False)
        monkeypatch.setenv("CANOPY_ONE_SHOT_TURN", "1" if turn else "0")
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({
            "tool_name": "Bash", "tool_use_id": "this", "transcript_path": str(path), "cwd": str(tmp_path),
            "tool_input": {"command": cmd, **tool_input}, **({"agent_id": "a1"} if helper else {})})))
        return g.main(), capsys.readouterr().err
    return run


@pytest.mark.parametrize("cmd, earlier", [
    # as they were run, 30 December
    ("canopy wait time --help | head -20; sleep 230; date -u", [(4.5, "sleep 255; date -u")]),
    ("sleep 230", [(4, "sleep 200")]),
    ("sleep 55; date -u", [(4.5, "sleep 255; date -u")]),
    # other spellings
    ("sleep 2m", [(6, "sleep 2m"), (3, "sleep 2m")]),
    ("for i in 1 2 3; do sleep 60; done; date", [(4, "sleep 180")]),
    ("python3 -c 'import time; time.sleep(200)'", [(4, "sleep 200")]),
    ("cd /x && sleep 200 && tail -3 log", [(4, "echo hi; sleep 200; tail -3 log")]),
])
def test_a_row_of_sleeps_is_sent_to_the_wake_up(ask, cmd, earlier):
    code, said = ask(cmd, earlier)
    assert code == 2 and "canopy wait time" in said and "&& break" in said


def test_calls_of_one_message_count_in_their_order(ask):
    three = "sleep 115; date"
    assert ask(three, [], later=[three, three])[0] == 0
    assert ask(three, [(0, three)], later=[three])[0] == 0
    assert ask(three, [(0, three), (0, three)])[0] == 2


@pytest.mark.parametrize("cmd, earlier", [
    ("sleep 255; date -u", []),                                             # one wait is one wait
    ("sleep 150", [(3, "sleep 100")]),                                      # together under the limit
    ("sleep 200", [(11, "sleep 255")]),                                     # long ago
    ("sleep 20; curl -s localhost", [(k, "sleep 30; curl -s localhost") for k in range(9, 0, -1)]),   # a server coming up
    ("for i in $(seq 8); do test -f done && break; sleep 30; done", [(4, "sleep 255")]),     # it looks, and ends
    ("timeout 200 bash -c 'until test -f done; do sleep 5; done'", [(4, "sleep 255")]),
    ("bash -c 'for i in 1 2 3; do tail -1 log; sleep 60; done'", [(4, "sleep 255")]),
    ("for i in 1 2 3 4; do tail -1 log; sleep 50; done", [(4, "sleep 255")]),
    ("sleep 200", [(4, "for i in $(seq 8); do test -f done && break; sleep 30; done")]),
    ("canopy wait time 15", [(4, "sleep 255")]),
    ("canopy wait --help | head -5; canopy wait deploy 4031 --seconds 230", [(4, "sleep 245")]),
    ("sleep 200", [(4, "canopy wait run 7 --seconds 240; canopy queue merge 8 --help")]),
    ("canopy wait run 7 --seconds 240", [(4, "sleep 255")]),
    ("grep -rn 'sleep 200' docs", [(4, "sleep 255")]),
    ("sleep 200 & npm test", [(4, "sleep 255")]),
])
def test_other_waits_pass(ask, cmd, earlier):
    assert ask(cmd, earlier) == (0, "")


def test_a_refused_sleep_was_no_wait(ask):
    refused = "PreToolUse:Bash hook error: [sleep_cap_guard.py]: canopy: ..."
    assert ask("sleep 100", [(4, "sleep 100"), (1, "sleep 200", refused)])[0] == 0
    assert ask("sleep 100", [(4, "sleep 100"), (1, "sleep 200", "Exit code 1")])[0] == 2


def test_only_in_an_agents_turn(ask):
    assert ask("sleep 230", [(4, "sleep 255")], turn=False) == (0, "")


def test_in_the_background_it_holds_nothing(ask):
    assert ask("sleep 230", [(4, "sleep 255")], tool_input={"run_in_background": True})[0] == 0


def test_a_helper_cannot_end_the_turn_so_it_is_told_to_loop(ask):
    code, said = ask("sleep 230", [(4, "sleep 255")], helper=True)
    assert code == 2 and "&& break" in said and "end the turn" not in said


def test_github_waits_are_given_their_own_command(ask):
    look = "sleep 150; gh pr checks 12 -R o/r"
    code, said = ask(look, [(3, look)])
    assert code == 2 and "canopy wait pr 12" in said
