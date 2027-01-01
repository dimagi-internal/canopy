#!/usr/bin/env python3
"""Stop hook: send a reply back once when it leaves a person with something they cannot act on.

Each check is a fact that can be read off the reply (or GitHub), not a judgment of its wording:

  no_link      a step in a canopy, Google or GitHub screen given as a menu path or button, with no link
  on_disk      a document whose only address is a path on the agent's own machine
  no_followup  "ask me in a week", "I haven't scheduled this": the proof is left for the person to remember
  unfiled      a failure that "isn't mine", with no pull request, issue or card beside it
  own_call     "shall I deploy it?": merging and deploying its own work is the agent's decision (canopy's shipping.md),
               unless the reply names one of the kinds of change that need the owner
  own_start    "I haven't started. I'd say yes. Shall I fix it?": it asks for a yes to its own recommendation. Over the
               1,059 replies an owner answered from 26 Nov to 31 Dec 2026, 32 did, and most answers were a plain yes;
               the few that changed the plan were about something new, so the agent sorts that out, not this check
  wrong_host   a canopy link on a host that is not canopy's
  unasked      the last message of a run nobody watches asks a person for a decision, with no card or approval beside it
  hands_commands  a block of shell commands handed to the person, where the reply says neither what was tried nor why only they can.
               Read off the words around the block: they speak to the person, and make it no record, example, fallback or draft.
               Over 6,205 last replies of December 2026, 17 go back. Commands in a sentence, a list or a table are let through
  not_live     a canopy-web change of this session that is waiting to merge, or merged with no deploy carrying it,
               and the reply says neither that it isn't live nor who deploys it (read off GitHub, whatever the words)

A question the agent keeps after it was sent back is let through from then on.

Whether a reply is CLEAR cannot be told this way. Over 1,187 replies an owner answered (26 Nov to 28 Dec
2026), length was the best single sign and still only doubled the chance they were lost, so it is not a check.
Nor is an approval asked for in plain words with no link: replayed, nearly every hit only described one.

It fires at most once per stop (`stop_hook_active`) and once per change for `not_live`. It fails open.

Only for an agent that asks for it: `"reply_check": true` in its repo's `config/agent.json` (`wanted`). This is the
one copy; it was kept in two agents' repos, and every change had to be carried from one to the other by hand.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from bisect import bisect_right
from itertools import islice

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from caller_context import PRESENT_ORIGINS  # noqa: E402
from open_pr_guard import written  # noqa: E402
from status_line_guard import presence  # noqa: E402

WEB = "dimagi-internal/canopy-web"
CANOPY = "canopy.dimagi.com"
_LINK = re.compile(r"https?://|\]\(/")
_TICKET = re.compile(r"https?://|\]\(|#\d+|\b[A-Z]{2,5}-\d+\b|\bT\d+\b")
_MENU = re.compile(r"(?:^|[\s(*\"“])\**(?:Settings|Members|Credentials|Account|Topology|Health|Channels?|Team|Home|"
                   r"Runners?|Machines?|Schedules?)\b[\w' *]{0,25}(?:→|›|->| > )\s*\**[A-Z][^\n.;]{0,60}")
_PRESS = re.compile(r"(?:^|[.:;]\s+|\bthen |\band |\byou (?:can |need to |should )?|^\s*(?:\d+\.|-)\s+)\**(?:Click|Press|Choose|Tick|Tap|click|press|choose|tick|tap)\s+\**[\"“]?\**(?!(?:Enter|Shift|Ctrl|Cmd|Esc|Tab|Return|(?:Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day)\b)[A-Z][^\n.;]{0,50}", re.M)
_SHIP = r"(?:merg(?:e|ed|ing)|deploy(?:ed|ing)?|ship it|(?:put|roll(?:ing)?) (?:it|this|that)[^.\n?]{0,10}(?:live|out))"
_ASKS = re.compile(r"(?<![^.\n?])[^.\n?]*(?:\b(?:want me to|should I|shall I|(?:would|if) you(?: would|['’]d)? like (?:me to|this|it)|ok(?:ay)? (?:for me )?(?:to|with me)|"
                   r"may I|can I|happy to)\b[^.\n?]{0,40}\b(?:" + _SHIP + r"|stay (?:on |here )?until)\b"
                   r"|\b(?:say|reply|answer|tell me to) (?:with )?[\"“*]*(?:merge|deploy)\b"
                   r"|\b" + _SHIP + r"\b[^.\n?]{0,40}\b(?:when you are|until you (?:confirm|say)|once you['’]ve))[^.\n?]*", re.I)
_CODE = re.compile(r"\b(?:pull requests?|PRs?|deploy\w*|CI|tests?|branch|main|ship)\b|#\d+", re.I)
# the person's say after all: they said to wait, or it is their own change
_THEIRS = re.compile(r"\b(?:hold|held|wait(?:ing)? (?:until|for|with)|until (?:the|your|after)|you (?:asked|told|said|wanted)|your (?:own )?(?:pull request|PR|branch|change))\b", re.I)
_BUILD = re.compile(r"\b(?:re)?build\b", re.I)      # "shall I build it?" asks about the work, not the deploy
_OWNERS = re.compile(r"\b(?:AWS|IAM|CloudFormation|infrastructure|deploy pipeline|permissions?|access|who (?:can|may)|secrets?|deploy-hold|"
                     r"unverified|migration\b[^.\n]{0,60}\b(?:locks?|blocks?)|downtime|needs? (?:your|an owner['’]s) (?:explicit )?yes)\b", re.I)
_START = re.compile(r"(?<![^.\n?])[^.\n?]*\b(?:(?:do you )?want me to|should I|shall I|would you like me to|ok(?:ay)? for me to)\b[^\n?]{0,160}\?", re.I)
_WORK = re.compile(r"\b(?:fix(?:es|ing)?|repair|correct|patch|updat\w+|build|ship|go ahead|make (?:both|these|those|that|the)|"
                   r"start(?=\?)|proceed|begin|implement|set (?:it|this|that) up|(?:do|add|write|change|start|start on) (?:\w+ )?(?:\d|both|these|those|it|them|this|all|that|now))\b", re.I)
_OWN_VIEW = re.compile(r"\bI (?:haven['’]t|have not) (?:started|changed|built|done|begun|touched)\b"
                       r"|\bI['’]d (?:say yes|do |start|fix|ship|recommend)|\bI['’]d suggest\b|\bI recommend\b|\bmy recommendation\b|\bI think we should\b|\blow[- ]risk\b", re.I)
# a question that may be the person's after all: who may do what, money, removal, messages, or a real choice
_PERSONS = re.compile(r"\b(?:access|approv\w+|sign[- ]?ins?|log ?ins?|keys?|costs?|spend\w*|pa(?:y|id)|delet\w+|remov\w+|drop|clos(?:e|ing)|"
                      r"e-?mails?|send|tell|messag\w+|invit\w+|publi\w+|shar(?:e|ing)|redesign|or|which|instead|scal\w+)\b|\$\d", re.I)
_PATH = re.compile(r"\S{0,200}/\S{1,200}")      # "bin/ada-close" asks nobody to close anything
# the reply says whose choice it is, or why: what it was sent back to do, or did unasked
_SAID_THEIRS = re.compile(r"\byours\b|\byour (?:choice|call|decision)\b|\byou (?:didn['’]t|did not|only) ask|\bnew (?:scope|feature|role)\b|\bpolicy\b"
                          r"|\boutage\b|\brewrite\b|\bweeks\b|\bthe second one\b|\bundone\b|\bproduction data\b|\b(?:dollars|euros)\b", re.I)
# the two made-up hosts seen, each with a page behind it: another host may be a real one (a preview, a staging copy)
_HOST = re.compile(r"https?://((?:canopy\.dimagi-ai|canopy-web\.dimagi)\.com)(?=/(?:w|agents|tasks|sessions|huddles|settings|home)\b)", re.I)
_GONE = re.compile(r"\b(?:dead|wrong|old|former|replaced|before|bug|errors?|redirects?|(?:does|did)(?:n['’]t| not) exist|no longer|never)\b|\bnow sends\b", re.I)
_OWNER = r"(?:you|Jonathan)"
_SAY_SO = r"(?:decisions?|yes|approval|answer|call|choice|judg[e]?ment|ok|okay|go-ahead|input|review|confirmation|attention|hand|help)\b"
_DECIDE = re.compile(r"\bneeds? (?:" + _OWNER + r"\b(?!['’]| to (?:be|have|sign)\b)|(?:your|Jonathan['’]s) (?:\w+ )?" + _SAY_SO + r")"
                     r"|\b(?:decisions?|questions?|call|choice) (?:for|from|is) " + _OWNER + r"\b"
                     r"|\b(?:for|waiting (?:on|for)|up to|down to) " + _OWNER + r" to (?:decide|approve|choose|confirm|answer|say)\b"
                     r"|\b(?:waits?|waiting) (?:on|for) (?:" + _OWNER + r"\b(?!['’]| to (?:be|come|sign)\b)|(?:your|Jonathan['’]s) (?:\w+ )?" + _SAY_SO + r")"
                     r"|\b(?:is|['’]s|are) up to " + _OWNER + r"\b|\bonly " + _OWNER + r" can (?!see\b|read\b|open\b|view\b)"
                     r"|\b" + _OWNER + r" needs? to (?:decide|choose|confirm|approve)\b|\bplease (?:decide|choose|confirm|approve)\b|(?:^|[.:]\s|\*\*)your call\b", re.I | re.M)
# in the words before it: not needed, or only described ("a task that needs your yes")
_NO_NEED = re.compile(r"(?:\b(?:nothing|no(?:body|ne)?|not|never|without|by|sent)\b|n['’]t\b)[^.,;:\n]{0,40}$"
                      r"|(?<!\bso )(?<!\band )\b(?:that|which|when|whenever|if|who|whether|what)\b[^.,;:\n]{0,25}$"
                      # or told of: something past, somebody else, a label on a screen
                      r"|\b(?:was|were|had|could|agents?|marked|if you)\b[^.,;:\n]{0,40}$|\bif you\b[^.;:\n]{0,40}$"
                      r"|\b(?:headings?|labels?|buttons?|status line|by state|wording|transcript|words|rules?|shows?)\b[^.\n]{0,80}$", re.I)
# in the words after it: made already
_MADE = re.compile(r"^\W{0,12}(?:nothing|none|no|nobody|0)\b|^[^.\n]{0,60}\b(?:was|were|is|are|both|all|got|has been|have been)\b[^.\n]{0,20}\b(?:answered|settled|made|given|decided|done)\b", re.I)
_LISTED = re.compile(r"/tasks/|/approvals?\b|/approve\b|/alerts?\b|/attention\b|/sessions/\w|/huddles/\w|\b(?!PR-|UTF-|ISO-|SHA-|HTTP-|RFC-|GPT-)(?:[A-Z]{2,5}-|T)\d+\b"
                     r"|\bcard \d+\b|\bon (?:your|his|her|their|the) (?:home|list)\b|\brecorded on (?:the|its) finding", re.I)
_DOC = r"[^\s`)\"']+\.(?:md|html?|pdf|docx?|pptx?|xlsx?|csv)\b"
_DISK = re.compile(r"(?<![\w/.:])(?:/tmp/|/private/tmp/|/home/)" + _DOC + r"|\b(?:saved|sits|lives|kept|stored)\b[^.\n]{0,25}"
                   r"\bon this machine\b"
                   r"|(?<!\S)`?~/" + _DOC + r"|\b(?:spec|docs?|document|draft|report|plan|comparison|write-up|summary|deck|page)\b[^\n]{0,140}"
                   r"\b(?:in|to) (?:my|the|a) (?:scratchpad|scratch folder|working folder|worktree|local file)\b"
                   r"|\bstored locally\b")
_LATER = re.compile(
    r"\b(?:ask|message|ping|remind|check back with) me\b[^.\n]{0,30}\b(?:in (?:about |around )?(?:a|an|one|two|a few|\d+) (?:few )?"
    r"(?:day|week|month|hour)|next (?:week|month)|tomorrow|on (?:Mon|Tues|Wednes|Thurs|Fri)day)"
    r"|\bI (?:haven['’]t|have not) (?:scheduled|booked)|\bno follow-?up is (?:booked|scheduled)"
    r"|\bI won['’]t (?:see|know)[^.\n]{0,30}\bunless you"
    r"|\bI (?:haven['’]t|have not) (?:yet )?seen (?:it|this|that) (?:work|happen|run)\b(?! since)"
    r"|\b(?:hasn['’]t|has not) been (?:tested|tried|seen)\b[^.\n]{0,60}\byet\b"
    r"|\bthe (?:real|first real) (?:test|proof) (?:is|comes|will)\b|\bthe proof (?:comes|will come)\b"
    r"|\bwe['’]ll (?:only )?know (?:tomorrow|tonight|next|when|once|after)\b"
    r"|\bworth checking\b[^.\n]{0,40}\bin (?:a|two|\d+) (?:day|week|month)", re.I)
_BOOKED = re.compile(r"\bI(?:['’]ve| have|['’]ll)? (?:also )?(?:booked|scheduled|set up|check(?:ed)? again|look again|read (?:it|them) again)\b"
                     r"|\b(?:check|follow-?up|run|schedule)\b[^.\n]{0,40}\b(?:runs|is booked|is scheduled|is set|will (?:run|read|check|look|tell))\b", re.I)
_BROKEN = r"(?:fail(?:s|ed|ing|ures?)?|flaky|broken|red|timed out|errors)"
_NOT_MINE = (r"(?:unrelated|pre-?existing|not (?:from |in |caused by |related to )(?:my|this|the)(?: \w+)? (?:change|fix|work|pull request)"
             r"|n['’]t (?:from|in|caused by|related to|cause)\b|nothing to do with|(?:already |also )?(?:failing |broken |red |fails? )?on `?main\b"
             r"|without my change|before I started|known issue|flaky)")
_UNFILED = re.compile(r"\b" + _BROKEN + r"\b.{0,80}" + _NOT_MINE + "|" + _NOT_MINE + r".{0,80}\b" + _BROKEN + r"\b", re.I)
_TEST = re.compile(r"\b(?:tests?|checks?|suite|CI|queue|builds?|lint)\b", re.I)
_SETTLED = re.compile(r"\b(?:I(?:['’]ve| have)?|now|is|are|was|and) (?:now |also |since )?(?:fixed|filed|opened|repaired|corrected|added a card)\b"
                      r"|\bfixed now\b|\b(?:been|got|gets) (?:fixed|repaired)\b|\bfixed (?:it|them|that)\b|^\W*fixed:|\bpass(?:es)? now\b|\bnow pass(?:es)?\b"
                      r"|\bfix is (?:merged|live|in)\b|\b(?:none|no tests?|nothing)\b[^.\n]{0,20}\b(?:is |are )?fail|\b(?:already|working) on it\b|['’]s board\b", re.I)
_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")
_NOT_LIVE = re.compile(r"\b(?:not|isn['’]t|aren['’]t|n['’]t)\b[^.\n]{0,30}\b(?:live|deployed|out)\b(?! any ?more)|\bbefore I deploy|\bno deploy\b", re.I)
_WHO = re.compile(r"\b(?:I|we|you|Hal|Ada|Eva|Echo|someone)(?:['’]ll| will| then|['’]m| am| is)?(?: then| going to)? "
                  r"(?:deploys?|deploying|starts? (?:a|the) deploy)\b|\b(?:needs|after|with|until)\b[^.\n]{0,20}\bdeploy\b", re.I)
_ITSELF = re.compile(r"\bdeploy(?:s|ed|ment)?\b[^.\n]{0,40}\b(?:without|with nothing|by itself|itself|on its own|automatically)\b"
                     r"|\b(?:automatically|itself)\b[^.\n]{0,20}\bdeploy", re.I)

SAY = {
    "no_link": "You send them to a screen without its address: {what}. Put the full https link there, and the exact words of the button.",
    "on_disk": "A document's only address is on your machine, which gets replaced: {what}. Put it where they can open it and link it.",
    "no_followup": "You leave the check for them to remember: {what}. Book a one-time follow-up now (create_schedule) and say when it "
                   "runs, or say why none is needed.",
    "unfiled": "You name a failure with nothing filed: {what}. Fix it, or file it and put the link beside it.",
    "own_call": "You ask about your own merge or deploy: {what}. If nobody told you to wait and the change is yours, that is your decision: "
                "do it, check it is live, and say so. If they did tell you to wait, or canopy's shipping.md keeps this kind of change for the owner, "
                "say that beside the question.",
    "own_start": "You recommend it and ask for a yes: {what}. If it repairs something or is a small change that can be undone, and they "
                 "asked for this work, do it now and report it. If it is something new, goes past what they asked, or they only asked for an "
                 "explanation, keep the question and say beside it what is theirs to choose.",
    "wrong_host": "This is not canopy's address: {what}. Use the link canopy gave you for it.",
    "unasked": "Nobody is watching this run, and it ends on something a person must settle: {what}. If it is yours to settle, settle it. "
               "Else put it on their list (a card waiting on them, or an approval request; find the one it already has) and give its link beside it.",
    "hands_commands": "You hand them commands to run: {what}. Try it yourself first: `canopy aws request` for an AWS step, `canopy agent cred "
                      "request` for a stored value, acting as them while they are here (the canopy:act-as-you skill), or a page in canopy "
                      "that does it. If it really is only theirs, keep the commands and say what you tried, what it answered, and why no page does it.",
    "not_live": "Merging does not deploy canopy-web, and no deploy carries {what}. Wait for the merge and deploy it now, or say it is not live and "
                "who deploys it.",
}


def _short(text: str) -> str:
    return '"' + " ".join(text.replace("*", "").split())[:110] + '"'


_QUOTED = re.compile(r"[\"“][^\"“”\n]*[\"”]")
_QUOTED_QUESTION = re.compile(r"[\"“'‘`][^\"“”'‘’`\n]*\?[\"”'’`]")


def own_words(reply: str) -> str:
    """Code, and a quoted example, are not the reply's own words. A word without an end (a data link) is cut: it is only slow."""
    return re.sub(r"```.*?```|^\s*>.*$|(?<![^\s(\[])'(?!https?:)[^'\n]{30,}'(?!\w)|(?<![^\s(\[])[\"“][^\"“”\n]{30,}[\"”]", "", re.sub(r"(\S{300})\S+", r"\1", re.sub(r"\n[ \t]*(?=\n[ \t]*\n)", "", reply)), flags=re.S | re.M)


