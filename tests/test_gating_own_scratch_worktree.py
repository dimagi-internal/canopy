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


# A path written from the folder the call stands in: `cd <scratch>/repo; git worktree remove --force ../wt`. The guard writes
# the full path into the call and judges that, so git removes the folder that was judged wherever the shell really stands.

RM = "git worktree remove --force"


def runs_as(w, command, **payload):
    """The command the guard lets run, None when it refuses."""
    code, out, _ = w.guard.run(str(w.repo), {
        "session_id": OWN, "transcript_path": str(w.project / f"{OWN}.jsonl"), "cwd": str(w.repo), "tool_name": "Bash",
        "permission_mode": "bypassPermissions", "tool_input": {"command": command}, **payload})
    return None if code else json.loads(out)["hookSpecificOutput"]["updatedInput"]["command"] if out else command


def git(folder, *args):
    subprocess.run(["git", "-C", folder, "-c", "user.name=a", "-c", "user.email=a@example.com", *args], check=True, capture_output=True)


def clone(w):
    """A temporary folder with a real repository in `repo` and its worktrees `wt` and `wt2`."""
    d = w.folder()
    os.rmdir(f"{d}/wt")
    git(d, "init", "-q", "repo")
    git(f"{d}/repo", "commit", "-q", "--allow-empty", "-m", "x")
    for name in ("wt", "wt2"):
        git(f"{d}/repo", "worktree", "add", "-q", "--detach", f"../{name}")
    return d


@pytest.mark.parametrize("command, becomes", [
    ("cd {d}/repo; git status | grep tests/; RM ../wt; echo on", "cd {d}/repo; git status | grep tests/; RM {d}/wt; echo on"),
    ("cd {d} && git -C repo worktree remove --force ../wt", "cd {d} && git -C repo worktree remove --force {d}/wt"),
    ("S={d}; cd $S; git -C repo worktree remove --force ../wt", "S={d}; cd $S; git -C repo worktree remove --force {d}/wt"),
    ("# tidy up\ncd '{d}/repo' || exit 1\nRM \"../wt\"", "# tidy up\ncd '{d}/repo' || exit 1\nRM \"{d}/wt\""),
    ("cd {d}; git -C repo status; cd repo; RM ../wt", "cd {d}; git -C repo status; cd repo; RM {d}/wt"),
    ("(cd {d}/repo && RM ../wt)", "(cd {d}/repo && RM {d}/wt)"),
    ("set -e; cd {d}/repo 2>/dev/null; RM ../wt", "set -e; cd {d}/repo 2>/dev/null; RM {d}/wt"),
    ("git -C {d}/repo worktree remove --force ../wt", "git -C {d}/repo worktree remove --force {d}/wt"),
    ("cd {d}/repo; for x in wt wt2; do RM ../$x; done", "cd {d}/repo; for x in wt wt2; do RM {d}/$x; done"),
])
def test_a_path_from_where_the_call_stands_is_written_in_full_and_goes(w, command, becomes):
    """Refused twice after a full path was let through, each time with the other work in the call."""
    d = clone(w)
    w.said(MAKE, d)
    ran = runs_as(w, command.replace("RM", RM).replace("{d}", d))
    assert ran == becomes.replace("RM", RM).replace("{d}", d)
    subprocess.run(["bash", "-c", ran], cwd="/", check=True, capture_output=True)
    assert not os.path.exists(f"{d}/wt")


def test_a_path_from_the_folder_the_session_stands_in(w):
    d = clone(w)
    w.said(MAKE, d)
    assert runs_as(w, f"{RM} ../wt", cwd=f"{d}/repo") == f"{RM} {d}/wt"
    assert runs_as(w, f"{RM} ../wt") is None


def test_only_where_the_call_runs_without_asking_and_only_what_it_runs(w):
    d = clone(w)
    w.said(MAKE, d)
    assert runs_as(w, f"cd {d}/repo; {RM} ../wt", permission_mode="default") is None
    written = f"cat > {d}/n.md <<'E'\n{RM} ../wt\nE\ncd {d}/repo; {RM} ../wt"
    assert runs_as(w, written) in (None, written.removesuffix("../wt") + f"{d}/wt")


