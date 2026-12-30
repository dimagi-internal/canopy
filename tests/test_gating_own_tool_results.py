"""An agent's rail on Claude Code's session files lets the running session read its OWN saved results and notes.

When a tool answers with more than fits, Claude Code saves the answer under
`<project>/<session id>/tool-results/` and tells the agent to read it there. An agent whose rail
refuses `~/.claude/projects` (its machine holds other people's sessions) could then never read an
answer it had just been given. The engine lets such a rail pass for exactly that folder of exactly
the running session, known from the hook's own input. Everything else under the rail stays refused,
and so does this in a learning run, whose reads are counted by canopy-web.

Run: uv run --extra browser pytest tests/test_gating_own_tool_results.py
"""
import importlib.machinery
import importlib.util
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

PLUGIN = Path(__file__).parent.parent / "plugins" / "canopy"
OWN = "11111111-aaaa-4bbb-8ccc-222222222222"
OTHER = "99999999-aaaa-4bbb-8ccc-222222222222"
TURN = "33333333-aaaa-4bbb-8ccc-222222222222"
RAIL = "own rail: session files"
DENY = [
    {"tool": "Bash", "message": RAIL,
     "pattern": r"(?:~|\$HOME|\$\{HOME\}|/[^\s\"']+)/\.claude/projects\b"},
    {"tool": "Read", "message": RAIL, "pattern": r"/\.claude/projects/"},
    {"tool": "Grep", "message": RAIL, "pattern": r"/\.claude/projects\b"},
    {"tool": "Glob", "message": RAIL, "pattern": r"/\.claude/projects\b"},
]


