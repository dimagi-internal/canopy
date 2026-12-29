"""The plugin's TypeScript tests run inside the required `pytest` check in the merge queue.

`gws-tests.yml` has a path filter, so it cannot be a required check itself, and a pull request that failed it
merged and left main red. The queue's step must look at every path that workflow looks at.
"""
import re
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def _load(name):
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


STEPS = _load("python-tests.yml")["jobs"]["pytest"]["steps"]
LOOK = next(s for s in STEPS if s.get("id") == "plugin")
PATTERN = re.compile(re.search(r"grep -qE '([^']+)'", LOOK["run"]).group(1))


def test_the_queue_looks_at_every_path_the_plugin_workflow_does():
    paths = _load("gws-tests.yml")[True]["pull_request"]["paths"]
    for path in paths:
        changed = path.replace("**", "deep/file.ts")
        assert PATTERN.search(changed), f"{path} is in gws-tests.yml and not in the queue's step"


def test_other_files_do_not_start_the_plugin_tests():
    for path in ("src/orchestrator/cli.py", "docs/plugins/canopy/mcp/x.md", "plugins/canopy/skills/coach/SKILL.md"):
        assert not PATTERN.search(path), path


def test_the_queue_runs_what_the_plugin_workflow_runs():
    own = [s["run"] for s in _load("gws-tests.yml")["jobs"]["test"]["steps"] if "run" in s]
    step = next(s for s in STEPS if s.get("name", "").startswith("Plugin tests"))
    assert "merge_group" in LOOK["if"] and "steps.plugin.outputs.changed" in step["if"]
    assert step["working-directory"] == "plugins/canopy"
    for command in own:
        assert command in step["run"].splitlines(), command
