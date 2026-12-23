"""The vendored stored-agent helpers: orchestrator/agent_definition.py is canopy-web's
`sdk/python/src/canopy_sdk/agent_definition.py`, copied unchanged. Change it there first.

`manifest_root` must equal canopy-web's `canopy_sdk.agent_definition.manifest_root` byte for
byte: canopy recomputes a revision's root from its commit's tree and must agree with the root canopy-web
sends. The canonical form is pinned here as a literal, not re-derived.
"""
from __future__ import annotations

import hashlib

from orchestrator.agent_definition import (canonical_manifest, check_tree, generated_paths,
                                           manifest_entry, manifest_root)

A = b"# helper\n"
B = b"#!/bin/sh\n"


def test_canonical_serialization_is_pinned():
    tree = {
        "bin/helper-email": {"sha256": hashlib.sha256(B).hexdigest(), "size": len(B),
                             "executable": True},
        "CLAUDE.md": {"sha256": hashlib.sha256(A).hexdigest(), "size": len(A),
                      "executable": False},
    }
    expected = (
        '[{"executable":false,"path":"CLAUDE.md","sha256":"'
        + hashlib.sha256(A).hexdigest() + '","size":9},'
        '{"executable":true,"path":"bin/helper-email","sha256":"'
        + hashlib.sha256(B).hexdigest() + '","size":10}]'
    ).encode()
    assert canonical_manifest(tree) == expected
    assert manifest_root(tree) == hashlib.sha256(expected).hexdigest()
    # Entries in any order, as a list, give the same root as the tree form.
    entries = [manifest_entry("bin/helper-email", B, True), manifest_entry("CLAUDE.md", A)]
    assert manifest_root(entries) == manifest_root(tree)
    # The SDK must produce this exact root for these two files (shared test vector).
    assert manifest_root(tree) == "b90fd0b7d22806c3d6402f4996bb0b1bcd2a1978b40769aefca00be68b1b97d4"


def test_root_is_sorted_by_path_and_empty_tree():
    assert canonical_manifest({}) == b"[]"
    assert manifest_root([]) == hashlib.sha256(b"[]").hexdigest()


def _codes(*files):
    return {p.path: p.code for p in check_tree(
        [{"path": path, "content": content} for path, content in files], slug="helper")}


def test_the_policy_takes_what_a_repository_may_hold():
    assert _codes(("CLAUDE.md", "x"), ("bin/_env.py", "x"), ("hooks/hooks.json", "{}"),
                  (".mcp.json", "{}"), ("agents/a.md", "x"), ("a.png", b"\x89\x00\xff"),
                  (".claude-plugin/plugin.json", '{"mcpServers": {}}')) == {}


def test_the_policy_refuses():
    assert generated_paths("helper") == {".claude-plugin/marketplace.json", "bin/helper-email"}
    assert _codes(("../x", "x"), ("a/.GIT/config", "x"), (".gitmodules", "x"),
                  ("bin/helper-email", "x"), ("persona.md", "token: ghp_" + "a" * 40),
                  (".claude/settings.json", '{"disableAllHooks": true}')) == {
        "../x": "bad_path", "a/.GIT/config": "bad_path", ".gitmodules": "not_editable",
        "bin/helper-email": "server_generated", "persona.md": "secret",
        ".claude/settings.json": "guard_rails"}
