"""On a Windows box where `sh` does not run, the fleet updater rewrites canopy's installed hooks.json.

The committed hooks.json launches every hook as `sh python.sh …`; a Windows box with no working
`sh` runs none of them (exit 127, non-blocking, every rail off). There the updater rewrites the
version it installs into `cmd.exe /d /c if exist <launcher> <python> <launcher> [--guard] <script>
[args]`, with no quote and no space inside any token, because quotes inside an exec-form argv do
not survive and a hook that exits 2 because it cannot start blocks every tool call. These pin the
rewrite, its verification (on any OS, through a stand-in for cmd.exe), the launcher, the doctor
reading back what the updater writes, the real cmd.exe spawn on Windows, and the repo settings
that locked sessions out the same way.
"""
from __future__ import annotations

import copy
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from orchestrator import doctor

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "plugins" / "canopy"
HOOKS_DIR = PLUGIN / "hooks"
_spec = importlib.util.spec_from_file_location(
    "fleet_update_exec_form", HOOKS_DIR / "fleet_session_start_update.py")
flu = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(flu)

HOOKS = json.loads((HOOKS_DIR / "hooks.json").read_text(encoding="utf-8"))
ROOT_DIR = r"C:\U\P\plugins\cache\canopy\canopy\0.2.953"
LAUNCHER = ROOT_DIR + r"\hooks\hook_launch.py"
CMD = r"C:\WINDOWS\system32\cmd.exe"
PY = [r"C:\U\P\Python\Launcher\py.exe", "-3"]
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="spawns cmd.exe")


def _hooks(doc):
    for event, groups in doc["hooks"].items():
        for group in groups:
            for hook in group["hooks"]:
                yield event, group, hook


def _sh_hooks(doc):
    return [h for _e, _g, h in _hooks(doc) if h["command"].startswith("sh ")]


def _rewrite(doc=HOOKS, root=ROOT_DIR, interp=PY, launcher=LAUNCHER, cmd=CMD):
    return flu.to_exec_form(doc, root, interp, launcher, cmd)


# ── the transformation (pure) ───────────────────────────────────────────────

def test_every_python_sh_hook_is_rewritten():
    new, done = _rewrite()
    assert len(done) == len(_sh_hooks(HOOKS)) > 0
    assert not _sh_hooks(new)
    for _e, _g, hook in _hooks(new):
        assert hook["command"] == CMD
        assert hook["args"][:2] == ["/d", "/c"]


def test_command_line_has_no_quote_and_no_spaced_token():
    new, _ = _rewrite()
    for _e, _g, hook in _hooks(new):
        line = hook["args"][2]
        assert not set(line) & set("\"'%!^&|<>(),;=\r\n\t")
        assert "${" not in line
        tokens = line.split(" ")
        assert all(tokens), line                       # no doubled or stray spaces
        assert tokens[:6] == ["if", "exist", LAUNCHER, *PY, LAUNCHER]


def test_guards_keep_their_flag_for_the_launcher_and_their_args():
    _new, done = _rewrite()
    lines = {(h.rel, h.args, h.guard): flu.exec_line(PY, LAUNCHER, ROOT_DIR, h) for h in done}
    gating = lines[("agent-core/gating_guard.py", ("--session",), True)]
    # the script path is joined natively (backslashes on Windows, where this runs for real)
    gating_path = Path(ROOT_DIR) / "agent-core" / "gating_guard.py"
    assert gating.endswith(f"{LAUNCHER} --guard {gating_path} --session")
    cred_pre = lines[("hooks/credential_guard.py", ("--pre",), True)]
    assert cred_pre.endswith(f"{Path(ROOT_DIR) / 'hooks' / 'credential_guard.py'} --pre")
    assert lines[("hooks/credential_guard.py", (), False)].split(" ")[6] != "--guard"
    committed_guards = {re.search(r'--guard "\$\{CLAUDE_PLUGIN_ROOT\}/([^"]+)"', h["command"]).group(1)
                        for _e, _g, h in _hooks(HOOKS) if "--guard" in h["command"]}
    assert {h.rel for h in done if h.guard} == committed_guards


