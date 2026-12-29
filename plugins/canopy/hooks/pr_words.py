"""Does a closing message say who an open PR waits for? The words `open_pr_guard.py` accepts.

A sentence counts only when it is about the PR: it names it (number, link, "the PR"), it speaks of merging or
deploying, or it follows on from a sentence that names it (its name, then "Shall I go ahead?"). A sentence about
something else that also waits for the person ("once you have given me access to the drive") does not.
"""
import re

_I = re.I
_REF = re.compile(r"github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)"
                  r"|\b(?:PRs?|pull requests?)\s*((?:(?:,|and|&|or|/)?\s*#?\d+\b)+)|#(\d+)\b", _I)
_GENERIC = re.compile(r"\b(?:PRs?|pull requests?)\b", _I)
_PLURAL = re.compile(r"\b(?:both|them|they|these|all|each|PRs|pull requests)\b", _I)
_PRONOUN = re.compile(r"(?:it|this|that|they|these|both|each|which)\b", _I)
#: Between a PR's name and "Shall I go ahead?" there is often a word on its checks.
_ITS_CHECKS = re.compile(r"\b(?:checks?|tests?|CI|green|conflicts?)\b", _I)
_ONLY_A_POINTER = re.compile(r"(?:https?|here|link|PRs?|pull requests?|[\W_\d])*", _I)

#: Letting a change out. "Publish", "release" and "ship" are said of other things too, so there the object counts.
_SHIP = re.compile(
    r"\bmerg(?:e|es|ing)\b|\b(?:be|get) merged\b|\bdeploy(?:s|ing|ed)?\b"
    r"|\b(?:put|putting|go|goes|going|make|set|take|be|want)\b[^.!?]{0,60}\blive\b"
    r"|\b(?:ship|publish|release)(?=\s+(?:it|this|that|them|these|both|now|the (?:change|fix|update|new version|PR|pull request)"
    r"|to (?:main|prod|production))\b|\s*(?:[,.;:?!)]|$))", _I)
_ASKS = re.compile(
    r"^(?:ok(?:ay)?|ready|merge|deploy|publish|ship|release|put|go)\b"
    r"|\b(?:shall|should|may|can|do) I\b|\b(?:can|could|will|would|do) you\b|\byou (?:want|like|prefer)\b|\bwant (?:me|it|this|to)\b"
    r"|\b(?:ok(?:ay)?|happy|good) (?:to|for|with|if)\b|\blet me know\b|\bany reason\b", _I)

_YES = r"(?:go(?:[- ]ahead)?|yes|ok(?:ay)?|approval|word|say-so|sign-off|decision|review|call|answer|eyes)"
_VERDICT = r"(?:approve|confirm|review|decide|merge|agree|say|check|test|try|look)"
#: It waits for the reader.
_WAITS_FOR_YOU = re.compile(
    r"\b(?:once|when|until|till|after|before|unless|if) you(?:"
    r" (?:say|tell|give|approve|confirm|agree|ok(?:ay)?|decide|answer|review|merge|sign off|are (?:happy|ready|ok(?:ay)?))"
    r"|(?:'ve| have) (?:said|told|given|approved|confirmed|agreed|ok(?:ay)?ed|decided|answered|reviewed|merged|signed off|had a look)"
    r"|'re (?:happy|ready|ok(?:ay)?))\b"
    r"|\b(?:wait(?:s|ing)?|need(?:s|ed)?|hold(?:s|ing)?|held|await(?:s|ing)?|pending|requires?)\b[^.!?]{0,40}\byour (?:[\w-]+ )?" + _YES + r"\b"
    r"|\bwait(?:s|ing)? (?:on|for) you\b(?! (?:for|to (?!" + _VERDICT + r")))"
    r"|\b(?:(?:ready|there|open) for|needs?|(?:wait(?:s|ing)?|blocked) (?:on|for)) you to " + _VERDICT + r"\b"
    r"|\bblocked on you\b|(?:^|[,;:] )you (?:approve|decide|merge)\b|\bin your hands\b|\bover to you\b|\byour call\b|\bup to you\b"
    r"|\byours to (?:approve|merge|decide|review)\b"
    r"|\b(?:open|unmerged)\b[^.!?]{0,20}\b(?:on purpose|deliberately)\b|\bdeliberately (?:left )?(?:open|unmerged)\b"
    r"|\byou (?:asked|told|wanted) me (?:not to|to (?:leave|hold|wait|keep))\b|\byou said (?:not to|to (?:leave|hold|wait|keep)|don't)\b"
    r"|\b(?:open|unmerged|(?:not|n't) merged?)\b[^.!?]{0,20}\bas you (?:asked|said|wanted)\b", _I)
