"""live-turns.sh asks canopy-web what a session is working on, before it warns that nobody can tell.

canopy-web records the thread of every turn. The check listed each session without a slash command as unknown, so before
every send agents looked at the same unrelated chats again. canopy-web is a stand-in here, sessions are made up.
"""
import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "plugins" / "canopy" / "scripts" / "live-turns.sh"
REF, ELSEWHERE = "1a066d5b0f2cf45a", "1a043f92a7ff114d"
ME, CHAT, OTHER = (f"{n}{n}{n}{n}{n}{n}{n}{n}-aaaa-4bbb-8ccc-dddddddddddd" for n in "123")
T_ME, T_CHAT, T_OTHER = (f"{n}{n}{n}{n}{n}{n}{n}{n}-0000-4bbb-8ccc-dddddddddddd" for n in "456")
WARNING = "LOWER BOUND"


class Box:
    def __init__(self, tmp):
        self.tmp, self.turns, self.ids = tmp, [], []
        self.answers, self.closed = True, False

    def session(self, sid, folder, words="hello", more=""):
        d = self.tmp / "projects" / folder
        d.mkdir(parents=True, exist_ok=True)
        rows = [{"type": "user", "message": {"role": "user", "content": words}}, {"type": "assistant", "message": {"content": more}}]
        (d / f"{sid}.jsonl").write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows))
        self.ids.append(sid)

    def turn(self, tid, key="", *, slug="hal", status="running", chat="", schedule=0):
        ref = {**({"thread_key": key} if key else {}), **({"chat_session_id": chat} if chat else {}),
               **({"schedule_id": schedule} if schedule else {})}
        self.turns.append({"id": tid, "agent_slug": slug, "status": status, "origin_ref": ref, "canopy_session_id": chat or None,
                           "claimed_by_name": "box-2"})

    def run(self, *args, turn_id=T_ME, **more):
        (self.tmp / "turns.json").write_text(json.dumps(self.turns))
        exe = self.tmp / "canopy"
        exe.write_text("#!/usr/bin/env python3\nimport json, sys, urllib.parse as u\n"
                       + ("" if self.answers else "sys.exit(1)\n")
                       + f"rows = json.load(open({str(self.tmp / 'turns.json')!r}))\n"
                       "path = u.urlsplit(sys.argv[2]).path\n"
                       "if path.endswith('/info'):\n"
                       f"    if {self.closed}: sys.exit('404')\n"
                       "    mine = [r for r in rows if r['canopy_session_id'] == path.split('/')[-2]]\n"
                       "    print(json.dumps({'session': {}, 'turns': mine})); sys.exit()\n"
                       "one = [r for r in rows if path.endswith('/turns/' + r['id'])]\n"
                       "if one: print(json.dumps(one[0])); sys.exit()\n"
                       "q = dict(u.parse_qsl(u.urlsplit(sys.argv[2]).query))\n"
                       "print(json.dumps([r for r in rows if r['agent_slug'] == q['agent'] and not r.get('old') and q.get('status', r['status']) == r['status']]))\n")
        exe.chmod(0o755)
        env = {**os.environ, "CLAUDE_PROJECTS_DIR": str(self.tmp / "projects"), "CANOPY_LIVE_TURNS_SESSION_IDS": " ".join(self.ids),
               "CANOPY_LIVE_TURNS_SELF": ME, "CANOPY_LIVE_TURNS_CANOPY": str(exe), "CANOPY_TURN_ID": turn_id, **more}
        return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=env)


@pytest.fixture
def box(tmp_path):
    b = Box(tmp_path)
    b.session(ME, f"-w-agents-hal-{T_ME[:8]}")
    b.turn(T_ME, REF)
    return b


ASK = ("--ref", REF, "--slug", "hal", "--require-solo")


