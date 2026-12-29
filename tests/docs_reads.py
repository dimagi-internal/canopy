"""Which test files open a shipped page, seen as they run (Python's audit hook), not guessed from their text.

tests/conftest.py takes the three hooks below. A test file that opens a page and is not in
`docs_tests.txt` fails, in CI and anywhere else, so the list scripts/test-docs.sh runs stays complete.
Not seen: a page opened by a program the test starts, unless the command names the page.
"""
import os
import sys
from pathlib import Path

import pytest

__all__ = ["pytest_collectstart", "pytest_runtest_setup", "pytest_runtest_teardown"]

ROOT = Path(__file__).resolve().parents[1]
LIST = Path(__file__).with_name("docs_tests.txt")
_AT = str(ROOT) + os.sep

_running: str | None = None         # the test file being collected or run
_reads: dict[str, set[str]] = {}    # test file -> pages it opened, until reported


def listed() -> set[str]:
    """The test files the quick check runs."""
    lines = (line.partition("#")[0].strip() for line in LIST.read_text(encoding="utf-8").splitlines())
    return {line for line in lines if line}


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
            _reads.setdefault(_running, set()).add(page)


def _hook(event, args) -> None:
    if _running is None:
        return
    if event == "open":
        _note(args[0])
    elif event == "subprocess.Popen":
        command, cwd = args[1], os.fsdecode(args[2] or "")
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


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    _now(item.path)


@pytest.hookimpl(trylast=True)
def pytest_runtest_teardown(item):
    pages = _reads.pop(_running, None)
    if pages and _running not in listed():
        pytest.fail(f"{_running} reads {', '.join(sorted(pages)[:3])}{' and more' if len(pages) > 3 else ''}, and is not in "
                    "tests/docs_tests.txt. Add it there, so scripts/test-docs.sh runs it before a docs change is pushed.",
                    pytrace=False)
