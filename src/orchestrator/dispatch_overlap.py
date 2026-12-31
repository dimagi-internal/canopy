"""What GitHub says others are doing, or did today, on what a dispatch's brief is about.

`canopy agent dispatch` asks this before it writes a card or starts a turn. Two answers:

- **strong**: a pull request, open or merged in the last day, that looks like the same work. The dispatch stops and
  says which, and why (`same_work_refusal`).
- **others**: the other open pull requests in that repo and the files they change. Never stops anything; it is
  printed, and goes into the brief (`others_note`).

What counts as strong was tuned on past pull requests of canopy and canopy-web. A shared file on its own says a lot
about an OPEN pull request (the two will meet at merge) and next to nothing about a merged one: in a busy repo most
files were changed by something unrelated today. So a merged one also has to share words of its title with the brief.

Reads only, REST only, through `gh` so it uses whatever login the session has, all inside one deadline (`BUDGET_S`).
What cannot be read stops nothing.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import subprocess
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import NamedTuple

#: The most time all of it may add to a dispatch, in seconds.
BUDGET_S = 5.0
MERGED_HOURS = 24
#: An open pull request older than this stops nothing on a shared file alone. Nine in ten are merged within 4 hours;
#: one that has been open for days would stop every dispatch near its files.
FRESH_HOURS = 48
MAX_REPOS = 3
#: An open pull request nobody touched for this long is not what others are changing now.
NOTE_DAYS = 7
#: The most pull requests whose files are read, per repo.
MAX_OPEN, MAX_MERGED = 12, 6
MAX_LINES = 5

# --- what the brief is about ---

_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
_LINK = re.compile(rf"github\.com/({_NAME})/({_NAME}?)(?:\.git)?(?:/(?:pull|issues)/(\d+))?(?![A-Za-z0-9-])", re.I)
_REF = re.compile(rf"(?<![\w./-])({_NAME})/({_NAME})#(\d+)\b")
_SHORT_REF = re.compile(rf"(?<![\w./-])({_NAME})#(\d+)\b")
_NUMBER = re.compile(r"(?<![\w&/#])#(\d+)\b|\b(?:PRs?|pull requests?|issues?)\s+(?:(?:no\.?|number)\s*)?"
                     r"((?:#?\d+\b(?:\s*(?:,|and|&|or)\s*(?=#?\d))*)+)", re.I)
_FINDING = re.compile(r"\bfindings?\s+(?:(?:no\.?|number|id)\s*)?((?:#?\d{3,}\b(?:\s*(?:,|and|&)\s*)*)+)", re.I)
_CLOSES = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?):?\s+(?:[\w.-]+/[\w.-]+)?#(\d+)\b", re.I)
_FILE = re.compile(r"(?<![\w@])(?:[\w.@+-]+/)*[\w.@+-]*\w\.(?:py|pyi|tsx?|jsx?|mjs|cjs|sh|md|ya?ml|json|toml|html?|css|scss|"
                   r"sql|go|rs|rb|java|kt|swift|tf|cfg|ini|txt)(?![\w/]|\.\w)"
                   r"|(?<![\w@/.-])(?:[\w-]+/)*(?:bin|scripts|hooks)/(?:[\w-]+/)*[\w-]+(?![\w/]|\.\w)")
#: A name from code: snake_case or a long option anywhere, camelCase only between backticks.
_SYMBOL = re.compile(r"(?<![\w./-])(?:_*[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+|--[a-z][a-z0-9]*(?:-[a-z0-9]+)+)(?![\w/-]|\.\w)")
_TICKED = re.compile(r"`([A-Za-z_]\w*?[a-z]\w*?[A-Z]\w*)(?:\(\))?`")
#: Options half the commands have: sharing one says nothing.
_COMMON_SYMBOLS = {"--json-output", "--dry-run", "--no-task", "--prompt-file"}

#: Files that change with nearly everything, or that a tool writes: two changes to one of these say nothing.
_EVERYBODYS = re.compile(
    r"(?:^|/)(?:CLAUDE|AGENTS|README|CHANGELOG|INDEX|TIERS|GLOSSARY|modules)\.md$|(?:^|/)index\.md$"
    r"|(?:^|/)(?:generated|routeTree\.gen)\.tsx?$|\.lock$|(?:^|/)(?:package(?:-lock)?|plugin|marketplace)\.json$"
    r"|(?:^|/)(?:pyproject\.toml|pnpm-lock\.yaml|max_migration\.txt|VERSION(?:\.txt)?|requirements[\w-]*\.txt)$"
    r"|(?:^|/)(?:snapshots?|__snapshots__|fixtures)/|(?:^|/)rails_swept[/.]", re.I)
#: A name many folders have: it says which file only with its folder.
_SHARED_NAMES = {"__init__.py", "admin.py", "api.py", "apps.py", "base.py", "cli.py", "conftest.py", "index.html",
                 "index.ts", "index.tsx", "main.py", "models.py", "schemas.py", "services.py", "settings.py", "skill.md",
                 "tasks.py", "tests.py", "types.ts", "urls.py", "utils.py", "views.py", "persona.md", "config.json"}

_STOP = set("""a about after again all also an and any are as at be been before but by can cannot could did do does each
every first for from get gets give given gives go goes had has have how if in instead into is it its itself just keep
last like made make makes may more most must need needs new no not nothing now of on once one only or other our out own
part per please read run runs same say says see should show shows so some still such take takes tell tells told than that
the their them then there these they this those through time to too two up use used uses using very was way were what
when where which while who whose why will with without would yes you your
add added adding bug change changed changes check checks code error fail failed fails failing file files fix fixed fixes
line lines main merge merged open pull request requests pr prs repo branch test tests work works working problem
agent agents canopy person people session sessions turn turns""".split())
_WORD = re.compile(r"[a-z][a-z0-9]{2,}")


_NOT_OWNERS = {"apps", "enterprises", "features", "login", "marketplace", "notifications", "orgs", "settings",
               "sponsors", "topics", "users"}


class Brief(NamedTuple):
    refs: tuple          # ((owner, repo, number or 0), ...) said in full
    short: tuple         # ((repo, number), ...) for canopy-web#12
    numbers: frozenset   # every #12 and "PR 12" that names no repo
    findings: frozenset
    files: tuple
    symbols: frozenset
    words: frozenset
    text: str


def _stem(word: str) -> str:
    for end in ("ing", "ies", "ied", "ed", "es", "s", "e"):
        if word.endswith(end) and len(word) - len(end) >= 4:
            return word[:-len(end)]
    return word


def _words(text: str) -> set:
    return {_stem(w) for w in _WORD.findall((text or "").lower()) if w not in _STOP}


def _findings(text: str) -> set:
    return {n for m in _FINDING.finditer(text or "") for n in re.findall(r"\d+", m.group(1))}


def _symbols(text: str) -> set:
    found = {m.group(0) for m in _SYMBOL.finditer(text or "")} | {m.group(1) for m in _TICKED.finditer(text or "")}
    return {s for s in found if len(s) >= 6} - _COMMON_SYMBOLS


def _counts(path: str) -> bool:
    """Whether changing `path` says what a change is about."""
    return not _EVERYBODYS.search(path) and not re.match(r"docs/.*\.md$", path)


def read_brief(text: str) -> Brief:
    text = text or ""
    refs = [(m[1], m[2], int(m[3] or 0)) for m in _LINK.finditer(text) if m[1].lower() not in _NOT_OWNERS]
    refs += [(m[1], m[2], int(m[3])) for m in _REF.finditer(text)]
    numbers = {int(n) for m in _NUMBER.finditer(text) for n in re.findall(r"\d+", m[0])}
    short = tuple((m[1], int(m[2])) for m in _SHORT_REF.finditer(text))
    files = [f.removeprefix("./") for f in dict.fromkeys(m.group(0) for m in _FILE.finditer(re.sub(r"https?://\S+/blob/[^/\s]+/", " ", text)))]
    files = [f for f in files if _counts(f) and f.lower() not in _SHARED_NAMES]
    # The words of a file's name are the file again, not a second sign.
    prose = _FILE.sub(" ", re.sub(r"https?://\S+", " ", text))
    return Brief(tuple(dict.fromkeys(refs)), short, frozenset(numbers), frozenset(_findings(text)), tuple(files),
                 frozenset(_symbols(text)), frozenset(_words(prose)), text)


def numbers_in(brief: Brief, repo: str) -> set:
    """The issue and pull request numbers the brief may mean in `repo` (owner/name)."""
    owner, _, name = repo.lower().partition("/")
    return (set(brief.numbers) | {n for r, n in brief.short if r.lower() == name}
            | {n for o, r, n in brief.refs if n and (o.lower(), r.lower()) == (owner, name)})


def names_pr(brief: Brief, repo: str, pr: dict) -> bool:
    """Whether the brief itself names `pr`, by number, link or branch: work on it, or a follow-up to it."""
    branch = (pr.get("head") or {}).get("ref") or ""
    return pr.get("number") in numbers_in(brief, repo) or len(branch) >= 8 and branch in brief.text


def same_file(named: str, path: str) -> bool:
    return path == named or path.endswith("/" + named) or named.endswith("/" + path)


# --- comparing ---

def shared_words(brief: Brief, title: str, seen: Counter, among: int) -> set:
    """The words of `title` in the brief that few of the repo's other titles have."""
    rare = max(3, among * 0.06)
    return {w for w in _words(title) & brief.words if seen[w] <= rare}


