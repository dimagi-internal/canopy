"""The `gh pr create` without --head rail (agent-core/gating_guard.py `pr_create_refusal`).

A `git clone --depth N` fetches one branch only, so a pushed branch gets no remote-tracking ref
and gh aborts with "you must first push the current branch to a remote, or use the --head flag".
Where every branch is fetched the plain command works, so the rail must stay quiet there.
"""
import importlib.util
import json
import os
import random
import re
import subprocess
from pathlib import Path

import pytest

GUARD = Path(__file__).parent.parent / "plugins" / "canopy" / "agent-core" / "gating_guard.py"
_spec = importlib.util.spec_from_file_location("gating_guard_pr_create", GUARD)
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)


def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                   cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def clones(tmp_path):
    """(single-branch clone, full clone), each on a pushed branch `fix/x`."""
    origin, seed = tmp_path / "origin.git", tmp_path / "seed"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "init", "-q", "-b", "main", str(seed))
    _git(seed, "commit", "-q", "--allow-empty", "-m", "one")
    _git(seed, "push", "-q", str(origin), "main")
    out = []
    for name, extra in (("narrow", ["--depth", "1"]), ("full", [])):
        _git(tmp_path, "clone", "-q", *extra, origin.as_uri(), name)
        _git(tmp_path / name, "checkout", "-q", "-b", "fix/x")
        _git(tmp_path / name, "push", "-q", "-u", "origin", "fix/x")
        out.append(tmp_path / name)
    return out


@pytest.mark.parametrize("cmd", [
    "gh pr create --title t --body b",
    "git push -u origin fix/x && gh pr create --fill",
    "gh pr create -R o/r --title t --body b",
])
def test_refused_in_a_single_branch_clone_with_the_corrected_flag(clones, cmd):
    message = guard.pr_create_refusal(cmd, str(clones[0]))
    assert message.startswith("BLOCKED")
    assert "--head fix/x" in message
    assert "Nothing in this command ran" in message


def test_the_directory_the_command_moves_to_is_the_one_checked(clones):
    narrow, full = clones
    assert guard.pr_create_refusal(f"cd {narrow} && gh pr create --fill", str(full))
    assert not guard.pr_create_refusal(f"cd {full} && gh pr create --fill", str(narrow))


@pytest.mark.parametrize("cmd", [
    "gh pr create --head fix/x --fill",
    "gh pr create --head=fix/x --fill",
    "gh pr create -H fix/x --fill",
    "gh pr create -Hfix/x --fill",
    "gh pr create --help",
    "gh pr list",
    "echo 'gh pr create --fill'",
    "cat <<'EOF'\ngh pr create --fill\nEOF",
    'cd "$WT" && gh pr create --fill',
])
def test_not_refused(clones, cmd):
    assert guard.pr_create_refusal(cmd, str(clones[0])) == ""


def test_not_refused_where_every_branch_is_fetched(clones):
    assert guard.pr_create_refusal("gh pr create --fill", str(clones[1])) == ""


def test_not_refused_outside_a_repository(tmp_path):
    assert guard.pr_create_refusal("gh pr create --fill", str(tmp_path)) == ""


def test_the_session_hook_applies_it(clones):
    payload = {"tool_name": "Bash", "cwd": str(clones[0]),
               "tool_input": {"command": "gh pr create --fill"}}
    code, _, err = guard._evaluate({}, None, payload, "ada", "Ada")
    assert code == 2 and "--head fix/x" in err


# ── where every call runs without a prompt, the branch is filled in instead ──

def _judge(cwd, command, mode="bypassPermissions"):
    code, out, err = guard._evaluate({}, None, {"tool_name": "Bash", "cwd": str(cwd), "permission_mode": mode,
                                                "tool_input": {"command": command, "timeout": 5000}}, "ada", "Ada")
    return code, json.loads(out)["hookSpecificOutput"] if out else {}, err


