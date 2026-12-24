"""`.docs-ignore`: the one place check_refs.py and find_history.py are told what is not a defect.

Unit tests for the parser and both scripts' use of it, plus a run of both scripts on the
repo's own docs: no broken reference, no history, and no ignore entry nothing matches.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "plugins" / "canopy" / "skills" / "doc-regeneration" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import docs_ignore  # noqa: E402

# Every page an agent or a person reads as documentation: the root pages, everything under docs/,
# and the fleet process docs agents read at runtime.
def _procedure_docs():
    root = ROOT / "plugins" / "canopy"
    return sorted(
        p.relative_to(ROOT).as_posix()
        for pat in ("skills/*/SKILL.md", "agents/*.md", "commands/*.md")
        for p in root.glob(pat)
    )


PAGES = ["CLAUDE.md", "README.md", "CONTRIBUTING.md", *sorted(
    p.relative_to(ROOT).as_posix()
    for pat in ("docs/**/*.md", "plugins/canopy/agent-core/*.md")
    for p in ROOT.glob(pat)
)]


def _run(script: str, *args: str, cwd: Path = ROOT):
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPTS / script), *args], cwd=cwd, capture_output=True, text=True
    )


def test_every_entry_needs_a_tool_a_pattern_and_a_reason():
    for bad in ("check_refs foo/bar.md", "check_refs foo/bar.md  #", "check_ref foo  # why", "find_hist d.md  # why",
                "check_refs  # why", "capability.yaml  #"):
        with pytest.raises(docs_ignore.IgnoreError):
            docs_ignore.parse(bad)
    ok = docs_ignore.parse("# comment\n\ncheck_refs a/b.md  # other repo\nfind_history d.md::2026-01-01  # record\n")
    assert [(r.tool, r.doc_glob, r.pattern, r.reason) for r in ok.rules] == [
        ("check_refs", "*", "a/b.md", "other repo"),
        ("find_history", "d.md", "2026-01-01", "record"),
    ]


def test_the_repo_form_is_a_check_refs_token_where_only_star_is_a_wildcard():
    """canopy-web's `.docs-ignore` is `token  # reason`, read by its own docs test too."""
    ign = docs_ignore.parse(
        "# header\ncapability.yaml  # each capability's own repo\nconnect_labs/*  # another repo\n"
        "a[b].py  # brackets are literal\ncheck_refs docs/x.md  # the tool form still works\n"
    )
    assert [(r.tool, r.doc_glob, r.pattern, r.star_only) for r in ign.rules] == [
        ("check_refs", "*", "capability.yaml", True),
        ("check_refs", "*", "connect_labs/*", True),
        ("check_refs", "*", "a[b].py", True),
        ("check_refs", "*", "docs/x.md", False),
    ]
    assert ign.ref("docs/any.md", "capability.yaml") and ign.ref("CLAUDE.md", "connect_labs/x/y.py")
    assert ign.ref("d.md", "a[b].py") and not ign.ref("d.md", "ab.py")
    assert not ign.history("d.md", "capability.yaml")  # the repo form is check_refs only
    # The repo's own test polices its stale entries; check_refs does not report them.
    assert [r.pattern for r in ign.unused("check_refs")] == ["docs/x.md"]


def test_matching_scopes_to_doc_and_counts_hits():
    ign = docs_ignore.parse("check_refs docs/a.md::dist/*  # build output\nfind_history d.md  # record\n")
    assert ign.ref("docs/a.md", "dist/app.js") and not ign.ref("docs/b.md", "dist/app.js")
    assert ign.history("d.md", "anything 2026-01-01") and not ign.history("e.md", "x")
    assert ign.unused("check_refs") == [] and ign.unused("find_history") == []
    assert [r.pattern for r in docs_ignore.parse("check_refs x  # r\n").unused("check_refs")] == ["x"]


