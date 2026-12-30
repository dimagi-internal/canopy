"""`tests/docs_tests.txt` is what scripts/test-docs.sh runs. A test that reads a shipped page and is not on
it fails, however it spells the path, so a docs change that breaks CI breaks the quick check first."""
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests import docs_reads

ROOT = Path(__file__).resolve().parents[1]

READERS = {
    "joined": "def test_it():\n    assert (ROOT / 'docs' / 'a.md').read_text()\n",
    "globbed": "def test_it():\n    assert [p.read_bytes() for p in ROOT.rglob('SKILL.m?')]\n",
    "relative": "def test_it(monkeypatch):\n    monkeypatch.chdir(ROOT / 'docs')\n    assert open('../README.md').read()\n",
    "at_import": "TEXT = (ROOT / 'docs/a.md').read_text()\ndef test_it():\n    assert TEXT\n",
    "in_a_fixture": "@pytest.fixture(scope='module')\ndef text():\n    return (ROOT / 'docs/a.md').read_text()\ndef test_it(text):\n    assert text\n",
    "by_a_command": "def test_it():\n    subprocess.run(['cat', 'docs/a.md'], cwd=ROOT, check=True)\n",
    "shares_a_read_at_import": "from tests.helper import TEXT\ndef test_it():\n    assert TEXT\n",
    "shares_it_too": "def test_it():\n    from tests import helper\n    assert helper.TEXT\n",
    "shares_it_through_another": "from .second_helper import TEXT\ndef test_it():\n    assert TEXT\n",
    "shares_a_fixture": "def test_it(session_text):\n    assert session_text\n",
    "shares_the_fixture_too": "def test_it(built_on_it):\n    assert built_on_it\n",
    "in_os_system": "def test_it():\n    import os\n    assert os.system(f'grep -q a {ROOT}/docs/a.md') == 0\n",
    "in_a_shell": "def test_it():\n    subprocess.run(\"grep -q a 'docs/a.md'\", cwd=ROOT, check=True, shell=True)\n",
}
OTHERS = {
    "own_file": "def test_it(tmp_path):\n    (tmp_path / 'a.md').write_text('a')\n    assert (tmp_path / 'a.md').read_text()\n",
    "git_elsewhere": "def test_it(tmp_path):\n    subprocess.run(['git', '-C', str(tmp_path), 'log', '--', 'README.md'])\n",
    "helper_that_reads_nothing": "from tests.plain_helper import ONE\ndef test_it():\n    assert ONE\n",
    "source": "def test_it():\n    assert (ROOT / 'docs/a.py').read_text()\n",
}
#: Read once in a process, used by several test files: every one of them is a reader.
SHARED = {
    "conftest.py": """from tests import docs_reads
def pytest_configure(config):
    config.pluginmanager.register(docs_reads)
@pytest.fixture(scope='session')
def session_text():
    return (ROOT / 'docs/a.md').read_text()
@pytest.fixture
def built_on_it(session_text):
    return session_text
""",
    "helper.py": "TEXT = (ROOT / 'docs/a.md').read_text()\n",
    "second_helper.py": "from tests.helper import TEXT\n",
    "plain_helper.py": "ONE = 1\n",
    "sub/__init__.py": "",
    "sub/conftest.py": "TEXT = (ROOT.parent / 'docs/a.md').read_text()\n",
    "sub/test_under_a_conftest_that_reads.py": "def test_it():\n    pass\n",
}
UNDER_CONFTEST = "sub/test_under_a_conftest_that_reads"
HEAD = "import subprocess\nfrom pathlib import Path\nimport pytest\nROOT = Path(__file__).resolve().parents[1]\n"


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    """A small repo with the real recorder; returns pytest's output for a given list."""
    repo = tmp_path_factory.mktemp("repo")
    for page in ("README.md", "docs/a.md", "docs/a.py", "plugins/p/skills/s/SKILL.md"):
        (repo / page).parent.mkdir(parents=True, exist_ok=True)
        (repo / page).write_text("a = 1\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "__init__.py").touch()
    shutil.copy(docs_reads.__file__, repo / "tests")
    for name, body in SHARED.items():
        (repo / "tests" / name).parent.mkdir(exist_ok=True)
        (repo / "tests" / name).write_text(HEAD + body)
    for name, body in (READERS | OTHERS).items():
        (repo / "tests" / f"test_{name}.py").write_text(HEAD + body)

    def go(listed):
        (repo / "tests" / "docs_tests.txt").write_text(listed)
        return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:xdist", "-rE"],
                              cwd=repo, capture_output=True, text=True, timeout=60).stdout
    return go


def test_a_reader_that_is_not_listed_fails_however_it_spells_the_path(run):
    out = run("# nothing listed\n")
    failed = {line.split("::")[0].removeprefix("ERROR tests/").removeprefix("test_").removesuffix(".py")
              for line in out.splitlines() if line.startswith("ERROR ")}
    assert failed == {*READERS, UNDER_CONFTEST}, out
    assert "tests/docs_tests.txt" in out and "docs/a.md" in out


def test_a_listed_reader_passes(run):
    out = run("".join(f"tests/test_{n}.py  # why\n" for n in READERS) + f"tests/{UNDER_CONFTEST}.py\n")
    assert f"{len(READERS | OTHERS) + 1} passed" in out and "error" not in out, out


def test_the_script_runs_the_list_and_every_file_on_it_exists():
    script = (ROOT / "scripts" / "test-docs.sh").read_text(encoding="utf-8")
    command = re.search(r"^TESTS=\(\$\((.+)\)\)$", script, re.M)[1]
    run = subprocess.run(["bash", "-c", command], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
    assert run and set(run) == docs_reads.listed()
    assert not [f for f in run if not (ROOT / f).is_file()]
