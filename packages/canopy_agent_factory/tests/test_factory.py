"""Tests for canopy_agent_factory (the `create_agent` scaffolder).

Moved here from the `canopy` orchestrator repo's test suite as part of the extraction
into a standalone, zero-runtime-dependency package (see EXTRACTION-BRIEF.md). This suite
runs with NO orchestrator import and no Django — every test here exercises only the
factory's own output (file layout, token substitution, JSON validity, rollback, the
generated hook's SELF-CONTAINED degrade-safely behavior).

Tests that verify the generated hook cooperating with the REAL canopy plugin engine at
plugins/canopy/agent-core (baseline deny rails, the agent-core docs, the MCP Drive rails,
per_statement, the shared-engine delegation) stay in the orchestrator repo's own
tests/test_agent_factory.py, because that fixture tree lives there, not in this package.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from canopy_agent_factory import (
    AgentSpec,
    AgentFactoryError,
    create_agent,
    normalize_slug,
)


def test_normalize_slug_ok():
    assert normalize_slug("Echo") == "echo"
    assert normalize_slug("sales bot") == "sales-bot"
    assert normalize_slug("partner_outreach") == "partner-outreach"


def test_normalize_slug_rejects_bad():
    with pytest.raises(AgentFactoryError):
        normalize_slug("1bad")          # must start with a letter
    with pytest.raises(AgentFactoryError):
        normalize_slug("x")             # too short
    with pytest.raises(AgentFactoryError):
        normalize_slug("Has Spaces!")   # punctuation


def test_normalize_slug_rejects_builtin_collision():
    # Naming an agent after a Claude Code built-in silently breaks slash dispatch.
    for reserved in ("doctor", "config", "model", "review"):
        with pytest.raises(AgentFactoryError):
            normalize_slug(reserved)


def _spec():
    return AgentSpec(
        slug="echo",
        display_name="Echo",
        mandate="be the marketing agent.",
        mailbox="echo@dimagi-ai.com",
        stakeholders="the Connect team",
    )


def test_create_agent_writes_full_layout(tmp_path):
    written = create_agent(_spec(), tmp_path / "echo")
    names = {p.relative_to(tmp_path / "echo").as_posix() for p in written}
    # The load-bearing primitives must all be present.
    for required in (
        ".claude-plugin/plugin.json",
        "CLAUDE.md",
        "persona.md",
        "config/gating.json",
        "config/agent.json",
        ".claude/settings.json",
        "bin/echo-email",
        "skills/turn/SKILL.md",
        "skills/agent-turn-review/SKILL.md",
        "skills/task-tracker/SKILL.md",
        "tests/test_docs_current_state.py",
        ".github/workflows/test.yml",
    ):
        assert required in names, f"missing {required}"


def test_create_agent_stamps_auto_bump(tmp_path):
    """Every new agent ships bump-on-every-merge automation."""
    written = create_agent(_spec(), tmp_path / "echo")
    names = {p.relative_to(tmp_path / "echo").as_posix() for p in written}
    assert "scripts/bump-plugin-version.py" in names
    assert ".github/workflows/auto-version-bump.yml" in names


def test_auto_bump_workflow_stages_the_directory(tmp_path):
    """Naming marketplace.json in `git add` failed every push for agents without one
    (sift); stage `.claude-plugin/` so the commit works either way."""
    root = tmp_path / "echo"
    create_agent(_spec(), root)
    wf = (root / ".github" / "workflows" / "auto-version-bump.yml").read_text()
    assert "git add .claude-plugin/\n" in wf
    assert "marketplace.json" not in wf.split("git add", 1)[1].splitlines()[0]


def test_bump_script_bumps_all_version_fields(tmp_path):
    """The stamped bump script advances plugin.json + both marketplace.json fields."""
    root = tmp_path / "echo"
    create_agent(_spec(), root)
    script = root / "scripts" / "bump-plugin-version.py"
    assert script.stat().st_mode & 0o111, "bump script should be executable"
    out = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == "0.1.0 -> 0.1.1"
    plugin = json.loads((root / ".claude-plugin" / "plugin.json").read_text())
    market = json.loads((root / ".claude-plugin" / "marketplace.json").read_text())
    assert plugin["version"] == "0.1.1"
    assert market["metadata"]["version"] == "0.1.1"
    assert market["plugins"][0]["version"] == "0.1.1"


def test_bump_script_tolerates_missing_marketplace(tmp_path):
    """Bumping must not crash on an older agent that has no marketplace.json."""
    root = tmp_path / "echo"
    create_agent(_spec(), root)
    (root / ".claude-plugin" / "marketplace.json").unlink()
    subprocess.run(
        [sys.executable, str(root / "scripts" / "bump-plugin-version.py")],
        capture_output=True,
        text=True,
        check=True,
    )
    plugin = json.loads((root / ".claude-plugin" / "plugin.json").read_text())
    assert plugin["version"] == "0.1.1"


def test_marketplace_json_is_stamped_like_the_live_agents(tmp_path):
    """A runner installs the agent's plugin ONLY from this file (agent_prepare
    `step_runner_plugins`); without it a box silently installed nothing."""
    create_agent(_spec(), tmp_path / "echo")
    market = json.loads((tmp_path / "echo" / ".claude-plugin" / "marketplace.json").read_text())
    assert market["name"] == "echo"
    assert market["owner"]["name"]
    assert market["metadata"]["version"] == "0.1.0"
    [plugin] = market["plugins"]
    assert plugin["name"] == "echo" and plugin["source"] == "./"
    assert plugin["version"] == "0.1.0"


def test_json_files_survive_a_mandate_with_quotes(tmp_path):
    spec = _spec()
    spec.mandate = 'Run the "ops" desk \\ and more.'
    create_agent(spec, tmp_path / "echo")
    root = tmp_path / "echo"
    for rel in (".claude-plugin/plugin.json", ".claude-plugin/marketplace.json",
                "config/agent.json"):
        json.loads((root / rel).read_text())
    assert json.loads((root / "config/agent.json").read_text())["persona"] == spec.mandate


def test_hyphenated_slug_makes_valid_env_names(tmp_path):
    spec = _spec()
    spec.slug, spec.display_name = "ops-desk", "Ops Desk"
    create_agent(spec, tmp_path / "ops-desk")
    root = tmp_path / "ops-desk"
    env_py = (root / "bin" / "_env.py").read_text()
    assert 'replace("-", "_") + "_ENV"' in env_py and "$OPS_DESK_ENV" in env_py


def test_setup_fills_the_env_from_the_canopy_vault(tmp_path):
    """New agents are born on the Canopy vault; setup resolves it with `canopy cred env`."""
    create_agent(_spec(), tmp_path / "echo")
    setup = (tmp_path / "echo" / "skills" / "setup" / "SKILL.md").read_text()
    assert "canopy cred env --agent echo" in setup
    assert "canopy agent doctor --slug echo" in setup
    assert "canopy agent env" not in setup


def test_version_is_pyprojects():
    """The release check imports the wheel and compares `__version__` with pyproject's."""
    import tomllib

    import canopy_agent_factory
    pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
    declared = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["version"]
    assert canopy_agent_factory.__version__ == declared


