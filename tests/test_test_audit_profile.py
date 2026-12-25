"""`canopy test-audit profile`: adds up set-up that no per-test list shows."""
import sys
from pathlib import Path

from click.testing import CliRunner

from orchestrator.cli import main
from orchestrator.test_audit import profile

SUITE = '''
import time, pytest

@pytest.fixture
def world():
    time.sleep(0.02)

@pytest.fixture(scope="module")
def shared():
    time.sleep(0.02)

@pytest.mark.parametrize("n", [1, 2, 3])
def test_many(world, shared, n):
    pass

def test_one(world):
    time.sleep(0.03)
'''


def _record(tmp_path: Path) -> tuple[list, list, int]:
    (tmp_path / "test_x.py").write_text(SUITE)
    out = tmp_path / "out"
    code = profile.run(tmp_path, out, [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"])
    assert code == 0
    return profile.load(out)


def test_a_run_records_each_phase_and_each_time_a_fixture_was_built(tmp_path):
    phases, fixtures, workers = _record(tmp_path)
    result = profile.analyse(phases, fixtures)
    assert (workers, result["tests"], result["functions"]) == (1, 4, 2)
    assert result["phases"]["setup"]["seconds"] >= 0.1  # four worlds and one shared
    assert [f[1] for f in fixtures].count("world") == 4
    assert [f[1] for f in fixtures].count("shared") == 1


def _rows(builds: int, files: int, sql: int, name: str = "world", defined: str = "tests/conftest.py"):
    return [[f"t{i % files}.py", name, "function", defined, 1.0, sql] for i in range(builds)]


def test_set_up_repeated_per_test_is_ranked_by_what_sharing_it_per_file_saves():
    phases = [[f"t.py::test_{i}", "setup", 1.0, 5, 0, 0.0] for i in range(10)]
    result = profile.analyse(phases, _rows(10, 2, 5) + _rows(3, 3, 5, name="spread"))
    assert [(r["fixture"], r["avoidable_seconds"]) for r in result["repeated_setup"]] == [
        ("world", 8.0), ("spread", 0.0)]
    assert result["avoidable_share"] == 0.8


def test_a_fake_and_the_database_itself_are_not_offered_for_sharing():
    phases = [["t.py::test_a", "setup", 1.0, 0, 0, 0.0]]
    result = profile.analyse(phases, _rows(9, 1, 0, name="fake_mail") + _rows(9, 1, 3, name="db", defined=""))
    assert result["repeated_setup"] == []


def test_vitest_phases_are_read_from_its_summary_line():
    log = "\x1b[2m   Duration \x1b[22m 9.10s\x1b[2m (transform 1.20s, setup 0ms, collect 1.5m, tests 800ms)\x1b[22m"
    assert profile.vitest_phases(log) == {"transform": 1.2, "setup": 0.0, "collect": 90.0, "tests": 0.8}
    assert profile.vitest_phases("nothing here") is None


def test_a_failing_suite_is_reported_and_keeps_its_exit_code(tmp_path):
    (tmp_path / "test_x.py").write_text("def test_a():\n    assert 0\n")
    done = CliRunner().invoke(main, ["test-audit", "profile", "--repo", str(tmp_path), "--",
                                     sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"])
    assert done.exit_code == 1
    assert "1 tests from 1 test functions" in done.output


def test_a_command_that_runs_no_tests_is_an_error_not_an_empty_report(tmp_path):
    done = CliRunner().invoke(main, ["test-audit", "profile", "--repo", str(tmp_path), "--",
                                     sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"])
    assert done.exit_code == 1
    assert "no tests were recorded" in done.output


def test_it_still_records_where_a_conftest_clears_the_environment_and_xdist_runs_the_tests(tmp_path):
    (tmp_path / "conftest.py").write_text("import os\nos.environ.pop('CANOPY_PROFILE_OUT', None)\n")
    (tmp_path / "test_x.py").write_text("def test_a():\n    pass\ndef test_b():\n    pass\n")
    profile.run(tmp_path, tmp_path / "out", [sys.executable, "-m", "pytest", "-q", "-n", "2", "-p", "no:cacheprovider"])
    phases, _, _ = profile.load(tmp_path / "out")
    assert {p[0] for p in phases} == {"test_x.py::test_a", "test_x.py::test_b"}


def test_a_costly_fixture_that_makes_no_rows_is_named():
    phases = [["t.py::test_a", "setup", 20.0, 0, 0, 0.0]]
    result = profile.analyse(phases, _rows(9, 3, 0, name="tmp_path", defined=""))
    assert [(r["fixture"], r["builds"]) for r in result["other_fixtures"]] == [("tmp_path", 9)]
