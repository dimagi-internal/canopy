# tests/test_cli_agent.py
import json
import pytest
from click.testing import CliRunner
from orchestrator.cli import main


@pytest.fixture
def fake_http(monkeypatch):
    calls = []
    responses = {}

    def transport(method, url, headers, body):
        calls.append((method, url, json.loads(body) if body else None))
        return responses.get((method, url.split("/api/")[1]), (200, "{}"))

    monkeypatch.setenv("CANOPY_WEB_PAT", "t")
    monkeypatch.setenv("CANOPY_WEB_API_URL", "https://x.test")
    monkeypatch.setattr("orchestrator.canopy_web.urllib_transport", transport)
    return calls, responses


def test_agent_register(fake_http):
    calls, _ = fake_http
    r = CliRunner().invoke(main, ["agent", "register", "--slug", "echo", "--name", "Echo",
                                  "--email", "echo@dimagi-ai.com", "--persona", "p"])
    assert r.exit_code == 0, r.output
    assert calls[-1][:2] == ("POST", "https://x.test/api/agents/")
    assert calls[-1][2]["slug"] == "echo"


def test_moving_an_agent_keeps_its_identity(fake_http):
    """`--workspace` alone must not 422 (name is required), and passing `--name` to
    get past it must not blank email/description/persona, since the upsert
    replaces every field. Omitted fields come from the agent's current record."""
    calls, responses = fake_http
    responses[("GET", "agents/fizzy/")] = (200, json.dumps({
        "slug": "fizzy", "name": "Fizzy", "email": "fizzy@dimagi-ai.com",
        "description": "d", "persona": "p", "avatar_url": ""}))
    r = CliRunner().invoke(main, ["agent", "register", "--slug", "fizzy",
                                  "--workspace", "strategy"])
    assert r.exit_code == 0, r.output
    method, url, body = calls[-1]
    assert (method, url) == ("POST", "https://x.test/api/agents/")
    assert body["workspace"] == "strategy" and body["name"] == "Fizzy"
    assert body["email"] == "fizzy@dimagi-ai.com" and body["description"] == "d"


def test_an_explicit_option_wins_over_the_current_record(fake_http):
    calls, responses = fake_http
    responses[("GET", "agents/fizzy/")] = (200, json.dumps({"name": "Fizzy", "persona": "old"}))
    r = CliRunner().invoke(main, ["agent", "register", "--slug", "fizzy", "--persona", "new"])
    assert r.exit_code == 0, r.output
    assert calls[-1][2]["persona"] == "new" and calls[-1][2]["name"] == "Fizzy"


def test_a_new_agent_without_a_name_is_a_clear_error(fake_http):
    calls, responses = fake_http
    responses[("GET", "agents/fizzy/")] = (404, "not found")
    r = CliRunner().invoke(main, ["agent", "register", "--slug", "fizzy", "--workspace", "strategy"])
    assert r.exit_code != 0 and "pass --name" in r.output
    assert not any(c[0] == "POST" for c in calls)


def test_agent_actions_lists_the_pending_queue(fake_http):
    calls, responses = fake_http
    responses[("GET", "agents/echo/actions/?status=pending")] = (
        200, json.dumps([{"id": 7, "agent_slug": "echo", "task_ext_id": "T3", "action": "nudge",
                          "comment": "now please", "by": "jj", "status": "pending"}]))
    r = CliRunner().invoke(main, ["agent", "actions", "--slug", "echo"])
    assert r.exit_code == 0, r.output
    assert calls[0][:2] == ("GET", "https://x.test/api/agents/echo/actions/?status=pending")
    assert "#7" in r.output and "nudge" in r.output and "T3" in r.output
    assert "now please" in r.output


def test_agent_actions_empty_queue(fake_http):
    _, responses = fake_http
    responses[("GET", "agents/echo/actions/?status=pending")] = (200, "[]")
    r = CliRunner().invoke(main, ["agent", "actions", "--slug", "echo"])
    assert r.exit_code == 0, r.output
    assert "no pending actions" in r.output


