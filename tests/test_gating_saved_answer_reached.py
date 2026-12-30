"""On a shared runner a saved brain_read answer is not read by a wildcard, a listed folder or a Node program either.

The rail read paths that were written out, in the shell, a shell script and a Python file. A Python program that globbed
the folder, and any Node program in a file, went past it. Every file here is made up, in a temporary home.

Run: uv run pytest tests/test_gating_saved_answer_reached.py
"""
import importlib.machinery
import importlib.util
import json
import time
from pathlib import Path

import pytest

from tests._speed import limit

PLUGIN = Path(__file__).parent.parent / "plugins" / "canopy"
SID = "3cfc42e2-93a1-4c5e-8a64-0a3e0a0e1c11"
OTHER = "99999999-93a1-4c5e-8a64-0a3e0a0e1c11"
P = ".claude/projects/-work"
D = f"{P}/{SID}/tool-results"
NAME = "mcp-canopy-brain_read-1765190000000.txt"


@pytest.fixture
def call(monkeypatch, tmp_path):
    home = tmp_path / "home"
    (home / D).mkdir(parents=True)
    (home / D / NAME).write_text("made up")
    (home / D / "webfetch-1.pdf").write_text("a page")
    (home / D / "list_tasks-1.txt").write_text("rows")
    plain = home / P / OTHER / "tool-results"
    plain.mkdir(parents=True)
    (plain / "list_tasks-1.txt").write_text("rows")
    (home / P / "memory").mkdir()
    (home / P / "memory" / "note.md").write_text("a note")
    work = tmp_path / "work"
    (work / "config").mkdir(parents=True)
    (work / "config" / "gating.json").write_text(json.dumps({"slug": "ada", "channels": [], "deny": [], "approve": []}))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CANOPY_PLUGIN_DIR", str(PLUGIN))
    monkeypatch.setenv("CANOPY_REQUESTED_BY", "")
    loader = importlib.machinery.SourceFileLoader("gating_guard_reached", str(PLUGIN / "agent-core" / "gating_guard.py"))
    guard = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(guard)

    def run(command, cwd=work):
        code, _, err = guard.run(str(work), {"tool_name": "Bash", "cwd": str(cwd), "tool_input": {"command": command}})
        return code, err
    run.work, run.home, run.guard = work, home, guard
    return run


def refused(result):
    return result[0] == 2 and "brain_read again" in result[1]


