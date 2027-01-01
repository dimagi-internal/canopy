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
    monkeypatch.setenv("HOME", "/home/ada")     # where a runner's agents live; the suite's own is a temporary folder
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
    call("cp -r " + f"~/{P}/x/y " * 100 + "z")
    call("node -e \"" + f"a('/home/x/{P}x');" * 200 + "\"")
    assert time.process_time() - began < limit(3)


@pytest.mark.parametrize("cmd", [
    f"cp -r ~/{P} /tmp/x", f"cp -a /home/ada/{P}/ /tmp/x/", f"cp -r ~/{P}/-home-ada-work-x /tmp/x", f"cp -r ~/{P}/* /tmp/x",
    f"rsync -a $HOME/{P}/ /tmp/x", f'cp -r "$HOME/{P}" "$T"', "cp -r ~/.claude /tmp/x", f"cd /tmp && cp -r ~/{P} .",
    f"tar czf /tmp/x.tgz ~/{P}", f"tar -czf /tmp/x.tgz -C ~/{P} .", "tar czf /tmp/x.tgz -C ~/.claude projects",
    f"tar -c ~/{P} | gzip > x.gz", "tar czf /tmp/x.tgz ~/.claude", f"tar --create -f x.tar ~/{P}", f"zip -r /tmp/x.zip ~/{P}",
    f"perl -ne 'print' ~/{P}/*/*.jsonl", f"perl -lne 'print if /x/' /home/ada/{P}/-home-ada-work-x/*.jsonl",
    f"node -e \"const fs=require('fs');for(const d of fs.readdirSync('/home/ada/{P}'))fs.readFileSync(d)\"",
    f"node -e \"const r=require('os').homedir()+'/{P}';for(const d of fs.readdirSync(r))fs.readFileSync(r+d)\"",
    f"python3 parse.py ~/{P}/*/*.jsonl", f"python3 -m json.tool --json-lines ~/{P}/-home-ada-work-x/*.jsonl", f"nl ~/{P}/*/*.jsonl",
    f"node -e \"for(const d of fs.readdirSync('/home/ada/{P}'))fs.readFileSync('/home/ada/{P}/'+d)\"",
    f"tar czf /tmp/x.tgz -C ~ {P}", f"tar -f /tmp/x.tar -c ~/{P}",
    f"tar czf /tmp/x.tgz -C ~ .claude", f"cp -r -t /tmp/x ~/{P}", "cp -r ~/.claude/. /tmp/x", "cp -r ~/.claude/* /tmp/x", "cp -r ~/.claude/proj* /tmp/x",
    "cp -r ~/.claude//projects /tmp/x", f"find ~/{P} -name '*.jsonl' -exec cp {{}} /tmp/x \\;",
    f"find ~/{P} -type f -exec cat {{}} +",
    f"ruby -ne 'print' ~/{P}/*/*.jsonl",
    f"node -e \"require('fs').cpSync('/home/ada/{P}','/tmp/x',{{recursive:true}})\"",
])
def test_a_copy_of_all_of_them_and_other_programs_that_read_through_them_are_refused(call, cmd):
    code, err = call(cmd)
    assert code == 2, cmd
    assert "list_messages" in err or "canopy-web" in err


@pytest.mark.parametrize("source", [
    f"import shutil\nshutil.make_archive('/tmp/x', 'zip', '/home/ada/{P}')\n",
    f"import shutil\nshutil.copytree(src='/home/ada/{P}', dst='/tmp/x')\n",
    f"import os, shutil\nr = '/home/ada/{P}'\nnames = os.listdir(r)\nfor n in names:\n    shutil.copy(os.path.join(r, n), '/tmp/x')\n",
    f"import os, shutil\nshutil.copytree(os.path.expanduser('~/{P}'), '/tmp/x')\n",
    f"import os\nr = os.path.expanduser('~/{P}')\nfor d in os.listdir(r):\n    for f in os.listdir(os.path.join(r, d)):\n        open(os.path.join(r, d, f)).read()\n",
    f"from pathlib import Path\nfor d in (Path.home() / '.claude' / 'projects').iterdir():\n    for f in d.iterdir():\n        f.read_text()\n",
    f"import os\nfor e in os.scandir('/home/ada/{P}/-home-x'):\n    open(e.path)\n",
])
def test_a_program_that_copies_or_lists_and_reads_them_is_refused(call, source):
    assert call(f"python3 - <<'EOF'\n{source}EOF")[0] == 2, source


