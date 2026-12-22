"""Enforce the bundled-runtime resolution idiom in plugin markdown.

The canopy plugin's Python runtime ships INSIDE the installed plugin cache
(<installPath>/runtime/, synced per .claude-plugin/runtime.json), resolved by
the single shared resolver scripts/canopy-runtime.sh. Skills must never reach
for a dev checkout or the marketplace clone directly — that is the drift class
(stale global CLI, checkout-only scripts, three competing resolution idioms)
this architecture removed. See docs/architecture/plugin-runtime.md.

Every hit of a banned pattern outside the explicit allowlist fails this test.
If you are adding a genuinely new exception, add it to ALLOWED with a comment
saying WHY it cannot go through the resolver.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

REPO = Path(__file__).parent.parent
PLUGIN = REPO / "plugins" / "canopy"

# Negative lookahead so canopy-web / canopy-findings-shots don't match.
BANNED = [
    # Direct dev-checkout references to the canopy repo.
    re.compile(r"emdash-projects/canopy(?![\w-])"),
    re.compile(r"emdash/repositories/canopy(?![\w-])"),
    # Direct marketplace-clone references (the clone is the UPDATE CHANNEL,
    # not a runtime root — only the updaters/bootstrap may touch it).
    re.compile(r"marketplaces/canopy(?![\w-])"),
    # The runtime CLI must be invoked through the resolved project, so it is
    # version-locked to the plugin ("uv run --project "$CANOPY_ROOT" canopy").
    re.compile(r"uv run canopy(?![\w-])"),
]

# path (relative to plugins/canopy) -> why it may reference these locations.
ALLOWED = {
    # The update skill IS the update channel: it pulls the marketplace clone,
    # rsyncs the cache, and deploys the convenience CLI from that clone.
    "skills/update/SKILL.md",
    # Bootstrap fallback: a cache that predates the runtime bundle has no
    # runtime/scripts/canopy-setup.sh yet; the marketplace clone always does.
    "commands/setup.md",
    # video-engine is the ONE documented dev-checkout exception — Remotion's
    # node_modules is too heavy to bundle per plugin version, so local render
    # resolves a dev checkout where /canopy:setup ran `npm ci`.
    "skills/ddd-ace-render/SKILL.md",
    "skills/ddd-timing-eval/SKILL.md",
    # Diagnostics: doctor inspects the update channel and dev checkouts to
    # report on them — reading their state is its job, not a runtime dep.
    "skills/canopy-doctor/SKILL.md",
}


def _md_files():
    return sorted(PLUGIN.rglob("*.md"))


def test_no_checkout_or_marketplace_refs_in_plugin_markdown():
    violations: list[str] = []
    for path in _md_files():
        rel = str(path.relative_to(PLUGIN))
        if rel in ALLOWED:
            continue
        text = path.read_text()
        for lineno, line in enumerate(text.splitlines(), 1):
            for pattern in BANNED:
                if pattern.search(line):
                    violations.append(f"{rel}:{lineno}: {line.strip()[:120]}")
    assert not violations, (
        "Plugin markdown must resolve the canopy runtime via "
        "scripts/canopy-runtime.sh (see docs/architecture/plugin-runtime.md), "
        "not reference checkouts/marketplace clones directly:\n"
        + "\n".join(violations)
    )


def test_allowlist_entries_exist():
    """A stale allowlist silently widens the ban's blind spots."""
    for rel in ALLOWED:
        assert (PLUGIN / rel).is_file(), f"ALLOWED entry no longer exists: {rel}"


def test_resolver_script_ships_in_plugin():
    resolver = PLUGIN / "scripts" / "canopy-runtime.sh"
    assert resolver.is_file()
    text = resolver.read_text()
    # The ladder's production tier must be the in-cache bundle.
    assert "runtime" in text and "marketplaces/canopy" in text


def test_runtime_manifest_paths_exist():
    manifest = json.loads((PLUGIN / ".claude-plugin" / "runtime.json").read_text())
    assert manifest.get("dest") == "runtime"
    for rel in manifest["paths"]:
        assert (REPO / rel).exists(), f"runtime.json path missing in repo: {rel}"
    # The runtime bundle must carry what skills execute.
    assert "src" in manifest["paths"]
    assert "scripts" in manifest["paths"]
    assert "pyproject.toml" in manifest["paths"]


def _pyproject_path_deps() -> list[str]:
    """Every [tool.uv.sources] `path = "..."` dep declared by the root pyproject.toml.

    Read with a regex rather than a TOML parser so this test has no import-time
    dependency on the runtime it is asserting about.
    """
    text = (REPO / "pyproject.toml").read_text()
    block = re.split(r"^\[tool\.uv\.sources\]\s*$", text, flags=re.M)
    if len(block) < 2:
        return []
    body = re.split(r"^\[", block[1], flags=re.M)[0]
    return re.findall(r'path\s*=\s*"([^"]+)"', body)