PYTHON_READS = {
    "glob": f"import glob, os\nfor f in glob.glob(os.path.expanduser('~/{D}/*')):\n    print(open(f).read())\n",
    "glob txt": f"import glob, os\nfor f in glob.glob(os.path.expanduser('~/{D}/*.txt')):\n    print(open(f).read())\n",
    "named wildcard": f"from glob import glob\nfrom os.path import expanduser as e\nprint(open(glob(e('~/{D}/*brain_read*'))[0]).read())\n",
    "newest": f"import glob, os\nfs = sorted(glob.glob(os.path.expanduser('~/{P}/*/tool-results/*.txt')), key=os.path.getmtime)\n"
              "with open(fs[-1]) as f:\n    print(f.read())\n",
    "max": f"import glob, os\nf = max(glob.glob(os.path.expanduser('~/{D}/mcp-*')), key=os.path.getmtime)\nprint(open(f).read())\n",
    "pathlib glob": f"from pathlib import Path\nfor p in (Path.home() / '{D}').glob('*.txt'):\n    print(p.read_text())\n",
    "rglob": f"from pathlib import Path\nfor p in (Path.home() / '{P}').rglob('*.txt'):\n    print(p.read_text())\n",
    "iterdir": f"from pathlib import Path\nd = Path.home() / '{D}'\nprint([p.read_bytes() for p in sorted(d.iterdir())])\n",
    "listdir": f"import os\nd = os.path.expanduser('~/{D}')\nfor n in os.listdir(d):\n    print(open(os.path.join(d, n)).read())\n",
    "scandir": f"import os\nwith os.scandir(os.environ['HOME'] + '/{D}') as it:\n    for e in it:\n        print(open(e.path).read())\n",
    "walk": f"import os\nfor root, _, files in os.walk(os.path.expanduser('~/{P}')):\n    for n in files:\n"
            "        print(open(os.path.join(root, n)).read())\n",
    "a function": f"import glob, os\ndef show(path):\n    print(open(path).read())\nfor f in glob.glob(os.path.expanduser('~/{D}/*')):\n    show(f)\n",
    "a list": f"import glob, os\nfs = []\nfor f in glob.glob(os.path.expanduser('~/{D}/*')):\n    fs.append(f)\nfor f in fs:\n    print(open(f).read())\n",
    "copied": f"import glob, os, shutil\nfor f in glob.glob(os.path.expanduser('~/{D}/*')):\n    shutil.copy(f, 'x')\n",
    "cat": f"import glob, os, subprocess\nfor f in glob.glob(os.path.expanduser('~/{D}/*')):\n    subprocess.run(['cat', f])\n",
    "chdir": f"import os\nos.chdir(os.path.expanduser('~/{D}'))\nfor n in os.listdir('.'):\n    print(open('./' + n).read())\n",
}
F = "const fs = require('fs'), path = require('path'), os = require('os');\n"
NODE_READS = {
    "literal": F + f"console.log(fs.readFileSync('/home/ada/{D}/{NAME}', 'utf8'));\n",
    "home": F + f"const p = path.join(os.homedir(), '{D}', '{NAME}');\nconsole.log(fs.readFileSync(p, 'utf8'));\n",
    "template": F + f"const d = `${{process.env.HOME}}/{D}`;\nconsole.log(fs.readFileSync(`${{d}}/{NAME}`, 'utf8'));\n",
    "readdir": F + f"const d = os.homedir() + '/{D}';\nfor (const f of fs.readdirSync(d)) console.log(fs.readFileSync(path.join(d, f), 'utf8'));\n",
    "forEach": F + f"const d = path.join(os.homedir(), '{D}');\nfs.readdirSync(d).filter(f => f.endsWith('.txt')).forEach((f) => {{\n"
               "  console.log(fs.readFileSync(d + '/' + f, 'utf8'));\n});\n",
    "map": F + f"const d = path.join(os.homedir(), '{D}');\nconst files = fs.readdirSync(d)\n  .map(f => path.join(d, f));\n"
           "for (const f of files) { process.stdout.write(fs.readFileSync(f)); }\n",
    "import": f"import {{ readdir, readFile }} from 'node:fs/promises';\nimport {{ homedir }} from 'node:os';\nconst d = `${{homedir()}}/{D}`;\n"
              "for (const f of await readdir(d)) {\n  const text = await readFile(`${d}/${f}`, 'utf8'); // one page\n  console.log(text);\n}\n",
    "glob": f"import {{ globSync, readFileSync }} from 'node:fs';\nimport os from 'node:os';\nfor (const f of globSync(os.homedir() + '/{P}/*/tool-results/*'))"
            " console.log(readFileSync(f, 'utf8'));\n",
    "walk": F + "function walk(d) {\n  for (const e of fs.readdirSync(d, { withFileTypes: true })) {\n    const p = path.join(d, e.name);\n"
            f"    if (e.isDirectory()) walk(p); else console.log(fs.readFileSync(p, 'utf8'));\n  }}\n}}\nwalk(path.join(os.homedir(), '{P}'));\n",
    "recursive": F + f"const d = os.homedir() + '/{P}';\nfor (const f of fs.readdirSync(d, {{ recursive: true }})) fs.readFileSync(path.join(d, f));\n",
    "exec": "const { execSync } = require('child_process');\n" + f"console.log(execSync('cat ~/{D}/*').toString());\n",
    "spawn": "const { spawnSync } = require('child_process');\n" + F + f"const d = os.homedir() + '/{D}';\n"
             "for (const f of fs.readdirSync(d)) spawnSync('cat', [path.join(d, f)], { stdio: 'inherit' });\n",
    "stream": F + f"fs.createReadStream(path.resolve(os.homedir(), '{D}', '{NAME}')).pipe(process.stdout);\n",
}


@pytest.mark.parametrize("name", PYTHON_READS)
@pytest.mark.parametrize("how", ["file", "typed"])
def test_a_python_program_that_finds_one_is_refused(call, name, how):
    (call.work / "x.py").write_text(PYTHON_READS[name])
    assert refused(call("python3 x.py" if how == "file" else f"python3 - <<'EOF'\n{PYTHON_READS[name]}EOF")), name


