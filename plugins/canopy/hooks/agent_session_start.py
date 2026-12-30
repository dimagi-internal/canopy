#!/usr/bin/env python3
"""SessionStart: set up an agent session the way the cloud runner does.

Every agent's secrets live in the Canopy vault on canopy-web. For an agent session
(`$CANOPY_AGENT`, set by every agent repo's .claude/settings.json) this hook

* opens the person's LOCAL turn when the session is theirs on a registered private runner,
* stages the credentials the agent BORROWS (`canopy agent stage-delegated`),
* sets up the agent's Google login on this computer the first time, and
* keeps `~/.<slug>/.env` current: `canopy cred sync` re-writes it from the vault when the
  values changed, checked at most every 5 minutes per agent,
* says which commands the rails refuse most often, each with the one that works, and
* keeps Playwright from printing a live login in this session's Bash calls
  (`hide_call_log_values.cjs`, loaded into Node through NODE_OPTIONS).

It never writes on a runner that keeps secrets off disk (`$CANOPY_AGENT_ENV_FILE` set: the
turn's env is that per-turn file, and the hook leaves it alone).

Inert everywhere else: no CANOPY_AGENT (a human's own project) -> exits 0 silently.
Fail-open: any failure prints ONE line of context and exits 0.

stdlib only — runs under the harness's python3, with no `orchestrator` on sys.path.
"""
import json
import os
import shlex
import shutil
import subprocess
import sys
import time


#: The commands sessions are refused for again and again, each with the one that works: (what is
#: refused, what to run). A refusal drops the WHOLE call, so knowing beforehand saves the harmless
#: half too. Keep it to about five: every agent session reads it. What was refused in most sessions
#: Canopy Brain read (its finding 634) is what is here; nothing counts refusals yet.
#: tests/test_agent_session_start_hook.py runs both columns through the rails themselves.
OFTEN_REFUSED = (
    ("ps aux", "canopy stop <name> --list"),
    ("env | grep FOO", "env | cut -d= -f1 | grep FOO"),
    ("sleep 720", "canopy wait pr <n>"),
    ("git worktree add /tmp/x", "git worktree add $(mktemp -d) origin/main --detach"),
)


def tell_often_refused() -> None:
    print("canopy: a refused command drops the whole call. Refused most often, and what works: "
          + "; ".join(f"`{no}` → `{yes}`" for no, yes in OFTEN_REFUSED) + ".")


def stage_delegated(canopy: str, slug: str) -> None:
    """Stage the credentials this agent BORROWS (`canopy agent stage-delegated`):
    today the Salesforce identity lent to it, which chrome-sales
    reads from ~/.canopy/delegated/<slug>/chrome-sales/ in agent sessions. Silent
    when it worked or there is nothing to stage; one line when it failed."""
    try:
        r = subprocess.run([canopy, "agent", "stage-delegated", "--slug", slug],
                           capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"canopy: could not stage {slug}'s delegated credentials ({type(e).__name__})")
        return
    if r.returncode != 0:
        why = ((r.stderr or "").strip().splitlines() or ["no output"])[-1][:200]
        print(f"canopy: could not stage {slug}'s delegated credentials ({why})")


def sync_env(canopy: str, slug: str) -> None:
    """`canopy cred sync`: re-write ~/.<slug>/.env iff the agent's vault changed (throttled,
    one cheap probe when due). Silent when nothing changed; one line when it re-wrote or failed.

    Never on a runner that handed this turn `$CANOPY_AGENT_ENV_FILE`: that file IS the
    turn's env (written at claim, removed when the turn ends), and a sync would write a
    persistent `~/.<slug>/.env` beside it — the copy the runner keeps off disk."""
    if os.environ.get("CANOPY_AGENT_ENV_FILE", "").strip():
        return
    try:
        # Room for the one Gmail call that checks a Google login newly taken from the vault.
        r = subprocess.run([canopy, "cred", "sync", "--agent", slug], capture_output=True,
                           text=True, timeout=75)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"canopy: could not check {slug}'s env against its vault ({type(e).__name__})")
        return
    last = ((r.stderr or "").strip().splitlines() or [""])[-1][:300]
    if r.returncode != 0:
        print(f"canopy: {slug}'s ~/.{slug}/.env may be stale — {last or 'cred sync failed'}")
    elif "re-injected from canopy-web" in last:
        print(f"canopy: {slug}'s credentials changed on canopy-web — re-wrote ~/.{slug}/.env")
    if "Google login" in last:
        print(f"canopy: {last.split('; ', 1)[-1]}")


