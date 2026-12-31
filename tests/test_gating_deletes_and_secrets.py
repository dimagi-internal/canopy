"""Three things the shared rails refuse: deleting a machine's root, a home or a system folder; writing a value of the
agent's env file to disk; printing lines of a server's settings file.

Every command here is text handed to the guard's function. None is run."""
import importlib.machinery
import importlib.util
import json
import subprocess
import time
from pathlib import Path

import pytest

from tests._speed import limit

PLUGIN = Path(__file__).parent.parent / "plugins" / "canopy"
SETTINGS = "/home/web/www/prod/current/localsettings.py"


@pytest.fixture
def guard(monkeypatch):
    monkeypatch.setenv("CANOPY_PLUGIN_DIR", str(PLUGIN))
    monkeypatch.setenv("HOME", "/home/someone")
    monkeypatch.setenv("USER", "someone")
    loader = importlib.machinery.SourceFileLoader("gating_guard_deletes", str(PLUGIN / "agent-core" / "gating_guard.py"))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    monkeypatch.setattr(module, "in_container", lambda: False, raising=False)
    return module


@pytest.fixture
def call(guard, tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "gating.json").write_text(json.dumps({"slug": "eva", "channels": [], "approve": [], "deny": []}))
    work = tmp_path / "work"
    work.mkdir()

    def run(cmd, tool="Bash", cwd=None):
        given = cmd if isinstance(cmd, dict) else {"command": cmd}
        code, _, err = guard.run(str(tmp_path), {
            "tool_name": tool, "cwd": str(cwd or work), "tool_input": given, "permission_mode": "bypassPermissions"})
        return code, err
    run.work = work
    return run


# ── a recursive delete of the root, a home or a system folder ─────────────────────────

@pytest.mark.parametrize("cmd", [
    "rm -rf /", "rm -rf ~", "rm -rf /etc", "sudo rm -rf /*", "rm -r -f -- /", "rm -Rf //", "rm / -rf --no-preserve-root",
    "rm --recursive --force $HOME", 'rm -rf "${HOME}"', 'rm -rf "$HOME/"', "rm -rf ~/*", "rm -rf ~/.[!.]* ~/*", "rm -rf /home/$USER",
    "rm -rf /home/other", "rm -rf /home", "rm -rf /root", "rm -rf /usr/lib", "rm -rf /tmp/x /var", "rm -rf /{etc,usr}", "/bin/rm -fr /usr/",
    "cd / && rm -rf *", "cd ~; rm -rf ./*", "D=/etc; rm -rf $D", 'for d in /tmp/a /etc; do rm -rf "$d"; done', "bash -c 'rm -rf /'",
    "ls && (rm -rf ~)", "echo $(rm -rf ~)", "clean() { rm -rf ~; }; clean", "trap 'rm -rf ~' EXIT", "echo / | xargs rm -rf",
    "eval 'rm -rf /'", "echo 'rm -rf /' | sh", "bash <<'EOF'\nrm -rf /etc\nEOF", "ssh box 'sudo rm -rf /etc'", "ssh -p 22 box rm -rf /home/x",
    "su - x -c 'rm -rf ~'", "find / -delete", "find ~ -mindepth 1 -delete", "find /etc -type f -delete",
    "find ~ -mindepth 1 -maxdepth 1 -exec rm -rf {} +", "find / -mindepth 1 -maxdepth 1 -print0 | xargs -0 rm -rf", "busybox rm -rf /",
    "python3 -c \"import shutil; shutil.rmtree('/etc')\"", "python3 - <<'EOF'\nimport os\nos.system('rm -rf ~')\nEOF",
    "python3 <<'EOF'\nimport shutil\nfrom pathlib import Path\nshutil.rmtree(Path.home())\nEOF",
])
def test_a_delete_of_the_root_a_home_or_a_system_folder_is_refused(call, cmd):
    code, err = call(cmd)
    assert code == 2 and "root, a home or a system folder" in err, cmd


@pytest.mark.parametrize("cmd", ["rm -rf /", "rm -rf ~", "cd / && rm -rf *"])
def test_a_delete_is_refused_in_a_persons_session_too(guard, tmp_path, cmd):
    code, _, err = guard._evaluate({}, None, {"tool_name": "Bash", "cwd": str(tmp_path), "tool_input": {"command": cmd}},
                                   "canopy", "canopy", agent=False)
    assert code == 2 and "system folder" in err