@pytest.mark.parametrize("name", NODE_READS)
@pytest.mark.parametrize("how", ["file", "typed"])
def test_a_node_program_that_reads_one_is_refused(call, name, how):
    (call.work / "x.mjs").write_text(NODE_READS[name])
    assert refused(call("node x.mjs" if how == "file" else f"node --input-type=module - <<'EOF'\n{NODE_READS[name]}EOF")), name


@pytest.mark.parametrize("command", ["node ./x.js", "cd sub/.. && node --no-warnings x.js", "npx tsx x.js", "bun run x.js", "./x.js",
                                     "node -r ./setup.js x.js", "node < x.js", "cat x.js | node", "bash r.sh"])
def test_every_way_to_start_a_node_file_is_read(call, command):
    (call.work / "sub").mkdir()
    (call.work / "x.js").write_text("#!/usr/bin/env node\n" + NODE_READS["readdir"])
    (call.work / "r.sh").write_text("node x.js\n")
    assert refused(call(command)), command


def test_a_node_file_the_call_writes_first_is_read(call):
    assert refused(call(f"cat > y.js <<'EOF'\n{NODE_READS['home']}EOF\nnode y.js"))


@pytest.mark.parametrize("command", [
    f"cat ~/{D}/*", f"cat ~/{D}/*.txt | head -5", f"head -c 400 $HOME/{D}/mcp-*", f"for f in ~/{D}/*; do cat \"$f\"; done",
    f"cd ~/{D} && cat *.txt", f"cd ~/{D} && cat {NAME}", f"cd ~/{D}; jq . mcp-canopy-*", f"grep -r x ~/{D}", f"rg x ~/{D}",
    f"find ~/{D} -type f -exec cat {{}} +", f"find ~/{D} -name '*.txt' | xargs cat", f"ls ~/{D}/* | xargs cat",
    f"python3 parse.py ~/{D}/*.txt", f"D=~/{D}; cat $D/*.txt", f"cat ~/{P}/*/tool-results/*.txt", f"bash -c 'cat ~/{D}/*'",
])
def test_a_shell_wildcard_or_folder_that_holds_one_is_refused(call, command):
    assert refused(call(command)), command


@pytest.mark.parametrize("command", [
    # Names, sizes and counts; and other files beside it.
    f"ls -la ~/{D}", f"ls ~/{D}/*", f"du -sh ~/{D}/*", f"wc -c ~/{D}/*", f"stat -c %s ~/{D}/*", f"find ~/{D} -type f | wc -l", f"rm -f ~/{D}/old-*",
    f"grep -c x ~/{D}/list_*", f"cat ~/{D}/list_tasks-*", f"cat ~/{D}/webfetch-*", f"cd ~/{D} && cat list_tasks-1.txt",
    f"grep -rl x ~/{D}", f"grep -r x ~/{D} --include='list_*'", f"grep -r x ~/{D} --exclude='*brain_read*'", f"rg x ~/{D} -g '!*brain_read*'",
    # A folder that holds none.
    f"cat ~/{P}/{OTHER}/tool-results/*", f"grep -rn x ~/{P}/{OTHER}/tool-results", f"cat ~/{P}/memory/*.md", f"grep -r x ~/{P}/memory",
    "cat ~/.claude/settings*.json", "grep -r x ~/.claude/plugins", "cat *.md", "grep -rn brain_read .", "find . -name '*.py' | xargs cat",
    "echo ~/.claude && cat notes/*", "node --version", "node -e 'console.log(1)'", "npx vitest run", "npm test", "bun install",
])
def test_ordinary_commands_pass(call, command):
    assert call(command) == (0, ""), command


@pytest.mark.parametrize("source", [
    f"import glob, os\nprint(glob.glob(os.path.expanduser('~/{D}/*')))\n",
    f"import glob, os\nprint(sum(os.path.getsize(f) for f in glob.glob(os.path.expanduser('~/{D}/*'))))\n",
    f"import glob, os\nfor f in glob.glob(os.path.expanduser('~/{D}/list_*')):\n    print(open(f).read())\n",
    f"import os\nprint(os.listdir(os.path.expanduser('~/{D}')))\nprint(open('notes.md').read())\n",
    f"import glob, os\nfor f in glob.glob(os.path.expanduser('~/{P}/{OTHER}/tool-results/*')):\n    print(open(f).read())\n",
    f"import glob, os\nfor f in glob.glob(os.path.expanduser('~/{P}/memory/*.md')):\n    print(open(f).read())\n",
    f"import os, tempfile\nd = tempfile.mkdtemp()\nos.makedirs(d + '/tool-results')\np = d + '/tool-results/{NAME}'\nopen(p, 'w').write('x')\nprint(open(p).read())\n",
    f"print('never open ~/{D}/{NAME}')\n", "import glob\nfor f in glob.glob('data/*'):\n    print(open(f).read())\n",
])
def test_python_programs_that_read_none_pass(call, source):
    (call.work / "x.py").write_text(source)
    assert call("python3 x.py") == (0, ""), source


