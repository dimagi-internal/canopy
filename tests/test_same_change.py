"""After a commit, a push or `gh pr create`, the agent hears of a pull request that looks like the same change
(src/orchestrator/same_change.py, asked by plugins/canopy/hooks/same_work.py)."""
import datetime as dt
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from orchestrator import dispatch_overlap, same_change
from tests._speed import limit

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "plugins" / "canopy" / "hooks" / "credential_guard.py"
REPO = "acme/widgets"
DOOR = "src/door_guard.py"
BEFORE = "def closed(door):\n    return door.angle_now == 0 or door.latch\n"
AFTER = "def closed(door):\n    return bool(door.latch)\n"
THEIRS = ("diff --git\n--- a/x\n+++ b/x\n@@ -1,2 +1,3 @@\n def closed(door):\n-    return door.angle_now == 0 or door.latch\n"
          "+    return door.latch is True\n")


def _ago(hours):
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _git(cwd, *args, hours=0.0):
    env = {**os.environ, "GIT_COMMITTER_DATE": _ago(hours), "GIT_AUTHOR_DATE": _ago(hours)}
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=cwd, check=True,
                          capture_output=True, text=True, env=env).stdout.strip()


def _pr(number=12, title="A latched door tipped open counts as shut", *, merged=None, created=0.2, files=None, body="", head=REPO,
        branch="other-branch", login="someone", sha="", merge_sha="m12"):
    return {"number": number, "title": title, "body": body, "html_url": f"https://github.com/{REPO}/pull/{number}",
            "created_at": _ago(created), "updated_at": _ago(created), "merged_at": None if merged is None else _ago(merged),
            "merge_commit_sha": merge_sha, "user": {"login": login},
            "head": {"ref": branch, "sha": sha, "repo": {"full_name": head}}, "_files": files or {DOOR: THEIRS}}


class World:
    """A clone on branch `fix-door`, one commit from main, and a GitHub that is made up."""

    def __init__(self, tmp):
        self.tmp, self.prs, self.asked, self.landed = tmp, [], [], None
        origin, self.clone = tmp / "origin.git", tmp / "clone"
        _git(tmp, "init", "-q", "--bare", "-b", "main", str(origin))
        _git(tmp, "init", "-q", "-b", "main", str(self.clone))
        self.write(DOOR, BEFORE)
        self.commit("start", hours=3)
        _git(self.clone, "remote", "add", "origin", str(origin))
        _git(self.clone, "push", "-q", "-u", "origin", "main")
        _git(self.clone, "remote", "set-url", "origin", f"https://github.com/{REPO}.git")
        _git(self.clone, "switch", "-q", "-c", "fix-door")
        self.write(DOOR, AFTER)
        self.commit("The alarm crashes on a door with no angle\n\nCo-Authored-By: Latched Tipped <x@example.com>")

    def write(self, path, text):
        (self.clone / path).parent.mkdir(parents=True, exist_ok=True)
        (self.clone / path).write_text(text)

    def commit(self, message, hours=0.0):
        _git(self.clone, "add", "-A")
        _git(self.clone, "commit", "-q", "-m", message, hours=hours)

    def answer(self, path):
        said = path.removeprefix(f"repos/{REPO}/")
        if said.startswith("commits?"):
            return [{"sha": s} for s in (self.landed if self.landed is not None else [p["merge_commit_sha"] for p in self.prs if p["merged_at"]])]
        if said.startswith("pulls?state=open"):
            return [p for p in self.prs if not p["merged_at"]]
        if said.startswith("pulls?state=closed"):
            return [p for p in self.prs if p["merged_at"]]
        if said.startswith("compare/"):
            return {"merge_base_commit": {"sha": "b", "commit": {"committer": {"date": _ago(3)}}},
                    "commits": [{"sha": "c", "commit": {"message": "The alarm crashes"}}],
                    "files": [{"filename": DOOR, "patch": THEIRS}]}
        number = int(said.split("/")[1])
        if "/files" not in said:
            return {"number": number, "base": {"ref": "main"}, "head": {"ref": "fix-door", "sha": "c"}}
        return [{"filename": f, "patch": patch} for p in self.prs if p["number"] == number for f, patch in p["_files"].items()]

    def get(self, path, timeout):
        self.asked.append(path)
        return self.answer(path)

    def look(self, skip=(), **kw):
        return same_change.look(str(self.clone), skip, get=self.get, **kw)


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


