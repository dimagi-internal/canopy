"""A test run in a Python without canopy's packages ends at once and names the command."""
import os
import subprocess
import sys
from pathlib import Path

from tests.conftest import missing_packages

ROOT = Path(__file__).resolve().parents[1]


def test_what_is_missing_is_named_with_the_command():
    assert missing_packages(lambda name: object()) == ""
    said = missing_packages(lambda name: None if name == "playwright" else object())
    assert said.startswith("playwright not") and "uv run --extra browser pytest" in said


def test_a_run_without_them_ends_with_one_line(tmp_path):
    """`uvx pytest` finds neither package: here an import hook hides them from a real run."""
    (tmp_path / "sitecustomize.py").write_text(
        "import importlib.util as u\nreal = u.find_spec\n"
        "u.find_spec = lambda name, *a: None if name in ('orchestrator', 'playwright') else real(name, *a)\n")
    env = {**os.environ, "PYTHONPATH": str(tmp_path)}
    run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_rate_limiter.py"],
                         cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    said = run.stdout + run.stderr
    assert run.returncode == 4 and "uv run --extra browser pytest" in said and "Traceback" not in said, said