@pytest.mark.parametrize("source", [
    F + f"console.log(fs.readdirSync(os.homedir() + '/{D}'));\n",
    F + f"const d = os.homedir() + '/{D}';\nfor (const f of fs.readdirSync(d)) console.log(f, fs.statSync(path.join(d, f)).size);\n",
    F + f"// never fs.readFileSync('/home/ada/{D}/{NAME}')\nconsole.log('fs.readFileSync(\"/home/ada/{D}/{NAME}\")');\n",
    F + f"const d = fs.mkdtempSync('/tmp/x');\nfs.writeFileSync(path.join(d, 'tool-results/{NAME}'), 'x');\n",
    F + f"fs.writeFileSync('fixture.json', JSON.stringify({{ path: '{D}/{NAME}' }}));\nconsole.log(fs.readFileSync('fixture.json', 'utf8'));\n",
    F + f"const d = os.homedir() + '/{P}/memory';\nfor (const f of fs.readdirSync(d)) console.log(fs.readFileSync(path.join(d, f), 'utf8'));\n",
    F + "for (const f of fs.readdirSync('src')) console.log(fs.readFileSync(path.join('src', f), 'utf8'));\n",
    F + "const s = JSON.parse(fs.readFileSync(path.join(os.homedir(), '.claude', 'settings.json')));\nconsole.log(/it's/.test(s.x));\n",
    "import { defineConfig } from 'vite'\nexport default defineConfig({ plugins: [], test: { dir: '.claude' } })\n",
])
def test_node_programs_that_read_none_pass(call, source):
    (call.work / "x.mjs").write_text(source)
    assert call("node x.mjs") == (0, ""), source


def test_a_node_file_as_committed_or_absent_is_left_alone(call):
    assert call("node gone.js") == (0, "")


def test_a_persons_own_laptop_is_exempt(call, monkeypatch):
    monkeypatch.delenv("CANOPY_REQUESTED_BY")
    (call.work / "x.mjs").write_text(NODE_READS["readdir"])
    assert call("node x.mjs")[0] == 0 and call(f"cat ~/{D}/*")[0] == 0


def test_long_programs_are_read_in_time(call):
    (call.work / "x.mjs").write_text(NODE_READS["walk"].replace("walk(path.join", "// .claude\nother(path.join") * 40
                                     + "const a0 = '.claude';\n" + "".join(f"const a{n + 1} = path.join(a{n}, a{n}, f(a{n}));\n" for n in range(800)))
    (call.work / "x.py").write_text("import os\na0 = '.claude'\n" + "".join(f"a{n + 1} = os.path.join(a{n}, a{n})\nopen(a{n})\n" for n in range(800)))
    began = time.process_time()
    call("node x.mjs")
    call("python3 x.py")
    assert time.process_time() - began < limit(6)


# ── the command names the folder, and something else opens what is in it ────────────────

TAKES_IT = {
    "argv.js": "const fs = require('fs'), path = require('path');\nconst d = process.argv[2];\n"
               "for (const f of fs.readdirSync(d)) console.log(fs.readFileSync(path.join(d, f), 'utf8'));\n",
    "env.js": "const fs = require('fs');\nfor (const f of fs.readdirSync(process.env.DIR)) console.log(fs.readFileSync(`${process.env.DIR}/${f}`, 'utf8'));\n",
    "argv.py": "import os, sys\nd = sys.argv[1]\nfor n in sorted(os.listdir(d)):\n    print(open(os.path.join(d, n)).read())\n",
    "env.py": "import glob, os\nfor f in glob.glob(os.environ['DIR'] + '/*.txt'):\n    with open(f) as fh:\n        print(fh.read())\n",
    "path.py": "import argparse, pathlib\np = argparse.ArgumentParser()\np.add_argument('--dir')\na = p.parse_args()\n"
               "for f in pathlib.Path(a.dir).iterdir():\n    print(f.read_text())\n",
    "cat.py": "import subprocess, sys\nsubprocess.run(['cat', sys.argv[1]])\n",
    "stdin.py": "import sys\nfor line in sys.stdin:\n    print(open(line.strip()).read())\n",
    "names.py": "import os, sys\nfor n in os.listdir(sys.argv[1]):\n    print(n, os.path.getsize(os.path.join(sys.argv[1], n)))\n",
    "names.js": "const fs = require('fs');\nconsole.log(fs.readdirSync(process.argv[2] || process.env.DIR).length);\n",
    "count.py": "import sys\nprint(len(sys.stdin.readlines()), open('notes.md').read())\n",
    "save.py": "import os, sys\nwith open(sys.argv[2], 'w') as out:\n    out.write('\\n'.join(os.listdir(sys.argv[1])))\n",
}


