"""`canopy queue restack <pr>`: move a pull request off another it was built on, once that one is merged.

A merge queue squashes, so main gets the first PR's work as one new commit while the follow-up still carries the old
ones and conflicts with it. This finds which commits are the follow-up's own, puts only those on the base branch, checks
that they still change the same lines and that nothing else the PR changes went missing, and pushes.

Every doubt is a refusal with nothing changed. The commits are replayed in a worktree of their own, so there is nothing
to undo in the caller's folder; that one moves last, after the push. What is about to be pushed is noted in
`refs/canopy/restack-{old,new}/<branch>` first, so a run cut off in between is finished by the next one.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
from urllib.parse import quote

from orchestrator import wait_cli
from orchestrator.wait_cli import Unreadable, gh_json

_FACTS_QUERY = ("query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){pullRequest(number:$number)"
                "{state isCrossRepository baseRefName headRefName headRefOid headRepository{nameWithOwner} "
                "baseRepository{nameWithOwner defaultBranchRef{name}}}}}")
#: A merged PR: where it went, and what its branch held before each forced push.
_MERGED_QUERY = ("query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){pullRequest(number:$number)"
                 "{baseRefName headRefOid mergeCommit{oid} timelineItems(itemTypes:[HEAD_REF_FORCE_PUSHED_EVENT],last:100)"
                 "{nodes{...on HeadRefForcePushedEvent{beforeCommit{oid}}}}}}}")
#: How a squash-merged PR is named on the base branch.
_SQUASH_TITLE = re.compile(r"\(#(\d+)\)\s*$", re.M)
_UNDER_WAY = ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD")
#: The replay runs no hook of the repo, fetches no large files and reuses no recorded resolution.
_QUIET = ("-c", "core.hooksPath=/dev/null", "-c", "rerere.enabled=false")


class Refused(Exception):
    """The PR is not moved and nothing has changed; the message says why."""


class BaseNotSet(Exception):
    """Moved and pushed, and GitHub did not take the new base."""


class NotYet(Exception):
    """GitHub still shows the PR as it was before the last push."""


class _Git:
    """git in one folder. A failure is a refusal, unless it is asked for."""

    def __init__(self, folder: str, **env: str):
        self.folder, self.env = folder, env

    def run(self, *args: str, timeout: float = 180) -> subprocess.CompletedProcess:
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_EDITOR": "true", "LC_ALL": "C", **self.env}
        try:
            r = subprocess.run(["git", *args], cwd=self.folder, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return subprocess.CompletedProcess(args, 124, "", str(exc))
        # Not `text=True`, which makes \r\n into \n: a change of line ends is a change.
        r.stdout, r.stderr = (out.decode("utf-8", "surrogateescape") for out in (r.stdout, r.stderr))
        return r

    def whole(self, *args: str) -> str:
        r = self.run(*args)
        if r.returncode:
            raise Refused(f"`git {' '.join(args[:3])}` failed: {_said(r)}")
        return r.stdout

    def __call__(self, *args: str) -> str:
        return self.whole(*args).strip()

    def lines(self, *args: str) -> list[str]:
        return self(*args).splitlines()

    def has(self, *args: str) -> bool:
        return self.run(*args).returncode == 0

    def sha(self, ref: str) -> str:
        return self.run("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").stdout.strip()

    def within(self, old: str, new: str) -> bool:
        """Is ``old`` an ancestor of ``new``, or the same?"""
        return self.has("merge-base", "--is-ancestor", old, new)

    def on_remote(self, remote: str, *refs: str) -> dict[str, str]:
        """{ref: commit} for those of ``refs`` the remote has."""
        r = self.run("ls-remote", remote, *refs)
        if r.returncode:
            raise Unreadable(f"`git ls-remote {remote}`: {_said(r)}")
        return {ref: sha for sha, ref in (line.split("\t") for line in r.stdout.splitlines()) if ref in refs}

    def fetch(self, remote: str, *shas: str) -> bool:
        """Get these commits, touching no ref."""
        lacking = [s for s in shas if not self.sha(s)]
        return not lacking or self.has("fetch", "--quiet", "--no-tags", "--no-write-fetch-head", remote, *lacking)


def _said(r: subprocess.CompletedProcess) -> str:
    return (r.stderr or r.stdout).strip()[-400:] or f"exit {r.returncode}"


def _few(items: list, show: int = 5) -> str:
    return ", ".join(items[:show]) + (f" and {len(items) - show} more" if len(items) > show else "")


def restack(number: int, repo: str = "", after: str = "") -> str:
    """Do it; what was done, as text. Raises `Refused`, `NotYet` or `Unreadable`, and then the PR is as it was."""
    top = _Git(".").run("rev-parse", "--show-toplevel").stdout.strip()
    if not top:
        raise Refused("this folder is not a checkout of its repo. Run this in one")
    return _Move(_Git(top), number, repo).run(after)


class _Move:
    def __init__(self, git: _Git, number: int, repo: str):
        self.git, self.number, self.asked_repo = git, number, repo
        pr = self.pr = wait_cli._pull_request(_FACTS_QUERY, number, repo)
        if not pr:
            raise Unreadable(f"PR #{number} not found")
        if pr["state"] != "OPEN":
            raise Refused(f"it is {pr['state'].lower()}, not open")
        if pr["isCrossRepository"]:
            raise Refused("its branch is in a fork, which is somebody else's to push to")
        self.repo, self.branch, self.base = pr["baseRepository"]["nameWithOwner"], pr["headRefName"], pr["baseRefName"]
        self.default = pr["baseRepository"]["defaultBranchRef"]["name"]
        if self.branch in (self.default, "main", "master"):
            raise Refused(f"its branch is `{self.branch}`, which this never pushes to")
        self.remote = wait_cli._remote_of(pr)
        if not self.remote:
            raise Refused(f"this folder is not a checkout of {self.repo}. Run this in one")
        #: Merged PRs found under this one: {number: what GitHub says of it}.
        self.merged: dict[int, dict] = {}
        #: A merge driver of the user's can keep one side and say nothing, which looks like "has it all". Without it: a conflict.
        drivers = git.run("config", "--name-only", "--get-regexp", r"^merge\..*\.driver$").stdout.splitlines()
        self.quiet = (*_QUIET, *(a for name in drivers for a in ("-c", f"{name}=false")))

    # --- the whole of it ---

    def run(self, after: str) -> str:
        self._folder_is_quiet()
        onto_name, base_pr = self._onto()
        refs = [f"refs/heads/{self.branch}", f"refs/heads/{onto_name}"]
        there = self.git.on_remote(self.remote, *refs)
        if missing := [r for r in refs if r not in there]:
            raise Refused(f"{missing[0]} is not on {self.remote}")
        self.head, self.onto, self.onto_name = there[refs[0]], there[refs[1]], onto_name
        if not self.git.fetch(self.remote, self.head, self.onto):
            raise Unreadable(f"{self.branch} and {onto_name} could not be fetched from {self.remote}")
        finished = self._finish_an_earlier_run()
        self._nobodys_commits_are_lost()
        if self.pr["headRefOid"] != self.head:
            raise NotYet(f"GitHub still shows {self.pr['headRefOid'][:9]}, and the branch is at {self.head[:9]}")
        if base_pr:
            self._read_merged(base_pr)
        below = self._told(after) if after else self._below()
        retarget = onto_name != self.base
        if not below:
            if not (retarget or finished):
                raise Refused("none of its commits came from a PR that is merged, as far as GitHub and git show, so there is nothing to "
                              f"leave out. If some did, name the last one that is not its own: {self._command()} --after <commit>")
            text = [*([finished] if finished else []), "its own commits are where they belong: none had to move"]
            return self._done(text, retarget)
        mine = self._mine()
        own = [c for c in mine if c not in below]
        if not any(len(self._parents(c)) < 2 for c in own):
            raise Refused("it has no commit of its own: all of them came with what is merged. Close it, or push its work first")
        last = [c for c in mine if c in below][-1]
        with self._worktree() as tree:
            new, moved, dropped = self._replay(tree, own, last)
            self._nothing_is_lost(tree, new, after)
            self._folder_can_follow(new)
            self._push(tree, new)
        text = [f"PR #{self.number}: {len(moved)} commit{'s' * (len(moved) != 1)} of its own moved onto {onto_name} and pushed "
                f"({self.branch}: {self.head[:9]} -> {new[:9]}); each changes the same lines as before",
                *(f"  {self._title(c)}" for c in moved),
                f"left out, {'as you said' if after else 'merged with ' + self._named(self.merged)}:",
                *(f"  {self._title(c)}" for c in mine if c in below and len(self._parents(c)) < 2)]
        if dropped:
            text += [f"left out, because {onto_name} already has all they change:", *(f"  {self._title(c)}" for c in dropped)]
        text.append(f"undo: git push --force-with-lease={self.branch}:{new} {self.remote} {self.head}:refs/heads/{self.branch}")
        self._move_the_folder(self.head, new)
        return self._done(text, retarget)

    def _done(self, text: list[str], retarget: bool) -> str:
        if retarget and (said := self._set_base()):
            raise BaseNotSet("\n".join([*text, f"its base on GitHub is still `{self.base}`, which is merged: {said}. Run this again, or: "
                                        f"gh pr edit {self.number} --repo {self.repo} --base {self.onto_name}"]))
        if retarget:
            text.append(f"its base on GitHub was `{self.base}`, which is merged; it is {self.onto_name} now")
        return "\n".join([*text, self._next()])

    def _command(self) -> str:
        return f"canopy queue restack {self.number}{f' --repo {self.asked_repo}' if self.asked_repo else ''}"

    def _next(self) -> str:
        return f"Its checks start again. Next: canopy queue merge {self.number} --repo {self.repo}"

    def _named(self, numbers) -> str:
        return ", ".join(f"#{n}" for n in sorted(numbers))

    def _title(self, commit: str) -> str:
        return self.git("log", "-1", "--format=%h %s", commit)

    def _parents(self, commit: str) -> list[str]:
        return self.git("rev-list", "--parents", "-n", "1", commit).split()[1:]

    def _mine(self) -> list[str]:
        """Every commit of the PR that the base branch lacks, oldest first."""
        return self.git.lines("rev-list", "--reverse", "--topo-order", self.head, f"^{self.onto}")

    # --- the folder this runs in ---

    def _folder_is_quiet(self) -> None:
        for name in _UNDER_WAY:
            if (Path(self.git.folder) / self.git("rev-parse", "--git-path", name)).exists():
                raise Refused(f"a rebase, merge or cherry-pick is under way in this folder ({name}). Finish or abort it first")
        if changed := self.git.run("status", "--porcelain", "--untracked-files=no").stdout.splitlines():
            raise Refused(f"this folder has uncommitted changes: {_few([c[3:] for c in changed])}. Commit them first")
        if self.git("rev-parse", "--is-shallow-repository") == "true":
            raise Refused(f"this clone is shallow, so where the commits came from is cut off. First: git fetch --unshallow {self.remote}")
        where = ""
        for line in self.git.lines("worktree", "list", "--porcelain"):
            key, _, value = line.partition(" ")
            if key == "worktree":
                where = value
            if where == self.git.folder or not Path(where).is_dir():
                continue
            busy = key == "branch" and value == f"refs/heads/{self.branch}"
            if key == "detached":       # a worktree in the middle of a rebase is on no branch until that ends
                for state in _UNDER_WAY[:2]:
                    note = Path(where) / _Git(where)("rev-parse", "--git-path", f"{state}/head-name")
                    busy = busy or note.is_file() and note.read_text(encoding="utf-8").strip() == f"refs/heads/{self.branch}"
            if busy:
                raise Refused(f"`{self.branch}` is checked out in another worktree, which may have work going on. Run this there: {where}")

    def _here(self, commit: str) -> bool:
        """Is this folder at the PR's ``commit`` on no branch, or at it or behind on the PR's branch or one that tracks it?"""
        on, at = self.git.run("branch", "--show-current").stdout.strip(), self.git.sha("HEAD")
        if not on or not self.git.within(at, commit):
            return at == commit
        return on == self.branch or self.git.run("config", f"branch.{on}.merge").stdout.strip() == f"refs/heads/{self.branch}"

    def _nobodys_commits_are_lost(self) -> None:
        """The remote's branch is what is moved, so this clone may hold nothing of the PR that is not in it."""
        folder = wait_cli._folder({**self.pr, "headRefOid": self.head})
        held = [(f"`{self.branch}`", self.git.sha(f"refs/heads/{self.branch}"))]
        # A branch of another name that tracks this one may be the next change, pushed under its own name.
        if folder and not (folder[2] != self.branch and self.git.run("branch", "-r", "--contains", folder[0]).stdout.strip()):
            held.append((f"this folder's {folder[2]}", folder[0]))
        for name, sha in held:
            if not sha or self.git.within(sha, self.head):
                continue
            if self.git.within(self.head, sha):
                raise Refused(f"{name} has commits that were never pushed: {_few(self._titles(sha, self.head))}. Push them first: "
                              f"git push {self.remote} {sha[:9]}:refs/heads/{self.branch}")
            raise Refused(f"{name} ({sha[:9]}) and the branch on {self.remote} ({self.head[:9]}) each have commits the other lacks, "
                          f"and moving one would lose the other's. Only here: {_few(self._titles(sha, self.head))}; "
                          f"only there: {_few(self._titles(self.head, sha))}. Bring them together first")

    def _titles(self, has: str, lacks: str) -> list[str]:
        return self.git.lines("log", "--format=%h %s", f"{lacks}..{has}")

    def _folder_can_follow(self, new: str) -> None:
        """Before anything is pushed: would this folder's files move along without writing over an untracked one?"""
        if self._here(self.head):
            if own := self._in_the_way(new):
                raise Refused(f"this folder has files git does not track (ignored ones too) where {self.onto_name} has its own: "
                              f"{_few(own)}. Move them away first")
            self.git.run("update-index", "-q", "--refresh")
            r = self.git.run("read-tree", "-n", "-m", "-u", "HEAD", new)
            if r.returncode:
                raise Refused(f"this folder's files cannot follow: {_said(r)}. Move them away first")

    def _in_the_way(self, new: str) -> list[str]:
        """Untracked files where ``new`` adds one. `read-tree` stops at most of them, and writes over an ignored one."""
        added = self.git.whole("diff-tree", "-r", "-z", "--name-only", "--no-renames", "--diff-filter=A", "HEAD", new).split("\0")[:-1]
        there = set()
        for name in added:
            for path in (Path(name), *Path(name).parents[:-1]):
                at = Path(self.git.folder) / path
                if os.path.lexists(at) and (str(path) == name or at.is_symlink() or not at.is_dir()):
                    there.add(f":(literal){path}")
        return self.git.whole("ls-files", "--others", "-z", "--", *sorted(there)).split("\0")[:-1] if there else []

    def _move_the_folder(self, old: str, new: str) -> None:
        """This folder and the local branch, from the old commits to the pushed ones."""
        if self._here(old):
            self.git.run("update-index", "-q", "--refresh")
            self.git("read-tree", "-m", "-u", "HEAD", new)
            self.git("update-ref", "-m", "canopy queue restack", "HEAD", new)
        local = f"refs/heads/{self.branch}"
        if (sha := self.git.sha(local)) and sha != new:
            self.git("update-ref", "-m", "canopy queue restack", local, new, sha)
        self._forget()

    # --- which commits are not its own ---

    def _onto(self) -> tuple[str, int]:
        """(the branch to move onto, the merged PR whose branch this one still has as its base, or 0)."""
        if self.base == self.default:
            return self.base, 0
        owner = self.repo.split("/")[0]
        rows = gh_json(["api", f"repos/{self.repo}/pulls?head={owner}:{quote(self.base, safe='')}&state=all&per_page=100"])
        if not isinstance(rows, list):
            raise Unreadable(f"the PRs of `{self.base}`: {rows.get('message') or 'no answer'}")
        if still := [r["number"] for r in rows if r["state"] == "open"]:
            raise Refused(f"it is built on #{still[0]} (`{self.base}`), which is not merged yet. Run this once it is")
        for row in rows:
            if row.get("merged_at"):
                at = self.git.on_remote(self.remote, f"refs/heads/{self.base}").get(f"refs/heads/{self.base}")
                if at in (None, row["head"]["sha"]):
                    return row["base"]["ref"], row["number"]
                break       # it lived on after the merge: a branch in its own right
        return self.base, 0

    def _read_merged(self, number: int) -> None:
        if number not in self.merged:
            found = wait_cli._pull_request(_MERGED_QUERY, number, self.asked_repo)
            if not found:
                raise Unreadable(f"PR #{number} not found")
            if not self.git.fetch(self.remote, found["headRefOid"]):
                raise Unreadable(f"the last commit of #{number} could not be fetched")
            self.merged[number] = found

    def _told(self, after: str) -> set[str]:
        sha = self.git.sha(after)
        if not sha or not self.git.within(sha, self.head):
            raise Refused(f"--after {after}: not one of the commits of this PR")
        if self.git.within(sha, self.onto):
            raise Refused(f"--after {after}: {self.onto_name} has that commit already, so there is nothing to leave out")
        return set(self.git.lines("rev-list", sha, f"^{self.onto}"))

    def _below(self) -> set[str]:
        """The PR's commits that came with a merged one: GitHub's answer, and the same read from the merged PRs' own
        commits, which also finds an earlier version of one that was amended or rebased since. One that looks like theirs
        and holds something else is not taken for it: this PR may have put its own work in there."""
        mine = self._mine()
        if not mine:
            return set()
        plain = {c for c in mine if len(self._parents(c)) < 2}
        theirs: set[str] = set()
        changed: dict[str, int] = {}
        if below := wait_cli.merged_below(self.number, self.asked_repo):
            self._read_merged(below[0])
            theirs.add(below[1])
        heads = {**self._merged_since(mine), **{n: m["headRefOid"] for n, m in self.merged.items()}}
        if heads:
            known = self._written(*heads.values())
            written = {c: w for c, w in self._written(self.head).items() if c in plain}
            if set(known) & set(mine) or set(known.values()) & set(written.values()):
                for n, head in heads.items():
                    of_n = self._written(head)
                    hit = {c for c, w in written.items() if c in of_n or w in of_n.values()}
                    if hit:
                        self._read_merged(n)
                        same = {c for c in hit if c in of_n or self._held(n, c, written[c])}
                        theirs |= same
                        changed.update(dict.fromkeys(hit - same, n))
        self._landed()
        theirs |= self._all_in_main({c: n for c, n in changed.items() if c not in theirs})
        self._rewritten(plain - theirs)
        if not theirs:
            return set()
        below_all = set(self.git.lines("rev-list", *theirs, f"^{self.onto}"))
        if unclear := [c for c in mine if c in below_all & plain - theirs]:
            raise Refused(f"it is not clear whose these are: {_few([self._title(c) for c in unclear])}. They sit under commits that "
                          f"merged with {self._named(self.merged)}, and are not in it. {self._say_which()}")
        return below_all

    def _versions(self, n: int) -> list[str]:
        """The last commits of all that #n's branch held, the merged one first."""
        m = self.merged[n]
        found = [m["headRefOid"]]
        for event in (m.get("timelineItems") or {}).get("nodes") or []:
            before = ((event or {}).get("beforeCommit") or {}).get("oid") or ""
            if not before or not self.git.fetch(self.remote, before):
                raise Refused(f"#{n} was force-pushed before it merged, and what it held then cannot be read, so which commits are "
                              f"this PR's own is not known. {self._say_which()}")
            found.append(before)
        return found

    def _held(self, n: int, commit: str, written: tuple) -> bool:
        """Did #n ever hold this commit, or one like it with the very same content?"""
        once = self._written(*self._versions(n))
        return commit in once or any(w == written and _diff(self.git, c, 3) == _diff(self.git, commit, 3) for c, w in once.items())

    def _all_in_main(self, changed: dict[str, int]) -> set[str]:
        """These look like commits of merged PRs and have other content. Leaving one out is right only if main has all of it."""
        if changed:
            with self._worktree() as tree:
                if lost := [c for c in self._mine() if c in changed and self._lacks(tree, self.onto, c)]:
                    raise Refused(
                        f"these have the author, time and title of a commit that merged, and other content than in "
                        f"{self._named({changed[c] for c in lost})}: {_few([self._title(c) for c in lost])}. This PR's own work may be in "
                        f"there, and {self.onto_name} does not have all of it. To keep it, put the commit back as it was merged and make "
                        "the rest a commit of its own, push, and run this again. To leave it out with everything in it: "
                        f"{self._command()} --after {lost[-1][:12]}")
        return set(changed)

    def _say_which(self) -> str:
        return f"Name the last commit that is not this PR's own: {self._command()} --after <commit>"

    def _written(self, *heads: str) -> dict[str, tuple]:
        """{commit: who wrote it, when, and its title}: what amending and rebasing a commit keep."""
        rows = self.git.run("log", "--no-merges", "--format=%H%x00%ae%x00%at%x00%s", *heads, f"^{self.onto}").stdout.splitlines()
        return {row.split("\0")[0]: tuple(row.split("\0")[1:]) for row in rows}

    def _merged_since(self, mine: list[str]) -> dict[int, str]:
        """{PR: its last commit} for what merged into the base branch since this PR's oldest commit left it."""
        fork = self.git.run("merge-base", mine[0], self.onto).stdout.strip()
        titles = self.git("log", "--format=%s", f"{fork}..{self.onto}" if fork else self.onto)
        numbers = sorted({int(n) for n in _SQUASH_TITLE.findall(titles)} - {self.number})
        found: dict[int, str] = {}
        for i in range(0, len(numbers), 200):
            refs = self.git.on_remote(self.remote, *(f"refs/pull/{n}/head" for n in numbers[i:i + 200]))
            if not self.git.fetch(self.remote, *refs.values()):
                raise Unreadable("the commits of the PRs merged since could not be fetched")
            found.update({int(ref.split("/")[2]): sha for ref, sha in refs.items()})
        return found

    def _landed(self) -> None:
        """Merged is not enough: into the base branch, or into a PR that is."""
        def arrived(pr: dict, *into: str) -> bool:
            sha = (pr.get("mergeCommit") or {}).get("oid")
            return bool(sha) and self.git.fetch(self.remote, sha) and any(self.git.within(sha, i) for i in into)
        there = [m["headRefOid"] for m in self.merged.values() if arrived(m, self.onto)]
        for n, m in self.merged.items():
            if not arrived(m, self.onto, *there):
                raise Refused(f"#{n} was merged into `{m['baseRefName']}`, and {self.onto_name} does not have it yet")

    def _rewritten(self, kept: set[str]) -> None:
        """A commit the merged PR once had and dropped or squashed before it merged. Nothing says whether it is this PR's now."""
        for n, m in self.merged.items():
            # Written in the same second by the same person, under another title: amended, or not the same at all.
            when = {w[:2] for w in self._written(m["headRefOid"]).values()}
            if alike := [c for c, w in self._written(self.head).items() if c in kept and w[:2] in when]:
                raise Refused(f"these may be earlier versions of commits that merged with #{n} under another title: "
                              f"{_few([self._title(c) for c in alike])}. {self._say_which()}")
            for before in self._versions(n)[1:]:
                once = kept & set(self.git.lines("rev-list", before, f"^{self.onto}"))
                if once:
                    raise Refused(f"#{n} held these once and was force-pushed without them before it merged: "
                                  f"{_few([self._title(c) for c in once])}. Moving them along could bring back what #{n} took out. "
                                  f"{self._say_which()}")

    # --- the move ---

    @contextmanager
    def _worktree(self) -> Iterator[_Git]:
        """A checkout of the new base beside the caller's, gone afterwards whatever happens."""
        parent = tempfile.mkdtemp(prefix="canopy-restack-")
        tree = os.path.join(parent, "tree")
        try:
            self.git(*self.quiet, "worktree", "add", "--quiet", "--detach", "--no-checkout", tree, self.onto)
            _Git(tree, GIT_LFS_SKIP_SMUDGE="1")(*self.quiet, "reset", "--quiet", "--hard")
            yield _Git(tree, GIT_LFS_SKIP_SMUDGE="1")
        finally:
            self.git.run("worktree", "remove", "--force", tree)
            shutil.rmtree(parent, ignore_errors=True)
            self.git.run("worktree", "prune")

    def _replay(self, tree: _Git, own: list[str], last: str) -> tuple[str, list[str], list[str]]:
        """(the new last commit, what moved, what the base branch had already)."""
        merges = [c for c in own if len(self._parents(c)) > 1]
        for merge in merges:
            self._merge_holds_nothing(tree, merge)
        tree(*self.quiet, "checkout", "--quiet", "--detach", self.onto)
        by_hand = f"By hand: {wait_cli.rebase_by_hand(self.onto_name, last[:12])}"
        moved, dropped = [], []
        for commit in (c for c in own if c not in merges):
            before = tree.sha("HEAD")
            encoding = self.git("log", "-1", "--format=%e", commit) or "UTF-8"
            r = tree.run(*self.quiet, "-c", f"i18n.commitEncoding={encoding}", "cherry-pick", "--allow-empty", "--keep-redundant-commits",
                         "--allow-empty-message", "--cleanup=verbatim", commit)
            if r.returncode:
                files = tree.run("diff", "--name-only", "--diff-filter=U").stdout.splitlines()
                if not files:
                    raise Refused(f"`git cherry-pick` of {self._title(commit)} failed: {_said(r)}")
                raise Refused(f"{self._title(commit)} conflicts with {self.onto_name} in {_few(files, 20)}. Nothing was changed. {by_hand}")
            was, now = _changes(self.git, commit), _changes(tree, tree.sha("HEAD"))
            if was and not now:
                tree(*self.quiet, "reset", "--quiet", "--hard", before)
                dropped.append(commit)
                continue
            if was != now:
                files = sorted(f for f in was.keys() | now.keys() if was.get(f) != now.get(f))
                raise Refused(f"moved, {self._title(commit)} would not change the same lines as it does now, in {_few(files, 20)}: "
                              f"{self.onto_name} has changed there too. Nothing was changed. {by_hand}, and compare")
            moved.append(commit)
        if not moved:
            raise Refused(f"{self.onto_name} already has all its own commits change. Nothing was changed. Close it")
        new = tree.sha("HEAD")
        if not tree.within(self.onto, new) or int(tree("rev-list", "--count", f"{self.onto}..{new}")) != len(moved):
            raise Refused("the moved commits are not as many as they were. Nothing was changed")
        return new, moved, dropped

    def _lacks(self, tree: _Git, at: str, commit: str) -> list[str]:
        """The files in which ``at`` does not have all that ``commit`` changes: putting it on top would still do something."""
        tree(*self.quiet, "checkout", "--quiet", "--force", "--detach", at)
        r = tree.run(*self.quiet, "cherry-pick", "--no-commit", commit)
        files = tree.lines("diff-index", "--cached", "--name-only", "--ignore-submodules=none", "HEAD")
        tree(*self.quiet, "reset", "--quiet", "--hard")
        return files or ([_said(r)] if r.returncode else [])

    def _nothing_is_lost(self, tree: _Git, new: str, after: str) -> None:
        """Whatever was sorted how: all that the PR changes, as one commit on what it was built on, must be in ``new``.
        It was built on a version of the merged PR, or on an earlier commit of one, with as much of main as it has itself."""
        if after:
            bases = [self.git.sha(after)]
        else:
            heads = [v for n in self.merged for v in self._versions(n)]
            bases = [b for v in heads for b in (self.git.run("merge-base", self.head, v).stdout.strip(), v) if b]
        main = self.git("merge-base", self.head, self.onto)
        lost: list[list[str]] = []
        for base in dict.fromkeys(bases):
            tree(*self.quiet, "checkout", "--quiet", "--force", "--detach", base)
            if not tree.has(*self.quiet, "merge", "--quiet", "--no-ff", "--no-gpg-sign", "-m", "base", main):
                tree(*self.quiet, "reset", "--quiet", "--hard")
                continue
            whole = tree("commit-tree", f"{self.head}^{{tree}}", "-p", "HEAD", "-m", "all of it")
            lacks = self._lacks(tree, new, whole)
            if not lacks:
                return
            lost.append(lacks)
        where = f" in {_few(min(lost, key=len), 20)}" if lost else ""
        raise Refused(f"moved, something this PR changes would be lost or different{where}. Nothing was changed"
                      + ("" if after else f". If the wrong commits were taken for merged: {self._say_which()}"))

    def _merge_holds_nothing(self, tree: _Git, merge: str) -> None:
        """A merge commit is left out, which loses nothing when git makes the same one by itself."""
        parents = self._parents(merge)
        tree(*self.quiet, "checkout", "--quiet", "--force", "--detach", parents[0])
        made = len(parents) == 2 and tree.has(*self.quiet, "merge", "--quiet", "--no-ff", "--no-commit", parents[1])
        same = made and tree("write-tree") == tree("rev-parse", f"{merge}^{{tree}}")
        tree(*self.quiet, "reset", "--quiet", "--hard")
        if not same:
            raise Refused(f"its merge commit {self._title(merge)} was resolved by hand, and moving the commits would lose that. Nothing "
                          f"was changed. Merge {self.onto_name} in instead, and resolve what conflicts")

    def _refs(self) -> tuple[str, str]:
        return f"refs/canopy/restack-old/{self.branch}", f"refs/canopy/restack-new/{self.branch}"

    def _forget(self) -> None:
        for ref in self._refs():
            self.git.run("update-ref", "-d", ref)

    def _push(self, tree: _Git, new: str) -> None:
        """Only over the commit that was read. A push that was cut off may still have arrived, so the remote says."""
        for ref, sha in zip(self._refs(), (self.head, new)):
            self.git("update-ref", ref, sha)
        ref = f"refs/heads/{self.branch}"
        r = tree.run("push", "--no-follow-tags", f"--force-with-lease={ref}:{self.head}", self.remote, f"{new}:{ref}")
        if r.returncode == 0:
            return
        try:
            now = self.git.on_remote(self.remote, ref).get(ref)
        except Unreadable as exc:
            raise Unreadable(f"the push was cut off ({_said(r)}), and whether it arrived is not known. Nothing here was changed. "
                             f"Run this again, it goes on from there. {exc}") from exc
        if now == new:
            return
        self._forget()
        if now != self.head:
            raise Refused(f"somebody pushed to `{self.branch}` meanwhile (now {(now or 'gone')[:9]}), and that was not written over. "
                          "Nothing was changed. Run this again")
        raise Refused(f"the push was refused: {_said(r)}. Nothing was changed")

    def _finish_an_earlier_run(self) -> str:
        """A run that was cut off after its push: this clone is still at the old commits."""
        old, new = map(self.git.sha, self._refs())
        if not new or not old:
            return ""
        if new != self.head:
            self._forget()
            return ""
        at = {self.git.sha(f"refs/heads/{self.branch}") or old}
        if self._here(old):
            at.add(self.git.sha("HEAD"))
        if at != {old}:
            return ""           # it went on since; whether that loses anything is looked at next
        self._folder_can_follow(new)
        self._move_the_folder(old, new)
        return f"PR #{self.number} was moved and pushed by a run that was cut off: this clone is now at {new[:9]} too (it was at {old[:9]})"

    def _set_base(self) -> str:
        """Why GitHub did not take the new base, or ""."""
        try:
            doc = gh_json(["api", "-X", "PATCH", f"repos/{self.repo}/pulls/{self.number}", "-f", f"base={self.onto_name}"])
            if (doc.get("base") or {}).get("ref") == self.onto_name:
                return ""
            return str(doc.get("message") or "no answer")
        except Unreadable as exc:
            return str(exc)


def _diff(git: _Git, commit: str, around: int) -> dict[str, list[str]]:
    """{file: its diff, with so many lines around each change}, without where the lines are."""
    text = git.whole("diff-tree", "-p", f"-U{around}", "-r", "--root", "--no-commit-id", "--binary", "--no-renames", "--no-ext-diff",
                     "--no-textconv", "--no-color", commit)
    found: dict = {}
    lines: list = []
    for line in text.split("\n")[:-1]:
        if line.startswith("diff --git "):
            lines = found[line[len("diff --git "):]] = []
        elif not line.startswith(("@@ ", "index ")):
            lines.append(line)
    return found


def _changes(git: _Git, commit: str) -> dict[str, list[str]]:
    """{file: the lines the commit takes out and puts in}, without where they are or what is around them."""
    return {name: sorted(lines) for name, lines in _diff(git, commit, 0).items()}