def test_a_chat_canopy_has_on_another_thread_is_not_named(box):
    box.session(CHAT, f"-w-agents-hal-{T_CHAT[:8]}")
    box.turn(T_CHAT, ELSEWHERE)
    box.turn(T_OTHER, ELSEWHERE, slug="eva", chat=OTHER)
    box.session(OTHER, f"-w-agents-eva-{T_OTHER[:8]}")
    r = box.run(*ASK)
    assert r.returncode == 0 and WARNING not in r.stdout, r.stdout + r.stderr
    assert CHAT not in r.stdout and OTHER not in r.stdout and ME not in r.stdout.split("COUNT")[-1]
    assert "1 other live session of hal" in r.stdout, "the count for the agent does not hide it"


def test_a_chat_folder_named_by_its_canopy_session_is_placed(box):
    box.session(CHAT, f"-w-sessions-{OTHER}")
    box.turn(T_CHAT, ELSEWHERE, chat=OTHER, status="done")
    r = box.run(*ASK)
    assert r.returncode == 0 and WARNING not in r.stdout and CHAT not in r.stdout


@pytest.mark.parametrize("ref", [{"schedule_id": 7}, {"dispatched_by": "ada", "task_title": "x"}, {}, None])
def test_a_turn_canopy_knows_that_has_no_thread_is_not_on_this_one(box, ref):
    box.session(CHAT, f"-w-agents-hal-{T_CHAT[:8]}")
    box.turn(T_CHAT)
    box.turns[-1]["origin_ref"] = ref
    r = box.run(*ASK)
    assert r.returncode == 0 and WARNING not in r.stdout and CHAT not in r.stdout, r.stdout


def test_a_turn_whose_thread_canopy_keeps_from_us_is_still_warned_about(box):
    box.session(CHAT, f"-w-agents-hal-{T_CHAT[:8]}")
    box.turn(T_CHAT)
    box.turns[-1]["content_hidden"] = True
    assert WARNING in box.run(*ASK).stdout


@pytest.mark.parametrize("key,code", [(ELSEWHERE, 0), ("", 0), (REF, 3)])
def test_a_chat_of_another_agent_is_looked_up_by_its_own_id(box, key, code):
    box.session(CHAT, f"-w-sessions-{OTHER}")
    box.turn(T_CHAT, key, slug="eva", chat=OTHER)
    r = box.run(*ASK)
    assert r.returncode == code and WARNING not in r.stdout and (CHAT in r.stdout) == bool(code), r.stdout


def test_a_chat_this_login_may_not_read_is_still_warned_about(box):
    box.session(CHAT, f"-w-sessions-{OTHER}")
    box.turn(T_CHAT, ELSEWHERE, slug="eva", chat=OTHER)
    box.closed = True
    r = box.run(*ASK)
    assert r.returncode == 0 and WARNING in r.stdout and CHAT in r.stdout


def test_a_session_canopy_has_on_this_thread_counts(box):
    box.session(CHAT, f"-w-agents-hal-{T_CHAT[:8]}")
    box.turn(T_CHAT, REF, status="done")
    box.turn("77777777-0000-4bbb-8ccc-dddddddddddd", ELSEWHERE)
    r = box.run(*ASK)
    assert r.returncode == 3 and CHAT in r.stdout and "OTHERS=1 (includes you)" in r.stdout, r.stdout
    assert WARNING not in r.stdout


def test_a_turn_on_this_thread_on_another_machine_counts(box):
    box.turn(T_OTHER, REF)
    r = box.run("--ref", REF, "--require-solo", CANOPY_AGENT="hal")
    assert r.returncode == 3 and T_OTHER in r.stdout and "box-2" in r.stdout
    box.turns[-1]["status"] = "done"
    assert box.run("--ref", REF, "--require-solo", CANOPY_AGENT="hal").returncode == 0


def test_without_its_own_turn_id_it_does_not_refuse_on_itself(box):
    r = box.run(*ASK, turn_id="")
    assert r.returncode == 0, r.stdout + r.stderr


