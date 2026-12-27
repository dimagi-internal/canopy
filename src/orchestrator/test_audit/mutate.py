"""`canopy test-audit mutate`: plant small bugs in changed code and see whether its tests notice.

Line coverage says a line ran. Only this says a test would fail if the line were wrong. A bug no
test notices ("survived") is either a missing assertion or code whose answer nobody needs.

The bugs are the ones tests miss most often: a boundary moved by one step, a condition reversed,
`and` for `or`, a guard's early exit skipped, a returned answer replaced.
"""
from __future__ import annotations

import ast
import json
import os
import random
import re
import signal
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

_COMPARE = {
    ast.Lt: ("<", "<=", "boundary"), ast.LtE: ("<=", "<", "boundary"),
    ast.Gt: (">", ">=", "boundary"), ast.GtE: (">=", ">", "boundary"),
    ast.Eq: ("==", "!=", "condition"), ast.NotEq: ("!=", "==", "condition"),
    ast.In: ("in", "not in", "condition"), ast.NotIn: ("not in", "in", "condition"),
    ast.Is: ("is", "is not", "condition"), ast.IsNot: ("is not", "is", "condition"),
}


@dataclass(frozen=True)
class Mutant:
    line: int
    kind: str
    before: str
    after: str
    source: str  # the whole file with the bug in it

    @property
    def change(self) -> str:
        return f"{self.before} -> {self.after}"


def _offsets(source: str) -> list[int]:
    starts = [0]
    for line in source.encode().splitlines(keepends=True):
        starts.append(starts[-1] + len(line))
    return starts


def mutants(source: str, lines: set[int] | None = None) -> list[Mutant]:
    """Every bug we know how to plant in `source`, on `lines` (1-based) or anywhere."""
    raw, starts, out = source.encode(), _offsets(source), []

    def at(node, end=False):
        return (starts[node.end_lineno - 1] + node.end_col_offset if end
                else starts[node.lineno - 1] + node.col_offset)

    def plant(line, kind, start, stop, new):
        if lines is not None and line not in lines:
            return
        text = (raw[:start] + new.encode() + raw[stop:]).decode()
        try:
            ast.parse(text)
        except SyntaxError:
            return
        before = " ".join(raw[start:stop].decode().split())
        out.append(Mutant(line, kind, before, new, text))

    def between(left, right, old, new, kind):
        """Swap the operator written between two expressions."""
        start, stop = at(left, end=True), at(right)
        found = re.search(rf"(?<![\w=<>!]){re.escape(old)}(?![\w=])".encode().replace(rb"\ ", rb"\s+"), raw[start:stop])
        if found:
            plant(left.end_lineno, kind, start + found.start(), start + found.end(), new)

    tree = ast.parse(source)
    skip = set()
    for node in ast.walk(tree):  # a type hint, a decorator or an assert is not behaviour
        for name in ("annotation", "returns", "decorator_list"):
            part = getattr(node, name, None)
            for n in (part if isinstance(part, list) else [part]):
                if isinstance(n, ast.AST):
                    skip.update(map(id, ast.walk(n)))
        if isinstance(node, ast.Assert) or (isinstance(node, ast.If) and "TYPE_CHECKING" in ast.unparse(node.test)):
            skip.update(map(id, ast.walk(node)))
    for node in ast.walk(tree):
        if id(node) in skip:
            continue
        if isinstance(node, ast.Compare):
            left = node.left
            for op, right in zip(node.ops, node.comparators):
                old, new, kind = _COMPARE[type(op)]
                between(left, right, old, new, kind)
                left = right
        elif isinstance(node, ast.BoolOp):
            old, new = ("and", "or") if isinstance(node.op, ast.And) else ("or", "and")
            for left, right in zip(node.values, node.values[1:]):
                between(left, right, old, new, "condition")
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            plant(node.lineno, "condition", at(node), at(node.operand), "")
        elif isinstance(node, ast.If) and not node.orelse and len(node.body) == 1 \
                and isinstance(node.body[0], (ast.Return, ast.Raise, ast.Continue)):
            plant(node.lineno, "guard skipped", at(node.test), at(node.test, end=True), "False")
        elif isinstance(node, ast.Return) and node.value is not None:
            value = node.value
            if isinstance(value, ast.Constant) and isinstance(value.value, bool):
                plant(node.lineno, "answer", at(value), at(value, end=True), str(not value.value))
            elif not (isinstance(value, ast.Constant) and value.value is None):
                plant(node.lineno, "answer", at(value), at(value, end=True), "None")
    return out


def changed_lines(repo: Path, base: str) -> dict[str, set[int]]:
    """{file: lines this branch wrote}, for Python files that are not tests or migrations."""
    diff = subprocess.run(["git", "diff", "--unified=0", "--no-color", f"{base}...HEAD", "--", "*.py"],
                          cwd=repo, capture_output=True, text=True, check=True).stdout
    found: dict[str, set[int]] = {}
    current = None
    for line in diff.splitlines():
        if line.startswith("+++ "):
            name = line[6:] if line.startswith("+++ b/") else ""
            parts = Path(name).parts
            is_code = name and not (set(parts) & {"tests", "test", "migrations"}
                                    or parts[-1].startswith("test_") or parts[-1] == "conftest.py")
            current = found.setdefault(name, set()) if is_code else None
        elif line.startswith("@@") and current is not None:
            start, _, count = re.search(r"\+(\d+)(,(\d+))?", line).groups()
            current.update(range(int(start), int(start) + int(count or 1)))
    return {f: lines for f, lines in found.items() if lines}


