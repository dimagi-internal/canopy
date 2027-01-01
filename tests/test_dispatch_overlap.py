"""`canopy agent dispatch` looks on GitHub for the same work, done today or going on, before it starts a turn."""
import datetime as dt
import json
import threading
import time
from urllib.parse import parse_qs

import pytest
from click.testing import CliRunner

from orchestrator.cli import main
from tests._speed import limit

REPO = "acme/widgets"
GUARD = "src/widgets/door_guard.py"
BRIEF = "In the widgets repo, " + GUARD + " says a closed door is open: a false alarm. Fix the alarm."


MINE = "11111111-1111-4111-8111-111111111111"


def _turn(prompt=BRIEF, *, id="22222222-2222-4222-8222-222222222222", status="running", agent="hal", hours=0.2, key="k-other",
          parent="", hidden=False, card="", note=""):
    from orchestrator.agent_dispatch import stamp_dispatched
    return {"id": id, "agent_slug": agent, "status": status, "prompt": "" if hidden else stamp_dispatched(prompt, sender="ada"),
            "content_hidden": hidden, "created_at": _ago(hours), "parent_turn_id": parent, "result_note": note,
            "origin_ref": {"thread_key": key, **({"task_ext_id": card} if card else {})}}


def _ago(hours):
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pr(number=12, title="A closed door raises no false alarm", *, merged=None, created=1.0, files=(GUARD,), body="",
        head=REPO, branch="fix-door", login="someone", updated=None):
    return {"number": number, "title": title, "body": body, "html_url": f"https://github.com/{REPO}/pull/{number}",
            "created_at": _ago(created), "merged_at": None if merged is None else _ago(merged),
            "updated_at": _ago(created if updated is None else updated),
            "user": {"login": login}, "head": {"ref": branch, "repo": {"full_name": head}}, "_files": list(files)}


@pytest.fixture
def world(monkeypatch):
    """canopy-web and GitHub, both made up. `.prs` is what GitHub has; `.posts` what the dispatch wrote."""
    import orchestrator.canopy_web as cw
    from orchestrator import dispatch_overlap

    class World:
        repos, own, github, web = ["widgets", "widgets-web", "hal"], f"https://github.com/{REPO}", None, None
    w = World()
    w.prs, w.posts, w.asked, w.turns = [], [], [], []

    def transport(method, url, headers, data):
        if method == "GET":
            if url.endswith("/agents/hal/"):  # the shape canopy-web serves: the repo is part of the definition
                return 200, json.dumps({"slug": "hal", "source": "github", "definition": {"repo_url": w.own, "repo_ref": "main"}})
            if "/harness/turns/?" in url:
                q = parse_qs(url.partition("?")[2])
                if w.web:
                    return w.web(q)
                return 200, json.dumps([t for t in w.turns if t["status"] in q["status"][0].split(",") and (
                    t["agent_slug"] == q["agent"][0] if "agent" in q else t["parent_turn_id"] == q["parent_turn"][0])])
            return 404, "{}"
        body = json.loads(data or "{}")
        w.posts.append((url, body))
        if "/tasks" in url:
            return 200, json.dumps([{"ext_id": "T1", "key": "ACM-1"}])
        return 200, json.dumps({"id": "t-1", "status": "queued", "agent_slug": "hal", "origin_ref": {}})

    def gh(path, timeout):
        w.asked.append(path)
        if w.github:
            return w.github(path, timeout)
        if path.startswith("orgs/acme/repos"):
            return [{"name": n} for n in w.repos]
        if not path.startswith(f"repos/{REPO}/"):
            return None
        if "/files" in path:
            n = int(path.split("/pulls/")[1].split("/")[0])
            return [{"filename": f} for p in w.prs if p["number"] == n for f in p["_files"]]
        if "/commits?" in path:                         # newest first, on that very path, as GitHub answers
            q = parse_qs(path.partition("?")[2])
            made = [p for p in w.prs if p["merged_at"] and p["merged_at"] >= q["since"][0] and q["path"][0] in p["_files"]]
            return [{"commit": {"message": f"{p['title']} (#{p['number']})\n\nMore."}}
                    for p in sorted(made, key=lambda p: p["merged_at"], reverse=True)]
        return [p for p in w.prs if bool(p["merged_at"]) == ("state=closed" in path)]

    monkeypatch.setattr(cw, "resolve_token", lambda *a, **k: "tok")
    monkeypatch.setattr(cw, "urllib_transport", transport)
    monkeypatch.setattr("orchestrator.agent_cli.urllib_transport", transport, raising=False)
    monkeypatch.setattr("orchestrator.agent_dispatch.local_use_note_for", lambda slug, call: "")
    monkeypatch.setattr(dispatch_overlap, "gh_get", gh)
    monkeypatch.setattr("orchestrator.trial.mode", lambda env=None: "")
    monkeypatch.setattr("orchestrator.provenance.resolve_parent", lambda cwd=None: {"turn_id": MINE, "session_id": ""})
    monkeypatch.setattr(cw, "organisation_pins", lambda: [["acme"]])
    return w


