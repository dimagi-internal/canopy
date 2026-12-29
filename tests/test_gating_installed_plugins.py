"""The rails, run over every script the plugins on this machine ship (scripts/sweep_rails.py).

A change to the rails passed this suite, went live, refused a script agents run and hung on four more: only canopy's own
scripts were tried. CI has no other plugin, so it asks for the record that a machine with them leaves instead."""
import json
import os
import re
import sys
import time
from pathlib import Path

import pytest

from tests._speed import limit

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import sweep_rails  # noqa: E402


@pytest.fixture
def guard(monkeypatch):
    monkeypatch.setenv("CANOPY_PLUGIN_DIR", str(sweep_rails.PLUGIN))
    return sweep_rails.load_guard()


@pytest.fixture
def cache(tmp_path):
    """One agent's plugin: a script the rails refuse, one in each language that is fine, and a text."""
    scripts = tmp_path / "cache" / "ace" / "ace" / "1.0" / "bin"
    scripts.mkdir(parents=True)
    (scripts / "land").write_text("#!/usr/bin/env bash\nps aux\n")
    (scripts / "fine.sh").write_text("echo hello\n")
    (scripts / "fine").write_text("#!/usr/bin/env python3\nprint('hello')\n")
    (scripts / "notes.txt").write_text("ps aux\n")
    return tmp_path / "cache"


def test_the_sweep_sees_a_refused_script_and_a_slow_one(guard, cache, tmp_path):
    tried, found = sweep_rails.sweep(guard, cache, tmp_path)
    assert tried == 3 and len(found) == 1 and "/bin/land: " in found[0]
    assert len(sweep_rails.sweep(guard, cache, tmp_path, slow=-1)[1]) == 3


def test_a_rail_that_hangs_on_a_script_is_stopped_and_the_script_named(cache, tmp_path):
    class Hangs:
        """Backtracks for hours on one script, inside one call to the regex engine, as a rail once did."""
        @staticmethod
        def run(_repo, call):
            if "fine.sh" in call["tool_input"]["command"]:
                try:
                    re.match(r"(a+)+$", "a" * 60 + "b")
                except Exception:       # the rails let a script through when one of them breaks
                    pass
            return 0, "", ""

    began = time.monotonic()
    tried, found = sweep_rails.sweep(Hangs, cache, tmp_path, slow=0.3)
    assert time.monotonic() - began < limit(10) and tried == 3
    assert len(found) == 1 and "/bin/fine.sh: " in found[0] and "stopped after 0.3s" in found[0]


def test_python_without_a_first_line_is_tried_where_plugins_keep_what_agents_run(cache):
    plugin = cache / "ace" / "ace"
    for name in ("1.0/bin/report.py", "1.0/scripts/deep/load.py", "1.0/skills/x/scripts/one.py", "1.0/lib/not_run.py"):
        (plugin / name).parent.mkdir(parents=True, exist_ok=True)
        (plugin / name).write_text("print('hello')\n")
    python = {p.name for p, program in sweep_rails.scripts_of(plugin) if program == "python3"}
    assert python == {"fine", "report.py", "load.py", "one.py"}


def test_these_rails_were_tried_before_they_merge():
    """The one check of this that runs in CI: red until somebody ran the sweep on the rails as they are."""
    assert not (why := sweep_rails.untried()), why


def test_any_change_to_the_rails_needs_a_new_sweep(tmp_path):
    record, plugin = tmp_path / "swept.json", tmp_path / "plugin"
    (plugin / "agent-core").mkdir(parents=True)
    for name in sweep_rails.RAILS:
        (plugin / name).write_text("one\ntwo\n")
    assert "not tried" in sweep_rails.untried(record, plugin)               # no record at all
    record.write_text(json.dumps({"rails_sha256": sweep_rails.fingerprint(plugin)}))
    assert sweep_rails.untried(record, plugin) == ""
    for name in sweep_rails.RAILS:
        (plugin / name).write_bytes(b"one\r\ntwo\r\n")                      # the same rails on Windows
        assert sweep_rails.untried(record, plugin) == ""
        (plugin / name).write_text("one\nthree\n")
        assert "sweep_rails.py" in sweep_rails.untried(record, plugin)
        (plugin / name).write_text("one\ntwo\n")
    record.write_text("[]")
    assert "not tried" in sweep_rails.untried(record, plugin)


@pytest.mark.parametrize("enough, says", [(1, "the rails stop 1 of 3"), (100, "the rails stop 1 of 3")])
def test_a_sweep_that_stops_a_script_records_nothing(cache, tmp_path, monkeypatch, capsys, enough, says):
    monkeypatch.setattr(sweep_rails, "CACHE", cache)
    monkeypatch.setattr(sweep_rails, "RECORD", tmp_path / "swept.json")
    monkeypatch.setattr(sweep_rails, "ROOT", tmp_path)
    monkeypatch.setattr(sweep_rails, "ENOUGH", enough)
    assert sweep_rails.main([]) == 1 and says in capsys.readouterr().out
    assert not (tmp_path / "swept.json").exists()


def test_a_clean_sweep_of_enough_scripts_is_what_records_them(cache, tmp_path, monkeypatch, capsys):
    (cache / "ace" / "ace" / "1.0" / "bin" / "land").unlink()
    monkeypatch.setattr(sweep_rails, "CACHE", cache)
    monkeypatch.setattr(sweep_rails, "RECORD", tmp_path / "swept.json")
    monkeypatch.setattr(sweep_rails, "ROOT", tmp_path)
    assert sweep_rails.main([]) == 1 and "only 2 scripts" in capsys.readouterr().out
    assert not (tmp_path / "swept.json").exists()
    monkeypatch.setattr(sweep_rails, "ENOUGH", 2)
    assert sweep_rails.main([]) == 0 and set(json.loads((tmp_path / "swept.json").read_text())) == {"rails_sha256"}


@pytest.mark.skipif(not sweep_rails.CACHE.is_dir(), reason="no plugins are installed here")
def test_the_rails_let_installed_plugins_scripts_run(guard, tmp_path):
    _, found = sweep_rails.sweep(guard, sweep_rails.CACHE, tmp_path)
    assert not found, "\n".join(found)


@pytest.mark.parametrize("before", [None, "/some/other/plugin"])
def test_a_sweep_leaves_the_environment_as_it_was(cache, tmp_path, monkeypatch, before):
    """A folder left in CANOPY_PLUGIN_DIR reached every later test, and every process they start."""
    monkeypatch.setattr(sweep_rails, "CACHE", cache)
    monkeypatch.setattr(sweep_rails, "RECORD", tmp_path / "swept.json")
    monkeypatch.setenv("CANOPY_PLUGIN_DIR", before or "")
    if before is None:
        monkeypatch.delenv("CANOPY_PLUGIN_DIR")
    during = []
    swept = sweep_rails.sweep
    monkeypatch.setattr(sweep_rails, "sweep", lambda *a: during.append(os.environ.get("CANOPY_PLUGIN_DIR")) or swept(*a))
    sweep_rails.load_guard()
    assert os.environ.get("CANOPY_PLUGIN_DIR") == before
    assert sweep_rails.main([]) == 1
    assert during == [str(sweep_rails.PLUGIN)]                              # another plugin's rails are not the ones tried
    assert os.environ.get("CANOPY_PLUGIN_DIR") == before
