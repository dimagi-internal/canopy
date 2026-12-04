"""On Windows the fleet updater rewrites the installed hooks.json into exec form.

The committed hooks.json launches every hook as `sh python.sh …`; a Windows box with no working
`sh` runs none of them (exit 127, non-blocking, every rail off). The updater rewrites the version
it installs into `cmd.exe /d /c <python> <script> [args]`, with no quote and no space in that
line, because quotes inside an exec-form argv do not survive and a guard that cannot start
blocks every tool call. These pin the rewrite, the spawn it relies on, and the repo settings
that locked sessions out the same way.
"""
from __future__ import annotations

import copy
import importlib.util
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "plugins" / "canopy"
_spec = importlib.util.spec_from_file_location(
    "fleet_update_exec_form", PLUGIN / "hooks" / "fleet_session_start_update.py")
flu = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(flu)

HOOKS = json.loads((PLUGIN / "hooks" / "hooks.json").read_text(encoding="utf-8"))
ROOT_DIR = r"C:\Users\MATHEW~1\.claude\plugins\cache\canopy\canopy\0.2.950"
PY = [r"C:\Users\MATHEW~1\AppData\Local\Python\bin\python3.exe"]
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="spawns cmd.exe")


def _hooks(doc):
    for event, groups in doc["hooks"].items():
        for group in groups:
            for hook in group["hooks"]:
                yield event, group, hook


def _sh_hooks(doc):
    return [h for _e, _g, h in _hooks(doc) if h["command"].startswith("sh ")]


# ── the transformation ──────────────────────────────────────────────────────

def test_every_python_sh_hook_is_rewritten():
    new, n = flu.to_exec_form(HOOKS, ROOT_DIR, PY)
    assert n == len(_sh_hooks(HOOKS)) and n > 0
    assert not _sh_hooks(new)
    for _e, _g, hook in _hooks(new):
        assert hook["command"] == "cmd.exe"
        assert hook["args"][:2] == ["/d", "/c"]


def test_command_line_has_no_quote_and_no_spaced_token():
    new, _ = flu.to_exec_form(HOOKS, ROOT_DIR, PY)
    for _e, _g, hook in _hooks(new):
        line = hook["args"][2]
        assert '"' not in line and "'" not in line
        assert "${" not in line
        tokens = line.split(" ")
        assert all(tokens), line                       # no doubled or stray spaces
        assert tokens[0] == PY[0]
        assert tokens[1].startswith(ROOT_DIR + "\\") and tokens[1].endswith(".py")


def test_guard_flag_dropped_and_trailing_args_kept():
    new, _ = flu.to_exec_form(HOOKS, ROOT_DIR, PY)
    lines = [h["args"][2] for _e, _g, h in _hooks(new)]
    assert not any("--guard" in ln for ln in lines)
    assert ROOT_DIR + r"\agent-core\gating_guard.py --session" in "\n".join(lines)
    assert ROOT_DIR + r"\hooks\credential_guard.py --pre" in "\n".join(lines)


def test_other_fields_and_matchers_kept():
    new, _ = flu.to_exec_form(HOOKS, ROOT_DIR, PY)
    old = list(_hooks(HOOKS))
    for (e0, g0, h0), (e1, g1, h1) in zip(old, _hooks(new)):
        assert e0 == e1
        assert g0.get("matcher") == g1.get("matcher")
        for key in set(h0) - {"command"}:
            assert h1[key] == h0[key], key


def test_py_launcher_args_kept():
    new, _ = flu.to_exec_form(HOOKS, ROOT_DIR, [r"C:\Windows\py.exe", "-3"])
    line = next(h["args"][2] for _e, _g, h in _hooks(new))
    assert line.startswith(r"C:\Windows\py.exe -3 " + ROOT_DIR)


def test_idempotent():
    once, n1 = flu.to_exec_form(HOOKS, ROOT_DIR, PY)
    twice, n2 = flu.to_exec_form(once, ROOT_DIR, PY)
    assert n1 > 0 and n2 == 0 and twice == once


def test_input_not_mutated():
    before = copy.deepcopy(HOOKS)
    flu.to_exec_form(HOOKS, ROOT_DIR, PY)
    assert HOOKS == before


@pytest.mark.parametrize("root, interp", [
    (r"C:\Users\Mathew Theis\.claude\plugins\cache\canopy\canopy\0.2.950", PY),
    (ROOT_DIR, [r"C:\Program Files\Python\python.exe"]),
    (ROOT_DIR, ['"C:\\py.exe"']),
    (ROOT_DIR, []),
])
def test_left_alone_when_a_space_or_quote_cannot_be_avoided(root, interp):
    new, n = flu.to_exec_form(HOOKS, root, interp)
    assert n == 0 and new == HOOKS


def test_unrecognised_hooks_left_alone():
    doc = {"hooks": {"Stop": [{"hooks": [
        {"type": "command", "command": "node ${CLAUDE_PLUGIN_ROOT}/x.js"},
        {"type": "command", "command": "cmd.exe", "args": ["/d", "/c", "echo hi"]},
        {"type": "command", "command": 'sh "${CLAUDE_PLUGIN_ROOT}/hooks/python.sh" "/abs/x.py"'},
    ]}]}}
    new, n = flu.to_exec_form(doc, ROOT_DIR, PY)
    assert n == 0 and new == doc


