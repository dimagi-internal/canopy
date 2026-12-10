"""Regression tests for scripts/live-turns.sh — the duplicate/sibling turn check.

This script has now been wrong SIX times (its header records each one), and every
version returned a confident wrong NUMBER rather than an error. That is what makes
it worth pinning: an agent reads COUNT and stands down, so a phantom duplicate
costs real work and a missed one costs a clobbered shared artifact.

Two failure modes are locked here, and they point in opposite directions:

* FIFTH — self-contamination (over-report). turn.md instructs a turn to READ the
  other sessions' transcripts, which prints the read session's first user prompt,
  command-args and all, into the reader's own transcript. A whole-file grep then
  matches the read session's scope pattern verbatim, so performing the duplicate
  check is what makes a session look like a duplicate.

* SIXTH — mid-resume blindness (under-report). Enumeration is `ps`, and a session
  being resumed has no process for a few seconds while its transcript sits on
  disk correctly scoped. That gap is precisely when a recovery dispatch fires.
"""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "plugins" / "canopy" / "scripts" / "live-turns.sh"

REF_A = "1a066d5b0f2cf45a"
REF_B = "1a043f92a7ff114d"


def _prompt(ref: str, slug: str = "hal") -> str:
    """The literal first-user-message text a /<slug>:turn --thread <ref> produces."""
    return (
        f"<command-message>{slug}:turn</command-message>"
        f"<command-name>/{slug}:turn</command-name>"
        f"<command-args>--thread {ref}</command-args>"
    )


def _write_transcript(projects: Path, sid: str, first_user: str, later_lines=()) -> Path:
    """Write a minimal jsonl transcript: one first user message, then later records."""
    import json

    d = projects / "proj"
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{sid}.jsonl"
    rows = [{"type": "system", "content": "boot"}]
    rows.append({"type": "user", "message": {"role": "user", "content": first_user}})
    for text in later_lines:
        # A tool RESULT is also a user-role record — this is the contamination vector.
        rows.append({"type": "user", "message": {"role": "user", "content": text}})
    # Compact separators, matching what Claude Code actually writes.
    f.write_text(
        "\n".join(json.dumps(r, separators=(",", ":")) for r in rows) + "\n",
        encoding="utf-8",
    )
    return f


def _run(projects: Path, session_ids, *args, self_id: str = ""):
    env = dict(os.environ)
    env["CLAUDE_PROJECTS_DIR"] = str(projects)
    env["CANOPY_LIVE_TURNS_SESSION_IDS"] = " ".join(session_ids)
    # Pin who is asking. Run from inside Claude Code, the suite would otherwise
    # inherit the REAL CLAUDE_CODE_SESSION_ID, and whether a fixture's COUNT
    # "includes you" would depend on which session ran pytest. Empty = unknown.
    env.pop("CLAUDE_CODE_SESSION_ID", None)
    env["CANOPY_LIVE_TURNS_SELF"] = self_id
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )


def _run_procs(projects: Path, procs, *args, self_id: str = ""):
    """Like _run, but the live processes are "<start-epoch> <cwd>" rows with no argv ids
    — how every Agent-SDK (cloud-runner) session looks to `ps`."""
    env = dict(os.environ)
    env["CLAUDE_PROJECTS_DIR"] = str(projects)
    env.pop("CANOPY_LIVE_TURNS_SESSION_IDS", None)
    env["CANOPY_LIVE_TURNS_PROCS"] = "\n".join(f"{start} {cwd}" for start, cwd in procs)
    env.pop("CLAUDE_CODE_SESSION_ID", None)
    env["CANOPY_LIVE_TURNS_SELF"] = self_id
    return subprocess.run(
        ["bash", str(SCRIPT), *args], capture_output=True, text=True, env=env, timeout=60
    )


def _sdk_transcript(projects: Path, cwd: str, sid: str, first_user: str, mtime: int) -> Path:
    """A transcript in the folder Claude Code derives from a session's working directory."""
    import json
    import re

    d = projects / re.sub(r"[^A-Za-z0-9]", "-", cwd)
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{sid}.jsonl"
    rows = [{"type": "user", "message": {"role": "user", "content": first_user}}]
    f.write_text("\n".join(json.dumps(r, separators=(",", ":")) for r in rows) + "\n")
    os.utime(f, (mtime, mtime))
    return f


