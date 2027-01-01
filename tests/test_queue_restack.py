"""`canopy queue restack`: a follow-up is moved off the PR it was built on, which the merge queue has squashed.

Real git: a bare remote, a clone, a squash merge. GitHub is a stand-in over that remote, with no network; it answers what
the real one would for the branches as they are."""
import json
import os
import re
import subprocess

import pytest
from click.testing import CliRunner

from orchestrator import restack
from orchestrator.cli import main


class World:
    def __init__(self, root, monkeypatch):
        self.root, self.clone, self.origin = root, root / "clone", root / "o" / "r.git"
        self.tick, self.prs, self.patched, self.before_push, self.real = 0, {}, [], None, subprocess.run
        self.origin.mkdir(parents=True)
        self.clone.mkdir()
        self.git("init", "-q", "--bare", "-b", "main", cwd=self.origin)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "t")
        self.git("config", "user.email", "t@example.com")
        self.git("remote", "add", "origin", str(self.origin))
        self.commit("start", shared="".join(f"{i}\n" for i in range(1, 31)))
        self.git("push", "-q", "origin", "main")
        monkeypatch.chdir(self.clone)
        monkeypatch.setattr(subprocess, "run", self.run)

    def git(self, *args, cwd=None):
        self.tick += 1          # no two commits are written in the same second
        at = f"{1_700_000_000 + self.tick} +0000"
        env = {**os.environ, "GIT_COMMITTER_DATE": at, **({"GIT_AUTHOR_DATE": at} if "--amend" not in args else {})}
        r = self.real(["git", *args], cwd=cwd or self.clone, env=env, capture_output=True, text=True)
        assert r.returncode == 0, (args, r.stdout, r.stderr)
        return r.stdout.strip()

    def write(self, **files):
        for name, text in files.items():
            (self.clone / name).write_bytes(text.encode())
            self.git("add", name)

    def commit(self, title, *args, **files):
        self.write(**files)
        self.git("commit", "-q", "--allow-empty", "-m", title, *args)
        return self.sha()

    def sha(self, ref="HEAD", cwd=None):
        return self.git("rev-parse", ref, cwd=cwd)

    def at(self, branch):
        """Where the remote has it."""
        return self.sha(f"refs/heads/{branch}", cwd=self.origin)

    def line(self, number, text, name="shared"):
        lines = (self.clone / name).read_text(encoding="utf-8").splitlines()
        lines[number - 1] = text
        return "\n".join(lines) + "\n"

    def pr(self, number, branch, base="main"):
        """Push the branch and open it, or push to it again."""
        old = self.prs.get(number)
        self.git("push", "-q", "--force", "origin", f"{branch}:{branch}")
        head = self.at(branch)
        self.git("update-ref", f"refs/pull/{number}/head", head, cwd=self.origin)
        if old:
            if self.real(["git", "merge-base", "--is-ancestor", old["head"], head], cwd=self.clone).returncode:
                old["forced"].append(old["head"])
        else:
            self.prs[number] = {"branch": branch, "base": base, "state": "OPEN", "forced": [], "merge": None, "fork": False}
        self.prs[number]["head"] = head

    def squash(self, number, also=None, into="main"):
        """What the queue does: the PR as one commit on main. ``also``: what else lands right after."""
        pr, on = self.prs[number], self.git("branch", "--show-current")
        pr["head"] = self.at(pr["branch"])
        self.git("fetch", "-q", "origin")
        self.git("switch", "-q", "-C", "landing", f"origin/{into}")
        self.git("merge", "-q", "--squash", pr["head"])
        pr["merge"] = self.commit(f"PR {number} (#{number})")
        if also:
            self.commit("somebody else's (#99)", **also())
        self.git("push", "-q", "origin", f"landing:{into}")
        pr["state"] = "MERGED"
        self.git("switch", "-q", on)
        self.git("branch", "-q", "-D", "landing")

    def own(self, branch, *, remote=True):
        """The titles on top of main."""
        return self.git("log", "--reverse", "--format=%s", f"main..{branch}", cwd=self.origin if remote else None).splitlines()

    # --- GitHub ---

    def _commits(self, number):
        pr = self.prs[number]
        shas = self.git("rev-list", "--reverse", "--topo-order", pr["head"], f"^{pr['base']}", cwd=self.origin).splitlines()
        held = {n: set(self.git("rev-list", p["head"], cwd=self.origin).splitlines()) for n, p in self.prs.items()}
        return {"nodes": [{"commit": {"oid": s, "associatedPullRequests": {"nodes": [
            {"number": n, "state": self.prs[n]["state"]} for n in self.prs if s in held[n]]}}} for s in shas]}

    def _answer(self, cmd):
        if "PATCH" in cmd:
            base = cmd[-1].partition("=")[2]
            self.patched.append((cmd[4], base))
            return {"base": {"ref": base}}
        if "graphql" not in cmd:
            branch = re.search(r"head=o:([^&]+)&", cmd[-1])[1]
            return [{"number": n, "state": "open" if p["state"] == "OPEN" else "closed", "merged_at": p["merge"],
                     "head": {"sha": p["head"]}, "base": {"ref": p["base"]}} for n, p in self.prs.items() if p["branch"] == branch]
        number = int(next(a for a in cmd if a.startswith("number=")).split("=")[1])
        pr = self.prs[number]
        if pr["state"] == "OPEN":
            pr["head"] = pr.get("shows") or self.at(pr["branch"])
        return {"data": {"repository": {"pullRequest": {
            "state": pr["state"], "isCrossRepository": pr["fork"], "baseRefName": pr["base"], "headRefName": pr["branch"],
            "headRefOid": pr["head"], "headRepository": {"nameWithOwner": "o/r"},
            "baseRepository": {"nameWithOwner": "o/r", "defaultBranchRef": {"name": "main"}},
            "mergeCommit": {"oid": pr["merge"]} if pr["merge"] else None,
            "timelineItems": {"nodes": [{"beforeCommit": {"oid": s}} for s in pr["forced"]]}, "commits": self._commits(number)}}}}

    def run(self, cmd, **kw):
        if cmd[0] == "git":
            if cmd[1] == "push":
                assert not {"--force", "-f", "--no-verify"} & set(cmd) and not any(a.endswith("main") for a in cmd), cmd
                assert re.fullmatch(r"--force-with-lease=refs/heads/\S+:[0-9a-f]{40}", next(a for a in cmd if "lease" in a))
                if self.before_push:
                    hook, self.before_push = self.before_push, None
                    if (r := hook(cmd, kw)) is not None:
                        return r
            return self.real(cmd, **kw)
        assert cmd[0] == "gh", cmd
        return subprocess.CompletedProcess(cmd, 0, json.dumps(self._answer(cmd)), "")


