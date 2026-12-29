"""Does a closing message say who an open PR waits for? The words `open_pr_guard.py` accepts.

A sentence counts only when it is about the PR: it names it (number, link, "the PR"), it speaks of merging or
deploying, or it follows on from a sentence that names it (its name, then "Shall I go ahead?"). A sentence about
something else that also waits for the person ("once you have given me access to the drive") does not. Nor does one that
says what the PR changes ("the PR makes the button wait for your approval"): what waits must be the PR itself, read from
how its clause starts. In doubt the answer is no: a reminder too many costs a message, a forgotten PR costs the change.
"""
import re

_I = re.I
_REF = re.compile(r"github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)"
                  r"|\b(?:PRs?|pull requests?)\s*((?:\s*(?:,|and\b|&|or\b|/)?\s*#?\d+\b)+)|#(\d+)\b", _I)
_GENERIC = re.compile(r"\b(?:PRs?|pull requests?)\b", _I)
_PLURAL = re.compile(r"\b(?:both|them|they|these|all|each|PRs|pull requests)\b", _I)
_ONE_OF_THEM = re.compile(r"\b(?:it|this|that)\b", _I)
_PRONOUN = re.compile(r"(?:it|this|that|they|these|both|each|which)\b", _I)
#: Between a PR's name and "Shall I go ahead?" there is often a word on its checks.
_ITS_CHECKS = re.compile(r"\b(?:checks?|tests?|CI|green|conflicts?)\b"
                         r"|(?:\b(?:nothing|not)|n't)\b[^.!?]{0,20}\b(?:live|merged|deployed|out)\b", _I)
#: "CI passed; waiting for your go": what comes after the checks stands on its own.
_CHECKS_FIRST = re.compile(r"^(?:(?:all|the|its|\d+)\s+)*(?:CI|checks?|tests?)\b[^.;,!?]{0,30}?(?:[;,]\s+|\s+and\s+)(?:(?:and|so|but|now)\s+)*", _I)
#: "Your OK on the newsletter" is about the newsletter.
_ABOUT_ELSE = re.compile(r"\s*(?:on|for|of|about)\s+(?!\u00a7|(?:it|this|that|them|both|these)\b"
                         r"|(?:the|this|my) (?:change|merge|fix|update|branch|deploy|release|page)\b)", _I)
_MERGE_OF_A_NUMBER = re.compile(r"\b(?:merg(?:e|ing)|deploy(?:ing)?|for)\s+\[?#\d+", _I)
_ONLY_A_POINTER = re.compile(r"(?:https?|here|link|PRs?|pull requests?|[\W_\d])*", _I)

#: Letting a change out. "Publish", "release" and "ship" are said of other things too, so there the object counts.
_SHIP = re.compile(
    r"\bmerg(?:e|es|ing)\b|\b(?:be|get) merged\b|\bdeploy(?:s|ing|ed)?\b"
    r"|\b(?:want|like) (?:it|this|that|them|both) (?:merged|out|published|shipped)\b"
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
    r"|\b(?:I'd|I would|we'd) (?:like|want) your (?:[\w-]+ )?" + _YES + r"\b"
    r"|\bif (?:that|it|this) (?:looks|sounds|is) (?:good|right|fine|ok(?:ay)?)(?: (?:to|for|with) you)?,? (?:then )?I(?:'ll| will| can)\b"
    r"|\bas soon as you (?:say|approve|confirm|agree|ok(?:ay)?|decide)\b"
    r"|\bwait(?:s|ing)? (?:on|for) you\b(?! (?:for|to (?!" + _VERDICT + r")))"
    r"|\b(?:(?:ready|there|open) for|needs?|(?:wait(?:s|ing)?|blocked) (?:on|for)) you to " + _VERDICT + r"\b"
    r"|\bready for your " + _YES + r"\b|\bwithout your (?:[\w-]+ )?" + _YES + r"\b|\ba (?:yes|go(?:-ahead)?|ok(?:ay)?) to (?:merge|deploy|publish|ship)\b"
    r"|\byour " + _YES + r" is (?:needed|required)\b"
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
    r"|(?:tell me|let me know) (?:when|if|whether|once) you(?:'d like| want| would like) (?:it|this|that|them|both) (?:to (?:be|go) )?"
    r"(?:live|merged|out|deployed|published|shipped)\b"
    r"|let me know (?:when|if|whether|once) (?:to|I (?:should|can|may)|you(?:'re| are) (?:ok(?:ay)?|happy))\b"
    r"|(?:tell me|let me know) (?:when|if|whether|once) you(?:'d like| want| would like) me to "
    r"(?:merge|deploy|publish|ship|release|put it live|go ahead|proceed)\b"
    r"|(?:approve|confirm|review and (?:approve|merge))\b)"
    # What a list of needs holds: '"go" to merge #7'.
    r"|(?:^|:\s+)(?:an? )?(?:[\"'](?:go(?:[- ]ahead)?|yes|ok(?:ay)?)[\"']|go(?:[- ]ahead)?|your (?:[\w-]+ )?" + _YES + r") "
    r"(?:(?:to (?:merge|deploy|publish|ship|release)|for) (?=(?:(?:the )?(?:PRs?|pull requests?)|\[?#\d+|https?:\S+)(?:\W|$))"
    r"|to (?:merge|deploy)(?=(?: (?:it|this|that|them|these))?\s*(?:[,.;:!]|$)))", _I)
