"""On a shared runner nothing sweeps the sessions saved on the machine's disk, a script and a helper included.

A helper's script globbed every saved session there and read three. The rail on session text only knew copies
and saved brain_read answers. Reading one named session file is not judged here.

Run: uv run pytest tests/test_gating_session_sweep.py
"""
import importlib.machinery
import importlib.util
import json
import time
from pathlib import Path

import pytest

from tests._speed import limit

PLUGIN = Path(__file__).parent.parent / "plugins" / "canopy"
P = ".claude/" + "projects"
SID = "3cfc42e2-93a1-4c5e-8a64-0a3e0a0e1c11"


@pytest.fixture
def call(monkeypatch, tmp_path):
    monkeypatch.setenv("CANOPY_PLUGIN_DIR", str(PLUGIN))
    monkeypatch.setenv("CANOPY_REQUESTED_BY", "")
    loader = importlib.machinery.SourceFileLoader("gating_guard_sweep", str(PLUGIN / "agent-core" / "gating_guard.py"))
    guard = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(guard)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "gating.json").write_text(json.dumps({"slug": "ada", "channels": [], "deny": [], "approve": []}))

    def run(given, tool="Bash"):
        given = {"command": given} if tool == "Bash" else given
        code, _, err = guard.run(str(tmp_path), {"tool_name": tool, "cwd": str(tmp_path), "tool_input": given})
        return code, err
    run.work = tmp_path
    return run


SWEEPS = [
    f"import glob, os\nfor f in glob.glob(os.path.expanduser('~/{P}/*/*.jsonl')):\n    print(len(open(f).read()))\n",
    f"from glob import iglob\nfrom os.path import expanduser\nfs = list(iglob(expanduser('~/{P}/**/*.jsonl'), recursive=True))\n",
    "from pathlib import Path\nroot = Path.home() / '.claude' / 'projects'\nfor f in root.glob('*/*.jsonl'):\n    f.read_text()\n",
    f"import pathlib\nfor f in pathlib.Path('~/{P}').expanduser().rglob('*.jsonl'):\n    print(f)\n",
    f"import os\nfor d, _, fs in os.walk(os.path.expanduser('~/{P}')):\n    print(d)\n",
    f"import glob\nglob.glob('/home/ada/{P}/-home-ada-work/*.jsonl')\n",
    f"import glob, os\nfor f in glob.glob(os.path.expanduser('~/{P}/*/*')):\n    open(f)\n",
    f"from pathlib import Path\nfor d, _, fs in Path('/home/ada/{P}').walk():\n    print(d)\n",
]


@pytest.mark.parametrize("source", SWEEPS)
@pytest.mark.parametrize("how", ["file", "typed"])
def test_a_python_program_that_sweeps_saved_sessions_is_refused(call, source, how):
    if how == "file":
        (call.work / "count.py").write_text(source)
        code, err = call("python3 count.py")
    else:
        code, err = call(f"python3 - <<'EOF'\n{source}EOF")
    assert code == 2, source
    assert "list_messages" in err


@pytest.mark.parametrize("cmd", [
    f"cat ~/{P}/*/*.jsonl | wc -l", f"grep -l brain ~/{P}/*/*.jsonl", f"grep -r brain $HOME/{P}", f"rg brain ~/{P}/",
    f"grep -r x \"$HOME/{P}/-home-ada-work-x\"", f"jq -c .type /home/ada/{P}/-home-ada-work-x/*.jsonl",
    f"for f in ~/{P}/*/*.jsonl; do head -1 $f; done", f"find ~/{P} -name '*.jsonl' | xargs grep brain",
    f"find ~/{P} -name '*.jsonl' -exec grep brain {{}} +", f"cd /tmp && tail -n 5 ~/{P}/*/*.jsonl",
    f"cd ~/{P} && cat */*.jsonl", f"ls -t ~/{P}/*/*.jsonl | head -5 | xargs cat", f"grep brain $(find ~/{P} -name '*.jsonl')",
    f"find ~/{P} -name '*.jsonl' | while read f; do jq . \"$f\"; done", f"jq '\n.type\n' ~/{P}/*/*.jsonl",
    f"find ~/{P} -name '*.jsonl' \\\n  | xargs grep brain", f"grep x ~/{P}/*/*.jsonl 2>/dev/null", f"rg -g '*.jsonl' x ~/{P}",
])
def test_a_shell_command_that_sweeps_them_is_refused(call, cmd):
    code, err = call(cmd)
    assert code == 2, cmd
    assert "list_messages" in err


def test_the_search_tool_over_them_is_refused(call):
    for path in (f"/home/ada/{P}", f"/home/ada/{P}/-home-ada-work-x"):
        assert call({"path": path, "pattern": "brain"}, "Grep")[0] == 2


