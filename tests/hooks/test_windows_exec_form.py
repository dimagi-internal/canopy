"""On Windows the fleet updater rewrites canopy's installed hooks.json into exec form.

The committed hooks.json launches every hook as `sh python.sh …`; a Windows box with no working
`sh` runs none of them (exit 127, non-blocking, every rail off). The updater rewrites the version
it installs into `cmd.exe /d /c <python> [guard_exec.py] <script> [args]`, with no quote and no
space in that line, because quotes inside an exec-form argv do not survive and a guard that
cannot start blocks every tool call. These pin the rewrite, the spawn it relies on, the
fail-closed guard launcher, and the repo settings that locked sessions out the same way.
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
ROOT_DIR = r"C:\Users\MATHEW~1\CLAUDE~1\plugins\cache\canopy\canopy\0.2.953"
PY = [r"C:\Users\MATHEW~1\AppData\Local\Programs\Python\Launcher\py.exe", "-3"]
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="spawns cmd.exe")


def _hooks(doc):
    for event, groups in doc["hooks"].items():
        for group in groups:
            for hook in group["hooks"]:
                yield event, group, hook


def _sh_hooks(doc):
    return [h for _e, _g, h in _hooks(doc) if h["command"].startswith("sh ")]


def _guard_scripts(doc):
    return {re.search(r'--guard "\$\{CLAUDE_PLUGIN_ROOT\}/([^"]+)"', h["command"]).group(1)
            for _e, _g, h in _hooks(doc) if "--guard" in h["command"]}


# ── the transformation ──────────────────────────────────────────────────────

def test_every_python_sh_hook_is_rewritten():
    new, done = flu.to_exec_form(HOOKS, ROOT_DIR, PY)
    assert len(done) == len(_sh_hooks(HOOKS)) > 0
    assert not _sh_hooks(new)
    for _e, _g, hook in _hooks(new):
        assert hook["command"] == "cmd.exe"
        assert hook["args"][:2] == ["/d", "/c"]


def test_command_line_has_no_quote_and_no_spaced_token():
    new, _ = flu.to_exec_form(HOOKS, ROOT_DIR, PY)
    for _e, _g, hook in _hooks(new):
        line = hook["args"][2]
        assert not set(line) & set("\"'%!^&|<>()\r\n\t")
        assert "${" not in line
        tokens = line.split(" ")
        assert all(tokens), line                       # no doubled or stray spaces
        assert tokens[:2] == PY
        assert tokens[2].startswith(ROOT_DIR + "\\") and tokens[2].endswith(".py")


def test_guards_run_through_guard_exec_and_keep_their_args():
    new, done = flu.to_exec_form(HOOKS, ROOT_DIR, PY)
    lines = [h["args"][2] for _e, _g, h in _hooks(new)]
    assert not any("--guard" in ln for ln in lines)
    launcher = ROOT_DIR + r"\hooks\guard_exec.py"
    assert f"{launcher} {ROOT_DIR}\\agent-core\\gating_guard.py --session" in lines[0:0] + [
        ln.split(" ", 2)[2] for ln in lines]
    assert {r["script"] for r in done if r["guard"]} == _guard_scripts(HOOKS)
    for rec in done:
        line = " ".join(rec["argv"])
        assert (launcher in line) == rec["guard"], line
    cred_pre = next(" ".join(r["argv"]) for r in done if r["script"] == "hooks/credential_guard.py" and r["guard"])
    assert cred_pre.endswith(r"\hooks\credential_guard.py --pre")


def test_other_fields_and_matchers_kept():
    new, _ = flu.to_exec_form(HOOKS, ROOT_DIR, PY)
    old, rewritten = list(_hooks(HOOKS)), list(_hooks(new))
    assert len(old) == len(rewritten)
    for (e0, g0, h0), (e1, g1, h1) in zip(old, rewritten):
        assert e0 == e1
        assert g0.get("matcher") == g1.get("matcher")
        for key in set(h0) - {"command"}:
            assert h1[key] == h0[key], key


def test_cmd_exe_path_is_used_when_given():
    new, _ = flu.to_exec_form(HOOKS, ROOT_DIR, PY, r"C:\WINDOWS\system32\cmd.exe")
    assert {h["command"] for _e, _g, h in _hooks(new)} == {r"C:\WINDOWS\system32\cmd.exe"}


def test_idempotent():
    once, d1 = flu.to_exec_form(HOOKS, ROOT_DIR, PY)
    twice, d2 = flu.to_exec_form(once, ROOT_DIR, PY)
    assert d1 and not d2 and twice == once


def test_input_not_mutated():
    before = copy.deepcopy(HOOKS)
    flu.to_exec_form(HOOKS, ROOT_DIR, PY)
    assert HOOKS == before


@pytest.mark.parametrize("root, interp", [
    (r"C:\Users\Mathew Theis\.claude\plugins\cache\canopy\canopy\0.2.953", PY),
    (ROOT_DIR, [r"C:\Program Files\Python\python.exe"]),
    (ROOT_DIR, ['"C:\\py.exe"']),
    (ROOT_DIR, [r"C:\py!x!\python.exe"]),
    (ROOT_DIR, []),
])
def test_left_alone_when_a_space_or_quote_cannot_be_avoided(root, interp):
    new, done = flu.to_exec_form(HOOKS, root, interp)
    assert not done and new == HOOKS


def test_unrecognised_hooks_left_alone():
    doc = {"hooks": {"Stop": [{"hooks": [
        {"type": "command", "command": "node ${CLAUDE_PLUGIN_ROOT}/x.js"},
        {"type": "command", "command": "cmd.exe", "args": ["/d", "/c", "echo hi"]},
        {"type": "command", "command": 'sh "${CLAUDE_PLUGIN_ROOT}/hooks/python.sh" "/abs/x.py"'},
    ]}]}}
    new, done = flu.to_exec_form(doc, ROOT_DIR, PY)
    assert not done and new == doc


def test_posix_untouched(tmp_path, monkeypatch):
    monkeypatch.setattr(flu.sys, "platform", "linux")
    (tmp_path / "hooks").mkdir()
    src = (PLUGIN / "hooks" / "hooks.json").read_bytes()
    (tmp_path / "hooks" / "hooks.json").write_bytes(src)
    assert flu.windows_exec_form("canopy", tmp_path, tmp_path) == ""
    assert (tmp_path / "hooks" / "hooks.json").read_bytes() == src


def test_other_plugins_untouched(tmp_path, monkeypatch):
    monkeypatch.setattr(flu.sys, "platform", "win32")
    (tmp_path / "hooks").mkdir()
    src = (PLUGIN / "hooks" / "hooks.json").read_bytes()
    (tmp_path / "hooks" / "hooks.json").write_bytes(src)
    assert flu.windows_exec_form("eva", tmp_path, tmp_path) == ""
    assert (tmp_path / "hooks" / "hooks.json").read_bytes() == src


def test_committed_hooks_json_stays_on_sh():
    """POSIX launches through python.sh; only the installed copy on Windows changes."""
    assert all(h["command"].startswith('sh "${CLAUDE_PLUGIN_ROOT}/hooks/python.sh"')
               for _e, _g, h in _hooks(HOOKS))


def test_every_guard_has_a_check():
    """A guard with no entry in GUARD_CHECKS would fail exec-form verification (left on sh)."""
    checked = {(s, a) for s, a, _c, _w in flu.GUARD_CHECKS}
    _new, done = flu.to_exec_form(HOOKS, ROOT_DIR, PY)
    assert {(r["script"], tuple(r["args"])) for r in done if r["guard"]} <= checked


# ── choosing the interpreter ────────────────────────────────────────────────

def _exe(d: Path, name: str) -> None:
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text("")


def _need_safe(tmp_path):
    if not flu._short_path(str(tmp_path)):
        pytest.skip("tmp path has a space and no short name here")


def test_interpreter_prefers_py_launcher(tmp_path):
    _need_safe(tmp_path)
    _exe(tmp_path / "Python", "python3.exe")
    _exe(tmp_path / "Launcher", "py.exe")
    interp = flu.windows_interpreter(f"{tmp_path / 'Python'}{flu.os.pathsep}{tmp_path / 'Launcher'}")
    assert interp[1:] == ["-3"] and interp[0].endswith("py.exe")


def test_interpreter_skips_store_stub(tmp_path):
    _need_safe(tmp_path)
    _exe(tmp_path / "WindowsApps", "python3.exe")
    _exe(tmp_path / "WindowsApps", "py.exe")
    _exe(tmp_path / "Python", "python.exe")
    interp = flu.windows_interpreter(f"{tmp_path / 'WindowsApps'}{flu.os.pathsep}{tmp_path / 'Python'}")
    assert len(interp) == 1 and interp[0].endswith("python.exe")
    assert "windowsapps" not in interp[0].lower()


def test_interpreter_skips_relative_path_entries(tmp_path, monkeypatch):
    _need_safe(tmp_path)
    _exe(tmp_path / "bin", "python3.exe")
    monkeypatch.chdir(tmp_path)
    assert flu.windows_interpreter("bin") == []


def test_interpreter_skips_a_venv(tmp_path):
    _need_safe(tmp_path)
    venv = tmp_path / ".venv"
    _exe(venv / "Scripts", "python.exe")
    (venv / "pyvenv.cfg").write_text("home = x\n")
    assert flu.windows_interpreter(str(venv / "Scripts")) == []


def test_short_path_leaves_safe_components_alone():
    assert flu._short_path(ROOT_DIR) == ROOT_DIR


@windows_only
def test_short_path_shortens_only_the_spaced_component(tmp_path):
    leaf = tmp_path / "with space" / "0.2.953"
    leaf.mkdir(parents=True)
    short = flu._short_path(str(leaf))
    if not short:
        pytest.skip("no 8.3 short names on this volume")
    assert short.endswith("\\0.2.953") and " " not in short
    assert Path(short).resolve() == leaf.resolve()


# ── what a Windows spawn of cmd.exe with an argv array delivers ─────────────
#
# subprocess builds the Windows command line from a list with list2cmdline, the same MSVCRT
# convention Node/libuv use for an argv spawn (an element with a space is wrapped in quotes, an
# embedded quote becomes \"). cmd.exe does not understand \" — that mismatch is the lockout.

ECHO = "import json, sys; print(json.dumps(sys.argv[1:]))\n"


def _spaced_echo(tmp_path: Path) -> Path:
    d = tmp_path / "with space"
    d.mkdir()
    (d / "echo.py").write_text(ECHO)
    return d / "echo.py"


def _short_or_skip(path) -> str:
    short = flu._short_path(str(path))
    if not short:
        pytest.skip("no 8.3 short names on this volume")
    return short


@windows_only
def test_spawn_delivers_exact_argv_for_space_free_line(tmp_path):
    script = _short_or_skip(_spaced_echo(tmp_path))
    py = _short_or_skip(sys.executable)
    proc = subprocess.run(["cmd.exe", "/d", "/c", f"{py} {script} --session"],
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == ["--session"]


@windows_only
def test_spawn_breaks_a_quoted_spaced_path(tmp_path):
    """The trap: a quoted path inside the /c element does not reach Python intact."""
    script = _spaced_echo(tmp_path)
    py = _short_or_skip(sys.executable)
    proc = subprocess.run(["cmd.exe", "/d", "/c", f'{py} "{script}" --session'],
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 2, (proc.returncode, proc.stdout, proc.stderr)
    assert "can't open file" in proc.stderr


@windows_only
@pytest.mark.parametrize("code, want", [(0, 0), (2, 2), (1, 2), (3, 2)])
def test_guard_exec_fails_closed_through_cmd(tmp_path, code, want):
    py = _short_or_skip(sys.executable)
    launcher = _short_or_skip(PLUGIN / "hooks" / "guard_exec.py")
    guard = tmp_path / "guard.py"
    guard.write_text(f"import sys; sys.stdin.read(); sys.exit({code})\n")
    proc = subprocess.run(["cmd.exe", "/d", "/c", f"{py} {launcher} {_short_or_skip(guard)}"],
                          input="{}", capture_output=True, text=True, timeout=30)
    assert proc.returncode == want, proc.stderr


@windows_only
def test_missing_interpreter_is_not_blocking(tmp_path):
    """A frozen interpreter that later disappears must turn rails off, never lock every call out."""
    proc = subprocess.run(["cmd.exe", "/d", "/c", f"{_short_or_skip(tmp_path)}\\gone\\python.exe x.py"],
                          capture_output=True, timeout=30)
    assert proc.returncode not in (0, 2)


@windows_only
def test_end_to_end_rewrite_runs_the_real_guards(tmp_path, monkeypatch):
    """Rewrite a staged copy of the plugin; every guard must answer through cmd.exe."""
    monkeypatch.setattr(flu, "PLUGINS_DIR", tmp_path / "plugins")
    staged = tmp_path / "plugins" / "staged"
    shutil.copytree(PLUGIN, staged, ignore=shutil.ignore_patterns("node_modules", ".git"))
    live = tmp_path / "plugins" / "cache" / "canopy" / "canopy" / "9.9.9"
    note = flu.windows_exec_form("canopy", staged, live)
    if "no space-free path or python" in note:
        pytest.skip(note)
    assert note.startswith("exec-form: ") and "left on sh" not in note, note
    doc = json.loads((staged / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    assert not _sh_hooks(doc)
    live_root = flu._short_path(str(live))
    for _e, _g, hook in _hooks(doc):
        assert hook["args"][2].split(" ")[-1] == "--session" or live_root in hook["args"][2]
        assert str(staged) not in hook["args"][2]


@windows_only
def test_end_to_end_leaves_sh_when_a_guard_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(flu, "PLUGINS_DIR", tmp_path / "plugins")
    staged = tmp_path / "plugins" / "staged"
    shutil.copytree(PLUGIN, staged, ignore=shutil.ignore_patterns("node_modules", ".git"))
    (staged / "hooks" / "profile_guard.py").write_text("raise SystemExit(2)\n")
    before = (staged / "hooks" / "hooks.json").read_bytes()
    note = flu.windows_exec_form("canopy", staged, staged)
    if "no space-free path or python" in note:
        pytest.skip(note)
    assert "left on sh" in note and "profile_guard.py" in note, note
    assert (staged / "hooks" / "hooks.json").read_bytes() == before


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
