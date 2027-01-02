"""What others are doing, or did today, on what a dispatch's brief is about: pull requests on GitHub, and turns that
have none yet on canopy-web.

`canopy agent dispatch` asks this before it writes a card or starts a turn. Three answers:

- **strong**: a pull request, open or merged in the last day, or a turn still going, that looks like the same work.
  The dispatch stops and says which, and why (`same_work_refusal`).
- **near**: an open pull request, or a turn still going, on a file the brief names, for another reason as far as can
  be told. Said first, in the printed note and in the brief.
- **others**: the other open pull requests in that repo and the files they change.

What counts as strong was tuned on past pull requests of canopy and canopy-web. A shared file on its own is no sign
of the same work: in a busy repo most files were changed by something unrelated today. Something else has to fit
too: a finding, an issue, a name from code, or words few other titles have. A brief that changes nothing is never
stopped (`changes_nothing`).

Reads only, GitHub over REST through `gh` so it uses whatever login the session has, all inside one deadline
(`BUDGET_S`). What cannot be read stops nothing.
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
from urllib.parse import quote

#: The most time all of it may add to a dispatch, in seconds.
BUDGET_S = 5.0
MERGED_HOURS = 24
#: An open pull request older than this needs two shared words beside a shared file, not one. Nine in ten are merged within 4 hours;
#: one that has been open for days would stop every dispatch near its files.
FRESH_HOURS = 48
#: Beside the agent's own.
MAX_REPOS = 3
#: An open pull request nobody touched for this long is not what others are changing now.
NOTE_DAYS = 7
#: The most pull requests whose files are read, per repo.
MAX_OPEN, MAX_MERGED = 12, 6
MAX_LINES = 5
#: Of the pull requests merged today on a file the brief names, in other words than its own: how many are said, and for how
#: many files GitHub is asked.
MAX_CHANGED, MAX_ASKED = 2, 3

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
#: Words that half the titles could have, whatever they are about: next to an unusual one they count, alone never.
_EVERYDAY = set("""able account action already always answer answered anybody anyone app apps ask asked asks away back bad because become
board both brief build call called cannot card cards chat command commands copy correct count create created data date
day days delete deploy detail different docs done down during else end ends entry even everybody everyone example exist
extra fact fault feature field final find finds finished full good half hand happen head help here high hold hour hours
idea info inside issue item items job jobs key kind know known late later leave left less let lets limit link links
list listed lists live local log login logs long look looks lost low machine mail many matter mean means message
messages minute minutes missing move much name named names never next nobody none note notes number numbers old
option order others otherwise output owned owner owners owns page pages passes past path place plain point post print
problem prompt put question quick rather reach read reader reading reads ready real really reason record refuse refused
remove report result results return right row rows rule rules runner runners running safe save saved scope second seen
send sends sent server set sets short side since single small somebody something soon sort spec start started starts
state status stay stays step still stop stopped stops store system table task tasks team text thing things think third
today together tool tools top total try turned type under unread until update updated user users valid value values
version view wait want wanted week whether whole word words write writes written wrong wrote""".split())
_WORD = re.compile(r"[a-z][a-z0-9]{2,}")


_NOT_OWNERS = {"apps", "enterprises", "features", "login", "marketplace", "notifications", "orgs", "settings",
               "sponsors", "topics", "users"}


class Brief(NamedTuple):
    refs: tuple          # ((owner, repo, number or 0), ...) said in full
    short: tuple         # ((repo, number), ...) for canopy-web#N
    numbers: frozenset   # every #N and "PR N" that names no repo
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


def _unusual(words: set) -> set:
    return words - _EVERYDAY_STEMS


_EVERYDAY_STEMS = {_stem(w) for w in _EVERYDAY}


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
    refs = [(m[1], m[2].removesuffix(".git"), int(m[3] or 0)) for m in _LINK.finditer(text) if m[1].lower() not in _NOT_OWNERS]
    refs += [(m[1], m[2], int(m[3])) for m in _REF.finditer(text)]
    numbers = {int(n) for m in _NUMBER.finditer(text) for n in re.findall(r"\d+", m[0])}
    short = tuple((m[1], int(m[2])) for m in _SHORT_REF.finditer(text))
    files = [f.removeprefix("./") for f in dict.fromkeys(m.group(0) for m in _FILE.finditer(re.sub(r"https?://\S+/blob/[^/\s]+/", " ", text)))]
    files = [f for f in files if _counts(f) and f.lower() not in _SHARED_NAMES]
    # The words of a file's name are the file again, not a second sign.
    prose = _FILE.sub(" ", re.sub(r"https?://\S+", " ", text))
    return Brief(tuple(dict.fromkeys(refs)), short, frozenset(numbers), frozenset(_findings(text)), tuple(files),
                 frozenset(_symbols(text)), frozenset(_words(prose)), text)


_THING = r"(?:any|other|the|of|its|my|your|source|code|or|and|/|,|\s)*(?:thing|anything|files?|code|repo(?:sitory)?|changes?)"
_NO_MORE = r"(?!\s+(?:else|but|except|other|outside|beyond|in|to|about|more|yet|until|unless|before|that|for|on|there)\b)"
#: Said as an instruction, so at the start of a clause. "The button changes nothing" is a fault, not an instruction.
_CHANGES_NOTHING = re.compile(
    r"(?:^|[.;:,!?()*\n\u2014-]\s*|\b(?:and|but|please|so|then)\s+)"
    rf"(?:(?:change|edit|modify|write|push|touch|fix)\s+nothing\b{_NO_MORE}"
    rf"|(?:do\s+not|don['\u2019]t|never)\s+(?:(?:change|edit|modify|touch)(?:\s*(?:,|/|or|and)\s*)?)+\s+{_THING}\b{_NO_MORE}"
    rf"|(?:make\s+)?no\s+(?:code\s+|file\s+)?(?:changes|edits)\b{_NO_MORE}"
    r"|read[- ]only\s*(?:[.:;,!)]|$|(?:question|review|look|task|check|audit|brief|job|work|investigation|research)\b))"
    r"|\bthis\s+is\s+a\s+read[- ]only\s+(?:question|review|look|task|check|audit|brief|job|investigation)\b"
    r"|\b(?:this|the)\s+(?:brief|task|question|review|job|work|turn)\s+(?:changes\s+nothing\b|is\s+(?:a\s+)?read[- ]only\b)"
    r"|\b(?:answer|report|look|read|say|tell|reply|review|find)\b[^.;\n]{0,200}?\bwithout\s+changing\s+anything\b"
    + _NO_MORE, re.I | re.M)


def changes_nothing(text: str) -> bool:
    """Whether the brief says of itself that it changes nothing: a question, a review, a look."""
    return bool(_CHANGES_NOTHING.search(text or ""))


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

def shared_words(brief: Brief, title: str, seen: Counter, among: int, *, counted: bool = False) -> set:
    """The words of `title` in the brief that hardly any of the repo's other titles have: at most 2 in 100. `counted`
    when `title` is itself one of the `among` titles in `seen`."""
    rare = max(1, among * 0.02) + counted
    return {w for w in _words(title) & brief.words if seen[w] <= rare}


def _path_words(paths) -> set:
    """The words in the names of `paths`: a title that has them names the file again, which is no second sign."""
    return _words(re.sub(r"([a-z])([A-Z])", r"\1 \2", " ".join(paths)).replace("_", " "))


def _both_name(brief: Brief, files) -> list:
    return [p for p in files if _counts(p) and any(same_file(n, p) for n in brief.files)]


def why_same(brief: Brief, repo: str, pr: dict, files: list, words: set, *, now: "dt.datetime | None" = None,
             named: str = "which the brief names", fewest: int = 1) -> str:
    """Why `pr` looks like the work of the brief, '' when it does not. `named`: what is said of a file or issue both have.
    `fewest`: the shared words an open one needs beside a shared file."""
    title, body = pr.get("title") or "", pr.get("body") or ""
    if both := brief.findings & _findings(f"{title}\n{body}"):
        return f"both name finding {', '.join(sorted(both))}"
    issues = {int(n) for n in _CLOSES.findall(f"{title}\n{body}")}
    if both := numbers_in(brief, repo) & issues:
        return f"it closes #{min(both)}, {named}"
    if both := brief.symbols & (_symbols(title) | set(re.findall(r"[\w-]+", title))):
        return f"its title names {', '.join(sorted(both))}"
    shared = _both_name(brief, files)
    words = words - _path_words(shared)
    # Two that change one file at the same time meet at merge, so for an open one less is enough.
    going = not pr.get("merged_at") and _age_h(pr.get("created_at"), now) <= FRESH_HOURS
    if shared and _unusual(words) and len(words) >= (fewest if going else 2):
        said = [w for w in dict.fromkeys(_WORD.findall(title.lower())) if w not in _STOP and _stem(w) in words]
        return (f"it change{'d' if pr.get('merged_at') else 's'} {_few(shared)}, {named}, "
                f"and its title is about the same ({', '.join(said)})")
    return ""


#: How much of the shorter of two briefs has to be in the other, in unusual words, to be about the same fault. Twelve
#: faults written up twice shared 0.67 to 1 (one 0), seven pairs of different faults in one file 0 to 0.17.
SAME_FAULT = 0.6
#: Two briefs with this many sentences alike, word for word, were made from one template: parts of one job, shared
#: out on purpose. What the template says is then no sign.
TEMPLATE = 3
_ISSUE = re.compile(r"\b(?:fix(?:e[sd])?|close[sd]?|resolve[sd]?|issues?):?\s+(?:[\w./-]*#|(?<=issue )|(?<=issues ))(\d+)\b"
                    r"|/issues/(\d+)", re.I)


def _sentences(text: str) -> list:
    return [x for x in (" ".join(p.lower().split()) for p in re.split(r"\n+|(?<=[.;:!?])\s+", text)) if x]


def why_same_turn(brief: Brief, other: Brief, shared: list) -> str:
    """Why another turn's brief looks like the same work, '' when it does not. `shared`: the files both name."""
    mine, theirs = _sentences(brief.text), _sentences(other.text)
    alike = set(mine) & set(theirs)
    if shared and set(theirs) == alike:
        return f"it was sent the same words about {_few(shared)}"
    a, b = brief.text, other.text
    if len(alike) >= TEMPLATE:
        a, b = ("\n".join(x for x in said if x not in alike) for said in (mine, theirs))
    if both := _findings(a) & _findings(b):
        return f"both name finding {', '.join(sorted(both))}"
    if not shared:
        return ""
    if both := {x or y for x, y in _ISSUE.findall(a)} & {x or y for x, y in _ISSUE.findall(b)}:
        return f"both name {_few(shared)} and issue {min(both, key=int)}"
    names = _path_words(shared) | _repo_words(brief) | _repo_words(other)
    x, y = _unusual(brief.words - names), _unusual(other.words - names)
    if len(alike) < TEMPLATE and len(x & y) >= max(3, SAME_FAULT * min(len(x), len(y))):
        return f"both name {_few(shared)}, and say much the same about it"
    return ""