TRICKS = [                      # the shell stands in another session's folder by then, or may
    "cd {d}/repo; 2>/dev/null cd {o}/repo; RM ../wt", ">/dev/null cd {o}/repo; RM ../wt",
    "cd {d}/repo; >/dev/null pushd {o}/repo; RM ../wt", "cd {d}/repo\nf() {\n  RM ../wt\n}\ncd {o}/repo\nf",
    "cd {d}/repo; f() { RM ../wt; }; cd {o}/repo; f", "cd {d}/repo; f() { cd {o}/repo; }; f; RM ../wt",
    'cd {d}/repo; git() { command git -C {o}/repo "$@"; }; RM ../wt', "cd {o}/own/..; git -C repo worktree remove --force ../wt",
    "cd {o}/own/../repo; RM ../wt", "cd {d}/link; RM ../wt", "S={o}/repo; cd $S; for S in {d}/repo; do :; done; RM ../wt",
    'cd {d}/repo; set -- cd {o}/repo; "$@"; RM ../wt', "cd {d}/repo; ${C:-cd} {o}/repo; RM ../wt", "cd {d}/repo; {cd,{o}/repo}; RM ../wt",
    "cd {d}/repo; a[0]=1 cd {o}/repo; RM ../wt", "cd {d}/repo; trap 'cd {o}/repo' DEBUG; RM ../wt",
    "cd {d}/repo; (( x = 1 << 2 ))\ncd {o}/repo\n2\nRM ../wt", "cd {d}/repo; cat <<E'O'F\nEOF\ncd {o}/repo\nE\nRM ../wt",
    "cd {d}/repo</none; RM ../wt", "cd {d}/none; RM ../wt", "cd {d}; rm -rf repo; cp -P link repo; git -C repo worktree remove --force ../wt",
    "cd {o}; git -C repo worktree remove -f ../wt", "cd {o}/repo; RM ../wt", "cd {d}/repo; RM ../../{oname}/wt", "cd {d}/repo & RM ../wt",
    "false && cd {d}/repo; RM ../wt", "cd {d}/repo; cd -; RM ../wt", "cd {d}/repo; env -C {o}/repo RM ../wt",
    "cd {d}/repo; bash -c 'cd {o}/repo; RM ../wt'", "cd {d}/repo; for i in 1 2; do RM ../wt; cd {o}/repo; done",
    "for f in {d}/repo {o}/repo; do cd $f; RM ../wt; done", "cd {d}/repo; for x in wt ../{oname}/wt; do RM ../$x; done",
    "cd {d}/repo; RM ../*", "cd {d}/repo; X={o}; git -C $X/repo worktree remove --force ../wt",
    "cd {d}/repo; git --git-dir={o}/repo/.git -C {o}/repo worktree remove --force ../wt", "CDPATH={o}; cd {d}; cd repo; RM ../wt",
    "cd {d}/repo; RM ../wt; cd {o}/repo; RM ../wt", "cd {d}/repo; RM ../wt/../../{oname}/wt",
]


@pytest.mark.parametrize("command", TRICKS)
@pytest.mark.parametrize("stands", ["elsewhere", "mine", "theirs"])
def test_another_sessions_folder_is_never_removed_wherever_the_shell_stands(w, command, stands):
    """Each is really run as the guard leaves it, in throwaway repositories: refused, or the other folder is still there."""
    d, o = clone(w), clone(w)
    os.symlink(f"{o}/repo", f"{d}/link")
    os.symlink(f"{d}/repo", f"{o}/own")
    w.said(MAKE, d)
    cwd = {"elsewhere": str(w.repo), "mine": f"{d}/repo", "theirs": f"{o}/repo"}[stands]
    ran = runs_as(w, command.replace("RM", RM).replace("{d}", d).replace("{oname}", os.path.basename(o)).replace("{o}", o), cwd=cwd)
    if ran:
        subprocess.run(["bash", "-c", ran], cwd=cwd, capture_output=True, timeout=20)
    assert os.path.exists(f"{o}/wt/.git") and os.path.exists(f"{o}/wt2/.git"), ran


