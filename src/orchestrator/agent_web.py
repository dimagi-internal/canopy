"""canopy-web agent-workspace client — the shared generalization of echo's bin/echo_canopy.py.

Lets ANY agent repo publish itself to canopy-web's `/api/agents/*` surface: register the agent,
mirror its skill catalog, post syncs (with self-grades), and create tasks. Backs the
`canopy agent-publish` CLI. This is the "common" half of the §4a boundary — canopy owns the
client; the agent repo owns only its identity.

Identity is resolved from the agent repo itself (no per-agent client copy needed):
  - `.claude-plugin/plugin.json` → slug (`name`) + description
  - `config/agent.json` (optional) → email / persona / avatar_url / display name overrides
  - the git `origin` remote → the GitHub blob base for skill links, and the agent's
    `repo_url` (sent on register only while canopy-web records none for the agent)

Auth: a canopy-web PAT via `CANOPY_WEB_PAT`, or `~/.claude/canopy/workbench-token`
(mint once via `/canopy:canopy-web-pat-mint`). Content is attributed to the agent slug, not the
PAT user. Stdlib only (urllib) — no `requests` dependency.

Transport, PAT/base-url resolution, and skill-frontmatter parsing are single-sourced in
:mod:`orchestrator.canopy_web` / :mod:`orchestrator.agent_client`; this module is the
repo-identity convenience layer over that shared core (resolve identity from the agent repo,
then call). It keeps its own thin ``base_url``/``token``/``_call`` shims (delegating to
``canopy_web``) for back-compat with callers like ``issue_origin`` and the ``agent-publish`` CLI.
"""
from __future__ import annotations

import json
import re
import subprocess
import urllib.error
from pathlib import Path

from orchestrator import canopy_web
from orchestrator.agent_client import catalog_from_repo as _catalog_from_skills_root
from orchestrator.agent_client import task_idempotency_key

# Back-compat aliases — the canonical values live in canopy_web now.
DEFAULT_BASE = canopy_web.DEFAULT_API
TOKEN_FILE = str(canopy_web.TOKEN_FILE)


class AgentWebError(Exception):
    """Bad agent identity, missing PAT, or a non-2xx canopy-web response."""


def base_url() -> str:
    return canopy_web.resolve_base_url(None)


def token() -> str:
    try:
        return canopy_web.resolve_token(None)
    except RuntimeError as e:
        raise AgentWebError(str(e))


def _call(path: str, body=None, method: str = "POST") -> dict:
    """Thin shim over :func:`canopy_web.call` (kept for back-compat callers).

    Maps the shared ``CanopyError`` and connection failures onto ``AgentWebError`` so existing
    ``except AgentWebError`` handlers (issue_origin, the agent-publish CLI) keep working.
    """
    try:
        return canopy_web.call(method, path, body)
    except canopy_web.CanopyError as e:
        raise AgentWebError(str(e))
    except urllib.error.URLError as e:
        raise AgentWebError(f"{method} {path} -> connection error: {e.reason}")
    except RuntimeError as e:  # missing PAT from resolve_token
        raise AgentWebError(str(e))


# ---- identity resolution (pure; testable without network) -----------------------------

def _origin_owner_repo(repo_dir: Path) -> tuple[str, str] | None:
    """(owner, repo) of the repo's GitHub `origin` remote — ssh or https, with or without
    `.git` — or None when there is no parseable GitHub origin."""
    try:
        url = subprocess.run(
            ["git", "-C", str(repo_dir), "remote", "get-url", "origin"],
            capture_output=True, text=True,
        ).stdout.strip()
    except Exception:
        url = ""
    return _owner_repo(url)


def _owner_repo(url: str) -> tuple[str, str] | None:
    m = re.search(r"github\.com[:/]([^/]+)/([^/.]+?)(?:\.git)?/?$", url.strip())
    return (m.group(1), m.group(2)) if m else None