_QUOTES_SOMETHING = re.compile(r"\b(?:says?|reads?|asks?|shows?)\W*$", _I)
_END = r"\s*(?:[.,;:!?)]|$|and I(?:'ll| will) (?:do it|do that|go ahead|proceed|continue)\b)"
#: Says it without naming anything, so it can only be about what was just named; with an object it is about that.
_BARE = re.compile(
    r"\b(?:(?:shall|should|may|can) I|(?:want|like) me to)"
    r" (?:go ahead|proceed|do it|do that|continue)(?: with (?:it|this|that|them|both|all of them))?\s*(?:[,.?]|$)"
    r"|^(?:(?:do|would) you )?(?:want|like) me to\s*\?|^(?:shall|should|may|can) I\s*\?|^(?:good|ok(?:ay)?) to go\s*\?|^do you approve\s*\?"
    r"|^(?:can|could|will|would) you give me (?:the|a|your) (?:go(?:-ahead)?|ok(?:ay)?|yes|green light)\s*\?"
    r"|^give me (?:the|a|your) (?:go(?:-ahead)?|ok(?:ay)?|green light)(?: and I(?:'ll| will) (?:merge|deploy|publish|ship)(?: it)?)?\s*(?:[.!]|$)"
    r"|^I(?:'d| would) like your (?:[\w-]+ )?" + _YES + r" first\s*(?:[.!]|$)"
    r"|^(?:do|can|may) I (?:have|get) your (?:[\w-]+ )?" + _YES + r"\s*(?:\?|to (?:merge|deploy|publish|ship)\b)"
    r"|^(?:ok(?:ay)?|good|ready) to (?:go ahead|proceed)\s*\?"
    r"|^nothing (?:merges|deploys|ships|goes (?:live|out)) (?:until|before|unless) you (?:say|approve|confirm)\b"
    r"|^(?:(?:I'm|I am|I|we|still|now|only)\s+)*(?:needs?|wait(?:ing)? (?:for|on)|await(?:ing)?|pending) your (?:[\w-]+ )?" + _YES + _END +
    r"|^(?:(?:I'm|I am|now)\s+)?(?:waiting (?:on|for)|over to) you" + _END +
    r"|^(?:please |just )*" + _SAY_GO + r"(?: or (?:no|not))?" + _END +
    r"|^(?:please |just )*(?:approve|confirm)(?: (?:it|this|that|them))?" + _END +
    r"|^(?:your call|up to you)" + _END, _I)

_HOLDS = re.compile(r"\b(?:wait(?:s|ing)?|await(?:s|ing)?|on hold|held|parked|pending|unmerged|not merged|on purpose"
                    r"|(?:left|leaving|stays?|kept|keeping|remains?)\b[^.!?]{0,30}\bopen)\b", _I)
_NEEDS = re.compile(r"\b(?:needs?|until|once|when|unless|without)\b", _I)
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