def unasked(reply: str) -> dict:
    """{"unasked": the words}: a decision left for a person with nothing on their list beside it. For a run nobody watches."""
    body = _QUOTED.sub("", re.sub(r"`[^`\n]*`|(?<![*\w])\*[^*\n]+\*(?!\*)", "", own_words(reply)))
    for m in islice(_DECIDE.finditer(body), 200):
        line = max(body.rfind("\n", 0, m.start()) + 1, m.start() - 400)
        if not _NO_NEED.search(body[line:m.start()]) and not _MADE.search(body[m.end():m.end() + 100]) \
                and not _LISTED.search(body[line:m.end() + 700]):
            return {"unasked": _short(body[line:m.end() + 200].split("\n")[0])}
    return {}


# --- hands_commands: a block of shell commands the person is told to run ------------------------------------

_FENCE = re.compile(r"[ \t]{0,12}(`{3,}|~{3,})[ \t]*([\w+.-]{0,30})")
_SHELLS = {"bash", "sh", "shell", "zsh", "fish", "console", "terminal", "shell-session", "shellsession", "powershell", "ps1"}
_PROMPT = re.compile(r"\s*(?:[\w.-]{1,40}@[\w.-]{1,60}[ :][^%$#]{0,60}[%$#] |[$%!] )?\s*")
_PROGRAM = re.compile(r"(?:\w{1,40}=\S* +)*(?:(?:canopy|aws|gh|git|gog|gcloud|ssh|scp|sudo|curl|wget|uvx?|pipx?|pip3|python3?|node|npm|npx|pnpm|yarn|brew|apt|"
                      r"apt-get|docker|kubectl|terraform|claude|make|inv|bash|sh|zsh|cd|export|source|echo|cat|ls|rm|cp|mv|mkdir|chmod|chown|grep|tail|"
                      r"which|kill|pkill|launchctl|systemctl|defaults|security|xattr|psql|createdb)(?=\s|$)|(?:~|\.{1,2})?/?[\w.-]{1,60}/[\w./-]+(?=\s|$))")
