"""Trial mode (`CANOPY_TRIAL=1`): a write is printed and not sent, and the command stops there.

Held: every request that is not a plain read, to any host but this machine; `gh` calls not known to
read, `gog` (mail, Docs) likewise, and `git push` to another machine. Reads go out;
`CANOPY_TRIAL=offline` holds those too, which is how this repo's tests run. What is not recognised
counts as a write.

`orchestrator/__init__.py` installs it, so the CLI, `python -m orchestrator.x` and the scripts that
import the package all have it. Two seams see everything the package sends: `OpenerDirector.open`, under
every `urlopen` and every opener, and `subprocess.Popen`. A child process gets the variable whatever `env` it is
given, and a stand-in for each tool just before the real one on its PATH, so a shell script it runs is
held as well. stdlib only, and runnable alone: the stand-ins in `trial_bin/` call this file.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

VAR = "CANOPY_TRIAL"
#: The exit code of a command stopped at a write. No other canopy command uses it.
EXIT_HELD = 97
BIN = Path(__file__).resolve().parent / "trial_bin"
TOOLS = ("gh", "gog")
_SCHEME = "canopy-trial-not-sent"
_LOOPBACK = {"127.0.0.1", "localhost", "::1", ""}
_held = 0


class TrialHeld(SystemExit):
    """The stop. A SystemExit, so an `except Exception` that forgives a failed request does not go on
    as if the write had been made."""


def mode(env=None) -> str:
    """"" (off), "on" or "offline". A value it does not know means on."""
    said = (os.environ if env is None else env).get(VAR, "").strip().lower()
    return "" if said in ("", "0", "off", "no", "false") else "offline" if said == "offline" else "on"


# --- on by default: canopy run from a clone, in an agent's session ---

#: How the paths of the clones end that `plugins/canopy/scripts/canopy-runtime.sh` hands to skills for real
#: work. By ending, because the folder before it moves with CLAUDE_CONFIG_DIR and HOME.
_RESOLVER_CLONES = ("plugins/marketplaces/canopy", "emdash-projects/canopy", "emdash/repositories/canopy")
#: The resolver leaves this in the git folder of any checkout it hands out, wherever that is.
_HANDED_OUT = "canopy-runtime-handed-out"


def _handed_out(root: Path) -> bool:
    git = root / ".git"
    try:
        if git.is_file():
            git = root / git.read_text(encoding="utf-8").partition("gitdir:")[2].strip()
        return (git / _HANDED_OUT).exists()
    except (OSError, ValueError):
        return True                                         # cannot tell: then it is real use


def trial_by_default(env, root: Path, prefix: str, cwd: str, argv0: str) -> bool:
    """Whether an unset variable means a trial: an agent's session running canopy's source out of a git
    checkout that is not for real use. In every doubt it is real use, so no trial. A canopy installed from a
    clone, editable or not, is real; so is any clone the resolver hands out. A person has no agent's session."""
    if not any(env.get(k, "").strip() for k in ("CANOPY_AGENT", "CANOPY_AGENT_SLUG", "CANOPY_TURN_ID")):
        return False
    named, root = root, root.resolve()
    if not (root / ".git").exists() or _handed_out(root):
        return False
    if any(p.as_posix().endswith("/" + c) for p in (named, root) for c in _RESOLVER_CLONES):
        return False
    real = [Path(env[k]) / rest for k, rest in (("CANOPY_RUNTIME_ROOT", ""), ("CLAUDE_CONFIG_DIR", _RESOLVER_CLONES[0]),
                                                ("HOME", ".claude/" + _RESOLVER_CLONES[0]), ("HOME", _RESOLVER_CLONES[1]),
                                                ("HOME", _RESOLVER_CLONES[2])) if env.get(k)]
    if root in [p.resolve() for p in real]:                 # one of them may be a link to this clone
        return False

    def inside(path) -> bool:
        path = Path(path).resolve()
        return path == root or root in path.parents

    if os.path.basename(argv0) == "canopy" and not inside(os.path.dirname(argv0)) and not _uv_run(env, prefix):
        return False                                        # a `canopy` on PATH that leads into the clone
    if inside(prefix):
        return True                                         # the clone's own .venv
    if any(p and Path(p).resolve() == root / "src" for p in env.get("PYTHONPATH", "").split(os.pathsep)):
        return True
    # `uv run --isolated` or UV_PROJECT_ENVIRONMENT, in the clone. Elsewhere it could be an agent's own
    # project that depends on this clone, and a tool installed `--editable` has an environment `uv run` did not make.
    return _uv_run(env, prefix) and inside(cwd)


