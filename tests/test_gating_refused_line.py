"""A refused call says which of its commands were refused, and never that the others are safe to send without them
(agent-core/gating_guard.py `_judged`)."""
import importlib.util
import json
import signal
import threading
import time
from pathlib import Path

import pytest

from tests._speed import limit

GUARD = Path(__file__).parent.parent / "plugins" / "canopy" / "agent-core" / "gating_guard.py"
_spec = importlib.util.spec_from_file_location("gating_guard_refused_line", GUARD)
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)

RAILS = [
    {"tool": "Bash", "pattern": r"(?:^|[\n;&|(])\s*git\b[^\n]*\bworktree\s+remove\b[^\n;&|]*\s--force\b", "message": "BLOCKED: removal."},
    {"tool": "Bash", "pattern": r"tool-x\s+send\b", "message": "BLOCKED: send."},
    {"tool": "Bash", "pattern": r"cat ~/\.secret", "message": "BLOCKED: secret."},
    {"tool": "Bash", "pattern": r"tool-y push[\s\S]*tool-y merge", "message": "BLOCKED: push then merge."},
    {"tool": "Bash", "pattern": r"\A(?![\s\S]*tool-w wait[\s\S]*tool-w land)[\s\S]*tool-w land|tool-w land[\s\S]*tool-w land 9", "message": "BLOCKED: wait first."},
]
RM = "git worktree remove --force ../old"
READ = "cat ~/.secret/x"


@pytest.fixture(autouse=True)
def time_enough(monkeypatch):
    """A busy machine names a line too; the tests of the deadline set their own."""
    monkeypatch.setattr(guard, "_NAMED_SECONDS", 20)


@pytest.fixture
def agent(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "gating.json").write_text(json.dumps({"slug": "zed", "deny": RAILS}))
    monkeypatch.setenv("CANOPY_AGENT_SLUG", "zed")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))

    def judge(command, tool="Bash"):
        return guard.run_session({"tool_name": tool, "tool_input": {"command": command}, "cwd": str(tmp_path)})
    return judge


@pytest.mark.parametrize("command, named", [
    (f"git add -A && git commit -qm x\n{RM}\nmake test", [RM]),
    (f"cd x; {READ} | head -3; make b", [f"{READ} | head -3"]),
    (f"(cd x && make a)\n{READ}\nmake b", [READ]),
    (f"for x in a b; do {READ}; done; make", [READ]),
    (f"{RM}\nmake\n{RM}2\nls", [RM, RM + "2"]),
    (f"case x in\n  a) make;;\n  b|c) {READ};;\nesac", [READ]),
    (f"case x in a) {READ};; esac", [READ]),
    (f"(make; {READ})", [READ]),
    (f"f() {{ {READ}; }}\nf", [READ]),
    (f"# how it goes\n{READ}  # to see it\nmake", [READ + " # to see it"]),
    (f"if {READ}; then make; fi", [READ]),
    (f"env | cut -d= -f1; {READ}; make", [READ]),                # `env` alone is refused, this is not
    (f"set -e\n{RM}\nrm -rf data", [RM]),
    (f"cat > a.sh <<'E'\none; two\nE\n{READ}", [READ]),
    (f"tee x <<'E'\n{READ}\nE\nmake", ["tee x <<'E'"]),       # refused for the text it is given
])
def test_the_refused_commands_are_named_and_nothing_else_is_offered(agent, command, named):
    code, _, err = agent(command)
    assert code == 2 and "None of the commands in this call ran." in err
    assert "Refused here: " + ", ".join(f"`{n}`" for n in named) + ". " in err
    assert "make" not in err and "data" not in err and "does not need it" not in err and "as it is" not in err
    assert "check whether they need " in err


@pytest.mark.parametrize("command", [
    RM,                                                   # the whole call
    "tool-y push\ntool-y merge 3",                        # each may go alone, only together not
    f"# it's `odd\n{READ}\nmake",                         # what follows such a comment is read wrong
    f"# a; {READ}\n{READ}\nmake",
    f"cat <<'E' | bash\n{READ}\nE\nmake",                 # a shell runs what it is given
])
def test_nothing_is_named_where_no_command_is_refused_by_itself(agent, command):
    code, _, err = agent(command)
    assert code == 2 and "Refused here" not in err