def test_create_agent_substitutes_tokens(tmp_path):
    create_agent(_spec(), tmp_path / "echo")
    claude_md = (tmp_path / "echo" / "CLAUDE.md").read_text()
    assert "Echo" in claude_md
    assert "echo@dimagi-ai.com" in claude_md
    assert "{{" not in claude_md, "an unsubstituted token leaked into output"


def test_generated_json_is_valid(tmp_path):
    create_agent(_spec(), tmp_path / "echo")
    root = tmp_path / "echo"
    for rel in (".claude-plugin/plugin.json", ".claude-plugin/marketplace.json",
                "config/gating.json", ".claude/settings.json"):
        json.loads((root / rel).read_text())  # raises on malformed JSON
    plugin = json.loads((root / ".claude-plugin/plugin.json").read_text())
    assert plugin["name"] == "echo"
    assert plugin["version"] == "0.1.0"


def test_create_agent_refuses_nonempty_dir(tmp_path):
    target = tmp_path / "echo"
    target.mkdir()
    (target / "existing.txt").write_text("hi")
    with pytest.raises(AgentFactoryError):
        create_agent(_spec(), target)
    # force=True scaffolds anyway without deleting the pre-existing file.
    create_agent(_spec(), target, force=True)
    assert (target / "existing.txt").exists()
    assert (target / "CLAUDE.md").exists()