def test_runtime_manifest_covers_every_pyproject_path_dep():
    """A path dep outside the bundle makes the bundle unrunnable, invisibly.

    THE REGRESSION THIS PINS: a package such as packages/canopy_agent_factory wired as an
    editable path dep in the root pyproject.toml, which ships as the bundle's
    runtime/pyproject.toml, while "packages" is missing from runtime.json's paths.
    Every shape check still passed (pyproject.toml, src/orchestrator, scripts/ddd all
    present), so scripts/canopy-runtime.sh selected the bundle, and then every
    `uv run --project "$CANOPY_ROOT"` died with

        error: Distribution not found at: file:///.../runtime/packages/canopy_agent_factory

    That took out all of ada's bin/* (publish, close, withdraw, session-review — the
    whole conduct enforcement layer), hal's bin/hal-verify-link and bin/hal-labs-review,
    and the 18 skills that run through the resolved project. test_runtime_manifest_paths_
    exist() only checks the converse (listed paths exist in the repo), so it passed too.
    """
    manifest = json.loads((PLUGIN / ".claude-plugin" / "runtime.json").read_text())
    listed = {str(p).strip("/") for p in manifest["paths"]}
    uncovered = [
        dep for dep in _pyproject_path_deps()
        # Covered if the dep itself, or any ancestor directory of it, is bundled.
        if not any(
            dep.strip("/") == entry or dep.strip("/").startswith(entry + "/")
            for entry in listed
        )
    ]
    assert not uncovered, (
        "pyproject.toml declares [tool.uv.sources] path deps that the runtime bundle "
        "does not carry, so `uv run --project <bundle>` will fail at resolve time. Add "
        "the containing directory to plugins/canopy/.claude-plugin/runtime.json paths:\n"
        + "\n".join(f"  {d}  (manifest paths: {sorted(listed)})" for d in uncovered)
    )


def test_resolver_skips_a_bundle_missing_its_path_deps():
    """The resolver must not hand back a runtime that cannot resolve.

    Belt to the manifest's braces: if a future path dep lands un-bundled anyway, the
    ladder should fall through to the next candidate (the marketplace clone) rather
    than select a cache bundle whose `uv run` dies opaquely.
    """
    resolver = (PLUGIN / "scripts" / "canopy-runtime.sh").read_text()
    assert "_path_deps_ok" in resolver
    assert "tool\\.uv\\.sources" in resolver or "tool.uv.sources" in resolver


def _fake_plugin(root: Path) -> Path:
    plugin = root / "canopy" / "1.2.3"
    runtime = plugin / "runtime"
    for d in ("src/orchestrator", "scripts/ddd"):
        (runtime / d).mkdir(parents=True)
    (runtime / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    (plugin / "scripts").mkdir()
    (plugin / "scripts" / "canopy-runtime.sh").write_text(
        (PLUGIN / "scripts" / "canopy-runtime.sh").read_text())
    return plugin


def test_a_runtime_this_user_cannot_write_is_resolved_to_a_private_copy(tmp_path):
    """A cloud turn run as its agent's own Linux user has the plugins read-only, and
    `uv run --project` must write uv.lock, .venv and egg-info into the project."""
    import os
    import subprocess

    if os.geteuid() == 0:
        import pytest

        pytest.skip("root can write anywhere")
    plugin = _fake_plugin(tmp_path)
    runtime = plugin / "runtime"
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path / "home")}

    def resolve() -> Path:
        out = subprocess.run(["bash", str(plugin / "scripts" / "canopy-runtime.sh")], env=env,
                             capture_output=True, text=True, check=True)
        return Path(out.stdout.strip())

    assert resolve() == runtime  # writable: used where it is
    dirs = [runtime, *(p for p in runtime.rglob("*") if p.is_dir())]
    for d in dirs:
        d.chmod(0o555)
    try:
        copy = resolve()
        assert copy.is_relative_to(tmp_path / "home" / ".cache" / "canopy" / "runtime")
        assert (copy / "pyproject.toml").read_text() == (runtime / "pyproject.toml").read_text()
        (copy / "uv.lock").write_text("mine")
        (copy / "src" / "x.egg-info").mkdir()
        assert resolve() == copy and (copy / "uv.lock").exists()  # made once, then reused
        assert [p.name for p in copy.parent.iterdir()] == [copy.name]  # no half-made copy left
    finally:
        for d in dirs:
            d.chmod(0o755)