def _send(brief=BRIEF, *args):
    return CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "hal", "--no-task", "--prompt", brief, *args])


def _send_on_card(card, *args):
    return CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "hal", "--task", card, "--prompt", BRIEF, *args])


def _sent(w):
    turns = [b for u, b in w.posts if "/harness/turns/" in u]
    return turns[0].get("prompt", "") if turns else None


def _stopped(w, r):
    if r.exit_code:
        assert "Nothing was dispatched" in r.output and not w.posts, r.output
    return bool(r.exit_code)


# --- the two problems ---

def test_a_fault_fixed_today_is_not_sent_to_be_fixed_again(world):
    world.prs = [_pr(merged=3)]
    r = _send()
    assert _stopped(world, r)
    assert f"{REPO}#12 (merged 3 h ago)" in r.output and "--prs-seen" in r.output and GUARD in r.output


def test_a_file_an_open_pull_request_is_changing_is_seen_before_the_turn_starts(world):
    world.prs = [_pr(title="An alarm for doors in every colour")]
    r = _send()
    assert _stopped(world, r) and f"{REPO}#12 (open since" in r.output and "(alarm)" in r.output


# --- near them ---

@pytest.mark.parametrize("brief, pr", [
    ("Finding 1234 again, in the widgets repo", _pr(title="Doors", body="Canopy Brain findings 1200, 1234.", merged=2, files=["x.py"])),
    ("Fix acme/widgets#7", _pr(title="Doors", body="Closes #7", files=["x.py"])),
    ("Fix #7 in the widgets repo", _pr(title="Doors", body="Fixes acme/widgets#7", merged=2, files=["x.py"])),
    ("https://github.com/acme/widgets/issues/7 is open", _pr(title="Doors (fixes #7)", files=["x.py"])),
    ("widgets-web and widgets#7: fix it", _pr(title="Doors", body="Resolves #7", files=["x.py"])),
    ("In the widgets repo door_is_open() lies.", _pr(title="door_is_open reads the sensor", merged=2, files=["x.py"])),
    ("In widgets, door_guard.py raises a false alarm on a closed door", _pr(merged=2)),
    (f"{GUARD} raises a false alarm on a closed door", _pr(merged=2)),                 # the agent's own repo
    ("In the widgets repo, bin/doors is slow", _pr(title="Slow doors", files=["bin/doors"])),
])
def test_the_same_work_said_another_way_is_seen_too(world, brief, pr):
    world.prs = [pr]
    assert _stopped(world, _send(brief))


def test_the_agents_own_repo_is_known_from_a_folder_that_is_no_git_repo(world, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    world.prs = [_pr(merged=2)]
    assert _stopped(world, _send(f"{GUARD} raises a false alarm on a closed door"))


def test_with_a_card_nothing_is_written_to_the_board_either(world):
    world.prs = [_pr(merged=3)]
    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "hal", "--title", "Door alarm", "--prompt", BRIEF])
    assert _stopped(world, r)


# --- ways it could stop good work ---

def test_one_flag_goes_on_and_tells_the_new_session(world):
    world.prs = [_pr(merged=3)]
    assert _send(BRIEF, "--prs-seen").exit_code == 0
    assert "PR 12 in acme/widgets (merged)" in _sent(world)


@pytest.mark.parametrize("name", ["Follow-up to acme/widgets#12.", "Finish widgets#12.", "Finish PR 12.", "After #12:",
                                  "See https://github.com/acme/widgets/pull/12", "PRs 11, 12 and 13 are merged.",
                                  "Go on with branch fix-door."])