_SAY_GO = (r"(?:say|reply|answer|give me)\s+(?:with\s+)?(?:a\s+|the\s+|your\s+)?[\"']?"
           r"(?:go(?: ahead)?|yes|ok(?:ay)?|word|merge|ship|publish|deploy|approved?|put it live)\b[\"']?")
#: Told what to do: at the start of a clause, and not a form's own words ("it now says: answer yes or no").
_TELLS_YOU = re.compile(
    r"(?:^|[,;:(\u2013\u2014-]\s*|\b(?:and|or|so|then|please|just)\s+)(?:" + _SAY_GO +
    r"|(?:tell|ask) me (?:to\b|when (?:to|I (?:can|should|may))\b|(?:if|whether) (?:I (?:should|can|may)|to)\b)"
    r"|let me know (?:when|if|whether|once) (?:to|I (?:should|can|may)|you(?:'re| are) (?:ok(?:ay)?|happy))\b"
    r"|(?:approve|confirm|review and (?:approve|merge))\b)", _I)
_QUOTES_SOMETHING = re.compile(r"\b(?:says?|reads?|asks?|shows?)\W*$", _I)
_END = r"\s*(?:[.,;:!?)]|$|and I(?:'ll| will) (?:do it|do that|go ahead|proceed|continue)\b)"
#: Says it without naming anything, so it can only be about what was just named; with an object it is about that.
_BARE = re.compile(
    r"\b(?:shall|should|may|can) I (?:go ahead|proceed|do it|do that|continue)(?: with (?:it|this|that|them))?\s*(?:[,.?]|$)"
    r"|^(?:ok(?:ay)?|good|ready) to (?:go ahead|proceed)\s*\?"
    r"|^(?:(?:I'm|I am|I|we|still|now|only)\s+)*(?:need|wait(?:ing)? (?:for|on)|await(?:ing)?|pending) your (?:[\w-]+ )?" + _YES + _END +
    r"|^(?:(?:I'm|I am|now)\s+)?(?:waiting (?:on|for)|over to) you" + _END +
    r"|^(?:please |just )*" + _SAY_GO + r"(?: or (?:no|not))?" + _END +
    r"|^(?:please |just )*(?:approve|confirm)(?: (?:it|this|that|them))?" + _END +
    r"|^(?:your call|up to you)" + _END, _I)

_HOLDS = re.compile(r"\b(?:wait(?:s|ing)?|await(?:s|ing)?|on hold|held|parked|pending|unmerged|not merged|on purpose"
                    r"|(?:left|leaving|stays?|kept|keeping|remains?)\b[^.!?]{0,30}\bopen)\b", _I)
_NEEDS = re.compile(r"\b(?:needs?|until|once|when|unless)\b", _I)
_CARD = re.compile(r"\b(?:card|board|board task|the ask)\b|/tasks/|\b(?!UTF|SHA|ISO)[A-Z][A-Z0-9]*-\d+\b")
_MACHINE = re.compile(r"\b(?:CI|GitHub|checks?|tests?|queue|build|deploy|runner|workflow|main|it|this|that|everything)\b", _I)
_WAITS_FOR_MACHINE = re.compile(r"\b(?:wait\w*|await\w*|on hold|held|pending|until|once)\b[^.!?]{0,30}"
                                r"\b(?:CI|GitHub|checks?|tests?|queue|build|deploy|runner|workflow)\b", _I)
#: A person's decision, the reader's or somebody else's.
_A_PERSONS_WORD = re.compile(
    r"(?:\b[\w.-]+(?:'s|s')|\byour) (?:[\w-]+ )?" + _YES + r"\b"
    r"|\b(?:until|once|when|unless|for|on) (?:the |an? )?(?!(?:the|an?|to|I|we)\b)[\w-]+(?: (?!to\b)[\w-]+)? "
    r"(?:(?:approve|decide|confirm|agree|merge)s?|says (?:yes|go|so)|signs off|to (?:approve|decide|confirm|merge|review|say))\b"
    r"|\b(?:approval|decision|yes|go-ahead|ok|sign-off|review) (?:from|by) (?:the |an? )?[\w-]+"
    r"|\b(?:needs?|waits? (?:for|on)|waiting (?:for|on)|awaits?) (?:the |an? )?(?:owner|person|human|admin|maintainer|reviewer)\b", _I)


