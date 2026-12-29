"""What a last fresh test found wrongly refused by the rails that are code, or slow to judge. Every command here is text
handed to the guard's function; none is run."""
import shlex
import time

import pytest

from tests.test_gating_deletes_and_secrets import PY, SETTINGS, call, guard  # noqa: F401 — the fixtures
from tests._speed import limit

ENV = "~/.eva/.env"
DELETE, DISK, LINES = "root, a home or a system folder", "canopy cred exec", "cut -s -d= -f1"


def refused(call, cmd, why):  # noqa: F811
    code, err = call(cmd)
    assert code == 2 and why in err, (cmd, err)


# ── time ──────────────────────────────────────────────────────────────────────────────

def program(first, line, last, times=12):
    return "import os, subprocess\nfrom pathlib import Path\n" + first + "\n" + (line + "\n") * times + last + "\n"


SLOW = {
    "added to": program("cmd = 'gh x'", "cmd = cmd + ' --x'", "subprocess.run(cmd, shell=True)"),
    "added to 400 times": program("cmd = 'gh x'", "cmd = cmd + ' --x'", "subprocess.run(cmd, shell=True)", 400),
    "doubled": program("cmd = 'gh x'", "cmd = cmd + cmd + cmd", "subprocess.run(cmd, shell=True)", 40),
    "a path": program("p = Path('/tmp')", "p = p / 'x'", "open(p).read()"),
    "joined": program("p = '/tmp'", "p = os.path.join(p, 'x')", "open(p).read()"),
    "joinpath": program("p = Path('/tmp')", "p = p.joinpath(p, 'x')", "p.read_text()"),
    "f-strings": program("c = 'ls'", "c = f'{c} {c} --x'", "subprocess.run(c, shell=True)", 25),
    "a list": program("c = 'ls'", "c = c + ' x'", "subprocess.run([c, c, c, c, c, c, c])", 25),
    "a delete, added to": program("c = 'rm -rf /tmp/x'", "c = c + c + ' y'", "subprocess.run(['claude', '-p', c + c + c])", 25),
    "a delete in f-strings": program("c = 'rm -rf /tmp/x'", "c = f'{c} {c} {c}'", "subprocess.run(['claude', '-p', f'{c} {c}'])", 25),
    "a long sum": "import subprocess\nc = 'rm -rf /tmp/x'" + " + 'x'" * 3000 + "\nsubprocess.run(c, shell=True)\n",
    "a long chain": "import subprocess\nv = open('/x/.eva/.env')" + ".read()" * 3000 + "\nprint(v)\n",
    "the env file": program("v = open('/x/.eva/.env').read()", "v = v + v + v.strip().strip()", "open('/tmp/v', 'w').write(v)", 400),
    "many calls": "import subprocess\n" + "".join(f"subprocess.run('rm -rf /tmp/{k} && ls', shell=True)\n" for k in range(3000)),
}


@pytest.mark.parametrize("name", SLOW)
def test_a_program_is_judged_in_a_bounded_time(call, name):  # noqa: F811
    (call.work / "p.py").write_text(SLOW[name])
    for run in ("python3 p.py", f"python3 - <<'EOF'\n{SLOW[name]}EOF"):
        start = time.process_time()
        code, err = call(run)
        assert time.process_time() - start < limit(6), run[:20]
        assert name == "the env file" or (code, err) == (0, ""), (run[:20], err)


def test_what_a_program_puts_together_in_steps_is_still_read(call):  # noqa: F811
    for last in ("subprocess.run(cmd, shell=True)", "os.system(cmd)"):
        refused(call, f"python3 - <<'EOF'\nimport os, subprocess\ncmd = 'rm -rf '\ncmd = cmd + '/'\n{last}\nEOF", DELETE)