#: A repo said without the word: "in acme/widgets", "for `widgets-web`". A path has more behind it.
_IN_REPO = re.compile(r"\b(?:in|for|of|to|from|on)\s+(?:the\s+)?`?((?:[\w-]+/)?\w+(?:-\w+)+|[\w-]+/[\w-]+)`?(?![\w/-]|\.\w)", re.I)


def _repo_names(brief: Brief) -> set:
    said = re.findall(r"`?\b([\w-]+)`?\s+repo(?:sitory)?\b|\brepo(?:sitory)?:?\s+`?([\w-]+)", brief.text, re.I)
    return ({r.lower() for _, r, _ in brief.refs} | {r.lower() for r, _ in brief.short}
            | {n.rpartition("/")[2].lower() for n in _IN_REPO.findall(brief.text)}
            | {n.lower() for pair in said for n in pair if n and n.lower() not in _STOP})


def _repo_words(brief: Brief) -> set:
    """The words in the names of the repos `brief` names, owners included: which repo it is says nothing of the fault."""
    return _words(" ".join([*_repo_names(brief), *(o for o, _, _ in brief.refs), *_IN_REPO.findall(brief.text)]).replace("-", " "))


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
    problem: str = ""     # what GitHub did not say, one line
    near: tuple = ()      # like `others`, each with `same_files`: open, and on a file the brief names
    turns: tuple = ()     # [{turn_id, agent, status, when, same_files, why}] still going; `why` when it looks the same
    unread: str = ""      # what canopy-web did not say of turns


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
    agent's own, or "owner/" when only the organisation is known; it is the answer for a brief that says "your repo", and
    for one that names a file or a finding and no repo."""
    yours = [own for own in [own_repo()] if own.partition("/")[2]] if _stands(brief.text, _YOUR_REPO) or _stands(brief.text, _YOUR_SKILL) else []
    said = list(dict.fromkeys(f"{o}/{r}" for o, r, _ in brief.refs))
    if said:
        return list({r.lower(): r for r in said[:MAX_REPOS] + yours}.values())
    own = yours[0] if yours else own_repo()
    if not own:
        return []
    owner, _, name = own.partition("/")
    rows = get(f"orgs/{owner}/repos?per_page=100&sort=pushed") or []
    named = _named_repos(brief, [r["name"] for r in rows if isinstance(r, dict) and r.get("name")])
    if not named and name and (brief.files or brief.findings):
        return [own]
    return list(dict.fromkeys(yours + [f"{owner}/{n}" for n in named[:MAX_REPOS]]))


def _line(text, limit: int = 100) -> str:
    text = " ".join("".join(c if c.isprintable() else " " for c in str(text or "")).split())
    return text if len(text) <= limit else text[:limit - 1] + "\u2026"


#: They bump versions of what every change uses.
_BOTS = ("dependabot[bot]", "renovate[bot]")


def _is_ours(pr: dict, repo: str) -> bool:
    """Opened from a branch of the repo itself. On a public repo anyone can open one from a copy: a stranger's must
    neither stop a dispatch nor put words in a brief."""
    return str(((pr.get("head") or {}).get("repo") or {}).get("full_name") or "").lower() == repo.lower()


def turns_near(brief: Brief, rows, *, agent: str = "", mine: str = "", key: str = "", card: str = "") -> list:
    """The turns of `rows` still at work on a file or finding `brief` names. Not the turn that is dispatching
    (`mine`), nor this same dispatch sent before (`key`); one on the same `card` is only told, for `--alongside`
    has settled that. The same path at another agent than `agent` is the same file only when both name the repo: each
    agent has its own bin/ and config/."""
    from orchestrator.agent_dispatch import still_going

    out = {}
    for t in rows:
        if not isinstance(t, dict) or not isinstance(t.get("prompt"), str) or not still_going(t):
            continue
        ref, tid = t.get("origin_ref") or {}, str(t.get("id") or "")
        if not tid or tid == mine or key and ref.get("thread_key") == key or tid in brief.text:
            continue
        said = _own_words(t["prompt"])
        other = read_brief(said)
        if changes_nothing(said):
            continue
        here, there = ({f"{o}/{r}".lower() for o, r, _ in b.refs} for b in (brief, other))
        shared = _both_name(brief, other.files)
        if here and there and not here & there or t.get("agent_slug") != agent and not _repo_names(brief) & _repo_names(other):
            shared = []
        why = "" if card and ref.get("task_ext_id") == card else why_same_turn(brief, other, shared)
        if shared or why:
            out[tid] = {"turn_id": tid, "agent": _line(t.get("agent_slug"), 60), "status": _line(t.get("status"), 20),
                        "when": t.get("created_at") or "", "same_files": list(dict.fromkeys(shared)), "why": _line(why, 300)}
    return list(out.values())


def look(text: str, own_repo=lambda: "", *, get=None, budget: float = BUDGET_S, turns=(), agent: str = "",
         mine: str = "", key: str = "", card: str = "") -> Found:
    """What is open, or was merged today, on what the brief `text` is about. `turns`: reads that each give rows of
    turns (`turns_near`). Never raises, never takes longer than about `budget` seconds."""
    from orchestrator import trial

    brief = read_brief(text)
    if not worth_asking(brief) or get is None and trial.mode() == "offline":
        return NOTHING
    until = time.monotonic() + budget
    problems: list = []
    unread: list = []

    def ask(path: str):
        try:
            return (get or gh_get)(path, until - time.monotonic())
        except GithubUnread as e:
            problems.append(str(e))
            return None

    box: list = []
    rows: list = []

    def work():
        try:
            box.append(_look(brief, own_repo, ask))
        except Exception as e:  # noqa: BLE001 — a look at GitHub is never worth failing a dispatch over
            problems.append(type(e).__name__)

    def read(one):
        try:
            rows.append(turns_near(brief, one() or [], agent=agent, mine=mine, key=key, card=card))
        except Exception as e:  # noqa: BLE001 — nor is one at canopy-web
            unread.append(type(e).__name__)
    # Threads, because a read of canopy-web has its own, longer, timeout; each keeps what it got when another hangs.
    threads = [threading.Thread(target=work, daemon=True)]
    if brief.files or brief.findings:
        threads += [threading.Thread(target=read, args=(one,), daemon=True) for one in turns]
    for t in threads:
        t.start()
    for t in threads:
        t.join(max(0.0, until + 0.3 - time.monotonic()))
    strong, near, others = box[0] if box else ([], [], [])
    going = {t["turn_id"]: t for found in list(rows) for t in found}
    if any(t.is_alive() for t in threads[1:]):
        unread.append("it took too long")
    if changes_nothing(text):
        # Nothing to agree on: what looks the same is only told.
        others, strong, near, going = [{**p, "files": []} for p in strong] + near + others, [], [], {}
    return Found(strong, others, problems[0] if problems else "" if box else "it took too long", tuple(near),
                 tuple(going.values()), unread[0] if unread else "")


#: The target agent's own repo. Its skills are there too, which counts when the brief calls nothing else a repo.
_YOUR_REPO = re.compile(r"\byour\s+(?:own\s+)?repo(?:s|sitory|sitories)?\b(?!\s+(?:alone|as\s+it\s+is)\b)", re.I)
#: "As your shipping skill says" is how to work, not where.
_YOUR_SKILL = re.compile(r"(?<!\bas )(?<!\bper )(?<!\bby )(?<!\bto )(?<!\bwith )(?<!\buse )(?<!\brun )(?<!\bfollow )(?<!\bfollowing )\byour\s+(?:own\s+)?(?:`?[\w-]+`?\s+)?skills?\b", re.I)
_RULED_OUT = re.compile(r"\b(?:no|not|never|nothing|outside|except|(?:rather|other)\s+than|instead\s+of|\w+n['\u2019]t)\b(?![^.;:!?]*\bbut\b)([^.;:!?]{0,80})$", re.I)
#: A new clause after the one that rules something out: "Don't wait, fix it in ...".
_NEW_CLAUSE = re.compile(r",(?!\s*(?:n?or|and)\b)[^,]*\b(?:in|to|for|from|on)\s+(?:the\s+)?[`\w-]*$", re.I)


def _stands(text: str, name: "re.Pattern") -> bool:
    """Whether `name` is said in `text`, and not only to rule it out ("do not touch ...")."""
    for m in name.finditer(text):
        out = _RULED_OUT.search(text[max(0, m.start() - 120):m.start()])
        if not out or _NEW_CLAUSE.search(out[1]):
            return True
    return False


def _noted_repos(brief: Brief, repos: list, own_repo) -> list:
    """Those of `repos` whose other open pull requests the brief is told of: the ones it is plainly to change, none when it
    names none. Looking for the same work in a repo too many costs nothing; listing one sends the agent to read changes
    that cannot touch its own.

    The agent's own when the brief says "your repo", with any other it calls a repo or writes as owner/name, one pull
    request of it aside. Else those written as owner/name: beside one, another name ("cleared it in widgets-web") is as
    likely a product's. Else the agent's own for a file in no named repo. Else the names that can only be a repo's:
    "Canopy Brain", "From Ada" and `canopy agent` are not."""
    def written(repo: str, after: str) -> bool:
        return _stands(brief.text, re.compile(rf"(?<![\w-]){re.escape(repo)}(?:\.git)?{after}", re.I))

    def name(repo: str) -> str:
        return repo.rpartition("/")[2]

    plainly = [r for r in repos if _called_a_repo(brief, name(r))
               or written(r, r"(?![\w/#-]|\.\w|\s+(?:PRs?|pull|issues?|#)\b|\s+#)")]
    own = own_repo().lower()
    if _stands(brief.text, _YOUR_REPO) or not plainly and _stands(brief.text, _YOUR_SKILL):
        if any(r.lower() == own for r in repos):
            return [r for r in repos if r.lower() == own or r in plainly]
    if full := [r for r in repos if written(r, r"(?![\w-]|\.\w)")]:
        return full
    if brief.files and [r.lower() for r in repos] == [own]:
        return repos
    return [r for r in repos if r in plainly or _may_be_a_repo(brief, name(r))]


def _called_a_repo(brief: Brief, name: str) -> bool:
    """Whether the brief calls `name` a repo, or says that a file is in it."""
    n = re.escape(name)
    more = r"(?:(?:\s*,\s*(?:and\s+|or\s+)?|\s+(?:and|or)\s+)`?[\w-]+`?){0,4}"
    return (_stands(brief.text, re.compile(rf"(?<![\w./-]){n}`?{more}\s+repo(?:s|sitory|sitories)?\b", re.I))
            or _stands(brief.text, re.compile(rf"\b[Rr]epo(?:s|sitory|sitories)?[:*]{{0,3}}[ \t]+`?{n}(?![\w-]|\.\w)"))
            or _stands(_FILE.sub("FILE", brief.text), re.compile(
                rf"FILE\W{{0,3}}\s+(?:in|of|from)\s+`?{n}(?![\w-])|\b[Ii]n\s+`?{n}(?![\w-])[^.;!?\n]{{0,60}}FILE")))


def _may_be_a_repo(brief: Brief, name: str) -> bool:
    """Whether `name` reads as a repo's where nothing in the brief says which it is about: a name with a hyphen, one pull
    request of it, "in canopy", "the canopy CLI", "canopy: ..." on a line of its own, or a path that starts with it. Written small, as the
    repo is: "Canopy Brain" is the product."""
    n = re.escape(name)
    if "-" in name:
        return _stands(brief.text, re.compile(rf"(?<![\w.-]){n}(?![\w-]|\.\w)", re.I))
    return (_stands(brief.text, re.compile(rf"(?<![\w./-]){n}(?:#|\s+(?:PRs?|pull\s+requests?|issues?)\s+#?)\d", re.I))
            or _stands(_FILE.sub("FILE", brief.text), re.compile(
                rf"(?<![\w./-])(?:{n}|{n.capitalize()})(?:['\u2019]s(?:\s+\w+)?)?\s+`?(?:FILE|(?:CLI|plugin|bug)\b)|FILE`?\s+\({n}\)"))
            or _stands(brief.text, re.compile(
                rf"\b(?:[Ii]n|[Oo]n|[Ii]nto|[Tt]o|[Ff]or|[Aa]gainst|[Cc]hange|[Ff]ix|[Ss]hip)\s+(?:the\s+)?`?{n}(?![\w-]|[./]\w|['\u2019]s)"
                rf"|^{n}:\s|(?<![\w./-]){n}/[\w-]+/", re.M)))


def _look(brief: Brief, own_repo, ask) -> tuple:
    strong, near, others = [], [], []
    now = dt.datetime.now(dt.timezone.utc)
    repos = repos_of(brief, own_repo, ask)
    if not repos:
        return strong, near, others
    told = _noted_repos(brief, repos, own_repo)
    with ThreadPoolExecutor(8) as pool:
        lists = {repo: (pool.submit(ask, f"repos/{repo}/pulls?state=open&per_page=100"),
                        pool.submit(ask, f"repos/{repo}/pulls?state=closed&sort=updated&direction=desc&per_page=100"))
                 for repo in repos}
        since = (now - dt.timedelta(hours=MERGED_HOURS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        changed = {(repo, f): pool.submit(ask, f"repos/{repo}/commits?path={quote(f)}&since={since}&per_page=10")
                   for repo in repos for f in [f for f in brief.files if "/" in f][:MAX_ASKED]}
        jobs, merged = [], {}
        for repo, (a, b) in lists.items():
            opened = [p for p in a.result() or [] if _is_ours(p, repo) and (p.get("user") or {}).get("login") not in _BOTS]
            closed = [p for p in b.result() or [] if p.get("merged_at")]
            merged.update({(repo, p["number"]): p for p in closed})
            seen = Counter(w for p in closed for w in _words(p.get("title")))
            for p in opened[:MAX_OPEN]:
                jobs.append((repo, p, shared_words(brief, p.get("title"), seen, len(closed)), True))
            today = [(p, shared_words(brief, p.get("title"), seen, len(closed), counted=True))
                     for p in closed if _age_h(p["merged_at"], now) <= MERGED_HOURS]
            # Its files matter only when its title says something too (`why_same`), so only those are read.
            likely = sorted((x for x in today if brief.files and len(x[1]) >= 2), key=lambda x: -len(x[1]))[:MAX_MERGED]
            read = {p["number"] for p, _ in likely}
            jobs += [(repo, p, w, p["number"] in read) for p, w in today]
        files = [pool.submit(ask, f"repos/{repo}/pulls/{p['number']}/files?per_page=100") if read else None
                 for repo, p, _, read in jobs]
        for (repo, p, words, _), got in zip(jobs, files):
            paths = [f.get("filename") or "" for f in (got.result() or [] if got else [])]
            row = {"repo": repo, "number": p["number"], "title": _line(p.get("title")), "url": p.get("html_url") or ""}
            named = names_pr(brief, repo, p)
            why = "" if named else why_same(brief, repo, p, paths, words, now=now)
            if why:
                strong.append({**row, "state": "merged" if p.get("merged_at") else "open",
                               "when": p.get("merged_at") or p.get("created_at") or "", "why": _line(why, 300)})
            elif (not p.get("merged_at") and _age_h(p.get("updated_at"), now) <= NOTE_DAYS * 24):
                row["files"] = [_line(x, 120) for x in paths if _counts(x)] or [_line(x, 120) for x in paths]
                same = [] if named else [_line(x, 120) for x in _both_name(brief, paths)]
                if same and (repo in told or not told):
                    near.append({**row, "same_files": same})
                elif repo in told:
                    others.append(row)
        said = {(r["repo"], r["number"]) for r in strong}
        today = {}
        for (repo, f), got in changed.items():
            for c in got.result() or []:
                n = re.search(r"\(#(\d+)\)$", str((c.get("commit") or {}).get("message") or "").split("\n")[0].strip())
                p = merged.get((repo, int(n[1]))) if n else None
                if p and (repo in told or not told) and (repo, p["number"]) not in said and not names_pr(brief, repo, p):
                    today.setdefault((repo, p["number"]), (p, []))[1].append(f)
        for (repo, n), (p, on) in sorted(today.items(), key=lambda x: x[1][0]["merged_at"], reverse=True)[:MAX_CHANGED]:
            near.append({"repo": repo, "number": n, "title": _line(p.get("title")), "url": p.get("html_url") or "",
                         "state": "merged", "when": p["merged_at"], "files": on, "same_files": on})
    return strong, near, others


# --- what is said ---

def _ago(stamp: str) -> str:
    h = _age_h(stamp)
    return "" if h == float("inf") else f"{max(1, round(h * 60))} min ago" if h < 1 else f"{round(h)} h ago" if h < 48 else f"{round(h / 24)} days ago"


def same_work_refusal(found: Found) -> str:
    """Said before anything is written, when the work of the brief looks started or done."""
    lines, first = [], ""
    for r in found.strong:
        lines.append(f"  {r['repo']}#{r['number']} ({r['state'] if r['state'] == 'merged' else 'open since'} {_ago(r['when'])}): "
                     f"{r['title']}\n    {r['why']}. {r['url']}")
        first = first or f"{r['repo']}#{r['number']}"
    for t in found.turns:
        if t["why"]:
            lines.append(f"  {t['agent']}'s turn {t['turn_id']} ({t['status']}, sent {_ago(t['when'])})\n    {t['why']}. "
                         f"Reply there: canopy agent reply {t['turn_id']} --prompt \"...\"")
            first = first or f"turn {t['turn_id']}"
    more = [f"  and {len(lines) - MAX_LINES} more"] if len(lines) > MAX_LINES else []
    return ("this may be done already, or being done by somebody else:\n" + "\n".join(lines[:MAX_LINES] + more)
            + "\nRead it (a pull request's description and files), then choose:\n"
              "- It does what your brief asks: send nothing.\n"
              f"- Your brief is work on it, or comes after it: name it in the brief ({first}) and send again.\n"
              "- It is other work: send again with --prs-seen.\n"
              "Nothing was dispatched.")


def near_lines(found: Found) -> list:
    """Who else is on a file the brief names, a line each. A PR is written as in `others_lines`."""
    what = "build on it or agree the order"
    out = [f"PR {r['number']} in {r['repo']}, merged {_ago(r['when'])}, changed {_few(r['same_files'])} ({r['title']}): look first "
           "whether it did this" if r.get("state") == "merged" else
           f"PR {r['number']} in {r['repo']}, open, also changes {_few(r['same_files'])}: {what}" for r in found.near]
    out += [f"{t['agent']}'s turn {t['turn_id']}, {t['status']}, was also given {_few(t['same_files']) or 'the same finding'}: {what}"
            for t in found.turns]
    return out[:MAX_LINES] + ([f"and {len(out) - MAX_LINES} more"] if len(out) > MAX_LINES else [])


def others_lines(found: Found) -> list:
    """The other open pull requests and their files, a line each. Written "PR N in owner/repo" and with no link:
    canopy-web reads a link or owner/repo#N in a brief as what the brief is about."""
    rows = [{**r, "files": []} for r in found.strong] + found.others
    out = [f"- PR {r['number']} in {r['repo']} ({r.get('state') or 'open'}): {r['title']}"
           + (f" [{_few(r['files'])}]" if r["files"] else "") for r in rows[:MAX_LINES]]
    return out + ([f"- and {len(rows) - MAX_LINES} more"] if len(rows) > MAX_LINES else [])