def test_sdk_session_without_argv_id_is_found_by_its_working_directory(projects):
    """A cloud-runner turn has no --session-id/--resume in argv. Its live process is
    still found, through its cwd's transcript folder."""
    import time

    now = int(time.time())
    owner = "a646386e-587b-4ee9-bc65-94d5c75fa2bb"
    me = "5f7febde-0a92-450c-aa02-9c795991e978"
    _sdk_transcript(projects, "/work/agents/ace/0ba2a9ab", owner, _prompt(REF_A, "ace"), now - 60)
    _sdk_transcript(projects, "/work/agents/ace/759a552f", me, "/ace:turn — daily", now - 5)
    r = _run_procs(
        projects,
        [(now - 1400, "/work/agents/ace/0ba2a9ab"), (now - 300, "/work/agents/ace/759a552f")],
        "--ref",
        REF_A,
        "--slug",
        "ace",
        self_id=me,
    )
    assert "no live claude sessions found" not in r.stdout + r.stderr, r.stdout + r.stderr
    assert owner in r.stdout, r.stdout
    assert _count_under(r.stdout, REF_A) == 1, r.stdout


def test_transcript_older_than_its_process_is_not_live(projects):
    """A finished session's transcript in the same folder, last written before the live
    process started, is history, not a live sibling."""
    import time

    now = int(time.time())
    old = "11111111-2222-3333-4444-555555555555"
    live = "66666666-7777-8888-9999-000000000000"
    _sdk_transcript(projects, "/w/x", old, _prompt(REF_A), now - 7200)
    _sdk_transcript(projects, "/w/x", live, _prompt(REF_B), now - 10)
    r = _run_procs(projects, [(now - 600, "/w/x")], "--ref", REF_A)
    assert _count_under(r.stdout, REF_A) == 0, r.stdout


def _count_under(stdout: str, heading_substr: str) -> int:
    """The COUNT= that follows a given heading."""
    lines = stdout.splitlines()
    for i, line in enumerate(lines):
        if heading_substr in line:
            for later in lines[i:]:
                if later.startswith("COUNT="):
                    return int(later.split("=")[1].split()[0])
    raise AssertionError(f"no COUNT after {heading_substr!r} in:\n{stdout}")


@pytest.fixture
def projects(tmp_path):
    return tmp_path / "projects"


def test_reading_another_transcript_does_not_make_you_its_duplicate(projects):
    """FIFTH FAILURE. B quotes A's whole prompt; B must not count as scoped to A's ref."""
    a, b = "aaaaaaaa-0000-0000-0000-000000000001", "bbbbbbbb-0000-0000-0000-000000000002"
    _write_transcript(projects, a, _prompt(REF_A))
    # B is scoped to its OWN ref, but has read A's transcript — so A's scope line,
    # verbatim, is sitting in B's transcript as tool output.
    _write_transcript(
        projects,
        b,
        _prompt(REF_B),
        later_lines=[f"--- first user prompt ---\n{_prompt(REF_A)}\n--- end ---"],
    )

    out = _run(projects, [a, b], "--ref", REF_A).stdout

    assert _count_under(out, f"turns scoped to ref {REF_A}") == 1, out
    assert a in out
    # B still surfaces — as a read-this pointer, outside COUNT, never silently dropped.
    assert "nonetheless mention it" in out, out
    mention_block = out.split("nonetheless mention it")[1]
    assert b in mention_block, out


def test_each_session_resolves_to_its_own_ref(projects):
    """The symmetric case: querying B's ref must not pull in A."""
    a, b = "aaaaaaaa-0000-0000-0000-000000000001", "bbbbbbbb-0000-0000-0000-000000000002"
    _write_transcript(projects, a, _prompt(REF_A), later_lines=[_prompt(REF_B)])
    _write_transcript(projects, b, _prompt(REF_B), later_lines=[_prompt(REF_A)])

    for ref, owner, other in ((REF_A, a, b), (REF_B, b, a)):
        out = _run(projects, [a, b], "--ref", ref).stdout
        assert _count_under(out, f"turns scoped to ref {ref}") == 1, out
        scoped_block = out.split("COUNT=")[0]
        assert owner in scoped_block, out
        assert other not in scoped_block, out


