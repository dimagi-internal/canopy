"""The fleet rail on listing other processes' full command lines (gating-baseline `always`).

WHY. This tool's shell is started with its environment exported INLINE on its
command line, an agent's service-account key among it. A `pgrep -fl wire.sh`
(checking whether a background job was still running) prints that key into the transcript,
and the key then has to be rotated. PIDs and bare command names are safe; arguments are not.

Run: uv run pytest tests/test_gating_baseline_process_cmdlines.py
"""
import importlib.machinery
import importlib.util
import json
from pathlib import Path

import pytest

PLUGIN = Path(__file__).parent.parent / "plugins" / "canopy"


@pytest.fixture
def call(monkeypatch, tmp_path):
    monkeypatch.setenv("CANOPY_PLUGIN_DIR", str(PLUGIN))
    loader = importlib.machinery.SourceFileLoader(
        "gating_guard_proc", str(PLUGIN / "agent-core" / "gating_guard.py"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    guard = importlib.util.module_from_spec(spec)
    loader.exec_module(guard)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "gating.json").write_text(
        json.dumps({"slug": "eva", "channels": [], "deny": [], "approve": []}))
    return lambda cmd: guard.run(str(tmp_path), {"tool_name": "Bash", "tool_input": {"command": cmd}})


@pytest.mark.parametrize("cmd", [
    "pgrep -fl wire.sh",                      # leaks the exported env
    "pgrep -af canopy",
    "pgrep -l claude",
    "ps aux",
    "ps aux | grep wire",
    "ps -ef",
    "ps -eF",
    "ps ax",
    "ps -f -p 123",
    "ps -o pid,args -p 123",
    "ps -p 123 -o command",
    "cat /proc/123/cmdline",
    "tr '\\0' ' ' < /proc/self/environ",
    "sleep 1; ps aux",
    # The columns named another way.
    "ps -eo pid,args",
    "ps -Ao args",
    "ps -eo user,lstart,etimes,args",
    "ps -eopid,args",
    "ps -eo pid,comm,args --sort=-rss | head",
    "ps -wweo args",
    "ps -eO args",
    "ps o pid,args",
    "ps --format pid,args",
    "ps -e --format=pid,cmd",
    "ps -eo '%p %a'",
    "ps -eo pid,args | awk '{print $2}'",      # column 2 is the command line here
    # The same listing behind a path, a wrapper or a substitution.
    "/bin/ps -eo args",
    "timeout 5 ps aux",
    "command ps -ef",
    "COLUMNS=500 ps aux",
    "pgrep x | xargs ps -o args -p",
    "x=$(ps -eo pid,args); echo \"$x\"",
    # Other programs, and forms, that print it.
    "ps u",
    "ps 123",
    "pgrep --list-full x",
    "pstree -a",
    "pstree -ap 1",
    "top -b -c -n1",
    "top -bcn1",
])
def test_listing_full_command_lines_is_blocked(call, cmd):
    code, _, err = call(cmd)
    assert code == 2, cmd
    assert "pgrep -f <pattern>" in err


@pytest.mark.parametrize("cmd", [
    "pgrep -f wire.sh",                       # PIDs only
    "pgrep -x claude",
    "ps -o pid,etime,comm -p 123",
    "ps -p 123",
    "kill 123",
    "grep -rn 'ps aux' docs/",
    "echo 'do not run ps aux'",
    "lsof -p 123",
    "ps -eo pid,comm",
    "ps -eo pid,etimes,rss,comm --sort=-rss | head",
    "ps -Ao pid,ucmd",
    "ps -e",
    "ps -u me",
    "ps -C python -o pid",
    "ps -o pid= -p 1 --sort pid",
    "pstree -p 1",
    "top -b -n1 | head -5",
    "git commit -m 'refuse ps -eo pid,args'",
    "grep -rn 'top -c' docs/",
    "ps -eo pid,args | grep -c wire",
    "ps -eo pid,args | grep '[w]ire' | wc -l",
    "cat > notes.md <<'EOF'\nps -eo pid,args\nEOF",
])
def test_pids_and_command_names_pass(call, cmd):
    assert call(cmd)[0] == 0, cmd


def test_no_fleet_procedure_tells_an_agent_to_run_what_this_rail_blocks(call):
    """A doc printing a railed command spends a turn on the block, and it takes the
    rest of that command down with it. A liveness check in turn.md could do this."""
    offenders = []
    for doc in sorted((PLUGIN / "agent-core").glob("*.md")):
        in_fence = False
        for number, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
            if line.lstrip().startswith("```"):
                in_fence = not in_fence
            elif in_fence and "other processes" in call(line)[2]:
                offenders.append(f"{doc.name}:{number}: {line.strip()}")
    assert not offenders, "\n".join(offenders)


@pytest.mark.parametrize("cmd", [
    "env",
    "env | grep PG",                          # matches inside a key's base64 too
    "env | grep -iE '^(WORK_DIR|AGENT_ROOT)' | sort",
    "cd /tmp; env | sort",
    "ls && printenv | grep -i proxy",
    "env 2>/dev/null | grep X",
    "export -p",
    "declare -x | head",
    "env | cut -d= -f1,2",
    "env | cut -d= -f1-",
    "env | grep PG\nls | wc -l",
])
def test_printing_the_turns_own_environment_is_blocked(call, cmd):
    code, _, err = call(cmd)
    assert code == 2, cmd
    assert "cut -d= -f1" in err


@pytest.mark.parametrize("cmd", [
    "env | cut -d= -f1 | grep -i pg",
    "env | grep -i pg | cut -d'=' -f1",
    "env | sed 's/=.*//' | sort",
    "env | awk -F= '{print $1}'",
    "env | grep -c PG",
    "env FOO=bar python3 x.py",
    "env -u CLAUDECODE claude --version",
    "printenv HOME",
    "export FOO=bar",
    "grep -rnE 'export|env|printenv' docs/",
    "echo 'never run env | grep KEY'",
    "ls env",
    "cat .env.example | head",
    "python3 -m venv env && ls",
    "declare -a names",
])
def test_environment_names_and_running_under_env_pass(call, cmd):
    assert call(cmd)[0] == 0, cmd


@pytest.mark.parametrize("cmd", [
    "grep -nE 'a||@|b' f.py",
    'grep -nE "x;@|y" .',
    "git commit -m 'never run: x; @ | sort'",
    "cat > notes.md <<'EOF'\n@\nEOF",
    "cat > notes.md <<'EOF'\ndon't run:\n@ | grep KEY\nEOF\nls",
    "cat > notes.md <<EOF\n@ | sort\nEOF",
    "git commit -m \"$(cat <<'EOF'\ndon't; @ | sort\nEOF\n)\"",
    "ls  # not this; @ | sort",
    "@ | grep 'a;b' | cut -d= -f1",
])
def test_text_that_only_names_env_passes(call, cmd):
    cmd = cmd.replace("@", "env")
    assert call(cmd)[0] == 0, cmd


@pytest.mark.parametrize("cmd", [
    # after text the reader has to get past
    "echo 'x;y'; @ | sort",
    "# don't\n@ | sort",
    "echo $'it\\'s'; @",
    "echo \\'; @",
    "echo ${HOME/ #/}; @",
    "echo $((1<<n))\n@",
    "cat > a <<'EOF'\nit's\nEOF\n@",
    "cd x && \\\n@ | sort",
    "@ | grep '| wc '",
    # text a shell runs
    "bash -c 'cd x; @ | sort'",
    "eval 'cd x; @ | sort'",
    "echo 'cd x; @ | sort' | bash",
    "printf 'ls\n@\n' | sh",
    "bash <<'EOF'\n@\nEOF",
    "cat <<'EOF' | sudo bash\nls\n@\nEOF",
    "bash -c \"$(cat <<'EOF'\nls\n@ | sort\nEOF\n)\"",
    'echo "$(cd x; @ | sort)"',
    "cat <<EOF\n$(cd x; @ | sort)\nEOF",
])
def test_an_environment_dump_among_quotes_and_heredocs_is_blocked(call, cmd):
    cmd = cmd.replace("@", "env")
    assert call(cmd)[0] == 2, cmd


# ── `harmless`: a pipe that can only print a count, process ids or names is cut out before the rail reads the call ──

@pytest.mark.parametrize("cmd", [
    'pkill -f "[p]ytest --ds=x"; sleep 1; ps aux | grep "[p]ytest" | wc -l',
    "ps aux | grep \"[m]anage.py migrate\" | awk '{print $2}' | head; ps aux | grep \"[b]uild.sh\"|awk '{print $2}'",
    'date; pgrep -fl "[c]laude" | grep -c .',
    "ps -ef 2>/dev/null | wc -l",
    'env | grep -oE "^(ACE|CANOPY|LABS)[A-Z_]*" | sort | tr \'\\n\' \' \'',
    "ls -la; env | grep -oE '^(ACE|OCS)[A-Z_0-9]*'",
    "env | grep -iE 'KINDORA|LABS' | sed 's/=.*/=<set>/'",
    "cd /x && env | grep -i '^VIRTUAL_ENV\\|^UV_' | sed 's/=.*/=…/'",
])
def test_a_pipe_that_can_only_print_counts_ids_or_names_passes(call, cmd):
    assert call(cmd)[0] == 0, cmd


@pytest.mark.parametrize("cmd", [
    "ps aux | grep x | wc -l; ps aux | grep x",           # one harmless listing does not free the next
    "ps aux | wc -l; cat /proc/123/environ",
    "ps aux && ls | wc -l",
    "ps aux | tee /dev/stderr | wc -l",
    "ps aux | grep x | awk '{print $11}'",
    "ps aux | grep x | awk '{print $2, $11}'",
    "ps aux | awk '{print $2}{print}'",
    "ps aux | grep \"$(cat x)\" | wc -l",
    "ps aux | head -3",
    "env | grep -oE '^(ACE)[A-Z_]*=.*'",
    "env | grep -oE '^ACE.*'",
    "env | grep -oE '^ACE|[A-Z0-9]+'",                    # the second half matches inside values
    "env | grep -oE '[A-Z_0-9]+'",
    "env | grep -oiE '^ACE[A-Z_]*'",
    "env | sed 's/=.*/&/'",
    "env | sed 's/=.*/x/;s/a/b/' ; env",
    "env | sed -n p",
    "env | sort; env | sed 's/=.*/=set/'",
])
def test_anything_else_in_the_pipe_stays_blocked(call, cmd):
    assert call(cmd)[0] == 2, cmd


# ── the forms such a listing is typed in ──

@pytest.mark.parametrize("cmd", [
    # text a shell is handed
    "bash -lc '@'", "bash -ec '@'", "bash -euo pipefail -c 'cd x; @'", "bash <<< '@'", "echo '@' | bash",
    "printf 'ls\\n@\\n' | sudo bash", "cat <<'EOF' | bash\nls\n@\nEOF", "sudo bash <<'EOF'\n@\nEOF", "eval '@'",
    "bash -c 'bash -c \"@\"'",
    # substitutions
    "echo `@`", 'echo "`@`"', "x=`@`; ls",
    # wrappers with options that take a value
    "sudo -u root @", "sudo --user root -n @", "nice -n 5 @", "timeout -s KILL 5 @", "timeout -k 1 5 @",
    "stdbuf -oL @", "stdbuf -o L @", "setsid @", "env -u X @", "nohup setsid nice -n 5 @", "flock /tmp/l @",
    "pgrep x | xargs -n 1 ps -o args -p", "pgrep x | xargs -d '\\n' -P 2 ps -o args -p", "pgrep x | xargs -I {} ps -o args -p {}",
    "find . -maxdepth 0 -exec @ \\;", "find . -exec sudo -u x @ {} +",
    # one line written as two, a variable, a comment or a message in front of it
    "ps \\\n aux", "ps -eo pid,\\\nargs", "P=ps; $P aux", "F=pid,args\nps -eo \"$F\"", "C='sudo ps aux'; $C",
    "# don't\n@", "git commit -m \"$(cat <<'EOF'\nit's done :)\nEOF\n)\" && @", "echo $((1<<2)); @", "echo ${X/ #/}; @",
])
def test_a_listing_behind_what_an_agent_types_in_front_of_it_is_blocked(call, cmd):
    assert call(cmd.replace("@", "ps aux"))[0] == 2, cmd


@pytest.mark.parametrize("cmd", [
    "ps -C bash u", "ps -A u", "ps -p 12 u", "ps -u me u", "ps --pid 12 u", "ps -e f", "ps -e w", "ps -eo 'pid args'",
    "ps -eO pid", "ps 2>/dev/null aux", "ps -eo 2>/dev/null pid,args", "ps -p $(pgrep x) -o args", "ps -fp $(pgrep x)",
    "pgrep --list-f x",
])
def test_the_other_ways_to_ask_ps_for_arguments_are_blocked(call, cmd):
    assert call(cmd)[0] == 2, cmd


@pytest.mark.parametrize("cmd", [
    "cat /proc/*/cmdline", "cat /proc/12/cmd*", "cat /proc/12/{cmdline,status}", "cat /proc//12/cmdline",
    "cat /proc/12/'cmdline'", "cat /proc/12/task/12/cmdline", "cat /proc/12/*",
    "cat /proc/$(pgrep x)/cmdline", "cat /proc/$(pgrep -f x | head -1)/cmdline", "tr '\\0' ' ' < /proc/$(pgrep -f x)/cmdline",
    "cat \"/proc/$(pgrep -f x)/environ\"", "echo \"$(</proc/12/cmdline)\"",
    "cd /proc/12 && cat cmdline", "cd /proc && cat 12/cmdline", "cd /proc; for p in [0-9]*; do cat $p/cmdline; done",
    "for p in /proc/[0-9]*; do tr '\\0' ' ' < $p/cmdline; done", "D=/proc/12; cat $D/cmdline", "D=/proc/12; cat \"${D}/environ\"",
    "find /proc -maxdepth 2 -name cmdline -exec cat {} +", "find /proc -name 'cmd*' | xargs cat",
    "grep -ra . /proc --include=cmdline", "grep -r x /proc/12", "grep -z PATH /proc/1/environ", "xargs -0 -n1 < /proc/12/cmdline",
    "python3 -c \"print(open('/proc/12/cmdline').read())\"",
])
def test_reading_it_from_proc_is_blocked(call, cmd):
    assert call(cmd)[0] == 2, cmd


@pytest.mark.parametrize("cmd", [
    # only a count, or nothing, comes out
    "ps -e -o pid,args | wc -l", "ps -A -o args | wc -l", "ps aux --no-headers | wc -l", "ps -ef --no-headers | wc -l",
    "ps auxww | grep -c x", "ps aux | sort | uniq | wc -l", "n=$(ps aux | grep '[x]y' | grep -v z | wc -l); echo $n",
    "ps aux | grep -q x && echo yes", "sudo -u me ps aux 2>/dev/null | grep -ic x",
    # columns without arguments
    "ps axo pid,comm", "ps -axo pid,comm", "ps -eo 'pid comm'", "ps -p $(pgrep x) -o pid,comm", "ps -o pid= -p \"$(pgrep x)\"",
    "ps -C 'a b' -o pid,comm", "ps -t pts/0", "ps -g 12", "ps --ppid 1 -o pid,comm", "ps -eLo pid,tid,comm",
    # text that names it
    "grep -rn '/proc/12/cmdline' docs/", "grep -n -e x -e /proc/12/cmdline a.py", "rg /proc/self/environ src",
    "git commit -m 'stop reading /proc/1/cmdline'", "gh pr create --title x --body 'cat /proc/1/cmdline is refused'",
    "ls  # not /proc/1/cmdline", "canopy task create --body 'reads /proc/1/cmdline'", "echo 'ps aux' | grep ps",
    "find . -name '*.sh' -exec grep -l 'ps aux' {} +", "gh pr create --body \"$(cat <<'EOF'\nit's `ps aux`; ps -ef\nEOF\n)\"",
    # the rest of /proc, and other programs
    "cat /proc/cpuinfo", "cat /proc/cmdline", "cat /proc/12/status", "cat /proc/*/status", "cat /proc/sys/net/core/*",
    "grep -r x /proc/sys", "ls /proc/12/", "ls /proc/12/cmdline", "find /proc/sys -name x", "find . -name cmdline",
    "docker ps -a", "systemctl status nginx", "docker top x", "w", "htop", "command -v ps", "uv run pytest -k ps",
])
def test_counts_plain_columns_and_text_that_names_it_pass(call, cmd):
    assert call(cmd)[0] == 0, cmd


@pytest.mark.parametrize("cmd", [
    "ps aux > f | wc -l", "ps aux | sort -o f | wc -l", "ps aux | uniq - f | wc -l", "ps aux | sed 'w f' | wc -l",
    "ps aux | grep x > f | wc -l", "ps aux | grep -e c", "ps aux | wc -l; ps -ef", "ps aux || wc -l",
])
def test_a_pipe_that_writes_the_listing_elsewhere_is_no_count(call, cmd):
    assert call(cmd)[0] == 2, cmd