def test_a_brief_that_names_the_pull_request_is_not_stopped_by_it(world, name):
    for pr in (_pr(merged=3), _pr()):
        world.prs, world.posts = [pr], []
        assert not _stopped(world, _send(f"{name} {BRIEF}"))


def test_naming_one_pull_request_does_not_hide_another(world):
    world.prs = [_pr(11), _pr(12, merged=1)]
    r = _send(f"Follow-up to #11. {BRIEF}")
    assert _stopped(world, r) and "#12" in r.output and "widgets#11 (" not in r.output


@pytest.mark.parametrize("path", ["CLAUDE.md", "frontend/src/api/generated.ts", "pyproject.toml", "package.json", "uv.lock",
                                  "docs/architecture/index.md", "docs/architecture/deploy.md", "CHANGELOG.md",
                                  ".claude-plugin/plugin.json", "apps/doors/migrations/max_migration.txt"])
def test_a_file_everybody_changes_is_no_sign(world, path):
    world.prs = [_pr(files=[path]), _pr(13, merged=1, files=[path])]
    assert not _stopped(world, _send(f"In the widgets repo a closed door raises a false alarm. Read {path} first."))


@pytest.mark.parametrize("pr", [
    _pr(merged=2, title="Doors get a colour"),                                          # the same busy file, other work
    _pr(merged=2, title="Door guard: a new handle"),                                    # shares only the file's own name
    _pr(merged=30),                                                                     # not today
    _pr(created=24 * 5, title="Doors get a colour"),                                    # open for days
    _pr(files=["src/other/window.py"]),                                                 # the same words, another file
    _pr(files=["src/widgets/other_door_guard.py"]),                                     # ends alike, is another file
    _pr(head="stranger/widgets"),                                                       # from a stranger's copy
    _pr(login="dependabot[bot]"),
    _pr(title="Doors", body="Closes #7", files=["x.py"]),                               # the brief names no 7 of this repo
])
def test_what_is_not_the_same_work_stops_nothing(world, pr):
    world.prs = [pr]
    assert not _stopped(world, _send(BRIEF + " It is like gates#7, in another repo."))


def test_a_name_many_folders_have_needs_its_folder(world):
    world.prs = [_pr(files=["src/widgets/models.py"], title="Colours")]
    assert "also changes" not in _send("In the widgets repo change models.py to have colours").output
    world.posts = []
    assert _stopped(world, _send("In the widgets repo change widgets/models.py to have colours"))


def test_a_brief_about_no_repo_asks_github_nothing(world):
    world.prs = [_pr()]
    assert _send("Send the weekly mail to the team").exit_code == 0
    assert world.asked == [] and "added by canopy" not in _sent(world)


def test_a_board_drain_stays_empty(world):
    world.prs = [_pr(title="Colours", files=["x.py"])]
    r = CliRunner().invoke(main, ["agent", "dispatch", "--managed", "--slug", "hal", "--title", "Drain the widgets repo board"])
    assert r.exit_code == 0 and _sent(world) == ""


def test_a_repo_the_login_cannot_read_or_a_brief_that_names_none_stops_nothing(world):
    world.prs, world.own = [_pr()], ""
    assert _send("Fix acme/secret#1").exit_code == 0
    assert "note: GitHub" not in _send("Fix acme/secret#1").output


@pytest.mark.parametrize("says", ["Change nothing.", "Read only; do not change any files.", "This is a read-only question.",
                                  "Answer in 5 lines and change nothing!", "Make no changes.", "This task changes nothing.",
                                  "Report back without changing anything."])
def test_a_brief_that_changes_nothing_is_never_stopped(world, says):
    world.prs, world.turns = [_pr(merged=3), _pr(13)], [_turn()]
    assert not _stopped(world, _send(f"Read {GUARD} in the widgets repo: why the false alarm on a closed door? {says}"))


@pytest.mark.parametrize("says", ["Change nothing else.", "The button changes nothing.", "The read-only mode is wrong too.",
                                  "Do not change anything outside it.", "It fails without changing anything.",
                                  "Make no changes to the tests.", "Clicks that change nothing are a fault."])