def test_slug_count_matches_any_entry_point_not_just_turn(projects):
    """FOURTH FAILURE stays fixed: a non-`:turn` dispatch is still a sibling."""
    a, b = "aaaaaaaa-0000-0000-0000-000000000001", "cccccccc-0000-0000-0000-000000000003"
    _write_transcript(projects, a, _prompt(REF_A))
    _write_transcript(
        projects,
        b,
        "<command-message>hal:chief-of-staff</command-message>"
        "<command-name>/hal:chief-of-staff</command-name><command-args></command-args>",
    )

    out = _run(projects, [a, b], "--slug", "hal").stdout
    assert _count_under(out, "live hal sessions") == 2, out


def test_slug_count_ignores_a_quoted_sibling_command_name(projects):
    """A non-hal session that merely READ a hal transcript is not a hal session."""
    a, b = "aaaaaaaa-0000-0000-0000-000000000001", "dddddddd-0000-0000-0000-000000000004"
    _write_transcript(projects, a, _prompt(REF_A))
    _write_transcript(
        projects,
        b,
        "<command-message>eva:turn</command-message>"
        "<command-name>/eva:turn</command-name><command-args></command-args>",
        later_lines=[_prompt(REF_A)],  # read hal's transcript
    )

    out = _run(projects, [a, b], "--slug", "hal").stdout
    assert _count_under(out, "live hal sessions") == 1, out


def test_session_with_no_live_process_is_reported_outside_count(projects):
    """SIXTH FAILURE. A mid-resume session has a fresh transcript and no process.

    It must be surfaced (it is the likeliest owner of your item) but must NOT
    enter COUNT — over-reporting is wrong version 3.
    """
    a, resuming = "aaaaaaaa-0000-0000-0000-000000000001", "eeeeeeee-0000-0000-0000-000000000005"
    _write_transcript(projects, a, _prompt(REF_A))
    _write_transcript(projects, resuming, _prompt(REF_A))

    # `ps` sees only A; the resuming session exists on disk with a recent mtime.
    out = _run(projects, [a], "--ref", REF_A).stdout

    assert _count_under(out, f"turns scoped to ref {REF_A}") == 1, out
    assert "NO live process" in out, out
    assert resuming in out.split("NO live process")[1], out


def test_live_sessions_do_not_leak_into_the_no_process_block(projects):
    """The dedup is space-delimited while `ps` output is newline-separated.

    Getting that wrong put EVERY live session into the no-process list, telling
    the reader to chase sessions already sitting in COUNT.
    """
    a, b = "aaaaaaaa-0000-0000-0000-000000000001", "bbbbbbbb-0000-0000-0000-000000000002"
    _write_transcript(projects, a, _prompt(REF_A))
    _write_transcript(projects, b, _prompt(REF_A))

    out = _run(projects, [a, b], "--ref", REF_A).stdout

    assert _count_under(out, f"turns scoped to ref {REF_A}") == 2, out
    if "NO live process" in out:
        tail = out.split("NO live process")[1]
        assert a not in tail, out
        assert b not in tail, out


def _age(path: Path, days: float) -> None:
    """Backdate a transcript so it is neither live nor within RECENT_MIN."""
    import time

    when = time.time() - days * 86400
    os.utime(path, (when, when))


def test_a_completed_turn_on_this_ref_is_surfaced(projects):
    """SEVENTH FAILURE. A turn that ENDED is invisible to both liveness sources.

    That is the state a parked item spends almost all of its life in: a manual-mode
    turn triages the thread, asks the human something, ends, and correctly leaves
    the thread UNREAD. The poller fires on unread, so the next turn runs this check,
    is told COUNT=0, and re-derives the identical triage.

    Also pins the pipefail trap: for a prefilter of `head … | grep -q`,
    under `set -o pipefail` grep's early exit SIGPIPEs
    head, so the pipeline reports failure ON A MATCH and the guard skips exactly
    the sessions it exists to find. Reverting to a pipe fails this test.
    """
    live = "aaaaaaaa-0000-0000-0000-000000000001"
    done = "dddddddd-0000-0000-0000-00000000000d"
    _write_transcript(projects, live, _prompt(REF_B))
    # The padding is load-bearing for the pipefail half of this test, not decor.
    # SIGPIPE only fires if `head` is STILL WRITING when `grep -q` exits at the
    # match on line 2 — so a tiny fixture passes even with the bug present, which
    # is how the pipe version first shipped "green". Real transcripts are large;
    # these lines make the fixture behave like one.
    _age(
        _write_transcript(
            projects, done, _prompt(REF_A), later_lines=["x" * 4000] * 400
        ),
        days=2,
    )

    out = _run(projects, [live], "--ref", REF_A).stdout

    # Never in COUNT — nobody is holding the item, so there is nothing to stand down on.
    assert _count_under(out, f"turns scoped to ref {REF_A}") == 0, out
    assert "COMPLETED turns scoped to this ref" in out, out
    completed_block = out.split("COMPLETED turns scoped to this ref")[1]
    assert done in completed_block, out
    assert "NOT duplicates to stand down on" in completed_block, out