_PROSE_END = re.compile(r"[a-z]\.$")               # "git is a tool for versions." is a sentence
_TIP = re.compile(r"canopy agent use\b")
_SIGN_IN = re.compile(r"(?:aws sso|gh auth|gcloud auth|az|gog|canopy|claude|npm) (?:application-default )?login\b[^;&|]*$")     # a browser asks for the person
_DO = r"(?:run|paste|execute|type)\b(?=\W*$|:| (?:this|that|these|those|it|them|the|both|all|two|three|one|once|in|on|from|as)\b)"
# told to run it, in one of the two lines before the block
_TOLD = re.compile(r"(?:^\W*(?:\d+\.\W*)?(?:(?:now|then|next|finally|just),? )?|[:;]\W+|\b(?:please|so|or|just) |\b(?:you|someone|somebody|Jonathan|admin(?:istrator)?|owner)\b[^.:;]{0,60}?"
                   r"\b(?:can|need to|needs to|have to|has to|should|must|could) (?!now |also )(?:\w+ )?|\byou )" + _DO, re.I)
_THEN_RUN = re.compile(r"(?:,\W+|\b(?:and|then) )" + _DO, re.I)
_NOT_YOU = re.compile(r"\b(?:I|we|(?:it|they)(?= will\b|['’]ll\b)|CI|job|script|hook|workflow|runner|agents?|users?|people|everyone|says?|said)\b(?!['’]t)", re.I)
# the sentence that leads into the block speaks to them: what they can or must do, their machine, or that this is what is left
_TO_YOU = re.compile(r"\byou(?:['’]ll)? (?:can|could|need|have to|must|should|want to)\b(?! (?:now|also|always|still)\b)|\b(?:for|needs?|waiting on|up to|over to|left to|down to) you\b"
                     r"|\b(?:on|in|from|at|with) your (?:own )?(?:\w+ )?(?:laptop|mac(?:book)?|machine|computer|desktop|terminal|shell|side|end|(?:\w+ )?(?:checkout|clone|login|profile))\b"
                     r"|\b(?:on|from|in) (?:an up-to-date|a clean|a fresh)\b|\byour (?:turn|steps?|part|move|job)\b"
                     r"|\bwhat(?:['’]s| is) left\b|\b(?:last|next|final|only|remaining) (?:steps?|commands?|things?)(?: (?:is|are))?(?: now)?\W*$|\b(?:steps?|commands?|things?) (?:(?:is|are) )?(?:left|remain\w*|to (?:do|run))\b", re.I)