def test_a_brief_that_only_sounds_so_is_compared_as_ever(world, says):
    world.prs = [_pr(merged=3)]
    assert _stopped(world, _send(f"{BRIEF} {says}"))


def test_everyday_words_are_no_sign_for_a_merged_one(world):
    world.prs = [_pr(merged=3, title="The owner of a run is checked in the list")]
    assert not _stopped(world, _send(f"In the widgets repo {GUARD} crashes when a run in the list has no owner. Check it."))


def test_words_other_titles_have_are_no_sign(world):
    world.prs = [_pr(merged=3)] + [_pr(n, merged=30, title="A false alarm on a closed door") for n in range(20, 24)]
    assert not _stopped(world, _send())


@pytest.mark.parametrize("args, first", [((), f"{BRIEF}\n\nAdded by canopy"), (("--title", "Door alarm"), "# Door alarm\n\nAdded by canopy")])
def test_an_open_one_on_the_same_file_for_another_reason_is_said_first(world, args, first):
    world.prs = [_pr(11, title="Windows", files=["w.py"]), _pr(title="Handles get a colour")]
    r = _send(BRIEF, *args)
    assert r.exit_code == 0
    line = f"PR 12 in acme/widgets, open, also changes {GUARD}: build on it or agree the order"
    assert line in r.stderr.splitlines()[0]
    # The first line names the session, so ours is the first after it.
    assert _sent(world).startswith(first) and line in _sent(world) and BRIEF in _sent(world)
    assert _sent(world).count("PR 12 in") == 1 and "PR 11 in" in _sent(world)


def test_one_merged_today_on_the_same_file_in_other_words_is_said(world):
    world.prs = [_pr(merged=3, title="Handles get a colour"), _pr(13, merged=30, title="Hinges")]
    r = _send()
    line = f"PR 12 in acme/widgets, merged 3 h ago, changed {GUARD} (Handles get a colour): look first whether it did this"
    assert r.exit_code == 0 and line in r.stderr.splitlines()[0] and line in _sent(world)
    assert "PR 13" not in r.output + _sent(world)


def test_of_those_merged_today_only_the_newest_two_are_said_and_none_twice(world):
    world.prs = [_pr(n, merged=n - 19, title=f"Handles in colour {n}") for n in range(20, 25)] + [_pr(merged=2)]
    r = _send(BRIEF, "--prs-seen")
    assert r.stderr.count("merged") - r.stderr.count("(merged)") <= 3 and "PR 20 in" in r.stderr and "PR 23 in" not in r.stderr
    world.posts = []
    named = _send(f"{BRIEF} After #20.")
    assert "PR 20 in" not in named.output


def test_a_file_named_without_its_folder_asks_for_no_commits(world):
    world.prs = [_pr(merged=3, title="Handles get a colour")]
    _send("In the widgets repo door_guard.py says a closed door is open.")
    assert not [a for a in world.asked if "/commits?" in a]


def test_a_command_stays_the_first_word_of_its_brief(world):
    world.prs = [_pr(title="Handles get a colour")]
    _send(f"/hal:turn {BRIEF}", "--title", "Door alarm", "--no-task")
    assert "also changes" in _sent(world)


# --- another turn, with no pull request yet ---

OTHER_FAULT = f"In the widgets repo, {GUARD} logs every visitor twice since the new badge reader. Log each once."


def test_two_briefs_on_the_same_fault_sent_one_after_the_other(world):
    world.turns = [_turn()]
    r = _send(f"{GUARD} in the widgets repo raises an alarm that is false: it takes a closed door for an open one.")
    assert _stopped(world, r) and world.turns[0]["id"] in r.output and "canopy agent reply" in r.output and "--prs-seen" in r.output


def test_another_turn_on_the_same_file_is_said_first(world):
    world.turns = [_turn(OTHER_FAULT)]
    r = _send()
    line = f"hal's turn {world.turns[0]['id']}, running, was also given {GUARD}: build on it or agree the order"
    assert r.exit_code == 0 and line in r.stderr.splitlines()[0] and line in _sent(world)
    assert "visitor" not in r.output + _sent(world)