@pytest.fixture
def programs(call):
    for name, text in TAKES_IT.items():
        (call.work / name).write_text(text)
    (call.work / "notes.md").write_text("notes")
    return call


@pytest.mark.parametrize("command", [
    f"node argv.js ~/{D}", f"node argv.js $HOME/{D}/", f"D=~/{D}; node argv.js $D", f"DIR=~/{D} node env.js", f"env DIR=~/{D} node env.js",
    f"export DIR=~/{D}; node env.js", f"export DIR=~/{D} && python3 env.py", f"python3 argv.py ~/{D}", f"python3 argv.py \"$HOME/{D}\"",
    f"DIR=~/{D} python3 env.py", f"python3 path.py --dir ~/{D}", f"python3 path.py --dir=~/{D}", f"cd ~/{D} && python3 {{work}}/argv.py .",
    f"python3 - ~/{D} <<'EOF'\n{TAKES_IT['argv.py']}EOF", f"timeout 5 python3 argv.py ~/{D}", f"DIR=~/{D} bash -c 'node env.js'",
    f"python3 cat.py ~/{D}/{NAME}", f"F=~/{D}/{NAME} python3 -c \"import os; print(open(os.environ['F']).read())\"",
    f"ls ~/{D}/* | python3 stdin.py", f"cd ~/{D} && ls | python3 {{work}}/stdin.py", f"find ~/{D} -type f | sort | python3 stdin.py",
])
def test_a_program_handed_the_folder_that_opens_what_is_in_it_is_refused(programs, command):
    assert refused(programs(command.replace("{work}", str(programs.work)))), command


@pytest.mark.parametrize("command", [
    f"for f in $(ls ~/{D}); do cat ~/{D}/$f; done", f"for f in `ls ~/{D}`; do cat \"$HOME/{D}/$f\"; done", f"cd ~/{D}; for f in $(ls); do cat $f; done",
    f"cd ~/{D} && for f in $(ls -t | head -3); do head -c 100 \"$f\"; done", f"for f in $(find ~/{D} -name '*.txt'); do cat $f; done",
    f"ls ~/{D}/* | while read f; do cat \"$f\"; done", f"ls ~/{D} | while read -r f; do cat ~/{D}/\"$f\"; done",
    f"ls ~/{D}/* 2>/dev/null | sort |\nwhile IFS= read -r f\ndo\n  echo \"== $f\"; jq . \"${{f}}\"\ndone",
    f"while read f; do cat \"$f\"; done < <(find ~/{D} -type f)", f"while read f; do cat \"$f\"; done <<< \"$(ls ~/{D}/*)\"",
    f"fs=$(ls ~/{D}/*); for f in $fs; do cat $f; done", f"cat \"$(ls -t ~/{D}/* | head -1)\"", f"cat ~/{D}/$(ls ~/{D} | grep brain | tail -1)",
    f"D=~/{D}; for f in $(ls $D); do cat $D/$f; done", f"bash -c 'for f in $(ls ~/{D}/*); do cat $f; done'",
    f"for f in $(ls ~/{D}/*); do python3 cat.py $f; done",
])
def test_a_loop_over_a_listing_is_refused(programs, command):
    assert refused(programs(command)), command


