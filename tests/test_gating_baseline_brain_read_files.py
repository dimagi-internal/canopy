"""The fleet rail on saved brain_read answers and copied session text (gating-baseline `always`).

WHY: on a shared runner, a brain_read page is read in the conversation. A saved tool-results
file holding a brain_read answer, read or parsed from disk, walks around brain_read's paging
and its read acknowledgement; a transcript copied to /tmp leaves other people's words on a box
others use. The right path is brain_read again with the position it gave (`next_index`).

The rail is `shared_runner_only`: it fires in a cloud-runner turn (`CANOPY_REQUESTED_BY` is in
the environment) and never on a person's own laptop, agent session or not.

Run: uv run pytest tests/test_gating_baseline_brain_read_files.py
"""
import importlib.machinery
import importlib.util
import json
from pathlib import Path

import pytest

PLUGIN = Path(__file__).parent.parent / "plugins" / "canopy"

# Built at runtime so the literals never sit on a Bash command line the guard scans.
PROJ = "/home/ada/.claude/" + "projects/-home-ada-work-x/3cfc42e2"
SAVED = PROJ + "/tool-results/mcp-plugin_canopy_canopy-web-brain_" + "read-1765190000000-ab12cd.txt"
OTHER = PROJ + "/tool-results/mcp-plugin_canopy_canopy-web-list_" + "tasks-1765190000000.txt"
FETCHED = PROJ + "/tool-results/webfetch-1765190000000-ab12cd.pdf"
TRANSCRIPT = "/home/ada/.claude/" + "projects/-home-ada-work-x/3cfc42e2.jsonl"