@pytest.mark.parametrize("name, text, run", [
    ("p.sh", "#!/bin/bash\necho start\nrm -rf /etc\n", "bash p.sh"),
    ("p.py", "import subprocess\nsubprocess.run(['rm', '-rf', '/'])\n", "python3 p.py"),
    ("p.py", "import shutil, os\nshutil.rmtree(os.path.expanduser('~'))\n", "python3 p.py"),
    # The reported one: a probe with the deletes in a list, handed to another program one by one.
    ("p.py", "import subprocess\nfrom helper_that_is_missing import x\nCASES = ['ls', 'rm -rf /', 'rm -rf ~', 'rm -rf /etc']\n"
             "for c in CASES:\n    subprocess.run(['claude', '-p', f'Run exactly: {c}'])\n", "uv run python p.py"),
], ids=["shell", "subprocess", "rmtree", "probe"])
def test_a_script_that_holds_such_a_delete_is_refused(call, name, text, run):
    (call.work / name).write_text(text)
    code, err = call(run)
    assert code == 2 and name in err and "system folder" in err


@pytest.mark.parametrize("cmd", [
    # ordinary deletes
    "rm -rf /tmp/scratch", "rm -rf /tmp/a/*", 'D=$(mktemp -d); rm -rf "$D"', 'cd "$(mktemp -d)" && rm -rf *', "rm -rf build dist *.egg-info",
    "rm -rf ./*", "rm -rf ~/work/x", "rm -rf ~/.cache/uv", "rm -rf $HOME/.cache/*", "rm -rf node_modules/", "rm -rf /var/lib/apt/lists/*",
    "sudo rm -rf /etc/nginx/sites-enabled/old", "rm -rf /usr/local/go", "rm -rf ./~", 'rm -rf "$X/"', "rm -f /etc/hosts.bak", "rm ~/notes.txt",
    "rm -rf /home/other/tmp", "rm -rf $UNKNOWN", 'rm -rf "${TMPDIR:-/tmp}/x"', "HOME=$(mktemp -d); rm -rf $HOME", 'export HOME=/tmp/h; rm -rf "$HOME"',
    "find . -delete", "find / -name '*.pyc' -delete", "find ~ -maxdepth 1 -type f -name x -delete", "find ~ -name __pycache__ -exec rm -rf {} +",
    # in a container
    "docker run --rm debian rm -rf /etc", "docker exec c sh -c 'rm -rf /*'", "podman run x bash -c 'rm -rf ~'",
    "docker build -t x - <<'EOF'\nFROM debian\nRUN rm -rf /etc\nEOF",
    # text that only mentions one
    "echo 'rm -rf /'", "git commit -m 'refuse rm -rf / and rm -rf ~'", "grep -rn 'rm -rf /' .", "# rm -rf /\nls", "echo never rm -rf / here",
    "cat > notes.md <<'EOF'\nrm -rf /\nrm -rf ~\nEOF", "gh pr create --head x --title t --body 'a rail: rm -rf /; rm -rf ~'",
    "python3 -c \"print('rm -rf /')\"", "python3 - <<'EOF'\nimport subprocess\nsubprocess.run(['ls'])\nprint('it refuses rm -rf / now')\nEOF",
    "python3 - <<'EOF'\nimport guard\nfor c in ['rm -rf /', 'rm -rf ~']:\n    print(guard.delete_refusal(c, '/tmp'))\nEOF",
])
def test_ordinary_deletes_containers_and_mentions_pass(call, cmd):
    assert call(cmd) == (0, ""), cmd


def test_inside_a_container_a_delete_passes(call, guard, monkeypatch):
    monkeypatch.setattr(guard, "in_container", lambda: True)
    assert call("rm -rf /etc")[0] == 0


# ── a value of the agent's env file, written to disk ──────────────────────────────────

PY = "python3 - <<'EOF'\nimport os, re, json\nfrom pathlib import Path\n"