def test_other_fields_and_matchers_kept():
    new, _ = _rewrite()
    old, rewritten = list(_hooks(HOOKS)), list(_hooks(new))
    assert len(old) == len(rewritten)
    for (e0, g0, h0), (e1, g1, h1) in zip(old, rewritten):
        assert e0 == e1
        assert g0.get("matcher") == g1.get("matcher")
        for key in set(h0) - {"command"}:
            assert h1[key] == h0[key], key


def test_idempotent_and_input_not_mutated():
    before = copy.deepcopy(HOOKS)
    once, d1 = _rewrite()
    twice, d2 = _rewrite(once)
    assert d1 and not d2 and twice == once
    assert HOOKS == before


@pytest.mark.parametrize("kw", [
    {"root": r"C:\Users\First Last\.claude\plugins\cache\canopy\canopy\0.2.953"},
    {"interp": [r"C:\Program Files\Python\python.exe"]},
    {"interp": ['"C:\\py.exe"']},
    {"interp": [r"C:\py!x!\python.exe"]},
    {"interp": [r"C:\a,b\python.exe"]},
    {"interp": []},
    {"launcher": r"C:\Users\First Last\hook_launch.py"},
    {"cmd": "cmd exe"},
])
def test_nothing_rewritten_when_a_quote_or_space_cannot_be_avoided(kw):
    new, done = _rewrite(**kw)
    assert not done and new == HOOKS


def test_unrecognised_hooks_left_alone():
    doc = {"hooks": {"Stop": [{"hooks": [
        {"type": "command", "command": "node ${CLAUDE_PLUGIN_ROOT}/x.js"},
        {"type": "command", "command": "cmd.exe", "args": ["/d", "/c", "echo hi"]},
    ]}]}}
    new, done = _rewrite(doc)
    assert not done and new == doc


def test_committed_hooks_json_stays_on_sh():
    """POSIX launches through python.sh; only the installed copy on Windows changes."""
    assert all(h["command"].startswith('sh "${CLAUDE_PLUGIN_ROOT}/hooks/python.sh"')
               for _e, _g, h in _hooks(HOOKS))


def test_every_guard_has_a_check():
    """A guard with no GUARD_CHECKS entry makes the exec-form verification refuse (left on sh)."""
    checked = {(s, a) for s, a, _c, _w in flu.GUARD_CHECKS}
    _new, done = _rewrite()
    assert {(h.rel, h.args) for h in done if h.guard} <= checked


def test_posix_other_plugins_and_working_sh_untouched(tmp_path, monkeypatch):
    (tmp_path / "hooks").mkdir()
    src = (HOOKS_DIR / "hooks.json").read_bytes()
    (tmp_path / "hooks" / "hooks.json").write_bytes(src)
    monkeypatch.setattr(flu, "EXEC_FORM_MARKER", tmp_path / "no-marker")
    monkeypatch.setattr(flu.sys, "platform", "linux")
    assert flu.windows_exec_form("canopy", tmp_path, tmp_path) == (True, "")
    monkeypatch.setattr(flu.sys, "platform", "win32")
    assert flu.windows_exec_form("eva", tmp_path, tmp_path) == (True, "")
    monkeypatch.setattr(flu, "_sh_works", lambda: True)
    assert flu.windows_exec_form("canopy", tmp_path, tmp_path) == (True, "")
    assert (tmp_path / "hooks" / "hooks.json").read_bytes() == src
    assert not (tmp_path / "hooks" / flu.SH_FORM_COPY).exists()


# ── choosing the interpreter ────────────────────────────────────────────────

def _exe(d: Path, name: str) -> None:
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text("")


@pytest.fixture
def safe_tmp(tmp_path, monkeypatch):
    if not flu._short_path(str(tmp_path)):
        pytest.skip("tmp path has a space and no short name here")
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    (tmp_path / "cwd").mkdir()
    monkeypatch.chdir(tmp_path / "cwd")
    return tmp_path


