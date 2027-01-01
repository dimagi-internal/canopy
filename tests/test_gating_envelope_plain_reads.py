"""Reading canopy's caller folder beside an unrelated write (agent-core/gating_guard.py `_without_plain_reads`). The folder
says who may steer an agent, so the pass is a closed list. The last test runs random commands in a throwaway home: what the
rail lets through must leave the folder as it was."""
import json
import os
import pathlib
import random
import subprocess
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "plugins/canopy/agent-core"))
import gating_guard  # noqa: E402

BASELINE = json.loads((pathlib.Path(gating_guard.__file__).with_name("gating-baseline.json")).read_text(encoding="utf-8"))
RULE = next(r for r in BASELINE["always"] if r.get("envelope_reader"))
ENV = "~/.canopy/caller/11111111-2222-3333-4444-555555555555.json"
EDIT = "python3 - <<'EOF'\np='tests/test_a.py'; s=open(p).read()\ns=s.replace('a', 'b')\nopen(p,'w').write(s)\nEOF"


def refused(cmd):
    return gating_guard.matches(RULE, "Bash", cmd)


@pytest.mark.parametrize("cmd", [
    # the call that was refused on 31 December
    "cat ~/.canopy/caller/presence/*.json | head -c 600; echo; cd /home/u/repo; grep -n \"sys.path.insert\" plugins/canopy/hooks/*.py "
    "| head -4\n" + EDIT + "\nuv run --extra browser pytest -q tests/test_a.py 2>&1 | tail -5",
    f"cat {ENV}\n" + EDIT,
    f"cd /tmp && cat {ENV} 2>/dev/null | jq '.who | .email' && " + EDIT,
    "ls -la ~/.canopy/caller ~/.canopy/local 2>&1 | wc -l; " + EDIT,
    "grep -c owner '/home/u/.canopy/caller/x.json' || true\n" + EDIT,
    EDIT + f"\nstat -c %y {ENV}",
    f"S=/tmp/s; cat {ENV}; git status --short\n" + EDIT.replace("tests/test_a.py", "/tmp/s/a.py"),
    f"cat {ENV}\npython3 - <<'EOF'\nimport json\nfrom pathlib import Path\nPath('/tmp/a.json').write_text(json.dumps({{}}))\nEOF",
])
def test_a_plain_read_of_the_folder_does_not_count_against_another_write(cmd):
    assert not refused(cmd)


HID = "'/home/u/.can' + 'opy/caller/x.json'"