def test_completed_block_does_not_repeat_live_or_resuming_sessions(projects):
    """A session already in COUNT, or already flagged mid-resume, must not reappear.

    Re-listing it would tell the reader a live owner had finished — the exact
    inversion that makes someone take over a turn that is still running.
    """
    live = "aaaaaaaa-0000-0000-0000-000000000001"
    resuming = "eeeeeeee-0000-0000-0000-000000000005"
    _write_transcript(projects, live, _prompt(REF_A))
    _write_transcript(projects, resuming, _prompt(REF_A))  # fresh mtime => RECENT

    out = _run(projects, [live], "--ref", REF_A).stdout

    assert _count_under(out, f"turns scoped to ref {REF_A}") == 1, out
    if "COMPLETED turns scoped to this ref" in out:
        completed_block = out.split("COMPLETED turns scoped to this ref")[1]
        assert live not in completed_block, out
        assert resuming not in completed_block, out


def test_completed_scan_is_scoped_to_the_ref_asked_about(projects):
    """Precision: a finished turn on a DIFFERENT ref is not my prior turn."""
    live = "aaaaaaaa-0000-0000-0000-000000000001"
    other = "dddddddd-0000-0000-0000-00000000000d"
    _write_transcript(projects, live, _prompt(REF_A))
    _age(_write_transcript(projects, other, _prompt(REF_B)), days=2)

    out = _run(projects, [live], "--ref", REF_A).stdout

    assert other not in out, out


def test_cannot_read_projects_dir_is_not_an_all_clear(projects):
    """A check that cannot look must SAY SO — exit 2, never a clean COUNT=0.

    The invariant every wrong version violated: "I could not check" must not
    render as "nothing found".
    """
    missing = projects / "does-not-exist"
    res = _run(missing, ["aaaaaaaa-0000-0000-0000-000000000001"], "--ref", REF_A)
    assert res.returncode == 2, res.stdout + res.stderr
    assert "do not treat as all-clear" in res.stderr, res.stderr


def test_matcher_tolerates_json_whitespace(projects):
    """A pretty-printed record must not silently collapse COUNT to zero.

    If first_user_message stops matching, matches_scope returns false for every
    session and the check reports a confident all-clear. That direction is the
    dangerous one, so it is pinned rather than left to the writer's formatting.
    """
    a = "aaaaaaaa-0000-0000-0000-000000000001"
    d = projects / "proj"
    d.mkdir(parents=True, exist_ok=True)
    # Deliberately spaced, unlike what Claude Code writes today.
    (d / f"{a}.jsonl").write_text(
        '{"type": "system", "content": "boot"}\n'
        '{"type" : "user", "message": {"content": "' + _prompt(REF_A) + '"}}\n',
        encoding="utf-8",
    )

    out = _run(projects, [a], "--ref", REF_A).stdout
    assert _count_under(out, f"turns scoped to ref {REF_A}") == 1, out


def test_help_prints_the_whole_header(projects):
    """--help used a hardcoded line range that went stale as the header grew."""
    res = subprocess.run(
        ["bash", str(SCRIPT), "--help"], capture_output=True, text=True, timeout=30
    )
    assert res.returncode == 0
    # The last paragraph of the header must survive.
    assert "must never render as" in res.stdout, res.stdout