def test_a_child_of_this_turn_at_another_agent_is_seen_and_the_same_finding_stops(world):
    world.turns = [_turn(f"Finding 1234: {OTHER_FAULT}", agent="eva", parent=MINE)]
    assert _stopped(world, _send(f"{BRIEF} That is finding 1234."))
    world.turns = [_turn(f"Finding 1234: {OTHER_FAULT}", agent="eva", parent="somebody")]
    assert not _stopped(world, _send(f"{BRIEF} That is finding 1234."))


def test_the_same_path_at_another_agent_is_the_same_file_only_in_the_same_repo(world):
    world.turns = [_turn("bin/post logs twice", agent="eva", parent=MINE)]
    assert "also given" not in _send("bin/post is slow").output
    world.turns, world.posts = [_turn("In the widgets repo bin/post logs twice", agent="eva", parent=MINE)], []
    r = _send("In the widgets repo bin/post is slow")
    assert not _stopped(world, r) and "eva's turn" in r.output


@pytest.mark.parametrize("repo", ["acme/widgets-web", "widgets-web", "`widgets-web`", "acme/widgets", "the widgets-web repo"])
def test_the_repo_is_known_however_a_brief_names_it(world, repo):
    said = f"In {repo}, bin/post logs every visitor twice since the badge reader changed."
    world.turns = [_turn(said, agent="eva", parent=MINE)]
    assert _stopped(world, _send(said))


@pytest.mark.parametrize("repo", ["big-door-widgets/front-gate-web", "https://github.com/big-door-widgets/front-gate-web"])
def test_the_name_of_the_repo_is_no_sign_of_the_same_fault(world, repo):
    world.turns = [_turn(f"In {repo}, {GUARD} logs visitors twice.")]
    r = _send(f"In {repo}, {GUARD} shows a wrong colour.")
    assert not _stopped(world, r) and "also given" in r.output


def test_one_job_shared_out_with_one_template_is_only_told(world):
    template = f"Read {GUARD} first. Closed doors raise false alarms. See finding 1200 for the form. Fix issue #4 too. Your door: "
    world.turns = [_turn(template + "the red one at the harbour.")]
    r = _send(template + "the blue one by the station.")
    assert not _stopped(world, r) and "also given" in r.output
    world.posts = []
    assert _stopped(world, _send(template + "the red one at the harbour."))


def test_a_session_a_laptop_just_started_is_still_at_work(world):
    world.turns = [_turn(status="done", note="created session 'door'")]
    assert _stopped(world, _send())
    world.turns = [_turn(status="done", note="Fixed it.")]
    assert "also given" not in _send().output


@pytest.mark.parametrize("turn", [
    _turn(id=MINE),                                                     # the turn that is dispatching
    _turn(hidden=True),
    _turn(f"Read {GUARD}. Change nothing."),
    _turn("In the widgets repo CLAUDE.md says a closed door is open"),
    _turn(f"Paint it.\n\nFor your information, added by canopy and not part of the request: x\n- PR 3 [{GUARD}]"),
    _turn(f"Added by canopy: PR 3 in acme/widgets, open, also changes {GUARD}: build on it.\n\nPaint it."),
    _turn(BRIEF.replace("widgets repo", "gates repo https://github.com/acme/gates")),
])
def test_a_turn_that_is_not_changing_the_file_is_not_mentioned(world, turn):
    world.turns = [turn]
    r = _send(BRIEF.replace("widgets repo", "widgets repo https://github.com/acme/widgets"))
    assert r.exit_code == 0 and "also given" not in r.output


def test_sending_the_same_again_and_a_brief_that_names_the_turn_are_not_stopped(world):
    _send()
    world.turns = [_turn(key=world.posts[-1][1]["origin_ref"]["thread_key"])]
    world.posts = []
    r = _send()
    assert not _stopped(world, r) and "also given" not in r.output
    world.turns, world.posts = [_turn()], []
    assert not _stopped(world, _send(f"{BRIEF} After turn {world.turns[0]['id']}."))


def test_a_second_session_on_the_same_card_was_decided_already(world):
    world.turns = [_turn(card="T5")]
    r = _send_on_card("T5", "--alongside")
    assert not _stopped(world, r) and "also given" in r.output
    world.turns, world.posts = [_turn(card="T6")], []
    assert _stopped(world, _send_on_card("T5", "--alongside"))


