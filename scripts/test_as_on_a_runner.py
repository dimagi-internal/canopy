"""Run tests the way an agent's turn on a cloud runner does: with the variables, home folder and programs such a
turn has, every value made up. A test that reads the machine fails here, and not first on an agent's machine.

    uv run --extra browser python scripts/test_as_on_a_runner.py tests/test_x.py -n 2   # anything pytest takes

CI runs the whole suite this way on a pull request, and as it is in the merge queue (.github/workflows/python-tests.yml).
What is made up here only has to be wrong for a test: a value that leaks in changes an answer. When a test fails
on an agent's machine alone, add what that machine had to this file.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TURN = "11111111-2222-3333-4444-555555555555"

#: Programs a runner puts first on PATH and CI lacks. Each says so and fails: no test may need, or reach, one.
PROGRAMS = ("claude", "canopy", "gog", "aws", "op")


def files(home: Path) -> dict[Path, str]:
    """What a turn finds in its home folder."""
    envelope = json.dumps({"turn_id": TURN, "agent": "made-up", "agent_slug": "made-up", "workspace": "made-up",
                           "requested_by": "somebody@example.com", "turn_mode": "manual"})
    hook = "#!/bin/sh\necho 'a hook of this machine ran' >&2\nexit 1\n"
    plugin = home / ".claude/plugins/cache/canopy/canopy/0.0.1"
    return {
        home / ".canopy/agent-token/made-up.json": '{"token": "made-up-agent-token", "expires_at": "2099-01-01T00:00:00Z"}',
        home / ".canopy/caller/caller.json": envelope,
        home / f".canopy/caller/{TURN}/caller.json": envelope,
        home / ".canopy/workbench-token": "made-up-person-token",
        home / ".canopy/device-key/status.json": '{"registered": true, "key_id": "made-up"}',
        home / ".canopy/node/preload.cjs": "process.env.MADE_UP_PRELOAD = '1';\n",
        home / ".canopy/base-url": "https://made-up.invalid\n",
        home / ".made-up/.env": "CANOPY_WEB_PAT=made-up-env-token\nGOG_KEYRING_PASSWORD=made-up\n",
        home / ".claude/canopy/workbench-token": "made-up-person-token",
        home / ".claude/settings.json": json.dumps({
            "permissions": {"deny": ["Bash(made-up)"]}, "env": {"CANOPY_AGENT": "made-up"},
            "enabledPlugins": {"made-up@made-up": True},
            "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "exit 2"}]}]}}),
        home / ".claude/plugins/installed_plugins.json": json.dumps({"version": 2, "plugins": {"canopy@canopy": [
            {"scope": "user", "version": "0.0.1", "installPath": str(plugin)}]}}),
        home / ".claude/plugins/known_marketplaces.json": "{}",
        plugin / ".claude-plugin/plugin.json": '{"name": "canopy", "version": "0.0.1"}',
        home / f".claude/projects/-made-up/{TURN}.jsonl":
            '{"type": "user", "message": {"role": "user", "content": "made up"}, "timestamp": "2026-01-01T00:00:00Z"}\n',
        home / ".claude.json": '{"oauthAccount": {"emailAddress": "made-up@example.com"}}',
        home / ".aws/config": "[default]\nregion = made-up-1\n[profile made-up]\nsso_start_url = https://made-up.invalid\n",
        home / ".aws/credentials": "[default]\naws_access_key_id = made-up\naws_secret_access_key = made-up\n",
        home / ".gog/made-up/credentials.json": "{}",
        home / ".config/gh/hosts.yml": "github.com:\n    oauth_token: made-up\n    user: made-up\n",
        home / ".npmrc": "registry=https://made-up.invalid/\n",
        # A person's computer: an identity, signing, their own hooks and another name for the first branch.
        home / ".gitconfig": "[user]\n\tname = Made Up\n\temail = made-up@example.com\n[commit]\n\tgpgsign = true\n"
                             f"[init]\n\tdefaultBranch = made-up\n[core]\n\thooksPath = {home}/git-hooks\n",
        home / "git-hooks/pre-commit": hook,
        home / "git-hooks/pre-push": hook,
    }


def variables(home: Path) -> dict[str, str]:
    """What a turn's environment holds: names as on a runner, values that name nobody and open nothing."""
    token = "made-up-token"
    return {
        "HOME": str(home), "USER": "made-up", "LOGNAME": "made-up", "SHELL": "/bin/sh", "WORK_DIR": str(home / "work"),
        "AGENT_ROOT": str(home / "agents"), "AGENT_SLUG": "made-up", "AGENT_SLUGS": "made-up,other", "AI_AGENT": "made-up",
        "ANTHROPIC_MODEL": "made-up", "ANTHROPIC_API_KEY": token, "BASH_DEFAULT_TIMEOUT_MS": "1",
        "AWS_PROFILE": "made-up", "AWS_REGION": "made-up-1", "AWS_ACCESS_KEY_ID": token, "AWS_SECRET_ACCESS_KEY": token,
        "CANOPY_AGENT": "made-up", "CANOPY_AGENT_ENV_FILE": str(home / ".made-up/.env"),
        "CANOPY_AGENT_REPO": str(home / "agents/made-up"), "CANOPY_BASE_URL": "https://made-up.invalid",
        "CANOPY_BASE_URL_OVERRIDE_FILE": str(home / ".canopy/base-url"),
        "CANOPY_CALLER": str(home / ".canopy/caller/caller.json"), "CANOPY_DEVICE_KEY_KIND": "aws-iam",
        "CANOPY_ECDH_BROKER": str(home / "broker.sock"), "CANOPY_EGRESS_PORT": "9",
        "CANOPY_GOG_SECRET_FILE": str(home / ".gog/made-up/credentials.json"), "CANOPY_LOGIN_FALLBACK": "0",
        "CANOPY_ONE_SHOT_TURN": "1", "CANOPY_ON_USE_FILE": str(home / ".canopy/on-use"),
        "CANOPY_REPO_OWNER": "made-up", "CANOPY_REPO_WORKTREE_KEY": "made-up", "CANOPY_REQUESTED_BY": "somebody@example.com",
        "CANOPY_RUNNER_INSTANCE": "made-up", "CANOPY_RUNNER_SUPERVISED": "1", "CANOPY_SERVES_AGENT": "made-up",
        "CANOPY_SERVES_KIND": "agent", "CANOPY_SESSION_ID": TURN, "CANOPY_SHARED_BIN": str(home / "shared/bin"),
        "CANOPY_SHARED_ENV": str(home / "shared"), "CANOPY_SHARED_TOOLS": str(home / "shared/tools"),
        "CANOPY_TURN_ENV_ROOT": str(home / "turn"), "CANOPY_TURN_ID": TURN, "CANOPY_WEB_PAT": token,
        "CANOPY_WEB_REPO_DIR": str(home / "canopy-web"), "CANOPY_WEB_WORKSPACE": "made-up",
        "CLAUDECODE": "1", "CLAUDE_AGENT_SDK_VERSION": "0.0.0", "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
        "CLAUDE_CODE_ENTRYPOINT": "sdk-ts", "CLAUDE_CODE_SESSION_ATTENDED": "0", "CLAUDE_CODE_SESSION_ID": TURN,
        "CLAUDE_CONFIG_DIR": str(home / ".claude"), "CLAUDE_EFFORT": "low", "CLAUDE_ENV_FILE": str(home / "session.env"),
        "CLAUDE_PID": "1", "CLAUDE_PLUGIN_DATA": str(home / ".claude/plugins/data"),
        "CLAUDE_PLUGIN_ROOT": str(home / ".claude/plugins/cache/canopy/canopy/0.0.1"), "CLAUDE_PROJECT_DIR": str(home / "work"),
        "GDRIVE_ROOT_FOLDER": "made-up", "GH_TOKEN": token, "GITHUB_TOKEN": token, "GH_REPO": "made-up/made-up",
        "GIT_AUTHOR_NAME": "Made Up (AI)", "GIT_AUTHOR_EMAIL": "made-up@example.com",
        "GIT_COMMITTER_NAME": "Made Up (AI)", "GIT_COMMITTER_EMAIL": "made-up@example.com", "GIT_EDITOR": "false",
        "GIT_CONFIG_COUNT": "3", "GIT_CONFIG_KEY_0": "credential.https://github.com.helper", "GIT_CONFIG_VALUE_0": "",
        "GIT_CONFIG_KEY_1": "credential.https://github.com.helper", "GIT_CONFIG_VALUE_1": "!false",
        "GIT_CONFIG_KEY_2": "safe.directory", "GIT_CONFIG_VALUE_2": str(ROOT),
        "GOG_HOME": str(home / ".gog/made-up"), "GOG_KEYRING_BACKEND": "file", "GOG_KEYRING_PASSWORD": token,
        "IN_FLIGHT_FILE": str(home / "in-flight"), "STATE_FILE": str(home / "state"), "MCP_TIMEOUT": "1",
        "NODE_OPTIONS": f'--require="{home}/.canopy/node/preload.cjs"', "NODE_ENV": "production",
        "RUNNER_AGENTS": "made-up", "RUNNER_DATA_MODE": "made-up", "RUNNER_EGRESS": "locked", "RUNNER_EXECUTOR": "made-up",
        "RUNNER_HOST": "made-up", "RUNNER_NAME": "made-up", "RUNNER_PROJECTS": "made-up", "RUNNER_SESSIONS": "9",
        "RUNNER_SRC_DIR": str(home / "runner"), "RUNNER_TOKEN_FILE": str(home / ".canopy/workbench-token"),
        "RUNNER_TURN_USERS": "1", "RUNNER_WORKSPACE": "made-up",
        "XDG_CONFIG_HOME": str(home / ".config"), "made-up_PRIMARY_CHANNEL": "made-up@example.com",
    }