#: "Robin has to approve it."
_SOMEBODY_MUST = re.compile(r"(?:^|[:;,] |\b(?:and|but|so|because) )(?!(?:It|This|That|They|These|You|We|The|An?|CI|GitHub|Every\w*|Some\w*|No\w*|What|Who|Which|Users?|Admins?)\b)"
                            r"[A-Z][\w.-]+ (?:(?:has|needs) to|must) (?:approve|confirm|review|decide|merge)(?: on)? (?:it|this|that|them|both|\u00a7)")

#: A PR's name, link or "the PR", written as one sign so that a clause can be read by how it starts.
_ANY_NAME = re.compile(r"(?:https?://)?(?:" + _REF.pattern + r")(?:/\S*)?|\b(?:(?:the|this|that|my) )?(?:PRs?|pull requests?)\b", _I)
_CLAUSE = re.compile(r"[,;:]\s+(?:(?:and|but|so|because)\s+(?!on\b|that\b))?|\s[-\u2013\u2014]+\s|\u2014|[()\"]\s*|\s+(?:and|but|so|because)\s+(?!on\b|that\b)", _I)
#: What is said of a PR that waits, not of one that changes something.
_STATE = (r"(?:(?:still|now|also|only|just|deliberately|therefore)\s+)*(?:"
          r"(?:is|are|was|were|'s|'re|isn't|aren't)\b(?! (?:(?:now|just|mostly|all) )?(?:an?|the|about|what|where|how|why|for|meant)\b)"
          r"|(?:has|have) (?:to|been|not)\b|(?:should|can|must|will|won't|can't|cannot) (?:not |only )?(?:stay|remain|wait|be|need|go|merge)\b"
          r"|(?:goes?|go) (?:live|out|in)\b|(?:pending|held|parked|open|ready|left|blocked)\b(?! [\w-]{2,}s\b)|(?:stays?|remains?|waits?|waiting|awaits?|awaiting|needs?|requires?|on hold"
          r"|leaving|kept|keeping|unmerged|not|until|once|when|unless|if|after|before|without|merges|ships|lands"
          r"|in your hands|over to|up to|your call|yours)\b)")
_ITS_SUBJECT = (r"(?:(?:(?:two|three|four|five|all|these|\d+) )?\u00a7|it|they|both|each|(?:this|that)(?: one)?|these|those|(?:the|this|my) (?:change|fix|update|branch|merge|deploy))")
_PR_WAITS = re.compile(r"\W*(?:(?:" + _ITS_SUBJECT + r"\s*)?" + _STATE + r"|(?:all I need is )?(?:a|your) (?:yes|go|ok)|over to you|you\b)", _I)
_I_WAIT = re.compile(r"\W*(?:(?:then|please|still|now)\s+)*(?:I|we)(?:'m|'ll|'d (?:like|want)| would (?:like|want)| am| are| will| won't| need| wait| await| can| can't| cannot| did(?:n't| not)"
                     r"| do(?:n't| not)| have(?:n't| not| left| kept)|'ve (?:not|left|kept)| left| kept| merge)\b", _I)
_CONDITION = re.compile(r"\W*(?:once|when|until|unless|if|after|before)\b", _I)
#: Between the start of a clause and what waits, these bring in something else that does the waiting.
_SOMETHING_ELSE = re.compile(r"\b(?:makes?|making|lets?|letting|that|which|where|whose)\b|\bhow\b", _I)
_NAMED_THEN = re.compile(r"\W*\u00a7\s*(?=\w)(?!" + _STATE + ")", _I)
_NOW_DOES = re.compile(r"\W*(?:it|they|this|that) now \w+s\b", _I)

#: "It is merged", said of a PR that is open: whatever follows, nobody has been told that it waits.
_MERGED = re.compile(r"(?:^|[,;:] |\b(?:and|but|so) )(?:(?:\u00a7|it|they|both)(?:'s| is| are| was| were| has been| have been| got)?(?: now| already| all)* (?:merged|landed|live(?! (?:on|at|in)\b))"
                     r"|(?:(?:I|we)(?:'ve| have)? )?(?:now |just |already )?merged (?:\u00a7|it|them|both))(?!\w)(?! (?:with|up)\b)", _I)
