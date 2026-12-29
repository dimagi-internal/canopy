"""`canopy files search`: a read-mode session's one search reads what its `Read` may, and nothing else."""
import importlib.util
import itertools
import json
import os
import shlex
import socket
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from orchestrator import chat_files as cf
from orchestrator.cli import main

PLUGIN = Path(__file__).resolve().parents[1] / "plugins/canopy"
HOOKS = PLUGIN / "hooks"


def _hook(name):
    spec = importlib.util.spec_from_file_location(f"{name}_for_files", HOOKS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pg, cc = _hook("profile_guard"), _hook("caller_context")
TURN, OTHER = "3f2b8c1e-0000-4000-8000-0000000000aa", "3f2b8c1e-0000-4000-8000-0000000000bb"
RULE = "canopy files search --text *"


@pytest.fixture()
def box(tmp_path, monkeypatch):
    """A confined session as the cloud runner sets it up: a worktree, this turn's files, another turn's."""
    home, work, sent = tmp_path / "home", tmp_path / "work" / "s1", tmp_path / "files"
    for d in (home, work / "docs", sent / TURN, sent / OTHER):
        d.mkdir(parents=True)
    (work / "docs" / "guide.md").write_text("intro\nThe Needle is here\n")
    (sent / TURN / "1-visits.csv").write_text("worker,visits\nneedle,3\n")
    (sent / OTHER / "1-theirs.csv").write_text("needle of another turn\n")
    (tmp_path / "outside.txt").write_text("needle outside\n")
    prof = {"version": 1, "turn_id": TURN, "thread_id": None, "attachment_dirs": [str(sent / TURN)],
            "capability": {"name": "read", "tools": ["Read", "Write"], "bash": [RULE],
                           "read_paths": ["{cwd}/**"], "write_paths": ["{cwd}/.ada-read/*"]}}
    path = tmp_path / "profile.json"
    path.write_text(json.dumps(prof))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CANOPY_PLUGIN_DIR", str(PLUGIN))
    monkeypatch.setenv("CANOPY_PROFILE", str(path))
    monkeypatch.delenv("EMDASH_TASK_NAME", raising=False)
    monkeypatch.chdir(work)

    class Box:
        pass
    b = Box()
    b.tmp, b.work, b.sent, b.path, b.prof, b.home = tmp_path, work, sent, path, prof, home
    return b


def _search(*args):
    r = CliRunner().invoke(main, ["files", "search", *args])
    return r.exit_code, r.output


def _bash(box, command):
    return pg.decide("Bash", {"command": command}, box.prof, str(box.work))


def test_it_finds_words_in_the_repo_and_in_the_files_sent(box):
    code, out = _search("--text", "needle")
    assert code == 0
    assert f"{box.sent / TURN}/1-visits.csv:2: needle,3" in out
    assert "docs/guide.md:2: The Needle is here" in out
    assert "another turn" not in out and "outside" not in out


# --- what the guard lets a session type ----------------------------------------------------------

def test_the_guard_allows_exactly_the_one_shape(box):
    assert _bash(box, "canopy files search --text needle") is None
    assert _bash(box, "canopy files search --text 'two words (Q3)?'") is None


@pytest.mark.parametrize("command", [
    "canopy files search --text a --text b", "canopy files search --text a /etc", "canopy files search --text",
    "canopy files search --text --help", "canopy files search --text=a", "canopy files search a",
    "canopy files search --text a; id", "canopy files search --text a | sh", "canopy files search --text a > x",
    "canopy files search --text a && id", "canopy files search --text a &", "canopy files search --text \"$(id)\"",
    "canopy files search --text `id`", "canopy files search --text $HOME", "canopy files search --text a\nid",
    "canopy files search --text *", "canopy files search --text ~", "canopy files search --text {a,b}",
    "canopy files search --text a <(id)", "HOME=/ canopy files search --text a", "cd / && canopy files search --text a",
    "CANOPY_PROFILE=/tmp/x canopy files search --text a", "./canopy files search --text a", "canopy files",
    "grep -r a .", "rg --pre sh a", "rg a", "find . -name a", "canopy files list", "canopy sessions list",
])
def test_the_guard_refuses_every_other_spelling(box, command):
    assert _bash(box, command) is not None


def test_the_real_guard_refuses_every_way_to_extend_the_search_line(box):
    """Anything after the words is a second command, a redirect or another argument, however it is joined on."""
    line = "canopy files search --text "
    joins = ("", " ", "\t", " \t ", "#", " #", " # ", "#x ", "\\\n", "''", '""')
    tails = (";id", "; id", "&&id", "|| id", "|sh", "|& sh", "&", "& id", ">x", ">>x", "2>x", "<x", "<(id)", "(id)",
             "\nid", "\rid", "$(id)", "`id`", "$HOME", " /etc", " --text b", " *", ";", "|")
    for words, join, tail in itertools.product(("a", "'a b'", '"a"', "a#b"), joins, tails):
        assert _bash(box, line + words + join + tail) is not None, (words, join, tail)
    # Through the hook as Claude Code runs it, for one of each kind.
    for command in (line + "a;id", line + "a#;id", line + "a /etc", line + "a\nid", line + "a", line + "'a#b; c'"):
        assert _through_the_hook(box, "Bash", {"command": command}) == (0 if command.endswith(("a", "'")) else 2), command


# --- what the command refuses by itself ------------------------------------------------------------

def test_it_takes_no_path_and_no_second_option(box):
    for extra in (["/etc"], ["--path", "/etc"], ["--root", "/"], ["-f", "/etc/passwd"], ["--pre", "sh"]):
        assert _search("--text", "root", *extra)[0] != 0


@pytest.mark.parametrize("text", ["", "   ", "x" * 201, "a\nb", "a\0b", "a\x1b[31m"])
def test_words_that_are_not_words_are_refused(box, text):
    assert _search("--text", text)[0] != 0


def test_links_out_are_never_followed(box):
    (box.work / "link.txt").symlink_to(box.tmp / "outside.txt")
    (box.work / "linkdir").symlink_to(box.sent / OTHER)
    (box.sent / TURN / "2-link.csv").symlink_to(box.sent / OTHER / "1-theirs.csv")
    (box.sent / TURN / "up").symlink_to(box.tmp)
    out = _search("--text", "needle")[1]
    assert "outside" not in out and "another turn" not in out
    # Even one that stays inside is a link, so it is left alone.
    (box.work / "again.md").symlink_to(box.work / "docs" / "guide.md")
    assert "again.md" not in _search("--text", "needle")[1]


def test_another_turns_folder_is_refused_even_when_the_profile_names_it(box):
    linked = box.tmp / "x" / TURN
    linked.parent.mkdir()
    linked.symlink_to(box.sent / OTHER)
    for d in (str(box.sent / OTHER), str(box.sent), str(box.sent / TURN / ".." / OTHER), str(linked), "files", 7):
        box.path.write_text(json.dumps({**box.prof, "attachment_dirs": [d]}))
        code, out = _search("--text", "needle")
        assert code == 0 and "another turn" not in out and "docs/guide.md" in out, d
    box.path.write_text(json.dumps({**box.prof, "turn_id": "", "attachment_dirs": [str(box.sent)]}))
    assert "another turn" not in _search("--text", "needle")[1]


@pytest.mark.parametrize("name", [
    ".env", ".env.local", "prod.env", ".git/config", ".git/credentials", "sub/.git-credentials", ".netrc", "a.pem",
    "id_rsa", "credentials.json", "gcp-service-account.json", "secrets.yaml", ".ssh/config",
    ".canopy-attachments/other/1-x.csv", ".envrc", ".env-prod", ".env_local", "token.json", "sub/token.json",
    "prod.tfvars", "prod.auto.tfvars.json", ".dockerconfigjson",
])
def test_files_that_hold_secrets_are_not_read(box, name):
    f = box.work / name
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("needle=hunter2\n")
    assert "hunter2" not in _search("--text", "needle")[1]


def test_it_reads_no_more_than_read_does(box):
    """An agent's own read mode may read less: the same guard answers, file by file."""
    (box.work / "private").mkdir()
    (box.work / "private" / "x.md").write_text("needle private\n")
    box.prof["capability"]["read_paths"] = ["{cwd}/docs/**"]
    box.path.write_text(json.dumps(box.prof))
    out = _search("--text", "needle")[1]
    assert "docs/guide.md" in out and "private" not in out
    box.prof["capability"]["tools"] = []
    box.path.write_text(json.dumps(box.prof))
    out = _search("--text", "needle")[1]
    assert "docs/guide.md" not in out and "1-visits.csv" in out      # only the turn's own files


@pytest.mark.parametrize("rule,searched", [
    ("Read(./private/**)", False), ("Read(**/x)", False), ("Read", False), ("Read(//)", False),
    ("Read(~/.ssh/**)", True), ("Bash(git *)", True), ("Read(//proc/**)", True),
])
def test_a_repo_that_refuses_its_own_files_to_read_is_not_searched(box, rule, searched):
    (box.work / ".claude").mkdir()
    (box.work / ".claude" / "settings.json").write_text(json.dumps({"permissions": {"deny": [rule]}}))
    out = _search("--text", "needle")[1]
    assert ("docs/guide.md" in out) is searched and "1-visits.csv" in out
    (box.work / ".claude" / "settings.json").write_text("{not json")
    assert "docs/guide.md" not in _search("--text", "needle")[1]


@pytest.mark.parametrize("where", ["/", "home", "above"])
def test_a_directory_that_is_not_a_project_is_not_searched(box, monkeypatch, where):
    (box.home / "notes.txt").write_text("needle at home\n")
    monkeypatch.chdir({"/": "/", "home": box.home, "above": box.tmp}[where])
    out = _search("--text", "needle")[1]
    assert "at home" not in out and "outside" not in out and "1-visits.csv" in out


def test_no_profile_or_no_guard_refuses_and_reads_nothing(box, monkeypatch):
    monkeypatch.setenv("CANOPY_PLUGIN_DIR", str(box.tmp / "none"))
    code, out = _search("--text", "needle")
    assert code != 0 and "guide.md" not in out
    monkeypatch.setenv("CANOPY_PLUGIN_DIR", str(PLUGIN))
    for body in ("{", "[]", "{}", '{"capability": 3}'):
        box.path.write_text(body)
        code, out = _search("--text", "needle")
        assert code != 0 and "guide.md" not in out, body
    monkeypatch.delenv("CANOPY_PROFILE")
    assert _search("--text", "needle")[0] != 0


def test_a_pipe_a_huge_file_and_a_binary_do_not_stop_it(box, monkeypatch):
    os.mkfifo(box.work / "pipe")
    monkeypatch.setattr(cf, "MAX_FILE_BYTES", 1000)
    (box.sent / TURN / "2-big.csv").write_text("needle big\n" * 200)
    (box.sent / TURN / "3-scan.png").write_bytes(b"\x89PNG\0needle")
    (box.sent / TURN / "4-excel.txt").write_bytes("needle sixteen\n".encode("utf-16"))
    out = _search("--text", "needle")[1]
    assert "docs/guide.md" in out and "needle big" not in out and "needle sixteen" in out
    assert "not searched" in out and "2-big.csv" in out and "3-scan.png" in out


def test_its_output_and_its_work_are_bounded(box, monkeypatch):
    (box.work / "many.txt").write_text(("needle \x1b[31m" + "y" * 5000 + "\n") * 500)
    out = _search("--text", "needle")[1]
    assert len(out) < cf.MAX_OUTPUT + 2000 and "Stopped at" in out and "\x1b" not in out
    monkeypatch.setattr(cf, "MAX_FILES", 1)
    assert "Stopped at 1 files" in _search("--text", "needle")[1]
    monkeypatch.setattr(cf, "MAX_FILES", 1000)
    ticks = iter([0.0] + [cf.MAX_SECONDS + 1] * 50)
    got = cf.search("needle", box.prof, str(box.work), pg, now=lambda: next(ticks))
    assert any("Stopped at 20 seconds" in line for line in got)


def test_a_pattern_is_only_words(box):
    (box.work / "re.txt").write_text("a" * 5000 + "\n(a+)+$\n")
    out = _search("--text", "(a+)+$")[1]
    assert "re.txt:2: (a+)+$" in out and "re.txt:1:" not in out


def test_it_starts_no_program_opens_no_connection_and_writes_nothing(box, monkeypatch):
    def tree():
        return {str(p): (p.stat().st_mtime_ns, p.stat().st_size) for p in box.tmp.rglob("*") if p.is_file()}

    before = tree()

    def no(*a, **k):
        raise AssertionError("not allowed")
    guard = cf._guard()
    for obj, name in ((subprocess, "Popen"), (os, "system"), (socket, "socket")):
        monkeypatch.setattr(obj, name, no)
    assert cf.search("needle", box.prof, str(box.work), guard)
    assert tree() == before


# --- end to end: the real hook process, then the real command ----------------------------------------

def _through_the_hook(box, tool, tool_input):
    env = {**os.environ, "CANOPY_PROFILE": str(box.path)}
    return subprocess.run([sys.executable, str(HOOKS / "profile_guard.py")], input=json.dumps(
        {"tool_name": tool, "tool_input": tool_input, "cwd": str(box.work),
         "transcript_path": str(box.tmp / "p" / "s.jsonl")}), env=env, capture_output=True, text=True).returncode


def test_end_to_end_the_hook_allows_the_call_and_the_command_answers(box):
    mine, theirs = box.sent / TURN / "1-visits.csv", box.sent / OTHER / "1-theirs.csv"
    assert _through_the_hook(box, "Read", {"file_path": str(mine)}) == 0
    assert _through_the_hook(box, "Read", {"file_path": str(theirs)}) == 2
    assert _through_the_hook(box, "Read", {"file_path": f"{mine.parent}/../{OTHER}/1-theirs.csv"}) == 2
    for tool in ("Write", "Edit"):
        assert _through_the_hook(box, tool, {"file_path": str(mine)}) == 2
    command = "canopy files search --text 'needle'"
    assert _through_the_hook(box, "Bash", {"command": command}) == 0
    assert _through_the_hook(box, "Bash", {"command": command + " | tee x"}) == 2
    r = subprocess.run([sys.executable, "-c", "from orchestrator.cli import main; main()",
                        *shlex.split(command)[1:]], cwd=box.work, capture_output=True, text=True)
    assert r.returncode == 0 and "1-visits.csv:2: needle,3" in r.stdout and "another turn" not in r.stdout


def test_a_guard_lists_a_directory_only_when_it_is_named_for_the_turn(box):
    prof = {**box.prof, "attachment_dirs": [str(box.sent / OTHER)]}
    assert pg.decide("Read", {"file_path": str(box.sent / OTHER / "1-theirs.csv")}, prof, str(box.work)) is not None


# --- what the agent is told ----------------------------------------------------------------------------

def _told(**env):
    return cc.summarize({"profile": "confined", "who": {}, **env}, "/e.json", TURN)


def test_the_agent_is_told_of_the_search_only_when_its_profile_has_it():
    assert "canopy files search --text" in _told(capability={"name": "read", "bash": [RULE]})
    assert "canopy files search" not in _told(capability={"name": "read", "bash": []})
    assert "canopy files search" not in _told()


def test_the_agent_is_told_of_files_sent_earlier_only_when_they_are_here():
    text = _told(conversation={"earlier_files": {"paths": ["/w/earlier-1-a.csv"], "not_fetched": 1}})
    assert "/w/earlier-1-a.csv" in text and "1 file sent earlier in this chat could not be fetched" in text
    assert "sent earlier" not in _told(conversation={})
    for odd in ("x", [], {"paths": None}, {"paths": [3], "not_fetched": "2"}):
        assert "sent earlier" not in _told(conversation={"earlier_files": odd})


def test_the_rule_told_is_the_command_that_exists():
    assert cc.SEARCH_RULE == RULE
    words = shlex.split(RULE)
    assert main.commands[words[1]].commands[words[2]].params[0].opts == [words[3]]
