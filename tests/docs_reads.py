"""Which test files open a shipped page, seen as they run (Python's audit hook), not guessed from their text.

tests/conftest.py registers this as a plugin. A test file that opens a page and is not in
`docs_tests.txt` fails, in CI and anywhere else, so the list scripts/test-docs.sh runs stays complete.
A page read once for several files, as a module is imported or by a shared fixture, counts for each of them.
Not seen: a page opened by a program or forked process the test starts, unless the command names the page; and
a page a `functools.cache` holds, for any test file but the first to ask.
"""
import ast
import functools
import os
import sys
from importlib.util import resolve_name
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LIST = Path(__file__).with_name("docs_tests.txt")
_AT = str(ROOT) + os.sep

_running: str | None = None         # the test file being collected or run
_reads: dict[str, set[str]] = {}    # test file -> pages it opened, until reported
_at_import: dict[str, set[str]] = {}    # any other file of the repo -> pages opened while it was imported
_by_fixture: dict[object, set[str]] = {}    # fixture -> pages opened while it was set up
_fixtures: list = []                # the fixtures being set up


def listed() -> set[str]:
    """The test files the quick check runs."""
    lines = (line.partition("#")[0].strip() for line in LIST.read_text(encoding="utf-8").splitlines())
    return {line for line in lines if line}


def _ours(file: str) -> bool:
    """A module of this repo, not one of an environment inside it (.venv)."""
    return file.startswith(_AT) and file.endswith(".py") and not file.startswith(_AT + ".")


def _importing() -> set[str]:
    """The files of this repo whose import led to this call, other than the test file itself."""
    found, frame = set(), sys._getframe()
    while frame:
        if frame.f_code.co_name == "<module>" and _ours(frame.f_code.co_filename):
            found.add(frame.f_code.co_filename)
        frame = frame.f_back
    return found - {_AT + _running if _running else ""}


@functools.cache
def _imported_names(file: str) -> set[str]:
    """The modules `file` imports, at its top or inside a function. "from a import b" gives a and a.b."""
    package = ".".join(Path(file).relative_to(ROOT).parent.parts)
    names = set()
    for node in ast.walk(ast.parse(Path(file).read_bytes())):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            names |= {base, *(f"{base}.{alias.name}" for alias in node.names)}
    return names


def _pages(item) -> set[str]:
    """Every page behind this test: opened by its file, by a fixture it uses, or by a module it imports."""
    pages = _reads.pop(_running, set())
    for fixtures in item._fixtureinfo.name2fixturedefs.values():
        pages |= set().union(*(_by_fixture.get(fixture, set()) for fixture in fixtures))
    todo = [str(item.path), *(str(folder / "conftest.py") for folder in item.path.parents)] if _at_import else []
    seen = set()
    while todo:
        file = todo.pop()
        if file in seen or not _ours(file) or not os.path.isfile(file):
            continue
        seen.add(file)
        pages |= _at_import.get(file, set())
        todo += [getattr(sys.modules.get(name), "__file__", None) or "" for name in _imported_names(file)]
    return pages


def _note(path, cwd="") -> None:
    if isinstance(path, int) or path is None:
        return
    path = os.fsdecode(path)
    if not path.endswith(".md"):
        return
    path = os.path.realpath(os.path.join(cwd, path))
    if path.startswith(_AT):
        page = path[len(_AT):].replace(os.sep, "/")
        if "/" not in page or page.startswith(("docs/", "plugins/")):
            importing = _importing()
            for file in importing:
                _at_import.setdefault(file, set()).add(page)
            for fixture in _fixtures:
                _by_fixture.setdefault(fixture, set()).add(page)
            if not any(file.endswith("conftest.py") for file in importing):    # that one belongs to its folder
                _reads.setdefault(_running, set()).add(page)


def _hook(event, args) -> None:
    if event == "open":
        _note(args[0])
    elif event in ("subprocess.Popen", "os.system"):
        command, cwd = (args[1], os.fsdecode(args[2] or "")) if event == "subprocess.Popen" else (args[0], "")
        words = " ".join(map(os.fsdecode, [command] if isinstance(command, (str, bytes)) else command)).split()
        if words and os.path.basename(words[0]) != "git":   # its paths belong to the repo it is pointed at
            for word in words:
                _note(word.strip("'\"();"), cwd)


sys.addaudithook(_hook)


def _now(path) -> None:
    global _running
    _running = Path(path).relative_to(ROOT).as_posix()


def pytest_collectstart(collector):
    if isinstance(collector, pytest.Module):
        _now(collector.path)


@pytest.hookimpl(wrapper=True)
def pytest_fixture_setup(fixturedef):
    _fixtures.append(fixturedef)
    try:
        return (yield)
    finally:
        _fixtures.pop()


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    _now(item.path)


@pytest.hookimpl(trylast=True)
def pytest_runtest_teardown(item):
    pages = _pages(item)
    if pages and _running not in listed():
        pytest.fail(f"{_running} reads {', '.join(sorted(pages)[:3])}{' and more' if len(pages) > 3 else ''}, and is not in "
                    "tests/docs_tests.txt. Add it there, so scripts/test-docs.sh runs it before a docs change is pushed.",
                    pytrace=False)