def _load():
    loader = importlib.machinery.SourceFileLoader(
        "gating_guard_own_results", str(PLUGIN / "agent-core" / "gating_guard.py"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    guard = importlib.util.module_from_spec(spec)
    loader.exec_module(guard)
    return guard


class World:
    """A home with two sessions of one project, and an agent whose rail covers them both."""

    def __init__(self, tmp_path, monkeypatch):
        self.monkeypatch = monkeypatch
        self.home = tmp_path / "home"
        self.project = self.home / ".claude" / "projects" / "-work"
        self.folder = self.project / OWN / "tool-results"
        for sid in (OWN, OTHER):
            (self.project / sid / "tool-results").mkdir(parents=True)
            (self.project / sid / "tool-results" / "big.txt").write_text(f"answer of {sid}")
            (self.project / f"{sid}.jsonl").write_text("{}")
        self.file = self.folder / "big.txt"
        self.repo = tmp_path / "agent"
        (self.repo / "config").mkdir(parents=True)
        self.rails(DENY)
        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.setenv("CANOPY_PLUGIN_DIR", str(PLUGIN))
        for name in ("CANOPY_TURN_ID", "CANOPY_REQUESTED_BY", "CLAUDE_CODE_SESSION_ID", "CLAUDE_PROJECT_DIR"):
            monkeypatch.delenv(name, raising=False)
        self.guard = _load()

    def rails(self, deny):
        (self.repo / "config" / "gating.json").write_text(
            json.dumps({"slug": "ada", "channels": [], "deny": deny, "approve": []}))

    def turn(self, **envelope):
        """A cloud runner's turn, with the envelope canopy wrote for it (none: no file)."""
        self.monkeypatch.setenv("CANOPY_TURN_ID", TURN)
        self.monkeypatch.setenv("CANOPY_REQUESTED_BY", "")
        if envelope:
            path = self.home / ".canopy" / "caller" / f"{TURN}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"turn_id": TURN, **envelope}))

    def call(self, tool, tool_input, **payload):
        base = {"session_id": OWN, "transcript_path": str(self.project / f"{OWN}.jsonl"),
                "cwd": str(self.repo), "tool_name": tool, "tool_input": tool_input}
        base.update(payload)
        base = {k: v for k, v in base.items() if v is not None}
        code, _, err = self.guard.run(str(self.repo), base)
        return code, err

    def bash(self, command, **payload):
        return self.call("Bash", {"command": command}, **payload)

    def read(self, path, **payload):
        return self.call("Read", {"file_path": str(path)}, **payload)


@pytest.fixture
def w(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def refused(result):
    code, err = result
    return code == 2 and RAIL in err


# ── what opens ──

def test_the_running_session_reads_its_own_saved_result(w):
    assert w.read(w.file) == (0, "")
    assert w.call("Grep", {"pattern": "x", "path": str(w.file)}) == (0, "")
    assert w.call("Grep", {"pattern": "x", "path": str(w.folder)}) == (0, "")


@pytest.mark.parametrize("command", [
    "jq '.rows[0]' {file}",
    "jq '.rows[0]' '{file}' | head -5",
    "jq '.parent, .rows[].parent_id' {file}",
    'head -c 400 "{file}"; echo done',
    "cd /work && grep -c name {file}",
    "ls -la {folder}/",
    "grep -rn name {folder}",
    "cat ~/.claude/projects/-work/{own}/tool-results/big.txt",
    "cat $HOME/.claude/projects/-work/{own}/tool-results/big.txt",
    "python3 - <<'E'\nimport json\nprint(json.load(open('{file}'))['n'])\nE",
    "python3 -c 'import sys; print(open(sys.argv[1]).read()[:9])' {file}",
])
def test_the_shell_reads_it_too(w, command):
    command = command.replace("{file}", str(w.file)).replace("{folder}", str(w.folder)).replace("{own}", OWN)
    assert w.bash(command) == (0, ""), command


def test_an_ordinary_cloud_turn_reads_it(w):
    w.turn(brain_run=None)
    assert w.read(w.file) == (0, "")
    assert w.bash(f"jq . {w.file}") == (0, "")


# ── what stays refused ──

def test_its_own_transcript_stays_refused(w):
    own = w.project / f"{OWN}.jsonl"
    assert refused(w.read(own))
    assert refused(w.bash(f"tail -5 {own}"))
    assert refused(w.bash(f"jq . {w.file}; tail -5 {own}"))


def test_anything_else_in_its_own_session_folder_stays_refused(w):
    beside = w.project / OWN / "subagents" / "agent-1.jsonl"
    beside.parent.mkdir()
    beside.write_text("{}")
    assert refused(w.read(beside))
    assert refused(w.bash(f"cat {beside}"))
    assert refused(w.bash(f"ls {w.project / OWN}"))


def test_another_sessions_files_stay_refused(w):
    theirs = w.project / OTHER / "tool-results" / "big.txt"
    for path in (theirs, w.project / f"{OTHER}.jsonl"):
        assert refused(w.read(path))
        assert refused(w.bash(f"cat {path}"))
        assert refused(w.bash(f"cat {w.file} {path}")), "its own file beside it opens nothing"
    assert refused(w.call("Grep", {"pattern": "x", "path": str(theirs.parent)}))


@pytest.mark.parametrize("command", [
    "cat {folder}/../../{other}/tool-results/big.txt",
    "cat {folder}/../../{own}.jsonl",
    "cat {file} && cat {folder}/..",
    "ls {folder} ../..",
    "cd {folder} && cat big.txt",
    "cd {folder} && ls ../..",
    "pushd {folder}; ls",
    "cat {folder}/*",
    "cat {folder}/big.tx?",
    "cat {folder}/[b]ig.txt",
    "cat {folder}{,/../../{other}}/big.txt",
    "cat '{folder}'/*",
    'cat "{folder}/"".""./x"',
    "cat {folder}-old/big.txt",
    "ls $(dirname {folder})",
    "F={file}; ls ${F%/*/*}",
    "python3 -c \"from pathlib import Path; print(list(Path('{folder}').parent.iterdir()))\"",
    "python3 - <<'E'\nfrom pathlib import Path\np = Path('{file}')\nq = p.parent\nprint(q)\nE",
    "grep -rn name {project}",
    "grep -rn name {project}/*/tool-results/",
    "find {project} -name 'big.txt'",
    "find ~/.claude/projects -path '*{own}/tool-results*'",
    "cat ~/.claude/projects/*/{own}/tool-results/big.txt",
])
def test_path_tricks_stay_refused(w, command):
    for name, value in (("file", w.file), ("folder", w.folder), ("project", w.project),
                        ("own", OWN), ("other", OTHER)):
        command = command.replace("{" + name + "}", str(value))
    assert refused(w.bash(command)), command


def test_path_tricks_through_the_file_tools_stay_refused(w):
    assert refused(w.read(f"{w.folder}/../../{OTHER}/tool-results/big.txt"))
    assert refused(w.read(f"{w.folder}/../../{OWN}.jsonl"))
    assert refused(w.call("Grep", {"pattern": "x", "path": str(w.project)}))
    assert refused(w.call("Grep", {"pattern": "x", "path": f"{w.folder}/.."}))
    assert refused(w.call("Glob", {"pattern": "../../*", "path": str(w.folder)}))
    assert refused(w.call("Glob", {"pattern": "*.txt", "path": str(w.folder)})), "a glob is never read"
    assert refused(w.read(w.folder))
    assert refused(w.call("Glob", {"pattern": f"{w.project}/*/tool-results/*"}))


def test_a_link_out_of_the_folder_stays_refused(w):
    link = w.folder / "link.txt"
    link.symlink_to(w.project / f"{OTHER}.jsonl")
    assert refused(w.read(link))
    assert refused(w.bash(f"cat {link}"))
    assert refused(w.bash(f"grep -R x {w.folder}")), "a folder holding a link is not read whole"
    assert w.read(w.file) == (0, ""), "the real file beside it still is"


def test_a_folder_that_is_itself_a_link_stays_refused(w):
    w.file.unlink()
    w.folder.rmdir()
    w.folder.symlink_to(w.project / OTHER / "tool-results")
    assert refused(w.read(w.file))
    assert refused(w.bash(f"cat {w.file}"))


def test_the_session_is_the_hooks_never_the_commands(w):
    theirs = w.project / OTHER / "tool-results" / "big.txt"
    w.monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", OTHER)
    assert refused(w.read(theirs))
    assert refused(w.bash(f"CLAUDE_CODE_SESSION_ID={OTHER} cat {theirs}"))
    assert refused(w.bash(f"cat {w.project}/$CLAUDE_CODE_SESSION_ID/tool-results/big.txt"))
    assert refused(w.call("Read", {"file_path": str(theirs), "session_id": OTHER}))


@pytest.mark.parametrize("payload", [
    {"session_id": None},
    {"session_id": ""},
    {"session_id": "*"},
    {"session_id": "../" + OTHER},
    {"transcript_path": None},
    {"transcript_path": ""},
    {"transcript_path": f"/elsewhere/{OWN}.jsonl"},
    {"session_id": OTHER},
])
def test_a_session_it_cannot_identify_stays_refused(w, payload):
    assert refused(w.read(w.file, **payload))
    assert refused(w.bash(f"cat {w.file}", **payload))


def test_only_a_plain_transcript_path_under_claudes_projects_names_a_session(w, tmp_path):
    folder = w.guard.own_folders
    assert folder({"session_id": OWN, "transcript_path": str(w.project / f"{OWN}.jsonl")}) == [str(w.folder)]
    assert not folder({"session_id": OWN, "transcript_path": f"{w.project}/../-work/{OWN}.jsonl"})
    assert not folder({"session_id": OTHER, "transcript_path": str(w.project / f"{OWN}.jsonl")})
    elsewhere = tmp_path / "copied" / "-work"
    (elsewhere / OWN / "tool-results").mkdir(parents=True)
    assert not folder({"session_id": OWN, "transcript_path": str(elsewhere / f"{OWN}.jsonl")})


@pytest.mark.parametrize("envelope", [
    {"brain_run": {"run": 7}},
    {"who": "an envelope that does not say"},
    {},
], ids=["a learning run", "does not say", "no envelope"])
def test_a_learning_run_or_a_turn_that_may_be_one_stays_refused(w, envelope):
    w.turn(**envelope)
    assert refused(w.read(w.file))
    assert refused(w.bash(f"cat {w.file}"))


def test_a_shared_runner_without_a_turn_stays_refused(w):
    w.monkeypatch.setenv("CANOPY_REQUESTED_BY", "")
    assert refused(w.read(w.file))


def test_canopys_own_rails_on_saved_results_still_hold(w):
    """A saved brain_read page and a copy of session text on a shared runner."""
    w.turn(brain_run=None)
    page = w.folder / ("mcp-canopy-brain_" + "read-1.txt")
    page.write_text("{}")
    assert w.read(page)[0] == 2
    assert w.bash(f"cp {w.file} /tmp/copy.txt")[0] == 2


def test_a_rail_that_names_saved_results_itself_is_left_alone(w):
    w.rails([{"tool": "Read", "message": RAIL, "pattern": r"/\.claude/projects/.*tool-results/"}])
    assert refused(w.read(w.file))


def test_a_refusal_near_the_own_folder_says_what_works(w):
    _, err = w.bash(f"cat {w.folder}/*")
    assert str(w.folder) in err and "plain" in err
    _, err = w.bash(f"cat {w.project / OTHER}/tool-results/big.txt")
    assert "plain" not in err


# ── its own notes: `<project>/memory/` ──

@pytest.fixture
def notes(w):
    """The running project's memory folder with one note, and another project's beside it."""
    for project in (w.project, w.project.parent / "-other"):
        (project / "memory").mkdir(parents=True)
        (project / "memory" / "note.md").write_text(f"a note of {project.name}")
    return w.project / "memory"


def test_the_running_session_reads_and_corrects_its_own_notes(w, notes):
    note = notes / "note.md"
    assert w.read(note) == (0, "")
    assert w.call("Grep", {"pattern": "x", "path": str(notes)}) == (0, "")
    for command in (f"cat {note}", f"ls {notes}/", f"grep -rn x {notes}", f"sed -i s/a/b/ {note}",
                    "cat ~/.claude/projects/-work/memory/note.md", f"diff {note} {w.file}"):
        assert w.bash(command) == (0, ""), command
    w.turn(brain_run=None)
    assert w.read(note) == (0, "")


def test_notes_open_without_any_saved_result(w, notes):
    w.file.unlink()
    w.folder.rmdir()
    assert w.read(notes / "note.md") == (0, "")


def test_other_notes_and_session_files_stay_refused(w, notes):
    note, theirs = notes / "note.md", w.project.parent / "-other" / "memory" / "note.md"
    assert refused(w.read(theirs))
    assert refused(w.read(f"{notes}/../{OTHER}.jsonl"))
    for command in (f"cat {theirs}", f"cat {note} {theirs}", f"cat {note} {w.project / OTHER}.jsonl",
                    f"cat {notes}/../{OTHER}.jsonl", f"cat {notes}/*", f"cd {notes} && cat ../{OTHER}.jsonl",
                    f"ls $(dirname {notes})", "cat ~/.claude/projects/*/memory/note.md",
                    f"diff {w.file} {notes}/../{OTHER}.jsonl"):
        assert refused(w.bash(command)), command


def test_a_linked_note_or_folder_stays_refused(w, notes):
    link = notes / "link.md"
    link.symlink_to(w.project / f"{OTHER}.jsonl")
    assert refused(w.read(link))
    assert refused(w.bash(f"grep -R x {notes}"))
    link.unlink()
    (notes / "note.md").unlink()
    notes.rmdir()
    notes.symlink_to(w.project.parent / "-other" / "memory")
    assert refused(w.read(notes / "note.md"))


def test_a_learning_run_does_not_read_notes(w, notes):
    w.turn(brain_run={"run": 7})
    assert refused(w.read(notes / "note.md"))
    assert refused(w.bash(f"cat {notes}/note.md"))


def test_a_rail_that_names_the_memory_folder_is_left_alone(w, notes):
    w.rails([{"tool": "Read", "message": RAIL, "pattern": r"/\.claude/projects/.*(memory|jsonl)"}])
    assert refused(w.read(notes / "note.md"))


# ── a linked git worktree: Claude Code keeps its notes under the main checkout's project ──

def _flat(path):
    return "".join(c if c.isascii() and c.isalnum() else "-" for c in str(path))


@pytest.fixture
def worktree(w, tmp_path):
    """The session runs in a linked worktree; the notes sit in the main checkout's project folder."""
    main, tree = tmp_path / "main", tmp_path / "tree"
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "init", "-q", str(main)], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], cwd=main, check=True)
    subprocess.run([*git, "worktree", "add", "-q", "--detach", str(tree)], cwd=main, check=True)
    projects = w.project.parent
    (projects / _flat(tree)).mkdir()
    for project in (_flat(main), "-other"):
        (projects / project / "memory").mkdir(parents=True)
        (projects / project / "memory" / "note.md").write_text("a note")
    w.monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tree))
    here = {"transcript_path": str(projects / _flat(tree) / f"{OWN}.jsonl")}
    return SimpleNamespace(main=main, tree=tree, projects=projects, here=here,
                           note=projects / _flat(main) / "memory" / "note.md")