def test_posix_untouched(tmp_path, monkeypatch):
    monkeypatch.setattr(flu.sys, "platform", "linux")
    (tmp_path / "hooks").mkdir()
    src = (PLUGIN / "hooks" / "hooks.json").read_bytes()
    (tmp_path / "hooks" / "hooks.json").write_bytes(src)
    assert flu.windows_exec_form(tmp_path, tmp_path) == ""
    assert (tmp_path / "hooks" / "hooks.json").read_bytes() == src


def test_committed_hooks_json_stays_on_sh():
    """POSIX launches through python.sh; only the installed copy on Windows changes."""
    assert all(h["command"].startswith('sh "${CLAUDE_PLUGIN_ROOT}/hooks/python.sh"')
               for _e, _g, h in _hooks(HOOKS))


def test_interpreter_skips_store_stub_and_falls_back_to_py(tmp_path):
    stub = tmp_path / "WindowsApps"
    launcher = tmp_path / "Launcher"
    for d, exe in ((stub, "python3.exe"), (stub, "python.exe"), (launcher, "py.exe")):
        d.mkdir(exist_ok=True)
        (d / exe).write_text("")
    path_env = f"{stub}{flu.os.pathsep}{launcher}"
    if not flu._short_path(str(launcher)):
        pytest.skip("tmp path has a space and no short name here")
    interp = flu.windows_interpreter(path_env)
    assert interp[1:] == ["-3"]
    assert "windowsapps" not in interp[0].lower()


def test_interpreter_prefers_python3_over_py(tmp_path):
    real = tmp_path / "Python"
    real.mkdir()
    (real / "python3.exe").write_text("")
    (real / "py.exe").write_text("")
    if not flu._short_path(str(real)):
        pytest.skip("tmp path has a space and no short name here")
    interp = flu.windows_interpreter(str(real))
    assert len(interp) == 1 and interp[0].endswith("python3.exe")


# ── what a Windows spawn of cmd.exe with an argv array delivers ─────────────
#
# subprocess builds the Windows command line from a list with list2cmdline, the same MSVCRT
# convention Node/libuv use for an argv spawn (an element with a space is wrapped in quotes, an
# embedded quote becomes \"). cmd.exe does not understand \" — that mismatch is the lockout.

ECHO = "import json, sys; print(json.dumps(sys.argv[1:]))\n"


def _spaced_dir(tmp_path: Path) -> Path:
    d = tmp_path / "with space"
    d.mkdir()
    (d / "echo.py").write_text(ECHO)
    return d


@windows_only
def test_spawn_delivers_exact_argv_for_space_free_line(tmp_path):
    d = _spaced_dir(tmp_path)
    script = flu._short_path(str(d / "echo.py"))
    py = flu._short_path(sys.executable)
    if not script or not py:
        pytest.skip("no 8.3 short names on this volume")
    proc = subprocess.run(["cmd.exe", "/d", "/c", f"{py} {script} --session"],
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == ["--session"]


@windows_only
def test_spawn_breaks_a_quoted_spaced_path(tmp_path):
    """The trap: a quoted path inside the /c element does not reach Python intact."""
    d = _spaced_dir(tmp_path)
    proc = subprocess.run(["cmd.exe", "/d", "/c", f'"{sys.executable}" "{d / "echo.py"}" --session'],
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode != 0 or json.loads(proc.stdout or "null") != ["--session"]


@windows_only
def test_spawn_preserves_guard_exit_codes(tmp_path):
    py = flu._short_path(sys.executable)
    script = tmp_path / "exit2.py"
    script.write_text("import sys; sys.exit(2)\n")
    short = flu._short_path(str(script))
    if not py or not short:
        pytest.skip("no 8.3 short names on this volume")
    proc = subprocess.run(["cmd.exe", "/d", "/c", f"{py} {short}"], capture_output=True, timeout=30)
    assert proc.returncode == 2


@windows_only
def test_end_to_end_rewrite_runs_the_real_guards(tmp_path, monkeypatch):
    """Rewrite a staged copy of the plugin; every guard must answer through cmd.exe."""
    monkeypatch.setattr(flu, "PLUGINS_DIR", tmp_path / "plugins")
    staged = tmp_path / "plugins" / "staged"
    shutil.copytree(PLUGIN, staged, ignore=shutil.ignore_patterns("node_modules", ".git"))
    live = tmp_path / "plugins" / "cache" / "canopy" / "canopy" / "9.9.9"
    note = flu.windows_exec_form(staged, live)
    doc = json.loads((staged / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    if note.startswith("exec-form: skipped"):
        pytest.skip(note)
    assert note.startswith("exec-form: "), note
    assert "left on sh" not in note, note
    assert not _sh_hooks(doc)


# ── the repo's own settings.json ────────────────────────────────────────────

def test_project_dir_is_quoted_in_repo_settings():
    """An unquoted ${CLAUDE_PROJECT_DIR} splits at a space in the profile path; the guards it
    launches match every tool and fail closed, so the whole session is locked out."""
    settings = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
    commands = [h.get("command", "") for groups in settings.get("hooks", {}).values()
                for g in groups for h in g.get("hooks", [])]
    assert commands
    for cmd in commands:
        for m in re.finditer(r"\$\{CLAUDE_PROJECT_DIR\}", cmd):
            before = cmd[:m.start()]
            assert before.count('"') % 2 == 1, f"unquoted ${{CLAUDE_PROJECT_DIR}} in: {cmd}"