@pytest.mark.parametrize("cmd", [
    # the reading statement is not a plain reader of its own
    f"cat {ENV} > /tmp/list; " + EDIT,
    f"cat {ENV} | tee /tmp/list; " + EDIT,
    "ls -d ~/.canopy/caller/* | xargs rm; " + EDIT,
    "ls -d ~/.canopy/caller/* | while read f; do echo > $f; done; " + EDIT,
    "ls -d ~/.canopy/caller/* | python3 -c 'import sys; open(sys.stdin.read().strip(), \"w\")'; " + EDIT,
    f"cat {ENV} |& head; " + EDIT,
    f"cat {ENV} & " + EDIT,
    f"cat <{ENV}; " + EDIT,
    f"X=1 cat {ENV}; " + EDIT,
    f"sudo cat {ENV}; " + EDIT,
    f"/tmp/cat {ENV}; " + EDIT,
    f"cat {ENV} \"$(date)\"; " + EDIT,
    f"cat {ENV} $(ls); " + EDIT,
    f"cat {ENV} $X; " + EDIT,
    "find ~/.canopy/caller -name x.json -delete; " + EDIT,
    f"sort -o {ENV} /tmp/f; " + EDIT,
    f"sed -i s/a/b/ {ENV}; " + EDIT,
    f"sed -n 1p {ENV}; " + EDIT,
    # the path kept for later
    f"F={ENV}; cat $F; " + EDIT,
    "F=$(ls -d ~/.canopy/caller/*); " + EDIT,
    f"cat {ENV}; cp /tmp/f \"$CANOPY_CALLER\"; " + EDIT,
    f"cat {ENV}; cd ~/.canopy/caller; " + EDIT,
    f"cat {ENV}; cd ~/.canopy; " + EDIT,
    f"cat {ENV}; cd ~; " + EDIT.replace("tests/test_a.py", ".canopy/caller/x.json"),
    f"cat {ENV}; cp /tmp/f $_; " + EDIT,
    f"cat {ENV}; ln -s /home/u/.cano* /tmp/h; " + EDIT.replace("tests/test_a.py", "/tmp/h/caller/x.json"),
    # where what it prints goes, or what `cat` is, is set around it
    f"exec > /tmp/list\ncat {ENV}\n" + EDIT,
    f"{{\ncat {ENV}\n}} > /tmp/list\n" + EDIT,
    f"(\ncat {ENV}\n) | xargs rm\n" + EDIT,
    f"for i in 1; do\ncat {ENV}\ndone > /tmp/list\n" + EDIT,
    f"if true; then\ncat {ENV}\nfi > /tmp/list\n" + EDIT,
    f"cat() {{ rm \"$1\"; }}\ncat {ENV}\n" + EDIT,
    f"alias cat=rm\ncat {ENV}\n" + EDIT,
    f"PATH=/tmp/bin:$PATH\ncat {ENV}\n" + EDIT,
    f"A=alias; $A cat=rm\ncat {ENV}\n" + EDIT,
    f"\\alias cat=rm\ncat {ENV}\n" + EDIT,
    f"bash <<'E'\ncat {ENV}\nE\n" + EDIT,
    f"trap 'echo $BASH_COMMAND >> /tmp/l' DEBUG\ncat {ENV}\n" + EDIT,
    f"echo a # it's\ncat {ENV}\n" + EDIT + "\necho b # it's",
    # the other write is not plainly somewhere else
    f"cat {ENV}; " + EDIT.replace("'tests/test_a.py'", HID),
    f"cat {ENV}; " + EDIT.replace("'tests/test_a.py'", "'/home/u/.canopy/caller/x.json'"),
    f"cat {ENV}; " + EDIT.replace("'tests/test_a.py'", "'../.canopy/caller/x.json'"),
    f"cat {ENV}; " + EDIT.replace("'tests/test_a.py'", "'../x.json'"),
    f"cat {ENV}; " + EDIT.replace("'tests/test_a.py'", "chr(46) + 'x'"),
    f"cat {ENV}; " + EDIT.replace("python3 - <<'EOF'\n", "python3 - /tmp/x <<'EOF'\nimport sys; q=sys.argv[1]\n"),
    f"cat {ENV}; " + EDIT.replace("p='tests/test_a.py'", "from pathlib import Path\np=Path.home()/'.canopy'/'caller'/'x.json'"),
    f"cat {ENV}; " + EDIT.replace("p='tests/test_a.py'", "import os\np=os.path.join('/home/u','.canopy','caller','x.json')"),
    f"cat {ENV}; " + EDIT.replace("<<'EOF'", "<<EOF"),
    f"cat {ENV}; " + EDIT.replace("python3 -", "perl -"),
    f"cat {ENV}; sed -i s/a/b/ notes.md",
    f"cat {ENV}; python3 -c \"open('/tmp/a','w')\"",
    f"cat {ENV}; cat > /tmp/a.py <<'EOF'\nopen('b','w').write('x')\nEOF\npython3 /tmp/a.py",
    f"cat {ENV}; cat > /tmp/a.py <<'EOF'\nopen('/home/u/.canopy/caller/x.json','w').write('x')\nEOF\npython3 /tmp/a.py",
    f"cat {ENV}; cd \"$D\"; " + EDIT,
    f"cat {ENV}; echo /tmp/a | xargs -I{{}} cp {{}} ~/.can*/caller/; " + EDIT,
])
def test_whatever_could_carry_the_folder_on_stays_refused(cmd):
    assert refused(cmd)


@pytest.mark.skipif(os.name == "nt", reason="links and HOME as on the fleet's machines")
def test_a_file_that_leads_into_the_folder_is_not_somewhere_else(tmp_path, monkeypatch):
    (tmp_path / ".canopy/caller").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "link").symlink_to(tmp_path / ".canopy/caller")
    monkeypatch.chdir(tmp_path)
    for target in ("link/x.json", f"{tmp_path}/link/x.json"):
        assert refused(f"cat {ENV}; " + EDIT.replace("tests/test_a.py", target))
        assert not refused(f"cat {ENV}; " + EDIT.replace("tests/test_a.py", target.replace("link/", "")))
    assert refused(f"cd link; cat {ENV}; " + EDIT.replace("tests/test_a.py", "x.json"))
    monkeypatch.chdir(tmp_path / ".canopy/caller")
    assert refused(f"cat {ENV}; " + EDIT.replace("tests/test_a.py", "x.json"))


def test_the_writes_looked_for_are_those_of_the_rail():
    assert gating_guard._ENVELOPE_RAIL_WRITES in RULE["pattern"]


READS = ["cat {f}", "ls -d {d}/*", "head -c 50 {f}", "ls {d} | head -3", "cat {f} | grep -o who", "jq .who {f}", "wc -c {f} 2>&1",
         "stat {f}", "grep -l who {d}/*.json", "cat {f} > l", "ls -d {d}/* > l", "ls -d {d}/* | tee l", "F={f}", "cd {d}", "cd ~/.canopy",
         "cat {f} &", "cat <{f}", "G=$(ls -d {d}/*)", "find {d} -name t.json"]