def others_repos(found: Found) -> str:
    return " and ".join(dict.fromkeys(r["repo"] for r in found.strong + found.others))


_NEAR, _BELOW = "Added by canopy: ", "For your information, added by canopy and not part of the request: "


def _own_words(prompt: str) -> str:
    """A turn's prompt without what canopy added to the brief: who sent it, and files that are other people's."""
    from orchestrator.agent_dispatch import DISPATCH_MARKER

    text = re.split(r"\n\n\u2014 (?:Dispatched by|Sent by|Sent with) ", prompt.partition(DISPATCH_MARKER)[0])[0].partition(_BELOW)[0]
    return "\n".join(ln for ln in text.splitlines() if not ln.startswith(_NEAR))


def with_others(prompt: str, found: Found) -> str:
    """The brief with what others are changing: the same files right after its opening paragraph, the rest below it.
    Not before it: the first line names the session, and may be a command. An empty brief (a board drain) stays
    empty."""
    if not (prompt or "").strip():
        return prompt
    if near := near_lines(found):
        opening, _, rest = prompt.strip().partition("\n\n")
        prompt = "\n\n".join(x for x in (opening.rstrip(), "\n".join(_NEAR + ln + "." for ln in near), rest.lstrip("\n")) if x)
    if lines := others_lines(found):
        prompt = (f"{prompt.rstrip()}\n\n{_BELOW}other pull requests in {others_repos(found)} when this was sent. Look at one "
                  "before you change the same files.\n" + "\n".join(lines))
    return prompt