def test_a_worktree_session_reads_the_notes_of_its_main_checkout(w, worktree):
    assert w.read(worktree.note, **worktree.here) == (0, "")
    assert w.bash(f"cat {worktree.note}", **worktree.here) == (0, "")
    assert w.bash(f"cat {worktree.note} 2>/dev/null | head -60; git status", **worktree.here) == (0, "")


def test_a_worktree_session_reads_no_other_projects_notes_or_sessions(w, worktree):
    assert refused(w.read(worktree.projects / "-other" / "memory" / "note.md", **worktree.here))
    theirs = worktree.note.parent.parent / f"{OTHER}.jsonl"
    theirs.write_text("{}")
    assert refused(w.read(theirs, **worktree.here))
    assert refused(w.bash(f"cat {worktree.note} {theirs}", **worktree.here))


def test_only_a_worktree_git_itself_links_both_ways_counts(w, worktree):
    back = next((worktree.main / ".git" / "worktrees").iterdir()) / "gitdir"
    linked = back.read_text()
    back.write_text("/somewhere/else/.git\n")
    assert refused(w.read(worktree.note, **worktree.here)), "the main checkout does not name this worktree"
    back.write_text(linked)
    w.monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(worktree.main))
    assert refused(w.read(worktree.note, **worktree.here)), "the folder is not the one the transcript is kept for"


