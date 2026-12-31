"""An agent's own rail on removing worktrees lets a session remove one in a temporary folder it made itself.

A folder made by `mktemp -d` in an earlier command could not be told from another session's, so the working copy stayed
behind. What proves it: this session's own call ran `mktemp -d`, printed that name, and the folder was born during the
call. Anything less stays refused. Every session here is made up, in a temporary home.

Run: uv run pytest tests/test_gating_own_scratch_worktree.py
"""
import datetime
import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

PLUGIN = Path(__file__).parent.parent / "plugins" / "canopy"
OWN = "11111111-aaaa-4bbb-8ccc-222222222222"
OTHER = "99999999-aaaa-4bbb-8ccc-222222222222"
RAIL = "own rail: worktree"
DENY = [{"tool": "Bash", "message": RAIL,
         "pattern": r"git\b[^\n]*\bworktree\s+remove\b[^\n;&|]*(?:\s--force\b|\s-f\b)|\brm\s+-rf\b[^\n;&|]*emdash/worktrees"}]


def _stamp(at):
    return datetime.datetime.fromtimestamp(at, datetime.timezone.utc).isoformat().replace("+00:00", "Z")


class World:
    def __init__(self, tmp_path, monkeypatch):
        self.home, self.made = tmp_path / "home", []
        self.project = self.home / ".claude" / "projects" / "-work"
        self.project.mkdir(parents=True)
        self.repo = tmp_path / "agent"
        (self.repo / "config").mkdir(parents=True)
        (self.repo / "config" / "gating.json").write_text(json.dumps({"slug": "ada", "channels": [], "deny": DENY, "approve": []}))
        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.setenv("CANOPY_PLUGIN_DIR", str(PLUGIN))
        for name in ("CANOPY_TURN_ID", "CANOPY_REQUESTED_BY"):
            monkeypatch.delenv(name, raising=False)
        loader = importlib.machinery.SourceFileLoader("gating_guard_scratch", str(PLUGIN / "agent-core" / "gating_guard.py"))
        self.guard = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(self.guard)

    def folder(self):
        path = tempfile.mkdtemp(prefix="tmp.", dir="/tmp")
        self.made.append(path)
        (Path(path) / "wt").mkdir()
        return path

    def said(self, command, output, *, sid=OWN, at=None, helper="", tool="Bash"):
        """One call of a session as its transcript holds it, begun and ended around `at`."""
        at = time.time() if at is None else at
        path = self.project / sid / "subagents" / f"agent-{helper}.jsonl" if helper else self.project / f"{sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        call = f"toolu_{os.urandom(6).hex()}"
        rows = [{"type": "assistant", "timestamp": _stamp(at - 1), "message": {"content": [
                    {"type": "tool_use", "id": call, "name": tool, "input": {"command": command}}]}},
                {"type": "user", "timestamp": _stamp(at + 1), "message": {"content": [
                    {"type": "tool_result", "tool_use_id": call, "content": output}]}}]
        with open(path, "a") as out:
            out.writelines(json.dumps(row) + "\n" for row in rows)

    def bash(self, command, **payload):
        code, _, err = self.guard.run(str(self.repo), {
            "session_id": OWN, "transcript_path": str(self.project / f"{OWN}.jsonl"), "cwd": str(self.repo),
            "tool_name": "Bash", "tool_input": {"command": command}, **payload})
        return code, err


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    (world.project / f"{OWN}.jsonl").touch()
    said = subprocess.run(["stat", "-c", "%W", world.folder()], capture_output=True, text=True).stdout.strip()
    if not hasattr(os.lstat("/tmp"), "st_birthtime") and said in ("", "0", "-"):
        pytest.skip("this file system does not say when a folder was made")
    yield world
    for path in world.made:
        shutil.rmtree(path, ignore_errors=True)


MAKE = 'WT=$(mktemp -d); git -C repo worktree add "$WT/wt" origin/main --detach; echo "$WT"'


def refused(result):
    return result[0] == 2 and RAIL in result[1]