_VERBS = (r"(?:re-?)?(?:run|paste|execute|type|enter|use|apply|do|deploy|bake|install|start|launch|kick off|finish|complete|set|sign in|log in|copy|try|update|upgrade|"
          r"create|build|release|publish|push|merge|delete|remove|send|seed|open|approve|switch|restore|put)")
_ORDER = re.compile(r"(?:^\W*(?:\d+\.\W*)?|[,:;]\W+|\b(?:then|please|and|so) )(?:(?:now|then|next|first|finally|just|please|so),? ){0,3}" + _VERBS
                    + r" (?:this|that|these|those|it|them|the|both|all|your|a|an|one|two|three|with|in|on|from|again|back)\b", re.I)
_TITLE = re.compile(r"\W*(?:(?:needs?|waiting on|for|over to|up to) you\b|your (?:turn|steps?|part|move)\b|(?:\w+ ){1,4}(?:for|needs?|on|to) you\b|what you (?:need|have) to do\b).{0,30}$", re.I)
# a record of what ran, or how a thing works
_RAN = re.compile(r"\b(?:I|we|it|they|this|that|which|CI|job|script|hook|workflow|runner|agents?|users?|people|everyone|team|deploy|\w+s)(?:['’]\w+)? "
                  r"(?:(?:now|then|also|just|will|would|already|first|have|has|had|only|always) ){0,2}(?:ran|runs?|uses?|used|did|does|tried|executed|checked|started|calls?|called|added|wrote|changed|made|"
                  r"prints?|printed|shows?|showed|says?|said|returned|sent|fail(?:s|ed)|stopped|broke)\b|\b(?:uses|used|runs|ran) (?:this|these|the)\b|\bwas (?:run|started|installed|built)\b|\b(?:command|block|line)s? (?:it|I|we|they|that)\b", re.I)
