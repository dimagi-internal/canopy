"""Suite-wide isolation.

The macOS keyring check (`agent_email.session_keyring_problems`) reads launchd's
environment and the real home's agent .env files. Left live, every preflight-based
test would pass or fail by the developer's own Mac setup — so it is off by default here
and switched on, with every input faked, only by the tests that are about it.
"""
import atexit
import importlib.util
import itertools
import os
import shutil
import socketserver
import tempfile
import webbrowser
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def missing_packages(found=importlib.util.find_spec) -> str:
    """What to say when this Python lacks what the suite imports: once, not as an error for every file."""
    lacks = [name for name in ("orchestrator", "playwright") if found(name) is None]
    return f"{' and '.join(lacks)} not installed here. Run the tests with: uv run --extra browser pytest" if lacks else ""


if _missing := missing_packages():
    pytest.exit(_missing, returncode=4)

from scripts import install_pre_push  # noqa: E402
from tests import docs_reads  # noqa: E402


def pytest_configure(config):
    """A test that opens a shipped page belongs to the quick docs check; this plugin sees it do so."""
    config.pluginmanager.register(docs_reads)
    if not hasattr(config, "workerinput"):
        install_pre_push.install(home=os.environ["TESTS_REAL_HOME"])


#: All a test sees of the machine it runs on. A list of what stays, because a list of what goes misses the next
#: variable a runner adds. A test that needs another sets it.
_KEPT = {"PATH", "LANG", "LANGUAGE", "TZ", "TERM", "TMPDIR", "TEMP", "TMP", "CI", "VIRTUAL_ENV", "PLAYWRIGHT_BROWSERS_PATH",
         "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "PROGRAMFILES", "PROGRAMDATA",
         # Set on purpose by whoever runs the suite: folders some tests check against, never a secret.
         "CANOPY_WEB_PATH", "CANOPY_PLUGIN_DIR", "TESTS_REAL_HOME"}
_KEPT_PREFIXES = ("LC_", "PYTEST_", "PYTHON", "COV_", "COVERAGE_", "UV_")


def clean_environment(environ, home: str) -> None:
    """Leave of `environ` what the suite has in CI, and make `home` its home folder.

    A turn, or a person's own computer, adds logins, an identity, git settings and hooks. A test that meets them
    fails there and nowhere else, or prints a live token into the transcript of the agent that ran it."""
    real = environ.get("TESTS_REAL_HOME") or environ.get("HOME") or os.path.expanduser("~")
    caches = environ.get("XDG_CACHE_HOME") or os.path.join(real, ".cache")
    for name in [n for n in environ if n.upper() not in _KEPT and not n.upper().startswith(_KEPT_PREFIXES)]:
        del environ[name]
    # Downloads, not settings: looked for in the real home, where they are.
    environ.setdefault("UV_CACHE_DIR", os.path.join(caches, "uv"))
    if os.path.isdir(browsers := os.path.join(caches, "ms-playwright")):
        environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", browsers)
    environ["TESTS_REAL_HOME"] = real       # for the test that is about what this machine has; workers inherit it
    environ["HOME"] = environ["USERPROFILE"] = home
    environ["GIT_CONFIG_NOSYSTEM"] = "1"
    if hasattr(os, "getuid") and os.stat(ROOT).st_uid != os.getuid():
        # git reads nothing in a checkout that belongs to another account unless told it may.
        environ.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="safe.directory", GIT_CONFIG_VALUE_0=str(ROOT))


def empty(folder: str) -> None:
    with os.scandir(folder) as left:
        for entry in list(left):
            shutil.rmtree(entry.path, ignore_errors=True) if entry.is_dir(follow_symlinks=False) else os.unlink(entry.path)


#: One for the whole process, not one a test: a module that keeps a path under `~` read it when it was imported.
HOME = tempfile.mkdtemp(prefix="canopy-test-home.")
atexit.register(shutil.rmtree, HOME, ignore_errors=True)
clean_environment(os.environ, HOME)
# In trial mode, offline: neither a test nor a process it starts, whatever `env` that is given, reaches
# canopy-web or GitHub (tests/test_trial_mode.py). A test about real sending sets CANOPY_TRIAL=0.
os.environ["CANOPY_TRIAL"] = "offline"
import orchestrator  # noqa: E402,F401 — importing it installs the hold

# `server.shutdown()` waits for the server's next look at its stop flag: half a second unless told
# otherwise, at the end of every test that runs a fake one.
socketserver.BaseServer.serve_forever.__defaults__ = (0.01,)