# ── what is named ──

def test_an_open_one_that_takes_out_the_same_line(world):
    world.prs = [_pr()]
    said = world.look()
    assert said["named"] == [f"{REPO}#12"]
    assert f"https://github.com/{REPO}/pull/12 (open since 12 min ago)" in said["note"]
    assert f"both of you change the same lines of {DOOR}" in said["note"]


def test_one_merged_since_the_branch_left_main(world):
    world.prs = [_pr(merged=0.1)]
    assert "(merged 6 min ago)" in world.look()["note"]


@pytest.mark.parametrize("title, body", [
    ("No crash of the alarm without an angle", ""),                      # two unusual words
    ("Doors", "Closes #77"),
])
def test_one_that_says_the_same_about_the_same_file(world, title, body):
    _git(world.clone, "commit", "--amend", "-q", "-m", "The alarm crashes on a door with no angle\n\nFixes #77")
    world.prs = [_pr(title=title, body=body, files={DOOR: "+x"})]
    assert world.look()["named"] == [f"{REPO}#12"]


def test_what_the_pull_request_says_counts_too(world):
    _git(world.clone, "commit", "--amend", "-q", "-m", "wip")
    world.prs = [_pr(title="Hinge sensor drift", files={DOOR: "+x"})]
    assert not world.look()["named"]
    world.prs += [_pr(13, "Hinges: the sensor drifts", branch="fix-door")]
    assert world.look()["named"] == [f"{REPO}#12"]


# ── what is not ──

NOT_NAMED = {
    "another change to the same file": _pr(title="Windows have a colour", files={DOOR: "@@\n+    return 1\n"}),
    "one word alike": _pr(title="Alarm colours", files={DOOR: "@@\n+    return 1\n"}),
    "the words of a trailer": _pr(title="Latched and tipped", files={DOOR: "@@\n+    return 1\n"}),
    "a line that stands everywhere": _pr(title="Windows", files={DOOR: "@@\n-    return\n-    }\n"}),
    "its own branch": _pr(branch="fix-door"),
    "from a copy of the repo": _pr(head="stranger/widgets"),
    "a bot": _pr(login="dependabot[bot]"),
    "merged before the branch left main": _pr(merged=2, merge_sha="old"),
}


@pytest.mark.parametrize("name", NOT_NAMED)
def test_not_named(world, name):
    world.prs, world.landed = [NOT_NAMED[name]], ["m12"]
    assert world.look() == {"note": "", "named": []}


@pytest.mark.parametrize("path", ["VERSION", "uv.lock", "package-lock.json", "CHANGELOG.md", "src/api/generated.ts", "docs/guide.md",
                                  "src/__snapshots__/a.snap", "tests/fixtures/a.json", "plugins/x/.claude-plugin/plugin.json"])
def test_a_file_nearly_every_pull_request_changes_says_nothing(world, path):
    _git(world.clone, "switch", "-q", "main")
    world.write(path, "a line that both of them take out\n")
    world.commit("more")
    _git(world.clone, "update-ref", "refs/remotes/origin/main", "main")
    _git(world.clone, "switch", "-q", "-c", "other")
    world.write(path, "x\n")
    world.commit("The alarm crashes on a door with no angle")
    world.prs = [_pr(title="The alarm crashes on an angle", files={path: "@@\n-a line that both of them take out\n"})]
    assert world.look() == {"note": "", "named": []}
    assert world.asked == [], "nothing to compare, so GitHub is not asked"


def test_one_the_change_itself_names_or_is_built_on(world):
    world.prs = [_pr(sha=_git(world.clone, "rev-parse", "HEAD"))]
    world.write("src/more.py", "x = 1\n")
    world.commit("more")
    assert not world.look()["named"]
    world.prs = [_pr()]
    assert world.look()["named"]
    _git(world.clone, "commit", "-q", "--allow-empty", "-m", "Comes after #12")
    assert not world.look()["named"]


def test_the_commit_it_started_from_is_not_merged_since(world):
    world.prs = [_pr(merged=0.1, merge_sha=_git(world.clone, "rev-parse", "origin/main"))]
    assert not world.look()["named"]


def test_one_already_said(world):
    world.prs = [_pr(), _pr(13)]
    assert world.look([f"{REPO}#12"])["named"] == [f"{REPO}#13"]


# ── nothing to read, or too slow ──