_DONE = re.compile(
    r"^(?:(?:ok(?:ay)?|great|perfect|yes)\W+)?(?:(?:(?:that|it|everything|all|this)(?:'s| is| are)|we(?:'re| are)|I(?:'m| am)|all|both(?: are)?|the (?:work|job|task) is) )?"
    r"(?:all |now |both )*(?:done|finished|complete|completed|live|deployed|shipped|published)\b(?! (?:for|in|by|with) )"
    r"|\ball (?:done|set|finished|wrapped up)\b|\beverything (?:is|has been) (?:\w+ )?(?:done|finished|complete|live)\b"
    r"|\bnothing (?:is |else (?:is )?)?left\b|\bI(?:'ve| have) (?:finished|completed)\b", _I)
_SAYS_YES = re.compile(
    r"^\W*(?:ok(?:ay)?|k|sure|yes|yep|yeah|yup|great|perfect|fine|good|please do|absolutely|of course)\b"
    r"|\b(?:yes|go(?: right)? ahead|go for it|do (?:it|that|so)|approved?|agreed|lgtm|(?:looks?|sounds?|all) (?:good|great|fine|right)"
    r"|(?:works|fine|good) (?:for|by|with) me|proceed)\b|[\U0001F44D\u2705\U0001F44C]", _I)


def sentences(text: str) -> list:
    text = re.sub(r"```.*?(?:```|\Z)", "\n", text or "", flags=re.S).replace("\u2019", "'").replace("\u201c", '"').replace("\u201d", '"')
    text = re.sub(r"(?m)^\s*\d+[.)]\s+", "", text)  # a list's number is no sentence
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

    def is_nearest(self, i: int, pr) -> bool:
        """This PR is in the last sentence, up to this one, that names any."""
        return pr in next((n for n in reversed(self.names[:i + 1]) if n), {pr})

    def follows(self, i: int, pr) -> bool:
        """The sentence stands right beside one that names this PR, or a list of PRs with this one in it."""
        if self.names[i]:
            return pr in self.names[i]
        for j in range(i - 1, -1, -1):
            if self.names[j] or _GENERIC.search(self.said[j]):
                if self.is_named(j, pr) or (_PLURAL.search(self.said[i]) and self.may_mean(i, pr)):
                    return True
                if not self.names[j] or None in self.names[j] or _ONE_OF_THEM.search(self.said[i]):
                    return False
                continue  # "PR 7: colours", "PR 8: roles", then "Shall I go ahead?" asks about both
            if not (_PRONOUN.match(self.said[j]) or _ITS_CHECKS.search(self.said[j])):
                return False
        # Nothing before it: the PR may come right after ("Shall I go ahead? The change is in ...").
        if i + 1 == len(self.said) or pr not in self.names[i + 1]:
            return False
        return i == 0 or bool(_ONLY_A_POINTER.fullmatch(_REF.sub("", self.said[i + 1])))


def _one_sign(sentence: str) -> str:
    return re.sub(r"\u00a7(?:\W{1,3}(?:and |or )?\u00a7)+", "\u00a7", _ANY_NAME.sub("\u00a7", sentence))


def _is_the_pr(t: str, start: int) -> bool:
    """What waits at ``start`` is the PR, or the agent for its sake, by how the clause around it starts."""
    cuts = [0] + [m.end() for m in _CLAUSE.finditer(t)]
    clauses = [t[a:b] for a, b in zip(cuts, cuts[1:] + [len(t)])]
    at = max(i for i, a in enumerate(cuts) if a <= start + 2)
    if re.search(r"\u00a7\W{1,3}which (?:(?:is|are|still|now) )*$", t[:start], _I):
        return True
    if _SOMETHING_ELSE.search(t[cuts[at]:start]):
        return False
    if _CONDITION.match(clauses[at]) and len(clauses) > 1:
        # "Once you approve, I'll merge" and "it stays open, until you approve": the other half says what waits.
        at = at + 1 if at + 1 < len(clauses) else at - 1
    if _I_WAIT.match(clauses[at]):
        return True
    if re.match(r"(?:is|are) (?:still |now )?(?:waiting|ready|open)\b", clauses[at], _I):
        return True  # "the PR fixes the login and is waiting for your OK"
    describes = any(_NAMED_THEN.match(c) for c in clauses)
    return not describes and not _NOW_DOES.match(clauses[at]) and bool(_PR_WAITS.match(clauses[at]))