def _uv_run(env, prefix: str) -> bool:
    """Whether `uv run` started this Python in the environment it made."""
    venv = env.get("VIRTUAL_ENV", "")
    return bool(env.get("UV_RUN_RECURSION_DEPTH") and venv) and Path(venv).resolve() == Path(prefix).resolve()


# --- what is a read ---

_SIGN_IN = re.compile(r"/api/(?:harness/runners/[^/]+/turns/[^/]+/agent-token|agents/[^/]+/machine-login|runner-sessions/?)")


def is_sign_in(method: str, url: str, body, headers: dict) -> bool:
    """A POST that changes nothing anyone sees and without which a read cannot be made: getting this
    machine's or turn's own short login, and asking AWS who this machine is."""
    u = urllib.parse.urlsplit(url)
    host = u.hostname or ""
    if method == "PUT":
        return host == "169.254.169.254" and u.path == "/latest/api/token"
    if method != "POST":
        return False
    if re.fullmatch(r"kms\.[a-z0-9-]+\.amazonaws\.com", host):
        op = {k.lower(): v for k, v in headers.items()}.get("x-amz-target", "")
        return bool(re.fullmatch(r"TrentService\.(?:Describe|List|Get|Derive|Decrypt)\w*", op))
    if host == "sts.amazonaws.com":
        return b"Action=GetCallerIdentity" in (body if isinstance(body, bytes) else b"")
    return bool(_SIGN_IN.fullmatch(u.path))


_GH_READS = {
    "pr": {"list", "view", "status", "checks", "diff", "checkout"}, "issue": {"list", "view", "status"},
    "run": {"list", "view", "watch", "download"}, "workflow": {"list", "view"}, "repo": {"list", "view", "clone"},
    "release": {"list", "view", "download"}, "auth": {"status", "token"}, "label": {"list"}, "secret": {"list"},
    "variable": {"list", "get"}, "cache": {"list"}, "ruleset": {"list", "view", "check"}, "config": {"get", "list"},
    "search": {"prs", "issues", "commits", "code", "repos"},
}


def gh_reads(args: list) -> bool:
    """Whether this `gh` call is known only to read."""
    if args[-1:] in (["--help"], ["-h"]) and not (args[-2:-1] or ["x"])[0].startswith("-"):
        return True
    if args and args[0] in ("--version", "version", "help"):
        return True
    words, rest = [], list(args)
    while rest and len(words) < 2:
        a = rest.pop(0)
        if a in ("-R", "--repo"):
            del rest[:1]
        elif a.startswith(("--repo=", "-R")):
            continue
        elif a.startswith("-") and words != ["api"]:
            return False
        elif words == ["api"]:
            return _api_reads([a, *rest])
        else:
            words.append(a)
    return words == ["status"] or len(words) == 2 and words[1] in _GH_READS.get(words[0], ())


#: `gog` takes its flags after the verb, so a read is told by how the call starts.
_GOG_LOCAL = ("auth list", "auth status", "auth tokens list", "--version", "version")
_GOG_READS = ("gmail search", "gmail read", "gmail get", "gmail attachment", "gmail thread get", "gmail labels list",
              "gmail settings filters list", "sheets get", *_GOG_LOCAL)


