"""Have git run scripts/hooks/pre-push before a push from this clone: git takes no hooks from a repository, so a fresh clone has none.

What goes into `.git/hooks` only starts the version in the folder pushed from, as all worktrees of a clone share it.

tests/conftest.py calls it, so the first test run in a clone does it. A hook somebody else put there, or a
`core.hooksPath`, is left alone.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOOK = "scripts/hooks/pre-push"
#: In what was put there before: a copy of HOOK, which each checkout's test run replaced with its own version. Older
#: checkouts still do, over any hook with this line. So STARTER is without it, and they leave it alone.
MARKER = "# canopy: scripts/hooks/pre-push"
STARTER = f"""#!/bin/sh
# Put here by canopy's scripts/install_pre_push.py. Each folder has its own version of the check.
[ -f {HOOK} ] || exit 0
exec bash {HOOK} "$@"
"""


def install(root: Path = ROOT, home: str = "") -> bool:
    """True when the hook was put there now. `home` is where the person's git settings are."""
    def git(*args: str) -> str:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env["HOME"] = home or env.get("HOME", "")
        return subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, text=True, check=False).stdout.strip()

    if os.environ.get("CI") or os.name == "nt" or not (root / ".git").exists():
        return False
    try:
        where = "" if git("config", "core.hooksPath") else git("rev-parse", "--git-path", "hooks/pre-push")
        if not where:
            return False
        hook = root / where
        if hook.exists() and MARKER not in hook.read_text(errors="replace"):
            return False
        hook.parent.mkdir(parents=True, exist_ok=True)
        # Whole or not at all: test workers and other sessions may be here at once.
        new = hook.with_name(f"pre-push.{os.getpid()}")
        new.write_text(STARTER, encoding="utf-8")
        new.chmod(0o755)
        new.replace(hook)
    except OSError:
        return False
    return True


if __name__ == "__main__":
    print("installed" if install() else "nothing to do")