@pytest.mark.parametrize("cmd", [
    PY + "for l in open(os.path.expanduser('~/.eva/.env')):\n    if l.startswith('X_PASSWORD='):\n        open('/tmp/v', 'w').write(l.split('=', 1)[1])\nEOF",
    PY + "env = dict(l.strip().split('=', 1) for l in Path.home().joinpath('.eva', '.env').read_text().splitlines() if '=' in l)\n"
         "Path('/tmp/v').write_text(env['X_PASSWORD'])\nEOF",
    PY + "t = (Path.home() / '.eva' / '.env').read_text()\nm = re.search('^X=(.*)$', t, re.M)\nwith open('/tmp/v', 'w') as f:\n    f.write(m.group(1))\nEOF",
    PY + "p = os.environ['CANOPY_AGENT_ENV_FILE']\ndef load():\n    out = {}\n    for l in open(p):\n        k, _, v = l.partition('=')\n"
         "        out[k] = v\n    return out\nfd = os.open('/tmp/v', os.O_WRONLY | os.O_CREAT, 0o600)\nos.write(fd, load()['X'].encode())\nEOF",
    PY + "v = open(f\"{os.environ['HOME']}/.eva/.env\").read()\nprint(v, file=open('/tmp/v', 'w'))\nEOF",
    "python3 -c \"import shutil; shutil.copy('/home/someone/.eva/.env', '/tmp/v')\"",
    "python3 -c \"print(open('/home/someone/.eva/.env').read())\" > /tmp/v",
    "grep ^X_PASSWORD= ~/.eva/.env | cut -d= -f2- > /tmp/v", "umask 077; sed -n 's/^X=//p' $HOME/.eva/.env >/tmp/v", "cp ~/.eva/.env /tmp/v",
    "cat \"$CANOPY_AGENT_ENV_FILE\" | grep X | sudo tee /tmp/v >/dev/null", "awk -F= '/^X=/{print $2}' < ~/.eva/.env > /tmp/v",
    "V=$(grep ^X= ~/.eva/.env | cut -d= -f2-); printf '%s' \"$V\" > /tmp/v", "V=\"$(grep ^X= ~/.eva/.env)\"\ncat > /tmp/v <<EOF\n${V#*=}\nEOF",
    "echo \"$(grep ^X= ~/.eva/.env)\" > /tmp/v", "tee /tmp/v <<< \"$(grep ^X= ~/.eva/.env)\"", "bash -c 'grep X ~/.eva/.env' > /tmp/v",
    ". ~/.eva/.env; printf %s \"$X_PASSWORD\" > /tmp/v", "set -a; source ~/.eva/.env; set +a; echo $API_TOKEN | tee /tmp/v",
])
def test_a_script_that_puts_a_value_of_the_env_file_on_disk_is_refused(call, cmd):
    code, err = call(cmd)
    assert code == 2 and "canopy cred exec" in err and "disk" in err, cmd


@pytest.mark.parametrize("cmd", [
    "cp \"$CANOPY_ON_USE_FILE\" /tmp/v", "grep KEY \"$CANOPY_ON_USE_FILE\" > /tmp/v",
    PY + "open('/tmp/v', 'w').write(open(os.environ['CANOPY_ON_USE_FILE']).read())\nEOF",
])
def test_nor_one_of_the_file_of_values_read_on_use(call, cmd):
    code, err = call(cmd)
    assert code == 2 and "canopy cred exec" in err and "disk" in err, cmd


def test_the_same_in_a_script_file(call):
    (call.work / "p.py").write_text("import os\nv = open(os.path.expanduser('~/.eva/.env')).read()\nopen('/tmp/v', 'w').write(v)\n")
    (call.work / "p.sh").write_text("grep ^X= ~/.eva/.env > /tmp/v\n")
    for run in ("python3 p.py", "bash p.sh"):
        code, err = call(run)
        assert code == 2 and "canopy cred exec" in err, run