def test_gating_defaults_to_deny_rails_only(tmp_path):
    """Rails, not approval gates — mounts-based.

    The templated gating carries channel MOUNTS (baseline deny rails ship centrally in the
    canopy plugin's agent-core/gating-baseline.json and are merged by the hook at call time)
    plus an EMPTY local deny list and an EMPTY approve list.
    """
    create_agent(_spec(), tmp_path / "echo")
    cfg = json.loads((tmp_path / "echo" / "config" / "gating.json").read_text())
    assert cfg["approve"] == []
    assert cfg["deny"] == []           # agent-specific ADDITIONS only; baseline is central
    assert cfg["channels"] == ["email"]
    assert cfg["slug"] == "echo"
    assert "rails" in cfg["_doc"].lower()
    assert "add-only" in cfg["_doc"].lower()


def test_agent_json_carries_email_identity(tmp_path):
    """`canopy email` resolves mailbox + gog client from config/agent.json."""
    create_agent(_spec(), tmp_path / "echo")
    agent = json.loads((tmp_path / "echo" / "config" / "agent.json").read_text())
    assert agent["email"] == "echo@dimagi-ai.com"
    # gog_client is the SHARED fleet OAuth client, not the per-agent slug — the mailbox is the
    # per-agent identity; the client is reused fleet-wide.
    assert agent["gog_client"] == "canopy"


def test_email_shim_is_executable_and_targets_canopy_engine(tmp_path):
    create_agent(_spec(), tmp_path / "echo")
    shim = tmp_path / "echo" / "bin" / "echo-email"
    assert shim.stat().st_mode & 0o111, "shim should be executable"
    src = shim.read_text()
    assert '"email", "send"' in src and '"--repo"' in src
    compile(src, str(shim), "exec")  # valid python
    # The shim resolves identity from ITS OWN repo, and records the routing contract.
    assert "thread_id" in src


def test_stub_skills_reference_agent_core(tmp_path):
    """turn + task-tracker are stamped as thin stubs that resolve the installed canopy
    plugin and read the canonical agent-core doc — never a full process copy."""
    create_agent(_spec(), tmp_path / "echo")
    for name in ("turn", "task-tracker", "manager-sync"):
        text = (tmp_path / "echo" / "skills" / name / "SKILL.md").read_text()
        assert "installed_plugins.json" in text, f"{name} stub must resolve the installed canopy path"
        assert f"agent-core/{name}.md" in text, f"{name} stub must point at its core doc"
        assert "canopy-update-check.sh" in text, f"{name} stub must staleness-check the core"
        assert "{{" not in text
        assert len(text) < 3000, f"{name} looks like a full copy, not a stub"


def test_factory_stamps_no_gating_hook(tmp_path):
    """canopy's plugin registers the ONE gating hook and applies the session's
    agent's config/gating.json. An agent registering its own would make its rails fire in
    every sibling's session once plugins are installed user-scope."""
    create_agent(_spec(), tmp_path / "echo")
    root = tmp_path / "echo"
    assert not (root / "hooks" / "gating_guard.py").exists()
    settings = json.loads((root / ".claude" / "settings.json").read_text())
    assert "PreToolUse" not in (settings.get("hooks") or {})
    assert settings["env"]["CANOPY_AGENT"] == "echo"     # how canopy knows whose session it is
    assert (root / "config" / "gating.json").exists()   # the rails themselves stay per-agent


def test_internal_skills_are_not_user_launchable(tmp_path):
    """Internal skills ship user-invocable:false (Claude-only); the turn skill stays launchable.

    A skill is already a slash command in Claude Code — launchability is native frontmatter,
    not a commands/ wrapper. Internal sub-procedures opt out of the /menu here.
    """
    create_agent(_spec(), tmp_path / "echo")
    root = tmp_path / "echo"
    for internal in ("task-tracker", "agent-turn-review"):
        fm = (root / "skills" / internal / "SKILL.md").read_text().split("---", 2)[1]
        assert "user-invocable: false" in fm, f"{internal} must be Claude-only"
    turn_fm = (root / "skills" / "turn" / "SKILL.md").read_text().split("---", 2)[1]
    assert "user-invocable: false" not in turn_fm, "turn must stay human-launchable"
    # the walk-back removed command wrappers entirely
    assert not (root / "commands").exists(), "factory no longer stamps commands/ wrappers"


