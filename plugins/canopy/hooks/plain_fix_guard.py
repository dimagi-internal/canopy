#!/usr/bin/env python3
"""No ending a turn on "do you want me to fix it?" when the fix is the agent's own to make.

`agent-core/turn.md` § Fix it, don't file it: when the agent knows what is wrong and may write to the repo, it
builds the fix this turn. Agents find the cause and then ask anyway, and a person who reported something
broken has to say yes to have it repaired. This Stop hook sends such a closing message back once.

It speaks only when ALL of these can be read off the message and the turn (`needless`):
  - every question in the message only asks whether to do work ("shall I build / start on / ship this fix?");
  - the message is about something wrong, not a design or a plan put forward for a view;
  - the question offers no choice, and nothing around it touches what is a person's to decide: access, money,
    deleting, sending or publishing, infrastructure, live data;
  - the person did not ask for a diagnosis only, and did not say to wait or to change nothing;
  - the asker may steer the agent (`caller_context.drives_agent`). No envelope, no check.

In doubt it is silent: a missed question costs one reply, a wrong push does work nobody asked for. For the same
reason the text sent back leaves the way out open. `stop_hook_active` lets the next stop through. Fails open.
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from caller_context import drives_agent  # noqa: E402
from managed_children_guard import current_turn  # noqa: E402
from open_pr_guard import written  # noqa: E402
from pr_words import sentences  # noqa: E402
from status_line_guard import last_assistant_text  # noqa: E402

CALLER_ROOT = os.path.expanduser("~/.canopy/caller")
_I = re.I

REASON = (
    "canopy plain_fix_guard: your closing message only asks whether to do the work: {what}\n"
    "If the fix gives nobody new access, spends nothing, deletes nothing, sends nothing to a person and is not "
    "infrastructure, it needs no yes: do it now, then say what you did. If one of those is why you ask, you were told "
    "to wait or only to look, or you may not change that code, say which, and end. This reminder fires once; it will not block the next stop."
)

_OFFER = r"(?:(?:do |did |would )?you (?:want|like) me to|want me to|(?:shall|should|can|may) I|ok(?:ay)? (?:for me )?to|happy for me to)"
_WORK = (r"(?:go ahead|proceed|do (?:it|that|this|those|these|both|all)\b|(?:re)?build|fix|repair|correct|implement|ship|patch"
         r"|start\b(?! (?:a|an|the) (?:new )?(?:session|run|turn))|make (?:(?:that|this|those|these|both|all|the)(?: \w+)? (?:changes?|fix(?:es)?|repairs?)|both|all \w+|them)\b|open (?:a|the|that|both) (?:PRs?|pull requests?)"
         r"|write (?:the|that|a) (?:fix|patch)|tackle|take (?:it|that|this|these|both) on)")
_ASK = re.compile(r"\b" + _OFFER + r"\s+(?:(?:now|also|just|then|please|first)\s+)?" + _WORK, _I)
#: Another question for the person, wherever it stands. "Did it do harm? No." is the message's own and does not count.
_FOR_THEM = re.compile(r"^(?:can|may|should|shall|could|would|do you|are you|which|ok(?:ay)?)\b", _I)
#: The work is a repair: the question says so, the lines before it do, or the agent stopped short of it.
_REPAIR = re.compile(r"\b(?:fix(?:es|ing)?|bugs?|repair(?:s|ing)?)\b", _I)
_NOT_DONE = re.compile(r"\bI (?:haven't|have not|didn't) (?:yet )?(?:changed?|start(?:ed)?|built|build|touch(?:ed)?|fix(?:ed)?|done|made|make|shipped)\b", _I)
_OWN_PR = re.compile(r"\bship (?:it|that|this|these|both) as (?:a |one )?(?:PR|pull request)\b", _I)
_DESIGN = re.compile(r"\b(?:designs?|proposals?|proposed (?!fix)|direction|(?:write|written) (?:it |this |that )?up|architecture|plan|phases?|mock-?ups?)\b"
                     r"|\bif (?:that|this|it)(?:'s| is| looks| sounds) (?:right|good|ok(?:ay)?)\b", _I)
_CHOICE = re.compile(r"\bor\b|\bwhich\b|\brather\b|\boptions?\b|\binstead\b|\bwhether\b", _I)
#: The other way, or the price of this one, put beside the question: "If you'd rather keep it, I'd ...".
_OTHER_WAY = re.compile(r"\bif you(?:'d| would| only)? (?:meant?|prefer|rather|want|like)\b|\brather\b|\botherwise\b"
                        r"|\btrade-?offs?\b|\bdownsides?\b|\bthe (?:catch|cost|price) is\b", _I)
#: A person's to decide, wherever the message's last lines name it.
_THEIRS = re.compile(
    r"\b(?:access|permissions?|roles?|admins?|who (?:can|may)|lend\w*|authority|on (?:your|whose) behalf|(?:under|in) your name|passwords?|passkeys?|signatures?|vaults?"
    r"|delet\w+|remov(?:e|es|ing)|retir(?:e|es|ing)|eras\w+|wip(?:e|es|ing)|undone"
    r"|publish\w*|invit\w+|spend\w*|money|budgets?|pay(?:s|ing|ment|ments)?|bill(?:s|ing)?|subscriptions?"
    r"|AWS|IAM|infrastructure|CloudFormation|terraform|databases?|production|prod|backfill|migrat\w+"
    r"|(?:live|real) (?:app|study|data|site|opportunity|programme|program|people|users?)"
    r"|your (?:yes|decision|approval|ok(?:ay)?)|need from you|decisions?|you\b[^.!?]{0,40}\b(?:need|have) to)\b|[$\u00a3\u20ac]\s?\d", _I)
#: Words a repair can be about without touching anybody, so they count only right beside the question.
_THEIRS_NEAR = re.compile(
    r"\b(?:scopes?|sign(?:s|ed|ing)?[- ]?in|log[- ]?ins?|secrets?|credentials?|tokens?|keys?|shar(?:e|es|ed|ing)"
    r"|(?:e-?)?mail(?:s|ing)?|send(?:s|ing)?|messag(?:e|es|ing) (?:to|him|her|them)|post(?:s|ing)? (?:to|it|in)|tell (?:him|her|them)"
    r"|costs?|servers?|fleet|machines?|instances?|stacks?|app release|survey|clos(?:e|ing) (?:the|that|those|these|all))\b", _I)
#: The person asked for a look, not a change.
_ONLY_LOOK = re.compile(
    r"\b(?:do not|don't|dont|without) (?:(?:yet|go|just|actually|try|start|to|and|you) ){0,2}(?:chang|fix|touch|build|edit|merg|deploy|ship|start|implement|act|do anything)\w*"
    r"|\b(?:just|only) (?:tell|explain|diagnos|look|investigat|check|find out|report|research|want to (?:know|understand))\w*"
    r"|\b(?:diagnosis|report|read)[- ]only\b|\bno (?:code )?changes\b|\bnothing (?:is )?(?:to be )?changed\b"
    r"|\b(?:before|until) (?:you|I|we) (?:\w+ )?(?:chang|fix|build|merg|deploy|ship|start|implement|say|decide|approve|confirm)\w*"
    r"|\b(?:hold off|wait for me|ask me first|check with me|propose|plan (?:first|only)|give me (?:a|the) plan|options?)\b"
    # ideas asked for, not a fault reported
    r"|\bhow (?:can|could|should|would) (?:we|you|I)\b|\brecommend\w*|\bbest practice|\bsounds? right\b|\bmakes? sense\b|\bwhat do you think\b|\bthoughts\?|\bshould we\b|\bideas?\b"
    r"|\b(?:anything|what)\b[^.?!\n]{0,40}\b(?:should|could|can|want to|would)\b[^.?!\n]{0,30}\b(?:do|improve\w*|be|build)\b", _I)
#: Said in the message itself: the agent was told to wait.
_TOLD = re.compile(r"\byou (?:asked|told|said|wanted) (?:me )?(?:not to|to (?:wait|hold|only|just|leave|keep|look|check)|only|for (?:a|the) (?:plan|diagnosis|look))"
                   r"|\bI(?:'m| am) (?:only )?asking (?:because|since)\b|\bas you asked,? I (?:haven't|have not|didn't)", _I)
_QUOTED = re.compile(r"\"[^\"\n]*\"|^\s*>.*$", re.M)


def _short(text: str) -> str:
    return '"' + " ".join(text.split())[:160] + '"'


def needless(reply: str, people=()) -> str:
    """The question that needs no answer, or "" when the message may go out as it is. ``people``: what the person wrote."""
    said = sentences(_QUOTED.sub("", (reply or "").replace("\u201c", '"').replace("\u201d", '"')))
    asks = [i for i, s in enumerate(said) if s.rstrip("\"') ").endswith("?")]
    # A heading, or a question the message goes on to answer, is not one it leaves open.
    asks = [i for i in asks if i >= len(said) - 6 or _ASK.search(said[i]) or _FOR_THEM.search(said[i])]
    if not asks or not all(_ASK.search(said[i]) for i in asks) or asks[-1] < len(said) - 4:
        return ""
    last = asks[-1]
    near, beside, asked = (" ".join(said[max(0, a):b]) for a, b in
                           ((asks[0] - 4, None), (last, last + 2), (asks[0], None)))
    if any(_CHOICE.search(said[i]) for i in asks) or _OTHER_WAY.search(near) or _THEIRS.search(near) or _THEIRS_NEAR.search(beside) \
            or _DESIGN.search(near) or _TOLD.search(" ".join(said)):
        return ""
    found = " ".join(said[max(0, asks[0] - 8):])
    if not (_REPAIR.search(found) or _NOT_DONE.search(found) or _OWN_PR.search(asked)):
        return ""
    if any(_ONLY_LOOK.search(p.replace("\u2019", "'")) for p in list(people)[-2:]):
        return ""
    return _short(said[asks[-1]])


def may_steer(session_id: str, *, root=None, env=None) -> bool:
    """Whether canopy's envelope for this turn says the asker drives the agent."""
    root = root or CALLER_ROOT
    turn = current_turn(session_id, root=root, env=env)
    if not turn:
        return False
    with open(os.path.join(root, f"{turn}.json"), encoding="utf-8") as fh:
        doc = json.load(fh)
    return isinstance(doc, dict) and drives_agent(doc)


def decide(data: dict):
    if data.get("stop_hook_active"):
        return None
    reply = last_assistant_text(data)
    if not needless(reply) or not may_steer(str(data.get("session_id") or "")):
        return None
    with open(data["transcript_path"], encoding="utf-8", errors="replace") as fh:
        what = needless(reply, written(fh))
    return {"decision": "block", "reason": REASON.format(what=what)} if what else None


def main() -> int:
    try:
        out = decide(json.load(sys.stdin))
        if out:
            print(json.dumps(out))
    except Exception:  # noqa: BLE001 -- a broken check never keeps a turn from ending
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
