"""An app's folder, as canopy publishes it: the manifest with its parts put in, and the bundle's files.

    manifest.json     the app (canopy-web GET /api/workspace-apps/<ws>/<key>/guide says what goes in it)
    pages/<slug>.jsx  a JSX page's code (.tsx too)
    shared.jsx        code every JSX page uses by name
    fixtures.json     the sample records of its test copy
    scenarios.json    the checks a version must pass
    bundle/           the files its bundle pages are made of; without it, every other file beside the manifest

A part the manifest already carries is left as it is. canopy-web's Customize page reads a folder the same way
(`frontend/src/workspaceApps/versionFiles.ts`), and canopy-web alone decides whether the result is an app.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path


class FolderError(Exception):
    """The folder cannot be read as an app; the message says what to change."""


@dataclass
class AppFolder:
    root: Path
    manifest: dict
    files: dict[str, bytes] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        return str(self.manifest.get("key") or "")

    @property
    def digest(self) -> str:
        """One hash of everything that would be published."""
        shas = sorted((p, hashlib.sha256(b).hexdigest()) for p, b in self.files.items())
        return hashlib.sha256(json.dumps([self.manifest, shas], sort_keys=True).encode()).hexdigest()


def _json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise FolderError(f"{path} is not valid JSON: {exc}") from None


def _hidden(rel: Path) -> bool:
    return any(part.startswith(".") for part in rel.parts)


def _bundle_files(root: Path, bundle: Path | None, used: set[Path]) -> dict[str, bytes]:
    base = bundle or (root / "bundle" if (root / "bundle").is_dir() else root)
    if not base.is_dir():
        raise FolderError(f"{base} is not a folder of bundle files")
    out: dict[str, bytes] = {}
    for path in sorted(p for p in base.rglob("*") if p.is_file()):
        rel = path.relative_to(base)
        if _hidden(rel) or path in used:
            continue
        # A link out of the folder would publish a file nobody meant to: a bundle's files are readable by address.
        if not path.resolve().is_relative_to(base.resolve()):
            raise FolderError(f"{path} links to a file outside {base}: copy it in, or take it out")
        out[rel.as_posix()] = path.read_bytes()
    return out


def load(path: Path, bundle: Path | None = None) -> AppFolder:
    root = path.expanduser().resolve()
    main = root / "manifest.json" if root.is_dir() else root
    root = main.parent
    if not main.is_file():
        raise FolderError(f"no manifest.json in {root}: name the folder that holds the app's manifest")
    m = _json(main)
    if not isinstance(m, dict):
        raise FolderError(f"{main} is not an app's manifest (a JSON object)")
    out, used = AppFolder(root, m), {main}
    pages = [p for p in m.get("pages") or [] if isinstance(p, dict)]
    for page in pages:
        if page.get("kind", "jsx") != "jsx":
            continue
        code = next((f for ext in ("jsx", "tsx") if (f := root / "pages" / f"{page.get('slug')}.{ext}").is_file()), None)
        if code is None:
            continue
        used.add(code)
        if page.get("code"):
            out.notes.append(f"{code.relative_to(root)} is not used: the manifest carries that page's code itself")
        else:
            page["code"] = code.read_text(encoding="utf-8")
    for name, part in (("shared.jsx", "shared"), ("fixtures.json", "fixtures"), ("scenarios.json", "scenarios")):
        file = root / name
        if not file.is_file():
            continue
        used.add(file)
        if part in m:
            out.notes.append(f"{name} is not used: the manifest carries `{part}` itself")
        else:
            m[part] = file.read_text(encoding="utf-8") if name.endswith(".jsx") else _json(file)
    for extra in sorted((root / "pages").glob("*.[jt]sx")) if (root / "pages").is_dir() else []:
        if extra not in used:
            out.notes.append(f"{extra.relative_to(root)} is not used: the manifest has no page '{extra.stem}'")
            used.add(extra)
    if any(p.get("kind") == "bundle" for p in pages):
        out.files = _bundle_files(root, bundle.expanduser().resolve() if bundle else None, used)
    elif bundle:
        raise FolderError("the manifest has no bundle page, so there is nothing for --bundle to hold")
    return out