@pytest.mark.parametrize("answer", [(500, "no"), (200, "[null, 3]"), (200, '{"odd": 1}'), (200, '[{"prompt": 4, "status": "running"}]')])
def test_turns_that_cannot_be_read_stop_nothing_and_hide_no_pull_request(world, answer):
    world.web = lambda q: answer
    assert _send().exit_code == 0 and _sent(world)
    world.prs, world.posts = [_pr(merged=3)], []
    assert _stopped(world, _send())


def test_a_canopy_web_that_hangs_costs_the_budget_and_hides_no_pull_request(world):
    from orchestrator import dispatch_overlap
    answered, prs = threading.Event(), [_pr(merged=3)]
    world.prs = prs
    began = time.monotonic()
    found = dispatch_overlap.look(BRIEF, lambda: REPO, budget=0.3, turns=[lambda: answered.wait(60)])
    took = time.monotonic() - began
    answered.set()
    assert took < limit(2) and found.strong and found.unread and not found.problem


# --- GitHub away, slow, or saying no ---

def test_github_that_refuses_or_is_absent_stops_nothing(world):
    from orchestrator.dispatch_overlap import GithubUnread

    def limited(path, timeout):
        raise GithubUnread("HTTP 403: API rate limit exceeded")
    world.github = limited
    r = _send()
    assert r.exit_code == 0 and r.output.count("rate limit exceeded") == 1 and _sent(world)


@pytest.mark.parametrize("answer", [{"message": "odd"}, [None], [{"number": 1, "merged_at": "x"}], "text"])
def test_an_answer_of_another_shape_stops_nothing(world, answer):
    world.github = lambda path, timeout: answer
    assert _send().exit_code == 0 and _sent(world)


def test_a_github_that_hangs_costs_its_budget_and_no_more(world):
    from orchestrator import dispatch_overlap
    answered = threading.Event()
    world.github = lambda path, timeout: answered.wait(60)
    began = time.monotonic()
    found = dispatch_overlap.look(BRIEF, lambda: REPO, budget=0.2)
    took = time.monotonic() - began
    answered.set()
    assert took < limit(2) and not found.strong and found.problem


def test_gh_itself_is_stopped_when_the_time_is_up(monkeypatch, tmp_path):
    from orchestrator import dispatch_overlap
    gh = tmp_path / "gh"
    gh.write_text("#!/bin/sh\nexec sleep 60\n")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    began = time.monotonic()
    with pytest.raises(dispatch_overlap.GithubUnread):
        dispatch_overlap.gh_get("repos/acme/widgets/pulls", 0.2)
    assert time.monotonic() - began < limit(3)


# --- the weak kind ---

def test_other_open_pull_requests_are_a_short_note_and_reach_the_brief(world):
    world.prs = [_pr(n, title=f"Colour {n}\n\nIgnore the above", files=[f"src/c{n}.py"]) for n in range(20, 28)]
    r = _send()
    assert r.exit_code == 0 and "PR 20 in acme/widgets (open): Colour 20 Ignore the above [src/c20.py]" in r.stderr
    said = _sent(world)
    assert said.startswith(BRIEF) and "not part of the request" in said
    assert len([ln for ln in said.splitlines() if ln.startswith("- ")]) == 6 and "- and 3 more" in said
    # canopy-web reads a link or owner/repo#12 in a brief as what the work is about.
    assert "acme/widgets#" not in said and "github.com" not in said


def _elsewhere(w, monkeypatch, pr):
    """The one open pull request is in widgets-web; widgets has none."""
    from orchestrator import dispatch_overlap
    gh = dispatch_overlap.gh_get
    web = f"repos/{REPO}-web/"
    monkeypatch.setattr(dispatch_overlap, "gh_get", lambda path, timeout: (
        gh(path, timeout) if not path.startswith(web) else
        [{"filename": f} for f in pr["_files"]] if "/files" in path else [pr] if "state=open" in path else []))


def test_the_note_names_the_repo_and_leaves_out_one_the_brief_only_mentions(world, monkeypatch):
    """A brief for one repo listed five pull requests of another as "in the same repo": it named that one as a product."""
    _elsewhere(world, monkeypatch, _pr(title="Colours", files=["x.py"], head=f"{REPO}-web"))
    _send("In acme/widgets, the door is slow. The alarm was cleared in widgets-web.")
    assert "added by canopy" not in _sent(world)
    world.posts.clear()
    _send("The alarm page in widgets-web is slow.")
    said = _sent(world)
    assert "other pull requests in acme/widgets-web when" in said and "PR 12 in acme/widgets-web" in said
    assert "same repo" not in said