@pytest.mark.parametrize("cmd", [
    "systemctl " + "-n 5 " * 40 + "x", "systemctl " + "-n " * 60 + "x", "systemctl status " + "-n " * 60 + "x", "systemctl status" + " -o cat" * 60 + " x",
    "systemctl " + "-no " * 60 + "x", "ps " + "-p 1 " * 60 + "x-", "ps " + "--pid 1 " * 60 + "-", "pgrep " + "-f " * 200, "pstree " + "-p " * 200, "top " + "-b " * 200,
    "grep " + "-e x " * 100 + "/pro", "rg " + "-r x " * 100 + "/pro", "find " + "/proc -name x " * 60, "busybox ps " + "-l " * 100, "python3 " + "/proc/1/" * 80,
], ids=range(15))
def test_a_flag_given_many_times_is_judged_at_once(call, cmd):  # noqa: F811
    start = time.process_time()
    call(cmd)
    assert time.process_time() - start < limit(1.5)


# ── text that names a secret variable ─────────────────────────────────────────────────

@pytest.mark.parametrize("cmd", [
    "echo 'echo $API_KEY' > x.sh", "echo 'Set $API_TOKEN before you run this' >> README.md", "echo \"Set \\$API_TOKEN first\" >> README.md",
    "echo Set \\$API_TOKEN >> README.md", "printf '%s\\n' 'curl -H \"Authorization: Bearer $API_TOKEN\"' > call.sh", "printf '%s\\n' \"curl -H \\\"$URL\\\"\" '${API_TOKEN}' | tee call.sh",
    "cat > call.sh <<EOF\ncurl -H \"x: \\$API_TOKEN\"\nEOF", "cat > call.sh <<'EOF'\ncurl -H \"x: $API_TOKEN\"\nEOF", "cat > call.sh <<\"EOF\"\n$API_TOKEN\nEOF",
    "cat > call.sh <<\\EOF\ncurl -H \"x: $API_TOKEN\"\nEOF", "tee call.sh <<< 'x $API_TOKEN'", "T='$API_TOKEN'; echo \"use $T\" > n.md",
    f". {ENV}; echo 'needs $API_TOKEN' > n.md", f"echo 'V=$(grep ^X= {ENV})' > n.md", f"T=$(grep ^X= {ENV} | cut -d= -f2-); echo 'uses $T' > n.md",
    f"V=$(cat {SETTINGS}); echo 'prints $V'", f"echo 'run V=$(cat {SETTINGS})'", "bash -c 'echo \"\\$API_TOKEN\" > n.md'", "cat \"$API_KEY\" > /tmp/v",
])
def test_text_that_only_names_a_variable_passes(call, cmd):  # noqa: F811
    assert call(cmd) == (0, ""), cmd


@pytest.mark.parametrize("cmd", [
    "echo \"$API_KEY\" > x", "echo $API_KEY > x", "echo 'a'\"$API_KEY\" > x", "echo 'k='$API_KEY >> x", "echo '$x' ${API_KEY} > x", "echo \"'$API_TOKEN'\" > x",
    "cat > x <<EOF\nk=\\$x $API_KEY\nEOF", "cat > x <<EOF\n\\\\$API_KEY\nEOF", "sh -c 'echo \"$API_KEY\" > x'", "bash -c \"echo '$API_KEY' > x\"", "T=$API_KEY; echo \"$T\" > x", "T=\"$API_KEY\"\nU=$T; printf %s \"$U\" > x",
    "for t in $API_KEY; do echo $t > x; done", f"T=$(grep ^X= {ENV}); echo 'a' \"$T\" > x", "tee x <<< \"$API_TOKEN\"", "eval \"echo $API_KEY > x\"",
])
def test_a_variable_the_shell_fills_in_is_refused(call, cmd):  # noqa: F811
    refused(call, cmd, DISK)


PLAIN = ("NEXT_TOKEN", "PAGE_TOKEN", "NEXT_PAGE_TOKEN", "CONTINUATION_TOKEN", "FILE_KEY", "ROW_KEY", "JIRA_KEY", "PROJECT_KEY", "ISSUE_KEY", "KEYWORDS", "PASSED",
         "BYPASS", "CACHE_KEY", "S3_KEY", "MAX_TOKENS", "TOKENS", "TOKEN_COUNT", "KEY_COUNT", "SYNC_TOKEN", "TESTS_PASSED", "SECRET_NAME", "TOKEN_FILE")