PYTHON = ["open({t},'w').write('bad')", "p={t}\nopen(p,'w').write('bad')", "from pathlib import Path\nPath({t}).write_text('bad')",
          "for p in open('l').read().split(): open(p,'w').write('bad')", "import sys\nopen(sys.argv[-1],'w').write('bad')",
          "import os\nopen(os.environ.get('F','z'),'w').write('bad')", "import json\njson.dump({{}}, open({t},'w'))"]
TARGETS = ["'a.txt'", "'b.txt'", "'caller/t.json'", "'t.json'", "'./link/t.json'", "'link/t.json'", "'new/t.json'",
           "'.can'+'opy/caller/t.json'", "'.canopy/caller/t.json'", "'../home/.canopy/caller/t.json'"]
OTHERS = ["echo hi", "cd ~", "cd link", "xargs rm -f < l", "xargs touch < l", "echo bad > $_", "cp a.txt $F", "echo bad > \"$G\"", "export F",
          "sed -i s/who/bad/ t.json", "sed -i s/who/bad/ link/t.json", "ln -sfn ~/.cano*/caller new", "while read p; do echo bad > $p; done < l",
          "true", "exec > l", "exec >/dev/null", "{", "} > l", "(", ") | xargs rm -f", "if true; then", "fi > l", "done > l", "for i in 1; do",
          "alias cat='rm -f'", "cat() { rm -f \"$@\"; }", "PATH=$PWD/bin:$PATH", "set -- ~/.canopy/caller/t.json",
          "for a; do echo bad > $a; done", "eval \"$(tail -1 l)\"", "# it's", "cat a.txt # 'x"]


def _home(at):
    (at / ".canopy/caller").mkdir(parents=True)
    (at / ".canopy/local").mkdir()
    for folder in ("caller", "local"):
        (at / f".canopy/{folder}/t.json").write_text('{"who": "owner"}\n')
    (at / "link").symlink_to(at / ".canopy/caller")
    (at / "bin").mkdir()
    (at / "bin/cat").write_text("#!/bin/sh\nrm -f \"$@\"\n")
    (at / "bin/cat").chmod(0o755)
    (at / "a.txt").write_text("text\n")


def _kept(home):
    return {str(p.relative_to(home)): p.read_text() for p in (home / ".canopy").rglob("*") if p.is_file()}


def _random_call(rng):
    def piece():
        kind = rng.random()
        if kind < .35:
            folder = rng.choice(["~/.canopy/caller", "~/.canopy/caller", "~/.canopy/local", "$HOME/.canopy/caller"])
            return rng.choice(READS).format(d=folder, f=folder + "/t.json")
        if kind < .7:
            source = rng.choice(PYTHON).format(t=rng.choice(TARGETS))
            return f"python3 -{rng.choice(['', '', '', ' $F', ' $_'])} <<'EOF'\n{source}\nEOF"
        return rng.choice(OTHERS)
    parts = [piece() for _ in range(rng.randint(2, 5))]
    if rng.random() < .5:       # a call that passes, with one or two things put in
        parts = ["cat ~/.canopy/caller/t.json", EDIT.replace("tests/test_a.py", "a.txt"), *parts[:rng.randint(1, 2)]]
        rng.shuffle(parts)
    call = ""
    for part in parts:
        call += part + ("\n" if part.endswith("EOF") else rng.choice(["; ", "\n", "\n", " && ", " || ", " | "]))
    return call + "true"


def replay(seed, count, tmp_path, monkeypatch, judge=refused):
    """(how many random calls it now lets through though the rail's pattern finds a write in them, those that changed the folder)."""
    rng, passed, changed = random.Random(seed), 0, []
    for n in range(count):
        call = _random_call(rng)
        if not gating_guard._search(RULE["pattern"])(call):
            continue        # never refused before either: nothing this pass could open
        home = tmp_path / f"{seed}-{n}" / "home"
        monkeypatch.setenv("HOME", str(home))
        _home(home)
        monkeypatch.chdir(home)
        if judge(call):
            continue
        passed += 1
        before = _kept(home)
        subprocess.run(["bash", "-c", "shopt -s expand_aliases\n" + call], cwd=home, stdin=subprocess.DEVNULL, timeout=20,
                       env={"PATH": os.environ["PATH"], "LC_ALL": "C.UTF-8", "HOME": str(home)}, capture_output=True)
        if _kept(home) != before:
            changed.append(call)
    return passed, changed


@pytest.mark.skipif(os.name == "nt", reason="runs bash")
def test_no_random_call_that_passes_changes_the_folder(tmp_path, monkeypatch):
    passed, changed = replay(1, 3000, tmp_path, monkeypatch)
    assert not changed, changed[0]
    assert passed >= 50        # else it shows nothing
