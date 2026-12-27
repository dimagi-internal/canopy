"""`canopy test-audit mutate`: the bugs it plants, and what it says about a suite that misses them."""
import json
import signal
import subprocess
import sys
import time

import pytest
from click.testing import CliRunner

from orchestrator.cli import main
from orchestrator.test_audit import mutate

CODE = '''\
def allowed(age: int, member, limit=18):
    if member is None:
        return False
    return age >= limit and not member["banned"]
'''


def changes(source, **kw):
    return {(m.line, m.change) for m in mutate.mutants(source, **kw)}


def test_each_kind_of_bug_is_planted_where_it_belongs():
    assert changes(CODE) == {
        (2, "is -> is not"), (2, "member is None -> False"), (3, "False -> True"),
        (4, ">= -> >"), (4, "and -> or"), (4, "not -> "),
        (4, 'age >= limit and not member["banned"] -> None'),
    }


def test_only_the_lines_asked_for():
    assert {line for line, _ in changes(CODE, lines={3})} == {3}


@pytest.mark.parametrize("source, planted", [
    ("x = a not in b\n", {(1, "not in -> in")}),
    ("x = é < b\n", {(1, "< -> <=")}),              # offsets are bytes, not characters
    ("x = (a) == (b)\n", {(1, "== -> !=")}),
    ("x = a < b <= c\n", {(1, "< -> <="), (1, "<= -> <")}),
    ("assert a == b\n", set()),
    ("def f(x: 'a < b') -> int: ...\n", set()),
    ("def f():\n    return None\n", set()),
])
def test_edges(source, planted):
    assert changes(source) == planted


def repo_with(tmp_path, test):
    (tmp_path / "rules.py").write_text("def adult(age):\n    return age >= 18\n", encoding="utf-8")
    (tmp_path / "test_rules.py").write_text(f"from rules import adult\n\ndef test_it():\n    {test}\n", encoding="utf-8")
    return tmp_path


def run(repo, *options):
    return CliRunner().invoke(main, ["test-audit", "mutate", "--repo", str(repo), "--file", "rules.py", "--json", *options,
                                     "--", sys.executable, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider"])


def result_of(outcome):
    return json.loads(outcome.stdout)


def test_a_weak_test_lets_a_bug_through_and_the_file_is_put_back(tmp_path):
    repo = repo_with(tmp_path, "assert adult(40)")
    found = result_of(run(repo))
    assert found["caught"] == 1
    assert found["survived"] == [{"file": "rules.py", "line": 2, "kind": "boundary", "change": ">= -> >"}]
    assert (repo / "rules.py").read_text(encoding="utf-8") == "def adult(age):\n    return age >= 18\n"


def test_a_test_at_the_boundary_notices_every_one(tmp_path):
    assert result_of(run(repo_with(tmp_path, "assert adult(18) is True"))) == {"planted": 2, "caught": 2, "survived": []}


def test_tests_that_already_fail_prove_nothing(tmp_path):
    outcome = run(repo_with(tmp_path, "assert False"))
    assert outcome.exit_code == 1 and "fail before any bug" in outcome.output


def test_what_a_narrow_run_misses_is_tried_on_the_wider_one(tmp_path):
    repo = repo_with(tmp_path, "assert adult(30)")
    (repo / "wide.py").write_text("from rules import adult\n\ndef test_limit():\n    assert adult(18) and not adult(17)\n",
                                  encoding="utf-8")
    wide = f"'{sys.executable}' -m pytest -x -q -p no:cacheprovider "
    assert result_of(run(repo))["survived"]
    assert result_of(run(repo, "--wider", wide + "wide.py"))["survived"] == []
    assert (repo / "rules.py").read_text(encoding="utf-8") == "def adult(age):\n    return age >= 18\n"

    refused = run(repo, "--wider", wide + "missing.py")
    assert refused.exit_code == 1 and "the wider tests fail before any bug is planted" in refused.output


def test_by_default_only_what_the_branch_wrote(tmp_path):
    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args], cwd=tmp_path, check=True,
                       capture_output=True)

    git("init", "-q", "-b", "main")
    (tmp_path / "a.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
    git("add", "."), git("commit", "-qm", "one"), git("checkout", "-qb", "change")
    (tmp_path / "a.py").write_text("x = 1\ny = 2 < 3\nz = 4\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "helper.py").write_text("q = 1 < 2\n", encoding="utf-8")
    git("add", "."), git("commit", "-qm", "two")
    assert mutate.changed_lines(tmp_path, "main") == {"a.py": {2, 3}}


def test_the_tests_that_name_a_module(tmp_path):
    for name, text in {"tests/test_a.py": "from shop.orders import total\n", "tests/test_b.py": "from shop import (\n  x,\n  orders)\n",
                       "tests/test_c.py": "from shop import orders_old\n", "shop/orders.py": "from shop import orders\n"}.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    assert mutate.tests_of(tmp_path, "shop/orders.py") == ["tests/test_a.py", "tests/test_b.py"]
    with pytest.raises(RuntimeError, match="no test file names shop/other.py"):
        mutate.run(tmp_path, [("shop/other.py", None)], ["{tests}"])


HANGS_ON_A_BUG = "import pathlib, time\nif pathlib.Path('code.py').read_text() != pathlib.Path('good.txt').read_text(): time.sleep(60)\n"


def stop_while_a_bug_is_planted(tmp_path, how):
    """Run the command for real, stop it with `how` once a bug is in the file; the file's path."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    code = tmp_path / "code.py"
    code.write_text(CODE)
    (tmp_path / "good.txt").write_text(CODE)
    (tmp_path / "check.py").write_text(HANGS_ON_A_BUG)
    running = subprocess.Popen([sys.executable, "-c", "from orchestrator.cli import main; main()", "test-audit", "mutate",
                                "--repo", str(tmp_path), "--file", "code.py", "--", sys.executable, "check.py"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 15
    while code.read_text() in (CODE, "") and time.monotonic() < deadline:
        time.sleep(0.02)
    assert code.read_text() != CODE, "no bug was planted"
    running.send_signal(how)
    running.wait(timeout=20)
    return code


@pytest.mark.skipif(sys.platform == "win32", reason="no SIGTERM to catch")
def test_a_time_limit_leaves_no_bug_behind(tmp_path):
    assert stop_while_a_bug_is_planted(tmp_path, signal.SIGTERM).read_text() == CODE


@pytest.mark.skipif(sys.platform == "win32", reason="no SIGKILL")
def test_after_a_kill_the_next_run_puts_the_file_back(tmp_path):
    code = stop_while_a_bug_is_planted(tmp_path, signal.SIGKILL)
    assert mutate.put_back(tmp_path) == str(code.resolve())
    assert code.read_text() == CODE
    assert mutate.put_back(tmp_path) == ""


def test_a_file_edited_since_the_kill_is_left_alone(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    code = tmp_path / "code.py"
    code.write_text("mine\n")
    mutate._note(tmp_path).write_text(json.dumps({"path": str(code), "original": "old\n", "planted": "bug\n"}))
    assert mutate.put_back(tmp_path) == ""
    assert code.read_text() == "mine\n"