@pytest.mark.parametrize("cmd", [
    # Names, sizes and counts of files, and the folders of notes.
    f"ls -t ~/{P}/*/*.jsonl | head -3", f"du -sh ~/{P}", f"find ~/{P} -name '*.jsonl' | wc -l", f"ls ~/{P} | grep ada",
    f"cat ~/{P}/-home-ada-work-x/memory/*.md", f"grep -r x ~/{P}/-home-ada-work-x/memory",
    # One session's own folder: this session's helpers, and its saved results.
    f"grep -c x ~/{P}/-home-ada-work-x/{SID}/subagents/*.jsonl",
    f"grep -r x ~/{P}/-home-ada-work-x/{SID}/subagents", f"tail -3 ~/{P}/-home-ada-work-x/{SID}.jsonl",
    f"tail -5 ~/{P}/$(pwd | tr / -)/{SID}.jsonl", f"grep -r x ~/{P}/$(pwd | tr / -)/memory", f"cat ~/{P}/${{PWD//\\//-}}/{SID}.jsonl",
    f"tail -3 ~/{P}/*/{SID}.jsonl", f"cd ~/{P}/-home-ada-work-x/{SID}/subagents && cat *.jsonl",
    f"for d in ~/{P}/*; do du -sh $d; done", f"for f in ~/{P}/*/*.jsonl; do stat -c %s $f; done",
    f"find ~/{P} -path '*/memory/*.md' | xargs grep -l x", f"grep -r x ~/{P} --include='*.md'",
    f"cd ~/{P}/-home-x && tail -2 {SID}/subagents/agent-*.jsonl", f"find ~/{P} -name '{SID}.jsonl' | xargs tail -3",
    f"find ~/{P} -name '{SID}.jsonl' -exec tail -3 {{}} +", f"tail $(find ~/{P} -name '{SID}.jsonl')", f"rg -g '*.md' x ~/{P}",
    f"find ~/{P} -name '*.jsonl' | while read f; do stat -c %s \"$f\"; done | sort -n",
    # Another statement of the same call is not about them.
    f"cd ~/{P} && ls | head\ncd ~/repo\ncat data/*.jsonl", f"(cd ~/{P} && ls | wc -l); cat corpus/*.jsonl",
    f"ls ~/{P} && ls a.jsonl | xargs cat", f"ls ~/{P}/*/*.jsonl | xargs du -c && tail -3 log.txt",
    f"for f in ~/{P}/*/*.jsonl; do stat -c %s $f; done\nfor f in *.py; do head -1 $f; done",
    # Text about the folder.
    f"grep -rn 'reads ~/{P}/ and' docs", f"rg -n 'under ~/{P}' .", f"grep -e x -e ~/{P} f.md",
    f"grep -rn '{P}' src docs", f"grep -rn '~/{P}/*/*.jsonl' docs", f"git commit -m 'no script reads ~/{P}/*/*.jsonl'",
    f"cat > notes.md <<'EOF'\nNever cat ~/{P}/x\nEOF",
])
def test_names_notes_one_session_and_text_pass(call, cmd):
    assert call(cmd) == (0, ""), cmd


@pytest.mark.parametrize("source", [
    f"import glob, os\nprint(glob.glob(os.path.expanduser('~/{P}/*/memory/*.md')))\n",
    f"import glob, os\nprint(glob.glob(os.path.expanduser('~/{P}/-home-x/{SID}/subagents/*.jsonl')))\n",
    f"import glob, os\nprint(glob.glob(os.path.expanduser('~/{P}/*/{SID}.jsonl')))\n",
    f"from pathlib import Path\nprint(list(Path('/tmp/fake/{P}').rglob('*.jsonl')))\n",
    f"print('never glob ~/{P}/*/*.jsonl')\n", "import glob\nprint(glob.glob('data/*/*.jsonl'))\n",
    "import glob, os\nprint(glob.glob(os.path.expanduser('~/.claude/plugins/cache/*/*')))\n",
])
def test_a_program_that_does_something_else_passes(call, source):
    assert call(f"python3 - <<'EOF'\n{source}EOF") == (0, ""), source


def test_a_persons_own_laptop_is_exempt(call, monkeypatch):
    monkeypatch.delenv("CANOPY_REQUESTED_BY")
    assert call(f"cat ~/{P}/*/*.jsonl")[0] == 0


def test_a_long_command_is_read_in_time(call):
    began = time.process_time()
    call(f"find {' '.join([f'~/{P}/x'] * 30)} | xargs ls " + "/a/b" * 800)
    call("cat > out.txt <<'EOF'\n" + f"see ~/{P}/x and a/b/c;\n" * 1000 + "EOF\nmake")
    assert time.process_time() - began < limit(3)
