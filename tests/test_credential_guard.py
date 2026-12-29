"""credential_guard: a tool failing on the agent's credentials ends the turn, and nothing more runs.

Why: a tool can return the error below as a SUCCESSFUL result (`resolve_opp_path` did); the
agent then emails the outside requester that "this runner has no logins", marks the thread
read, and the turn finishes `done` with nothing alarmed.
"""
import importlib.util
import io
import json
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1] / "plugins/canopy/hooks"
_SPEC = importlib.util.spec_from_file_location("credential_guard", _ROOT / "credential_guard.py")
g = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(g)

SID = "082b8d26-9645-4d4a-a03e-27062aa5533f"
TURN = "599fad3b-c647-4ace-b3e2-205573aa18d0"
DRIVE = "mcp__plugin_ace_ace-gdrive__resolve_opp_path"
ACE_ERROR = ("Error: Method doesn't allow unregistered callers (callers without established "
             "identity). Please use API Key or other form of API consumer identity to call this API.")


@pytest.fixture()
def roots(tmp_path, monkeypatch):
    caller, locks = tmp_path / "caller", tmp_path / "locks"
    monkeypatch.setattr(g, "CALLER_ROOT", str(caller))
    monkeypatch.setattr(g, "LOCK_ROOT", str(locks))
    (caller / "presence").mkdir(parents=True)
    return caller, locks


def _in_turn(caller, turn=TURN):
    (caller / "presence" / f"{SID}.json").write_text(
        json.dumps({"origin": "email", "present": False, "turn_id": turn, "updated_at": 0}))


def _run(monkeypatch, capsys, data, *argv):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": SID, **data})))
    assert g.main(list(argv)) == 0
    out = capsys.readouterr().out
    return json.loads(out) if out else None


def _post(tool=DRIVE, response=ACE_ERROR, **extra):
    return {"hook_event_name": "PostToolUse", "tool_name": tool, "tool_response": response, **extra}


@pytest.fixture()
def aborts(monkeypatch):
    calls = []

    def fake(turn_id, tool, reason):
        calls.append((turn_id, tool, reason))
        return True
    monkeypatch.setattr(g, "run_abort", fake)
    return calls


# ── after a tool ───────────────────────────────────────────────────────────────────────


def test_aces_drive_failure_aborts_the_turn_and_stops_claude(roots, monkeypatch, capsys, aborts):
    caller, locks = roots
    _in_turn(caller)
    out = _run(monkeypatch, capsys, _post(response=[{"type": "text", "text": ACE_ERROR}]))

    assert out["continue"] is False and "Canopy aborted this turn" in out["stopReason"]
    [(turn, tool, reason)] = aborts
    assert turn == TURN and tool == DRIVE and "unregistered callers" in reason
    assert (locks / f"{TURN}.json").exists()


def test_not_filed_still_locks_and_tells_claude_to_stop(roots, monkeypatch, capsys):
    caller, locks = roots
    _in_turn(caller)
    monkeypatch.setattr(g, "run_abort", lambda *a: False)
    out = _run(monkeypatch, capsys, _post())
    assert out["decision"] == "block" and "canopy turn abort --turn" in out["reason"]
    assert json.loads((locks / f"{TURN}.json").read_text())["filed"] is False


def test_outside_a_canopy_turn_nothing_happens(roots, monkeypatch, capsys, aborts):
    assert _run(monkeypatch, capsys, _post()) is None
    assert aborts == []


def test_the_owner_at_the_keyboard_is_not_a_turn(roots, monkeypatch, capsys, aborts):
    caller, _ = roots
    (caller / "presence" / f"{SID}.json").write_text(
        json.dumps({"origin": "keyboard", "present": True, "turn_id": "", "updated_at": 0}))
    assert _run(monkeypatch, capsys, _post()) is None and aborts == []


def test_only_once_per_turn(roots, monkeypatch, capsys, aborts):
    caller, _ = roots
    _in_turn(caller)
    _run(monkeypatch, capsys, _post())
    assert _run(monkeypatch, capsys, _post()) is None
    assert len(aborts) == 1


@pytest.mark.parametrize("error", [
    ACE_ERROR,
    "google.auth.exceptions.RefreshError: ('invalid_grant: Token has been expired or revoked.')",
    "Error: Request had invalid authentication credentials. Expected OAuth 2 access token",
    "HTTP 401 Unauthorized",
    "Error: invalid api key",
    "Error: ENOENT: no such file or directory, open '/home/x/.claude/plugins/data/ace/gws-sa-key.json'",
    "grpc: UNAUTHENTICATED",
])
def test_credential_failures(error):
    assert g.credential_failure(_post(response=error))


@pytest.mark.parametrize("error", [
    "Error: 403 Forbidden: The caller does not have permission",   # access to one resource
    "Error: File not found: 1AbC",
    "Error: 429 Too Many Requests",
    "Connection reset by peer",
])
def test_not_credential_failures(error):
    assert not g.credential_failure(_post(response=error))