def tell_gaps(slug: str) -> None:
    """Say what the agent's vaults hold that the runner could not hand this turn, and why
    (`$CANOPY_VAULT_GAPS`: names and reasons, never a value). Silent when everything arrived."""
    gaps = " ".join(os.environ.get("CANOPY_VAULT_GAPS", "").split())
    if gaps:
        print(f"canopy: not everything in {slug}'s vaults reached this turn — {gaps[:1500]}")


def google_login(canopy: str, slug: str) -> None:
    """`canopy agent google-login --if-needed` inside a person's LOCAL turn: the agent's
    Google login (gog's OAuth client file, its token, the account mapping) put on this
    computer the first time — canopy-web hands a licence holder the agent's login only
    during their own turn, so `canopy agent use` cannot do it beforehand. Local files only
    once it is in place (no gog call, no network). Silent when present; one line otherwise.

    Without it a licensee's first turn on a Windows laptop dies on `gog gmail search` —
    "OAuth client credentials missing" — because nothing else on the licence path writes
    gog's client file or imports the agent's login."""
    try:
        r = subprocess.run([canopy, "agent", "google-login", "--slug", slug, "--if-needed",
                            "--no-verify"], capture_output=True, text=True, timeout=90)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"canopy: could not set up {slug}'s Google login here ({type(e).__name__})")
        return
    lines = [ln for ln in ((r.stdout or "") + (r.stderr or "")).strip().splitlines() if ln.strip()]
    last = (lines[-1] if lines else "")[:300]
    if r.returncode != 0:
        print(f"canopy: {slug}'s Google login is not set up on this computer — "
              f"{last or 'google-login failed'}")
    elif last and "present here" not in last and "canopy-hosted" not in last:
        print(f"canopy: {last}")


def _hook_input() -> dict:
    """SessionStart's stdin (`session_id`, `cwd`, `source`, …), or {}."""
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return {}
        data = json.loads(sys.stdin.read() or "{}")
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


#: Set by the runner app's headless engine (canopy-web runner/headless.py) on every
#: Claude it starts for a turn — the emdash engine passes `$CANOPY_TURN_ID` instead.
RUNNER_ENV_MARKERS = ("CANOPY_HEADLESS", "CANOPY_ONE_SHOT_TURN")
#: The runner app's claude-desktop / claude-cli engines put every session they open in a
#: worktree holding this channel directory (canopy-web runner/desktop.py `CHANNEL`).
#: The Claude app, not the runner, starts that session's process, so no runner env can
#: reach it: the worktree is the only mark a runner session carries there.
RUNNER_DESKTOP_CHANNEL = ".canopy-desktop"


def local_eligible(home: str, cwd: str = "", transcript: str = "") -> bool:
    """Is this a person's own session on their registered private runner?

    Yes when `~/.canopy/private-runner.json` exists (`canopy agent use <slug>` registered this
    computer for local use) and the
    session is not a runner's: no `$CANOPY_TURN_ID` (a cloud turn), no confined profile,
    no headless/one-shot marker (the runner app's headless engine starts claude with
    `CANOPY_HEADLESS=1 CANOPY_ONE_SHOT_TURN=1` and no turn id), not inside a desktop-engine
    worktree (`<cwd>/.canopy-desktop/`), and not an emdash task the runner app started
    (:func:`_emdash_task_is_runners` — emdash cannot pass a turn id, so on a box that runs
    the runner app an emdash session is the runner's unless the runner left no trace of it;
    an emdash task the person starts by hand is a local turn too). A private
    runner may itself be a runner app working only for its owner: its
    turns are already turns, and a second, local one would switch their credential reads
    from the runner to the license."""
    if not os.path.isfile(os.path.join(home, ".canopy", "private-runner.json")):
        return False
    if os.environ.get("CANOPY_TURN_ID", "").strip() or os.environ.get("CANOPY_PROFILE"):
        return False
    if any(os.environ.get(v, "").strip() for v in RUNNER_ENV_MARKERS):
        return False
    if cwd and os.path.isdir(os.path.join(cwd, RUNNER_DESKTOP_CHANNEL)):
        return False
    if (os.environ.get("EMDASH_TASK_ID", "").strip()
            and os.path.isfile(os.path.join(home, ".canopy", "runner.json"))
            and _emdash_task_is_runners(home, cwd, transcript)):
        return False
    return True