def _starts(args: list, calls) -> bool:
    return any(args[:len(c.split())] == c.split() for c in calls)


_API_LONG = {"--method": "X", "--field": "F", "--raw-field": "f", "--header": "H", "--jq": "q", "--template": "t",
             "--preview": "p", "--cache": "c", "--hostname": "c"}
_API_FLAGS = {"--paginate", "--slurp", "--silent", "--include", "--verbose", "--allow-escape-sequences"}


def _api_reads(args: list) -> bool:
    method, fields, paths, rest = "", [], [], list(args)
    while rest:
        a = rest.pop(0)
        if a.startswith("--"):
            name, eq, value = a.partition("=")
            if name in _API_FLAGS:
                continue
            key = _API_LONG.get(name)
            if not key:
                return False                                # --input, or a flag this does not know
            value = value if eq else (rest.pop(0) if rest else "")
        elif a.startswith("-") and a != "-":
            short = a[1:].lstrip("i")                       # -i takes no value, so others may follow it
            if not short:
                continue
            key, value = short[0], short[1:].removeprefix("=") or (rest.pop(0) if rest else "")
            if key not in "XFfHqtp":
                return False
        else:
            paths.append(a)
            continue
        if key == "X":
            method = value.upper()
        elif key in "Ff":
            fields.append(value)
    if paths == ["graphql"]:
        queries = [f[6:].lstrip() for f in fields if f.startswith("query=")]
        return len(queries) == 1 and method in ("", "POST") and bool(re.match(r"\{|query\b", queries[0])) \
            and not re.search(r"\b(?:mutation|subscription)\b", queries[0])
    return method in ("GET", "HEAD") or not method and not fields


# --- printing and stopping ---

_SECRET_NAME = re.compile(r"token|secret|passw|credential|authori[sz]ation|cookie|private|cipher|sealed|wrap|signature"
                          r"|(?:^|[_-])(?:pat|key|values?|env|code|assertion)$", re.I)
_SECRET_TEXT = re.compile(r"\b(?:gh[pousr]_|github_pat_|cct_|xox[a-z]-|sk-|ya29\.|eyJ|AKIA|ASIA|AIza)[\w./+=-]{6,}"
                          r"|(?<=Bearer )\S+|(?<=://)[^/@\s]+(?=@)|-----BEGIN[\s\S]*"
                          r"|(?i:(?<=token=)|(?<=secret=)|(?<=password=)|(?<=key=)|(?<=signature=))[^&\s\"']+")


def _hide(text: str) -> str:
    """`text` without anything shaped like a secret, or equal to one this process holds."""
    for name, value in os.environ.items():
        if len(value) >= 8 and re.search(r"TOKEN|SECRET|PASS|_PAT$|_KEY$", name) and "/" not in value[:1]:
            text = text.replace(value, "<hidden>")
    return _SECRET_TEXT.sub("<hidden>", text)


def _shown(v, name: str = ""):
    if name and _SECRET_NAME.search(name) and not isinstance(v, (bool, type(None))):
        return "<hidden>"
    if isinstance(v, dict):
        return {k: _shown(x, str(k)) for k, x in v.items()}
    if isinstance(v, list):
        return [_shown(x) for x in v]
    if isinstance(v, str):
        v = _hide(v)
        return v if len(v) <= 300 else f"{v[:300]}… ({len(v)} characters)"
    return v


def _body(data) -> str:
    if data is None:
        return "(none)"
    if not isinstance(data, (bytes, bytearray)):
        return "(a file, not shown)"
    try:
        doc = json.loads(data)
    except ValueError:
        doc = None
    # Not JSON (a form, a file): it cannot be told what in it is secret.
    return json.dumps(_shown(doc), ensure_ascii=False)[:4000] if isinstance(doc, (dict, list)) else f"({len(data)} bytes, not shown)"