def _path_words(paths) -> set:
    """The words in the names of `paths`: a title that has them names the file again, which is no second sign."""
    return _words(re.sub(r"([a-z])([A-Z])", r"\1 \2", " ".join(paths)).replace("_", " "))


def why_same(brief: Brief, repo: str, pr: dict, files: list, words: set, *, now: "dt.datetime | None" = None) -> str:
    """Why `pr` looks like the work of the brief, '' when it does not."""
    title, body = pr.get("title") or "", pr.get("body") or ""
    if both := brief.findings & _findings(f"{title}\n{body}"):
        return f"both name finding {', '.join(sorted(both))}"
    issues = {int(n) for n in _CLOSES.findall(f"{title}\n{body}")}
    if both := numbers_in(brief, repo) & issues:
        return f"it closes #{min(both)}, which the brief names"
    if both := brief.symbols & (_symbols(title) | set(re.findall(r"[\w-]+", title))):
        return f"its title names {', '.join(sorted(both))}"
    shared = [p for p in files if _counts(p) and any(same_file(n, p) for n in brief.files)]
    if shared and not pr.get("merged_at") and _age_h(pr.get("created_at"), now) <= FRESH_HOURS:
        return f"it changes {_few(shared)}, which the brief names"
    words = words - _path_words(shared)
    if shared and len(words) >= 2:
        said = [w for w in dict.fromkeys(_WORD.findall(title.lower())) if w not in _STOP and _stem(w) in words]
        return f"it changed {_few(shared)}, and its title is about the same ({', '.join(said)})"
    return ""