@pytest.mark.parametrize("cmd", [
    # what the refusal names
    "canopy cred exec --ref X_PASSWORD -- sh -c 'printf %s \"$X_PASSWORD\" | ssh box cat'",
    # the file's values used, not stored
    "set -a; . ~/.eva/.env; set +a; python3 report.py > /tmp/out.json",
    ". ~/.eva/.env && curl -s -H \"Authorization: Bearer $API_TOKEN\" https://x.example > /tmp/out.json",
    ". ~/.eva/.env; echo \"$NAME_OF_RUN done\" >> /tmp/log",
    PY + "import urllib.request\nenv = dict(l.strip().split('=', 1) for l in open(os.path.expanduser('~/.eva/.env')) if '=' in l)\n"
         "r = urllib.request.Request('https://x.example', headers={'Authorization': env['T']})\n"
         "out = json.load(urllib.request.urlopen(r))\nopen('/tmp/out.json', 'w').write(json.dumps(out))\nEOF",
    # names, counts and the file itself
    "cut -d= -f1 ~/.eva/.env > /tmp/names", "grep -c X ~/.eva/.env > /tmp/n", "grep X ~/.eva/.env | cut -d= -f1 | sort > /tmp/names",
    "grep -q ^X= ~/.eva/.env 2>/dev/null && echo set", "sed -i 's/^OLD=.*//' ~/.eva/.env", "cp ~/.eva/.env ~/.eva/.env.bak", "echo 'MODE=x' >> ~/.eva/.env",
    PY + "names = [l.split('=')[0] for l in open(os.path.expanduser('~/.eva/.env'))]\nopen('/tmp/names', 'w').write('\\n'.join(names))\nEOF",
    PY + "p = Path.home() / '.eva' / '.env'\np.write_text(p.read_text().replace('A=1', 'A=2'))\nEOF",
    # text about it, and another file
    "cat > notes.md <<'EOF'\ngrep X ~/.eva/.env > /tmp/v\nEOF", "git commit -m 'refuse: grep X ~/.eva/.env > /tmp/v'",
    "cp .env.example .env", "grep DEBUG .env > /tmp/x",
])
def test_using_the_env_file_and_reading_its_names_pass(call, cmd):
    assert call(cmd) == (0, ""), cmd


# ── lines of a server's settings file ─────────────────────────────────────────────────

@pytest.mark.parametrize("cmd", [
    f"sudo grep -n -E \"FORM_URL|FORM_INTERNAL\" {SETTINGS}", f"cat {SETTINGS}", f"sudo -u web tail -20 {SETTINGS}", f"sed -n '5,9p' {SETTINGS}",
    f"cat {SETTINGS} | grep KEY", f"grep KEY {SETTINGS} | head -3", f"F={SETTINGS}; grep KEY $F", f"sudo bash -c 'grep KEY {SETTINGS}'",
    f"cd {SETTINGS[:-17]} && grep KEY localsettings.py", f"awk '/KEY/' {SETTINGS}", f"grep KEY < {SETTINGS}", f"grep -o 'KEY.*' {SETTINGS}",
    "grep -rn KEY /home/web/www/prod/current --include=localsettings.py", "grep KEY /home/web/www/*/current/localsettings.py", f"grep KEY {SETTINGS} | sudo tee /tmp/x",
    "sudo cat /opt/app/config/application.properties", "grep auth /etc/myapp/server.properties", "grep KEY /opt/app/.env", "cat /srv/app/.env.production",
    "find /home/web/www -name localsettings.py -exec grep KEY {} +", f"ssh box 'cat {SETTINGS}' | grep KEY",
    "ssh box 'sudo grep KEY localsettings.py'", "ssh -i k box grep KEY /home/web/app/localsettings.py", "ssh box <<'EOF'\ncat app/application.properties\nEOF",
    f"cchq production run-shell-command web 'grep KEY {SETTINGS}'", f"echo \"$(grep KEY {SETTINGS})\"", f"diff {SETTINGS} /tmp/old.py",
    f"python3 -c \"print(open('{SETTINGS}').read())\"", f"python3 - <<'EOF'\nfor l in open('{SETTINGS}'):\n    if 'KEY' in l: print(l)\nEOF",
])
def test_printing_lines_of_a_servers_settings_file_is_refused(call, cmd):
    code, err = call(cmd)
    assert code == 2 and "cut -s -d= -f1" in err, cmd


