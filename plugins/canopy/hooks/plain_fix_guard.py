#!/usr/bin/env python3
"""No ending a turn on "do you want me to fix it?" when the fix is the agent's own to make.

`agent-core/turn.md` § Fix it, don't file it: when the agent knows what is wrong and may write to the repo, it
builds the fix this turn. Agents find the cause and then ask anyway, and a person who reported something
broken has to say yes to have it repaired. This Stop hook sends such a closing message back once.

It speaks only when ALL of these can be read off the message and the turn (`needless`):
  - every question in the message only asks whether to do work ("shall I build / start on / ship this fix?");
  - the message is about something wrong, not a design or a plan put forward for a view;
  - the question offers no choice, and nothing around it touches what is a person's to decide: access, money,
    deleting or overwriting, who sees what, people being told, infrastructure, a service stopping, figures changing;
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

_OFFER = r"(?:(?:do |did |would )?you (?:want|like) me to|want me to|(?:shall|should|can|may) (?:I|we)|ok(?:ay)? (?:for me )?to|ok(?:ay)? if I|happy for me to)"
_WORK = (r"(?:go and |go ahead and )?(?:go ahead|proceed|do (?:it|that|this|those|these|both|all)\b|(?:re)?build|fix|repair|correct|implement|ship|patch"
         r"|start\b(?! (?:a|an|the) (?:new )?(?:session|run|turn))|make (?:(?:that|this|those|these|both|all|the)(?: \w+)? (?:changes?|fix(?:es)?|repairs?)|both|all \w+|them)\b"
         r"|(?:open|put up|raise|put in|push|apply|land|merge|write|add) (?:it\b|this\b|that\b|both\b|(?:(?:a|the|that|this|both) )?(?:\w+ )?(?:PRs?|pull requests?|fix(?:es)?|patch(?:es)?|repair)\b)"
         r"|tackle|take (?:it|that|this|these|both) on)")
_ASK = re.compile(r"\b" + _OFFER + r"(?:\s*\?|\s+(?:(?:now|also|just|then|please|first)\s+)?" + _WORK + r")"
                  r"|^(?:fix|patch|repair|correct) (?:it|this|that|them|both)\b[^.?]{0,20}\?|\bwant the fix\b"
                  r"|\b(?:want|like) (?:it|this|that|them|both|the \w+) (?:fixed|patched|repaired|corrected|applied)\b", _I)
#: The same offer without a question mark.
_SAY = re.compile(r"\b(?:say (?:the word|go|yes|so)|give me (?:the|a) (?:word|go-ahead|go))\b,?(?: and)? I(?:'ll| will| can) (?:then )?" + _WORK, _I)
#: Another question for the person, wherever it stands. "Did it do harm? No." is the message's own and does not count.
_FOR_THEM = re.compile(r"^(?:can|may|should|shall|could|would|do you|are you|which|ok(?:ay)?)\b", _I)
#: The work is a repair: the question says so, the lines before it do, or the agent stopped short of it.
_REPAIR = re.compile(r"\b(?:fix(?:es|ing)?|bugs?|repair(?:s|ing)?|patch|correct(?:ed)? (?:it|the|this|that|them))\b|\b(?:it|this|that|them) (?:fixed|corrected|patched)\b", _I)
_NOT_DONE = re.compile(r"\bI (?:haven't|have not|didn't) (?:yet )?(?:changed?|start(?:ed)?|built|build|touch(?:ed)?|fix(?:ed)?|done|made|make|shipped)\b", _I)
#: The agent says itself that the change is its own to make.
_OWN = re.compile(r"\bship (?:(?:it|that|this|these|both) as (?:a |one )?(?:PR|pull request)|(?:both|these|those|all) (?:\w+ )?changes)\b"
                  r"|(?:\bnot|n't) need (?:a |an |any |your )?\w+ from you\b", _I)
#: Somebody else's change, or a merge of things that are not code.
_NOT_OWN = re.compile(r"\byour (?:own )?(?:PR|pull request|branch|change)\b", _I)
#: "The login page" is a place to repair, not a login.
_PLACE = re.compile(r"\b[\w-]+ (?=(?:page|button|screen|form|field|label|tab|menu|heading|column|chart|report|test|check)s?\b)", _I)
_DESIGN = re.compile(r"\b(?:designs?|proposals?|proposed (?!fix)|direction|(?:write|written) (?:it |this |that )?up|architecture|plan|phases?|mock-?ups?)\b"
                     r"|\bif (?:that|this|it)(?:'s| is| looks| sounds) (?:right|good|ok(?:ay)?)\b", _I)
_CHOICE = re.compile(r"\bor\b|\bwhich\b|\brather\b|\boptions?\b|\binstead\b|\bwhether\b", _I)
#: The other way, or the price of this one, put beside the question: "If you'd rather keep it, I'd ...".
_OTHER_WAY = re.compile(r"\bif you(?:'d| would| only)? (?:meant?|prefer|rather|want|like)\b|\brather\b|\botherwise\b"
                        r"|\bthe (?:cost|price) is\b", _I)
_PRICE = re.compile(r"\b(?:one|the|a|only|small) catch\b|\btrade-?offs?\b|\bdownsides?\b", _I)
#: A person's to decide, wherever the part about the fix names it.
_THEIRS = re.compile(
    r"\b(?:access|permissions?|roles?|admins?|who (?:can|may)|lend\w*|authority|on (?:your|whose) behalf|(?:under|in) your name|passwords?|passkeys?|your (?:\w+ )?signature|vaults?"
    r"|delet\w+|remov(?:e|es|ing)|retir(?:e|es|ing)|eras\w+|wip(?:e|es|ing)|undone"
    r"|publish\w*|invit\w+|spend\w*|money|budgets?|pay(?:s|ing|ment|ments)?|bill(?:s|ing)?|subscriptions?"
    r"|AWS|IAM|infrastructure|CloudFormation|terraform|databases?|production|prod|backfill|migrat\w+"
    r"|(?:live|real) (?:app|study|data|site|opportunity|programme|program|people|users?)"
    r"|your (?:yes|decision|approval|ok(?:ay)?)|(?<!not )(?<!n't )need from you|decisions?|you\b[^.!?]{0,40}\b(?:need|have) to)\b|[$\u00a3\u20ac]\s?\d", _I)
#: What a fix can do to people, their things or the bill. Broad on purpose: a word too many here only lets a question out.
_WEIGHS = re.compile(
    # it takes something away, or writes over it
    r"\b(?:drop(?:s|ping)?|purg\w+|truncat\w+|clear(?:s|ing)|clear (?:the|all|out)|overwrit\w+|overwrote|replac(?:e|es|ing) (?:the|their|your|every\w*|all|any|old|existing|people\S*)|reset(?:s|ting)?"
    r"|discard\w*|destroy\w*|los(?:e|es|ing)|cancel\w*|revok\w+|disabl\w+|(?:turn|switch|shut)(?:s|ing)?(?: \w+){0,3} (?:off|down)|uninstall\w*|archiv\w+|merg(?:e|es|ing) (?:the )?(?:two |duplicate )?(?:records|accounts|contacts)"
    r"|irrevers\w+|permanent\w*|for good\b(?!\?)|no way back|undo|roll(?:s|ing)? back|force[- ]push\w*|kick\w*|block(?:s|ing)? (?:the|all|every)|throw(?:s|ing)? (?:away|out)"
    r"|be gone|vanish(?:es)?|disappears?|start(?:s|ing)? (?:over|from scratch)|wash\w*|scrub\w*|prun\w+|trim(?:s|ming)?|cut(?:s|ting)? off|downtime|offline|re-?boot\w*|restart\w*|power[- ]cycl\w+|interrupt\w*|paus(?:e|es|ing)|goes blank|stops? working|for (?:a few|several|some|about \w+|\d+) (?:seconds|minutes|hours|days)|unreachable|outage|(?:those|these|\d+) (?:rows|records|entries)|in place|snapshot|log(?:s|ging)? \w+ out"
    # it widens who sees or does something
    r"|public\w*|visible|grant\w*|rights|(?:all|every|any) (?:\w+ )?accounts?|expos\w+|reveal\w*|unlock\w*|open(?:s|ing)?(?: \w+){0,3} (?:to|up)|(?:let|allow|give|show)(?:s|ing)?(?: \w+){1,4} (?:see|read|open|edit|view|change|use|to)|outside (?:the |our |your )?(?:team|group|office|company|organi[sz]ation|school|world|agency)|outsiders?|an outside \w+|respondents?|external\w*|guests?"
    r"|private|personal|confidential|salar(?:y|ies)|wages?|names? and|phone numbers?|address(?:es)|medical|health record\w*|legal|contracts?"
    # it reaches people
    r"|every(?:one|body)|any(?:one|body)|people\S*|persons?|users?|customers?|clients?|partners?|contractors?|staff|employees?|colleagues?|team(?:s|mates?)?|members?|volunteers?|patients?|parents?|famil(?:y|ies)|students?|teachers?"
    r"|donors?|suppliers?|vendors?|subscribers?|visitors?|tenants?|residents?|drivers?|nurses?|doctors?|workers?|players?|children|kids|guardians?|applicants?|buyers?|shoppers?|sellers?|passengers?|pupils?|owners?|managers?|crew|club|neighbou?rs?|audience|followers"
    r"|notif\w+|remind\w*|announc\w+|text(?:s|ing)? (?:the|all|every)|call(?:s|ing)? (?:the|all|every) \w+ (?:again|back)|letters?|newsletters?|SMS|broadcast\w*"
    r"|send(?:s|ing)?(?: \w+){0,4} (?:to|out|round)|re-?send\w*|inbox\w*"
    # it costs something, or touches what is running
    r"|tier|upgrad\w+|pric(?:e|es|ing|ier)|licen[cs]e\w*|purchas\w+|buy(?:s|ing)?|charg(?:e|es|ing)|fees?|refund\w*|invoic\w+|credits?|quota|paid|costs?|dearer|cheaper|expens\w+|per month|a month|monthly|a year|dollars?|euros?|pounds?"
    r"|domains?|DNS|certificates?|firewall\w*|cluster\w*|live (?:system|service|records?|numbers|version|environment|table)|historical|history|past (?:records?|entries|months?|years?)|last (?:month|year|week|quarter)'s"
    r"|recalculat\w+|replay\w*|(?:rises?|falls?|drops) by|writ(?:e|es|ing) (?:to|over)\b|writes [^.!?]{0,40}\bover\b|convert(?:s|ing)? (?:them|all|every|the)|end up with|(?:will|would|may|might|could) (?:\w+ )?(?:change|shift|differ|drop|fall|rise|jump|go (?:up|down)|look different)|re-?run(?:s|ning)? (?:the |all |every)?|bulk|(?:typed|entered|filled|wrote|written|saved|recorded) (?:in|by)|by hand)\b", _I)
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
    r"|\bhow (?:can|could|should|would) (?:we|you|I)\b(?! (?:\w+ )?(?:fix|repair|solve|stop|correct)\b)|\brecommend\w*|\bbest practice|\bsounds? right\b|\bmakes? sense\b|\bwhat do you think\b|\bthoughts\?|\bshould we\b|\bideas?\b(?! (?:why|what's|how come|where)\b)"
    r"|\b(?:anything|what)\b[^.?!\n]{0,40}\b(?:should|could|can|want to|would)\b[^.?!\n]{0,30}\b(?:do|improve\w*|be|build)\b", _I)
#: Said in the message itself: the agent was told to wait.
_TOLD = re.compile(r"\byou (?:asked|told|said|wanted) (?:me )?(?:not to|to (?:wait|hold|only|just|leave|keep|look|check)|only|for (?:a|the) (?:plan|diagnosis|look))"
                   r"|\bwait(?:s|ing)? (?:on|for) you|\bleft (?:with|to|for) you\b|\byou (?:haven't|have not) (?:said|answered|decided|approved)"
                   r"|\bI(?:'m| am) (?:only )?asking (?:because|since)\b|\bas you asked,? I (?:haven't|have not|didn't)", _I)
#: Where a message turns from what went wrong to what it would do.
_FIX_PART = re.compile(r"^(?:the|my|proposed|suggested|what)\b[^.!?]{0,20}\bfix\w*\b", _I)
_QUOTED = re.compile(r"\"[^\"\n]*\"|^\s*>.*$", re.M)


def _short(text: str) -> str:
    return '"' + " ".join(text.split())[:160] + '"'


def _ours(sentence: str) -> bool:
    return bool(_ASK.search(sentence) or _SAY.search(sentence))


def needless(reply: str, people=()) -> str:
    """The question that needs no answer, or "" when the message may go out as it is. ``people``: what the person wrote."""
    said = sentences(_QUOTED.sub("", (reply or "").replace("\u201c", '"').replace("\u201d", '"')))
    asks = [i for i, s in enumerate(said) if s.rstrip("\"') ").endswith("?") or _SAY.search(s)]
    # A heading, or a question the message goes on to answer, is not one it leaves open.
    asks = [i for i in asks if i >= len(said) - 6 or _ours(said[i]) or _FOR_THEM.search(said[i])]
    if not asks or not all(_ours(said[i]) for i in asks) or asks[-1] < len(said) - 4:
        return ""
    # The part about the fix: from where the message starts on it, or else its last lines.
    first = asks[0]
    start = next((i for i in range(first - 4, max(-1, first - 14), -1) if _FIX_PART.search(said[i])), first - 3)
    near, beside, found = (_PLACE.sub("", " ".join(said[max(0, a):b])) for a, b in
                           ((start, None), (asks[-1], asks[-1] + 2), (first - 8, None)))
    if any(_CHOICE.search(said[i]) for i in asks) or _OTHER_WAY.search(near) or _PRICE.search(" ".join(said[max(0, first - 5):])) or _THEIRS.search(near) or _WEIGHS.search(near) \
            or _THEIRS_NEAR.search(beside) or _DESIGN.search(near) or _NOT_OWN.search(near) or _TOLD.search(" ".join(said)):
        return ""
    if not (_REPAIR.search(found) or _NOT_DONE.search(found) or _OWN.search(found)):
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