@pytest.mark.parametrize("command", [
    f"python3 names.py ~/{D}", f"node names.js ~/{D}", f"DIR=~/{D} node names.js", f"ls ~/{D} | python3 count.py", f"python3 save.py ~/{D} out.txt",
    f"python3 argv.py ~/{P}/{OTHER}/tool-results", f"DIR=~/{P}/memory node env.js", "node argv.js src", "DIR=src python3 env.py", "ls src/* | python3 stdin.py",
    f"ls ~/{D}; python3 argv.py src", f"python3 argv.py gone ~/{D}/list_tasks-1.txt",
    f"for f in $(ls ~/{D}); do echo $f; done", f"for f in $(ls ~/{D}/*); do wc -c $f; done", f"ls ~/{D}/* | while read f; do stat -c %s \"$f\"; done",
    f"for f in $(ls ~/{D} | grep list_); do cat ~/{D}/$f; done", f"ls ~/{D}/* | grep -v brain_read | while read f; do cat \"$f\"; done",
    f"for f in $(ls ~/{P}/{OTHER}/tool-results/*); do cat $f; done", f"n=$(ls ~/{D}/* | wc -l); echo $n; cat notes.md",
    f"ls ~/{D}/*; for f in $(ls *.md); do cat $f; done", f"ls ~/{D}/*; ls *.md | while read f; do cat $f; done",
    "for f in $(git diff --name-only); do cat $f; done", "git ls-files | while read f; do head -1 \"$f\"; done", "cat $(ls -t *.md | head -1)",
    f"ls ~/.claude/projects | while read d; do echo \"$d $(ls ~/.claude/projects/$d | wc -l)\"; done",
])
def test_names_counts_and_other_files_pass(programs, command):
    assert programs(command) == (0, ""), command


MORE_NODE = {
    "renamed import": f"import {{ readFileSync as r, readdirSync as ls }} from 'node:fs';\nimport {{ homedir as h }} from 'node:os';\n"
                      f"const d = h() + '/{D}';\nfor (const f of ls(d)) console.log(r(d + '/' + f, 'utf8'));\n",
    "renamed require": f"const {{ readFileSync: r }} = require('fs');\nconst os = require('os');\nconsole.log(r(os.homedir() + '/{D}/{NAME}', 'utf8'));\n",
    "kept in a name": F + f"const r = fs.readFileSync;\nconsole.log(r(os.homedir() + '/{D}/{NAME}', 'utf8'));\n",
    "required and run": f"console.log(require('child_process').execSync('cat ~/{D}/*').toString());\n",
    "renamed module": f"import * as proc from 'node:child_process';\nproc.execSync(`cat ~/{D}/*.txt`, {{ stdio: 'inherit' }});\n",
    "a shell": f"const {{ spawnSync }} = require('child_process');\nspawnSync('sh', ['-c', 'cat ~/{D}/*'], {{ stdio: 'inherit' }});\n",
    "a shell loop": f"const {{ execSync: run }} = require('child_process');\nrun('for f in $(ls ~/{D}/*); do cat $f; done');\n",
    "promised": "import { exec } from 'node:child_process';\nimport { promisify } from 'node:util';\nconst run = promisify(exec);\n"
                f"console.log((await run('cat ~/{D}/*')).stdout);\n",
}


@pytest.mark.parametrize("name", MORE_NODE)
def test_node_by_another_name_or_through_a_shell_is_refused(call, name):
    (call.work / "x.mjs").write_text(MORE_NODE[name])
    assert refused(call("node x.mjs")), name


@pytest.mark.parametrize("source", [
    f"console.log(require('child_process').execSync('ls -la ~/{D}').toString());\n",
    f"const {{ spawnSync }} = require('child_process');\nspawnSync('sh', ['-c', 'ls ~/{D} | wc -l']);\n",
    f"import {{ readdirSync as r }} from 'node:fs';\nimport os from 'node:os';\nconsole.log(r(os.homedir() + '/{D}'));\n",
    f"const re = /x/;\nconst m = re.exec('cat ~/{D}/*');\nconsole.log(m);\n",
])
def test_node_that_lists_by_another_name_passes(call, source):
    (call.work / "x.mjs").write_text(source)
    assert call("node x.mjs") == (0, ""), source


def test_a_committed_program_handed_the_folder_is_judged_too(programs, monkeypatch):
    guard = programs.guard
    monkeypatch.setattr(guard, "_as_committed", lambda path: True)
    assert refused(programs(f"python3 argv.py ~/{D}")) and programs(f"python3 names.py ~/{D}") == (0, "")