def test_templates_carry_non_ascii_and_round_trip(tmp_path):
    """The shipped templates contain non-ASCII, and it must survive the write.

    This is the regression that broke `canopy create-agent` on Windows: write_text with no
    encoding uses cp1252 there, and the CLAUDE.md template's arrow is not representable, so
    the very first command in section 4 of the onboarding doc died with UnicodeEncodeError
    and left a 0-byte file behind. Asserting the arrow is still IN the template matters as
    much as the round trip — if someone "fixes" this by making the templates ASCII, the
    encoding bug goes quiet without being fixed, and comes back with the next em-dash.
    """
    written = create_agent(_spec(), tmp_path / "agent")
    claude_md = next(p for p in written if p.name == "CLAUDE.md")
    body = claude_md.read_text(encoding="utf-8")
    assert "→" in body, "template lost its non-ASCII — the encoding bug is now untested"
    assert claude_md.stat().st_size > 0

    non_ascii = [p for p in written if any(ord(c) > 127 for c in p.read_text(encoding="utf-8"))]
    assert len(non_ascii) > 1, "expected several templates to carry non-ASCII"


def test_partial_scaffold_is_rolled_back(tmp_path, monkeypatch):
    """A crash mid-scaffold must leave NOTHING behind, so the retry isn't blocked.

    Before this, a failed run left a half-written repo — some files, a 0-byte one, empty
    dirs, no git init — and the obvious retry then failed on "target is not empty", which
    reads as a second, unrelated bug.
    """
    import canopy_agent_factory as agent_factory

    target = tmp_path / "agent"
    real_write = Path.write_text
    calls = {"n": 0}

    def exploding_write(self, data, *a, **kw):
        calls["n"] += 1
        if calls["n"] == 3:
            raise UnicodeEncodeError("charmap", "x", 0, 1, "simulated cp1252 failure")
        return real_write(self, data, *a, **kw)

    monkeypatch.setattr(Path, "write_text", exploding_write)
    with pytest.raises(UnicodeEncodeError):
        agent_factory.create_agent(_spec(), target)
    assert not target.exists(), f"partial scaffold left behind: {list(target.rglob('*'))}"


def test_rollback_into_existing_dir_keeps_pre_existing_files(tmp_path, monkeypatch):
    """Rollback removes only what THIS call wrote — never a file that was already there."""
    import canopy_agent_factory as agent_factory

    target = tmp_path / "agent"
    target.mkdir()
    keeper = target / "PRE-EXISTING.md"
    keeper.write_text("do not delete me", encoding="utf-8")

    real_write = Path.write_text
    calls = {"n": 0}

    def exploding_write(self, data, *a, **kw):
        calls["n"] += 1
        if calls["n"] == 3:
            raise OSError("simulated failure")
        return real_write(self, data, *a, **kw)

    monkeypatch.setattr(Path, "write_text", exploding_write)
    with pytest.raises(OSError):
        agent_factory.create_agent(_spec(), target, force=True)
    assert target.exists()
    assert keeper.read_text(encoding="utf-8") == "do not delete me"


def test_email_shim_help_survives_a_non_utf8_console(tmp_path):
    """`<slug>-email --help` must not die on a Windows console codepage.

    The shim prints its own docstring (which carries em-dashes) straight to stdout, and
    stdout encodes with STRICT errors — so on cp1252/cp437 the help text raised
    UnicodeEncodeError and the flag that exists to explain the tool killed it instead.
    (stderr is unaffected: it defaults to backslashreplace. Only stdout is strict, which
    is why this bites --help and not the warnings.)

    PYTHONIOENCODING=ascii is a stricter stand-in for a Windows console codepage, so this
    reproduces the failure on any platform.
    """
    written = create_agent(_spec(), tmp_path / "agent")
    shim = next(p for p in written if p.parent.name == "bin" and p.name.endswith("-email"))
    env = {**os.environ, "PYTHONIOENCODING": "ascii"}
    r = subprocess.run([sys.executable, str(shim), "--help"], capture_output=True, env=env)
    assert r.returncode == 0, f"shim --help crashed on an ascii console: {r.stderr.decode()[-400:]}"


