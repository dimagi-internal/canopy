"""A pytest plugin that records where a suite's time goes, for `canopy test-audit profile`.

Standard library and pytest only, and in one file, because it runs inside the audited repo's own
environment: `PYTHONPATH=<this folder> CANOPY_PROFILE_OUT=<dir> pytest -p canopy_suite_profile ...`.
In CI, copy it to the repo root of a throwaway branch and pass the same two things.

Each process (each xdist worker) writes `<pid>.json`:
  phases:   [nodeid, setup|call|teardown, seconds, sql, requests, request seconds]
  fixtures: [file, name, scope, defined in, seconds, sql], one row per time a fixture was built
`sql` and `requests` count Django's queries and in-process test-client requests; 0 without Django.
"""
import json
import os
import time

import pytest

_now = time.perf_counter
#: Read at import: a repo's conftest may clear the environment before its tests run.
_out = os.environ.get("CANOPY_PROFILE_OUT")
_count = {"sql": 0, "req": 0, "req_s": 0.0}
_phases, _fixtures = [], []


def _count_django():
    try:
        from django.db.backends.utils import CursorWrapper
        from django.test.client import ClientHandler
    except Exception:  # no Django here: the times still stand
        return
    for name in ("execute", "executemany"):
        real = getattr(CursorWrapper, name)

        def counted(self, *args, _real=real, **kwargs):
            _count["sql"] += 1
            return _real(self, *args, **kwargs)
        setattr(CursorWrapper, name, counted)
    real_call = ClientHandler.__call__

    def request(self, *args, **kwargs):
        start = _now()
        try:
            return real_call(self, *args, **kwargs)
        finally:
            _count["req"] += 1
            _count["req_s"] += _now() - start
    ClientHandler.__call__ = request


def pytest_configure(config):
    global _out
    _out = getattr(config, "workerinput", {}).get("canopy_profile_out", _out)
    _count_django()


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node):  # xdist: a worker starts with whatever environment is left
    node.workerinput["canopy_profile_out"] = _out


def _phase(item, name):
    start, sql, req, req_s = _now(), _count["sql"], _count["req"], _count["req_s"]
    try:
        return (yield)
    finally:
        _phases.append([item.nodeid, name, round(_now() - start, 5), _count["sql"] - sql,
                        _count["req"] - req, round(_count["req_s"] - req_s, 5)])


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_setup(item):
    return (yield from _phase(item, "setup"))


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_call(item):
    return (yield from _phase(item, "call"))


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(item, nextitem):
    return (yield from _phase(item, "teardown"))


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_fixture_setup(fixturedef, request):
    # A fixture's own arguments are built before this hook, so its seconds are its own, except
    # for what it asks for with getfixturevalue().
    start, sql = _now(), _count["sql"]
    try:
        return (yield)
    finally:
        _fixtures.append([request.node.nodeid.split("::")[0] if request.scope == "function" else "",
                          fixturedef.argname, fixturedef.scope, fixturedef.baseid,
                          round(_now() - start, 5), _count["sql"] - sql])


def pytest_sessionfinish(session):
    if _out and (_phases or _fixtures):
        os.makedirs(_out, exist_ok=True)
        with open(os.path.join(_out, f"{os.getpid()}.json"), "w", encoding="utf-8") as f:
            json.dump({"phases": _phases, "fixtures": _fixtures}, f)
