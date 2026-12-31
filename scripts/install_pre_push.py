"""Put scripts/hooks/pre-push into this clone's `.git/hooks`: git takes no hooks from a repository, so a fresh clone has none.

tests/conftest.py calls it, so the first test run in a clone does it. A hook somebody else put there, or a
`core.hooksPath`, is left alone.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOOK = "scripts/hooks/pre-push"
MARKER = "# canopy: scripts/hooks/pre-push"


def install(root: Path = ROOT) -> bool:
    """True when the hook was put there, or brought up to date, now."""
    def git(*args: str) -> str:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        return subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, text=True, check=False).stdout.strip()

    if os.environ.get("CI") or os.name == "nt" or not (root / ".git").exists():
        return False
    try:
        where = "" if git("config", "core.hooksPath") else git("rev-parse", "--git-path", "hooks/pre-push")
        if not where:
            return False
        ours, hook = (root / HOOK).read_text(encoding="utf-8"), root / where
        if hook.exists() and (MARKER not in (there := hook.read_text(errors="replace")) or there == ours):
            return False
        hook.parent.mkdir(parents=True, exist_ok=True)
        # Whole or not at all: test workers and other sessions may be here at once.
        new = hook.with_name(f"pre-push.{os.getpid()}")
        new.write_text(ours, encoding="utf-8")
        new.chmod(0o755)
        new.replace(hook)
    except OSError:
        return False
    return True


if __name__ == "__main__":
    print("installed" if install() else "nothing to do")