@pytest.mark.parametrize("error", [
    # A real error from a failed-turn investigation.
    'HTTP error 401: Unauthorized - {"type": "about:blank", "title": "Unauthorized", "status": 401, '
    '"detail": "no_assertion: send Authorization: Bearer <a request signed with your site\'s key> '
    '(canopy_sdk.site_agents.request_assertion)", "instance": "/api/sites/agents"}',
    'HTTP error 401: Unauthorized - {"title": "Device proof refused", "status": 401, '
    '"detail": "no approved device key for this runner proved itself on this request"}',
    'HTTP error 401: Unauthorized - {"title": "Pairing refused", "status": 401, "detail": "x"}',
    'HTTP error 401: Unauthorized - {"title": "Refused", "status": 401, '
    '"detail": "no valid instance-role proof for this URL"}',
])
@pytest.mark.parametrize("event", [{"hook_event_name": "PostToolUse"},
                                   {"hook_event_name": "PostToolUseFailure"}])
def test_a_route_only_a_machine_can_sign_is_not_the_agents_login(error, event):
    """A session started before canopy-web dropped these tools still has them. A 401 from one
    says nothing about the agent's own login, so it comes back as an ordinary tool error."""
    tool = "mcp__plugin_canopy_canopy-web__get_site_agents"
    data = {**_post(tool=tool, response=error), **event}
    if event["hook_event_name"] == "PostToolUseFailure":
        data.pop("tool_response")
        data["error"] = error
    assert g.credential_failure(data) == ""


def test_the_machine_route_carve_out_stops_at_those_refusals():
    """Quoting the word in a tool's data, or an agent's real 401, still aborts."""
    assert g.credential_failure(_post(response="HTTP 401 Unauthorized: the assertion was not valid"))
    assert g.credential_failure(_post(response="HTTP 401 Unauthorized. bad_token"))
    assert g.credential_failure(_post(response="HTTP 401 Unauthorized " + "x" * 2500 + " no_assertion",
                                      hook_event_name="PostToolUseFailure"))


def test_a_long_read_that_quotes_an_old_error_is_not_a_failure():
    """Reading ACE's own turn events (48 KB) must not abort the reader's turn."""
    events = json.dumps({"events": [{"payload": {"content": "x" * 3000}},
                                    {"payload": {"content": ACE_ERROR}}]})
    assert not g.credential_failure(_post(tool="mcp__plugin_canopy_canopy-web__read_turn_events",
                                          response=events))


def test_a_short_result_mentioning_it_late_is_not_a_failure():
    text = "Here is the incident summary you asked for. " * 12 + "It said: unregistered callers."
    assert len(text) < g.SHORT_RESULT and not g.credential_failure(_post(response=text))


#: Canopy's own record of an earlier abort, as `get_failure_investigation` returns it.
#: A debug turn that reads it must not have the guard take the quoted error for its own login
#: (which would abort the turn debugging one abort, and the audit that reads it afterwards).
QUOTING_RECORD = json.dumps({
    "id": 24, "workspace_slug": "dimagi", "fingerprint": "721ad4609aa3c4b0",
    "status": "open",
    "normalized_note": "aborted by canopy: the turn could not do its work in get_opportunity_apps. "
                       "failed on the agent's credentials: opportunity <n> not found, has no api "
                       "key, or you do not have access to it.",
})


def test_a_record_quoting_an_old_error_is_not_a_failure():
    assert g.match(QUOTING_RECORD) and len(QUOTING_RECORD) < g.SHORT_RESULT
    assert not g.credential_failure(_post(
        tool="mcp__plugin_canopy_canopy-web__get_failure_investigation", response=QUOTING_RECORD))


@pytest.mark.parametrize("body", [
    {"error": "invalid_grant"},
    {"error": {"code": 401, "message": "Request had invalid authentication credentials"}},
    {"detail": "Authentication failed"},
    {"message": "Invalid API key"},
])
def test_an_error_answered_as_json_is_still_a_failure(body):
    assert g.credential_failure(_post(response=json.dumps(body)))


def test_a_failed_call_that_quotes_a_record_is_still_judged():
    data = {"hook_event_name": "PostToolUseFailure", "tool_name": DRIVE,
            "error": json.dumps({"note": ACE_ERROR})}
    assert g.credential_failure(data)


def test_a_failed_mcp_call_is_judged_whatever_its_length():
    data = {"hook_event_name": "PostToolUseFailure", "tool_name": DRIVE,
            "error": "y" * 3000 + "\n" + ACE_ERROR}
    assert g.credential_failure(data)


def test_a_sign_in_tool_is_never_a_failure():
    assert not g.credential_failure(_post(tool="mcp__claude_ai_Gmail__authenticate",
                                          response="Authentication required: open this link"))


def test_a_failed_credentialed_bash_call():
    data = {"hook_event_name": "PostToolUseFailure", "tool_name": "Bash",
            "tool_input": {"command": "cd /w && bin/ace-email --thread-id 1 --body-file b.txt"},
            "error": "Exit code 1\ngog: oauth2: \"invalid_grant\" \"Token has been expired or revoked.\""}
    assert g.credential_failure(data)