def _url(url: str) -> str:
    u = urllib.parse.urlsplit(url)
    query = "&".join(k + "=" + str(_shown(v, k)) for k, v in urllib.parse.parse_qsl(u.query, keep_blank_values=True))
    return _hide(urllib.parse.urlunsplit((u.scheme, u.netloc, u.path, query, "")))


def _say(what: str) -> None:
    print(f"[{VAR}] not sent: {what}", file=sys.stderr)


def hold(what: str) -> TrialHeld:
    """Print one write and give the stop to raise."""
    global _held
    _held += 1
    _say(what)
    print(f"[{VAR}] Stopped here (exit {EXIT_HELD}): this is a trial, so the write was not made and there is no answer "
          f"to go on with. {VAR}=1 is set, or this is canopy run from a clone in an agent's session, where a trial is the "
          f"default. {VAR}=0 sends for real.", file=sys.stderr)
    return TrialHeld(EXIT_HELD)


def held() -> int:
    """How many writes this process has held."""
    return _held


# --- the two seams ---

def _guard_open(real):
    def guarded(self, fullurl, data=None, *a, **k):
        how = mode()
        if how:
            req = fullurl if isinstance(fullurl, urllib.request.Request) else urllib.request.Request(fullurl)
            body = data if data is not None else req.data
            method = req.get_method() if req.data is not None or body is None else (getattr(req, "method", None) or "POST")
            u = urllib.parse.urlsplit(req.full_url)
            if (u.hostname or "") not in _LOOPBACK:
                read = method in ("GET", "HEAD", "OPTIONS") or is_sign_in(method, req.full_url, body, dict(req.header_items()))
                if not read:
                    raise hold(f"{method} {_url(req.full_url)}\n  body: {_body(body)}")
                if how == "offline":
                    raise urllib.error.URLError(f"{VAR}=offline: {u.hostname} is not reached")
        return real(self, fullurl, data, *a, **k)
    return guarded


def _real(tool: str, env) -> str:
    """This machine's own `tool`: the first on PATH that is not a stand-in, as the first canopy process saw it.
    A test's fake put before it later is not it, so it runs."""
    known = env.get(f"{VAR}_{tool.upper()}", "")
    if known:
        return "" if known == "-" else known
    return shutil.which(tool, path=os.pathsep.join(p for p in _dirs(env) if Path(p).parent != BIN)) or ""


def _dirs(env) -> list:
    return (env.get("PATH") or os.defpath).split(os.pathsep)


def child_env(env, parent=None) -> dict:
    """`env` for a child of a process in trial mode. `parent` fills in what a fresh `env` leaves out."""
    env = dict(env)
    for name in (VAR, *(f"{VAR}_{t.upper()}" for t in TOOLS)):
        if name not in env and parent and name in parent:
            env[name] = parent[name]
    if not mode(env):
        return env
    dirs = [d for d in _dirs(env) if Path(d).parent != BIN]
    for tool in TOOLS:
        real = _real(tool, env)
        env[f"{VAR}_{tool.upper()}"] = real or "-"
        same = os.path.realpath(real) if real else None
        at = next((i for i, d in enumerate(dirs) if same and os.path.realpath(os.path.join(d, tool)) == same), None)
        if at is not None:
            dirs.insert(at, str(BIN / tool))
    env["PATH"] = os.pathsep.join([*dirs, str(BIN / "git")])
    # git sends a push to another machine to `trial_bin/git/git-remote-<_SCHEME>` instead.
    try:
        n = int(env.get("GIT_CONFIG_COUNT") or 0)
    except ValueError:
        n = 0
    if not any(_SCHEME in env.get(f"GIT_CONFIG_KEY_{i}", "") for i in range(n)):
        for start in ("https://", "http://", "ssh://", "git://", "git@"):
            env[f"GIT_CONFIG_KEY_{n}"], env[f"GIT_CONFIG_VALUE_{n}"] = f"url.{_SCHEME}::{start}.pushInsteadOf", start
            n += 1
        for here in ("http://127.0.0.1", "http://localhost"):
            env[f"GIT_CONFIG_KEY_{n}"], env[f"GIT_CONFIG_VALUE_{n}"] = f"url.{here}.pushInsteadOf", here
            n += 1
        env["GIT_CONFIG_COUNT"] = str(n)
    return env