def sample(found: list[tuple[str, Mutant]], limit: int, seed: int = 0) -> list[tuple[str, Mutant]]:
    """At most `limit`, spread over the files; the same ones for the same seed."""
    if len(found) <= limit:
        return found
    order = random.Random(seed).sample(range(len(found)), limit)
    return [found[i] for i in sorted(order)]


def tests_of(repo: Path, file: str) -> list[str]:
    """The test files that name `file`'s module (`pkg.mod`, or `from pkg import mod`)."""
    path = Path(file)
    pkg, mod = re.escape(path.parent.name), re.escape(path.stem)
    named = re.compile(rf"\b{pkg}\.{mod}\b|\b{pkg} import [^\n]*\b{mod}\b|\b{pkg} import \([^)]*\b{mod}\b"
                       if pkg and pkg != "src" else rf"\b(?:import|from) {mod}\b")
    listed = subprocess.run(["git", "ls-files", "*test_*.py"], cwd=repo, capture_output=True, text=True).stdout.split("\n")
    return [t for t in listed if t and Path(t).name.startswith("test_")
            and named.search((repo / t).read_text(encoding="utf-8", errors="replace"))]


def _passes(command: list[str], repo: Path, timeout: float) -> bool:
    # No .pyc: Python tells an old one by the second it was written, and two bugs can share a second.
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    try:
        return subprocess.run(command, cwd=repo, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              stdin=subprocess.DEVNULL, timeout=timeout, env=env).returncode == 0
    except subprocess.TimeoutExpired:
        return False  # the bug made it hang, which a test run does notice


def _note(repo: Path) -> Path:
    """Where the planted bug and the file it replaced are kept while a bug is in place (this checkout's git folder)."""
    git = subprocess.run(["git", "rev-parse", "--absolute-git-dir"], cwd=repo, capture_output=True, text=True).stdout.strip()
    return (Path(git) if git else repo) / "canopy-planted-bug.json"


def put_back(repo: Path) -> str:
    """Undo the bug a killed run left behind and return its file, or "". A file changed since is left alone."""
    note = _note(repo)
    if not note.is_file():
        return ""
    try:
        left = json.loads(note.read_text(encoding="utf-8"))
    except ValueError:      # killed while writing the note, which is before the bug is planted
        left = None
    undone = ""
    if left and (path := Path(left["path"])).is_file() and path.read_bytes() == left["planted"].encode():
        path.write_bytes(left["original"].encode())
        undone = str(path)
    note.unlink()
    return undone


@contextmanager
def _stopped_like_ctrl_c():
    """A time limit ends a command with SIGTERM, which skips every `finally`. Make it unwind instead."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def stop(number, _frame):
        raise SystemExit(128 + number)

    signals = [getattr(signal, name) for name in ("SIGTERM", "SIGHUP") if hasattr(signal, name)]
    before = {s: signal.signal(s, stop) for s in signals}
    try:
        yield
    finally:
        for s, handler in before.items():
            signal.signal(s, handler)


def run(repo: Path, chosen: list[tuple[str, Mutant]], command: list[str], report=lambda *_: None,
        wider: list[str] | None = None) -> dict:
    """Plant each bug in turn, run `command`, put the file back. Refuses a command that already fails.

    `wider` is a second, slower command for the bugs the first one missed: a test that goes through a page
    or an API never names the module it checks, so `{tests}` alone calls a caught bug a gap."""
    commands, limits = {}, {}
    for file in dict.fromkeys(f for f, _ in chosen):
        tests = tests_of(repo, file) if "{tests}" in command else []
        if "{tests}" in command and not tests:
            raise RuntimeError(f"no test file names {file}: say which tests should notice a bug in it")
        commands[file] = [w for word in command for w in (tests if word == "{tests}" else [word])]
        start = time.monotonic()
        if not _passes(commands[file], repo, 3600):
            raise RuntimeError(f"the tests for {file} fail before any bug is planted")
        limits[file] = max(30.0, 4 * (time.monotonic() - start))
    survived, caught, wide_limit, note = [], 0, None, _note(repo)
    for file, mutant in chosen:
        path = repo / file
        original = path.read_bytes()

        def lives(command, limit):
            with _stopped_like_ctrl_c():
                try:
                    note.write_text(json.dumps({"path": str(path.resolve()), "original": original.decode(),
                                                "planted": mutant.source}), encoding="utf-8")
                    path.write_bytes(mutant.source.encode())
                    return _passes(command, repo, limit)
                finally:
                    path.write_bytes(original)
                    note.unlink(missing_ok=True)

        alive = lives(commands[file], limits[file])
        if alive and wider:
            if wide_limit is None:
                start = time.monotonic()
                if not _passes(wider, repo, 3600):
                    raise RuntimeError("the wider tests fail before any bug is planted")
                wide_limit = max(30.0, 4 * (time.monotonic() - start))
            alive = lives(wider, wide_limit)
        report(file, mutant, alive)
        if alive:
            survived.append({"file": file, "line": mutant.line, "kind": mutant.kind, "change": mutant.change})
        else:
            caught += 1
    return {"planted": len(chosen), "caught": caught, "survived": survived}