def pytest_terminal_summary(terminalreporter):
    """CI only warns about a failed advisory check, so say it here too: nobody has to prove it is not theirs."""
    failed = [r for r in terminalreporter.stats.get("failed", []) if "advisory" in r.keywords]
    if failed:
        rest = len(terminalreporter.stats.get("failed", [])) + len(terminalreporter.stats.get("error", [])) - len(failed)
        terminalreporter.write_line(
            f"{len(failed)} of these are advisory and block no merge ({'nothing else failed' if not rest else f'{rest} others do'}). "
            "Which of them fail on main: gh issue list --label advisory-checks --state open", yellow=True)


@pytest.fixture(scope="session")
def _empty_folders(tmp_path_factory):
    """Paths under one folder, not a `mktemp` each: that lists the whole folder every time, for all
    11,000 tests. Nothing is there until a test writes it."""
    root = tmp_path_factory.mktemp("empty")
    return (root / str(n) for n in itertools.count())


@pytest.fixture(autouse=True)
def _home_is_empty_again():
    """What a test leaves in its home folder is gone before the next one."""
    yield
    empty(HOME)


@pytest.fixture(autouse=True)
def _no_test_opens_a_real_browser(monkeypatch):
    """A test that reaches `webbrowser` puts tabs in the developer's own Chrome, and only on
    their Mac: CI has no browser, so it stays green. Stop the call and fail the test. This
    records and fails at teardown rather than raising, because callers rightly swallow a
    browser that won't open, which would hide it. A test about opening fakes the seam its
    module offers (e.g. `act_as_cli.OPEN_URL`)."""
    opened = []

    def record(url, *args, **kwargs):
        opened.append(url)
        return True

    for name in ("open", "open_new", "open_new_tab"):
        monkeypatch.setattr(webbrowser, name, record)
    yield
    if opened:
        pytest.fail(f"this test tried to open a real browser: {opened}")


@pytest.fixture(autouse=True)
def _keyring_check_off_by_default(monkeypatch):
    from orchestrator import agent_email

    monkeypatch.setattr(agent_email, "_PLATFORM", "linux")


@pytest.fixture(autouse=True)
def _machine_mode_unknown_by_default(monkeypatch):
    """How this machine runs an agent (`cred_cli.machine_mode`) picks preflight fix lines.
    Live, it reads the developer's own canopy-web access (and its on-disk cache), so a fix
    line would depend on whose laptop runs the suite. "unknown" — today's wording — unless
    a test sets it."""
    from orchestrator import agent_email

    monkeypatch.setattr(agent_email, "machine_mode", lambda slug: "unknown")


@pytest.fixture(autouse=True)
def _canopy_web_session_source_off_by_default(monkeypatch):
    """The canopy-web session source joins the default set whenever a PAT resolves —
    which it does on any developer laptop. Keep it out unless a test opts in, so no
    test reaches the network or depends on the developer's token."""
    monkeypatch.setenv("CANOPY_SESSION_WEB", "0")


@pytest.fixture(autouse=True)
def _no_ambient_agent_identity(monkeypatch):
    """`$CANOPY_AGENT` / `$CANOPY_AGENT_SLUG` mark a session as an agent's, which
    changes which canopy-web PAT resolves (and makes DDD writes refuse the operator's
    token). A suite run inside an agent turn inherits them — so clear them, and let
    the tests about agent identity set them explicitly."""
    monkeypatch.delenv("CANOPY_AGENT", raising=False)
    monkeypatch.delenv("CANOPY_AGENT_SLUG", raising=False)
    monkeypatch.delenv("CANOPY_ALLOW_OPERATOR_IDENTITY", raising=False)