def test_interpreter_prefers_py_launcher(safe_tmp):
    _exe(safe_tmp / "Python", "python3.exe")
    _exe(safe_tmp / "Launcher", "py.exe")
    interp = flu.windows_interpreter(f"{safe_tmp / 'Python'}{os.pathsep}{safe_tmp / 'Launcher'}")
    assert interp[1:] == ["-3"] and interp[0].endswith("py.exe")


def test_interpreter_skips_store_stub(safe_tmp):
    _exe(safe_tmp / "WindowsApps", "py.exe")
    _exe(safe_tmp / "WindowsApps", "python3.exe")
    _exe(safe_tmp / "Python", "python.exe")
    interp = flu.windows_interpreter(f"{safe_tmp / 'WindowsApps'}{os.pathsep}{safe_tmp / 'Python'}")
    assert len(interp) == 1 and interp[0].endswith("python.exe")


def test_interpreter_skips_relative_entries_venvs_and_the_project(safe_tmp, monkeypatch):
    _exe(safe_tmp / "bin", "python3.exe")
    venv = safe_tmp / ".venv"
    _exe(venv / "Scripts", "python.exe")
    (venv / "pyvenv.cfg").write_text("home = x\n")
    proj = safe_tmp / "proj"
    _exe(proj / "tools", "py.exe")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(proj))
    monkeypatch.chdir(safe_tmp)
    assert flu.windows_interpreter(os.pathsep.join(["bin", str(venv / "Scripts"), str(proj / "tools")])) == []


def test_a_project_at_home_does_not_hide_per_user_python(safe_tmp, monkeypatch):
    """Per-user Pythons live under the profile; a session opened in the home dir must still find them."""
    home = safe_tmp / "home"
    _exe(home / "AppData" / "Local" / "Programs" / "Python" / "Launcher", "py.exe")
    monkeypatch.setattr(flu.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(home))
    monkeypatch.chdir(home)
    interp = flu.windows_interpreter(str(home / "AppData" / "Local" / "Programs" / "Python" / "Launcher"))
    assert interp[1:] == ["-3"]


def test_short_path_leaves_safe_paths_alone():
    assert flu._short_path(ROOT_DIR) == ROOT_DIR


# ── verification and writing, on any OS (cmd.exe stood in by a shim) ────────

SHIM = """#!{py}
import os, shlex, subprocess, sys
assert sys.argv[1:3] == ["/d", "/c"], sys.argv
tokens = shlex.split(sys.argv[3])
if tokens[:2] == ["if", "exist"]:
    if not os.path.exists(tokens[2]):
        sys.exit(0)
    tokens = tokens[3:]
sys.exit(subprocess.run(tokens).returncode)
"""


@pytest.fixture
def exec_env(tmp_path, monkeypatch):
    """A staged canopy and a stand-in cmd.exe, on a box where sh does not run."""
    staged = tmp_path / "plugins" / "staged"
    shutil.copytree(PLUGIN, staged, ignore=shutil.ignore_patterns("node_modules", ".git", "__pycache__"))
    monkeypatch.setattr(flu, "PLUGINS_DIR", tmp_path / "plugins")
    monkeypatch.setattr(flu, "EXEC_FORM_MARKER", tmp_path / "canopy" / "hooks-exec-form")
    monkeypatch.setattr(flu, "_sh_works", lambda: False)
    if sys.platform == "win32":
        cmd = flu._cmd_exe()
        interp = [flu._short_path(sys.executable)]
        if not cmd or not interp[0] or not flu._short_path(str(staged)):
            pytest.skip("no cmd-safe paths here")
    else:
        if " " in str(tmp_path) or " " in sys.executable:
            pytest.skip("tmp path has a space")
        shim = tmp_path / "cmd"
        shim.write_text(SHIM.format(py=sys.executable))
        shim.chmod(0o755)
        cmd, interp = str(shim), [sys.executable]
        monkeypatch.setattr(flu.sys, "platform", "win32")
    monkeypatch.setattr(flu, "_cmd_exe", lambda: cmd)
    monkeypatch.setattr(flu, "windows_interpreter", lambda path_env=None: interp)
    return staged


def _doc(staged):
    return json.loads((staged / "hooks" / "hooks.json").read_text(encoding="utf-8"))