_NEVER = re.compile(r"(?:n['’]t|\b(?:not|never|no need|nothing))\b(?: \w+){0,3}$", re.I)       # up to the verb: "you don't have to run"
_RETURNED = re.compile(r"\W*(?:that|it|this|they|both|all)(?: \w+)? (?:returned|printed|passed|gave|came|worked|succeeded|failed|took|finished|ran)\b", re.I)
# for another day, as they like, or an example. "If you have a minute" is none of these
_POLITE = re.compile(r"\b(?:if|when(?:ever)?) (?:you (?:have|get|find) (?:a|one|some|the|five|ten|two)\b[^,.:;]{0,30}|(?:you(?:['’]re| are)|that(?:['’]s| is)|it(?:['’]s| is)) (?:next |back |ready|ok|okay|fine|at |near )[^,.:;]{0,40})", re.I)
_SOME_DAY = re.compile(r"\b(?:if|in case|when(?:ever)? you (?:want|need|set up)|whenever|next time|any ?time|ever|later|for reference|in (?:the )?future|from now on|going forward|"
                       r"should (?:it|this|that|they|you)|to (?:undo|roll|revert|switch back|go back|turn)|for example|e\.g\.|example|says?|said|tells?|prints?|shows?)\b", re.I)
_AS_LIKED = re.compile(r"\byourself\b|\bif you(?:['’]d)? (?:ever|want|like|prefer|rather)\b|\bif (?:it|this|that)\b[^.]{0,40}\bagain\b|\boptional", re.I)
_SOME_DAY_TITLE = re.compile(r"\W*(?:if|in case|whenever|next time|to (?:undo|roll|revert)|undo|rollback|optional|examples?)\b.{0,80}$", re.I)
_PAGE = re.compile(r"\b(?:README|runbook)\b")       # a draft of a page, or what one says
_TEXT = r"[^.?!\n]{0,60}\b(?:page|README|guide|docs?|documentation|instructions|post|e-?mail|message|announcement|runbook|article|section|note|text|draft)\b(?! (?:PR|pull))"
_DRAFTED = re.compile(r"\b(?:here(?:['’]s| is)|below is|I(?:['’]ve| have)? (?:wrote|written|drafted)|this is) (?:the|a|an|your|my)\b" + _TEXT, re.I)
_WANTS_TEXT = re.compile(r"\b(?:write|draft|reword|rewrite|edit|prepare|make|create)\b" + _TEXT, re.I)
# what was tried and what it answered, or why it is only theirs. "I tried the tests and they pass" is neither
_NO = (r"(?:refus(?:ed|es|al)|den(?:ied|ies)|blocked|blocks|rejected|forbidden|fail(?:ed|s)|unauthori[sz]ed|not (?:allowed|authori[sz]ed|permitted)|AccessDenied\w*|40[13]|"
       r"no (?:access|permission|rights?|page|way)|can(?:['’]t|not)|could(?:n['’]t| not)|(?:did|does|would)(?:n['’]t| not)|asks? for|needs? (?:a|an|your|the)|passkey|fingerprint)")
_TRIED = re.compile(r"\bI(?:['’]ve| have)? (?:also )?(?:tried|checked (?:both|every|all)|asked (?:for|canopy|AWS))\b[^.\n]{0,160}?(?:\. (?:It|That|They|Both|AWS|But)\b[^.\n]{0,100}?)?\b" + _NO + r"\b"
                    r"|\b(?:refused|denied|blocks?|blocked|rejected|stop(?:s|ped)?|turned) (?:me|(?:any |all )?agents?)\b|\bI(?: was|['’]m| am) (?:refused|denied|blocked|not allowed)\b"
                    r"|\bmy (?:\w+ )?(?:request|call|try|attempt)s? (?:was|were|got) (?:refused|denied|blocked|rejected)\b"
                    r"|\b(?:canopy (?:aws|agent cred) request|came back|answered|replied|returned|responded)\b.{0,60}?\b(?:AccessDenied\w*|access denied|denied|refused|rejected|forbidden|40[13]|not (?:allowed|authori[sz]ed|permitted))\b"
                    r"|\bno page (?:does|for|can|in canopy|that)\b"
                    r"|\b(?:agents|my (?:role|login|access)) (?:can['’]t|cannot|may not|(?:is|are)(?:n['’]t| not) allowed|(?:is|are) blocked)\b"
                    r"|\b(?:only (?:you|an? (?:\w+ )?(?:owner|admin\w*)) can|has to be (?:you|an? (?:\w+ )?(?:owner|admin\w*)))\b[^.\n]{0,60}(?:\b(?:because|since|as)|[:;,—]) ?(?:it|the|that|they|AWS|your|no|agents?)\b"
                    r"|\bor\b[^\n]{0,80}/approvals/\d", re.I)