def test_a_piped_send_that_exits_0_is_still_caught():
    data = _post(tool="Bash", tool_input={"command": "canopy email send --to x 2>&1 | tail -2"},
                 response={"stdout": "Error: oauth2: invalid_grant", "stderr": ""})
    assert g.credential_failure(data)


def test_grepping_for_the_words_is_not_a_failure():
    data = {"hook_event_name": "PostToolUseFailure", "tool_name": "Bash",
            "tool_input": {"command": "grep -rn invalid_grant src/ && false"},
            "error": "src/auth.py:12: if 'invalid_grant' in err:"}
    assert not g.credential_failure(data)


def test_a_commit_message_quoting_the_words_is_not_a_failure():
    # `git log` printed a commit whose
    # subject quoted "Not authenticated", in a failed Bash line that also ran bin/ada-….
    log = ("commit 59f2ad03013cf915f9667b55585441fb923765e4\n"
           "Author: Jonathan Jackson <jjackson@dimagi.com>\n"
           "Date:   Fri Nov 6 04:32:47 2026 -0700\n\n"
           "    fleet-remediate: Salesforce 'Not authenticated' = agent has no borrowed SF identity\n"
           "\n    Co-authored-by: Claude\n")
    data = {"hook_event_name": "PostToolUseFailure", "tool_name": "Bash",
            "tool_input": {"command": "git log -1 && bin/ada-close --x"},
            "error": "Exit code 2\n" + log + "usage: ada-close: unknown option --x"}
    assert not g.credential_failure(data)
    diff = dict(data, error="Exit code 1\n+    raise RuntimeError('Not authenticated')\n")
    assert not g.credential_failure(diff)
    # The same words as the command's own error still abort.
    real = dict(data, error="Exit code 1\n" + log + "Error: not authenticated (run gog login)")
    assert g.credential_failure(real)


def test_reading_an_email_that_quotes_it_is_not_a_failure():
    data = _post(tool="Bash", tool_input={"command": "canopy email read 1a17"},
                 response={"stdout": '{"body_text": "the log said invalid_grant yesterday"}'})
    assert not g.credential_failure(data)


SUBJECT = ("Re: Fwd: Canopy: Needs you \u2014 turns keep failing for budgy, ace on "
           "cloud-ec2-live: their salesforce login was refused (Error: Not authenticated)")


def _gmail_json(depth_one: bool, snippet: str = "") -> str:
    record = {"subject": SUBJECT, "messageId": "1a20e20aff52e183", "threadId": "1a20e0add04a3cb7",
              "snippet": snippet}
    return json.dumps(record if depth_one else {"message": record}, indent=2)


def test_an_email_subject_in_gogs_json_is_not_a_failure():
    command = "gog gmail get 1a20e20aff52e183 --json"
    ok = _post(tool="Bash", tool_input={"command": command},
               response={"stdout": _gmail_json(True), "stderr": ""})
    assert not g.credential_failure(ok)
    failed = {"hook_event_name": "PostToolUseFailure", "tool_name": "Bash",
              "tool_input": {"command": command}, "error": "Exit code 1\n" + _gmail_json(True)}
    assert not g.credential_failure(failed)


def test_a_long_output_cut_inside_the_indent_is_still_data():
    # The guard reads the last SHORT_RESULT characters; the cut can land inside a nested
    # field's indent and leave `  "subject": …` at the start of what it reads.
    body = _gmail_json(False)
    tail = len(body) - (body.index('"subject"') - 2)
    text = "Exit code 1\n" + _gmail_json(False, "y" * (g.SHORT_RESULT - tail))
    assert text[-g.SHORT_RESULT:].startswith('  "subject"')
    data = {"hook_event_name": "PostToolUseFailure", "tool_name": "Bash",
            "tool_input": {"command": "gog gmail get 1a20e20aff52e183 --json"}, "error": text}
    assert not g.credential_failure(data)


def test_an_inbox_listing_quoting_an_alert_is_not_a_failure():
    # `gog gmail search` prints a table; canopy's alert mails quote the failure in the subject.
    listing = ("ID                DATE              FROM                SUBJECT  LABELS  THREAD\n"
               "1a27bc3e4b7fff25  2026-12-15 22:53  bailey@marshellis.com  canopy-web: test accounts"
               "  UNREAD,INBOX  [2 msgs]\n"
               "1a275b9a170369eb  2026-12-15 19:19  Jonathan Jackson <jjackson@dimagi.com>  "
               + SUBJECT + "  INBOX  [3 msgs]\n")
    command = "gog gmail search 'in:inbox' --max 20"
    ok = _post(tool="Bash", tool_input={"command": command},
               response={"stdout": listing, "stderr": ""})
    assert not g.credential_failure(ok)
    failed = {"hook_event_name": "PostToolUseFailure", "tool_name": "Bash",
              "tool_input": {"command": command}, "error": "Exit code 1\n" + listing}
    assert not g.credential_failure(failed)
    # The command's own error after the listing still aborts.
    real = dict(failed, error="Exit code 1\n" + listing + "Error: not authenticated (run gog login)")
    assert g.credential_failure(real)