def test_rewrite_verifies_and_writes(exec_env, tmp_path):
    staged = exec_env
    live = tmp_path / "plugins" / "cache" / "canopy" / "canopy" / "9.9.9"
    ok, note = flu.windows_exec_form("canopy", staged, live)
    assert ok and note.startswith("exec-form: ") and "left on sh" not in note, note
    doc = _doc(staged)
    assert not _sh_hooks(doc)
    launcher = str(Path(flu._short_path(str(live))) / "hooks" / flu.HOOK_LAUNCH)
    for _e, _g, hook in _hooks(doc):
        assert hook["args"][2].startswith(f"if exist {launcher} "), hook["args"][2]
    assert json.loads((staged / "hooks" / flu.SH_FORM_COPY).read_text(encoding="utf-8")) == HOOKS


def test_rerun_rewrites_from_the_sh_copy(exec_env):
    staged = exec_env
    assert flu.windows_exec_form("canopy", staged, staged)[0]
    first = _doc(staged)
    assert flu.windows_exec_form("canopy", staged, staged)[0]
    assert _doc(staged) == first


def test_exec_form_is_sticky_once_a_box_needed_it(exec_env, monkeypatch):
    """After one rewrite, a later install stays in exec form even if the sh probe passes once."""
    staged = exec_env
    pristine = (staged / "hooks" / "hooks.json").read_bytes()
    assert flu.windows_exec_form("canopy", staged, staged)[0]
    assert flu.EXEC_FORM_MARKER.is_file()
    (staged / "hooks" / "hooks.json").write_bytes(pristine)          # the next version, fresh
    (staged / "hooks" / flu.SH_FORM_COPY).unlink()
    monkeypatch.setattr(flu, "_sh_works", lambda: True)
    ok, note = flu.windows_exec_form("canopy", staged, staged)
    assert ok and note.startswith("exec-form: ") and not _sh_hooks(_doc(staged)), note


def test_a_corrupt_sh_copy_does_not_report_running_hooks_as_dead(exec_env):
    staged = exec_env
    assert flu.windows_exec_form("canopy", staged, staged)[0]
    (staged / "hooks" / flu.SH_FORM_COPY).write_text("{broken")
    ok, note = flu.windows_exec_form("canopy", staged, staged)
    assert not ok and flu.SH_FORM_COPY in note and "left on sh" not in note
    assert not _sh_hooks(_doc(staged))                               # still the working exec form


def test_sh_probe_needs_a_fork():
    """MSYS sh can start yet fail every fork; the probe must make sh start a child process."""
    sh = shutil.which("sh")
    if not sh:
        pytest.skip("no sh here")
    proc = subprocess.run([sh, "-c", "exit 0"], capture_output=True, timeout=20)
    if proc.returncode:
        pytest.skip("sh does not start here")
    forks = subprocess.run([sh, "-c", '"$1" -c "" && echo ok', "sh", sys.executable],
                           capture_output=True, text=True, timeout=20)
    assert flu._sh_works() == doctor._sh_works() == ("ok" in forks.stdout)


def test_a_fresh_sh_hooks_json_wins_over_a_stale_sh_copy(exec_env):
    """A re-sync into the same version dir brings a new hook list; the old .sh copy must not win."""
    staged = exec_env
    assert flu.windows_exec_form("canopy", staged, staged)[0]
    fresh = copy.deepcopy(HOOKS)
    fresh["hooks"]["Stop"] = [{"hooks": [{"type": "command",
                                          "command": 'sh "${CLAUDE_PLUGIN_ROOT}/hooks/python.sh" "${CLAUDE_PLUGIN_ROOT}/hooks/new_hook.py"'}]}]
    (staged / "hooks" / "new_hook.py").write_text("")
    (staged / "hooks" / "hooks.json").write_text(json.dumps(fresh))
    assert flu.windows_exec_form("canopy", staged, staged)[0]
    assert any("new_hook.py" in h["args"][2] for _e, _g, h in _hooks(_doc(staged)))
    assert json.loads((staged / "hooks" / flu.SH_FORM_COPY).read_text(encoding="utf-8")) == fresh