def _age_h(stamp, now: "dt.datetime | None" = None) -> float:
    """Hours since `stamp`; one that cannot be read is long ago."""
    try:
        then = dt.datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        return ((now or dt.datetime.now(dt.timezone.utc)) - then).total_seconds() / 3600
    except (TypeError, ValueError):
        return float("inf")


def _few(items: list, n: int = 3) -> str:
    return ", ".join(items[:n]) + (f" and {len(items) - n} more" if len(items) > n else "")


# --- asking GitHub ---

class Found(NamedTuple):
    strong: list          # [{repo, number, title, url, state, when, why}]
    others: list          # [{repo, number, title, url, files}]
    problem: str = ""     # what could not be read, one line


NOTHING = Found([], [])


class GithubUnread(Exception):
    """GitHub did not answer a read; the text says how."""


def gh_get(path: str, timeout: float):
    """One REST read through `gh`. None when this login has no such thing (404)."""
    if timeout <= 0:
        raise GithubUnread("it took too long")
    try:
        r = subprocess.run(["gh", "api", path], capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise GithubUnread("it took too long") from None
    except OSError:
        raise GithubUnread("no gh here") from None
    if r.returncode:
        if "HTTP 404" in r.stderr:
            return None
        raise GithubUnread((r.stderr.strip().splitlines() or ["gh failed"])[-1][:120])
    try:
        return json.loads(r.stdout)
    except ValueError:
        raise GithubUnread("an answer that is not JSON") from None


def worth_asking(brief: Brief) -> bool:
    """Whether the brief says anything a repository could be known or compared by."""
    return bool(brief.refs or brief.short or brief.files or brief.findings or brief.symbols
                or re.search(r"\brepo(?:s|sitory|sitories)?\b|\b[a-z][a-z0-9]*-[a-z]", brief.text, re.I))


def _named_repos(brief: Brief, known: list) -> list:
    """Which of the repos `known` the brief names, those it is plainly about first. A one-word name ("canopy") is
    also a product's or an agent's, so it counts only beside "repo", between backticks, or in a brief that names a file or a
    finding."""
    sure, maybe = [], []
    for name in known:
        n = re.escape(name)
        if not re.search(rf"(?<![\w.-]){n}(?![\w-]|\.\w)", brief.text, re.I):
            continue
        plain = "-" in name or re.search(rf"(?:\brepo(?:sitory)?:?\s+|[\w-]/|`){n}(?![\w-])|(?<![\w-]){n}(?:`|#\d|\s+repo)",
                                         brief.text, re.I)
        (sure if plain else maybe).append(name)
    return sure + (maybe if brief.files or brief.findings else [])


def repos_of(brief: Brief, own_repo, get) -> list:
    """The owner/name of each repo the brief is about, [] when it cannot be told. `own_repo()` gives the target
    agent's own, or "owner/" when only the organisation is known; it is the answer only for a brief that names a file
    or a finding and no repo."""
    said = list(dict.fromkeys(f"{o}/{r}" for o, r, _ in brief.refs))
    if said:
        return said[:MAX_REPOS]
    own = own_repo()
    if not own:
        return []
    owner, _, name = own.partition("/")
    rows = get(f"orgs/{owner}/repos?per_page=100&sort=pushed") or []
    named = _named_repos(brief, [r["name"] for r in rows if isinstance(r, dict) and r.get("name")])
    if not named and name and (brief.files or brief.findings):
        return [own]
    return [f"{owner}/{n}" for n in named][:MAX_REPOS]


def _line(text, limit: int = 100) -> str:
    text = " ".join("".join(c if c.isprintable() else " " for c in str(text or "")).split())
    return text if len(text) <= limit else text[:limit - 1] + "\u2026"


#: They bump versions of what every change uses.
_BOTS = ("dependabot[bot]", "renovate[bot]")


def _is_ours(pr: dict, repo: str) -> bool:
    """Opened from a branch of the repo itself. On a public repo anyone can open one from a copy: a stranger's must
    neither stop a dispatch nor put words in a brief."""
    return str(((pr.get("head") or {}).get("repo") or {}).get("full_name") or "").lower() == repo.lower()


def look(text: str, own_repo=lambda: "", *, get=None, budget: float = BUDGET_S) -> Found:
    """What is open, or was merged today, on what the brief `text` is about. Never raises, never takes longer than
    about `budget` seconds."""
    from orchestrator import trial

    brief = read_brief(text)
    if not worth_asking(brief) or get is None and trial.mode() == "offline":
        return NOTHING
    until = time.monotonic() + budget
    problems: list = []

    def ask(path: str):
        try:
            return (get or gh_get)(path, until - time.monotonic())
        except GithubUnread as e:
            problems.append(str(e))
            return None

    box: list = []

    def work():
        try:
            box.append(_look(brief, own_repo, ask))
        except Exception as e:  # noqa: BLE001 — a look at GitHub is never worth failing a dispatch over
            problems.append(type(e).__name__)
    # A thread, because the canopy-web read inside `own_repo` has its own, longer, timeout.
    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(budget + 0.3)
    strong, others = box[0] if box else ([], [])
    problem = problems[0] if problems else "" if box else "it took too long"
    return Found(strong, others, problem)


def _look(brief: Brief, own_repo, ask) -> tuple:
    strong, others = [], []
    now = dt.datetime.now(dt.timezone.utc)
    repos = repos_of(brief, own_repo, ask)
    if not repos:
        return strong, others
    with ThreadPoolExecutor(8) as pool:
        lists = {repo: (pool.submit(ask, f"repos/{repo}/pulls?state=open&per_page=100"),
                        pool.submit(ask, f"repos/{repo}/pulls?state=closed&sort=updated&direction=desc&per_page=100"))
                 for repo in repos}
        jobs = []
        for repo, (a, b) in lists.items():
            opened = [p for p in a.result() or [] if _is_ours(p, repo) and (p.get("user") or {}).get("login") not in _BOTS]
            closed = [p for p in b.result() or [] if p.get("merged_at")]
            seen = Counter(w for p in closed for w in _words(p.get("title")))
            for p in opened[:MAX_OPEN]:
                jobs.append((repo, p, shared_words(brief, p.get("title"), seen, len(closed)), True))
            today = [(p, shared_words(brief, p.get("title"), seen, len(closed)))
                     for p in closed if _age_h(p["merged_at"], now) <= MERGED_HOURS]
            # Its files matter only when its title says something too (`why_same`), so only those are read.
            near = sorted((x for x in today if brief.files and len(x[1]) >= 2), key=lambda x: -len(x[1]))[:MAX_MERGED]
            read = {p["number"] for p, _ in near}
            jobs += [(repo, p, w, p["number"] in read) for p, w in today]
        files = [pool.submit(ask, f"repos/{repo}/pulls/{p['number']}/files?per_page=100") if read else None
                 for repo, p, _, read in jobs]
        for (repo, p, words, _), got in zip(jobs, files):
            paths = [f.get("filename") or "" for f in (got.result() or [] if got else [])]
            row = {"repo": repo, "number": p["number"], "title": _line(p.get("title")), "url": p.get("html_url") or ""}
            why = "" if names_pr(brief, repo, p) else why_same(brief, repo, p, paths, words, now=now)
            if why:
                strong.append({**row, "state": "merged" if p.get("merged_at") else "open",
                               "when": p.get("merged_at") or p.get("created_at") or "", "why": _line(why, 300)})
            elif (not p.get("merged_at") and _age_h(p.get("updated_at"), now) <= NOTE_DAYS * 24):
                others.append({**row, "files": [_line(x, 120) for x in paths if _counts(x)] or [_line(x, 120) for x in paths]})
    return strong, others


# --- what is said ---

def _ago(stamp: str) -> str:
    h = _age_h(stamp)
    return "" if h == float("inf") else f"{max(1, round(h * 60))} min ago" if h < 1 else f"{round(h)} h ago" if h < 48 else f"{round(h / 24)} days ago"


def same_work_refusal(strong: list) -> str:
    """Said before anything is written, when the work of the brief looks started or done."""
    lines = []
    for r in strong[:MAX_LINES]:
        lines += [f"  {r['repo']}#{r['number']} ({r['state'] if r['state'] == 'merged' else 'open since'} {_ago(r['when'])}): "
                  f"{r['title']}", f"    {r['why']}. {r['url']}"]
    if len(strong) > MAX_LINES:
        lines.append(f"  and {len(strong) - MAX_LINES} more")
    first = strong[0]
    return ("this may be done already, or being done by somebody else:\n" + "\n".join(lines)
            + "\nRead it (its description and its files), then choose:\n"
              "- It does what your brief asks: send nothing.\n"
              f"- Your brief is work on it, or comes after it: name it in the brief ({first['repo']}#{first['number']}) "
              "and send again.\n"
              "- It is other work: send again with --prs-seen.\n"
              "Nothing was dispatched.")


def others_lines(found: Found) -> list:
    """The other open pull requests and their files, a line each. Written "PR 12 in owner/repo" and with no link:
    canopy-web reads a link or owner/repo#12 in a brief as what the brief is about."""
    rows = [{**r, "files": []} for r in found.strong] + found.others
    out = [f"- PR {r['number']} in {r['repo']} ({r.get('state') or 'open'}): {r['title']}"
           + (f" [{_few(r['files'])}]" if r["files"] else "") for r in rows[:MAX_LINES]]
    return out + ([f"- and {len(rows) - MAX_LINES} more"] if len(rows) > MAX_LINES else [])


def with_others(prompt: str, found: Found) -> str:
    """The brief, and what others are changing below it. An empty brief (a board drain) stays empty."""
    lines = others_lines(found)
    if not lines or not (prompt or "").strip():
        return prompt
    return (f"{prompt.rstrip()}\n\nFor your information, added by canopy and not part of the request: other pull requests "
            "in the same repo when this was sent. Look at one before you change the same files.\n" + "\n".join(lines))