@pytest.mark.parametrize("breaks", ["pulls?state=open", "pulls?state=closed", "commits?", "pulls/12/files", ""])
def test_a_read_that_fails_is_silence_about_what_it_would_have_said(world, breaks):
    def get(path, timeout):
        if breaks in path:
            raise dispatch_overlap.GithubUnread("rate limit")
        return world.answer(path)
    world.prs = [_pr()]
    said = same_change.look(str(world.clone), get=get)
    assert bool(said["named"]) is (breaks in ("pulls?state=closed", "commits?"))


@pytest.mark.parametrize("odd", [None, {"message": "no"}, [None], [{}], "text"])
def test_an_odd_answer_is_silence(world, odd):
    assert same_change.look(str(world.clone), get=lambda *_: odd) == {"note": "", "named": []}


def test_a_github_that_hangs_holds_nothing_up(world):
    began = time.monotonic()
    assert same_change.look(str(world.clone), get=lambda *_: time.sleep(3), budget=0.5) == {"note": "", "named": []}
    assert time.monotonic() - began < limit(2)


def test_no_clone_no_github_no_main(world, tmp_path):
    assert same_change.look(str(tmp_path), get=world.get)["note"] == ""
    _git(world.clone, "remote", "set-url", "origin", "https://example.com/acme/widgets.git")
    assert world.look()["note"] == ""
    _git(world.clone, "remote", "set-url", "origin", f"git@github.com:{REPO}.git")
    _git(world.clone, "update-ref", "-d", "refs/remotes/origin/main")
    assert world.look()["note"] == "" and world.asked == []


# ── after a call ──

#: How `uv tool install` starts the program, by the length of the path.
STARTS = ["#!PYTHON\n# -*- coding: utf-8 -*-\n", "#!/bin/sh\n'''exec' 'PYTHON' \"$0\" \"$@\"\n' '''\n"]


@pytest.fixture(params=STARTS[:1])
def after(world, tmp_path, request):
    """Runs the hook as Claude Code does after a Bash call, with a `gh` and a `canopy` of its own."""
    programs, start = tmp_path / "programs", request.param
    programs.mkdir()
    (programs / "canopy").write_text(start.replace("PYTHON", sys.executable))
    (tmp_path / "gh.py").write_text(f"import json, sys\nopen({str(tmp_path / 'asked')!r}, 'a').write(sys.argv[2] + '\\n')\n"
                                 f"said = json.load(open({str(tmp_path / 'github.json')!r}))\n"
                                 "sys.exit(1) if said is None else print(json.dumps(said.get(sys.argv[2].split('/', 3)[3].split('&')[0], [])))\n")
    (programs / "gh").write_text(f'#!/bin/sh\nexec "{sys.executable}" "{tmp_path}/gh.py" "$@"\n')
    for p in programs.iterdir():
        p.chmod(0o755)
    (tmp_path / "state").mkdir()

    def run(command, output="", *, session="s1", cwd=None, github=True, event="PostToolUse", transcript=""):
        said = {"pulls?state=open": world.answer(f"repos/{REPO}/pulls?state=open"), "pulls?state=closed": world.answer(f"repos/{REPO}/pulls?state=closed"),
                "commits?sha=main": world.answer(f"repos/{REPO}/commits?"),
                "pulls/13": world.answer(f"repos/{REPO}/pulls/13"), "compare/main...c": world.answer(f"repos/{REPO}/compare/main...c"),
                **{f"pulls/{p['number']}/files?per_page=100": world.answer(f"repos/{REPO}/pulls/{p['number']}/files") for p in world.prs}}
        (tmp_path / "github.json").write_text(json.dumps(said if github else None))
        (tmp_path / "asked").write_text("")
        data = {"hook_event_name": event, "tool_name": "Bash", "session_id": session, "cwd": str(cwd or world.clone),
                "transcript_path": transcript, "tool_input": {"command": command},
                **({"tool_response": {"stdout": output, "stderr": ""}} if event == "PostToolUse" else {"error": output})}
        r = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(data), capture_output=True, text=True, timeout=60,
                           env={**os.environ, "CANOPY_TRIAL": "0", "PATH": f"{programs}:{os.environ['PATH']}", "TMPDIR": str(tmp_path / "state")})
        assert r.returncode == 0 and not r.stderr, r.stderr
        world.asked = (tmp_path / "asked").read_text().splitlines()
        return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"] if r.stdout else ""
    return run


CREATED = f"https://github.com/{REPO}/pull/13\n"