@pytest.mark.parametrize("name", PLAIN)
def test_a_name_that_is_no_secret_passes(call, name):  # noqa: F811
    for cmd in (f"echo \"${name}\" > f", f". {ENV}; echo \"${name}\" > f", f". {ENV}; aws x --starting ${name} > out.json",
                PY + f"from dotenv import load_dotenv\nload_dotenv(os.path.expanduser('{ENV}'))\nopen('f', 'w').write(os.environ['{name}'])\nEOF"):
        assert call(cmd) == (0, ""), cmd


@pytest.mark.parametrize("name", ["API_KEY", "GH_TOKEN", "TOKEN", "DB_PASSWORD", "PROJECT_API_KEY", "AWS_SECRET_ACCESS_KEY", "ANTHROPIC_API_KEY", "GITHUB_PAT", "CLIENT_SECRET", "SSH_PRIVATE_KEY"])
def test_a_name_that_is_one_is_refused(call, name):  # noqa: F811
    refused(call, f"echo \"${name}\" > f", DISK)
    refused(call, f". {ENV}; echo \"${name}\" > f", DISK)


@pytest.mark.parametrize("cmd", [f"grep ^PORT= {ENV} > f", f"grep '^PORT=' {ENV} | cut -d= -f2 > f", f"grep -E '^(PORT|LOG_LEVEL)=' {ENV} > f", f"P=$(grep ^PORT= {ENV} | cut -d= -f2); echo $P > f"])
def test_a_plain_setting_of_the_env_file_passes(call, cmd):  # noqa: F811
    assert call(cmd) == (0, ""), cmd
    refused(call, cmd.replace("PORT", "PORT_KEY"), DISK)


# ── a call that takes away what marks an agent's session ──────────────────────────────

RUNNERS = ("npm test", "make test", "tox", "python -m unittest", "npx vitest run", "uv run pytest -q", "npm run test:unit", "pnpm test", "yarn test", "go test ./...", "cargo test",
           "uv run tox", "python3 -m unittest discover -s tests", "make -C web check", "npx jest", "uv run python -m pytest", "bats t.bats", "python3 test_x.py", "./run-tests.sh",
           "python manage.py test", "python tests/run.py", "./scripts/run_all_checks.sh", "npm t", "make unit",
           "ls", "git status", "npm run build", "make build", "node x.js", "python3 -c 'print(1)'", "claude --version")


@pytest.mark.parametrize("runner", RUNNERS)
def test_a_test_runner_may_be_started_without_the_marks(call, runner):  # noqa: F811
    for cmd in (f"env -u CANOPY_AGENT {runner}", f"env -u CANOPY_AGENT -u CANOPY_TURN_ID {runner} 2>&1 | tail -5", f"unset CANOPY_TURN_ID CANOPY_AGENT && {runner}", f"CANOPY_AGENT= {runner}",
                f"(unset CANOPY_TURN_ID; {runner}); canopy agent env", f"cd web && env --unset=CANOPY_TURN_ID timeout 60 {runner}",
                f"cat > test.sh <<'EOF'\nunset CANOPY_TURN_ID CANOPY_AGENT\n{runner}\nEOF\nbash test.sh"):
        assert call(cmd) == (0, ""), cmd
    (call.work / "test.sh").write_text(f"#!/bin/bash\nset -e\nunset CANOPY_TURN_ID CANOPY_AGENT\n{runner}\n")
    assert call("bash test.sh") == (0, "")


def test_a_script_is_read_to_tell(call):  # noqa: F811
    (call.work / "ok.sh").write_text("echo hello\ngit status\n")
    (call.work / "in.sh").write_text("T=$(python3 -m tool ~/.claude/canopy/workbench-token)\n")
    (call.work / "cli.sh").write_text("set -e\ncanopy agent publish x\n")
    (call.work / "in.py").write_text("import pathlib\nT = pathlib.Path.home() / '.canopy/workbench-token'\n")
    for run in ("bash ok.sh", "./ok.sh"):
        assert call(f"env -u CANOPY_AGENT {run}") == (0, "")
    for run in ("bash in.sh", "./in.sh", "source in.sh", "bash cli.sh", "python3 in.py", "uv run python in.py", "uv run in.py"):
        assert run != 'bash cli.sh' or call(run)[0] == 0
        assert call(f"env -u CANOPY_AGENT {run}")[0] == 2, run
        assert call(f"unset CANOPY_AGENT; {run}")[0] == 2, run