@pytest.fixture
def w(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


@pytest.fixture
def stack(w):
    """#1 (a1, a2) squashed into main; #2 (c1, c2), opened against main, was built on it. The clone is on #2's branch."""
    w.git("switch", "-q", "-c", "first")
    w.commit("a1", shared=w.line(3, "three, first"))
    w.commit("a2", shared=w.line(3, "three, second"), a="a\n")
    w.pr(1, "first")
    w.git("switch", "-q", "-c", "second")
    w.commit("c1", shared=w.line(3, "three, and mine"))
    w.commit("c2", c="c\n")
    w.pr(2, "second")
    w.squash(1)
    return w


def do(number=2, *args):
    r = CliRunner().invoke(main, ["queue", "restack", str(number), *args], catch_exceptions=False)
    return r.exit_code, r.output


def state(w, branch="second"):
    return (w.at(branch), w.at("main"), w.sha(), w.git("branch", "--format=%(refname) %(objectname)"), w.git("status", "--porcelain"),
            w.git("worktree", "list"), w.git("for-each-ref", "refs/canopy"))


def refuses(w, *says, number=2, args=(), code=1, branch="second"):
    """It says why, and the remote, the branches, the files and the worktrees are as they were."""
    before = state(w, branch)
    got, out = do(number, *args)
    assert got == code, out
    for said in says:
        assert said in out, out
    assert state(w, branch) == before and w.patched == []
    return out


def test_the_follow_ups_own_commits_are_moved_and_pushed(stack):
    main_was, old = stack.at("main"), stack.at("second")
    # The case: merging it as it is conflicts.
    assert stack.real(["git", "merge-tree", "--write-tree", "origin/main", old], cwd=stack.clone, capture_output=True).returncode == 1
    code, out = do(2, "--repo", "o/r")
    assert code == 0, out
    assert stack.own("second") == ["c1", "c2"] and stack.at("main") == main_was
    assert stack.sha("second^^", cwd=stack.origin) == main_was
    assert stack.git("diff", "--name-only", "main", "second", cwd=stack.origin).split() == ["c", "shared"]
    assert stack.git("show", "second:shared", cwd=stack.origin).splitlines()[2] == "three, and mine"
    assert stack.sha() == stack.at("second") and stack.git("branch", "--show-current") == "second"
    assert stack.git("status", "--porcelain") == "" and (stack.clone / "a").exists()
    assert "2 commits of its own" in out and "merged with #1" in out and "canopy queue merge 2" in out
    assert len(stack.git("worktree", "list").splitlines()) == 1 and not stack.git("for-each-ref", "refs/canopy")
    assert stack.patched == []
    undo = re.search(r"undo: git (.*)", out)[1].split()
    stack.git(*undo)
    assert stack.at("second") == old


def test_who_wrote_a_commit_when_and_its_whole_message_are_kept(stack):
    stack.commit("c3\n\n# not a comment\n\nRequested-by: Somebody", "--author=Else <e@example.com>", d="d")
    stack.pr(2, "second")
    look = ("log", "-1", "--format=%an %ae %at %B", "second")
    was = stack.git(*look, cwd=stack.origin)
    assert do()[0] == 0 and stack.git(*look, cwd=stack.origin) == was


def test_a_second_run_has_nothing_to_move(stack):
    assert do()[0] == 0
    refuses(stack, "nothing to leave out")


# --- refusals -------------------------------------------------------------------------------------------------

def test_refused_with_uncommitted_changes(stack):
    (stack.clone / "c").write_text("half done\n", encoding="utf-8")
    refuses(stack, "uncommitted changes: c")


def test_an_untracked_file_in_the_way_is_not_written_over(stack):
    stack.git("switch", "-q", "main")
    stack.git("pull", "-q", "origin", "main")
    stack.commit("new file (#98)", notes="theirs\n")
    stack.git("push", "-q", "origin", "main")
    stack.git("switch", "-q", "second")
    (stack.clone / "other").write_text("harmless\n", encoding="utf-8")
    (stack.clone / "notes").write_text("mine, not added\n", encoding="utf-8")
    refuses(stack, "notes")
    assert (stack.clone / "notes").read_text(encoding="utf-8") == "mine, not added\n"
    (stack.clone / "notes").unlink()
    assert do()[0] == 0 and (stack.clone / "other").exists()


def test_refused_in_the_middle_of_a_merge(stack):
    stack.git("fetch", "-q", "origin")
    stack.git("merge", "-q", "--no-commit", "-s", "ours", "origin/main")
    refuses(stack, "under way", "MERGE_HEAD")


def test_refused_when_nothing_under_it_is_merged(w):
    w.git("switch", "-q", "-c", "second")
    w.commit("c1", c="c\n")
    w.pr(2, "second")
    refuses(w, "none of its commits came from a PR that is merged", "--after")


@pytest.mark.parametrize("field, value, says", [("fork", True, "in a fork"), ("state", "MERGED", "it is merged"),
                                                ("state", "CLOSED", "it is closed"), ("branch", "main", "never pushes to")])
def test_refused_for_a_fork_a_pr_not_open_and_main(stack, field, value, says):
    stack.prs[2][field] = value
    refuses(stack, says)


def test_refused_in_another_repos_folder(stack):
    stack.git("remote", "set-url", "origin", str(stack.root / "o" / "other.git"))
    code, out = do()
    assert code == 1 and "not a checkout of o/r" in out


def test_refused_when_this_clone_has_commits_that_were_never_pushed(stack):
    stack.commit("c3", d="d\n")
    refuses(stack, "never pushed", "c3")
    stack.git("branch", "-m", "work")           # under another name, tracking the PR's
    stack.git("config", "branch.work.merge", "refs/heads/second")
    refuses(stack, "never pushed", "c3")
    stack.git("switch", "-q", "--detach")
    refuses(stack, "never pushed", "c3")


def test_the_next_change_under_its_own_name_is_not_to_be_pushed_into_this_pr(stack):
    """`git switch -c third origin/second` tracks #2's branch. Its commits may be the next PR's, which nobody can tell here."""
    stack.git("fetch", "-q", "origin")
    stack.git("switch", "-q", "-c", "third", "--track", "origin/second")
    stack.commit("d1", d="d\n")
    out = refuses(stack, "never pushed", "d1", "third")
    assert ":refs/heads/second" not in out and "git push -u origin third" in out


def test_refused_when_both_sides_have_commits(stack):
    here = stack.sha()
    stack.commit("somebody's", d="d\n")
    stack.pr(2, "second")
    stack.git("reset", "-q", "--hard", here)
    stack.commit("mine", e="e\n")
    out = refuses(stack, "each have commits the other lacks")
    assert "mine" in out.split("Only here:")[1].split("only there:")[0] and "somebody's" in out.split("only there:")[1]


def test_commits_only_the_remote_has_are_moved_too(stack):
    here = stack.sha()
    stack.commit("somebody's", d="d\n")
    stack.pr(2, "second")
    stack.git("reset", "-q", "--hard", here)
    assert do()[0] == 0 and stack.own("second") == ["c1", "c2", "somebody's"] and stack.sha() == stack.at("second")


def test_not_yet_when_github_still_shows_the_commit_before_the_push(stack):
    stack.prs[2]["shows"] = stack.sha("second^")
    refuses(stack, "Run this again", code=3)


def test_a_conflict_changes_nothing_and_names_the_files(w):
    w.git("switch", "-q", "-c", "first")
    w.commit("a1", shared=w.line(3, "three, first"))
    w.pr(1, "first")
    w.git("switch", "-q", "-c", "second")
    w.commit("c0", z="z\n")
    w.commit("c1", shared=w.line(3, "three, and mine"))
    w.pr(2, "second")
    w.squash(1, also=lambda: {"shared": w.line(3, "three, by somebody else")})
    refuses(w, "c1 conflicts with main in shared", "git rebase --onto origin/main " + w.sha("first")[:12])


# --- what the base became -------------------------------------------------------------------------------------

def test_later_commits_on_main_beside_the_same_lines(w):
    """Squashed together with somebody's change two lines from the follow-up's own: git puts both in, and so the follow-up's
    surroundings differ while its own lines do not."""
    w.git("switch", "-q", "-c", "first")
    w.commit("a1", shared=w.line(10, "ten, first"))
    w.pr(1, "first")
    w.git("switch", "-q", "-c", "second")
    w.commit("c1", shared=w.line(10, "ten, and mine"))
    w.pr(2, "second")
    w.squash(1, also=lambda: {"shared": w.line(12, "twelve, by somebody else")})
    assert do()[0] == 0
    lines = w.git("show", "second:shared", cwd=w.origin).splitlines()
    assert lines[9] == "ten, and mine" and lines[11] == "twelve, by somebody else" and w.own("second") == ["c1"]


def test_a_change_main_already_made_in_part_is_not_pushed_as_if_it_were_whole(stack):
    stack.commit("c3", shared=stack.line(20, "twenty").replace("28\n", "twenty-eight\n"))
    stack.pr(2, "second")
    stack.git("switch", "-q", "main")
    stack.git("pull", "-q", "origin", "main")
    stack.commit("same line (#97)", shared=stack.line(20, "twenty"))
    stack.git("push", "-q", "origin", "main")
    stack.git("switch", "-q", "second")
    refuses(stack, "c3 would not change the same lines", "shared")


def test_a_commit_main_already_has_is_left_out_and_an_empty_one_is_kept(stack):
    stack.commit("fix typo", typo="fixed\n")
    stack.commit("Start CI")
    stack.pr(2, "second")
    stack.git("switch", "-q", "main")
    stack.git("pull", "-q", "origin", "main")
    stack.commit("the same fix (#97)", typo="fixed\n")
    stack.git("push", "-q", "origin", "main")
    stack.git("switch", "-q", "second")
    code, out = do()
    assert code == 0 and stack.own("second") == ["c1", "c2", "Start CI"]
    assert "fix typo" in out.split("already has all they change")[1]


@pytest.fixture
def amended(w):
    """#1's last commit was amended after #2 branched from it: #2 carries the older version, with a file #1 then took out."""
    def make(title="a2"):
        w.git("switch", "-q", "-c", "first")
        w.commit("a1", a="a\n")
        w.commit("a2", b="old\n", secret="taken out later\n")
        w.pr(1, "first")
        w.git("switch", "-q", "-c", "second")
        w.commit("c1", c="c\n")
        w.pr(2, "second")
        w.git("switch", "-q", "first")
        w.git("rm", "-q", "secret")
        w.commit(title, "--amend", b="new\n")
        w.pr(1, "first")
        w.git("switch", "-q", "second")
        w.squash(1)
        return w
    return make


def test_a_base_amended_after_the_follow_up_branched(amended):
    w = amended()
    assert do()[0] == 0
    assert w.own("second") == ["c1"] and w.git("diff", "--name-only", "main", "second", cwd=w.origin) == "c"


def test_a_base_whose_only_commit_was_amended(w):
    """GitHub ties none of the follow-up's commits to the merged PR any more."""
    w.git("switch", "-q", "-c", "first")
    w.commit("a1", b="old\n", secret="taken out later\n")
    w.pr(1, "first")
    w.git("switch", "-q", "-c", "second")
    w.commit("c1", c="c\n")
    w.pr(2, "second")
    w.git("switch", "-q", "first")
    w.git("rm", "-q", "secret")
    w.commit("a1", "--amend", b="new\n")
    w.pr(1, "first")
    w.git("switch", "-q", "second")
    w.squash(1)
    assert do()[0] == 0 and w.own("second") == ["c1"]


def test_an_amended_base_under_another_title_is_asked_about(amended):
    w = amended("a2, better")
    refuses(w, "a2", "--after <commit>")
    assert do(2, "--after", w.sha("second^"))[0] == 0
    assert w.own("second") == ["c1"] and w.git("diff", "--name-only", "main", "second", cwd=w.origin) == "c"


def test_a_base_that_squashed_its_own_commits_before_it_merged_is_asked_about(w):
    w.git("switch", "-q", "-c", "first")
    w.commit("a1", a="a\n")
    w.commit("a2", secret="taken out later\n")
    w.pr(1, "first")
    w.git("switch", "-q", "-c", "second")
    w.commit("c1", c="c\n")
    w.pr(2, "second")
    w.git("switch", "-q", "first")
    w.git("reset", "-q", "--hard", "HEAD^")
    w.commit("a3", b="b\n")
    w.pr(1, "first")
    w.git("switch", "-q", "second")
    w.squash(1)
    refuses(w, "#1 held these once", "a2", "--after")


def test_after_must_name_a_commit_of_the_pr(stack):
    for wrong in ("nonsense", "origin/main", "main"):
        refuses(stack, f"--after {wrong}", args=("--after", wrong))
    refuses(stack, "no commit of its own", args=("--after", "HEAD"))


def test_commits_pushed_to_the_base_after_it_merged_are_kept(stack):
    """Nobody has them on main, so leaving them out would lose them."""
    stack.git("switch", "-q", "first")
    stack.commit("a3, late", late="late\n")
    stack.git("push", "-q", "origin", "first")
    stack.git("switch", "-q", "second")
    stack.git("reset", "-q", "--hard", "first")
    stack.commit("c1", c="c\n")
    stack.pr(2, "second")
    assert do()[0] == 0 and stack.own("second") == ["a3, late", "c1"]


# --- three deep, and the base on GitHub ------------------------------------------------------------------------

def three(w, *bases):
    for n, (name, base) in enumerate(zip(("one", "two", "three"), bases), 1):
        w.git("switch", "-q", "-c", name)
        w.commit(f"{name} a", shared=w.line(5, f"five, {name}"))
        w.commit(f"{name} b", **{name: f"{name}\n"})
        w.pr(n, name, base)


@pytest.mark.parametrize("bases", [("main", "main", "main"), ("main", "one", "two")])
def test_three_deep_one_at_a_time_from_the_bottom(w, bases):
    three(w, *bases)
    w.squash(1)
    if bases[2] != "main":
        refuses(w, "built on #2", "not merged yet", number=3, branch="three")
    w.git("switch", "-q", "two")
    assert do(2)[0] == 0 and w.own("two") == ["two a", "two b"]
    assert w.patched == ([("repos/o/r/pulls/2", "main")] if bases[1] != "main" else [])
    w.prs[2].update(base="main", forced=[w.prs[2]["head"]])
    w.commit("two c", two="changed after the move\n")
    w.pr(2, "two")
    w.squash(2)
    w.git("switch", "-q", "three")
    code, out = do(3)
    assert code == 0, out
    assert w.own("three") == ["three a", "three b"]
    assert w.git("show", "three:two", cwd=w.origin) == "changed after the move"
    assert (w.patched[-1:] == [("repos/o/r/pulls/3", "main")]) is (bases[2] != "main")


def test_the_top_one_moves_once_after_both_lower_ones_merged(w):
    three(w, "main", "main", "main")
    w.squash(1)
    w.git("switch", "-q", "two")
    assert do(2)[0] == 0
    w.squash(2)
    w.git("switch", "-q", "three")
    assert do(3)[0] == 0 and w.own("three") == ["three a", "three b"]


def test_refused_while_the_one_in_between_is_still_open(w):
    """All against main, #1 merged: #2's commits are not #3's own, and merging #3 would merge them unseen."""
    three(w, "main", "main", "main")
    w.squash(1)
    out = refuses(w, "built on #2", "not merged yet", number=3, branch="three")
    assert "queue merge 3" not in out


def test_an_open_pr_built_on_this_one_does_not_stop_it(w):
    """Also when this one went on after the other was started from it."""
    three(w, "main", "main", "main")
    w.git("switch", "-q", "two")
    w.commit("two c", c="c\n")
    w.pr(2, "two")
    w.squash(1)
    assert do(2)[0] == 0 and w.own("two") == ["two a", "two b", "two c"]


def test_a_base_merged_into_another_open_branch_is_not_in_main_yet(w):
    three(w, "main", "main", "main")
    w.git("switch", "-q", "three")
    w.squash(2, into="one")
    refuses(w, "#2 was merged into", number=3, branch="three")


def test_the_base_is_set_when_github_refused_it_the_first_time(w, monkeypatch):
    three(w, "main", "one", "two")
    w.squash(1)
    w.git("switch", "-q", "two")
    answer = w._answer
    monkeypatch.setattr(w, "_answer", lambda cmd: {"message": "Server Error"} if "PATCH" in cmd else answer(cmd))
    code, out = do(2)
    assert code == 1 and "still `one`" in out and "not moved" not in out and w.own("two") == ["two a", "two b"]
    monkeypatch.setattr(w, "_answer", answer)
    at = w.at("two")
    assert do(2)[0] == 0 and w.patched == [("repos/o/r/pulls/2", "main")] and w.at("two") == at


def test_a_base_branch_that_lives_on_is_not_taken_for_a_merged_pr(w):
    """`develop` was merged into main once. A PR against it stays against it."""
    w.git("switch", "-q", "-c", "develop")
    w.commit("release", r="r\n")
    w.pr(1, "develop")
    w.squash(1)
    w.commit("next", n="n\n")
    w.git("push", "-q", "origin", "develop")
    w.git("switch", "-q", "-c", "second")
    w.commit("c1", c="c\n")
    w.pr(2, "second", "develop")
    refuses(w, "none of its commits")


# --- merge commits ------------------------------------------------------------------------------------------------

def merged_back(w, by_hand):
    w.git("switch", "-q", "-c", "first")
    w.commit("a1", shared=w.line(3, "three, first"))
    w.pr(1, "first")
    w.git("switch", "-q", "-c", "second")
    w.commit("c1", shared=w.line(3, "three, and mine"))
    w.git("switch", "-q", "main")
    w.commit("somebody's (#50)", m="m\n")
    w.commit("somebody's again (#51)", m="m, again\n")
    w.git("push", "-q", "origin", "main")
    w.git("switch", "-q", "second")
    w.git("merge", "-q", "--no-ff", "--no-commit", "main")
    if by_hand:
        w.write(c="written in the merge\n")
    w.git("commit", "-q", "-m", "main back in")
    w.commit("c2", d="d\n")
    w.pr(2, "second")
    w.squash(1)


def test_a_follow_up_that_merged_main_in(w):
    merged_back(w, by_hand=False)
    assert do()[0] == 0 and w.own("second") == ["c1", "c2"]


def test_a_merge_commit_that_was_resolved_by_hand_is_refused(w):
    merged_back(w, by_hand=True)
    refuses(w, "main back in was resolved by hand")


def test_a_follow_up_that_merged_the_bases_later_commits_in(w):
    w.git("switch", "-q", "-c", "first")
    w.commit("a1", a="a\n")
    w.pr(1, "first")
    w.git("switch", "-q", "-c", "second")
    w.commit("c1", c="c\n")
    w.git("switch", "-q", "first")
    w.commit("a2", a="a2\n")
    w.pr(1, "first")
    w.git("switch", "-q", "second")
    w.git("merge", "-q", "--no-ff", "-m", "first again", "first")
    w.commit("c2", d="d\n")
    w.pr(2, "second")
    w.squash(1)
    assert do()[0] == 0 and w.own("second") == ["c1", "c2"]


# --- other worktrees, other branches ----------------------------------------------------------------------------

def test_refused_when_another_worktree_has_the_branch(stack):
    stack.git("switch", "-q", "main")
    there = stack.root / "there"
    stack.git("worktree", "add", "-q", str(there), "second")
    refuses(stack, "checked out in another worktree", str(there))


def test_from_a_folder_on_another_branch_only_the_branch_moves(stack):
    stack.git("switch", "-q", "main")
    here = stack.sha()
    assert do()[0] == 0
    assert stack.sha() == here and stack.sha("second") == stack.at("second") and stack.git("status", "--porcelain") == ""


@pytest.mark.parametrize("how", ["detached", "another name"])
def test_a_folder_at_the_pr_under_no_or_another_name_goes_along(stack, how):
    stack.git("switch", "-q", *(["--detach"] if how == "detached" else ["-c", "work"]))
    stack.git("config", "branch.work.merge", "refs/heads/second")
    stack.git("branch", "-q", "-D", "second")
    assert do()[0] == 0 and stack.sha() == stack.at("second") and stack.git("status", "--porcelain") == ""


def test_the_next_change_built_on_this_one_stays_where_it_is(stack):
    """`git switch -c next origin/second` makes `next` track it."""
    stack.git("fetch", "-q", "origin")
    stack.git("switch", "-q", "-c", "next", "--track", "origin/second")
    top = stack.commit("n1", n="n\n")
    stack.git("push", "-q", "origin", "next")
    stack.git("fetch", "-q", "origin")
    assert do()[0] == 0 and stack.own("second") == ["c1", "c2"]
    assert stack.sha("next") == stack.sha() == top and stack.git("status", "--porcelain") == ""


# --- a push that is cut off ---------------------------------------------------------------------------------------

def cut_off(cmd):
    return subprocess.CompletedProcess(cmd, 128, b"", b"fatal: the remote end hung up unexpectedly")


def test_a_push_that_never_arrived_changes_nothing(stack):
    stack.before_push = lambda cmd, kw: cut_off(cmd)
    refuses(stack, "the push was refused", "hung up")
    assert do()[0] == 0 and stack.own("second") == ["c1", "c2"]


def test_a_push_that_arrived_and_then_lost_its_answer_counts(stack):
    def arrives(cmd, kw):
        assert stack.real(cmd, **kw).returncode == 0
        return cut_off(cmd)
    stack.before_push = arrives
    assert do()[0] == 0 and stack.sha() == stack.at("second") and stack.own("second") == ["c1", "c2"]


@pytest.mark.parametrize("arrived", [True, False])
def test_a_run_killed_at_its_push_is_finished_by_the_next(stack, arrived):
    old = stack.sha()

    def killed(cmd, kw):
        if arrived:
            stack.real(cmd, **kw)
        raise KeyboardInterrupt
    stack.before_push = killed
    assert CliRunner().invoke(main, ["queue", "restack", "2"]).exit_code != 0
    assert stack.sha() == old and len(stack.git("worktree", "list").splitlines()) == 1
    code, out = do()
    assert code == 0 and ("cut off" in out) is arrived
    assert stack.sha() == stack.at("second") and stack.own("second") == ["c1", "c2"] and not stack.git("for-each-ref", "refs/canopy")


def test_commits_made_after_a_run_was_cut_off_are_not_lost(stack):
    def killed(cmd, kw):
        stack.real(cmd, **kw)
        raise KeyboardInterrupt
    stack.before_push = killed
    CliRunner().invoke(main, ["queue", "restack", "2"])
    stack.commit("made since", s="s\n")
    refuses(stack, "each have commits the other lacks", "made since")


def test_somebody_elses_push_in_between_is_not_written_over(stack):
    other = {}

    def meanwhile(cmd, kw):
        tree = stack.git("rev-parse", "second^{tree}")
        other["sha"] = stack.git("commit-tree", tree, "-p", "second", "-m", "theirs")
        stack.git("push", "-q", "origin", f"{other['sha']}:refs/heads/second")
    stack.before_push = meanwhile
    here = stack.sha()
    code, out = do()
    assert code == 1 and "somebody pushed" in out and stack.at("second") == other["sha"] and stack.sha() == here
    assert do()[0] == 0 and stack.own("second") == ["c1", "c2", "theirs"]


def test_binary_files_and_removed_ones_move_whole(stack):
    (stack.clone / "blob").write_bytes(bytes(range(256)) * 20)
    stack.git("add", "blob")
    stack.git("rm", "-q", "c")
    stack.commit("binary")
    stack.pr(2, "second")
    assert do()[0] == 0
    assert (stack.clone / "blob").read_bytes() == bytes(range(256)) * 20 and not (stack.clone / "c").exists()


# --- a commit of the merged PR that the follow-up changed -----------------------------------------------------------

@pytest.fixture
def rewritten(w):
    """#1 (a1, a2); the follow-up starts from it, and ``how`` may rewrite #1's commits there before its own c1."""
    def make(how, late=None):
        w.git("switch", "-q", "-c", "first")
        w.commit("a1", shared=w.line(3, "three, first"))
        w.commit("a2", a="a\n", other="1\n2\n3\n4\n5\n6\n7\n8\n")
        w.pr(1, "first")
        w.git("switch", "-q", "-c", "second")
        how()
        w.commit("c1", c="c\n")
        w.pr(2, "second")
        if late:
            w.git("switch", "-q", "first")
            late()
            w.pr(1, "first")
            w.git("switch", "-q", "second")
        w.squash(1)
        return w
    return make


def autosquash(w, *, onto="main", **files):
    def how():
        w.write(**files)
        w.git("commit", "-q", "--fixup", "HEAD")
        w.git("-c", "sequence.editor=true", "rebase", "-q", "-i", "--autosquash", onto)
    return how


def amend(w, **files):
    return lambda: w.commit("a2", "--amend", **files)


@pytest.mark.parametrize("files", [{"a": "a\nmy own line\n"}, {"mine": "a whole new file\n"}, {"a": "a  \n"}, {"a": "a\r\n"}])
@pytest.mark.parametrize("fold", [autosquash, amend])
def test_a_fix_folded_into_a_commit_of_the_merged_pr_is_not_lost(w, rewritten, fold, files):
    """Same author, time and title as the merged one; the content says it is not the same. White space counts."""
    rewritten(fold(w, **files))
    refuses(w, "a2", "other content than in #1", "--after " + w.sha("second^")[:12], "a commit of its own")
    # Split out, as it says, it moves.
    w.git("reset", "-q", "--hard", "first")
    w.commit("my fix", **files)
    w.commit("c1", c="c\n")
    w.pr(2, "second")
    assert do()[0] == 0 and w.own("second") == ["my fix", "c1"]


def test_a_changed_commit_of_the_merged_pr_is_left_out_when_told(w, rewritten):
    rewritten(amend(w, a="a\nmy own line\n"))
    assert do(2, "--after", w.sha("second^"))[0] == 0 and w.own("second") == ["c1"]


def test_a_changed_commit_whose_change_is_all_in_main_is_left_out(w, rewritten):
    """Somebody made the same fix on main. The other of these two has nothing but what main has."""
    w = rewritten(amend(w, a="a\nmy own line\n"))
    w.git("switch", "-q", "main")
    w.git("pull", "-q", "origin", "main")
    w.commit("the same fix (#97)", a="a\nmy own line\n")
    w.git("push", "-q", "origin", "main")
    w.git("switch", "-q", "second")
    assert do()[0] == 0 and w.own("second") == ["c1"]


def test_another_commit_of_the_same_title_and_second_is_not_lost(w, rewritten):
    def twin():
        at = w.git("log", "-1", "--format=%aI")
        w.commit("a2", f"--date={at}", mine="mine\n")
    rewritten(twin)
    assert w.git("log", "-2", "--format=%at %s", "second^").splitlines()[0] == w.git("log", "-1", "--format=%at %s", "first")
    refuses(w, "a2", "other content than in #1")


def test_base_and_follow_up_both_amended_the_same_commit(w, rewritten):
    rewritten(amend(w, a="a\nmy own line\n"), late=amend(w, a="a\ntheir line\n"))
    refuses(w, "a2", "other content than in #1")


def test_a_rebased_follow_up_whose_base_is_as_it_was(w, rewritten):
    """Other commits, the same content: main came under them."""
    def how():
        w.git("switch", "-q", "main")
        w.commit("somebody's (#50)", m="m\n")
        w.git("push", "-q", "origin", "main")
        w.git("switch", "-q", "second")
        w.git("rebase", "-q", "main")
    rewritten(how)
    w.git("switch", "-q", "main")
    w.git("pull", "-q", "origin", "main")
    w.commit("the same file again (#51)", m="m, again\n")
    w.git("push", "-q", "origin", "main")
    w.git("switch", "-q", "second")
    assert w.sha("second~2") != w.sha("first^") and do()[0] == 0 and w.own("second") == ["c1"]


def test_a_follow_up_that_merged_main_in_and_main_went_on(w):
    merged_back(w, by_hand=False)
    w.git("switch", "-q", "main")
    w.git("pull", "-q", "origin", "main")
    w.commit("the same file (#52)", m="m, a third time\n")
    w.git("push", "-q", "origin", "main")
    w.git("switch", "-q", "second")
    assert do()[0] == 0 and w.own("second") == ["c1", "c2"]


def test_the_base_got_another_commit_after_the_follow_up_branched(w, rewritten):
    rewritten(lambda: None, late=lambda: w.commit("a3", a="a3\n"))
    assert do()[0] == 0 and w.own("second") == ["c1"]


@pytest.mark.parametrize("with_more", [False, True])
def test_a_commit_of_the_merged_pr_split_in_two(w, rewritten, with_more):
    """The first half keeps author, time and title. Both halves are in main, unless one holds more."""
    def split():
        w.git("rm", "-q", "--cached", "other")
        w.git("commit", "-q", "--amend", "-m", "a2")
        w.commit("a2, second half", other=(w.clone / "other").read_text(encoding="utf-8") + "mine\n" * with_more)
    rewritten(split)
    if with_more:
        refuses(w, "a2, second half")
    else:
        assert do()[0] == 0 and w.own("second") == ["c1"]


def test_a_cherry_pick_of_the_merged_prs_commit(w):
    """The follow-up starts from main and picks a2 over: as it was, or with a conflict resolved its own way."""
    w.git("switch", "-q", "-c", "first")
    w.commit("a1", shared=w.line(3, "three, first"))
    w.commit("a2", shared=w.line(3, "three, second"), a="a\n")
    w.pr(1, "first")
    w.git("switch", "-q", "-c", "second", "main")
    w.commit("c0", shared=w.line(3, "three, mine"))
    w.real(["git", "cherry-pick", "first"], cwd=w.clone, capture_output=True)
    w.write(shared=w.git("show", "main:shared").replace("3\n", "three, second and mine\n", 1) + "\n")
    w.git("-c", "core.editor=true", "cherry-pick", "--continue")
    w.commit("c1", c="c\n")
    w.pr(2, "second")
    w.squash(1)
    refuses(w, "a2", "other content than in #1")


def test_a_clean_cherry_pick_above_its_own_commits_is_asked_about(w):
    w.git("switch", "-q", "-c", "first")
    w.commit("a1", a="a\n")
    w.pr(1, "first")
    w.git("switch", "-q", "-c", "second", "main")
    w.commit("c0", z="z\n")
    w.git("cherry-pick", "first")
    w.commit("c1", c="c\n")
    w.pr(2, "second")
    w.squash(1)
    refuses(w, "not clear whose", "c0")


@pytest.mark.parametrize("folded", [False, True])
def test_an_empty_commit_of_the_merged_pr(w, folded):
    """"Start CI" in #1, and the follow-up put its own work into that one."""
    w.git("switch", "-q", "-c", "first")
    w.commit("a1", a="a\n")
    w.commit("Start CI")
    w.pr(1, "first")
    w.git("switch", "-q", "-c", "second")
    if folded:
        w.commit("Start CI", "--amend", mine="mine\n")
    w.commit("c1", c="c\n")
    w.pr(2, "second")
    w.squash(1)
    if folded:
        refuses(w, "Start CI", "other content than in #1")
    else:
        assert do()[0] == 0 and w.own("second") == ["c1"]


# --- the last look before the push ------------------------------------------------------------------------------------

@pytest.mark.parametrize("files", [{"a": "a\nmy own line\n"}, {"mine": "a whole new file\n"}])
def test_what_the_pr_changes_is_compared_as_a_whole_whoever_said_what_is_merged(w, rewritten, monkeypatch, files):
    """Should the sorting ever be wrong again: here it takes the changed a2 for #1's, by force."""
    rewritten(amend(w, **files))

    def wrong(self):
        self._read_merged(1)
        return set(self._mine()[:2])
    monkeypatch.setattr(restack._Move, "_below", wrong)
    refuses(w, "would be lost", *files)


def test_a_merge_driver_of_the_repo_cannot_hide_a_loss(stack):
    """`merge=ours` with a driver that keeps main's file: the move would come out empty, and look like main had it all."""
    stack.git("config", "merge.ours.driver", "true")
    stack.commit("attributes", **{".gitattributes": "c merge=ours\n"})
    stack.commit("c3", c="c, mine\n")
    stack.pr(2, "second")
    stack.git("switch", "-q", "main")
    stack.git("pull", "-q", "origin", "main")
    stack.commit("somebody's (#97)", **{"c": "theirs\n", ".gitattributes": "c merge=ours\n"})
    stack.git("push", "-q", "origin", "main")
    stack.git("switch", "-q", "second")
    refuses(stack, "conflicts with main in c")


# --- the user's own settings, and files git does not watch --------------------------------------------------------------

@pytest.mark.parametrize("cleanup", ["strip", "scissors", "whitespace", "default", "verbatim"])
def test_messages_are_kept_byte_for_byte(stack, cleanup):
    message = "c3\n\n\n# a heading\n#1 in a list  \n\n# ------------------------ >8 ------------------------\nbelow\n\n\n"
    stack.write(d="d\n")
    stack.git("commit", "-q", "--cleanup=verbatim", "-m", message)
    stack.pr(2, "second")
    stack.git("config", "commit.cleanup", cleanup)

    def raw():
        return stack.real(["git", "cat-file", "commit", "second"], cwd=stack.origin, capture_output=True).stdout.partition(b"\n\n")[2]
    was = raw()
    assert b"# a heading" in was and was.endswith(b"\n\n\n")
    assert do()[0] == 0 and raw() == was


def test_a_message_in_another_encoding_is_kept(stack):
    stack.git("config", "i18n.commitEncoding", "ISO-8859-1")
    (stack.root / "message").write_bytes("caf\u00e9\n".encode("latin-1"))
    stack.git("commit", "-q", "--allow-empty", "-F", str(stack.root / "message"))
    stack.pr(2, "second")
    stack.git("config", "--unset", "i18n.commitEncoding")
    assert do()[0] == 0
    raw = stack.real(["git", "cat-file", "commit", "second"], cwd=stack.origin, capture_output=True).stdout
    assert b"encoding ISO-8859-1" in raw and raw.endswith("caf\u00e9\n".encode("latin-1"))


@pytest.mark.parametrize("theirs, mine", [("local.env", "local.env"), ("conf/a", "conf"), ("conf", "conf/a")])
def test_an_ignored_file_in_the_way_is_not_written_over(stack, theirs, mine):
    stack.git("switch", "-q", "main")
    stack.git("pull", "-q", "origin", "main")
    (stack.clone / theirs).parent.mkdir(exist_ok=True)
    stack.commit("new file (#98)", **{theirs: "theirs\n"})
    stack.git("push", "-q", "origin", "main")
    stack.git("switch", "-q", "second")
    with open(stack.clone / ".git" / "info" / "exclude", "a", encoding="utf-8") as f:
        f.write("local.env\nconf\n*.log\n")
    (stack.clone / "x.log").write_text("harmless\n", encoding="utf-8")
    (stack.clone / mine).parent.mkdir(exist_ok=True)
    (stack.clone / mine).write_text("mine, ignored\n", encoding="utf-8")
    refuses(stack, mine, "Move them away")
    assert (stack.clone / mine).read_text(encoding="utf-8") == "mine, ignored\n"
    (stack.clone / mine).unlink()
    if "/" in mine:
        (stack.clone / mine).parent.rmdir()
    assert do()[0] == 0 and (stack.clone / theirs).read_text(encoding="utf-8") == "theirs\n" and (stack.clone / "x.log").exists()


# --- a commit that arrives while this runs ----------------------------------------------------------------------------

def late(w, cwd=None):
    """Another process commits to the follow-up. False when git lets it not."""
    folder = cwd or w.clone
    (folder / "late").write_text("late\n", encoding="utf-8")
    return not any(w.real(["git", *args], cwd=folder, capture_output=True).returncode for args in (("add", "late"), ("commit", "-qm", "LATE")))


def test_a_commit_made_during_the_push_stays_on_the_local_branch(stack):
    stack.before_push = lambda cmd, kw: late(stack) and None
    code, out = do()
    assert code == 1 and "LATE" in out and "was not touched" in out and stack.at("second")[:9] in out
    assert stack.own("second") == ["c1", "c2"]                                      # pushed
    assert stack.git("log", "-1", "--format=%s", "second") == "LATE" and stack.git("status", "--porcelain") == ""
    stack.git(*re.search(r"git (rebase --onto .*)", out)[1].split())        # what it says to do
    assert stack.sha("second^") == stack.at("second") and (stack.clone / "late").exists()


def test_a_commit_made_in_a_new_worktree_during_the_push_stays(stack):
    stack.git("switch", "-q", "main")

    def meanwhile(cmd, kw):
        stack.git("worktree", "add", "-q", str(stack.root / "wt"), "second")
        assert late(stack, stack.root / "wt")
    stack.before_push = meanwhile
    code, out = do()
    assert code == 1 and "LATE" in out and stack.git("log", "-1", "--format=%s", "second") == "LATE"
    assert stack.git("status", "--porcelain", cwd=stack.root / "wt") == ""


def test_a_branch_checked_out_elsewhere_during_the_push_stays(stack):
    """Moving it would leave that folder's files at the old commit."""
    stack.git("switch", "-q", "main")
    stack.before_push = lambda cmd, kw: stack.git("worktree", "add", "-q", str(stack.root / "wt"), "second") or None
    code, out = do()
    assert code == 1 and "was not touched" in out and stack.git("status", "--porcelain", cwd=stack.root / "wt") == ""


@pytest.mark.parametrize("to", ["main", "next"])
def test_a_folder_switched_to_another_branch_during_the_push_stays(stack, to):
    """`next` is new, at the very commit this started from."""
    old = stack.sha()
    stack.before_push = lambda cmd, kw: stack.git("switch", "-q", *(["-c"] if to == "next" else []), to) or None
    here = stack.sha("main") if to == "main" else old
    assert do()[0] == 1
    assert stack.git("branch", "--show-current") == to and stack.sha() == here and stack.git("status", "--porcelain") == ""


def test_a_file_edited_during_the_push_stays(stack):
    def meanwhile(cmd, kw):
        (stack.clone / "shared").write_text("edited\n", encoding="utf-8")
    stack.before_push = meanwhile
    old = stack.sha()
    stack.git("switch", "-q", "main")
    stack.git("pull", "-q", "origin", "main")
    stack.commit("somebody's (#97)", shared=stack.line(28, "twenty-eight"))
    stack.git("push", "-q", "origin", "main")
    stack.git("switch", "-q", "second")
    code, out = do()
    assert code == 1 and "was not touched" in out and "not moved:" not in out and stack.sha() == old
    assert (stack.clone / "shared").read_text(encoding="utf-8") == "edited\n" and stack.git("status", "--porcelain") == "M shared"


@pytest.mark.parametrize("before, pushed", [("cherry-pick", False), ("read-tree -m", True)])
def test_a_commit_at_another_moment_is_not_lost(stack, monkeypatch, before, pushed):
    """While the commits are replayed: nothing is pushed. While the folder moves: git itself refuses that commit."""
    run, made = subprocess.run, []

    def meanwhile(cmd, **kw):
        if not made and before in " ".join(cmd):
            made.append(late(stack))
        return run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", meanwhile)
    old = stack.at("second")
    code, out = do()
    assert made == [not pushed] and code == (0 if pushed else 1) and (stack.at("second") != old) is pushed, out
    assert pushed or stack.git("log", "-1", "--format=%s", "second") == "LATE"
    assert (stack.clone / "late").exists()


# --- what comes on top of what the PR changed ---------------------------------------------------------------------------

def on_main(w, title, *args, **files):
    w.git("switch", "-q", "main")
    w.git("pull", "-q", "origin", "main")
    w.commit(title, *args, **files)
    w.git("push", "-q", "origin", "main")
    w.git("switch", "-q", "second")


def test_a_copied_fix_that_was_taken_back_does_not_delete_mains(stack):
    """The copy is left out, main has it. Its revert would be the PR's only word on that file."""
    stack.commit("copy of the hotfix", hot="hotfix\n")
    stack.git("revert", "--no-edit", "HEAD")
    stack.pr(2, "second")
    on_main(stack, "hotfix (#97)", hot="hotfix\n")
    refuses(stack, "hot", "come on top")


# --- a base that main took back ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("how", ["git revert", "by hand", "and then changed"])
def test_a_base_reverted_on_main_is_not_left_out_silently(stack, how):
    stack.git("reset", "-q", "--hard", "first")
    stack.commit("c1", c="c\n")
    stack.pr(2, "second")
    stack.git("switch", "-q", "main")
    stack.git("pull", "-q", "origin", "main")
    stack.git("revert", "--no-edit", "HEAD")
    if how == "by hand":
        stack.commit("take it out again", "--amend")
    if how == "and then changed":
        stack.commit("another way (#98)", shared=stack.line(3, "three, another way"))
    stack.git("push", "-q", "origin", "main")
    stack.git("switch", "-q", "second")
    refuses(stack, "#1", "reverted", "--after " + stack.sha("first")[:12])
    assert do(2, "--after", stack.sha("first"))[0] == 0 and stack.own("second") == ["c1"]


def test_a_base_reverted_and_put_back_is_merged(stack):
    stack.git("switch", "-q", "main")
    stack.git("pull", "-q", "origin", "main")
    stack.git("revert", "--no-edit", "HEAD")
    stack.git("revert", "--no-edit", "HEAD")
    stack.git("push", "-q", "origin", "main")
    stack.git("switch", "-q", "second")
    assert do()[0] == 0 and stack.own("second") == ["c1", "c2"]


# --- what a hook or an alias sets ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("conflict", [False, True])
@pytest.mark.parametrize("names", [["GIT_DIR"], ["GIT_DIR", "GIT_WORK_TREE"], ["GIT_INDEX_FILE"], ["GIT_DIR", "GIT_COMMON_DIR", "GIT_PREFIX"]])
def test_gits_own_variables_do_not_send_the_replay_into_this_folder(stack, names, conflict):
    if conflict:
        on_main(stack, "same line (#97)", shared=stack.line(3, "three, somebody"))
    values = {"GIT_DIR": stack.clone / ".git", "GIT_COMMON_DIR": stack.clone / ".git", "GIT_WORK_TREE": stack.clone,
              "GIT_INDEX_FILE": stack.clone / ".git" / "index", "GIT_PREFIX": ""}
    old, reflog = stack.sha(), stack.git("reflog")
    with pytest.MonkeyPatch.context() as m:
        for name in names:
            m.setenv(name, str(values[name]))
        code, out = do()
        assert all(os.environ[name] == str(values[name]) for name in names)
    assert stack.git("branch", "--show-current") == "second" and stack.git("status", "--porcelain") == ""
    if conflict:
        assert code == 1 and "conflicts" in out and stack.sha() == old and stack.git("reflog") == reflog
    else:
        assert code == 0 and stack.sha() == stack.at("second") and stack.own("second") == ["c1", "c2"]