@pytest.mark.parametrize("command", [
    "git worktree remove --force {d}/wt", "git -C repo worktree remove --force {d}/wt; git -C repo worktree prune",
    "git worktree remove -f '{d}/wt' && canopy wait pr 5", "WT={d}; git -C repo worktree remove --force \"$WT/wt\"",
    "cd repo && git worktree remove {d}/wt --force 2>&1 | tail -1", "git worktree remove --force {d}",
])
def test_a_folder_an_earlier_command_made_may_go(w, command):
    d = w.folder()
    w.said(MAKE, f"Preparing worktree (detached HEAD abc)\n{d}\n")
    assert w.bash(command.replace("{d}", d)) == (0, ""), command


def test_two_of_its_own_and_one_a_helper_made_may_go(w):
    one, two = w.folder(), w.folder()
    w.said(MAKE, one)
    w.said("d=$(mktemp -d) && echo $d", [{"type": "text", "text": two}], helper="a1")
    assert w.bash(f"git worktree remove --force {one}/wt; git worktree remove --force {two}/wt") == (0, "")


def test_what_nothing_proves_stays_refused(w):
    d = w.folder()
    remove = f"git worktree remove --force {d}/wt"
    assert refused(w.bash(remove)), "no call made it"
    w.said(MAKE, d, sid=OTHER)
    assert refused(w.bash(remove)), "another session made it"
    w.said("git worktree list", f"{d}/wt abc (detached HEAD)")
    assert refused(w.bash(remove)), "it was only listed"
    w.said("echo mktemp -d; git worktree list", d)
    assert refused(w.bash(remove)), "the words were only printed"
    w.said("mktemp; ls /tmp", d)
    assert refused(w.bash(remove)), "a file was made"
    w.said(MAKE, d, at=time.time() + 600)
    assert refused(w.bash(remove)), "it was there before the call"
    w.said(MAKE, d, tool="Read")
    assert refused(w.bash(remove)), "not a shell call"


def test_a_list_printed_beside_its_own_proves_nothing(w):
    mine, theirs = w.folder(), w.folder()
    w.said("mktemp -d; ls -d /tmp/tmp.*", f"{mine}\n{mine}\n{theirs}")
    assert refused(w.bash(f"git worktree remove --force {theirs}/wt"))


@pytest.mark.parametrize("command", [
    "git worktree remove --force {d}/../{o}/wt", "git worktree remove --force {o}/wt", "git worktree remove --force /tmp",
    "git worktree remove --force {d}/wt; git worktree remove --force {o}/wt", "git worktree remove --force {d}/*",
    "git worktree remove --force $X/wt", "git worktree remove --force {d}/link", "cd {d} && git worktree remove --force wt",
    "for x in {d}/wt {o}/wt; do git worktree remove --force $x; done", "git worktree remove --force {d}/wt {o}/wt",
    "echo {o}/wt | xargs git worktree remove --force", "bash -c 'git worktree remove --force {o}/wt'",
    "W={o}/wt; git worktree remove --force $W; W={d}/wt", "git worktree remove --force {d}/wt; rm -rf ~/emdash/worktrees/x",
    "rm -rf {d}; ln -s {o} {d}; git worktree remove --force {d}/wt", "git worktree remove --force {d}x/wt",
    "git worktree remove --force $(git worktree list | tail -1)",
])
def test_anything_beside_or_beyond_its_own_folder_stays_refused(w, command):
    mine, other = w.folder(), w.folder()
    w.said(MAKE, mine)
    os.symlink(other + "/wt", mine + "/link")
    assert refused(w.bash(command.replace("{d}", mine).replace("{o}", other))), command


def test_a_folder_that_became_a_link_stays_refused(w):
    mine, other = w.folder(), w.folder()
    w.said(MAKE, mine)
    shutil.rmtree(mine)
    os.symlink(other, mine)
    try:
        assert refused(w.bash(f"git worktree remove --force {mine}/wt"))
    finally:
        os.unlink(mine)


@pytest.mark.parametrize("payload", [{"session_id": None}, {"session_id": OTHER}, {"transcript_path": "/x/a.jsonl"}, {"transcript_path": None}])
def test_a_session_it_cannot_identify_stays_refused(w, payload):
    d = w.folder()
    w.said(MAKE, d)
    assert refused(w.bash(f"git worktree remove --force {d}/wt", **payload))