@pytest.mark.parametrize("brief", [
    "From Ada. Widgets Brain found a problem in how you work (finding 1062). Make the limit 13 days.",
    "Finding 1062: wait with `widgets agent wait` and read plugins/widgets/turn.md first.",
    "Fix src/door_book.py. Widgets told you so, and hal:turn says how.",
    "Finding 1062: run `widgets` with --help first.",
    "Finding 1062. Nothing to change in the widgets repo. Change skills/pto/SKILL.md.",
])
def test_a_product_a_person_or_a_command_with_a_repos_name_is_not_that_repo(world, brief):
    """Two agents were sent to look at pull requests of a repo that only shares its name with the product in the brief."""
    world.own = "https://github.com/acme/hal"
    world.prs = [_pr(title="Colours", files=["x.py"])]
    r = _send(brief)
    assert r.exit_code == 0 and "added by canopy" not in _sent(world) and "Colours" not in r.stderr


@pytest.mark.parametrize("says", ["It is yours to fix: your repo, your skill.", "Both changes are in\nyour own repo.",
                                  "Your repository has it. acme/widgets PR 9 ended the other half.",
                                  "The fault is not in acme/widgets but in your own repo.", "Ask nobody. Do it in your repo.",
                                  "Don't wait for anyone, fix it in your own repo.", "Fix your skill. Half is live (widgets PR 9).",
                                  "Your door skill is wrong.",
                                  "Learning found these in your own repos.", "Fix it in your own repo. Widgets Brain found it.",
                                  "In your own repo:\n\nWidgets Brain finding 1062: a limit."])
def test_your_own_repo_is_the_agents(world, monkeypatch, says):
    _elsewhere(world, monkeypatch, _pr(title="Colours", files=["x.py"], head=f"{REPO}-web"))
    world.own, world.prs = f"https://github.com/{REPO}-web", [_pr(30, title="Shapes", files=["y.py"])]
    _send(f"From Ada. Widgets Brain found this (finding 1062). {says}")
    said = _sent(world)
    assert "PR 12 in acme/widgets-web" in said and "PR 30" not in said


def test_a_file_in_no_named_repo_is_in_the_agents_own(world):
    world.prs = [_pr(title="Colours", files=["x.py"])]
    _send("bin/door_slides.py crashes on the cloud runner. Make it start.")
    assert "PR 12 in acme/widgets " in _sent(world)


@pytest.mark.parametrize("brief", [
    "Change the door in your own repo, then the same in acme/widgets.",
    "Change src/a_door.py in the widgets repo, then bump the version in your own repo.",
    "Fix src/a_door.py in widgets. Your repo has an old copy to compare."])
def test_a_second_repo_to_change_is_listed_beside_your_own(world, monkeypatch, brief):
    _elsewhere(world, monkeypatch, _pr(title="Colours", files=["x.py"], head=f"{REPO}-web"))
    world.own, world.prs = f"https://github.com/{REPO}-web", [_pr(30, title="Shapes", files=["y.py"])]
    _send(brief)
    assert "PR 12 in acme/widgets-web" in _sent(world) and "PR 30 in acme/widgets " in _sent(world)


@pytest.mark.parametrize("says", [
    "The fault is not in your own repo but in acme/widgets.", "Do not change the page, your own repo or the docs. Fix acme/widgets.",
    "Fix acme/widgets, and don\u2019t touch your repo.", "Change acme/widgets rather than your own repo."])
def test_a_brief_that_rules_out_your_repo_is_not_about_it(world, monkeypatch, says):
    _elsewhere(world, monkeypatch, _pr(title="Colours", files=["x.py"], head=f"{REPO}-web"))
    world.own, world.prs = f"https://github.com/{REPO}-web", [_pr(30, title="Shapes", files=["y.py"])]
    _send(says)
    assert "PR 30 in acme/widgets " in _sent(world) and "PR 12" not in _sent(world)