#: How long after the runner leaves a pointer an emdash session it creates still counts as
#: the runner's. Far above the caller hook's 120 s claim window on purpose: a wrong "yours"
#: opens a local turn AS THE PERSON inside a runner's session, while a wrong "the runner's"
#: only leaves a hand-started session as it was before this check existed.
RUNNER_POINTER_SECONDS = 600


def _emdash_task_is_runners(home: str, cwd: str, transcript: str = "") -> bool:
    """Did the runner app start this emdash session? True unless it left no trace.

    The runner writes `caller/pending/<task>.json` BEFORE it asks emdash to create the task
    (canopy-web runner/canopy_runner/execute.py), and the caller hook turns it into
    `caller/by-task/<task>.json` at the first prompt. So at SessionStart a runner session has
    a pointer or a record under its task name — or, when emdash renamed the task, a fresh
    pointer under the name the runner asked for, until it repoints. Any of those, or a task
    name this cannot work out, means the runner's. Nothing at all means a person started it."""
    caller = os.path.join(home, ".canopy", "caller")
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from caller_context import task_candidates  # noqa: PLC0415 — sibling hook, stdlib only
        names = task_candidates(transcript, cwd)
    except Exception:  # noqa: BLE001 — cannot tell: the runner's, as before
        return True
    if not names:
        return True
    for name in names:
        for sub in ("pending", "by-task"):
            if os.path.isfile(os.path.join(caller, sub, f"{name}.json")):
                return True
    try:
        now = time.time()
        for entry in os.scandir(os.path.join(caller, "pending")):
            if entry.name.endswith(".json") and now - entry.stat().st_mtime < RUNNER_POINTER_SECONDS:
                return True
    except OSError:
        pass
    return False


def open_local_turn(canopy: str, slug: str, data: dict, env_file: str) -> str:
    """Open this session's LOCAL turn (`canopy local open`) and export its id, so every
    later canopy call in the session — a credential read above all — names it. Returns
    the turn id, or "" (one line printed saying why). Never fails the session."""
    session_id = str(data.get("session_id") or os.environ.get("CLAUDE_CODE_SESSION_ID") or "").strip()
    if not session_id:
        return ""
    try:
        r = subprocess.run([canopy, "local", "open", "--slug", slug, "--session-id", session_id,
                            "--cwd", str(data.get("cwd") or os.getcwd()),
                            "--transcript", str(data.get("transcript_path") or "")],
                           capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"canopy: could not open a local turn for {slug} ({type(e).__name__})")
        return ""
    if r.returncode != 0:
        why = ((r.stderr or "").strip().splitlines() or ["no output"])[-1][:300]
        print(f"canopy: this session is not a local turn of {slug} — {why}")
        return ""
    try:
        state = json.loads((r.stdout or "").strip().splitlines()[-1])
        turn_id = str(state["turn_id"])
    except (ValueError, KeyError, IndexError):
        print(f"canopy: `canopy local open` gave no turn for {slug}")
        return ""
    if env_file:
        try:
            with open(env_file, "a", encoding="utf-8") as fh:
                fh.write(f"export CANOPY_TURN_ID={shlex.quote(turn_id)}\n"
                         f"export CANOPY_AGENT_SLUG={shlex.quote(slug)}\n"
                         "export CANOPY_LOCAL_TURN=1\n")
        except OSError as e:
            print(f"canopy: could not export the local turn to the session env ({e})")
    print(f"canopy: local turn of {slug} on private runner {state.get('private_runner') or '?'} — "
          f"{state.get('turn_mode') or '?'} ({state.get('turn_mode_basis') or ''}) — "
          f"{state.get('url') or turn_id}")
    return turn_id