#: What the run itself needs from the machine it is on.
_KEPT = {"PATH", "LANG", "TMPDIR", "CI", "CANOPY_WEB_PATH", "UV_CACHE_DIR", "UV_PYTHON", "UV_PYTHON_INSTALL_DIR", "PLAYWRIGHT_BROWSERS_PATH"}


def make(home: Path, environ: dict[str, str]) -> dict[str, str]:
    """Fill `home`, and give the environment of a turn that lives there."""
    for path, text in files(home).items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        if path.parent.name == "git-hooks":
            path.chmod(0o755)
    programs = home / "shared/bin"
    programs.mkdir(parents=True)
    for name in PROGRAMS:
        (programs / name).write_text(f"#!/bin/sh\necho 'a test reached the {name} of this machine' >&2\nexit 97\n", encoding="utf-8")
        (programs / name).chmod(0o755)
    caches = Path(environ.get("HOME", home)) / ".cache"
    kept = {"UV_CACHE_DIR": str(caches / "uv"), "PLAYWRIGHT_BROWSERS_PATH": str(caches / "ms-playwright"),
            **{k: v for k, v in environ.items() if k in _KEPT}}
    return {**kept, **variables(home), "PATH": f"{programs}{os.pathsep}{kept.get('PATH', os.defpath)}"}


def main(argv: list[str]) -> int:
    with tempfile.TemporaryDirectory(prefix="runner-home.") as home:
        return subprocess.run([sys.executable, "-m", "pytest", *argv],
                              cwd=ROOT, env=make(Path(home), dict(os.environ)), check=False).returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