_WANTS_THEM = re.compile(r"\b(?:what|which|give|send|show|paste)\b[^.?!\n]{0,40}\b(?:commands?|one-liner|snippet)\b|\bwhat (?:do|should|can|must) I (?:run|type|paste|do)\b"
                         r"|\bhow (?:do|can|should|would) (?:I|we) (?!(?:even |really |ever )?(?:know|tell|see|find out|make sure|be sure|avoid|prevent|stop|trust|decide)\b)"
                         r"|\b(?:tell|show|teach|explain|remind|walk)\b[^.?!\n]{0,30}\bhow (?:to|I (?:can|could|should|would))\b|^\W*how to\b"
                         r"|\b(?:write|make|create|draft|give|build|need|want)\b[^.?!\n]{0,40}\b(?:script|one-liner|alias|snippet)\b"
                         r"|\b(?:commands?|blocks?|lines?|something) (?:for \w+ )?to (?:run|paste)\b|\bexact (?:commands|steps)\b|\b(?:reply|answer|come back) with\b[^.?!\n]{0,60}\b(?:commands|steps)\b|\b(?:give|send|show|tell) me (?:the|all the|those) steps\b"
                         r"|\bI(?:['’]ll| will| can| want to|['’]d (?:like|prefer|rather)(?: to)?) (?:run|paste|do) (?:it|this|that|them)\b(?! (?:at|with|through|via|as|in the)\b)", re.I)
_UNWANTED = re.compile(r"\b(?:why|stop|no more|not|never)\b|n['’]t\b", re.I)
_PASTED = re.compile(r"\w@[\w.-]{1,60}[ :][^\n%$#]{0,60}[%$#] |^\$ \w|\bcommand not found\b|<bash-(?:input|stdout|stderr)>", re.M)


def _fenced(reply: str):
    """(language, lines, the prose before it in the whole reply, the prose since the last block, the line after it) for each block."""
    found, prose, since, block = [], [], [], None
    for line in reply.splitlines():
        m = _FENCE.match(line)
        if block:
            if m and m.group(1).startswith(block[0]) and not m.group(2):
                found.append([block[1], block[2], len(prose), since, ""])
                since, block = [], None
            else:
                block[2].append(line)
        elif m and "`" not in line[m.end():]:
            block = (m.group(1), m.group(2).lower(), [])
        elif line.strip() and not line.lstrip().startswith(">"):
            line = _QUOTED.sub("", line[:3000])
            if found and not since:
                found[-1][4] = line
            prose.append(line)
            since.append(line)
    if block:
        found.append([block[1], block[2], len(prose), since, ""])
    return found, prose


def _first_command(lang: str, lines: list) -> str:
    """The first command of a block of shell commands, past a `cd`. "" for anything else, and for the tip that switches agents."""
    lines = [c for c in (_PROMPT.sub("", line[:500], count=1).rstrip() for line in lines) if c and not c.startswith("#")]
    if not lines or all(_TIP.match(c) or _SIGN_IN.match(c) for c in lines) or re.match(r"/[\w:-]+(?:\s|$)", lines[0]):
        return ""
    if lang not in _SHELLS and (lang not in ("", "text", "txt", "plaintext") or not _PROGRAM.match(lines[0]) or _PROSE_END.search(lines[0])):
        return ""
    return re.split(r"[;|]|&&", next((c for c in lines if not c.startswith("cd ")), lines[0]))[0]


def _told_to_run(since: list, after: str) -> bool:
    """Do the words around the block hand it to the person? Not when they make it a record, an example, a fallback or a draft."""
    if any(_SOME_DAY_TITLE.match(line) for line in since[-2:-1]) or any(_PAGE.search(line) for line in since[-3:]) or _RETURNED.match(after):
        return False
    said = [s for s in _SENTENCE.split("\n".join(_POLITE.sub("", line[-600:]) for line in since[-2:])) if re.search(r"\w", s)]
    for one in said:
        m = _TOLD.search(one) or _THEN_RUN.search(one)
        if m and not _NEVER.search(one[:m.end()]) and not _SOME_DAY.search(one[:m.start()]) and not _AS_LIKED.search(one) \
                and not (m.re is _THEN_RUN and _NOT_YOU.search(one[:m.start()])):
            return True
    lead = said[-1] if said else ""
    shown = _SOME_DAY.search(lead) or _AS_LIKED.search(lead) or _RAN.search(lead) or _NEVER.search(re.split(r"\b(?:this|these|it)\b", lead)[0].strip())
    if not shown and (any(_TITLE.match(line) for line in since[-2:]) or lead.rstrip("* ").endswith(":") and (_TO_YOU.search(lead) or _ORDER.search(lead))):
        return True
    first = _SENTENCE.split(after[:300])[0]
    return bool(re.match(r"\W*(?:please |then |now )?(?:run|paste) (?:this|that|these|those|it|them)\b", first, re.I)) \
        and not first.rstrip("* ").endswith(":") and not _AS_LIKED.search(first)


def hands_commands(reply: str, person: str = "") -> dict:
    """{"hands_commands": the first command}: shell commands the person is told to run, unless they asked for them, or it says what was tried."""
    person = person[:20_000]
    if _PASTED.search(person) or any((m := _WANTS_THEM.search(s)) and not _UNWANTED.search(s[:m.start()])
                                       for s in _SENTENCE.split(person)):
        return {}
    text_wanted = _WANTS_TEXT.search(person)
    blocks, prose = _fenced(reply)
    for lang, lines, at, since, after in blocks:
        if not (what := _first_command(lang, lines)) or not _told_to_run(since, after) or _TRIED.search("\n".join(prose[max(0, at - 12):at + 4])):
            continue
        title = next((line for line in reversed(prose[max(0, at - 12):at]) if line.startswith("#")), "")
        if _DRAFTED.search("\n".join(prose[max(0, at - 12):at])) or text_wanted and title and not re.search(r"\b(?:you|your|next|left)\b", title, re.I):
            continue
        return {"hands_commands": _short(what)}
    return {}