def test_the_search_tool_told_to_look_in_them_by_its_glob_is_refused(call):
    assert call({"path": "/home/ada/.claude", "glob": "projects/*/*.jsonl", "pattern": "x"}, "Grep")[0] == 2
    for only in ("**/*.jsonl", "*.jsonl", "./projects/*/*.jsonl", "{projects,x}/**/*.jsonl", ""):
        assert call({"path": "/home/ada/.claude", "glob": only, "pattern": "x"}, "Grep")[0] == 2, only
    assert call({"path": "/home/ada", "glob": f"{P}/*/*.jsonl", "pattern": "x"}, "Grep")[0] == 2
    assert call({"path": "/home/ada/.claude", "glob": "!projects/**", "pattern": "x"}, "Grep")[0] == 0
    assert call({"path": "/home/ada/.claude", "type": "json", "pattern": "x"}, "Grep")[0] == 0
    assert call({"path": "/home/ada/.claude", "type": "py", "pattern": "x"}, "Grep")[0] == 0
    assert call({"path": "/home/ada/.claude", "glob": "plugins/**/*.md", "pattern": "x"}, "Grep")[0] == 0
    assert call({"path": "/home/ada/work", "glob": "projects/*.py", "pattern": "x"}, "Grep")[0] == 0


@pytest.mark.parametrize("cmd", [
    f"cp notes.md ~/{P}/-home-ada-work-x/memory/", f"cp -r memory ~/{P}/-home-ada-work-x", f"cp -r a ~/{P}/-home-x 2>/dev/null",
    f"cp -r ~/{P}/-home-ada-work-x/memory /tmp/x", f"cp -r ~/{P}/-home-ada-work-x/{SID}/subagents /tmp/x",
    f"tar xzf notes.tgz -C ~/{P}/-home-ada-work-x", f"tar -xf notes.tar -C ~/{P}", "tar czf /tmp/p.tgz -C ~/.claude plugins",
    "cp -r ~/.claude/plugins/cache/canopy /tmp/x", "tar czf x.tgz ~/.claude/plugins", "cp settings.json ~/.claude/",
    f"tar czf /tmp/m.tgz -C ~/{P}/-home-ada-work-x memory", f"tar czf /tmp/m.tgz -C ~/.claude projects/-home-ada-work-x/memory",
    f"node -e \"const fs=require('fs');console.log(fs.readdirSync('/home/ada/{P}').length, fs.readFileSync('package.json'))\"",
    f"python3 parse.py ~/{P}/-home-ada-work-x/{SID}.jsonl", f"python3 parse.py ~/{P}/-home-ada-work-x/{SID}/subagents/*.jsonl",
    f"python3 -c \"print('~/{P}/*/*.jsonl is off limits')\"", f"grep -r x ~/.claude/plugins", "grep -r --include='*.md' x ~/.claude", "grep -n x ~/.claude/settings.json", "cd ~/work && cp -r projects /tmp/x",
    "cd ~/.claude && ls projects | wc -l", f"cd ~/{P} && ls | wc -l", "cd ~/work && tar czf x.tgz .", "find ~/.claude/plugins -name '*.py' -exec grep x {} +",
    f"find ~/{P} -path '*/memory/*' -type f -exec cat {{}} +", f"cp -t ~/{P}/-home-x/memory a.md", "cp ~/.claude/settings.json /tmp/x", "cp -r x ~/.claude/", "tar xzf x.tgz -C ~/.claude",
    "tar xzf backup.tgz projects", "grep -rn '~/.claude' docs", "cd ~ && cp -r work/projects /tmp/x",
    f"cp -r x ~/{P} && ls", f"tar tzf ~/x.tgz", "cp -r ~/work/projects /tmp/x",
    f"node -e \"console.log(require('fs').readdirSync('/home/ada/{P}').length)\"",
    f"node -e \"require('fs').readFileSync('/home/ada/{P}/-home-x/memory/MEMORY.md')\"", "node build.js --out projects",
    f"perl -pi -e 's/a/b/' ~/{P}/-home-x/memory/a.md", f"git commit -m 'cp -r ~/{P} /tmp is refused'",
])
def test_copies_into_the_folder_and_of_something_else_pass(call, cmd):
    assert call(cmd) == (0, ""), cmd


@pytest.mark.parametrize("source", [
    f"import os\nprint(len(os.listdir(os.path.expanduser('~/{P}'))))\n",
    f"import os\nn = os.listdir(os.path.expanduser('~/{P}'))\nopen('out.txt', 'w').write(str(n))\n",
    f"import os\nd = os.path.expanduser('~/{P}/-home-x/memory')\nfor f in os.listdir(d):\n    print(open(os.path.join(d, f)).read())\n",
    f"import os, sys\nprint(len(os.listdir('/home/ada/{P}')))\nprint(open(sys.argv[1]).read())\n",
    f"import os, sys\nfor d in os.listdir('/home/ada/{P}'):\n    print(d)\nf = sys.argv[1]\nprint(open(f).read())\n",
    f"import os\nr = '/home/ada/{P}'\nfor d in os.listdir(r):\n    m = os.path.join(r, d, 'memory', 'MEMORY.md')\n    print(open(m).read())\n",
    "import os, shutil\nshutil.copytree('a', 'b')\nfor f in os.listdir('a'):\n    open(f)\n",
])
def test_a_program_that_only_lists_them_or_reads_notes_passes(call, source):
    assert call(f"python3 - <<'EOF'\n{source}EOF") == (0, ""), source