def test_left_on_sh_when_a_guard_fails(exec_env):
    staged = exec_env
    (staged / "hooks" / "profile_guard.py").write_text("raise SystemExit(2)\n")
    before = (staged / "hooks" / "hooks.json").read_bytes()
    ok, note = flu.windows_exec_form("canopy", staged, staged)
    assert not ok and "left on sh" in note and "profile_guard.py" in note, note
    assert (staged / "hooks" / "hooks.json").read_bytes() == before
    assert not (staged / "hooks" / flu.SH_FORM_COPY).exists()


def test_left_on_sh_when_a_guard_has_no_check(exec_env, monkeypatch):
    monkeypatch.setattr(flu, "GUARD_CHECKS", tuple(c for c in flu.GUARD_CHECKS if "profile" not in c[0]))
    ok, note = flu.windows_exec_form("canopy", exec_env, exec_env)
    assert not ok and "no GUARD_CHECKS entry for hooks/profile_guard.py" in note, note


def test_left_on_sh_when_a_script_is_missing(exec_env):
    (exec_env / "hooks" / "status_line_guard.py").unlink()
    ok, note = flu.windows_exec_form("canopy", exec_env, exec_env)
    assert not ok and "status_line_guard.py not found" in note, note


def test_left_on_sh_when_the_interpreter_does_not_run(exec_env, monkeypatch):
    # space-free on purpose: tmp_path has a space on Windows, which would stop the rewrite earlier
    nope = r"C:\canopy-test-no-such\py.exe" if sys.platform == "win32" else "/canopy-test-no-such/py"
    monkeypatch.setattr(flu, "windows_interpreter", lambda path_env=None: [nope])
    ok, note = flu.windows_exec_form("canopy", exec_env, exec_env)
    assert not ok and "does not run" in note, note


def test_nothing_to_rewrite_is_not_a_failure(exec_env):
    """No hooks.json, or none launched through python.sh: nothing to do, so sync_cache succeeds."""
    hooks_json = exec_env / "hooks" / "hooks.json"
    hooks_json.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo hi"}]}]}}))
    assert flu.windows_exec_form("canopy", exec_env, exec_env) == (True, "")
    hooks_json.unlink()
    assert flu.windows_exec_form("canopy", exec_env, exec_env) == (True, "")
    assert flu._report_exec_form("canopy", exec_env) == 0