def _last_said(data: dict) -> str:
    """The last three things a person (or the agent that sent the work) wrote here: "yes" answers for the one before it. "" when unreadable."""
    try:
        with open(data["transcript_path"], encoding="utf-8", errors="replace") as fh:
            return "\n".join(said[:6000] for said in written(fh)[-3:])
    except Exception:  # noqa: BLE001 -- then the reply alone is read
        return ""


def unattended(session: str, env=os.environ) -> bool:
    """Is it known that nobody watches this turn? Fleet machines keep no presence record: there the turn's envelope says it."""
    if record := presence(session):
        return not record.get("present")
    try:
        with open(env.get("CANOPY_CALLER") or "", encoding="utf-8") as fh:
            origin = (json.load(fh).get("trigger") or {}).get("origin")
    except (OSError, ValueError, AttributeError):
        return False
    return bool(origin) and origin not in PRESENT_ORIGINS


def _told_gone(body: str, m) -> bool:
    """Does the reply say that this address is the wrong one? In its own sentence, or in the next one when that is about an address:
    "wrong" or "before" about something else is no excuse for a dead link."""
    after = re.split(r"(?<=[.!?])\s|\n", body[m.end():m.end() + 130].partition("\n\n")[0], maxsplit=1)
    beside = after[1] if len(after) > 1 and re.search(r"\b(?:address|links?|hosts?|URLs?|domain)\b", after[1], re.I) else ""
    return bool(_GONE.search(body[max(0, m.start() - 90):m.start()] + " " + after[0]) or _GONE.search(beside))


def text_problems(reply: str) -> dict:
    """{check: the words that tripped it}, for the checks the reply alone answers."""
    found = {}
    body = own_words(reply)
    for para in re.split(r"\n\s*\n", body):
        if "no_link" not in found and not _LINK.search(para):
            m = _MENU.search(para) or (None if _LINK.search(body) else _PRESS.search(para))
            if m:
                found["no_link"] = _short(m.group(0))
        if "on_disk" not in found and not _LINK.search(para) and (m := _DISK.search(para)):
            found["on_disk"] = _short(m.group(0))
        said = _SENTENCE.split(para)
        for i, one in enumerate(said):
            near = " ".join(said[i:i + 2])      # filed in the same breath: a link earlier on is about something else
            if "unfiled" not in found and _TEST.search(one) and (m := _UNFILED.search(near)) and not _TICKET.search(near) \
                    and not _SETTLED.search(near):
                found["unfiled"] = _short(m.group(0))
    body = _QUOTED_QUESTION.sub("", body)
    m = next((m for m in _ASKS.finditer(body) if not _BUILD.search(m.group(0))
              and not _OWNERS.search(near := body[max(0, m.start() - 250):m.end() + 150])
              and not _THEIRS.search(near) and _CODE.search(near)), None)
    if m:
        found["own_call"] = _short(m.group(0))
    elif m := next((m for m in _START.finditer(body) if _WORK.search(m.group(0))
                    and _OWN_VIEW.search(body[max(0, m.start() - 600):m.end() + 300])
                    and not any(r.search(_PATH.sub("", body[max(0, m.start() - 120):m.end() + 120])) for r in (_PERSONS, _OWNERS, _THEIRS))
                    and not _SAID_THEIRS.search(body[max(0, m.start() - 600):m.end() + 300])), None):
        found["own_start"] = _short(m.group(0))
    wrong = (m.group(1) for m in _HOST.finditer(body) if m.group(1).lower() != CANOPY
             and not _told_gone(body, m))
    if host := next(wrong, None):
        found["wrong_host"] = _short(host)
    if (m := _LATER.search(body)) and not _BOOKED.search(body):
        found["no_followup"] = _short(m.group(0))
    return found


# --- not_live: what this session merged against what is deployed -------------------------------------------

# in what `_run` leaves of a command: quoted text and notes are gone, so the words are a call, whatever stands before them
_CREATE = re.compile(r"\bgh\b[^\n|;&]{0,400}\bpr\s+(?:create|merge)\b"
                     r"|\bgh\s+api\b(?=[^\n]{0,2000}(?:\s-[fF]\b|field\b|--input\b|POST\b|PUT\b|graphql))"
                     r"[^\n]{0,2000}(?:/pulls(?![\w/?])|/merge\b|PullRequest)")
#: what runs the text it is given
_SHELL = r"(?<![\w.-])(?:(?:ba|z)?sh|eval|ssh|su|flock|watch)\b"
_FED = re.compile(r"(?<!<)<<(?!<)-?[ \t]{0,3}\\?(['\"]?)([A-Za-z_][\w-]{0,60})\1")
_MUTATION = re.compile(r"\bmutation\b.{0,500}PullRequest", re.S)
_PR = re.compile(r"(?:github\.com/|repos/)?" + WEB + r"(?:/pulls?/|#)(\d+)")
_NUMBER = re.compile(r"\bpr\s+merge\s+(?:-\S+\s+)*(\d+)\b")


def _run(command: str) -> str:
    """The command without what it only carries: a script it writes or feeds in, and quoted text that runs nothing."""
    command = _without_fed(command[:50_000].replace("\\\n", " "))
    command = re.sub(_SHELL + r"(?:[ \t]+[^\s'\"|;&]{1,80}){0,5}[ \t]+(['\"])(.*?)\1", r"; \2 ;", command, flags=re.S)
    command = re.sub(r'\\.|"(?:[^"\\]|\\.)*"|\'[^\']*\'', _unquoted, command, flags=re.S)
    return re.sub(r"(?m)(?:^|(?<=\s))#.*$", "", command)