def test_a_command_is_judged_in_the_folder_and_with_the_variables_before_it(agent, tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "x.sh").write_text(READ + "\n")
    assert "Refused here: `bash x.sh`." in agent("make\ncd sub\nbash x.sh\nmake 2")[2]


def test_a_command_that_was_put_right_before_is_not_named(agent):
    """`tool-w land` alone is refused; after its wait it is not. The call is refused for the second one."""
    err = agent("make\ntool-w wait && tool-w land 3\ntool-w land 9\nmake")[2]
    assert "Refused here: `tool-w land 9`." in err


def test_only_what_the_refusal_is_about_is_named_and_a_second_reason_is_told(agent):
    err = agent(f"make\ntool-x send a\n{RM}\nls")[2]
    assert err.startswith("BLOCKED: removal.") and f"Refused here: `{RM}`." in err
    assert err.endswith("Without it the call would still be refused: BLOCKED: send.\n")
    assert "still be refused" not in agent(f"make\n{RM}\nls")[2]
    # A refused text goes with its command.
    assert "still be refused" not in agent(f"make\ntee x <<'E'\n{READ}\nE\nls")[2]


def test_what_is_named_stays_short(agent):
    err = agent(f"cat ~/.secret/{'y/' * 500}\nmake")[2]
    assert "..." in err and len(err) < 300
    assert "and 2 more." in agent("\n".join(f"cat ~/.secret/{k}" for k in range(5)))[2]


GH = "ghp" + "_" + "a1B2" * 9


@pytest.mark.parametrize("secret, text", [
    (GH, "{} x"), ("hunter2", "PGPASSWORD={} x"), ("hunter2", "--password {}"), ("hunter2", "--api-key='{}'"),
    ("abc", "-H 'Authorization: Bearer {}'"), ("abc", '-H "Cookie: sessionid={}; csrf={}"'), ("abc", '-H "X-Api-Key: {}"'),
    ("hunter2", "-u me:{} h"), ("hunter2", "https://me:{}@h/x"), ("hunter 2", "-d '{{\"password\": \"{}\"}}'"),
    ("Zk3" * 12, "-d {}"), ("ab1" * 6, "{}"), ("hunter2", "; sshpass -p {} ssh h"), (GH, "y" * 45 + " {}"),
])
def test_what_looks_like_a_secret_is_not_repeated(agent, secret, text):
    err = agent(f"make\n{READ} {text.format(*[secret] * 2)}\nmake")[2]
    assert "Refused here: `cat ~/.secret/x" in err
    assert not any(secret[:n] in err for n in (len(secret), 10))


def test_this_session_s_own_logins_are_not_repeated(agent, monkeypatch):
    monkeypatch.setenv("SOME_TOKEN", "only-words-and-a-9")
    monkeypatch.setenv("OTHER_TOKEN", "a-b-c-d-e-f-g-h-i-j-k-9")
    err = agent(f"make\n{READ} a-b-c-d-e-f-g-h-i-j-k-9\nmake")[2]
    assert f"`{READ} [hidden]`" in err


def test_words_that_are_no_secret_stay(agent):
    line = f"{READ} --author me -n 20 tests/test_gating_refused_line.py key-findings a@b.org:/srv/data"
    assert guard._shown(line[:80]) == line[:80]


# ── it never costs the refusal ──

def refused_as_before(answer):
    assert answer[0] == 2 and answer[2] == "BLOCKED: removal.\nNone of the commands in this call ran.\n"


def test_a_long_call_is_not_looked_at(agent):
    refused_as_before(agent(f"{RM}\necho {'y' * guard._NAMED_CALL}"))


def slow(monkeypatch, wait):
    """The rails judge the call at once, and each look after it takes `wait`."""
    judged, looks = guard._evaluate, []

    def evaluate(*args):
        if looks:
            wait()
        looks.append(1)
        return judged(*args)
    monkeypatch.setattr(guard, "_evaluate", evaluate)
    return looks