def sentences(text: str) -> list:
    text = re.sub(r"```.*?(?:```|\Z)", "\n", text or "", flags=re.S).replace("\u2019", "'").replace("\u201c", '"').replace("\u201d", '"')
    parts = re.split(r"\n+|(?<=[.!?])[\"')]?\s+", re.sub(r"[*`]+|(?<!\w)_+|_+(?!\w)", "", text))
    return [p for p in (re.sub(r"^\s*(?:[-+>#]+\s+|\d+[.)]\s+)*", "", part).strip() for part in parts) if p]


def _named(sentence: str, prs: list) -> set:
    """The PRs of ``prs`` a sentence names, and None for another one. A bare "#3" may be a step or a question."""
    found: set = set()
    for owner, repo, number, listed, bare in _REF.findall(sentence):
        if number:
            found |= {pr for pr in prs if pr == (owner, repo, number)} or {None}
        for n in re.findall(r"\d+", listed) or ([bare] if bare else []):
            found |= {pr for pr in prs if pr[2] == n} or ({None} if listed else set())
    return found


class _Message:
    def __init__(self, text: str, prs: list):
        self.said = sentences(text)
        self.names = [_named(s, prs) for s in self.said]

    def is_named(self, i: int, pr) -> bool:
        """The sentence names this PR, or says "the PR" where no other is meant."""
        return pr in self.names[i] or bool(_GENERIC.search(self.said[i]) and self.may_mean(i, pr))

    def may_mean(self, i: int, pr) -> bool:
        """A sentence with no PR's name in it: could its "it" be this one? The nearest PR named before it is meant."""
        if self.names[i]:
            return pr in self.names[i]
        before = [n for n in self.names[:i] if n]
        if not before or (_PLURAL.search(self.said[i]) and any(pr in n for n in before)):
            return True
        nearest = next((n for n in reversed(before) if n != {None}), before[-1])
        return pr in nearest

    def follows(self, i: int, pr) -> bool:
        """The sentence stands right beside one that names this PR."""
        if self.names[i]:
            return pr in self.names[i]
        for j in range(i - 1, -1, -1):
            if self.names[j] or _GENERIC.search(self.said[j]):
                return self.is_named(j, pr) or (bool(_PLURAL.search(self.said[i])) and self.may_mean(i, pr))
            if not (_PRONOUN.match(self.said[j]) or _ITS_CHECKS.search(self.said[j])):
                return False
        # Nothing before it: the PR may come right after ("Shall I go ahead? The change is in ...").
        if i + 1 == len(self.said) or pr not in self.names[i + 1]:
            return False
        return i == 0 or bool(_ONLY_A_POINTER.fullmatch(_REF.sub("", self.said[i + 1])))


def _tells(sentence: str) -> bool:
    return any(not _QUOTES_SOMETHING.search(sentence[:m.start()]) for m in _TELLS_YOU.finditer(sentence))


def _asks_you(m: _Message, i: int, pr) -> bool:
    s = m.said[i]
    if m.is_named(i, pr) or (_SHIP.search(s) and m.may_mean(i, pr)):
        if _WAITS_FOR_YOU.search(s) or _tells(s) or (s.rstrip("\"') ").endswith("?") and _ASKS.search(s)):
            return True
    return bool(_BARE.search(s) or (_PRONOUN.match(s) and _WAITS_FOR_YOU.search(s))) and m.follows(i, pr)


def _is_carried(m: _Message, i: int, pr) -> bool:
    s = m.said[i]
    if s.endswith("?") or not (m.is_named(i, pr) or (_PRONOUN.match(s) and m.follows(i, pr))):
        return False
    holds = _HOLDS.search(s)
    if (holds or _NEEDS.search(s)) and any(not _MACHINE.search(w.group(0)) for w in _A_PERSONS_WORD.finditer(s)):
        return True
    beside = m.said[i + 1] if i + 1 < len(m.said) and not m.names[i + 1] else ""
    return bool(holds and not _WAITS_FOR_MACHINE.search(s) and _CARD.search(s + "\n" + beside))


def told(text: str, pr, prs: list, present: bool) -> bool:
    """The message says that ``pr``, one of the ``prs`` this session opened, waits for a person. A question or a
    "tell me" counts only with somebody ``present`` to answer it; that a person's decision or a board card carries
    it counts either way."""
    m = _Message(text, prs)
    return any(_is_carried(m, i, pr) or (present and _asks_you(m, i, pr)) for i in range(len(m.said)))