def test_both_scripts_read_the_ignore_file(tmp_path):
    (tmp_path / "docs").mkdir()
    doc = tmp_path / "docs" / "a.md"
    doc.write_text("See `other/repo/file.py` and docs/runs/2026-10-06-x.\nFixed in PR 12 on 2026-01-02.\n")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    assert _run("check_refs.py", "--root", str(tmp_path), str(doc)).returncode == 0  # not rooted here: not a ref
    doc.write_text("See `docs/gone.md`.\nFixed in PR 12 on 2026-01-02.\n")
    assert _run("check_refs.py", "--root", str(tmp_path), str(doc)).returncode == 1
    assert _run("find_history.py", "--root", str(tmp_path), str(doc)).returncode == 1
    (tmp_path / ".docs-ignore").write_text(
        "check_refs docs/gone.md  # another repo's file\nfind_history docs/a.md::PR 12  # a recorded decision\n"
    )
    r = _run("check_refs.py", "--root", str(tmp_path), str(doc))
    assert r.returncode == 0 and "ignored 1" in r.stdout, r.stdout
    r = _run("find_history.py", "--root", str(tmp_path), str(doc))
    assert r.returncode == 0 and "ignored 1" in r.stdout, r.stdout
    # --no-ignore shows the truth again
    assert _run("check_refs.py", "--no-ignore", "--root", str(tmp_path), str(doc)).returncode == 1
    assert _run("find_history.py", "--no-ignore", "--root", str(tmp_path), str(doc)).returncode == 1


def test_scripts_run_on_a_repo_form_ignore_file(tmp_path):
    (tmp_path / "docs").mkdir()
    doc = tmp_path / "docs" / "a.md"
    doc.write_text("See `.canopy/jobs.yaml` in the agent's repo.\nFixed in PR 12 on 2026-01-02.\n")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".canopy").mkdir()
    (tmp_path / ".canopy" / "x.md").write_text("x\n")
    (tmp_path / ".docs-ignore").write_text(".canopy/jobs.yaml  # a file in an agent's own repository\n")
    r = _run("check_refs.py", "--root", str(tmp_path), str(doc))
    assert r.returncode == 0 and "ignored 1" in r.stdout, r.stdout + r.stderr
    r = _run("find_history.py", "--root", str(tmp_path), str(doc))
    assert r.returncode == 1 and "Traceback" not in r.stderr, r.stdout + r.stderr


def test_gits_own_files_are_not_references_in_a_worktree(tmp_path):
    (tmp_path / ".git").write_text("gitdir: /elsewhere\n")     # what a worktree has
    doc = tmp_path / "a.md"
    doc.write_text("Never put a token in `.git/config`.\n")
    r = _run("check_refs.py", "--root", str(tmp_path), str(doc))
    assert r.returncode == 0, r.stdout


def test_dated_slug_of_a_file_is_not_history(tmp_path):
    doc = tmp_path / "a.md"
    doc.write_text("The run is `docs/runs/2026-10-06-caller-brain` and 2026-10-06-caller-brain.md.\n")
    assert _run("find_history.py", str(doc)).returncode == 0


@pytest.mark.advisory
def test_repo_docs_are_clean_and_the_ignore_file_has_no_stale_entry():
    refs = _run("check_refs.py", *PAGES)
    assert refs.returncode == 0 and "UNUSED" not in refs.stdout, refs.stdout
    hist = _run("find_history.py", *PAGES, *_procedure_docs())
    assert hist.returncode == 0 and "UNUSED" not in hist.stdout, hist.stdout


@pytest.mark.advisory
def test_no_history_docs_exist():
    """Specs, plans and changelogs are history: git keeps them, the working tree does not."""
    for gone in ("docs/superpowers", "docs/plans", "docs/archive", "CHANGELOG.md"):
        assert not (ROOT / gone).exists(), f"{gone} is history; delete it (git keeps it)"


@pytest.mark.advisory
def test_the_page_list_covers_every_doc():
    assert {"README.md", "docs/documentation.md", "docs/architecture/modules.md",
            "plugins/canopy/agent-core/turn.md", "plugins/canopy/agent-core/using-canopy.md"} <= set(PAGES)


@pytest.mark.advisory
def test_plugin_skills_agents_and_commands_carry_no_history():
    """The procedure docs agents load (skills, agents, commands) hold current state too."""
    pages = _procedure_docs()
    assert pages
    hist = _run("find_history.py", *pages)
    assert hist.returncode == 0, hist.stdout
