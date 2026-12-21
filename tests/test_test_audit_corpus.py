"""Tests for orchestrator.test_audit.corpus and audit.collect_corpus."""
import shutil
from pathlib import Path

import yaml

from orchestrator.test_audit import build_corpus, write_corpus, collect_corpus

FIXTURE = Path(__file__).parent / "fixtures" / "synthetic_suite"


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    shutil.copytree(FIXTURE, repo / "tests")
    return repo


def test_build_corpus_includes_every_test(tmp_path):
    repo = _make_repo(tmp_path)
    corpus = build_corpus(repo, run_tests=False)
    names = sorted(t["name"] for t in corpus["tests"])
    assert names == sorted([
        "test_add_returns_sum", "test_add_with_negatives",
        "test_always_passes", "test_no_assertion", "test_env_fragile",
        "test_subtraction_works", "test_add_with_mock_of_cut",
    ])
    assert corpus["test_count"] == len(corpus["tests"])
    assert corpus["ran_tests"] is False
    assert "ran_pytest" not in corpus  # the legacy field is not emitted


def test_build_corpus_attaches_source_and_static(tmp_path):
    repo = _make_repo(tmp_path)
    corpus = build_corpus(repo, run_tests=False)
    by_name = {t["name"]: t for t in corpus["tests"]}

    tautology = by_name["test_always_passes"]
    assert "assert True" in tautology["source"]
    assert tautology["static"]["assertion_count"] == 1
    assert tautology["static"]["has_real_assertion"] is False

    real = by_name["test_add_returns_sum"]
    assert real["static"]["has_real_assertion"] is True
    assert "add" in real["static"]["source_funcs_referenced"]


def test_build_corpus_runtime_is_none_when_not_run(tmp_path):
    repo = _make_repo(tmp_path)
    corpus = build_corpus(repo, run_tests=False)
    assert all(t["runtime"] is None for t in corpus["tests"])


def test_write_corpus_emits_valid_yaml(tmp_path):
    repo = _make_repo(tmp_path)
    out = tmp_path / "out"
    path, corpus = write_corpus(repo, out, run_tests=False)
    assert path.exists() and path.name == "corpus.yaml"
    reloaded = yaml.safe_load(path.read_text())
    assert reloaded["test_count"] == corpus["test_count"]
    assert {t["name"] for t in reloaded["tests"]} == {t["name"] for t in corpus["tests"]}


def test_collect_corpus_creates_stamped_dir(tmp_path):
    repo = _make_repo(tmp_path)
    result = collect_corpus(repo, run_tests=False)
    assert result.stamp_dir.exists()
    assert result.stamp_dir.parent.name == "test-audits"
    assert result.stamp_dir.parent.parent.name == ".canopy"
    assert result.corpus_path.exists()
    assert result.test_count == 7
    assert result.ran_tests is False


def test_corpus_includes_architecture_key(tmp_path):
    repo = _make_repo(tmp_path)
    corpus = build_corpus(repo, run_tests=False)
    assert "architecture" in corpus
    arch = corpus["architecture"]
    assert "modules" in arch
    assert "untested_modules" in arch
    assert "mock_density" in arch
    assert "overmocked_files" in arch
    assert "slow_tests" in arch
    # Synthetic suite has no src/ directory, so module inventory is empty.
    assert arch["modules"] == []


def _shard(path: Path, cases: str) -> Path:
    path.write_text(f'<?xml version="1.0"?><testsuites><testsuite name="pytest">{cases}</testsuite></testsuites>')
    return path


def test_runtime_comes_from_ci_junit_without_running_the_suite(tmp_path):
    """A suite too big to run where the audit runs (canopy-web: 19k tests, three CI
    shards) still gets runtime: from the shards' junit files, merged."""
    repo = _make_repo(tmp_path)
    one = _shard(tmp_path / "s1.xml",
                 '<testcase classname="tests.test_calculator" name="test_add_returns_sum" time="2.5"/>'
                 '<testcase classname="tests.test_calculator" name="test_always_passes" time="0.01"/>')
    two = _shard(tmp_path / "s2.xml",
                 '<testcase classname="tests.test_calculator" name="test_subtraction_works" time="1.5">'
                 '<failure message="boom"/></testcase>')
    corpus = build_corpus(repo, run_tests=False, junit_paths=[one, two])
    by_name = {t["name"]: t for t in corpus["tests"]}
    assert by_name["test_add_returns_sum"]["runtime"]["duration_ms"] == 2500
    assert by_name["test_subtraction_works"]["runtime"]["status"] == "failed"
    assert corpus["ran_tests"] is True and corpus["runtime_from"] == [str(one), str(two)]
    slow = corpus["architecture"]["slow_tests"]
    assert [s["nodeid"].split("::")[1] for s in slow] == ["test_add_returns_sum", "test_subtraction_works"]
    assert corpus["architecture"]["slow_files"] == [
        {"file": "tests/test_calculator.py", "seconds": 4.0, "tests": 3}]


def test_a_missing_junit_file_is_an_error_not_a_suite_with_no_slow_tests(tmp_path):
    import pytest

    repo = _make_repo(tmp_path)
    with pytest.raises(FileNotFoundError):
        build_corpus(repo, run_tests=False, junit_paths=[tmp_path / "nope.xml"])