def test_a_json_error_field_from_gog_is_still_a_failure():
    out = json.dumps({"error": "Not authenticated: run gog login"}, indent=2)
    ok = _post(tool="Bash", tool_input={"command": "gog gmail search x --json"},
               response={"stdout": out, "stderr": ""})
    assert g.credential_failure(ok)
    failed = {"hook_event_name": "PostToolUseFailure", "tool_name": "Bash",
              "tool_input": {"command": "gog gmail search x --json"},
              "error": "Exit code 1\n" + out}
    assert g.credential_failure(failed)


NOTE = ("Login works again (reads, Drive and sends verified); the earlier gog calls failed "
        "with invalid_grant and Error: not authenticated until the token was re-minted.")


@pytest.mark.parametrize("event", ["PostToolUse", "PostToolUseFailure"])
def test_the_agents_own_note_printed_back_is_not_a_failure(event):
    # The agent writes a note about a credential problem it saw, and the command prints it back.
    command = ("bin/eva-memory put cos/notes <<'EOF'\n" + NOTE + "\nEOF\n"
               "bin/eva-memory get cos/notes")
    data = {"hook_event_name": event, "tool_name": "Bash", "tool_input": {"command": command}}
    if event == "PostToolUse":
        data["tool_response"] = {"stdout": NOTE + "\n", "stderr": ""}
    else:
        data["error"] = "Exit code 1\n" + NOTE
    assert not g.credential_failure(data)
    # The same note read back by a command that does not carry it, and that the agent never
    # typed this session, is still judged.
    other = dict(data, tool_input={"command": "bin/eva-memory get cos/notes"})
    assert g.credential_failure(other)
    # A short error the command happens to carry is still the command's error.
    short = {"hook_event_name": "PostToolUseFailure", "tool_name": "Bash",
             "tool_input": {"command": "gog gmail search 'Error: not authenticated'"},
             "error": "Exit code 1\nError: not authenticated"}
    assert g.credential_failure(short)