@pytest.fixture(autouse=True)
def _no_ambient_dispatched_turn(monkeypatch, _empty_folders):
    """A dispatched turn's caller envelope also marks the session as an agent's,
    and is found from env or — on a laptop — from the emdash task the
    cwd belongs to. A suite run inside a turn would inherit the real one, so point
    the envelope root at an empty dir and clear the env that names a turn."""
    from orchestrator import canopy_web, provenance

    for var in ("CANOPY_CALLER", "CANOPY_TURN_ID", "CANOPY_SESSION_ID", "CANOPY_SCOPED_TURN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(provenance, "CALLER_ROOT", next(_empty_folders))
    # Nor a runner-left scoped caller token: it would make every
    # resolve in a project-repo worktree act as that conversation's asker.
    scoped = next(_empty_folders)
    monkeypatch.setattr(canopy_web, "scoped_root", lambda: scoped)
    canopy_web._reset_identity_announcements()


@pytest.fixture(autouse=True)
def _no_ambient_device_key(monkeypatch, _empty_folders):
    """A resolve attaches a DPoP proof when THIS machine holds a registered device key.
    The suite must not sign with — or create — the real one in
    ~/.canopy/device-key, so point the key dir at an empty temp dir and the Secure
    Enclave helper at nothing."""
    monkeypatch.setenv("CANOPY_DEVICE_KEY_DIR", str(next(_empty_folders)))
    monkeypatch.setenv("CANOPY_DEVICE_KEY_BIN", "/nonexistent/canopy-device-key")
    # Nor probe a real EC2 instance metadata service (aws-iam): a closed
    # local port refuses at once, so "not EC2" costs nothing and a CI VM's IMDS is never hit.
    monkeypatch.setenv("CANOPY_AWS_IMDS_URL", "http://127.0.0.1:9")
    from orchestrator import device_key_aws
    device_key_aws._reset_cache()
    # Nor reuse (or delete) a real runner token this machine cached.
    from orchestrator import runner_session
    monkeypatch.setattr(runner_session, "CACHE", next(_empty_folders) / "t.json")
    # Nor a turn-scoped agent login cached by a real turn (turn_agent_token).
    from orchestrator import turn_agent_token
    monkeypatch.setattr(turn_agent_token, "CACHE_DIR", next(_empty_folders))


_LOOPBACK = {"127.0.0.1", "localhost", "::1", ""}


@pytest.fixture(autouse=True)
def _no_real_network(request, monkeypatch):
    """No test reaches a real host. The suite hides the device key (above) but not the
    developer's token, so a test that falls through to the real transport asks PRODUCTION
    canopy-web as that person with no device proof — and a device-bound agent's owner
    gets a "Resolve refused: bad or missing device proof" alert for it (for example,
    test_agent_bootstrap's vault read of the gog clients). A
    non-loopback urlopen fails here the way an unreachable host does, so fail-open code
    takes its offline path. Mark a test ``real_network`` to let it out."""
    if request.node.get_closest_marker("real_network"):
        monkeypatch.setenv("CANOPY_TRIAL", "0")
        return
    import urllib.error
    import urllib.parse
    import urllib.request

    real = urllib.request.urlopen

    def guarded(url, *a, **k):
        full = url.full_url if isinstance(url, urllib.request.Request) else str(url)
        host = urllib.parse.urlsplit(full).hostname or ""
        if host not in _LOOPBACK:
            raise urllib.error.URLError(f"tests do not reach {host} (tests/conftest.py)")
        return real(url, *a, **k)

    monkeypatch.setattr(urllib.request, "urlopen", guarded)


@pytest.fixture(autouse=True)
def _write_identity_readback_off_by_default(monkeypatch):
    """Every write with a resolved token first reads `/api/me/` back.
    Tests that fake the transport and count its calls are about their own route, so
    the read-back is off unless a test asks for it via `real_identity_readback`."""
    from orchestrator import canopy_web

    monkeypatch.setattr(canopy_web, "announce_identity", lambda base, tok, transport: "")


@pytest.fixture
def real_identity_readback(monkeypatch):
    """Opt a test back into the real `/api/me/` read-back on writes."""
    from orchestrator import canopy_web

    monkeypatch.setattr(canopy_web, "announce_identity", canopy_web._announce_identity_impl)


@pytest.fixture(autouse=True)
def _stub_narrative_source_push(request, monkeypatch):
    """Every narrative post / video upload pins its iteration sources to
    canopy-web, and every pull restores them (scripts/ddd/sources.py). Tests
    about something else must not reach the network for that, so the push is a
    recorder here (calls land in ``request.node.pushed_sources``) and the list a
    pull reads is empty. Mark a test ``real_sources`` to exercise
    the real push with its own injected transport."""
    if request.node.get_closest_marker("real_sources"):
        return
    try:
        from scripts.ddd import sources
    except Exception:  # noqa: BLE001 — a suite that cannot import the DDD scripts
        return
    calls: list = []
    request.node.pushed_sources = calls

    def _record(slug, review_id, files, **_kw):
        calls.append((slug, review_id, dict(files)))
        return {role: {"reused": False} for role in files}

    monkeypatch.setattr(sources, "push_sources", _record)
    monkeypatch.setattr(sources, "list_sources", lambda *a, **k: [])