# ── a file that is not there is said to be not there ──

@pytest.fixture
def gone(w, notes):
    return notes / "NOT_THERE.md"


def not_there(result, path):
    code, err = result
    return code == 2 and RAIL not in err and f"there is no {path}" in err


def test_a_missing_note_is_said_to_be_missing(w, gone):
    assert not_there(w.read(gone), gone)
    assert not_there(w.call("Grep", {"pattern": "x", "path": str(gone)}), gone)
    assert not_there(w.bash(f"cat {gone}"), gone)
    assert not_there(w.bash(f"head -5 '{gone}' 2>/dev/null; echo done"), gone)
    assert not_there(w.bash("cat ~/.claude/projects/-work/memory/NOT_THERE.md"), gone)


def test_a_missing_saved_result_is_said_to_be_missing(w):
    assert not_there(w.read(w.folder / "no.txt"), w.folder / "no.txt")


def test_a_note_in_a_folder_not_made_yet_is_said_to_be_missing(w):
    path = w.project / "memory" / "MEMORY.md"
    assert not path.parent.exists()
    assert not_there(w.read(path), path)
    assert not_there(w.bash(f"cat {path}"), path)
    assert not_there(w.bash(f"ls {path.parent}/"), path.parent)


def test_a_missing_note_never_excuses_the_rest_of_the_call(w, gone):
    other = w.project / f"{OTHER}.jsonl"
    assert refused(w.bash(f"cat {gone} {other}"))
    assert refused(w.bash(f"cat {gone}; cd {gone.parent}; cat ../{OTHER}.jsonl"))
    assert refused(w.read(w.project / OTHER / "tool-results" / "no.txt"))
    assert refused(w.read(w.home / ".claude" / "projects" / "-other" / "memory" / "no.md"))