def _waits_for_you(sentence: str) -> bool:
    t = _one_sign(sentence)
    if re.search(r"\bready for your [\w-]+\s*(?::|in|at|here|-)*\s*\u00a7", t, _I):
        return not _NAMED_THEN.match(t)
    return any(_is_the_pr(t, m.start()) and not _ABOUT_ELSE.match(t, m.end()) for m in _WAITS_FOR_YOU.finditer(t))


def _tells(sentence: str) -> bool:
    t = _one_sign(sentence)
    if _NAMED_THEN.match(t) and not re.search(r"\bI(?:'ll| will| can)\b", t):
        return False
    return any(not _QUOTES_SOMETHING.search(sentence[:m.start()]) for m in _TELLS_YOU.finditer(sentence))


def _asks_you(m: _Message, i: int, pr) -> bool:
    s = m.said[i]
    if pr not in m.names[i] and _MERGE_OF_A_NUMBER.search(s):
        return False  # "go" to merge another PR
    if m.is_named(i, pr) or (_SHIP.search(s) and m.may_mean(i, pr)):
        if _waits_for_you(s) or _tells(s) or (s.rstrip("\"') ").endswith("?") and _ASKS.search(s)):
            return True
    rest = _CHECKS_FIRST.sub("", s)
    if not (_BARE.search(rest) or (_PRONOUN.match(rest) and _waits_for_you(rest))):
        return False
    # "CI passed; waiting for your go" is one line of a list: said of the PR named last, not of those before it.
    return m.follows(i, pr) and (rest == s or m.is_nearest(i, pr))


def _is_carried(m: _Message, i: int, pr) -> bool:
    s = m.said[i]
    if s.endswith("?"):
        return False
    t = _one_sign(s)
    if _SOMEBODY_MUST.search(t) and not _NAMED_THEN.match(t) and (m.is_named(i, pr) or m.follows(i, pr)):
        return True
    if not (m.is_named(i, pr) or (_PRONOUN.match(s) and m.follows(i, pr))):
        return False
    holds = any(_is_the_pr(t, w.start()) for w in _HOLDS.finditer(t))
    if (holds or _NEEDS.search(t)) and any(not _MACHINE.search(w.group(0)) and _is_the_pr(t, w.start())
                                          and not _ABOUT_ELSE.match(t, w.end())
                                          for w in _A_PERSONS_WORD.finditer(t)):
        return True
    beside = m.said[i + 1] if i + 1 < len(m.said) and not m.names[i + 1] else ""
    return bool(holds and not _WAITS_FOR_MACHINE.search(s) and _CARD.search(s + "\n" + beside))


def _says_merged(m: _Message, pr) -> bool:
    return any(_MERGED.search(_one_sign(s)) and not s.endswith("?") and m.names[i] <= {pr} and m.may_mean(i, pr)
               for i, s in enumerate(m.said))


def claims_done(text: str, pr, prs: list) -> bool:
    """The message says the work is finished, or that this PR is merged."""
    m = _Message(text, prs)
    return _says_merged(m, pr) or any(_DONE.search(s) and not s.endswith("?") for s in m.said)


def answers(text: str, pr, prs: list) -> bool:
    """A person's message that is about this PR: it names it, speaks of letting it out, or says yes."""
    m = _Message(text, prs)
    names = set().union(*m.names)
    if names:
        return pr in names
    return bool(_SAYS_YES.search(text) or _SHIP.search(text) or _GENERIC.search(text))


def told(text: str, pr, prs: list, present: bool) -> bool:
    """The message says that ``pr``, one of the ``prs`` this session opened, waits for a person. A question or a
    "tell me" counts only with somebody ``present`` to answer it; that a person's decision or a board card carries
    it counts either way."""
    m = _Message(text, prs)
    if _says_merged(m, pr):
        return False
    return any(_is_carried(m, i, pr) or (present and _asks_you(m, i, pr)) for i in range(len(m.said)))