def _runner_prompt(ref: str, slug: str = "eva") -> str:
    """What the canopy runner actually dispatches: the ref is followed by --caller."""
    return (
        f"<command-message>{slug}:turn</command-message>\n"
        f"<command-name>/{slug}:turn</command-name>\n"
        f"<command-args>--thread {ref} --caller /Users/x/.canopy/caller/abc.json</command-args>"
    )


def test_runner_dispatched_turn_with_trailing_caller_is_counted(projects):
    """SEVENTH FAILURE. `--thread <ref> --caller <path>` must count as scoped to <ref>.

    A pattern requiring `--thread <ref><` would miss a runner-dispatched turn —
    whose ref is followed by ` --caller …` — so a live turn on the
    ref would be told `COUNT=0 (includes you)` about its OWN ref.
    """
    a, b = "aaaaaaaa-0000-0000-0000-000000000001", "bbbbbbbb-0000-0000-0000-000000000002"
    _write_transcript(projects, a, _runner_prompt(REF_A))
    _write_transcript(projects, b, _runner_prompt(REF_A))

    out = _run(projects, [a, b], "--ref", REF_A, "--slug", "eva").stdout

    assert _count_under(out, f"turns scoped to ref {REF_A}") == 2, out
    scoped_block = out.split("COUNT=")[0]
    assert a in scoped_block and b in scoped_block, out
    # Scoped sessions are in COUNT, so they must not ALSO be listed as mere mentions.
    assert "nonetheless mention it" not in out, out


def test_ref_scope_does_not_match_a_longer_ref_or_regex_lookalike(projects):
    """The looser match must stay exact: no prefix hits, and `.` in a ref is literal."""
    a, b, c = (
        "aaaaaaaa-0000-0000-0000-000000000001",
        "bbbbbbbb-0000-0000-0000-000000000002",
        "cccccccc-0000-0000-0000-000000000003",
    )
    slack_ref = "C0123/1712345.678"
    _write_transcript(projects, a, _runner_prompt(REF_A + "ff"))           # longer ref
    _write_transcript(projects, b, _runner_prompt("C0123/1712345x678"))    # `.` lookalike
    _write_transcript(projects, c, _runner_prompt(slack_ref))

    assert _count_under(_run(projects, [a, b, c], "--ref", REF_A).stdout,
                        f"turns scoped to ref {REF_A}") == 0
    out = _run(projects, [a, b, c], "--ref", slack_ref).stdout
    assert _count_under(out, f"turns scoped to ref {slack_ref}") == 1, out
    assert c in out.split("COUNT=")[0], out


# ---- --require-solo: the pre-write re-check must be able to GATE the write ----


def test_require_solo_exits_3_when_a_second_turn_holds_the_ref(projects):
    a, b = "aaaaaaaa-0000-0000-0000-000000000001", "bbbbbbbb-0000-0000-0000-000000000002"
    _write_transcript(projects, a, _prompt(REF_A))
    _write_transcript(projects, b, _prompt(REF_A))

    res = _run(projects, [a, b], "--ref", REF_A, "--require-solo")

    assert res.returncode == 3, res.stdout + res.stderr
    assert "NOT SOLO" in res.stderr
    assert _count_under(res.stdout, f"turns scoped to ref {REF_A}") == 2  # report still printed


def test_require_solo_exits_3_on_a_mention_alone(projects):
    """COUNT=1 with a mention is the case where the mention was the whole signal."""
    a, b = "aaaaaaaa-0000-0000-0000-000000000001", "bbbbbbbb-0000-0000-0000-000000000002"
    _write_transcript(projects, a, _prompt(REF_A))
    _write_transcript(projects, b, _prompt(REF_B), later_lines=[f"reading thread {REF_A}"])

    res = _run(projects, [a, b], "--ref", REF_A, "--require-solo")

    assert _count_under(res.stdout, f"turns scoped to ref {REF_A}") == 1
    assert res.returncode == 3, res.stdout + res.stderr


def test_require_solo_passes_when_alone(projects):
    a = "aaaaaaaa-0000-0000-0000-000000000001"
    _write_transcript(projects, a, _prompt(REF_A))

    res = _run(projects, [a], "--ref", REF_A, "--slug", "hal", "--require-solo")

    assert res.returncode == 0, res.stdout + res.stderr