def test_a_linked_note_is_not_said_to_be_missing(w, notes):
    (notes / "link.md").symlink_to(w.project / f"{OTHER}.jsonl")
    (notes / "dangling.md").symlink_to(w.project / "nowhere")
    for name in ("link.md", "dangling.md"):
        result = w.read(notes / name)
        assert refused(result) and "not a link" in result[1]


def test_the_hint_is_true_of_a_folder_inside_and_of_one_not_made_yet(w, notes):
    (notes / "topics").mkdir()
    (notes / "topics" / "x.md").write_text("x")
    code, err = w.read(notes / "topics" / "x.md")
    assert code == 2 and "directly in it" in err and "nor in a folder inside it" in err
    (notes / "topics" / "x.md").unlink()
    (notes / "topics").rmdir()
    (notes / "note.md").unlink()
    notes.rmdir()
    code, err = w.bash(f"F={notes}/MEMORY.md; cat $F/")
    assert code == 2 and "by its full path as a plain word" in err


def test_a_link_above_the_folder_tells_nothing_of_where_it_leads(w):
    w.file.unlink()
    w.folder.rmdir()
    (w.project / OWN).rmdir()
    (w.project / OWN).symlink_to(w.project / OTHER)
    there = w.read(w.file)
    (w.project / OTHER / "tool-results" / "big.txt").unlink()
    (w.project / OTHER / "tool-results").rmdir()
    assert refused(there) and w.read(w.file) == there


def test_a_learning_run_is_not_told_what_is_there(w, gone):
    w.turn(brain_run={"id": 1})
    assert refused(w.read(gone))