def test_google_account_is_stamped_into_agent_json_after_email(tmp_path):
    """A canopy-hosted mailbox signs in to Google as a different account; the factory
    records it as `google_account`, right after `email`."""
    spec = _spec()
    spec.mailbox, spec.google_account = "echo@dimagi.ai", "echo@dimagi-ai.com"
    create_agent(spec, tmp_path / "echo")
    data = json.loads((tmp_path / "echo" / "config" / "agent.json").read_text())
    assert (data["email"], data["google_account"]) == ("echo@dimagi.ai", "echo@dimagi-ai.com")
    keys = list(data)
    assert keys.index("google_account") == keys.index("email") + 1


def test_no_google_account_leaves_agent_json_as_the_template(tmp_path):
    create_agent(_spec(), tmp_path / "echo")
    data = json.loads((tmp_path / "echo" / "config" / "agent.json").read_text())
    assert "google_account" not in data and data["email"] == "echo@dimagi-ai.com"


def _run_guard(root):
    import subprocess
    import sys
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"],
                          cwd=root, capture_output=True, text=True)


def test_a_fresh_agent_passes_its_own_current_state_guard(tmp_path):
    root = tmp_path / "echo"
    create_agent(_spec(), root)
    assert "tests/test_docs_current_state.py" in (root / "CLAUDE.md").read_text()
    result = _run_guard(root)
    assert result.returncode == 0, result.stdout + result.stderr


def test_the_current_state_guard_fails_on_history(tmp_path):
    root = tmp_path / "echo"
    create_agent(_spec(), root)
    (root / "skills" / "turn" / "SKILL.md").write_text(
        (root / "skills" / "turn" / "SKILL.md").read_text()
        + "\nThis step was added on 2026-09-04 (PR 123) and used to differ.\n")
    result = _run_guard(root)
    assert result.returncode != 0
    assert "skills/turn/SKILL.md" in result.stdout


def _scaffold(tmp_path, name, **kw):
    out = tmp_path / name
    create_agent(AgentSpec(slug="scout", display_name="Scout", mandate="Scouts trails.",
                           mailbox="scout@dimagi.test", **kw), out)
    return {p.relative_to(out).as_posix(): p.read_text(encoding="utf-8")
            for p in out.rglob("*") if p.is_file()}


def test_a_canopy_hosted_agent_is_told_how_it_changes_itself_there(tmp_path):
    repo, hosted = _scaffold(tmp_path, "repo"), _scaffold(tmp_path, "hosted", canopy_hosted=True)
    assert set(repo) == set(hosted)
    changed = {p for p in repo if repo[p] != hosted[p]}
    assert changed == {"CLAUDE.md", "README.md", "skills/shipping/SKILL.md",
                       "tests/test_docs_current_state.py"}
    claude = hosted["CLAUDE.md"]
    assert "canopy agent definition publish\n--slug scout <branch>" in claude
    assert "branch → commit → PR" not in claude and "PR description" not in claude
    assert "gh pr checks" not in hosted["skills/shipping/SKILL.md"]
    assert "{{" not in claude + hosted["README.md"] + hosted["skills/shipping/SKILL.md"]


def test_a_canopy_hosted_agents_own_docs_guard_passes(tmp_path):
    _scaffold(tmp_path, "hosted", canopy_hosted=True)
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"],
                       cwd=tmp_path / "hosted", capture_output=True, text=True)
    assert r.returncode == 0, r.stdout


def test_hosted_wording_that_no_longer_matches_its_template_is_an_error(monkeypatch):
    from canopy_agent_factory import _factory

    monkeypatch.setitem(_factory._HOSTED, "README.md", (("words nobody wrote", "x"),))
    with pytest.raises(AgentFactoryError, match="README.md"):
        _factory._hosted("README.md", "# Something else")