def test_a_session_that_mentions_the_thread_is_still_listed(box):
    box.session(CHAT, f"-w-agents-hal-{T_CHAT[:8]}", more=f"working {REF}")
    box.turn(T_CHAT, ELSEWHERE)
    r = box.run(*ASK)
    assert r.returncode == 3 and CHAT in r.stdout


@pytest.mark.parametrize("why", ["unknown", "no answer"])
def test_one_canopy_cannot_place_is_warned_about_as_before(box, why):
    box.session(CHAT, "-home-someone-code" if why == "unknown" else f"-w-agents-hal-{T_CHAT[:8]}")
    box.turn(T_CHAT, ELSEWHERE)
    box.answers = why == "unknown"
    r = box.run(*ASK)
    assert r.returncode == 0 and WARNING in r.stdout and CHAT in r.stdout
    assert ME not in r.stdout.split(WARNING)[1], "the session that asks knows what it works on"


def test_it_always_finds_the_session_that_runs_it(box):
    box.ids = []
    r = box.run(*ASK)
    assert r.returncode == 0 and "COUNT=1 OTHERS=0 (includes you)" in r.stdout, r.stdout + r.stderr


def test_a_session_whose_files_cannot_be_read_is_not_passed_over(box):
    """Where each conversation has its own files, a sibling's transcript is closed to this one: only canopy-web knows it."""
    box.session(CHAT, f"-w-agents-hal-{T_CHAT[:8]}")
    (box.tmp / "projects" / f"-w-agents-hal-{T_CHAT[:8]}" / f"{CHAT}.jsonl").unlink()
    box.turn(T_CHAT, ELSEWHERE)
    r = box.run(*ASK)
    assert r.returncode == 0 and "1 other live session of hal" in r.stdout, r.stdout
    box.turns[-1]["origin_ref"]["thread_key"] = REF
    r = box.run(*ASK)
    assert r.returncode == 3 and T_CHAT in r.stdout


LATER, CHAT_ID = "77777777-0000-4bbb-8ccc-dddddddddddd", "88888888-0000-4bbb-8ccc-dddddddddddd"


@pytest.mark.parametrize("first", [{"schedule_id": 7}, {"thread_id": REF}, {"thread_key": REF}])
@pytest.mark.parametrize("shared", ["canopy_session_id", "session_id"])
@pytest.mark.parametrize("old", [False, True])
def test_a_later_turn_of_your_own_conversation_is_you(box, first, shared, old):
    """A message or a wake-up of the same conversation runs beside the turn that asks: no rival, and no reason to stop."""
    box.turns[0].update({"origin_ref": first, shared: CHAT_ID, "old": old})      # old: past the newest hundred
    box.turn(LATER, REF)
    box.turns[-1].update({shared: CHAT_ID})
    r = box.run(*ASK)
    assert r.returncode == 0 and LATER not in r.stdout and "OTHERS=0" in r.stdout, r.stdout + r.stderr
    assert "other live session" not in r.stdout


def test_a_later_turn_is_you_when_the_folder_does_not_say_whose_it_is(box):
    (box.tmp / "projects" / f"-w-agents-hal-{T_ME[:8]}").rename(box.tmp / "projects" / "-w-code")
    box.turns[0].update({"canopy_session_id": CHAT_ID})
    box.turn(LATER, REF, chat=CHAT_ID)
    r = box.run(*ASK)
    assert r.returncode == 0 and LATER not in r.stdout, r.stdout + r.stderr


@pytest.mark.parametrize("name", ["canopy_session_id", "session_id"])
@pytest.mark.parametrize("value", ["", None, OTHER])
def test_a_turn_of_another_conversation_or_of_none_known_still_counts(box, name, value):
    box.turns[0].update({"canopy_session_id": CHAT_ID if value else value, "session_id": CHAT_ID if value else value})
    box.turn(LATER, REF)
    box.turns[-1].update({name: value})
    r = box.run(*ASK)
    assert r.returncode == 3 and LATER in r.stdout, r.stdout + r.stderr