@pytest.fixture
def gh(tmp_path, monkeypatch):
    """A `gh` that prints each of its arguments on a line; returns what a command makes it print."""
    (tmp_path / "bin").mkdir()
    fake = tmp_path / "bin" / "gh"
    fake.write_text('#!/bin/sh\nfor a in "$@"; do echo "$a"; done\n')
    fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"}

    def run(cwd, command):
        r = subprocess.run(["bash", "-c", command], cwd=cwd, env=env, capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, r.stderr
        return r.stdout.splitlines()
    return run


def test_the_whole_command_runs_with_the_branch_filled_in(clones, gh):
    code, out, err = _judge(clones[0], "git switch -q -c fix/new && gh pr create --title 'a b' --body x")
    assert (code, err) == (0, "")
    assert set(out) == {"hookEventName", "updatedInput"}, "no decision: every permission rule still judges it"
    assert out["updatedInput"]["timeout"] == 5000
    assert gh(clones[0], out["updatedInput"]["command"]) == [
        "pr", "create", "--title", "a b", "--body", "x", "--head", "fix/new"]


def test_other_gh_calls_in_it_are_left_alone(clones, gh):
    _, out, _ = _judge(clones[0], "gh pr create --fill; gh pr list; gh pr create --fill -H mine")
    assert gh(clones[0], out["updatedInput"]["command"]) == [
        "pr", "create", "--fill", "--head", "fix/x", "pr", "list", "pr", "create", "--fill", "-H", "mine"]


@pytest.mark.parametrize("command", [
    "sudo gh pr create --fill", "command gh pr create --fill", "echo x | xargs gh pr create --fill", "exec gh pr create",
    "env GIT_DIR=/x gh pr create --fill", "env -u A gh pr create --fill",
    "timeout 60 gh pr create --fill & wait", "gh pr create --fill & kill $!", "G=$(command -v gh); gh pr create --fill; echo $G",
    "bash -c 'gh pr create --fill'; gh pr create --fill", "gh pr create --fill; timeout 60 bash -c 'gh pr create --fill'"])
def test_a_spelling_it_cannot_fill_in_is_still_refused(clones, command):
    assert _judge(clones[0], command)[0] == 2


def test_a_session_that_asks_before_it_runs_is_still_refused(clones):
    assert _judge(clones[0], "gh pr create --fill", mode="default")[0] == 2


# ── the directory cannot be told from the command: the clone is looked at as it runs ──

@pytest.mark.parametrize("move", ['cd "$WT"', "cd made-by-this-command"])
def test_a_directory_only_known_as_it_runs_gets_the_branch_only_when_the_clone_needs_it(clones, gh, tmp_path, move):
    for clone, extra in zip(clones, (["--head", "fix/x"], [])):
        code, out, err = _judge(tmp_path, f"ln -sfn {clone} made-by-this-command; WT={clone}; {move} && gh pr create --fill")
        assert (code, err) == (0, "")
        assert gh(tmp_path, out["updatedInput"]["command"]) == ["pr", "create", "--fill", *extra]


def test_a_directory_not_known_is_never_a_refusal(tmp_path):
    for command, mode in (('cd "$WT" && gh pr create --fill', "default"), ('cd "$WT" && sudo gh pr create', "bypassPermissions")):
        assert _judge(tmp_path, command, mode) == (0, {}, "")


# ── inside a compound statement, and behind a program that runs another ──

FILLED = {
    "if, the reported case": ('if grep -q "^exit 0" $S/push.log; then gh pr create --title "x" --body-file $S/body.md; '
                              'gh pr merge br --auto 2>&1 | tail -2; fi'),
    "if, over lines": "if true\nthen\n  gh pr create --fill\nfi",
    "elif and else": "if false; then :; elif false; then :; else gh pr create --fill; fi",
    "the condition": "if gh pr create --fill; then echo ok; fi",
    "not": "if ! gh pr create --fill; then echo no; fi",
    "for": "for t in a b; do gh pr create --title $t; done",
    "while": "n=0; while [ $n -lt 2 ]; do gh pr create --fill; n=$((n+1)); done",
    "until": "until gh pr create --fill; do :; done",
    "case": "case x in y) :;; x) gh pr create --fill;; esac",
    "a chain": "true && gh pr create --fill || echo no",
    "braces": "true && { gh pr create --fill; }",
    "a subshell": "(cd . && gh pr create --fill) 2>&1 | tail -3",
    "a function": "f() { gh pr create --fill; }; f",
    "what it prints is kept": "N=$(gh pr create --fill); echo \"$N\"",
    "in quotes": "echo \"made $(gh pr create --fill | tail -1)\"",
    "in backticks": "N=`gh pr create --fill`; echo $N",
    "time": "time gh pr create --fill",
    "timeout": "timeout 60 gh pr create --fill",
    "timeout, options": "timeout -k 5 --signal=TERM 60 gh pr create --fill",
    "timeout, in an if": "if true; then timeout 60 gh pr create --fill; fi",
    "env": "env A=1 gh pr create --fill",
    "nice, nohup": "nice -n 5 nohup timeout 60 gh pr create --fill",
    "the repo first": "gh -R o/r pr create --fill",
    "the repo in the middle": "gh pr --repo o/r create --fill",
    "its other name": "gh pr new --fill",
    "by its path": "PROGRAMS/gh pr create --fill; T=60; timeout $T gh pr create --fill",
    "env shows nothing new": "export a=1 b=2 p=3; env C=$(timeout 9 gh pr create) env | grep -E '^(a|b|p|C|_canopy.*)=' | sort",
    "an assignment": "A=1 B=2 gh pr create --fill",
    "an option that holds an H": "gh pr create --title -- --body Hello",
    "an error names its line": "gh pr create --fill\nno-such-program",
    "asked whether it is there": "command -v gh >/dev/null 2>&1 && gh pr create --fill; type gh &> /dev/null && gh pr create",
    "a comment first": "# open it\ngh pr create --fill",
    "set -eu": "set -euo pipefail; gh pr create --fill; echo after",
    "names of its own": "readonly p=1 a=2 b=3 k=4 n=5; gh pr create --fill; timeout 9 gh pr create --fill; echo $p$a$b$k$n",
    "a number, a list, a name for another": "declare -i p=1; declare -a a=(1 2); declare -n b=p; gh pr create --fill; echo $p ${a[1]} $b",
    "odd separators, its own arguments": "set -- x 'y z'; IFS=/pr; gh pr create --title 'a b'; echo \"$#$2$IFS\"",
    "no globs, all exported": "set -fa; p=1; gh pr create --title '*'; echo *",
    "a trap on errors": "set -E; trap 'echo trapped $? $LINENO' ERR\ngh pr create -t exit3\necho after",
    "a trap on the end": "trap 'echo bye $?' EXIT; set -e; gh pr create -t exit3; echo after",
    "a git of its own": "git() { echo mine; command git \"$@\"; }; gh pr create --fill; git --version",
    "an alias": "shopt -s expand_aliases\nalias git='echo mine' local=false shift=false gh='gh -R o/r'\ngh pr create --fill",
    "a value like an option": "gh pr create --body '-fixes the Header'",
    "a value that reads as a branch": "gh pr create --title '-H x' -b --head -fdt -Hx -F -H",
    "a value made as it runs": "gh pr create --title $(echo -H) --body `echo --head`; T='-H x'; gh pr create -t \"$T\" --label=-H",
    "another job in the background": "(sleep 0 & wait $!); gh pr create --fill",
    "a shell beside it": "bash -c 'echo hi'; gh pr create --fill",
}


def _without_head(said):
    """`said`, and how many `--head fix/x` were at the end of a call in it."""
    return said.replace("[--head][fix/x]", ""), said.count("[--head][fix/x]")


@pytest.fixture
def both(clones, tmp_path):
    """Runs a command in bash as written and as the rail leaves it; gives what each of the two did."""
    folder = tmp_path / "programs"
    folder.mkdir()
    (folder / "gh").write_text('#!/bin/bash\nprintf "gh"; printf "[%s]" "$@"; echo "($A$B)"\n'
                               'case "$*" in *exit3*) echo bad >&2; exit 3;; esac\n')
    (folder / "gh").chmod(0o755)
    (tmp_path / "push.log").write_text("exit 0\n")
    env = {**os.environ, "PATH": f"{folder}:{os.environ['PATH']}", "S": str(tmp_path)}

    def run(command, cwd=None):
        cwd, command = cwd or clones[0], command.replace("PROGRAMS", str(folder))
        code, out, err = _judge(cwd, command)
        assert (code, err) == (0, ""), err
        changed = out["updatedInput"]["command"] if out else command
        did = [subprocess.run(["bash", "-c", c], cwd=cwd, env=env, capture_output=True, text=True, timeout=30,
                              stdin=subprocess.DEVNULL) for c in (command, changed)]
        return [(r.returncode, r.stdout, "" if "time " in command else r.stderr) for r in did]
    return run


@pytest.mark.parametrize("name", FILLED)
def test_it_is_filled_in_wherever_the_shell_runs_gh_itself(both, name):
    written, changed = both(FILLED[name])
    said, heads = _without_head(changed[1])
    calls = len(re.findall(r"\[(?:create|new)\]", written[1]))
    assert calls and heads == calls, changed
    assert (changed[0], said, changed[2]) == written


@pytest.mark.parametrize("command", [
    "if true; then gh pr create --fill; fi", "timeout 60 gh pr create --fill", "N=$(gh pr create --fill); echo $N"])
def test_a_clone_that_has_every_branch_gets_no_head(both, clones, command):
    written, changed = both(f'cd "{clones[1]}" && ' + command)
    assert written == changed
    written, changed = both(f'D="{clones[1]}"; cd "$D" && ' + command)
    assert written == changed


def test_what_gh_finds_by_itself_is_left_to_it(both, clones, tmp_path):
    """The branch was pushed to another remote, all of whose branches this clone fetches: `--head fix/x` would name
    a branch of the first one."""
    _git(tmp_path, "clone", "-q", "--bare", clones[0].as_uri(), "fork.git")
    _git(clones[0], "remote", "add", "fork", str(tmp_path / "fork.git"))
    _git(clones[0], "fetch", "-q", "fork")
    written, changed = both("if true; then gh pr create --fill; fi")
    assert written == changed


def test_what_the_shell_prints_with_set_x_is_short(both):
    _, changed = both("set -x; gh pr create --fill")
    assert changed[1].count("[--head][fix/x]") == 1
    assert "_canopy_headless" not in changed[2] and "git" not in changed[2]


@pytest.mark.parametrize("line", ["+refs/pull/*/head:refs/remotes/pull/*", "+refs/tags/*:refs/tags/*"])
def test_a_line_that_fetches_something_else_is_not_every_branch(clones, gh, line):
    """Pull requests or tags fetched beside the one branch: gh is as blind to the pushed branch as without them."""
    _git(clones[0], "config", "--add", "remote.origin.fetch", line)
    assert guard.pr_create_refusal("gh pr create --fill", str(clones[0]))
    for command in ("gh pr create --fill", f"D={clones[0]}; cd $D; gh pr create --fill"):
        assert gh(clones[0], _judge(clones[0], command)[1]["updatedInput"]["command"])[-2:] == ["--head", "fix/x"]


@pytest.mark.parametrize("line", ["+refs/heads/*:refs/remotes/origin/*", "+refs/*:refs/*"])
def test_a_line_that_fetches_every_branch(both, clones, line):
    _git(clones[0], "config", "--add", "remote.origin.fetch", line)
    written, changed = both(f"D={clones[0]}; cd $D; gh pr create --fill")
    assert written == changed


def test_the_one_remote_under_another_name(both, clones):
    for clone, heads in zip(clones, (1, 0)):
        _git(clone, "remote", "rename", "origin", "upstream")
        for command in ("gh pr create --fill", f"D={clone}; cd $D; gh pr create --fill"):
            assert _without_head(both(command, clone)[1][1])[1] == heads
    assert guard.pr_create_refusal("gh pr create --fill", str(clones[0]))
    _git(clones[0], "remote", "add", "other", "https://example.com/x.git")
    assert not guard.pr_create_refusal("gh pr create --fill", str(clones[0])), "which of two it is cannot be told"


@pytest.mark.parametrize("flag", ["-dHmine", "-fH mine", "-H mine", "--head=mine", "$H", "-t x -Hmine", "--title $(echo a) -H mine", "-b --head -fH mine"])
def test_a_branch_named_in_any_spelling_is_kept(both, flag):
    written, changed = both(f"H='--head mine'; if true; then gh pr create {flag}; fi")
    assert written == changed


def test_every_create_is_filled_in_or_none(clones, tmp_path):
    for command in ('cd "$WT" && gh pr create --fill; sudo gh pr create --fill', 'cd "$WT" && command gh pr create --fill'):
        assert _judge(tmp_path, command) == (0, {}, "")


def test_a_folder_pushed_and_popped(clones):
    narrow, full = clones
    assert "updatedInput" in _judge(full, f"pushd {narrow}; gh pr create --fill")[1]
    assert "updatedInput" in _judge(full, f"cd {narrow}; pushd {full}; popd; gh pr create --fill")[1]


def _made(rng, depth=0):
    """A random harmless command with `gh pr create` in it here and there."""
    def more():
        return _made(rng, depth + 1)
    simple = ["echo a", "true", "false", "gh pr list", "echo 'gh pr create'", "x=$((x+1))", "cat <<'E'\ngh pr create\nE\n:",
              "cat <<E\n$(gh pr create -t h)\nE\n:", "printf '%s\\n' \"$x\"", "gh pr create --head mine", "gh pr create -t 'a b' # gh pr new"
              "\n:", "gh pr create --fill", "gh pr new -b \"x; gh pr create\"", "gh pr create -t exit3", "timeout 9 gh pr create -t \"$x\"",
              "env A=2 timeout -k 1 9 gh pr create", "nice gh pr -R o/r create", "A=3 gh pr create", "gh pr create 2>/dev/null",
              "gh pr create </dev/null >&2", "gh \\\n pr create --fill", "\"gh\" pr 'create'"]
    if depth > 3 or rng.random() < .35:
        return rng.choice(simple)
    return rng.choice([
        lambda: f"{more()}; {more()}", lambda: f"{more()}\n{more()}", lambda: f"if {more()}\nthen {more()}\nelse {more()}\nfi",
        lambda: f"for i in 1 2; do {more()}\ndone", lambda: f"{{ {more()}\n}} && {{ {more()}\n}}", lambda: f"{{ {more()}\n}} || ( {more()}\n)",
        lambda: f"x=$( {more()}\n)", lambda: f"echo \"$( {more()}\n)\"", lambda: f"{{ {more()}\n}} | cat", lambda: f"case a in a) {more()}\n;; esac",
        lambda: f"f() {{ {more()}\n}}; f", lambda: f"! {{ {more()}\n}}", lambda: f"( set -e; {more()}\n)", lambda: f"while {more()}\ndo break; done",
    ])()


def test_bash_runs_random_commands_the_same_apart_from_the_head(both):
    rng, filled = random.Random(7), 0
    for _ in range(150):
        # What the shell was set to before, or may not assign, has to hold as written too.
        set_to = rng.choice(["", "set -eu; ", "set -Eu; trap 'echo T$?' ERR; ", "readonly p=1 a=2 b=3; ", "IFS=/x; ", "set -fa; "])
        command = f"{set_to}x=1; {_made(rng)}"
        written, changed = both(command)
        said, heads = _without_head(changed[1])
        err, more = _without_head(changed[2])
        assert (changed[0], said, err) == written, command
        filled += heads + more
    assert filled > 50
