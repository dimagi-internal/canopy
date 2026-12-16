#!/usr/bin/env python3
"""Check that the code references in markdown docs still resolve.

Scans every inline backticked token (fenced code blocks are skipped) and every
relative markdown link target in the given files, and resolves the ones that
look like references to the repo:

  path                    apps/x/y.py, docs/a.md, apps/mcp/ — relative to the
                          repo root, then to the doc's own directory; a bare
                          filename (generated.ts) is found anywhere in the repo
  path::symbol            config/views.py::flat_artifact_gone — the file exists
                          and defines the symbol (Class.method checks the last part)
  path/mod.func           apps/agents/access.decide — module file apps/agents/
                          access.py or access/__init__.py defines `func`
  pkg.mod.func            apps.agents.access.decide — same, when the first
                          segment is a top-level directory of the repo
  [text](target)          a relative link target must exist beside the doc or
                          from the repo root

A path written relative to a package root (harness/ledger.py::append_transcript
for apps/harness/ledger.py, pages/work/Page.tsx for frontend/src/pages/...,
local_apps.services.menu_offers, canopy_sdk.site::SITE_FACTS) resolves by suffix
against `git ls-files`: some tracked file ends with it. When several do, the
reference holds if any of them defines the symbol. A dotted token rooted at a
top-level directory that names no module at all (an event name like
runner.fleet.scaled) is fine when the code spells it out as a literal; else it
prints as UNRESOLVED-DOTTED, which is not counted as broken. One whose first two
segments are a real package directory (apps.agents.gone.func) is still MISSING.

Tokens with placeholders (< > * { } … $), spaces, URLs and absolute paths are
skipped, as are `word::symbol` tokens with no path shape, slash tokens not rooted in this repo (routes like agents/new,
migration labels like contacts/0022) unless a repo file ends with them, and bare
filenames found nowhere in the repo (usually runtime files). Prints one MISSING / SYMBOL line per broken reference and a
"checked N, broken M" summary. Exit 1 if anything is broken.

    python3 check_refs.py [--root DIR] [--ignore-file PATH | --no-ignore] FILE.md [FILE.md ...]

References that are not this repo's (another repo's file, build output, an event
name) are listed once, with a reason, in `.docs-ignore` at the repo root; see
docs_ignore.py. `--no-ignore` shows everything. Entries nothing matched print
as UNUSED.

Stdlib only.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import docs_ignore  # noqa: E402

EXTENSIONS = {
    "py", "md", "ts", "tsx", "js", "jsx", "mjs", "cjs", "json", "yaml", "yml",
    "toml", "sh", "txt", "html", "css", "cfg", "ini", "lock", "sql", "rb", "go",
    "rs", "java", "kt", "swift", "astro", "vue", "svelte", "env", "tpl", "conf",
}
PLACEHOLDER = re.compile(r"[<>*{}$…]|\.\.\.")
INLINE_CODE = re.compile(r"(?<!`)`([^`\n]+)`(?!`)")
MD_LINK = re.compile(r"\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
IDENT = re.compile(r"^[A-Za-z_]\w*$")
TRAILING = ".,;:)"
SOFT = {"UNRESOLVED-DOTTED"}  # printed for a look, not counted as broken
# Claude Code's per-repo files, named in docs about any repo (an agent's, a worktree's);
# when this repo has none, the doc means the convention, not a file here.
CONVENTION = {".claude/settings.json", ".claude/settings.local.json", ".mcp.json"}


def repo_root(start: Path) -> Path:
    try:
        out = subprocess.run(
            ["git", "-C", str(start), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        return Path(out)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return start


def repo_files(root: Path) -> list[str]:
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "ls-files"],
            capture_output=True, text=True, check=True,
        ).stdout
        return out.splitlines()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return [str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()]


def defines(path: Path, symbol: str) -> bool:
    """True if `path` defines `symbol` (strict for Python, a word match otherwise)."""
    name = symbol.split(".")[-1]
    if not IDENT.match(name):
        return True  # not something we can grep for; don't guess
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    if path.suffix == ".py":
        n = re.escape(name)
        # def/class, `NAME = …`, `NAME: T = …`, and a tuple target `A, NAME = …`
        pat = (rf"^\s*(?:async\s+def|def|class)\s+{n}\b"
               rf"|^\s*(?:\w+\s*,\s*)*{n}\s*(?:,\s*\w+\s*)*(?::[^=\n]*)?=(?!=)")
        return re.search(pat, text, re.M) is not None
    return re.search(rf"\b{re.escape(name)}\b", text) is not None


def module_file(root: Path, module: str) -> Path | None:
    for cand in (root / f"{module}.py", root / module / "__init__.py"):
        if cand.is_file():
            return cand
    return None


MODULE_SUFFIXES = (".py", "/__init__.py", ".ts", ".tsx")


class Checker:
    def __init__(self, root: Path):
        self.root = root
        self.files = repo_files(root)
        self.basenames = {Path(f).name for f in self.files}
        self.top_dirs = {p.name for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")}
        self.dirs = {str(Path(f).parents[i]) for f in self.files for i in range(len(Path(f).parents) - 1)}
        self._suffix: dict[str, list[str]] = {}
        self._literal: dict[str, bool] = {}

    def by_suffix(self, rel: str) -> list[str]:
        """Tracked files that are `rel` or end with `/rel` (a path relative to a package root)."""
        rel = rel.strip("/")
        if rel not in self._suffix:
            tail = "/" + rel
            self._suffix[rel] = [f for f in self.files if f == rel or f.endswith(tail)]
        return self._suffix[rel]

    def dir_by_suffix(self, rel: str) -> bool:
        rel = rel.strip("/")
        return any(d == rel or d.endswith("/" + rel) for d in self.dirs)

    def modules(self, module: str) -> list[Path]:
        """Module files for `a/b/c`: at the repo root, else any tracked file ending with it.

        A one-segment module (`roles`) is only looked up at the root: any `roles.py`
        anywhere is too loose to judge a symbol by.
        """
        exact = module_file(self.root, module)
        if exact is not None:
            return [exact]
        if "/" not in module:
            return []
        return [self.root / f for suf in MODULE_SUFFIXES for f in self.by_suffix(module + suf)]

    def spelled_in_code(self, text: str) -> bool:
        """The code (not the docs) spells `text` out, quoted: an event name, a key."""
        if text not in self._literal:
            try:
                out = subprocess.run(
                    ["git", "-C", str(self.root), "grep", "-l", "-E",
                     "[\"'`]" + re.escape(text) + "[\"'`]", "--", ".", ":!*.md"],
                    capture_output=True, text=True,
                )
                self._literal[text] = bool(out.stdout.strip())
            except FileNotFoundError:
                self._literal[text] = False
        return self._literal[text]

    def exists(self, token: str, doc_dir: Path) -> bool:
        rel = token.rstrip("/")
        if (self.root / rel).exists() or (doc_dir / rel).exists():
            return True
        return "/" not in rel and rel in self.basenames

    def resolve_dotted(self, parts: list[str]) -> tuple[str, str] | None:
        """Resolve ['apps','agents','access','decide'] to a module (+ symbol).

        The whole token may itself be a module (apps.tokens.middleware). Else the
        longest prefix that is a module file must define the next part. Returns
        ('ok', ''), ('symbol', detail) or None when nothing is a module.
        """
        if self.modules("/".join(parts)):
            return ("ok", "")
        for cut in range(len(parts) - 1, 0, -1):
            mods = self.modules("/".join(parts[:cut]))
            if mods:
                if any(defines(m, parts[cut]) for m in mods):
                    return ("ok", "")
                return ("symbol", f"{parts[cut]} not defined in " + ", ".join(str(m.relative_to(self.root)) for m in mods))
        return None

    def rooted(self, first: str, doc_dir: Path) -> bool:
        """The token's first segment exists at the repo root or beside the doc."""
        return (self.root / first).exists() or (doc_dir / first).exists()

    def suffix_match(self, token: str) -> bool:
        tail = "/" + token.rstrip("/")
        return any(("/" + f).endswith(tail) for f in self.files)

    def check_link(self, target: str, doc: Path) -> tuple[str, str] | None:
        """A relative markdown link must resolve beside the doc (or from the root)."""
        if PLACEHOLDER.search(target) or target.startswith(("/", "~")):
            return None
        if (doc.parent / target).exists() or (self.root / target).exists():
            return ("ok", "")
        return ("MISSING", target)

    def check(self, token: str, doc: Path) -> tuple[str, str] | None:
        """Return None if not a reference; ('ok', '') or (KIND, detail) otherwise."""
        token = token.strip().rstrip(TRAILING)
        if not token or PLACEHOLDER.search(token) or "://" in token:
            return None
        if token.startswith(("/", "~", "-", "#", "@")):
            return None
        if token.startswith(".git/"):
            return None  # git's own files, never the repo's; in a worktree `.git` is a file
        if token in CONVENTION and not (self.root / token).exists():
            return None
        token = re.sub(r":\d+(-\d+)?$", "", token)  # path:123
        if ".md#" in token:
            token = token.split("#", 1)[0]
        path, sep, symbol = token.partition("::")
        # Only plain path characters: rules out MIME types, routes with :params,
        # OIDC subjects, CSS classes, shell, quoted strings.
        if not re.match(r"^[\w./-]+$", path) or (sep and not re.match(r"^[\w.]+$", symbol)):
            return None
        doc_dir = doc.parent
        first = path.split("/", 1)[0]
        last = path.rstrip("/").rsplit("/", 1)[-1]
        ext = last.rsplit(".", 1)[-1] if "." in last.lstrip(".") else ""

        if sep:
            if "/" not in path and not ext:
                return None  # `file::symbol`: a word, not a path
            if (self.root / path).exists() or (doc_dir / path).exists():
                target = self.root / path if (self.root / path).exists() else doc_dir / path
                if target.is_file() and not defines(target, symbol):
                    return ("SYMBOL", f"{symbol} not defined in {path}")
                return ("ok", "")
            if "/" not in path and ext not in EXTENSIONS:
                # pkg.mod::symbol, a dotted module
                parts = path.split(".")
                if not all(IDENT.match(p) for p in parts):
                    return None
                mods = self.modules("/".join(parts))
                if not mods:
                    return ("MISSING", path)
                if any(defines(m, symbol) for m in mods):
                    return ("ok", "")
                return ("SYMBOL", f"{symbol} not defined in " + ", ".join(str(m.relative_to(self.root)) for m in mods))
            cands = [self.root / f for f in self.by_suffix(path)]
            if not cands:
                if self.dir_by_suffix(path):
                    return ("ok", "")
                return ("MISSING", path)
            if any(c.is_file() and defines(c, symbol) for c in cands):
                return ("ok", "")
            return ("SYMBOL", f"{symbol} not defined in " + ", ".join(str(c.relative_to(self.root)) for c in cands))

        if "/" in path:
            if not self.rooted(first, doc_dir):
                # Not rooted in this repo: a route, a migration label, another
                # repo's file. Count it only if a repo file ends with it.
                if ext in EXTENSIONS and self.suffix_match(path):
                    return ("ok", "")
                # harness/ledger.append_transcript: a module path relative to a
                # package root, judged only when the module is found.
                if ext and ext not in EXTENSIONS and all(IDENT.match(p) for p in path.split("/")[:-1] + last.split(".")):
                    parts = path.rsplit("/", 1)[0].split("/") + last.split(".")
                    res = self.resolve_dotted(parts)
                    if res is not None:
                        if res[0] == "symbol":
                            return ("SYMBOL", res[1])
                        return ("ok", "")
                return None
            if self.exists(path, doc_dir) or module_file(self.root, path.rstrip("/")):
                return ("ok", "")
            # A loader-relative name (Django templates/contacts/x.html) that a
            # repo file ends with.
            if ext in EXTENSIONS and self.suffix_match(path):
                return ("ok", "")
            # apps/agents/access.decide → module apps/agents/access + symbol decide
            if ext and ext not in EXTENSIONS:
                parts = path.rsplit("/", 1)[0].split("/") + last.split(".")
                res = self.resolve_dotted(parts) if all(IDENT.match(p) for p in last.split(".")) else None
                if res is not None:
                    if res[0] == "symbol":
                        return ("SYMBOL", res[1])
                    return ("ok", "")
            return ("MISSING", path)

        if ext in EXTENSIONS:
            # A bare filename counts when it exists somewhere in the repo; one that
            # does not is usually a runtime file (ready.json), so it is skipped.
            return ("ok", "") if self.exists(path, doc_dir) else None

        # apps.agents.access.decide: only when rooted at a top-level repo dir
        parts = path.split(".")
        if len(parts) >= 3 and parts[0] in self.top_dirs and all(IDENT.match(p) for p in parts):
            res = self.resolve_dotted(parts)
            if res is None:
                # No module anywhere. A real package path (apps.agents.gone.f,
                # where apps/agents is a directory) is broken; anything else is
                # an event name or key, fine if the code spells it out.
                if (self.root / parts[0] / parts[1]).is_dir():
                    return ("MISSING", path)
                if self.spelled_in_code(path):
                    return ("ok", "")
                return ("UNRESOLVED-DOTTED", f"{path} names no module; an event name or key?")
            if res[0] == "symbol":
                return ("SYMBOL", res[1])
            return ("ok", "")
        return None