def swallows():
    try:
        time.sleep(30)
    except BaseException:  # noqa: BLE001, S110
        pass
    time.sleep(30)


@pytest.mark.parametrize("wait", [
    lambda: time.sleep(30),
    lambda: guard.re.search(r"(a|aa)+$", "a" * 60 + "b"),
    lambda: guard.subprocess_run(["sleep", "30"]),
    swallows,
    lambda: 1 / 0,
], ids=["sleep", "pattern", "program", "swallowed", "crash"])
def test_whatever_runs_is_interrupted_and_the_refusal_stands(agent, monkeypatch, wait):
    import subprocess
    monkeypatch.setattr(guard, "subprocess_run", subprocess.run, raising=False)
    monkeypatch.setattr(guard, "_NAMED_SECONDS", 0.3)
    slow(monkeypatch, wait)
    before, began = signal.getsignal(signal.SIGALRM), time.monotonic()
    refused_as_before(agent(f"make\n{RM}\nmake"))
    assert time.monotonic() - began < limit(3)
    assert signal.getsignal(signal.SIGALRM) == before and signal.getitimer(signal.ITIMER_REAL)[0] == 0


def test_a_call_that_was_slow_to_judge_is_not_judged_again(agent, monkeypatch):
    looks = slow(monkeypatch, lambda: None)
    monkeypatch.setattr(guard, "_NAMED_SECONDS", 0)
    refused_as_before(agent(f"make\n{RM}\nmake"))
    assert len(looks) == 1


def test_a_limit_of_the_caller_s_goes_on(agent, monkeypatch):
    rang = []
    monkeypatch.setattr(guard, "_NAMED_SECONDS", 1.5)
    before = signal.signal(signal.SIGALRM, lambda *_: rang.append(1))
    try:
        signal.setitimer(signal.ITIMER_REAL, 0.4)
        slow(monkeypatch, lambda: time.sleep(5))
        refused_as_before(agent(f"make\n{RM}\nmake"))
        time.sleep(0.1)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)
    assert rang == [1]


def test_nothing_is_named_where_it_could_not_be_interrupted(agent, monkeypatch):
    said = []
    thread = threading.Thread(target=lambda: said.append(agent(f"make\n{RM}\nmake")))
    thread.start()
    thread.join()
    refused_as_before(said[0])
    monkeypatch.delattr(signal, "setitimer")
    refused_as_before(agent(f"make\n{RM}\nmake"))


def test_github_is_not_asked_again(agent, monkeypatch):
    """A merge refused for what GitHub said is named from the same answers; one nobody asked about is left alone."""
    asked = []

    def run(args, **_):
        asked.append(args)
        said = {"number": 5, "url": "https://github.com/o/r/pull/5", "state": "OPEN", "headRefOid": "a"} if args[1] == "pr" \
            else {"workflow_runs": [{"workflow_id": 1, "event": "push", "status": "in_progress", "name": "tests"}]}
        return type("Ran", (), {"returncode": 0, "stdout": json.dumps(said)})
    import subprocess
    real = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda args, **k: run(args) if args[0] == "gh" else real(args, **k))
    err = agent("make\ngh pr merge 5 --repo o/r\ngh pr merge 6 --repo o/r")[2]
    assert "#5's tests are not green" in err and "Refused here: `gh pr merge 5 --repo o/r`." in err and len(asked) == 2
    del asked[:]
    err = agent(f"make\ngh pr merge 5 --repo o/r\n{RM}")[2]
    assert f"Refused here: `{RM}`." in err and "still be refused" not in err and not asked


def test_a_person_s_session_says_it_too(monkeypatch, tmp_path):
    for name in ("CANOPY_AGENT_SLUG", "CANOPY_AGENT", "CLAUDE_PROJECT_DIR"):
        monkeypatch.delenv(name, raising=False)
    code, _, err = guard.run_session({"tool_name": "Bash", "tool_input": {"command": "ps auxww\nmake test"}, "cwd": str(tmp_path)})
    assert code == 2 and "Refused here: `ps auxww`." in err


def test_other_tools_are_left_alone(agent):
    code, _, err = agent(f"{RM}\nmake", "PowerShell")
    assert code == 2 and "Refused here" not in err