@pytest.mark.parametrize("command", [
    "git commit -qam x", "git push -u origin HEAD 2>&1 | tail -3", "gh pr create --title t --body b", "gh pr new --fill",
    "if true; then timeout 60 gh pr create --fill; fi", "N=$(gh pr create --fill)", "cat > b.md <<'E'\ntext\nE\ngh pr create --body-file b.md"])
def test_the_agent_hears_it_after_a_commit_a_push_or_a_create(world, after, command):
    world.prs = [_pr()]
    assert f"https://github.com/{REPO}/pull/12" in after(command)


@pytest.mark.parametrize("command", ["cd {c} && git commit -qm x", "git -C {c} push", "(cd {c}; gh pr create --fill) | tail -1",
                                     "D={c}; cd $D; git commit -qm 'a b'"])
def test_the_clone_is_the_one_the_command_works_in(world, after, command, tmp_path):
    world.prs = [_pr()]
    assert "/pull/12" in after(command.format(c=world.clone), cwd=tmp_path)


@pytest.mark.parametrize("after", STARTS, indirect=True)
def test_canopys_own_python_is_found(world, after):
    world.prs = [_pr()]
    assert "/pull/12" in after("git commit -qm x")


@pytest.mark.parametrize("after", ["", "#!/bin/sh\necho hi\n", "#!/no/such/python\n"], indirect=True)
def test_without_it_nothing_is_said(world, after):
    world.prs = [_pr()]
    assert after("git commit -qm x") == ""


@pytest.mark.parametrize("command", ["git status", "git log --grep push", "echo 'git commit'", "gh pr list", "gh pr view 3", "git commit --dry-run",
                                     "git push --dry-run", "gh pr create --help", "cd $UNKNOWN && git commit -qm x"])
def test_no_other_call_asks_github(world, after, command):
    world.prs = [_pr()]
    assert after(command) == "" and world.asked == []


def test_one_opened_from_a_clone_nobody_knows_the_place_of(world, after, tmp_path):
    world.prs = [_pr(), _pr(13, branch="fix-door")]
    said = after('cd "$(mktemp -d)/x"; gh pr create --fill', CREATED, cwd=tmp_path)
    assert "/pull/12" in said and "/pull/13" not in said
    assert after('cd "$(mktemp -d)/x"; gh pr create --fill', "no link\n", cwd=tmp_path) == ""


def test_each_is_said_once_in_a_session(world, after):
    world.prs = [_pr()]
    assert after("git commit -qm x")
    assert after("gh pr create --fill", CREATED) == ""
    world.prs += [_pr(14)]
    said = after("gh pr create --fill", CREATED)
    assert "/pull/14" in said and "/pull/12" not in said
    assert after("git commit -qm x", session="s2")


def test_commit_after_commit_asks_once_a_create_always(world, after):
    assert after("git commit -qm x") == "" and world.asked
    assert after("git commit -qm y") == "" and not world.asked
    assert after("git push") == "" and not world.asked
    world.prs = [_pr()]
    assert after("gh pr create --fill", CREATED)
    _git(world.clone, "switch", "-q", "-c", "second")
    assert after("git commit -qm z") == "" and world.asked, "another branch is another change"


def test_the_sessions_own_pull_requests_are_not_named(world, after, tmp_path):
    world.prs = [_pr(13, branch="an-earlier-one")]
    after("gh pr create --fill", CREATED)
    assert after("gh pr create --fill", f"https://github.com/{REPO}/pull/15\n") == ""
    # Opened before this hook was there: the transcript has it.
    log = tmp_path / "t.jsonl"
    log.write_text("\n".join(json.dumps({"message": {"content": [b]}}) for b in (
        {"type": "tool_use", "id": "a", "input": {"command": "gh pr create --fill"}},
        {"type": "tool_result", "tool_use_id": "a", "content": CREATED})))
    assert after("git push", session="s3", transcript=str(log)) == ""
    assert "/pull/13" in after("git push", session="s4")


def test_a_github_that_cannot_be_read_is_silence_and_a_failed_call_is_left_alone(world, after):
    world.prs = [_pr()]
    assert after("gh pr create --fill", CREATED, github=False) == ""
    assert after("git commit -qm x", "nothing to commit", event="PostToolUseFailure") == "" and world.asked == []
    assert "/pull/12" in after("gh pr create --fill && false", "Exit code 1\n" + CREATED, event="PostToolUseFailure")
