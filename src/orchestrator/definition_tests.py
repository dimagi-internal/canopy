"""Run a stored agent's own tests where you are, on the exact draft you are about to publish.

canopy-web tests a draft on a cloud runner before it goes live. Where no runner can, it answers
409 `no_checker`, and `canopy agent definition publish` runs the same command here instead and
tells canopy-web which tree passed. The command is the draft's `check` job
(`.canopy/jobs.yaml`), else pytest over `tests/`: the same choice as the runner's
(`cloud_runner._definition_check_spec` in canopy-web). It gets a fresh HOME and none of your
environment, so a token you hold is not handed to a draft nobody has published yet.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

import yaml

JOB = "check"
JOBS_FILE = ".canopy/jobs.yaml"
DEFAULT_MINUTES, MAX_MINUTES = 15, 120


class TestsRefused(Exception):
    """The draft's check cannot be run as written."""

    __test__ = False  # not a pytest class


def command(root: Path) -> "tuple[list[str], int]":
    """What to run in the checkout `root`, and its limit in minutes."""
    jobs_file = root / JOBS_FILE
    if jobs_file.is_file():
        try:
            doc = yaml.safe_load(jobs_file.read_text(encoding="utf-8"))
        except (yaml.YAMLError, UnicodeDecodeError) as e:
            raise TestsRefused(f"{JOBS_FILE} is not valid YAML: {e}") from None
        jobs = doc.get("jobs") if isinstance(doc, dict) else None
        if isinstance(jobs, dict) and JOB in jobs:
            job = jobs[JOB] if isinstance(jobs[JOB], dict) else {}
            run, minutes = job.get("run"), job.get("timeout_minutes", DEFAULT_MINUTES)
            if not (isinstance(run, list) and run and all(isinstance(a, str) and a for a in run)):
                raise TestsRefused(f"{JOBS_FILE}: the `{JOB}` job's `run` is a list of words")
            if not isinstance(minutes, int) or isinstance(minutes, bool) or not 1 <= minutes <= MAX_MINUTES:
                raise TestsRefused(f"{JOBS_FILE}: `timeout_minutes` is 1 to {MAX_MINUTES}")
            return run, minutes
    needs = ["--with-requirements", "requirements.txt"] if (root / "requirements.txt").is_file() else []
    return ["uv", "run", "--no-project", "--with", "pytest", "--with", "pyyaml", *needs,
            "python", "-m", "pytest", "-q", "tests"], DEFAULT_MINUTES


def run(root: Path) -> "tuple[bool, str]":
    """(passed, how it ended). The command's output goes to stderr as it runs."""
    argv, minutes = command(root)
    with tempfile.TemporaryDirectory(prefix="canopy-definition-home-") as home:
        env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": home, "LANG": "C.UTF-8"}
        try:
            r = subprocess.run(argv, cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=2,
                               timeout=minutes * 60)
        except subprocess.TimeoutExpired:
            return False, f"they ran past their {minutes}-minute limit"
        except OSError as e:
            return False, f"{argv[0]} could not be started: {e}"
    return r.returncode == 0, f"exit code {r.returncode}"
