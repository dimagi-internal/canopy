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
    "in_a_shell": "def test_it():\n    subprocess.run(\"grep -q a 'docs/a.md'\", cwd=ROOT, check=True, shell=True)\n",
}
OTHERS = {
    "own_file": "def test_it(tmp_path):\n    (tmp_path / 'a.md').write_text('a')\n    assert (tmp_path / 'a.md').read_text()\n",
    "git_elsewhere": "def test_it(tmp_path):\n    subprocess.run(['git', '-C', str(tmp_path), 'log', '--', 'README.md'])\n",
    "source": "def test_it():\n    assert (ROOT / 'docs/a.py').read_text()\n",
}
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
    (repo / "tests" / "conftest.py").write_text("from tests.docs_reads import *\n")
    for name, body in (READERS | OTHERS).items():
        (repo / "tests" / f"test_{name}.py").write_text(HEAD + body)

    def go(listed):
        (repo / "tests" / "docs_tests.txt").write_text(listed)
        return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:xdist", "-rE"],
                              cwd=repo, capture_output=True, text=True, timeout=60).stdout
    return go


def test_a_reader_that_is_not_listed_fails_however_it_spells_the_path(run):
    out = run("# nothing listed\n")
    failed = {line.split("::")[0].removeprefix("ERROR tests/test_").removesuffix(".py")
              for line in out.splitlines() if line.startswith("ERROR ")}
    assert failed == set(READERS), out
    assert "tests/docs_tests.txt" in out and "docs/a.md" in out


def test_a_listed_reader_passes(run):
    out = run("".join(f"tests/test_{n}.py  # why\n" for n in READERS))
    assert f"{len(READERS | OTHERS)} passed" in out and "error" not in out, out


def test_the_script_runs_the_list_and_every_file_on_it_exists():
    script = (ROOT / "scripts" / "test-docs.sh").read_text(encoding="utf-8")
    command = re.search(r"^TESTS=\(\$\((.+)\)\)$", script, re.M)[1]
    run = subprocess.run(["bash", "-c", command], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
    assert run and set(run) == docs_reads.listed()
    assert not [f for f in run if not (ROOT / f).is_file()]
