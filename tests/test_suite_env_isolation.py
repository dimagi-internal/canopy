"""The suite never sees the environment of the agent turn that runs it (tests/conftest.py)."""
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def test_a_turns_env_does_not_reach_the_suite(tmp_path):
    probe = (
        "import os, sys; sys.path.insert(0, 'tests'); import conftest; "
        "print(sorted(n for n in os.environ if n.startswith(('CANOPY_', 'GOG_')) and not n.startswith('CANOPY_TRIAL') or n.endswith('_IS_MADE_UP') or n in ('GH_TOKEN', 'GITHUB_TOKEN')))"
    )
    env = {**os.environ, "CANOPY_WEB_PAT": "made-up", "CANOPY_AGENT_ENV_FILE": str(tmp_path / "env"),
           "CANOPY_ECDH_BROKER": "/nonexistent", "CANOPY_A_NEW_ONE": "x", "GOG_KEYRING_PASSWORD": "made-up",
           "GH_TOKEN": "made-up", "GITHUB_TOKEN": "made-up", **{f"{p}_IS_MADE_UP": "x" for p in (
               "AWS", "ANTHROPIC", "CLAUDE_CODE", "SLACK", "GOOGLE", "OPENAI")}}
    out = subprocess.run([sys.executable, "-c", probe], cwd=REPO, env=env, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "[]"