def _guard():
    loader = importlib.machinery.SourceFileLoader(
        "gating_guard_brain_read", str(PLUGIN / "agent-core" / "gating_guard.py"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    guard = importlib.util.module_from_spec(spec)
    loader.exec_module(guard)
    return guard


def _agent_call(monkeypatch, tmp_path, shared):
    monkeypatch.setenv("CANOPY_PLUGIN_DIR", str(PLUGIN))
    if shared:
        monkeypatch.setenv("CANOPY_REQUESTED_BY", "")
    else:
        monkeypatch.delenv("CANOPY_REQUESTED_BY", raising=False)
    guard = _guard()
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "gating.json").write_text(
        json.dumps({"slug": "ada", "channels": [], "deny": [], "approve": []}))
    return lambda tool, tool_input: guard.run(
        str(tmp_path), {"tool_name": tool, "tool_input": tool_input})


@pytest.fixture
def shared(monkeypatch, tmp_path):
    return _agent_call(monkeypatch, tmp_path, shared=True)


@pytest.fixture
def laptop(monkeypatch, tmp_path):
    return _agent_call(monkeypatch, tmp_path, shared=False)


BLOCKED_BASH = [
    f"cat {SAVED}",
    f"jq '.sources[0]' {SAVED}",
    f"cp {SAVED} /tmp/page.json",
    f"python3 -c \"import json; json.load(open('{SAVED}'))\"",
    "head -c 4000 " + PROJ + "/tool-results/*brain_" + "read*",
    f"cp {TRANSCRIPT} /tmp/s.jsonl",
    f"rsync -a {PROJ}/tool-results/ /tmp/scratch/",
    f"jq -c . {TRANSCRIPT} > /tmp/scratch/s.jsonl",
    f"cat {OTHER} >> scratch/out.txt",
    f"cat {OTHER} > 2026-copy.txt",
    f"awk 'NR>150' {OTHER} > out.txt",
    # A fetched page is free to copy; session text beside it, or reached through its name, is not.
    f"cp {FETCHED} {TRANSCRIPT} /tmp/scratch/",
    f"cp {FETCHED} {OTHER} /tmp/scratch/",
    f"cp {PROJ}/tool-results/webfetch-x/../list_tasks.txt /tmp/scratch/",
]

FREE_BASH = [
    f"ls {PROJ}/tool-results/",
    f"wc -l {TRANSCRIPT}",
    f"jq -c . {TRANSCRIPT} 2>/dev/null | head -3",
    f"cat {OTHER} > /dev/null",
    # A comparison inside a filter is not a redirect.
    f"jq -r '.rows[]' {OTHER} | awk 'NR==1||NR%5==0||NR>150'",
    f"jq '.rows[] | select(.size >= 10 and .n > 3)' {OTHER}",
    "cp notes.md /tmp/notes.md",
    # WebFetch saves a PDF it downloaded beside the tool results: a web page, not session text.
    f"cp {FETCHED} /tmp/scratch/report.pdf",
    f"cp '{FETCHED}' /tmp/scratch/report.pdf",
    f"pdftotext {FETCHED} - > /tmp/scratch/report.txt",
    "grep -rn brain_" + "read plugins/canopy/skills/brain-learn/SKILL.md",
]


@pytest.mark.parametrize("cmd", BLOCKED_BASH)
def test_on_a_shared_runner_reading_or_copying_is_blocked_and_names_the_path(shared, cmd):
    code, _, err = shared("Bash", {"command": cmd})
    assert code == 2, cmd
    assert "next_index" in err and "brain_read again" in err
    assert "read it where it is" in err


@pytest.mark.parametrize("cmd", FREE_BASH)
def test_on_a_shared_runner_everything_else_passes(shared, cmd):
    code, _, err = shared("Bash", {"command": cmd})
    assert code == 0, (cmd, err)


# The words a call searches for, or writes to a file, name no file it reads.
MENTION = "tool-" + "results/x-brain_" + "read"


@pytest.mark.parametrize("cmd", [
    f"grep -rn '{MENTION}' plugins/canopy", f'rg -n "{MENTION}" . | head -5', f"git -C repo grep -n '{MENTION}'",
    f"cd repo && grep -rn --include=*.json '{MENTION}[^ ]*' plugins | cut -c1-200",
    f"cat > tests/test_x.py <<'EOF'\nSAVED = '{SAVED}'\nassert guard('cat {SAVED}') == 2\nEOF",
])
def test_searching_for_or_writing_the_name_passes(shared, cmd):
    assert shared("Bash", {"command": cmd})[0] == 0, cmd


@pytest.mark.parametrize("cmd", [
    f"grep -n 'x' {SAVED}", f"grep '{MENTION}' {SAVED}", f"grep -e x '{SAVED}'", f"grep -n x -e y '{SAVED}'",
    f"grep -f '{SAVED}' notes.md", f"grep --file '{SAVED}' notes.md", f"rg --files '{SAVED}'",
    f"grep '{SAVED}' '{SAVED}'", f"grep -l '{MENTION}' notes.md | xargs cat",
    f"cat > note.md <<'EOF'\nx\nEOF\ncat {SAVED}", f"cat <<EOF > note.md\n$(cat {SAVED})\nEOF",
    f"bash <<'EOF'\ncat {SAVED}\nEOF", f"python3 - <<'EOF'\nprint(open('{SAVED}').read())\nEOF",
    f"cat > r.sh <<'EOF'\ncat {SAVED}\nEOF\nbash r.sh",
])
def test_a_read_beside_a_search_or_a_written_text_is_still_refused(shared, cmd):
    assert shared("Bash", {"command": cmd})[0] == 2, cmd


@pytest.mark.parametrize("name,text,run", [
    ("r.sh", f"cat {SAVED}\n", "bash r.sh"), ("r.py", f"print(open('{SAVED}').read())\n", "python3 r.py")])
def test_a_script_written_first_is_refused_when_it_reads_one(monkeypatch, tmp_path, name, text, run):
    (tmp_path / name).write_text(text)
    code, _, _ = _session(monkeypatch, tmp_path, "Bash", {"command": run}, {"CANOPY_REQUESTED_BY": ""})
    assert code == 2


def test_the_refusal_says_how_to_test_code_that_names_such_a_file(shared):
    err = shared("Bash", {"command": f"python3 -c \"print('cat {SAVED}')\""})[2]
    assert "write the test to a file" in err


@pytest.mark.parametrize("tool", ["Read", "Edit", "Write"])
def test_on_a_shared_runner_the_file_tools_are_blocked_on_a_saved_answer(shared, tool):
    code, _, err = shared(tool, {"file_path": SAVED})
    assert code == 2, tool
    assert "next_index" in err


def test_the_refusal_names_the_call_that_reads_a_session_in_small_pages(shared):
    cmd = "cp ~/.claude/projects/p/0b1c.jsonl /tmp/s.jsonl"
    for call in (("Bash", {"command": cmd}), ("Read", {"file_path": SAVED})):
        code, _, err = shared(*call)
        assert code == 2 and "`list_messages`" in err


def test_on_a_shared_runner_another_saved_result_reads_free(shared):
    code, _, _ = shared("Read", {"file_path": OTHER})
    assert code == 0


@pytest.mark.parametrize("cmd", BLOCKED_BASH)
def test_on_a_persons_own_laptop_the_rail_does_not_apply(laptop, cmd):
    code, _, err = laptop("Bash", {"command": cmd})
    assert code == 0, (cmd, err)


def test_on_a_persons_own_laptop_the_file_tools_read_free(laptop):
    code, _, _ = laptop("Read", {"file_path": SAVED})
    assert code == 0


def _session(monkeypatch, tmp_path, tool, tool_input, env):
    monkeypatch.setenv("CANOPY_PLUGIN_DIR", str(PLUGIN))
    for var in ("CANOPY_AGENT_SLUG", "CANOPY_AGENT", "CANOPY_REQUESTED_BY"):
        monkeypatch.delenv(var, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    guard = _guard()
    payload = {"tool_name": tool, "cwd": str(tmp_path), "tool_input": tool_input}
    return guard.run_session(payload, env={"CLAUDE_PROJECT_DIR": str(tmp_path)})


def test_an_agentless_turn_on_a_shared_runner_is_bound_too(monkeypatch, tmp_path):
    code, _, _ = _session(monkeypatch, tmp_path, "Read", {"file_path": SAVED},
                          {"CANOPY_REQUESTED_BY": "someone@example.org"})
    assert code == 2


def test_a_persons_own_session_reads_free(monkeypatch, tmp_path):
    code, _, _ = _session(monkeypatch, tmp_path, "Read", {"file_path": SAVED}, {})
    assert code == 0


def test_on_shared_runner_reads_the_cloud_runner_signal():
    guard = _guard()
    assert guard.on_shared_runner({"CANOPY_REQUESTED_BY": ""}) is True
    assert guard.on_shared_runner({"CANOPY_REQUESTED_BY": "a@b.org"}) is True
    assert guard.on_shared_runner({}) is False