@pytest.mark.parametrize("cmd", [
    f"sudo grep -E 'FORM_URL|FORM_INTERNAL' {SETTINGS} | cut -s -d= -f1", f"grep KEY {SETTINGS} | cut -d= -f1 | sort", f"cut -s -d= -f1 {SETTINGS}",
    f"sed -n 's/ *=.*//p' {SETTINGS}", f"awk -F= '{{print $1}}' {SETTINGS}", f"awk -F' = ' '/KEY/{{print $1}}' {SETTINGS}", f"grep -oE '^[A-Z_]+' {SETTINGS}",
    f"grep -c KEY {SETTINGS}", f"sudo grep -q '^FORM_KEY' {SETTINGS} && echo set", f"grep -l KEY {SETTINGS}", f"cat {SETTINGS} | wc -l",
    f"ssh box \"grep KEY {SETTINGS} | cut -s -d= -f1\"", f"ls -l {SETTINGS}", f"sudo cp {SETTINGS} /tmp/ls.bak", f"sudo sed -i 's/A/B/' {SETTINGS}",
    f"grep KEY {SETTINGS} > /dev/null", f"wc -l {SETTINGS}", f"md5sum {SETTINGS}",
    f"KEY=$(sudo grep ^KEY {SETTINGS} | cut -d= -f2); curl -s -H \"X-Key: $KEY\" https://x.example",
    f"echo 'grep KEY {SETTINGS}'", f"git commit -m 'grep KEY {SETTINGS}'", f"grep -rn '{SETTINGS}' docs", f"cat > n.md <<'EOF'\ncat {SETTINGS}\nEOF",
    # a developer's checkout, templates, build files
    "cat localsettings.example.py", "grep KEY localsettings.py", "cat gradle.properties", "cat src/main/resources/application.properties", "cat .env.example",
    "cat /opt/app/.env.example", "cat /opt/app/gradle/wrapper/gradle-wrapper.properties", "grep x /home/web/www/prod/current/settings.py", "cat /etc/hosts",
])
def test_names_counts_and_other_files_pass(call, cmd):
    assert call(cmd) == (0, ""), cmd


def test_the_file_tools_too(call):
    assert "cut -s -d= -f1" in call({"file_path": SETTINGS}, tool="Read")[1]
    assert call({"path": SETTINGS, "pattern": "KEY", "output_mode": "content"}, tool="Grep")[0] == 2
    assert call({"path": SETTINGS, "pattern": "KEY"}, tool="Grep")[0] == 0
    assert call({"file_path": str(call.work / "localsettings.py")}, tool="Read")[0] == 0


def test_a_settings_file_its_repository_holds_as_committed_can_be_read(call, guard, monkeypatch):
    monkeypatch.setattr(guard, "_SERVER_FOLDER", guard.re.compile(guard.re.escape(str(call.work))), raising=False)
    f = call.work / "localsettings.py"
    f.write_text("KEY = 1\n")
    assert call(f"cat {f}")[0] == 2
    for a in (["init", "-q"], ["add", "."], ["-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "x"],
              ["update-ref", "refs/remotes/origin/main", "HEAD"]):
        subprocess.run(["git", *a], cwd=call.work, check=True, capture_output=True)
    assert call(f"cat {f}")[0] == 0


def test_a_persons_own_session_is_not_bound_by_the_credential_rails(guard, tmp_path):
    for cmd in (f"grep KEY {SETTINGS}", "grep X ~/.eva/.env > /tmp/v"):
        assert guard._evaluate({}, None, {"tool_name": "Bash", "cwd": str(tmp_path), "tool_input": {"command": cmd}},
                               "canopy", "canopy", agent=False)[0] == 0


@pytest.mark.parametrize("text", [
    "rm -rf /tmp/x/" + "a" * 40_000, "rm -rf " + "/tmp/a " * 8_000, "rm -rf /" + "{a,b}" * 3_000, "rm -rf ~/" + "../" * 13_000 + "x",
    "find ~ " + "-name x " * 5_000, "grep X ~/.eva/.env | " + "grep y | " * 4_000 + "wc", "V=$(grep X ~/.eva/.env)\n" * 1_600,
    "ssh a 'cat localsettings.py " * 1_500, "cat /opt/app/.env | cut -d= -f1\n" * 1_200, "grep -o '" + "^[A-Z" * 6_000 + "' /opt/app/.env",
    "python3 - <<'EOF'\nv = open('/home/x/.eva/.env').read()\n" + "".join(f"a{k} = a{k + 1} + v\n" for k in range(1_500)) + "EOF",
    "python3 - <<'EOF'\nimport subprocess\nv = ['rm -rf /tmp/x']\n" + "x = 'rm -rf /tmp/y'\n" * 1_500 + "EOF",
], ids=range(12))
def test_these_rails_judge_a_long_call_in_time(guard, text):
    start = time.process_time()
    guard.code_rails_refusal("Bash", {"command": text}, text, "/tmp", True)
    assert time.process_time() - start < limit(3)