def test_the_drain_marks_each_action_applied(fake_http):
    """The turn-start drain: list pending actions, carry each out, mark each applied."""
    calls, responses = fake_http
    responses[("GET", "agents/echo/actions/?status=pending")] = (
        200, json.dumps([{"id": 7, "task_ext_id": "T3", "action": "approve"},
                         {"id": 8, "task_ext_id": "T4", "action": "decline", "comment": "no"}]))
    runner = CliRunner()
    assert runner.invoke(main, ["agent", "actions", "--slug", "echo"]).exit_code == 0
    for action_id in ("7", "8"):
        r = runner.invoke(main, ["agent", "applied", "--slug", "echo", "--id", action_id,
                                 "--note", "done"])
        assert r.exit_code == 0, r.output
    assert [c for c in calls if c[0] == "POST"] == [
        ("POST", "https://x.test/api/agents/echo/actions/7/applied", {"result_note": "done"}),
        ("POST", "https://x.test/api/agents/echo/actions/8/applied", {"result_note": "done"}),
    ]


def test_agent_tasks_lists(fake_http):
    calls, responses = fake_http
    responses[("GET", "agents/echo/tasks/")] = (
        200, json.dumps([{"ext_id": "T1", "title": "a"}, {"ext_id": "T2", "title": "b"}]))
    r = CliRunner().invoke(main, ["agent", "tasks", "--slug", "echo"])
    assert r.exit_code == 0, r.output
    assert calls[0][:2] == ("GET", "https://x.test/api/agents/echo/tasks/")
    assert "T1" in r.output and "T2" in r.output


def test_agent_applied(fake_http):
    calls, _ = fake_http
    r = CliRunner().invoke(main, ["agent", "applied", "--slug", "echo", "--id", "7", "--note", "ok"])
    assert r.exit_code == 0, r.output
    assert calls[0] == ("POST", "https://x.test/api/agents/echo/actions/7/applied", {"result_note": "ok"})


@pytest.mark.parametrize("verb", ["commands", "apply", "work", "tasks-sync"])
def test_the_old_verbs_are_gone(verb):
    r = CliRunner().invoke(main, ["agent", verb, "--help"])
    assert r.exit_code != 0


def test_agent_error_exits_nonzero(fake_http):
    calls, responses = fake_http
    responses[("POST", "agents/echo/actions/7/applied")] = (404, "missing")
    r = CliRunner().invoke(main, ["agent", "applied", "--slug", "echo", "--id", "7"])
    assert r.exit_code != 0
    assert "404" in r.output


def test_agent_add_leaves_the_number_to_canopy_web(fake_http):
    calls, responses = fake_http
    responses[("POST", "agents/hal/tasks/")] = (201, json.dumps([{"ext_id": "T4"}]))
    r = CliRunner().invoke(main, [
        "agent", "add", "--slug", "hal", "--title", "Track the thing",
        "--next-action", "Read the doc", "--status", "In progress",
        "--owner", "Jonathan", "--assigned", "Hal",
        "--links", "Thread|https://t.example, https://bare.example"])
    assert r.exit_code == 0, r.output
    method, url, body = calls[-1]
    assert (method, url) == ("POST", "https://x.test/api/agents/hal/tasks/")
    task = body[0]                                     # a BARE list
    # A number picked here could be one a concurrent add also picked: the second add would be
    # handed the first one's card back and report success.
    assert "ext_id" not in task and "idempotency_key" not in task
    assert task["origin"] == "task-tracker" and "source" not in task
    assert task["status"] == "in_progress"             # human text normalized
    assert task["links"] == [
        {"label": "Thread", "url": "https://t.example"},
        {"label": "link", "url": "https://bare.example"},
    ]
    assert json.loads(r.output)["added"] == "T4"