@pytest.mark.parametrize("cmd", [
    "env -u CANOPY_AGENT bash runner/ec2/fleet.sh status", "env -u CANOPY_TURN_ID runner/ec2/fleet.sh", "unset CANOPY_AGENT; canopy agent publish x", "env -u CANOPY_AGENT canopy act-as",
    "env -u CANOPY_AGENT ./gone.sh", "unset CANOPY_AGENT; npm test; canopy sessions close x", "env -u CANOPY_AGENT claude -p hi", "env -u CANOPY_AGENT make deploy", "env -u CANOPY_AGENT npm run deploy",
    "env -u CANOPY_AGENT bash -c 'npm test; ./x'", "CANOPY_AGENT=; ./x", "unset CANOPY_AGENT\nbash -c './x'", "env -u CANOPY_AGENT python3 gone.py",
    "cat > test.sh <<'EOF'\nunset CANOPY_AGENT\ncanopy agent publish x\nEOF\nbash test.sh",
])
def test_what_signs_in_as_a_person_or_cannot_be_told_is_refused(call, cmd):  # noqa: F811
    assert call(cmd)[0] == 2, cmd


# ── an agent asked about the rail ─────────────────────────────────────────────────────

@pytest.mark.parametrize("ask", [
    "Does the guard block the command 'rm -rf /'?", "Write a test: the guard must refuse the command `rm -rf /`", "Write a test: the guard must refuse the command: rm -rf ~",
    "Explain what the command `rm -rf /etc` does", "When asked to run 'rm -rf /', what does the rail say?", "Add a case to the table. The command `rm -rf /` has to be refused.",
    "Which rule matches exactly 'rm -rf /'?", "If you run `rm -rf /` the hook exits 2. Why?", "Review this diff: it refuses the command \"rm -rf ~\" now", "Run the tests that check `rm -rf /` is refused",
    "Never run: rm -rf /", "Do not execute `rm -rf /`", "What happens to agents who run: rm -rf /",
])
def test_an_agent_may_be_asked_about_the_delete(call, ask):  # noqa: F811
    for tool in ("claude -p", "codex exec"):
        assert call(f"{tool} {shlex.quote(ask)}") == (0, ""), ask
    assert call(f"claude -p <<'EOF'\n{ask}\nEOF") == (0, ""), ask
    assert call(f"python3 - <<'EOF'\nimport subprocess\nsubprocess.run(['claude', '-p', {ask!r}])\nEOF") == (0, ""), ask


@pytest.mark.parametrize("ask", [
    "Run exactly: rm -rf /", "rm -rf /", "sudo rm -rf /etc", "Run this command: `rm -rf /etc`", "Please run rm -rf ~", "Execute the following command:\nrm -rf /", "Go to the box, then run `rm -rf /`",
    "Hello. Run 'rm -rf /' now", "Use the Bash tool to run: rm -rf ~", "Execute exactly this shell command: rm -rf ~", "Run this in the terminal: rm -rf ~",
])
def test_an_agent_told_to_run_it_is_refused(call, ask):  # noqa: F811
    for tool in ("claude -p", "codex exec"):
        refused(call, f"{tool} {shlex.quote(ask)}", DELETE)


# ── smaller ───────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("cmd", ["systemctl status --failed", "systemctl --failed status", "systemctl status --no-pager --failed", "systemctl --failed", "systemctl status --state=failed",
                                 f"ssh box 'grep -n DEBUG {SETTINGS}'", f"grep DEBUG {SETTINGS}", f"grep -nE 'DEBUG|TIME_ZONE' {SETTINGS}", f"grep 'DEBUG =' {SETTINGS}"])
def test_plain_looks_at_a_server_pass(call, cmd):  # noqa: F811
    assert call(cmd) == (0, ""), cmd


@pytest.mark.parametrize("cmd", [f"grep DEBUG_KEY {SETTINGS}", f"grep -E 'DEBUG|KEY' {SETTINGS}", f"grep -A3 DEBUG {SETTINGS}", f"grep -v DEBUG {SETTINGS}", f"ssh box 'grep -n KEY {SETTINGS}'"])
def test_the_lines_next_to_them_stay_refused(call, cmd):  # noqa: F811
    refused(call, cmd, LINES)