def _judge(tool: str, args: list, env) -> str:
    """Why this call of a tool does not go out, or ""."""
    if not (gh_reads(args) if tool == "gh" else _starts(args, _GOG_READS)):
        return "write"
    return "offline" if mode(env) == "offline" and not (tool == "gog" and _starts(args, _GOG_LOCAL)) else ""


def _said(tool: str, args: list) -> str:
    return " ".join([tool, *(shlex.quote(_shown(a)) for a in args)])


def _guard_popen(real):
    def __init__(self, args, *a, **k):
        if mode():
            given = k.get("env")
            # Bytes in an env, or an env passed by position (nobody does), are left alone.
            if given is None or all(isinstance(x, str) for kv in given.items() for x in kv):
                k["env"] = env = child_env(os.environ if given is None else given, os.environ)
                argv = [os.fsdecode(x) for x in args] if isinstance(args, (list, tuple)) and not k.get("shell") else []
                tool = os.path.basename(argv[0]) if argv else ""
                if tool in TOOLS and mode(env):
                    found = shutil.which(argv[0], path=env["PATH"]) or ""
                    if Path(found).parent.parent == BIN or found and os.path.realpath(found) == os.path.realpath(_real(tool, env)):
                        if _judge(tool, argv[1:], env) == "write":
                            raise hold(_said(tool, argv[1:]))
        return real(self, args, *a, **k)
    return __init__


def install() -> None:
    """Hold this process's writes, and its children's, for as long as the variable says so."""
    if getattr(urllib.request.OpenerDirector.open, "_canopy_trial", False):
        return
    broken = [t for t in ("gh/gh", "gog/gog", f"git/git-remote-{_SCHEME}") if not os.access(BIN / t, os.X_OK)]
    if broken:
        sys.exit(f"[{VAR}] cannot run a trial: {', '.join(broken)} under {BIN} is missing or not executable")
    opener, init = _guard_open(urllib.request.OpenerDirector.open), _guard_popen(subprocess.Popen.__init__)
    opener._canopy_trial = init._canopy_trial = True
    urllib.request.OpenerDirector.open = opener
    subprocess.Popen.__init__ = init
    os.environ.update(child_env(os.environ))


def _default() -> bool:
    try:
        return trial_by_default(os.environ, Path(__file__).absolute().parents[2], sys.prefix, os.getcwd(),
                                (getattr(sys, "argv", None) or [""])[0])
    except (OSError, RuntimeError, ValueError):             # a folder that is gone, a loop of links
        return False


def start() -> None:
    """What importing `orchestrator` does: nothing at all, unless this is a trial."""
    if not os.environ.get(VAR, "").strip() and _default():
        os.environ[VAR] = "1"
    if mode():
        install()


def _stand_in(tool: str, args: list) -> int:
    """`trial_bin/`: a tool called by a script, below any Python that could stop."""
    if tool == "git-push":
        _say(f"git push to {_url(args[-1] if args else '')}")
        return EXIT_HELD
    real = _real(tool, os.environ)
    why = _judge(tool, args, os.environ) if mode() else ""
    if why:
        _say(_said(tool, args) + (f" ({VAR}=offline)" if why == "offline" else ""))
        return EXIT_HELD
    if not real:
        print(f"{tool}: not found", file=sys.stderr)
        return 127
    os.execv(real, [tool, *args])


if __name__ == "__main__":
    sys.exit(_stand_in(sys.argv[1], sys.argv[2:]))