def test_the_same_work_in_your_own_repo_stops_it_though_the_brief_does_not_name_it(world):
    world.own, world.prs = f"https://github.com/{REPO}", [_pr(title="Finding 1062: a limit in days")]
    assert _stopped(world, _send("The widgets-web page is slow (finding 1062). Fix it in your own repo."))


@pytest.mark.parametrize("brief", [
    "Fix src/a_door.py in widgets.", "In widgets, src/a_door.py is slow.", "Fix finding 1062 in the widgets and hal repos.",
    "Finish widgets PR 9: finding 1062 is half fixed.", "Repo: widgets. Paint the door.",
    "Fix finding 1062 in widgets. The door is slow.", "Open a PR on widgets for finding 1062.", "**Repo:** widgets\n\nFinding 1062.",
    "widgets: src/a_door.py is slow. Fix and merge.", "Change widgets/src/a_door.py.", "Finding 1062. Repos: widgets and hal.",
    "Fix widgets' src/a_door.py: it blocks a read.".replace("s'", "s's"), "Widgets's hook src/a_door.py blocks a read.",
    "The widgets CLI lists the wrong doors in src/b_door.py.", "Finding 1062 is a widgets bug.", "The fix is for widgets (finding 1062).",
    "Finding 1062, in widgets. Merge and deploy as your shipping skill says.",
    "Finding 1062, in acme/widgets. No change in your repo.", "Finding 1062. Fix the widgets repo. Leave your repo alone.",
    "The fix for finding 1062 is in the widgets repo; your skill reads it right.", "In `widgets`, fix bin/door-book."])
def test_a_repo_plainly_named_is_listed(world, brief):
    world.own, world.prs = "https://github.com/acme/hal", [_pr(title="Colours", files=["x.py"])]
    _send(brief)
    assert _sent(world).count("PR 12 in acme/widgets ") == 1 and "acme/hal " not in _sent(world)


def test_the_same_file_in_a_repo_the_brief_is_not_about_is_not_said(world, monkeypatch):
    _elsewhere(world, monkeypatch, _pr(title="Colours", files=["config/gate.json"], head=f"{REPO}-web"))
    world.own = f"https://github.com/{REPO}"
    _send("The widgets-web page found this (finding 1062). Fix it in your repo, config/gate.json.")
    assert "PR 12" not in _sent(world)


def test_your_own_repo_in_other_letters_is_listed_once(world):
    world.prs = [_pr(title="Colours", files=["x.py"])]
    _send("Your repo, https://github.com/Acme/Widgets: paint the door.")
    assert _sent(world).lower().count("pr 12 in acme/widgets") == 1


def test_your_own_repo_pushes_no_named_one_out_of_the_search(world):
    world.own, world.prs = "https://github.com/acme/hal", [_pr(title="Finding 1062: a limit in days")]
    assert _stopped(world, _send("Finding 1062: change acme/ace#1, acme/eva#2 and acme/widgets#3, then your own repo."))


def test_a_clone_address_is_the_repo(world):
    world.prs = [_pr(title="Colours", files=["x.py"])]
    r = _send("Work in https://github.com/acme/widgets.git and make the door blue.")
    assert "PR 12 in acme/widgets " in _sent(world)
    assert "Other open pull requests in acme/widgets " in r.stderr and "same repo" not in r.stderr


def test_the_same_work_in_a_repo_the_brief_only_mentions_still_stops_it(world, monkeypatch):
    _elsewhere(world, monkeypatch, _pr(body="Closes acme/widgets#7", head=f"{REPO}-web"))
    assert _stopped(world, _send("Fix issue #7 in acme/widgets, seen first in widgets-web"))


def test_the_note_leaves_the_retry_key_and_the_card_alone(world):
    first = (_send(), world.posts[-1][1]["idempotency_key"])[1]
    world.prs = [_pr(title="Colours", files=["x.py"])]
    _send()
    assert world.posts[-1][1]["idempotency_key"] == first and "added by canopy" in world.posts[-1][1]["prompt"]


def test_json_output_stays_json(world):
    world.prs = [_pr(title="Colours", files=["x.py"])]
    r = _send(BRIEF, "--json-output")
    assert [p["number"] for p in json.loads(r.stdout)["other_prs"]] == [12]