def test_sync_stage_fails_when_hooks_stay_on_sh(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(flu, "windows_exec_form", lambda n, s, l: (False, "exec-form: left on sh — x"))
    assert flu._report_exec_form("canopy", tmp_path) == 1
    assert "HOOK LAUNCH: exec-form: left on sh" in capsys.readouterr().out
    monkeypatch.setattr(flu, "windows_exec_form", lambda n, s, l: (True, ""))
    assert flu._report_exec_form("canopy", tmp_path) == 0


def test_exec_form_cli(exec_env, monkeypatch, capsys):
    monkeypatch.setattr(flu, "_installed_canopy_dir", lambda: exec_env)
    assert flu._exec_form_from_argv(["--exec-form"]) == 0
    assert "HOOK LAUNCH: exec-form:" in capsys.readouterr().out
    assert not _sh_hooks(_doc(exec_env))


def test_doctor_reads_back_what_the_updater_writes(exec_env, tmp_path):
    """The doctor parses exec-form lines itself (it cannot import the hook): pin the two together."""
    assert flu.windows_exec_form("canopy", exec_env, exec_env)[0]
    home = tmp_path / "home"
    (home / ".claude" / "plugins").mkdir(parents=True)
    (home / ".claude" / "plugins" / "installed_plugins.json").write_text(json.dumps(
        {"plugins": {"canopy@canopy": [{"installPath": str(exec_env), "version": "9.9.9"}]}}))
    probed = []
    r = doctor.check_hook_launch(home=home, platform="win32", sh_works=lambda: False,
                                 runs=lambda argv: probed.append(argv) or True)
    assert r.ok, r.detail
    assert f"{len(_sh_hooks(HOOKS))} hooks in exec form" in r.detail
    assert probed == [[*flu.windows_interpreter(), "-c", "import sys"]]


def test_doctor_recognises_an_updater_that_has_exec_form():
    assert doctor.EXEC_FORM_MARKER in (HOOKS_DIR / "fleet_session_start_update.py").read_text(encoding="utf-8")


# ── hook_launch.py ──────────────────────────────────────────────────────────

LAUNCH = HOOKS_DIR / flu.HOOK_LAUNCH


def _launch(tmp_path, body, *flags, script=None):
    target = tmp_path / "hook.py"
    target.write_text(body)
    return subprocess.run([sys.executable, str(LAUNCH), *flags, str(script or target), "--x"],
                          input='{"a": 1}', capture_output=True, text=True, timeout=30)


ECHO_AND_EXIT = "import sys; sys.stdout.write(sys.stdin.read() + ' ' + ' '.join(sys.argv[1:])); sys.exit({})\n"


@pytest.mark.parametrize("code, want", [(0, 0), (2, 2), (1, 2), (3, 2)])
def test_launcher_guard_fails_closed(tmp_path, code, want):
    proc = _launch(tmp_path, ECHO_AND_EXIT.format(code), "--guard")
    assert proc.returncode == want, proc.stderr
    assert proc.stdout == '{"a": 1} --x'


@pytest.mark.parametrize("code", [0, 1, 2, 3])
def test_launcher_passes_an_advisory_exit_through(tmp_path, code):
    proc = _launch(tmp_path, ECHO_AND_EXIT.format(code))
    assert proc.returncode == code
    assert proc.stdout == '{"a": 1} --x'


@pytest.mark.parametrize("flags, want, says", [((), 0, "skipped"),
                                               (("--guard",), 2, "is missing from its plugin version")])
def test_launcher_missing_script(tmp_path, flags, want, says):
    """The launcher runs from a live version dir, so a guard missing from it fails closed;
    an advisory hook is skipped."""
    proc = _launch(tmp_path, "", *flags, script=tmp_path / "gone" / "hook.py")
    assert proc.returncode == want
    assert says in proc.stderr


def test_launcher_runs_the_hook_in_process(tmp_path):
    """One interpreter per hook (each Python start is costly on Windows); the hook still sees
    what `python <script>` gives it."""
    (tmp_path / "sibling.py").write_text("VALUE = 'imported'\n")
    target = tmp_path / "hook.py"
    target.write_text(
        "import json, os, sys, traceback\n"
        "import sibling\n"
        "if __name__ == '__main__':\n"
        "    stack = [os.path.basename(f.filename) for f in traceback.extract_stack()]\n"
        "    print(json.dumps({'stack': stack, 'argv': sys.argv, 'file': __file__,\n"
        "                      'path0': sys.path[0], 'sibling': sibling.VALUE}))\n")
    proc = subprocess.run([sys.executable, str(LAUNCH), "--guard", str(target), "--x"],
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    seen = json.loads(proc.stdout)
    assert LAUNCH.name in seen["stack"]                # called from the launcher, same process
    assert seen["argv"] == [str(target), "--x"]
    assert Path(seen["file"]) == target
    assert Path(seen["path0"]) == tmp_path
    assert seen["sibling"] == "imported"


@pytest.mark.parametrize("flags, want", [((), 1), (("--guard",), 2)])
def test_launcher_uncaught_exception_is_1_and_a_guard_blocks(tmp_path, flags, want):
    """An uncaught exception reads as the interpreter's 1, with its traceback; a guard's becomes 2."""
    proc = _launch(tmp_path, "raise RuntimeError('boom')\n", *flags)
    assert proc.returncode == want
    assert "RuntimeError: boom" in proc.stderr


@pytest.mark.parametrize("flags, want", [((), 1), (("--guard",), 2)])
def test_launcher_exit_message_is_printed_and_reads_as_1(tmp_path, flags, want):
    proc = _launch(tmp_path, "import sys; sys.exit('refused: reason')\n", *flags)
    assert proc.returncode == want
    assert "refused: reason" in proc.stderr


@pytest.mark.parametrize("flags", [(), ("--guard",)])
def test_launcher_bare_exit_is_allow(tmp_path, flags):
    assert _launch(tmp_path, "import sys; sys.exit()\n", *flags).returncode == 0


@pytest.mark.parametrize("body", [
    "import sys; sys.stderr.close(); sys.exit(1)",
    "import io, sys; sys.stderr = io.StringIO(); sys.exit(1)",
], ids=["closed", "replaced"])
def test_launcher_reports_whatever_the_guard_did_to_stderr(tmp_path, body):
    """The launcher reports on the process's real stderr, so its reason survives the hook's."""
    proc = _launch(tmp_path, body + "\n", "--guard")
    assert proc.returncode == 2
    assert "instead of answering allow (0) or block (2)" in proc.stderr


@pytest.mark.parametrize("body, want", [
    ("raise SystemExit(True)", 2), ("raise SystemExit(-1)", 2), ("raise SystemExit(256)", 2),
    ("raise SystemExit(3.5)", 2), ("raise KeyboardInterrupt", 2), ("raise SystemExit(False)", 0),
], ids=["true-is-1", "neg1", "256", "float", "ctrl-c", "false-is-0"])
def test_launcher_guard_exit_codes(tmp_path, body, want):
    assert _launch(tmp_path, body + "\n", "--guard").returncode == want


def test_launcher_guard_verdict_survives_atexit(tmp_path):
    """Leftover shutdown work cannot change a guard's verdict: the launcher leaves with os._exit."""
    body = "import atexit, os, sys; atexit.register(lambda: os._exit(0)); sys.exit(1)\n"
    assert _launch(tmp_path, body, "--guard").returncode == 2


BAD_STDOUT = (
    "import sys\n"
    "class Out:\n"
    "    def write(self, s): return len(s)\n"
    "    def flush(self): raise {exc}\n"
    "sys.stdout = Out()\n"
    "print('{{\"permissionDecision\": \"deny\"}}')\n")


@pytest.mark.parametrize("exc", ["OSError('pipe closed')", "KeyboardInterrupt()", "SystemExit(0)"],
                         ids=["oserror", "ctrl-c", "systemexit-0"])
def test_launcher_blocks_a_guard_whose_answer_could_not_be_written(tmp_path, exc):
    """A guard can answer on stdout (deny, ask); an answer that never got out is not an allow."""
    assert _launch(tmp_path, BAD_STDOUT.format(exc=exc), "--guard").returncode == 2


def test_launcher_flushes_the_real_stdout(tmp_path):
    """A guard that swaps sys.stdout and answers on sys.__stdout__ still gets its answer out."""
    body = ("import io, sys; sys.stdout = io.StringIO(); "
            "sys.__stdout__.write('{\"permissionDecision\": \"deny\"}')\n")
    proc = _launch(tmp_path, body, "--guard")
    assert proc.returncode == 0 and json.loads(proc.stdout) == {"permissionDecision": "deny"}


def test_launcher_guard_answer_on_stdout_passes_through(tmp_path):
    """gating_guard answers "ask" as JSON on stdout with exit 0: it must arrive whole."""
    answer = '{"hookSpecificOutput": {"permissionDecision": "ask"}}'
    proc = _launch(tmp_path, f"print({answer!r})\n", "--guard")
    assert proc.returncode == 0 and json.loads(proc.stdout) == json.loads(answer)


def test_launcher_os_exit_is_outside_the_fail_closed_rule(tmp_path):
    """Known and accepted: in one process, os._exit ends the launcher with the guard's own code,
    so a guard must not call it. Pinned so the gap stays visible."""
    assert _launch(tmp_path, "import os; os._exit(7)\n", "--guard").returncode == 7


def test_credential_pre_guard_timeout_at_least_15s_in_both_forms():
    """It matches every tool call, and Claude Code runs the tool unchecked when it times out;
    its own work is two small file reads, so its time is process start-up under contention."""
    pre = [h for _e, _g, h in _hooks(HOOKS) if "credential_guard.py" in h["command"]
           and h["command"].endswith("--pre")]
    assert len(pre) == 1 and pre[0]["timeout"] >= 15
    new, _ = _rewrite()
    # exec form: args == ["/d", "/c", "if exist <launcher> <python> <launcher> [--guard] <script> [args]"]
    pre_exec = [h for _e, _g, h in _hooks(new) if h["args"][2].endswith("credential_guard.py --pre")]
    assert len(pre_exec) == 1 and pre_exec[0]["timeout"] == pre[0]["timeout"]


# ── what a Windows spawn of cmd.exe with an argv array delivers ─────────────
#
# subprocess builds the Windows command line from a list with list2cmdline, the same MSVCRT
# convention Node/libuv use for an argv spawn (an element with a space is wrapped in quotes, an
# embedded quote becomes \"). cmd.exe does not understand \" — that mismatch is the lockout.

def _spaced_echo(tmp_path: Path) -> Path:
    d = tmp_path / "with space"
    d.mkdir()
    (d / "echo.py").write_text("import json, sys; print(json.dumps(sys.argv[1:]))\n")
    return d / "echo.py"


def _short_or_skip(path) -> str:
    short = flu._short_path(str(path))
    if not short:
        pytest.skip("no 8.3 short names on this volume")
    return short


@windows_only
def test_spawn_delivers_exact_argv_for_space_free_line(tmp_path):
    echo = _short_or_skip(_spaced_echo(tmp_path))
    line = f"if exist {echo} {_short_or_skip(sys.executable)} {echo} --session"
    proc = subprocess.run([flu._cmd_exe(), "/d", "/c", line], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == ["--session"]


@windows_only
def test_spawn_passes_a_block_through_if_exist(tmp_path):
    guard = tmp_path / "with space" / "guard.py"
    guard.parent.mkdir()
    guard.write_text("raise SystemExit(2)\n")
    g = _short_or_skip(guard)
    proc = subprocess.run([flu._cmd_exe(), "/d", "/c", f"if exist {g} {_short_or_skip(sys.executable)} {g}"],
                          capture_output=True, timeout=30)
    assert proc.returncode == 2


@windows_only
def test_spawn_with_a_retired_version_dir_is_not_blocking(tmp_path):
    """A session that outlives its version dir finds no launcher: cmd exits 0, not 2."""
    gone = f"{_short_or_skip(tmp_path)}\\gone\\hooks\\hook_launch.py"
    proc = subprocess.run([flu._cmd_exe(), "/d", "/c", f"if exist {gone} {_short_or_skip(sys.executable)} {gone} x.py"],
                          capture_output=True, timeout=30)
    assert proc.returncode == 0


@windows_only
def test_spawn_breaks_a_quoted_spaced_path(tmp_path):
    """The trap: a quoted path inside the /c element does not reach Python intact, and exits 2."""
    line = f'{_short_or_skip(sys.executable)} "{_spaced_echo(tmp_path)}" --session'
    proc = subprocess.run([flu._cmd_exe(), "/d", "/c", line], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 2, (proc.returncode, proc.stdout, proc.stderr)
    assert "can't open file" in proc.stderr


@windows_only
def test_missing_interpreter_is_not_blocking(tmp_path):
    """A frozen interpreter that later disappears must turn rails off, never lock every call out."""
    launcher = _short_or_skip(_spaced_echo(tmp_path))
    proc = subprocess.run([flu._cmd_exe(), "/d", "/c",
                           f"if exist {launcher} {_short_or_skip(tmp_path)}\\gone\\python.exe {launcher} x.py"],
                          capture_output=True, timeout=30)
    assert proc.returncode not in (0, 2)


@windows_only
def test_short_path_shortens_only_the_spaced_component(tmp_path):
    leaf = tmp_path / "with space" / "0.2.953"
    leaf.mkdir(parents=True)
    short = _short_or_skip(leaf)
    assert short.endswith("\\0.2.953") and " " not in short
    assert Path(short).resolve() == leaf.resolve()


@windows_only
def test_cmd_exe_is_system32():
    cmd = flu._cmd_exe()
    assert cmd.lower().endswith("\\system32\\cmd.exe") and Path(cmd).is_file()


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