def _transcript(tmp_path, *inputs, results=()):
    """A Claude Code transcript holding these earlier tool calls (and tool results)."""
    rows = [{"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": f"t{i}", "name": "Bash", "input": {"command": c}}]}}
        for i, c in enumerate(inputs)]
    rows += [{"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "r", "content": r}]}} for r in results]
    path = tmp_path / "session.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return str(path)


# An agent's board note about its own login: written by an earlier call, edited by a `sed` in
# this one, and its last 400 characters printed back.
APPENDED = ("2026-12-18 CoS: verified fixed on jj-mbp-cdp. gog auth list shows eva@ under "
            "canopy-web, added 2026-12-17T13:52Z. This turn's calendar reads, Drive memory "
            "reads/writes and both briefing sends succeeded. The cloud runner was not checked "
            "separately. Cost: the 12/17 05:35 turn died 14s in on invalid_grant, so neither "
            "12/17 briefing was sent.")
EDIT = ("canopy agent set --slug eva --task-id T141 --notes \"$(canopy agent task T141 --slug eva"
        " | jq -r .notes | sed 's/gog auth list shows eva@ under canopy-web, added "
        "2026-12-17T13:52Z. /gog auth list shows an eva@ token under canopy-web (created "
        "2026-12-17T13:52Z, though failures continued to 14:54Z, so the exact fix time is "
        "unknown). /')\"; canopy agent task T141 --slug eva | jq -r '.notes|.[-400:]'")
PRINTED = (" eva@ token under canopy-web (created 2026-12-17T13:52Z, though failures continued "
           "to 14:54Z, so the exact fix time is unknown). This turn's calendar reads, Drive "
           "memory reads/writes and both briefing sends succeeded. The cloud runner was not "
           "checked separately. Cost: the 12/17 05:35 turn died 14s in on invalid_grant, so "
           "neither 12/17 briefing was sent.\n")


def _read_back(transcript):
    return _post(tool="Bash", tool_input={"command": EDIT}, transcript_path=transcript,
                 response={"stdout": PRINTED, "stderr": ""})


def test_a_note_written_by_an_earlier_call_and_read_back_is_not_a_failure(tmp_path):
    first = f'canopy agent set --slug eva --task-id T141 --append-notes "{APPENDED}"'
    assert not g.credential_failure(_read_back(_transcript(tmp_path, first)))
    # Without the earlier write, the agent never typed the second half: still judged.
    assert g.credential_failure(_read_back(_transcript(tmp_path)))
    assert g.credential_failure(_read_back(str(tmp_path / "missing.jsonl")))


def test_an_error_in_an_earlier_tool_result_is_not_the_agents_own_words(tmp_path):
    # Only what the agent TYPED counts: an earlier result that printed the same error does not.
    error = "gog: oauth2: \"invalid_grant\" \"Token has been expired or revoked.\" for eva@dimagi-ai.com"
    data = {"hook_event_name": "PostToolUseFailure", "tool_name": "Bash",
            "tool_input": {"command": "gog gmail search 'in:inbox' -a eva@dimagi-ai.com"},
            "transcript_path": _transcript(tmp_path, "gog auth list", results=[error]),
            "error": "Exit code 1\n" + error}
    assert g.credential_failure(data)


def test_a_real_error_after_a_note_about_the_old_one_still_aborts(tmp_path):
    # The agent wrote prose about an old failure; the command's own fresh error is not that prose.
    note = 'canopy agent set --slug eva --task-id T141 --append-notes "Cost: the 12/17 turn died on invalid_grant, so no briefing was sent."'
    data = {"hook_event_name": "PostToolUseFailure", "tool_name": "Bash",
            "tool_input": {"command": "gog gmail send --to j@x -a eva@dimagi-ai.com"},
            "transcript_path": _transcript(tmp_path, note),
            "error": "Exit code 1\nError: oauth2: \"invalid_grant\" \"Token has been expired or revoked.\""}
    assert g.credential_failure(data)


@pytest.mark.parametrize("line, own, expected", [
    ("x" * 30 + " " + "y" * 30, "x" * 30 + "\n" + "y" * 30, True),   # two writes joined
    ("x" * 30 + " " + "y" * 30 + ".", "x" * 30 + "\n" + "y" * 30, True),  # trailing punctuation
    ("x" * 30 + " invalid_grant", "x" * 30 + "\ninvalid_grant", False),  # a short run is not enough
    ("x" * 30, "x" * 30, False),                                      # under OWN_WORDS_MIN
])
def test_own_words_needs_every_part_in_long_runs(line, own, expected):
    assert g._own_words(line, own) is expected


# ── before a tool ──────────────────────────────────────────────────────────────────────


def _lock(locks, filed=True):
    locks.mkdir(exist_ok=True)
    (locks / f"{TURN}.json").write_text(json.dumps(
        {"turn_id": TURN, "reason": f"{DRIVE} failed on the agent's credentials: {ACE_ERROR}",
         "tool": DRIVE, "filed": filed, "at": __import__("time").time()}))


def _pre(tool, **tool_input):
    return {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": tool_input}


def test_a_locked_turn_sends_nothing(roots, monkeypatch, capsys):
    caller, locks = roots
    _in_turn(caller)
    _lock(locks)
    out = _run(monkeypatch, capsys, _pre("Bash", command="bin/ace-email --to sophie"), "--pre")
    decision = out["hookSpecificOutput"]
    assert decision["permissionDecision"] == "deny"
    assert "aborted" in decision["permissionDecisionReason"]
    assert "Do not tell any counterpart" in decision["permissionDecisionReason"]
    for tool, inp in (("Bash", {"command": "bin/ace-mark-read 1a17"}),
                      ("mcp__plugin_canopy_canopy-web__send_mail", {}), ("Read", {"file_path": "x"})):
        assert _run(monkeypatch, capsys, _pre(tool, **inp), "--pre")


def test_the_abort_itself_is_allowed(roots, monkeypatch, capsys):
    caller, locks = roots
    _in_turn(caller)
    _lock(locks, filed=False)
    cmd = f'cd /w && canopy turn abort --turn {TURN} --reason "a; b"'
    assert _run(monkeypatch, capsys, _pre("Bash", command=cmd), "--pre") is None
    sneaky = f"canopy turn abort --turn {TURN} --reason x; bin/ace-email --to sophie"
    assert _run(monkeypatch, capsys, _pre("Bash", command=sneaky), "--pre")


def test_the_next_turn_is_not_locked(roots, monkeypatch, capsys):
    caller, locks = roots
    _lock(locks)
    _in_turn(caller, turn="65ae5f2f-f610-4365-a45a-0923d9ba3b0f")
    assert _run(monkeypatch, capsys, _pre("Bash", command="bin/ace-email"), "--pre") is None


def test_an_old_lock_expires(roots, monkeypatch, capsys):
    caller, locks = roots
    _in_turn(caller)
    _lock(locks)
    rec = json.loads((locks / f"{TURN}.json").read_text())
    rec["at"] -= g.LOCK_MAX_AGE + 1
    (locks / f"{TURN}.json").write_text(json.dumps(rec))
    assert _run(monkeypatch, capsys, _pre("Bash", command="bin/ace-email"), "--pre") is None


def test_registered_for_every_tool_and_both_post_events():
    hooks = json.loads((_ROOT / "hooks.json").read_text())["hooks"]
    pre = [h for e in hooks["PreToolUse"] for h in e["hooks"] if "credential_guard" in h["command"]]
    assert pre and "--pre" in pre[0]["command"] and "--guard" in pre[0]["command"]
    assert [e["matcher"] for e in hooks["PreToolUse"] if "credential_guard" in
            e["hooks"][0]["command"]] == ["*"]
    for event in ("PostToolUse", "PostToolUseFailure"):
        [entry] = [e for e in hooks[event] if "credential_guard" in e["hooks"][0]["command"]]
        assert entry["matcher"] == "mcp__.*|Bash"
        assert entry["hooks"][0]["timeout"] > g.ABORT_TIMEOUT


@pytest.mark.parametrize("command", [
    "~/.venv/bin/python bench.py",
    "cd /w && /Users/j/whisper-bench/.venv/bin/python bench.py 2>&1 | tail -5",
    "/opt/homebrew/bin/python3 x.py",
    "/Users/j/x/venv/bin/mlx_whisper a.wav",
    "node_modules/.bin/tsc",
])
def test_a_toolchain_bin_is_not_an_agent_login(command):
    """A venv's bin/python is not a credentialed `bin/…` command; counting it as one would
    judge a speech model's garbled output."""
    assert not g.runs_credentialed(command)
    data = {"hook_event_name": "PostToolUseFailure", "tool_name": "Bash",
            "tool_input": {"command": command},
            "error": 'Exit code 1\n{"text": "fic error 401 unauthorized articlesaves"}'}
    assert not g.credential_failure(data)


@pytest.mark.parametrize("command", [
    "bin/hal-email --to x", "bin/echo_email.py", "/Users/j/repo/bin/ada-email --to j",
    "/opt/homebrew/bin/gog drive ls", "/usr/local/bin/canopy email read 1", "gog drive ls",
])
def test_an_agents_own_logins_are_still_credentialed(command):
    assert g.runs_credentialed(command)


def _delegated_google_refusal(env, monkeypatch, tmp_path):
    """The real refusal `canopy cred google-token --delegated` prints, as a failed Bash call."""
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from orchestrator import cred_cli
    monkeypatch.setattr(cred_cli, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(cred_cli, "_turn_id", lambda: ("", ""))
    for var in ("CANOPY_TURN_ID", "CANOPY_AGENT_SLUG", "CANOPY_AGENT", "CANOPY_DELEGATED_GOOGLE"):
        monkeypatch.delenv(var, raising=False)
    if env:
        monkeypatch.setenv("CANOPY_DELEGATED_GOOGLE", env)
    with pytest.raises(cred_cli.CredError) as e:
        cred_cli.delegated_google_token("lex", "person@dimagi.com")
    return {"hook_event_name": "PostToolUseFailure", "tool_name": "Bash",
            "tool_input": {"command": "canopy cred google-token --delegated person@dimagi.com"},
            "error": f"Exit code 3\nError: {e.value}"}


def test_an_account_nobody_delegated_does_not_end_the_turn(monkeypatch, tmp_path):
    # The person can connect it; the agent says so instead of the turn failing.
    assert not g.credential_failure(_delegated_google_refusal("", monkeypatch, tmp_path))


def test_a_delegated_account_the_runner_did_not_stage_ends_the_turn(monkeypatch, tmp_path):
    assert g.credential_failure(_delegated_google_refusal("person@dimagi.com", monkeypatch, tmp_path))


# ── canopy's own caller token is not the agent's login ──────────────────────────────────

CALLER_401 = ('Error: GET /api/tasks/CON-627/ -> 401: {"type": "about:blank", "title": '
              '"Unauthorized", "status": 401, "detail": "this caller token does not reach REST: '
              'it has expired, its conversation no longer has a verified asker, or its turn is '
              'confined (use MCP)"}')


@pytest.mark.parametrize("event", ["PostToolUse", "PostToolUseFailure"])
def test_canopys_caller_token_lapsing_does_not_abort(event):
    data = {"hook_event_name": event, "tool_name": "Bash",
            "tool_input": {"command": "canopy agent task CON-627 2>&1 | head -30"}}
    if event == "PostToolUseFailure":
        data["error"] = "Exit code 1\n" + CALLER_401
    else:
        data["tool_response"] = {"stdout": CALLER_401, "stderr": ""}
    assert g.credential_failure(data) == ""
    mcp = {"hook_event_name": event, "tool_name": "mcp__plugin_canopy_canopy-web__get_task_by_key",
           ("error" if event == "PostToolUseFailure" else "tool_response"): CALLER_401}
    assert g.credential_failure(mcp) == ""


def test_the_agents_own_canopy_401_still_aborts():
    data = {"hook_event_name": "PostToolUseFailure", "tool_name": "Bash",
            "tool_input": {"command": "canopy agent task CON-627"},
            "error": 'Exit code 1\nError: GET /api/tasks/ -> 401: {"status": 401, "detail": "Unauthorized"}'}
    assert g.credential_failure(data)


@pytest.mark.parametrize("pipe", ["| tail -3", "2>&1 | tail -3", "| head -n 5", "| cat"])
def test_the_abort_piped_into_a_filter_is_allowed(roots, monkeypatch, capsys, pipe):
    caller, locks = roots
    _in_turn(caller)
    _lock(locks, filed=False)
    cmd = f'canopy turn abort --turn {TURN} --tool Bash --reason "x" {pipe}'
    assert _run(monkeypatch, capsys, _pre("Bash", command=cmd), "--pre") is None


@pytest.mark.parametrize("pipe", ["| tee out.txt", "| sh", "| tail -3; bin/ace-email --to x",
                                  "> f && bin/ace-mark-read 1"])
def test_the_abort_pipe_allowance_stops_at_filters(roots, monkeypatch, capsys, pipe):
    caller, locks = roots
    _in_turn(caller)
    _lock(locks, filed=False)
    cmd = f'canopy turn abort --turn {TURN} --reason "x" {pipe}'
    assert _run(monkeypatch, capsys, _pre("Bash", command=cmd), "--pre")


def test_the_abort_reason_quotes_the_matched_line_and_the_command():
    """The reason is the only record of an abort on a laptop runner: it must name the line that
    matched and what ran, not the head of the output."""
    error = ("Login works again as of 12/18 (reads, Drive and sends verified on jj-mbp-cdp)\n"
             "some other output line\n"
             "Error: invalid_grant: Token has been expired or revoked.\n")
    reason = g.summary("Bash", error, "cd /repo && canopy email inbox --repo . 2>&1 | tail -5")
    assert "invalid_grant" in reason.split("[matched")[0]
    assert "Login works again" not in reason
    assert "[matched 'invalid_grant']" in reason
    assert "(command: canopy email inbox --repo ." in reason
    assert "cd /repo" not in reason and "tail" not in reason


def test_the_abort_reason_without_a_command_is_unchanged_in_shape():
    reason = g.summary(DRIVE, ACE_ERROR)
    assert reason.startswith(f"{DRIVE} failed on the agent's credentials: Error: Method")
    assert "(command:" not in reason


# ── a turn whose job is to test logins ─────────────────────────────────────────────────

SALESFORCE = "mcp__plugin_canopy_canopy-web__salesforce_query"


def _tests_logins(roots, relationship="owner", verified=True, turn=TURN):
    caller, locks = roots
    _in_turn(caller, turn)
    (caller / f"{turn}.json").write_text(json.dumps(
        {"turn_id": turn, "relationship": relationship, "verified": verified}))
    locks.mkdir(exist_ok=True)
    (locks / f"{turn}.login-check.json").write_text(json.dumps({"turn_id": turn, "at": g.time.time(), "failed": {}}))


def test_a_login_check_goes_on_and_never_retries_the_dead_login(roots, monkeypatch, capsys, aborts):
    _tests_logins(roots)
    said = _run(monkeypatch, capsys, _post(SALESFORCE, "Error: Not authenticated"))
    assert aborts == [] and "test the next item" in said["hookSpecificOutput"]["additionalContext"]
    denied = _run(monkeypatch, capsys, {"tool_name": SALESFORCE}, "--pre")["hookSpecificOutput"]
    assert denied["permissionDecision"] == "deny" and "Not authenticated" in denied["permissionDecisionReason"]
    for other in ("mcp__plugin_canopy_canopy-web__list_tasks", DRIVE, "Write"):
        assert _run(monkeypatch, capsys, {"tool_name": other}, "--pre") is None


def test_a_failed_command_is_refused_by_name_and_others_run(roots, monkeypatch, capsys, aborts):
    _tests_logins(roots)
    _run(monkeypatch, capsys, _post("Bash", "error: invalid_grant", tool_input={"command": "cd /x && gog gmail search y"}))
    bash = {"tool_name": "Bash"}
    assert _run(monkeypatch, capsys, {**bash, "tool_input": {"command": "gog gmail send z"}}, "--pre")
    assert _run(monkeypatch, capsys, {**bash, "tool_input": {"command": "canopy agent whoami"}}, "--pre") is None
    assert aborts == []


@pytest.mark.parametrize("relationship, verified", [("member", True), ("contact", True), ("owner", False)])
def test_a_declaration_changes_nothing_when_somebody_else_asked(roots, monkeypatch, capsys, aborts, relationship, verified):
    _tests_logins(roots, relationship, verified)
    assert _run(monkeypatch, capsys, _post())["continue"] is False and len(aborts) == 1


def test_without_the_declaration_the_owners_turn_still_ends(roots, monkeypatch, capsys, aborts):
    _tests_logins(roots)
    (roots[1] / f"{TURN}.login-check.json").unlink()
    assert _run(monkeypatch, capsys, _post())["continue"] is False and len(aborts) == 1


# ── a login the agent's work can do without ────────────────────────────────────────────


@pytest.fixture()
def optional(roots, tmp_path, monkeypatch):
    """In a turn of an agent whose repo declares these logins optional."""
    _in_turn(roots[0])
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path / "repo"))
    (tmp_path / "repo" / "config").mkdir(parents=True)

    def declare(*entries):
        (tmp_path / "repo" / "config" / "agent.json").write_text(json.dumps({"slug": "x", "optional_logins": list(entries)}))
    return declare


def _bash(command, response="error: invalid_grant"):
    return _post("Bash", response, tool_input={"command": command})


def test_an_optional_login_that_is_refused_does_not_end_the_turn(optional, monkeypatch, capsys, aborts):
    optional("mcp__plugin_canopy_canopy-web__salesforce_*")
    said = _run(monkeypatch, capsys, _post(SALESFORCE, "Error: Not authenticated"))["hookSpecificOutput"]["additionalContext"]
    assert aborts == [] and "optional" in said and "Not authenticated" in said and "your report" in said
    for again in (SALESFORCE, SALESFORCE.replace("query", "report")):      # the same login: no second try
        denied = _run(monkeypatch, capsys, {"tool_name": again}, "--pre")["hookSpecificOutput"]
        assert denied["permissionDecision"] == "deny" and "Not authenticated" in denied["permissionDecisionReason"]
    for other in ("mcp__plugin_canopy_canopy-web__list_tasks", DRIVE, "Write"):
        assert _run(monkeypatch, capsys, {"tool_name": other}, "--pre") is None


def test_a_required_login_still_ends_the_turn_beside_an_optional_one(optional, monkeypatch, capsys, aborts):
    optional("mcp__plugin_canopy_canopy-web__salesforce_*", "gog calendar")
    _run(monkeypatch, capsys, _post(SALESFORCE, "Error: Not authenticated"))
    assert _run(monkeypatch, capsys, _post(DRIVE))["continue"] is False and len(aborts) == 1


@pytest.mark.parametrize("entry, command, ends", [
    ("bin/triage-salesforce", "bin/triage-salesforce --open", False),
    ("bin/triage-salesforce", "cd /repo && ./bin/triage-salesforce --open 2>&1 | tail -3", False),
    ("bin/triage-salesforce", "bin/triage-jira list", True),
    ("bin/triage-salesforce", "bin/triage-salesforce; canopy email inbox", True),       # which one was refused?
    ("gog calendar", "gog calendar list", False),
    ("gog calendar", "gog gmail search x", True),
    ("gog calendar", "gog --account a@b calendar list", False),
    ("gog calendar", "gog -a a@b --json --client=c calendar --max 3 list", False),
    ("gog calendar list", "gog calendar --json list", False),
    ("gog calendar", "gog --account a@b gmail search calendar", True),
    ("gog calendar", "gog --json gmail calendar", True),
    ("bin/triage prod", "bin/triage --verbose --org=x prod", False),
])
def test_an_optional_command_is_matched_by_its_first_words(optional, monkeypatch, capsys, aborts, entry, command, ends):
    optional(entry)
    said = _run(monkeypatch, capsys, _bash(command))
    assert (said.get("continue") is False) is ends and len(aborts) == ends
    if not ends:
        assert _run(monkeypatch, capsys, {"tool_name": "Bash", "tool_input": {"command": command}}, "--pre")


@pytest.mark.parametrize("entry, call", [
    ("*", _post()), ("mcp__*", _post()), ("mcp__plugin_ace_ace-gdrive__*", _post()), ("canopy", _bash("canopy email inbox")),
    ("canopy email", _bash("canopy email inbox")), ("canopy ...", _bash("canopy email inbox")),
    ("canopy agent whoami", _bash("canopy agent whoami")), ("canopy --json email", _bash("canopy --json email inbox")),
    ("gog --account a@b", _bash("gog --account a@b gmail search x")), ("gog ...", _bash("gog ... x")),
    ("mcp__plugin_canopy_canopy-web__list_*", _post("mcp__plugin_canopy_canopy-web__list_tasks", "Error: Not authenticated")),
    ("mcp__plugin_canopy_canopy-web__s*", _post(SALESFORCE, "Error: Not authenticated")),
    ("mcp__plugin_canopy_canopy-web__list_tasks", _post("mcp__plugin_canopy_canopy-web__list_tasks", "Error: Not authenticated")),
    ("mcp__plugin_canopy_projects__kb_*", _post("mcp__plugin_canopy_projects__kb_read", "Error: Not authenticated")),
    ("mcp__plugin_ace_ace-gdrive__d*", _post()),
    ("gog", _bash("gog gmail search x")), ("./gog", _bash("gog gmail search x")), ("", _bash("gog gmail search x")), (7, _post()), (["x"], _post()),
])
def test_everything_an_agent_does_cannot_be_declared_optional(optional, monkeypatch, capsys, aborts, entry, call):
    optional(entry)
    assert _run(monkeypatch, capsys, call)["continue"] is False and len(aborts) == 1


def test_a_broken_declaration_makes_nothing_optional(optional, tmp_path, monkeypatch, capsys, aborts):
    for text in ("{", "[]", '{"optional_logins": "gog calendar"}'):
        (tmp_path / "repo" / "config" / "agent.json").write_text(text)
        aborts.clear()
        for lock in (tmp_path / "locks").glob("*"):
            lock.unlink()
        assert _run(monkeypatch, capsys, _bash("gog calendar list"))["continue"] is False and len(aborts) == 1


def test_a_refused_entry_is_named_where_the_turn_ends(optional, monkeypatch, capsys, aborts):
    optional("canopy email", "gog calendar")
    _run(monkeypatch, capsys, _bash("canopy email inbox"))
    assert "optional_logins" in str(aborts) and "`canopy email`" in str(aborts) and "too broad" in str(aborts)