def test_without_the_flag_exit_stays_0(projects):
    """Existing callers parse the printout; the default contract must not change."""
    a, b = "aaaaaaaa-0000-0000-0000-000000000001", "bbbbbbbb-0000-0000-0000-000000000002"
    _write_transcript(projects, a, _prompt(REF_A))
    _write_transcript(projects, b, _prompt(REF_A))

    assert _run(projects, [a, b], "--ref", REF_A).returncode == 0


# ---- EIGHTH FAILURE: the COUNT label must say whether the CALLER is in it ----
#
# An unscoped turn that picked a ref out of its inbox is never in that ref's
# count, so `COUNT=1 (includes you)` on it described a live sibling as "just me".


def _unscoped_prompt(slug: str = "hal") -> str:
    return (
        f"<command-message>{slug}:turn</command-message>"
        f"<command-name>/{slug}:turn</command-name>"
        f"<command-args>— run a full turn --caller /x/caller.json</command-args>"
    )


def test_unscoped_caller_is_told_a_scoped_sibling_is_not_it(projects):
    """Repro: an unscoped turn checks the ref a --thread sibling holds."""
    me, sib = "eeeeeeee-0000-0000-0000-000000000005", "aaaaaaaa-0000-0000-0000-000000000001"
    _write_transcript(projects, me, _unscoped_prompt())
    _write_transcript(projects, sib, _prompt(REF_A))

    res = _run(projects, [me, sib], "--ref", REF_A, "--require-solo", self_id=me)

    assert _count_under(res.stdout, f"turns scoped to ref {REF_A}") == 1
    assert "includes you" not in res.stdout, res.stdout
    assert "OTHERS=1 (you are NOT in this count" in res.stdout, res.stdout
    assert res.returncode == 3, res.stdout + res.stderr


def test_scoped_caller_alone_is_its_own_count(projects):
    me = "aaaaaaaa-0000-0000-0000-000000000001"
    _write_transcript(projects, me, _prompt(REF_A))

    res = _run(projects, [me], "--ref", REF_A, "--slug", "hal", "--require-solo", self_id=me)

    assert "COUNT=1 OTHERS=0 (includes you)" in res.stdout, res.stdout
    assert f"{me}   (you)" in res.stdout, res.stdout
    assert res.returncode == 0, res.stdout + res.stderr


def test_caller_own_mention_is_not_a_sibling(projects):
    """An unscoped turn's first check puts the ref in its own transcript; its
    pre-write --require-solo re-check must not then refuse on itself."""
    me = "eeeeeeee-0000-0000-0000-000000000005"
    _write_transcript(
        projects, me, _unscoped_prompt(),
        later_lines=[f"turns scoped to ref {REF_A}:\nCOUNT=0 OTHERS=0"],
    )

    res = _run(projects, [me], "--ref", REF_A, "--require-solo", self_id=me)

    assert "nonetheless mention it" not in res.stdout, res.stdout
    assert res.returncode == 0, res.stdout + res.stderr


def test_unknown_caller_says_so_and_keeps_the_old_threshold(projects):
    """No session id: never claim "includes you"; gate as before (COUNT>1)."""
    a = "aaaaaaaa-0000-0000-0000-000000000001"
    _write_transcript(projects, a, _prompt(REF_A))

    res = _run(projects, [a], "--ref", REF_A, "--require-solo")

    assert "includes you" not in res.stdout, res.stdout
    assert "could not identify this session" in res.stdout, res.stdout
    assert res.returncode == 0, res.stdout + res.stderr


def test_completed_scan_prefilter_streams_into_grep_not_a_bash_string():
    """The completed-turn prefilter must not copy each transcript head into a shell
    variable. `head -n 200` bounds LINES, not bytes, and a transcript line holds a
    whole tool result: on a shared cloud runner (1,714 transcripts in 14 days)
    `hdr="$(head -n 200 "$f")"; case "$hdr"` read ~1.9 GB through bash strings and
    did not finish in 50 s, so a turn's duplicate check timed out and never ran.
    `grep -qF -- "$REF" <(head -n 200 "$f")` did the same scan in 7 s, and a
    process substitution is not a pipeline, so the pipefail trap pinned by
    test_a_completed_turn_on_this_ref_is_surfaced stays closed.
    """
    script = SCRIPT.read_text()
    assert 'hdr="$(head -n 200' not in script
    assert 'grep -qF -- "$REF" <(head -n 200 "$f"' in script