def test_a_broken_transcript_stays_refused_and_the_hint_says_what_works(w):
    d = w.folder()
    (w.project / f"{OWN}.jsonl").write_text('mktemp {"type"\n{"type": "assistant", "message": "mktemp"}\n[1, "mktemp"]\n')
    code, err = w.bash(f"git worktree remove --force {d}/wt")
    assert refused((code, err)) and "mktemp -d" in err


def test_the_real_thing(w, tmp_path):
    """Made and removed with git and mktemp themselves."""
    git = "git -c user.name=t -c user.email=t@example.com"
    repo = tmp_path / "repo"
    make = (f"{git} init -q {repo}; {git} -C {repo} commit -q --allow-empty -m x; WT=$(mktemp -d); "
            f"{git} -C {repo} worktree add -q --detach $WT/wt; echo $WT")
    began = time.time()
    out = subprocess.run(["bash", "-c", make], capture_output=True, text=True, check=True, env={**os.environ, "TMPDIR": "/tmp"}).stdout
    w.made.append(out.strip())
    w.said(make, out, at=(began + time.time()) / 2)
    remove = f"git -C {repo} worktree remove --force {out.strip()}/wt"
    assert w.bash(remove) == (0, "")
    subprocess.run(["bash", "-c", remove], check=True)
    assert not os.path.exists(out.strip() + "/wt")


@pytest.mark.parametrize("command", [
    "for d in {a} {b}; do git -C repo worktree remove --force $d/wt; done", "for d in {a}/wt {b}/wt; do git worktree remove --force \"$d\"; done",
    "A={a}; B={b}; git worktree remove --force $A/wt && git worktree remove --force $B/wt",
])
def test_two_folders_one_call_made_may_go_in_one_command(w, command):
    a, b = w.folder(), w.folder()
    w.said("A=$(mktemp -d); B=$(mktemp -d); echo $A $B", f"{a} {b}\n")
    assert w.bash(command.replace("{a}", a).replace("{b}", b)) == (0, ""), command


@pytest.mark.parametrize("command", [
    "for d in {a} {o}; do git worktree remove --force $d/wt; done", "for d in {a} $(ls -d /tmp/x*); do git worktree remove --force $d/wt; done",
    "for d in {a} /tmp/tmp.*; do git worktree remove --force $d/wt; done", "for d in {a} $OTHER; do git worktree remove --force $d/wt; done",
    "for d in {a} {b}; do git worktree remove --force $d/wt; git worktree remove --force $e/wt; done",
    "while read d; do git worktree remove --force $d/wt; done <<EOF\n{a}\n{o}\nEOF",
    "for d in " + "{a} " * 400 + "{o}; do git worktree remove --force $d/wt; done",
])
def test_a_loop_with_one_folder_not_its_own_stays_refused(w, command):
    a, b, other = w.folder(), w.folder(), w.folder()
    w.said("A=$(mktemp -d); B=$(mktemp -d); echo $A $B", f"{a} {b}\n")
    assert refused(w.bash(command.replace("{a}", a).replace("{b}", b).replace("{o}", other))), command


# A path written from the folder the call stands in: `cd <scratch>/repo; git worktree remove --force ../wt`.

@pytest.mark.parametrize("command", [
    "cd {d}/repo; git show --stat | grep tests/; git worktree remove --force ../wt; canopy agent set --slug ada",
    "cd {d} && git -C repo worktree remove --force ../wt", "cd {d}\ngit -C repo worktree remove ../wt --force\nnohup bash -c 'cd repo; x' &",
    "S={d}; cd $S; git -C repo worktree remove --force ../wt", "# tidy up\ncd '{d}/repo' || exit 1\ngit worktree remove -f ../wt",
    "cd {d}/repo; for w in wt wt2; do git worktree remove --force ../$w; done; git branch -D a", "cd {d}; git worktree remove --force ./wt", "git -C {d}/repo worktree remove --force ../wt",
])
def test_a_path_from_where_the_call_stands_may_go(w, command):
    """Refused twice after a full path was let through, each time with the other work in the call."""
    d = w.folder()
    (Path(d) / "repo").mkdir()
    w.said(MAKE, d)
    assert w.bash(command.replace("{d}", d)) == (0, ""), command


