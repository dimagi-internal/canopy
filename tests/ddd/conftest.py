"""Shared fixtures for the DDD tests."""
import copy
import functools

import pytest


@pytest.fixture
def demo_objective(monkeypatch):
    """Run under the DEMO objective without a config saying so.

    The loop's default objective is ``product``. Replays of runs recorded when
    ``demo`` was the default (and that test the demo loop's termination rules)
    opt in with ``pytestmark = pytest.mark.usefixtures("demo_objective")``,
    which makes a bare ``LoopConfig()`` and a config without ``loop.objective``
    mean ``demo`` again. An explicit objective still wins."""
    from scripts.ddd import loop_config as lc

    orig_cls, orig_parse = lc.LoopConfig, lc.parse
    monkeypatch.setattr(lc, "LoopConfig", functools.partial(orig_cls, objective="demo"))

    def parse(data=None):
        d = copy.deepcopy(data) if isinstance(data, dict) else {}
        loop = d.get("loop") if isinstance(d.get("loop"), dict) else {}
        d["loop"] = {"objective": "demo", **loop}
        return orig_parse(d)

    monkeypatch.setattr(lc, "parse", parse)


@pytest.fixture
def pinned_write_workspace(monkeypatch):
    """A DDD write with its workspace configured, and the post-write read-back
    stubbed — for tests about WHAT a write sends, not where it lands (that is
    tests/ddd/test_write_guards.py). Returns the workspace slug."""
    from scripts.ddd import auth

    monkeypatch.setenv("CANOPY_WEB_WORKSPACE", "connect")
    monkeypatch.setattr(auth._cw, "confirm_landed", lambda *a, **k: {})
    return "connect"