def tokens(text: str):
    """Yield (line_no, token, is_link) for inline code spans and relative link targets."""
    in_fence = False
    for n, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for m in INLINE_CODE.finditer(line):
            yield n, m.group(1), False
        for m in MD_LINK.finditer(line):
            target = m.group(1)
            if not target.startswith(("http:", "https:", "mailto:", "#")):
                target = target.split("#", 1)[0]
                if target:
                    yield n, target, True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("files", nargs="+", type=Path)
    ap.add_argument("--root", type=Path, help="repo root (default: git toplevel of the first file)")
    ap.add_argument("--ignore-file", type=Path, help="ignore file (default: <root>/.docs-ignore)")
    ap.add_argument("--no-ignore", action="store_true", help="report everything, ignore file or not")
    args = ap.parse_args(argv)

    root = (args.root or repo_root(args.files[0].resolve().parent)).resolve()
    checker = Checker(root)
    ign = docs_ignore.Ignores([], root) if args.no_ignore else docs_ignore.load(root, args.ignore_file)
    checked = broken = unresolved = 0
    for doc in args.files:
        doc = doc.resolve()
        try:
            text = doc.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"ERROR {doc}: {exc}", file=sys.stderr)
            broken += 1
            continue
        try:
            shown = doc.relative_to(root)
        except ValueError:
            shown = doc
        for line_no, tok, is_link in tokens(text):
            res = checker.check_link(tok, doc) if is_link else checker.check(tok, doc)
            if res is None:
                continue
            checked += 1
            kind, detail = res
            if kind != "ok":
                if ign.ref(ign.rel(doc), tok):
                    continue
                if kind in SOFT:
                    unresolved += 1
                else:
                    broken += 1
                print(f"{kind} {shown}:{line_no} `{tok}` — {detail}")
    print(f"checked {checked}, broken {broken}" + (f", unresolved {unresolved} (not counted)" if unresolved else ""))
    for line in docs_ignore.report(ign, "check_refs"):
        print(line)
    return 1 if broken else 0


if __name__ == "__main__":
    sys.exit(main())