def test_a_path_from_the_folder_the_session_stands_in_may_go(w):
    d = w.folder()
    (Path(d) / "repo").mkdir()
    w.said(MAKE, d)
    assert w.bash("git worktree remove --force ../wt", cwd=f"{d}/repo") == (0, "")
    assert refused(w.bash("git worktree remove --force ../wt"))


@pytest.mark.parametrize("command", [
    "cd {o}/repo; git worktree remove --force ../wt", "cd {d}/repo; git worktree remove --force ../../{oname}/wt",
    "cd {d}/repo; git worktree remove --force wt",                          # git takes any worktree whose path ends so
    "cd {d}/none; git worktree remove --force ../wt", "(cd {d}/repo); git worktree remove --force ../wt",
    "cd {d}/repo & git worktree remove --force ../wt", "cd {d}/repo | cat; git worktree remove --force ../wt",
    "false && cd {d}/repo; git worktree remove --force ../wt", "cd {d}/repo; cd {o}/repo; git worktree remove --force ../wt",
    "cd {d}/repo; cd -; git worktree remove --force ../wt", "cd {d}/repo; env -C {o}/repo git worktree remove --force ../wt",
    "cd {d}/repo; for i in 1 2; do git worktree remove --force ../wt; cd {o}/repo; done", "cd {d}/link; git worktree remove --force ../wt",
    "cd {d}/repo; for w in wt ../{oname}/wt; do git worktree remove --force ../$w; done", "for f in {d}/repo {o}/repo; do cd $f; git worktree remove --force ../wt; done",
    "cd {d}/repo; for w in wt $OTHER; do git worktree remove --force ../$w; done", "cd {d}/repo; f() { cd {o}/repo; }; f; git worktree remove --force ../wt", "cd $X; git worktree remove --force ../wt",
    "cd {d}/repo; bash -c 'cd {o}/repo; git worktree remove --force ../wt'", "cd {d}/repo; git -C $X worktree remove --force ../wt",
    "cd {d}/repo; git worktree remove --force ../*", "cd {d}/repo; git -C {o}/repo worktree remove --force ../wt",
    "cd repo; git worktree remove --force ../wt", "cd {d}/repo; git --git-dir={o}/repo -C {o}/repo worktree remove --force ../wt",
])
def test_a_path_from_a_folder_that_is_not_certain_stays_refused(w, command):
    mine, other = w.folder(), w.folder()
    for folder in (mine, other):
        (Path(folder) / "repo").mkdir()
    os.symlink(other + "/repo", mine + "/link")
    w.said(MAKE, mine)
    done = command.replace("{d}", mine).replace("{oname}", os.path.basename(other)).replace("{o}", other)
    assert refused(w.bash(done)), command


def test_where_the_agents_rule_lets_a_full_path_go_the_same_path_from_there_may_too(w, tmp_path):
    """An agent's rule can name a folder it lets go, such as the session's scratchpad: how it is written changes nothing."""
    pad, other = tmp_path / "scratchpad", tmp_path / "elsewhere"
    for folder in (pad, other):
        (folder / "repo").mkdir(parents=True)
        (folder / "wt").mkdir()
    rule = {**DENY[0], "pattern": r"git\b[^\n]*\bworktree\s+remove\b(?!\s+--force\s+\S+/scratchpad/)[^\n;&|]*\s--force\b"}
    (w.repo / "config" / "gating.json").write_text(json.dumps({"slug": "ada", "channels": [], "deny": [rule], "approve": []}))
    assert w.bash(f"git worktree remove --force {pad}/wt") == (0, "")
    assert w.bash(f"cd {pad}; git -C repo worktree remove --force ../wt") == (0, "")
    assert refused(w.bash(f"cd {other}; git -C repo worktree remove --force ../wt"))
    assert refused(w.bash(f"cd {pad}; git -C repo worktree remove --force ../wt; git -C {other}/repo worktree remove --force ../wt"))
