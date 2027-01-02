"""After a commit, a push or a `gh pr create`: whether somebody else's pull request looks like the same change.

Two sessions met one crash, wrote the same fix minutes apart, and the second found out after opening its pull request. The
written rule to look first did not stop that. `src/orchestrator/same_change.py` does the looking; this decides when. Used by
credential_guard.py, which runs after every Bash call; this file is only loaded for a command that names one of the three.

A branch is looked at when it first gets a commit, when its pull request is opened, and between those at most every ten
minutes; after a GitHub that did not answer in time, not at all for five. Each pull request is named once in a session, and never one this session opened itself. All that cannot be
read (the clone, GitHub, canopy's own Python) is silence. Stdlib only, Python 3.9.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

from open_pr_guard import _PR_LINE, opened

_CREATE = re.compile(r"\bgh\b(?:[^;&|\n]|\\\n)*\bpr\b(?:[^;&|\n]|\\\n)*\b(?:create|new)\b")
#: What makes or sends a commit, and the options with which it does not.
_COMMITS = {"commit", "push", "cherry-pick", "am", "revert"}
_NOT_NOW = {"--dry-run", "--help", "-h", "--abort", "--quit", "--no-commit", "--show-current-patch"}
#: After this long the look is stopped. It stops itself after 4 seconds (`same_change.BUDGET_S`).
LIMIT_S = 6
AGAIN_S = 600
#: After GitHub used up the time once, no call waits for it again for this long.
QUIET_S = 300


def _folder(command, cwd):
    """(the folder of the last of them that the command runs, whether that one opens a pull request), or ("", False)."""
    core = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "agent-core")
    if core not in sys.path:
        sys.path.append(core)
    import gating_guard as rails
    line, found = rails._Line(cwd), ("", False)
    for w, _ in rails._commands_run(command, line):
        prog, where, opens = os.path.basename(w[0]), line.cwd, False
        if _NOT_NOW & set(w):
            continue
        if prog == "git":
            i, where = rails._global_git_cwd(w, line.cwd)
            verb, rest = w[i] if i < len(w) else "", w[i + 1:]
            if verb not in _COMMITS and not (verb == "rebase" and "--continue" in rest) or verb in ("cherry-pick", "revert") and "-n" in rest:
                continue
        elif prog == "gh" and rails._gh_parts(w)[1][:2] in (["pr", "create"], ["pr", "new"]):
            opens = True
        else:
            continue
        if where and os.path.isdir(where):
            found = where, opens
    return found


def _ask(**question):
    """What `same_change.look` says, {} when it could not be asked. With the Python `canopy` itself runs in, and not through
    `canopy`, whose start alone takes a second. `-I`: nothing is imported from the folder this runs in."""
    try:
        with open(shutil.which("canopy") or "", encoding="utf-8") as f:
            # A path too long for the first line stands in the second, behind a shell.
            python = re.match(r"#!(?:/bin/sh\n'''exec' '?)?(/[^\n'\"]*?python[\d.]*)(?=['\s])", f.read(2000))
        if not python:
            return {}
        done = subprocess.run([python[1], "-I", "-m", "orchestrator.same_change"], input=json.dumps(question),
                              capture_output=True, text=True, timeout=LIMIT_S)
        said = json.loads(done.stdout) if done.returncode == 0 else {}
    except subprocess.TimeoutExpired:
        return {"slow": True}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}
    return said if isinstance(said, dict) else {}


def note(command, text, cwd, session, transcript=""):
    """What to tell the agent, or ""."""
    if not re.fullmatch(r"[\w-]{1,80}", session):
        return ""
    folder, opens = _folder(command, cwd)
    made = ["{}/{}#{}".format(*pr) for pr in _PR_LINE.findall(text)] if _CREATE.search(command) else []
    if not folder and not made:
        return ""
    path = os.path.join(tempfile.gettempdir(), f"canopy-same-work-{getattr(os, 'getuid', lambda: 0)()}-{session}.json")
    try:
        with open(path, encoding="utf-8") as f:
            kept = json.load(f)
        skip, looked, quiet = list(kept["skip"]), dict(kept["looked"]), float(kept["quiet"])
    except (OSError, ValueError, KeyError, TypeError):
        skip, looked, quiet = [], {}, 0.0
        try:
            with open(transcript, encoding="utf-8", errors="replace") as f:
                skip = ["{}/{}#{}".format(*pr) for pr in opened(f)]
        except OSError:
            pass
    skip += made
    here, said = made[-1] if made else "", {}
    if folder:
        branch = subprocess.run(["git", "-C", folder, "branch", "--show-current"], capture_output=True, text=True, timeout=3).stdout.strip()
        here = f"{os.path.realpath(folder)}@{branch}"
    if time.time() > quiet and (opens or not folder or time.time() - looked.get(here, 0) > AGAIN_S):
        said = _ask(folder=folder, skip=skip, pull="" if folder else made[-1])
        if said.get("slow"):
            quiet = time.time() + QUIET_S
        else:
            looked[here] = time.time()
        skip += said.get("named") or []
    with open(f"{path}.{os.getpid()}", "w", encoding="utf-8") as f:
        json.dump({"skip": list(dict.fromkeys(skip)), "looked": looked, "quiet": quiet}, f)
    os.replace(f"{path}.{os.getpid()}", path)
    return str(said.get("note") or "")
