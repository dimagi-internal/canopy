"""CI supply-chain guards: no dependency install scripts in CI, and pinned actions get updates."""
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def test_every_ci_npm_install_skips_dependency_scripts():
    offenders = []
    for wf in sorted(WORKFLOWS.glob("*.yml")):
        for job in (yaml.safe_load(wf.read_text()) or {}).get("jobs", {}).values():
            for step in job.get("steps", []):
                for line in str(step.get("run", "")).splitlines():
                    cmd = line.strip()
                    if (cmd.startswith("npm ci") or cmd.startswith("npm install")) and "--ignore-scripts" not in cmd:
                        offenders.append(f"{wf.name}: {cmd}")
    # video-engine (Remotion) is exempt until its tree is checked for scripts it needs.
    offenders = [o for o in offenders if not o.startswith("video-engine-tests.yml")]
    assert offenders == []


def test_dependabot_updates_github_actions_grouped_with_a_cooldown():
    cfg = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text())
    (entry,) = cfg["updates"]
    assert entry["package-ecosystem"] == "github-actions"
    assert entry["schedule"]["interval"] == "monthly"
    assert entry["cooldown"]["default-days"] >= 7
    assert entry["groups"]["github-actions"]["patterns"] == ["*"]