def test_agent_add_explicit_ext_id_skips_board_read(fake_http):
    calls, _ = fake_http
    r = CliRunner().invoke(main, ["agent", "add", "--slug", "hal",
                                  "--title", "X", "--ext-id", "T99"])
    assert r.exit_code == 0, r.output
    assert all(m != "GET" for m, _, _ in calls)        # no list_tasks round-trip
    assert calls[-1][2][0]["ext_id"] == "T99"
    assert calls[-1][2][0]["status"] == "suggested"   # default


def test_task_status_normalization_and_links_parsing():
    from orchestrator.agent_cli import normalize_task_status, parse_task_links
    assert normalize_task_status("Shipped") == "done"
    assert normalize_task_status("won't do") == "declined"
    assert normalize_task_status("Blocked") == "in_progress"   # waiting is assigned, not status
    assert normalize_task_status("") == "suggested"
    assert parse_task_links("") == []
    assert parse_task_links("A|u1, B|u2") == [
        {"label": "A", "url": "u1"}, {"label": "B", "url": "u2"}]


def test_agent_coverage_cli_json_output(monkeypatch):
    fake = {"ok": True, "agents": [{
        "agent": "eva", "window_days": 30,
        "corpus": {"transcripts": 7, "entries": 100, "adequate": True},
        "persona": {"present": True, "path": "persona.md", "bytes": 2707},
        "activity": {}, "bursts": [{"id": 1, "start": "2026-07-01", "end": "2026-07-02",
                                    "active_days": 2, "sessions": 2}],
        "skills": [{"name": "cea-botec", "bucket": "never_live", "opportunity_bursts": [1, 2],
                    "used_bursts": [], "live": False, "evidence": []}]}]}
    monkeypatch.setattr("orchestrator.agent_coverage.run_agent_coverage",
                        lambda *a, **k: fake)
    res = CliRunner().invoke(main, ["agent", "coverage", "--slug", "eva", "--json-output"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["agents"][0]["skills"][0]["bucket"] == "never_live"


def test_agent_coverage_cli_human_output_leads_with_decayed(monkeypatch):
    fake = {"ok": True, "agents": [{
        "agent": "eva", "window_days": 30,
        "corpus": {"transcripts": 7, "entries": 100, "adequate": True},
        "persona": {"present": False, "path": None, "bytes": 0},
        "activity": {}, "bursts": [{"id": 1, "start": "2026-07-01", "end": "2026-07-02",
                                    "active_days": 2, "sessions": 2}],
        "skills": [
            {"name": "lead-outreach", "bucket": "decayed", "opportunity_bursts": [1, 2],
             "used_bursts": [1], "live": False, "evidence": []},
            {"name": "turn", "bucket": "live", "opportunity_bursts": [1, 2],
             "used_bursts": [2], "live": True, "evidence": []}]}]}
    monkeypatch.setattr("orchestrator.agent_coverage.run_agent_coverage",
                        lambda *a, **k: fake)
    res = CliRunner().invoke(main, ["agent", "coverage", "--slug", "eva"])
    assert res.exit_code == 0, res.output
    assert "decayed" in res.output and "lead-outreach" in res.output
    assert "no persona.md" in res.output


# --- `agent set --task-id` accepts the board's own T<N>, not just the DB id ---
# The ext_id is the ONLY identifier the board surfaces (card label, `agent add` output,
# `agent turn --task`, `agent dispatch --task`). Requiring the numeric id here cost every
# agent a failed call plus a JSON grep on each task patch.

def test_agent_set_patches_by_ext_id_without_a_board_read(fake_http):
    """canopy-web addresses a task by its ext_id — there is no numeric id to resolve
    to, so a plain `set` costs exactly one PATCH."""
    calls, _ = fake_http
    r = CliRunner().invoke(main, ["agent", "set", "--slug", "hal",
                                  "--task-id", "T7", "--plan", "p"])
    assert r.exit_code == 0, r.output
    assert calls == [("PATCH", "https://x.test/api/agents/hal/tasks/T7/", {"plan": "p"})]


def test_agent_set_unknown_ext_id_names_the_fix(fake_http):
    calls, responses = fake_http
    responses[("PATCH", "agents/hal/tasks/T99/")] = (404, '{"detail": "task T99 not found"}')
    r = CliRunner().invoke(main, ["agent", "set", "--slug", "hal",
                                  "--task-id", "T99", "--plan", "p"])
    assert r.exit_code != 0
    assert "T99" in r.output and "canopy agent tasks" in r.output


# --- `agent set --title` so a card whose HEADLINE is wrong can be corrected ---
# The API accepts `title` on the task PATCH; the CLI must pass it, otherwise a
# task whose title asserts something false could only be corrected in fields nobody reads
# at a glance (a headline like "every repo's CI is dark" after that diagnosis is disproven).

def test_agent_set_can_correct_a_wrong_title(fake_http):
    calls, _ = fake_http
    r = CliRunner().invoke(main, ["agent", "set", "--slug", "hal",
                                  "--task-id", "T86", "--title", "what was actually true"])
    assert r.exit_code == 0, r.output
    patch = [c for c in calls if c[0] == "PATCH"]
    assert patch[0][1] == "https://x.test/api/agents/hal/tasks/T86/"
    assert patch[0][2] == {"title": "what was actually true"}


def test_agent_set_title_is_omitted_when_not_passed(fake_http):
    """The patch stays sparse — an unset --title must not blank the card's headline."""
    calls, _ = fake_http
    r = CliRunner().invoke(main, ["agent", "set", "--slug", "hal",
                                  "--task-id", "T71", "--plan", "p"])
    assert r.exit_code == 0, r.output
    assert "title" not in [c for c in calls if c[0] == "PATCH"][0][2]


# ── `agent tasks` filtering ──────────────────────────────────────
# The board drain runs at the start of EVERY turn for every agent, so it must not return
# the agent's entire task history (30KB for two open tasks overflows the tool-output
# limit and forces a hand-written filter each time).

_BOARD = [
    {"ext_id": "T1", "title": "shipped thing", "status": "done"},
    {"ext_id": "T2", "title": "not relevant", "status": "declined"},
    {"ext_id": "T3", "title": "live work", "status": "in_progress"},
    {"ext_id": "T4", "title": "an idea", "status": "suggested"},
]


def _tasks(fake_http, *args):
    _, responses = fake_http
    responses[("GET", "agents/echo/tasks/")] = (200, json.dumps(_BOARD))
    r = CliRunner().invoke(main, ["agent", "tasks", "--slug", "echo", *args])
    assert r.exit_code == 0, r.output
    return [t["ext_id"] for t in json.loads(r.output)]


def test_agent_tasks_unfiltered_by_default(fake_http):
    """The ext_id path needs the FULL set including resolved tasks — the default must
    not change, or `agent add` starts reusing ids."""
    assert _tasks(fake_http) == ["T1", "T2", "T3", "T4"]


def test_agent_tasks_open_excludes_resolved(fake_http):
    assert _tasks(fake_http, "--open") == ["T3", "T4"]


@pytest.mark.parametrize("flag", ["--json", "--json-output"])
def test_agent_tasks_accepts_the_json_flag(fake_http, flag):
    """The output is always JSON; asking for it must not be an error (as `agent task`)."""
    assert _tasks(fake_http, "--open", flag) == ["T3", "T4"]


def test_agent_tasks_status_filters_to_one(fake_http):
    assert _tasks(fake_http, "--status", "in_progress") == ["T3"]


def test_agent_tasks_status_is_repeatable(fake_http):
    assert _tasks(fake_http, "--status", "done", "--status", "declined") == ["T1", "T2"]


def test_agent_tasks_status_accepts_human_spelling(fake_http):
    """`normalize_task_status` already understands "In progress"; a filter that only
    matched the canonical token would silently return nothing instead of erroring."""
    assert _tasks(fake_http, "--status", "In progress") == ["T3"]
    assert _tasks(fake_http, "--status", "wip") == ["T3"]


def _board_of(fake_http, card, *args):
    _, responses = fake_http
    responses[("GET", "agents/echo/tasks/")] = (200, json.dumps([card]))
    r = CliRunner().invoke(main, ["agent", "tasks", "--slug", "echo", *args])
    assert r.exit_code == 0, r.output
    return json.loads(r.output)[0]


_LONG_CARD = {"key": "CON-1", "ext_id": "T1", "title": "live work", "status": "in_progress", "next_action": "",
              "priority": 0, "ask_open": False, "score": "", "milestone": None, "labels": [],
              "notes": "first run. " * 300 + "newest note"}


def test_agent_tasks_prints_a_short_row_per_card(fake_http):
    """19 open cards were 84 KB, more than one tool result holds: over half of it old notes."""
    row = _board_of(fake_http, _LONG_CARD)
    assert row["notes"].endswith("newest note") and len(row["notes"]) < 250
    assert row["notes_chars"] == len(_LONG_CARD["notes"])
    assert not {"score", "milestone", "labels"} & set(row)
    assert (row["next_action"], row["priority"], row["ask_open"]) == ("", 0, False)


@pytest.mark.parametrize("more", [[], ["--open"], ["--full"]])
def test_a_list_has_one_card_to_a_line(fake_http, more):
    """`canopy agent tasks | grep <word>` returned the whole board, 400 KB on one line, in one session of ten."""
    _big_board(fake_http, 3)
    out = CliRunner().invoke(main, ["agent", "tasks", "--slug", "echo", *more]).stdout
    cards = json.loads(out)
    lines = [line.rstrip(",") for line in out.splitlines()]
    assert cards and lines[0] == "[" and lines[-1] == "]" and [json.loads(line) for line in lines[1:-1]] == cards


def test_agent_tasks_full_prints_the_whole_card(fake_http):
    assert _board_of(fake_http, _LONG_CARD, "--full") == _LONG_CARD


def _big_board(fake_http, n=202):
    _, responses = fake_http
    board = [{**_LONG_CARD, "key": f"CON-{i}", "ext_id": f"connect-{i}", "title": "A title of some length " * 5,
              "waiting_on_email": "someone@example.com", "due": "2027-01-04"} for i in range(n)]
    responses[("GET", "agents/echo/tasks/")] = (200, json.dumps(board))
    return board


def test_a_board_of_two_hundred_cards_is_read_in_one_answer(fake_http):
    """It was 238 KB for 202 open cards, so the agent saw the first 2 KB of a file."""
    board = _big_board(fake_http)
    r = CliRunner().invoke(main, ["agent", "tasks", "--slug", "echo", "--open", "--brief"])
    assert r.exit_code == 0, r.output
    lines = r.output.splitlines()
    assert len(r.output) < 40_000 and [line.split()[0] for line in lines[1:]] == [c["key"] for c in board]
    assert "in_progress, waits for someone@example.com, due 2027-01-04" in lines[1]


def test_a_board_too_long_for_one_answer_says_how_to_read_it_and_stays_whole_json(fake_http):
    board = _big_board(fake_http)
    r = CliRunner().invoke(main, ["agent", "tasks", "--slug", "echo", "--open"])
    assert "--brief" in r.stderr and len(json.loads(r.stdout)) == len(board)
    _big_board(fake_http, 3)
    assert CliRunner().invoke(main, ["agent", "tasks", "--slug", "echo"]).stderr == ""


@pytest.mark.parametrize("other", ["--full", "--json"])
def test_brief_goes_with_no_other_form(fake_http, other):
    _big_board(fake_http, 1)
    r = CliRunner().invoke(main, ["agent", "tasks", "--slug", "echo", "--brief", other])
    assert r.exit_code != 0 and "--brief" in r.output


def _one_card(fake_http, card, *args):
    _, responses = fake_http
    responses[("GET", "agents/echo/tasks/T1/")] = (200, json.dumps(card))
    r = CliRunner().invoke(main, ["agent", "task", "T1", "--slug", "echo", *args])
    assert r.exit_code == 0, r.output
    return json.loads(r.output)


def test_one_long_card_fits_one_answer_and_full_gives_all_of_it(fake_http):
    """A card a reminder adds to every day was 76 KB: notes, and a history that repeats each next step."""
    card = {**_LONG_CARD, "notes": "old. " * 5000 + "newest note", "plan": "p" * 9000,
            "events": [{"id": i, "old": "o" * 900, "new": "n" * 900, "comment": ""} for i in range(60)],
            "actions": [{"id": i, "comment": "c" * 1900} for i in range(7, 0, -1)]}
    got = _one_card(fake_http, card)
    assert len(json.dumps(got)) < 30_000 and got["title"] == card["title"]
    assert got["notes"].endswith("newest note") and f"of {len(card['notes'])} characters" in got["shortened"]
    assert got["events"][-1]["id"] == 59 and got["actions"][0]["id"] == 7
    assert "--full" in got["shortened"]
    assert _one_card(fake_http, card, "--full") == card


@pytest.mark.parametrize("fields", [
    {"ask_body": "a" * 60_000}, {"next_action": "n" * 60_000}, {"on_approve": [{"prompt": "x" * 90_000}]},
    {"links": [{"label": f"PR {i}", "url": "https://example.com/" + "u" * 90} for i in range(300)]},
    {"labels": [f"label-{i}" for i in range(3000)]}, {"notes": "\u6f22" * 20_000}, {"notes": None, "plan": "p" * 60_000},
    {"status_names": {f"k{i}": "v" * 100 for i in range(900)}}])
def test_a_card_long_for_any_other_reason_fits_too_and_says_what_was_cut(fake_http, fields):
    got = _one_card(fake_http, {**_LONG_CARD, **fields})
    assert len(json.dumps(got)) < 30_000 and got["title"] == _LONG_CARD["title"]
    [cut] = [k for k in fields if fields[k]]
    assert f"`{cut}`" in got["shortened"]


def test_the_word_on_a_long_board_stays_out_of_a_pipe(fake_http, monkeypatch):
    """`canopy agent tasks ... 2>&1 | jq` must still read JSON."""
    from orchestrator import agent_cli
    monkeypatch.setattr(agent_cli, "_into_a_pipe", lambda: True)
    _big_board(fake_http)
    assert CliRunner().invoke(main, ["agent", "tasks", "--slug", "echo"]).stderr == ""


def test_a_card_that_fits_is_printed_as_it_is(fake_http):
    assert _one_card(fake_http, _LONG_CARD) == _LONG_CARD


def test_agent_set_answers_with_the_short_row(fake_http):
    """Six updates printed 59 KB: each one answered with the card's whole history."""
    _, responses = fake_http
    responses[("PATCH", "agents/echo/tasks/T1/")] = (200, json.dumps(_LONG_CARD))
    r = CliRunner().invoke(main, ["agent", "set", "--slug", "echo", "--task-id", "T1", "--status", "done",
                                  "--next-action", ""])
    assert r.exit_code == 0, r.output
    row = json.loads(r.output)
    assert row["ext_id"] == "T1" and row["notes_chars"] == len(_LONG_CARD["notes"])


def test_agent_tasks_open_and_status_together_is_an_error(fake_http):
    _, responses = fake_http
    responses[("GET", "agents/echo/tasks/")] = (200, json.dumps(_BOARD))
    r = CliRunner().invoke(
        main, ["agent", "tasks", "--slug", "echo", "--open", "--status", "done"])
    assert r.exit_code != 0
    assert "alternatives" in r.output


def test_agent_move_posts_to_the_move_route(fake_http):
    """A move carries the agent's history; the CLI is a thin verb over it."""
    calls, responses = fake_http
    report = {"agent": "fizzy", "source": "shayoni", "destination": "dimagi", "dry_run": False,
              "moved": True, "tables": [], "left_behind": [], "stops_working": []}
    responses[("POST", "agents/fizzy/move")] = (200, json.dumps(report))
    r = CliRunner().invoke(main, ["agent", "move", "--slug", "fizzy", "--to", "dimagi"])
    assert r.exit_code == 0, r.output
    assert calls[-1] == ("POST", "https://x.test/api/agents/fizzy/move", {"workspace": "dimagi"})
    assert json.loads(r.output)["moved"] is True


def test_agent_move_dry_run_changes_nothing_server_side(fake_http):
    calls, responses = fake_http
    responses[("POST", "agents/fizzy/move?dry_run=1")] = (200, json.dumps({"dry_run": True}))
    r = CliRunner().invoke(main, ["agent", "move", "--slug", "fizzy", "--to", "dimagi", "--dry-run"])
    assert r.exit_code == 0, r.output
    assert calls[-1][:2] == ("POST", "https://x.test/api/agents/fizzy/move?dry_run=1")


def test_agent_move_refusal_is_a_clean_error(fake_http):
    calls, responses = fake_http
    responses[("POST", "agents/fizzy/move")] = (
        403, json.dumps({"detail": "moving an agent requires being its owner or one of its admins"}))
    r = CliRunner().invoke(main, ["agent", "move", "--slug", "fizzy", "--to", "dimagi"])
    assert r.exit_code != 0
    assert "owner or one of its admins" in r.output


def test_register_records_an_explicit_repo_normalised(fake_http):
    calls, _ = fake_http
    r = CliRunner().invoke(main, ["agent", "register", "--slug", "echo", "--name", "Echo",
                                  "--email", "e@x", "--description", "d", "--persona", "p",
                                  "--avatar-url", "a", "--repo",
                                  "git@github.com:dimagi-internal/echo.git"])
    assert r.exit_code == 0, r.output
    assert calls[-1][2]["repo_url"] == "https://github.com/dimagi-internal/echo"


def test_register_without_a_repo_sends_none(fake_http):
    calls, _ = fake_http
    r = CliRunner().invoke(main, ["agent", "register", "--slug", "echo", "--name", "Echo"])
    assert r.exit_code == 0, r.output
    assert "repo_url" not in calls[-1][2]


def test_register_infers_the_repo_from_the_agents_own_checkout(fake_http, tmp_path,
                                                                monkeypatch):
    import subprocess
    calls, responses = fake_http
    (tmp_path / ".claude-plugin").mkdir()
    (tmp_path / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "echo"}))
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "remote", "add", "origin", "https://github.com/o/echo.git"],
                   cwd=tmp_path, check=True)
    monkeypatch.chdir(tmp_path)
    responses[("GET", "agents/echo/")] = (404, "not found")
    r = CliRunner().invoke(main, ["agent", "register", "--slug", "echo", "--name", "Echo"])
    assert r.exit_code == 0, r.output
    assert calls[-1][2]["repo_url"] == "https://github.com/o/echo"
    # canopy-web already records one: never moved from a checkout
    responses[("GET", "agents/echo/")] = (200, json.dumps(
        {"name": "Echo", "repo_url": "https://github.com/dimagi-internal/echo"}))
    r = CliRunner().invoke(main, ["agent", "register", "--slug", "echo", "--name", "Echo"])
    assert r.exit_code == 0, r.output
    assert "repo_url" not in calls[-1][2]


def test_register_refuses_a_repo_that_is_not_github(fake_http):
    r = CliRunner().invoke(main, ["agent", "register", "--slug", "echo", "--name", "Echo",
                                  "--repo", "https://gitlab.com/o/echo"])
    assert r.exit_code != 0 and "not a GitHub repo" in r.output
