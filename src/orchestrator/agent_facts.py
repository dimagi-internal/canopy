"""What an agent is made of, as canopy-web records it: where its code lives, its mailbox,
its Google account, its secrets, whether it has its own login.

Agents differ, and an agent that was never given a mailbox or a GitHub repo is not missing
one. The doctor therefore reads these facts (canopy-web `apps/agents/facts.py`) instead of
guessing them from the files on a machine. Only when canopy-web cannot be asked does it go by
the files (`from_files`), and `asked` is then False so the doctor can say so."""
from __future__ import annotations

import json
import urllib.request
from dataclasses import dataclass, field, replace

GITHUB, CANOPY = "github", "canopy"
HOSTED, GOOGLE, NO_MAIL, UNKNOWN = "hosted", "google", "none", ""


@dataclass(frozen=True)
class AgentFacts:
    code_host: str = UNKNOWN          # github | canopy | none; "" = not known
    github_repo: str = ""             # owner/name
    mail_kind: str = UNKNOWN          # hosted | google | none; "" = not known
    mail_address: str = ""
    google_account: str = ""
    canopy_login: bool | None = None  # None = not known
    secrets: tuple[str, ...] | None = field(default=None)  # names; None = not known
    #: {MCP server: its tools that change, delete or send}; None = canopy did not say
    write_tools: dict | None = None
    #: {people_waiting, schedule_problem} when people are coached by it. None = it coaches
    #: nowhere, or canopy did not say (`said_for_check`)
    coaching: dict | None = None
    said_for_check: bool = False      # canopy answered the two above
    asked: bool = False               # canopy-web answered
    why_not: str = ""                 # and if not, why


def from_canopy(raw: dict) -> AgentFacts:
    mail = raw.get("mail") or {}
    return AgentFacts(
        code_host=raw.get("code_host") or UNKNOWN,
        github_repo=raw.get("github_repo") or "",
        mail_kind=mail.get("kind") or UNKNOWN,
        mail_address=(mail.get("address") or "").strip(),
        google_account=(raw.get("google_account") or "").strip(),
        canopy_login=raw.get("canopy_login"),
        secrets=tuple(raw["secrets"]) if raw.get("secrets") is not None else None,
        write_tools=raw.get("write_tools"), coaching=raw.get("coaching"),
        said_for_check=raw.get("write_tools") is not None, asked=True)


def with_check_facts(facts: AgentFacts, asked_now: AgentFacts) -> AgentFacts:
    """`facts` plus the parts canopy tells only the agent itself or its admins, from
    `asked_now`, its answer to this machine. A readiness check's prompt leaves them out."""
    if facts.said_for_check or not asked_now.said_for_check:
        return facts
    return replace(facts, write_tools=asked_now.write_tools, coaching=asked_now.coaching, said_for_check=True)


def valid_report_url(url: str) -> bool:
    """A readiness check's report link: https, or this machine's own server."""
    from urllib.parse import urlsplit

    u = urlsplit(url)
    return u.scheme == "https" or (u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1"))


def send_report(url: str, body: dict, *, opener=urllib.request.urlopen) -> None:
    """Post the check's result to its link. Raises OSError when it was not accepted."""
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    with opener(req, timeout=30):
        pass