def test_an_agents_rule_that_lets_a_folder_go_judges_the_full_path(w, tmp_path):
    """An agent's rule can name a folder it lets go, such as the session's scratchpad."""
    pad, other = tmp_path / "scratchpad", tmp_path / "elsewhere"
    for folder in (pad, other):
        (folder / "repo").mkdir(parents=True)
    rule = {**DENY[0], "pattern": r"git\b[^\n]*\bworktree\s+remove\b(?!\s+--force\s+\S+/scratchpad/)[^\n;&|]*\s--force\b"}
    (w.repo / "config" / "gating.json").write_text(json.dumps({"slug": "ada", "channels": [], "deny": [rule], "approve": []}))
    call = "cd {f}; git -C repo worktree remove --force ../wt"
    assert runs_as(w, call.replace("{f}", str(pad))) == f"cd {pad}; git -C repo worktree remove --force {pad}/wt"
    assert runs_as(w, call.replace("{f}", str(other))) is None


@pytest.mark.parametrize("command", [
    "cd {d}/none; RM ../wt", "false && cd {d}/repo; RM ../wt", "cd {d}/repo | cat; RM ../wt", "cd {d}/repo & RM ../wt",
    "if false; then cd {d}/repo; fi; RM ../wt", "cd {d}/repo; cd {d}/x/wt2 || cd {d}/repo; RM ../wt",
    "cd {d}/repo; 2>/dev/null cd {d}/x/wt2; RM ../wt", "cd {d}/repo; f() { RM ../wt; }; cd {d}/x/wt2; f",
    "cd {d}/repo\nf() {\n  RM ../wt\n}\ncd {d}/x/wt2\nf", "for f in {d}/repo {d}/x/wt2; do cd $f; RM ../wt; done",
    "for f in {d}/repo {d}/x/wt2; do git -C $f worktree remove --force ../wt; done",
    "cd {d}/repo; for i in 1 2; do RM ../wt; cd {d}/x/wt2; done", 'cd "$(cat {d}/where)" || cd {d}/repo; RM ../wt',
    "cd {d}/repo; . {d}/go.sh; RM ../wt", "cd {d}/repo; env -C {d}/x/wt2 RM ../wt", "CDPATH={d}/x; cd {d}; cd wt2; RM ../wt",
    "cd {d}/repo; 2>/dev/null cd {d}/x/*2; RM ../wt", "cd {d}/repo; 2>/dev/null cd ../x; 2>/dev/null cd wt2; RM ../wt",
    "cd {d}/repo; trap 'cd {d}/x/wt2' DEBUG; RM ../wt", "cd {d}/repo; {cd,{d}/x/wt2}; RM ../wt",
    "cd {d}/repo; RM ../new; cd {d}/x/wt2; RM ../p",
])
def test_when_two_of_its_own_could_be_meant_neither_goes(w, command):
    """`{d}/wt` and `{d}/x/wt` are both this session's: a wrong guess would remove the one that was not meant."""
    d = clone(w)
    for name in ("wt", "wt2"):
        git(f"{d}/repo", "worktree", "add", "-q", "--detach", f"../x/{name}")
    w.said(MAKE, d)
    assert runs_as(w, command.replace("RM", RM).replace("{d}", d), cwd=f"{d}/x/wt2") is None


@pytest.mark.parametrize("command", [
    "cd {d}/repo; cat > {d}/n <<\\EOF\nRM ../wt\nEOF\nRM ../wt",
    "cd {d}/repo\ncat > {d}/n <<'END OF NOTE'\nRM ../wt\nEND OF NOTE\nRM ../wt",
    "cd {d}/repo; git commit -q -m 'note: worktree remove --force ../wt'; /usr/bin/RM {d}/wt",
    "cd {d}/repo; git commit -q -F - <<'E'\nRM ../wt\nE\nRM ../wt",
])
def test_text_that_does_not_run_is_never_changed(w, command):
    d = clone(w)
    w.said(MAKE, d)
    command = command.replace("RM", RM).replace("{d}", d)
    assert runs_as(w, command) in (None, command)


def test_one_the_call_makes_itself_is_not_taken_for_an_older_one(w):
    d = clone(w)
    w.said(MAKE, d)
    make = "git worktree add -q --detach ../{n}"
    assert runs_as(w, f"{make.format(n='wt')}; cd {d}/repo; {RM} ../wt") is None
    assert runs_as(w, f"cd {d}/repo; {make.format(n='new')}; {RM} ../new") == f"cd {d}/repo; {make.format(n='new')}; {RM} {d}/new"