def _without_fed(command: str) -> str:
    """Drops the lines a `<<WORD` feeds in, unless a shell runs them. No line that ends it: it was a shift, not that."""
    if "<<" not in command:
        return command
    lines, ends = command.split("\n"), {}
    for i, line in enumerate(lines):
        ends.setdefault(line.strip(), []).append(i)
    out, i = [], 0
    while i < len(lines):
        out.append(lines[i])
        at = i
        for m in _FED.finditer(lines[i][:5000]):
            after = ends.get(m.group(2), [])
            k = bisect_right(after, at)
            if k < len(after):
                if re.search(_SHELL, lines[i][:m.start()]):
                    out += lines[at + 1:after[k]]
                at = after[k]
        i = at + 1
    return "\n".join(out)


def _unquoted(m) -> str:
    """Of quoted text only what is still a part of the call: one word (an address), what `$(…)` runs, a merge by GraphQL."""
    said = m.group(0)
    if said[0] == "\\":
        return said
    double, said = said[0] == '"', said[1:-1]
    if double and "$(" in said and ")" in said[said.index("$("):]:
        return said[said.index("$("):said.rindex(")") + 1]
    if _MUTATION.search(said[:3000]):
        return "PullRequest"
    return said if not re.search(r"\s", said) else "''"


def web_prs(lines) -> list:
    """canopy-web pull requests this session's `gh pr create|merge` calls printed or named."""
    calls, prs = set(), []
    for line in lines:
        if "tool_use" not in line and "tool_result" not in line:
            continue
        try:
            content = (json.loads(line).get("message") or {}).get("content")
        except (ValueError, AttributeError):
            continue
        for b in content if isinstance(content, list) else []:
            if not isinstance(b, dict):
                continue
            seen = ""
            if b.get("type") == "tool_use":
                seen = str((b.get("input") or {}).get("command") or "")
                if not re.search(r"\bgh\b", seen):
                    continue
                seen = _run(seen)
                if not _CREATE.search(seen):
                    continue
                calls.add(b.get("id"))
                if WEB in seen:
                    prs += [n for n in _NUMBER.findall(seen) if n not in prs]
            elif b.get("type") == "tool_result" and b.get("tool_use_id") in calls:
                c = b.get("content")
                seen = "\n".join(str(p.get("text") or "") for p in c if isinstance(p, dict)) if isinstance(c, list) else str(c or "")
            prs += [n for n in dict.fromkeys(_PR.findall(seen)) if n not in prs]
    return prs


def gh(*args):
    r = subprocess.run(["gh", "api", *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=6)
    return json.loads(r.stdout)


def undeployed(numbers: list, api=gh) -> list:
    """The ones waiting to merge, and the merged ones no finished, running or queued deploy carries.
    Unreadable counts as deployed."""
    prs = [(n, api(f"repos/{WEB}/pulls/{n}")) for n in numbers[-3:]]
    still_open = [n + " (not merged yet)" for n, pr in prs if pr.get("state") == "open" and not pr.get("draft")]
    merged = [(n, pr["merge_commit_sha"]) for n, pr in prs if pr.get("merged_at") and pr.get("merge_commit_sha")]
    if not merged:
        return still_open
    runs = api(f"repos/{WEB}/actions/workflows/deploy-labs.yml/runs?per_page=8")["workflow_runs"]
    head = next((r["head_sha"] for r in runs if r.get("conclusion") in (None, "success")), "")
    if not head:
        return still_open
    return still_open + [n for n, sha in merged if api(f"repos/{WEB}/compare/{sha}...{head}").get("status") not in ("ahead", "identical")]


def _first_time(session: str, numbers: list, kind: str = "agent-not-live") -> list:
    """The ones not seen before in this session. For a change: once for a change waiting to merge, once more when it has merged: `undeployed` marks the waiting ones."""
    path = os.path.join(tempfile.gettempdir(), kind, re.sub(r"\W", "_", session)[:80] or "unknown")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a+", encoding="utf-8") as fh:
        fh.seek(0)
        old = fh.read().splitlines()
        new = [n for n in numbers if n not in old]
        fh.write("".join(n + "\n" for n in new))
    return new


def problems(data: dict, api=gh) -> dict:
    reply = str(data.get("last_assistant_message") or "")
    if data.get("stop_hook_active") or not reply.strip():
        return {}
    session = str(data.get("session_id") or "")
    found = text_problems(reply)
    if unattended(session):
        found.update(unasked(reply))
    if "```" in reply or "~~~" in reply:
        found.update(hands_commands(reply) and hands_commands(reply, _last_said(data)))
    # asked again after it was sent back: the agent looked at it and kept it
    found = {k: v for k, v in found.items() if k not in ("own_call", "own_start", "unasked", "hands_commands")
             or _first_time(session, [k + " " + " ".join(re.findall(r"\w+", v.lower())[-5:])], "agent-kept-questions")}
    try:
        with open(data["transcript_path"], encoding="utf-8", errors="replace") as fh:
            prs = web_prs(fh)
        told = _WHO.search(reply) or (_NOT_LIVE.search(reply) and not _ITSELF.search(reply))
        if prs and not told:
            late = _first_time(session, undeployed(prs, api))
            if late:
                found["not_live"] = ", ".join("#" + n for n in late)
    except Exception:  # noqa: BLE001 -- no transcript, no GitHub: the other checks still stand
        pass
    return found


def wanted(env=os.environ) -> bool:
    """Does this session's agent ask for the check?"""
    repo = env.get("CLAUDE_PROJECT_DIR", "")
    if not env.get("CANOPY_AGENT", "").strip() or not repo:
        return False
    with open(os.path.join(repo, "config", "agent.json"), encoding="utf-8") as fh:
        return json.load(fh).get("reply_check") is True


def main() -> int:
    try:
        if not wanted():
            return 0
        found = problems(json.load(sys.stdin))
        if found:
            print(json.dumps({"decision": "block", "reason": "Before this reply goes out:\n" + "\n".join(
                "- " + SAY[k].format(what=v) for k, v in found.items()) +
                "\nThen send the whole reply again, corrected, without mentioning this check."}))
    except Exception:  # noqa: BLE001 -- a broken check never keeps a turn from ending
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