def normalize_repo_url(raw: str) -> str:
    """`owner/name`, an https or ssh GitHub URL, with or without `.git` →
    `https://github.com/<owner>/<name>`; "" when it is none of those."""
    raw = (raw or "").strip()
    m = re.fullmatch(r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?", raw)
    o = (m.group(1), m.group(2)) if m and "github.com" not in raw else _owner_repo(raw)
    return f"https://github.com/{o[0]}/{o[1]}" if o else ""


def gh_blob_base(repo_dir: Path) -> str:
    """`https://github.com/<owner>/<repo>/blob/main/skills/{name}/SKILL.md` from the origin remote.

    Returns "" if there's no parseable GitHub origin. `{name}` is left as a literal placeholder
    for catalog_from_repo to fill per skill.
    """
    o = _origin_owner_repo(repo_dir)
    if not o:
        return ""
    return f"https://github.com/{o[0]}/{o[1]}/blob/main/skills/{{name}}/SKILL.md"


def repo_url(repo_dir: Path) -> str:
    """The agent repo as canopy-web records it — `https://github.com/<owner>/<repo>`, from the
    git origin (an ssh or `.git` remote normalised) — or "" when there is no GitHub origin."""
    o = _origin_owner_repo(repo_dir)
    return f"https://github.com/{o[0]}/{o[1]}" if o else ""


def resolve_identity(repo_dir: Path) -> dict:
    """Build the agent identity dict from the repo's plugin.json + optional config/agent.json."""
    repo = Path(repo_dir)
    pj = repo / ".claude-plugin" / "plugin.json"
    if not pj.exists():
        raise AgentWebError(
            f"no .claude-plugin/plugin.json in {repo} — run this from an agent repo root, "
            "or pass --agent <slug> to act as that agent from anywhere"
        )
    p = json.loads(pj.read_text(encoding="utf-8"))
    slug = p.get("name")
    if not slug:
        raise AgentWebError(f"{pj} has no `name`")
    ident = {
        "slug": slug,
        "name": slug.replace("-", " ").title(),
        "email": "",
        "description": p.get("description", ""),
        "persona": "",
        "avatar_url": "",
    }
    aj = repo / "config" / "agent.json"
    if aj.exists():
        ident.update({k: v for k, v in json.loads(aj.read_text(encoding="utf-8")).items() if v})
    return ident


def catalog_from_repo(repo_dir: Path) -> list[dict]:
    """Mirror skills/*/SKILL.md into canopy-web's skill-catalog shape.

    Delegates the glob + frontmatter parse to the shared
    :func:`orchestrator.agent_client.catalog_from_repo`; this wrapper just supplies the repo's
    ``skills/`` root and the git-origin-derived URL template (empty template → empty URLs,
    matching the prior behaviour).
    """
    repo = Path(repo_dir)
    return _catalog_from_skills_root(repo / "skills", gh_blob_base(repo))


# ---- API operations -------------------------------------------------------------------

#: canopy-web's refusal of a NEW agent with no `workspace` from a caller in more than
#: one workspace (apps/agents/api.py `upsert_agent`).
_AMBIGUOUS_HOME = "no unambiguous workspace to home this agent in"


#: What a refused publish verb says about a STORED agent (docs/architecture/stored-agents.md).
STORED_REFUSAL = ("'{slug}' is a STORED agent: its definition (skills included) lives in "
                  "canopy-web, not in a repo. Change it with `canopy agent definition edit "
                  "--slug {slug} …` (a draft a human publishes); canopy-web refreshes the skill "
                  "catalog itself on publish.")


def is_stored(slug: str) -> bool:
    """Whether canopy-web records ``slug`` as a stored agent. A 404 (a new agent) or an
    older canopy-web that does not say is "no"."""
    try:
        agent = _call(f"/api/agents/{slug}/", method="GET")
    except Exception:  # noqa: BLE001 — a probe: anything but a clear "stored" is "no"
        return False
    d = agent.get("definition") if isinstance(agent, dict) else None
    return isinstance(d, dict) and d.get("source") == "stored"


def register(repo_dir: Path, workspace: str = "", *, refuse_stored: bool = True) -> dict:
    """Upsert the agent. ``workspace`` is an explicit home: always sent, so it MOVES an
    already-registered agent (same contract as ``canopy agent register --workspace``).

    Without one, the body carries no workspace — an existing agent stays put, which is what
    the skills/sync/tasks verbs need when they re-register on every call. Only when canopy-web
    refuses a NEW agent as ambiguous (the caller is in two workspaces) does this retry with a
    fallback home: ``workspace`` in config/agent.json, else ``CANOPY_WEB_WORKSPACE``. That
    refusal happens on create only, so a fallback can never move an existing agent."""
    ident = resolve_identity(repo_dir)
    if is_stored(ident["slug"]):
        # A stored agent is created and changed through the definition API; an upsert from
        # a (materialized) dir would only overwrite canopy-web's record with a copy of itself.
        if refuse_stored:
            raise AgentWebError(STORED_REFUSAL.format(slug=ident["slug"]))
        return {"slug": ident["slug"], "skipped": "stored agent: registered in canopy-web"}
    body = {
        "slug": ident["slug"], "name": ident["name"], "email": ident["email"],
        "description": ident["description"], "persona": ident["persona"],
        "avatar_url": ident["avatar_url"],
    }
    # The agent's Google account, when it is not its mail address (an SES-primary agent).
    # Sent only when declared, so every other agent's body is byte-for-byte what it was.
    google = str(ident.get("google_account") or "").strip()
    if google:
        body["google_account"] = google
    # The repo the agent's boxes clone. Without it a runner refuses the agent ("canopy-web
    # records no repository"), the catalog omits it and the setup checklist's job command is
    # blank. Sent only while canopy-web records NONE: register runs on every publish verb, so
    # it must never move a recorded repo (a fork's clone, a mirror) — that is Settings'
    # job, for the agent's admins.
    url = repo_url(repo_dir)
    if url and not _recorded_repo(ident["slug"]):
        body["repo_url"] = url
    explicit = (workspace or "").strip()
    if explicit:
        return _upsert({**body, "workspace": explicit})
    try:
        return _upsert(body)
    except AgentWebError as e:
        if _AMBIGUOUS_HOME not in str(e):
            raise
        fallback = (str(ident.get("workspace") or "").strip()
                    or canopy_web.resolve_workspace(None) or "")
        if not fallback:
            raise AgentWebError(
                f"{e}\n→ you belong to more than one canopy-web workspace, so name the one "
                f"'{ident['slug']}' lives in: `canopy agent-publish register --workspace <slug>`, "
                "or set \"workspace\" in config/agent.json, or CANOPY_WEB_WORKSPACE=<slug>."
            ) from e
        return _upsert({**body, "workspace": fallback})


def repo_of(row: dict) -> str:
    """The repo an agent's record names: canopy-web gives it under `definition`, an older one at the top."""
    return str((row.get("definition") or {}).get("repo_url") or row.get("repo_url") or "")


def _recorded_repo(slug: str) -> str:
    """The repo canopy-web records for ``slug``: "" for a new agent (404) or one with none.
    Any other failure answers "unknown" as recorded, so register never sends a repo it
    could not check."""
    try:
        return repo_of(_call(f"/api/agents/{slug}/", method="GET"))
    except AgentWebError as e:
        return "" if " -> 404" in str(e) else "?"


def _upsert(body: dict) -> dict:
    """POST the agent upsert; an older canopy-web whose strict schema rejects
    `google_account` as an unknown field gets the body without it (the register still
    lands, and the field follows once the server knows it). A caller who may not set the
    agent's repo (an editor, not its owner/admin: 403 naming `repo_url`) registers without
    it — recording the repo is then its admins' step."""
    try:
        return _call("/api/agents/", body)
    except AgentWebError as e:
        msg = str(e)
        if "repo_url" in body and " -> 403" in msg and "repo_url" in msg:
            return _upsert({k: v for k, v in body.items() if k != "repo_url"})
        if "google_account" not in body or " -> 422" not in msg \
                or "google_account" not in msg:
            raise
        return _call("/api/agents/", {k: v for k, v in body.items() if k != "google_account"})


def put_skills(repo_dir: Path) -> dict:
    ident = resolve_identity(repo_dir)
    if is_stored(ident["slug"]):
        raise AgentWebError(STORED_REFUSAL.format(slug=ident["slug"]))
    items = catalog_from_repo(repo_dir)
    return _call(f"/api/agents/{ident['slug']}/skills/", {"skills": items}, method="PUT")


def post_sync(repo_dir: Path, *, doc_url: str, title: str, summary: str,
              grades: dict, period_start: str, period_end: str, source: str) -> dict:
    ident = resolve_identity(repo_dir)
    return _call(f"/api/agents/{ident['slug']}/syncs/", {
        "period_start": period_start, "period_end": period_end, "title": title,
        "summary": summary, "doc_url": doc_url, "self_grades": grades, "source": source,
    })


def push_tasks(repo_dir: Path, tasks: list[dict]) -> list:
    """Create a batch of tasks — asks among them (`ask_kind` review|question) included.
    The body is a BARE list. A task naming an `ext_id` is keyed `<slug>:<ext_id>`, so
    re-pushing the same batch replays instead of duplicating."""
    slug = resolve_identity(repo_dir)["slug"]
    body = [{**t, "idempotency_key": t.get("idempotency_key") or task_idempotency_key(slug, t["ext_id"])}
            if str(t.get("ext_id") or "").strip() else t
            for t in tasks]
    return _call(f"/api/agents/{slug}/tasks/", body)