def hide_call_log_values(env_file: str) -> None:
    """Load hide_call_log_values.cjs into every Node process this session's Bash calls start.

    From a copy under ~/.canopy: Node refuses to start when a --require file is gone, and an
    update removes this plugin version's directory while sessions still run. The line is read
    before each command, so it checks the copy each time, keeps a NODE_OPTIONS that is already
    set, and always succeeds (a failing line there would stop the command)."""
    if not env_file or os.name == "nt":  # PowerShell drops the whole env file over an `if`
        return
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "hide_call_log_values.cjs"), "rb") as fh:
            code = fh.read()
        path = os.path.join(os.path.expanduser("~"), ".canopy", "node", "hide_call_log_values.cjs")
        try:
            with open(path, "rb") as fh:
                current = fh.read() == code
        except OSError:
            current = False
        if not current:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = f"{path}.{os.getpid()}.tmp"
            with open(tmp, "wb") as fh:
                fh.write(code)
            os.replace(tmp, path)
        option = '--require="' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'
        with open(env_file, "a", encoding="utf-8") as fh:
            fh.write(f"if [ -r {shlex.quote(path)} ]; then case \"${{NODE_OPTIONS:-}}\" in "
                     "*hide_call_log_values.cjs*) ;; "
                     f"*) export NODE_OPTIONS=\"${{NODE_OPTIONS:+$NODE_OPTIONS }}\"{shlex.quote(option)} ;; "
                     "esac; fi\n")
    except OSError as e:
        print(f"canopy: Playwright errors may print live cookies in this session ({e})")


def log_reading_profile(canopy: str) -> None:
    """Give a cloud machine the AWS CLI profile that reads the server logs. A fresh machine has none, and an agent that
    may read them takes that to mean it may not. The profile holds no keys: canopy-web decides at each use."""
    path = os.environ.get("AWS_CONFIG_FILE") or os.path.join(os.path.expanduser("~"), ".aws", "config")
    try:
        with open(path, encoding="utf-8") as fh:
            if "[profile labs-read]" in fh.read():
                return
    except (OSError, ValueError):
        pass
    try:
        subprocess.run([canopy, "aws", "profile", "--role", "labs-read"], stdin=subprocess.DEVNULL,
                       capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        pass


def main() -> int:
    slug = os.environ.get("CANOPY_AGENT", "").strip()
    env_file = os.environ.get("CLAUDE_ENV_FILE", "").strip()
    if not slug:
        return 0
    hide_call_log_values(env_file)
    data = _hook_input()
    canopy = shutil.which("canopy")
    confined = bool(os.environ.get("CANOPY_PROFILE"))   # a caller's confined turn
    # A runner turn (it has a turn id) already had its borrowed credentials staged by the
    # runner with the runner's own identity (cloud_runner._stage_salesforce). Asking again
    # here would use the agent's PAT, which /credentials/resolve refuses.
    on_runner = bool(os.environ.get("CANOPY_TURN_ID", "").strip())
    # A person's own session on their private runner: record it as a local turn FIRST, and
    # carry its id into every credential read below — that is what
    # admits a license holder, and what the read log names.
    if canopy and local_eligible(os.path.expanduser("~"), str(data.get("cwd") or os.getcwd()),
                                 str(data.get("transcript_path") or "")):
        turn_id = open_local_turn(canopy, slug, data, env_file)
        if turn_id:
            os.environ["CANOPY_TURN_ID"] = turn_id
            # The reads below are this local turn's: on a private runner they sign in
            # with the box's own key (orchestrator/private_runner_session.py).
            os.environ["CANOPY_LOCAL_TURN"] = "1"
            if not confined:
                google_login(canopy, slug)
    if not confined:
        tell_often_refused()
    if on_runner and not confined:
        tell_gaps(slug)
        if canopy and "CANOPY_REQUESTED_BY" in os.environ:   # set on every cloud machine's turn, and nowhere else
            log_reading_profile(canopy)
    if canopy and not confined and not on_runner:
        stage_delegated(canopy, slug)
    if canopy and not confined:
        sync_env(canopy, slug)
    return 0


if __name__ == "__main__":
    sys.exit(main())
