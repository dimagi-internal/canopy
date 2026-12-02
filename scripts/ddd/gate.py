"""Post a DDD pause gate (``concept_change`` / ``external_release``) in one command.

    python -m scripts.ddd.gate post --run-id R --gate concept_change \\
        (--decisions decisions.json | --from-gaps gaps.json | --from-findings findings.json) \\
        [--narrative SLUG] [--dry-run]

The narrative-agreement gate has ``narrative post`` and the findings review has
``findings_review post``; every OTHER gate (a decision gap from the gap walk, a
strategy redesign finding, a release) was posted by hand-building ``Decision`` and
``ReviewRequest`` objects in Python, which an agent reported as the hardest step
of its run. This builds the request, posts it, and resolves it through
``scripts.ddd.gates`` (unattended: ``concept_change`` defers, ``external_release``
holds; it never waits on a click nobody will make). It prints one JSON object:
the review id and URL, the decision and who made it.

Decisions come from exactly one source, at most :data:`MAX_DECISIONS` of them (the
gate policy asks a person three things at most, recommended answer pre-selected):

* ``--decisions``: a JSON list of ``{id, prompt, options, recommended}``;
* ``--from-gaps``: the gap walk's ``kind: decision`` gaps;
* ``--from-findings``: findings with ``fix_kind`` ``redesign`` or ``options``.

canopy-web shows each decision as a row on the narrative's storyboard, and SKIPS (only
logs) a decision that is not a valid row — the review posts fine and the person is never
asked. :func:`fit_to_canopy_web` mirrors those rules (:func:`row_problems`): an option
over :data:`MAX_OPTION_WORDS` words or :data:`VALUE_MAX` characters is moved into the
prompt and the choice relabelled ``Option A`` / ``Option B``; a ``recommended`` that is not
one of the options, or an id that cannot become a row key, refuses the post (exit 2).
``--dry-run`` lists both under ``relabelled`` and ``would_drop``.

Known canopy-web limit: a ``concept_change`` gate opens a new version of the narrative,
and canopy-web shows only the newest pending review's rows, so posting one hides the open
rows of a pending narrative review for the same narrative (dimagi-internal/canopy-web#3071).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from pathlib import Path

from scripts.ddd import gates
from scripts.ddd.schemas.models import Decision, ReviewRequest

MAX_DECISIONS = 3
#: canopy-web ``apps/storyboards/decisions.py``: ``_MAX_OPTION_WORDS``, ``_VALUE_MAX``,
#: ``_KEY_MAX`` and ``_ID_RE``. Keep in step with it; tests pin the behaviour.
MAX_OPTION_WORDS = 8
VALUE_MAX = 300
KEY_MAX = 120
_ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
GATES = (gates.CONCEPT_CHANGE, gates.EXTERNAL_RELEASE)
DEFAULT_OPTIONS = {
    "gap": ["build it", "cut it from the story"],
    "finding": ["apply the recommendation", "keep it as it is"],
}


def _slug(text: str) -> str:
    return "-".join("".join(c if c.isalnum() else " " for c in text.lower()).split())[:48] or "decision"


def _load(path: str) -> object:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _items(doc: object, key: str) -> list[dict]:
    rows = doc.get(key) if isinstance(doc, dict) else doc
    return [r for r in rows or [] if isinstance(r, dict)]


def decisions_from_file(doc: object) -> list[dict]:
    out = []
    for r in _items(doc, "decisions"):
        options = [str(o) for o in r.get("options") or []]
        if not r.get("prompt") or len(options) < 2:
            raise ValueError(f"a decision needs a prompt and at least two options: {r!r}")
        out.append({"id": str(r.get("id") or _slug(r["prompt"])), "prompt": str(r["prompt"]),
                    "options": options, "recommended": str(r.get("recommended") or options[0])})
    return out


def decisions_from_gaps(doc: object) -> list[dict]:
    """Each ``kind: decision`` gap: the story claims something nobody decided the product does."""
    out = []
    for g in _items(doc, "gaps"):
        if g.get("kind") != "decision":
            continue
        options = [str(o) for o in g.get("options") or []] or DEFAULT_OPTIONS["gap"]
        prompt = f"Scene {g.get('scene')}: {g.get('claim', '')}. {g.get('missing_capability', '')}".strip()
        out.append({"id": f"gap-s{g.get('scene')}-{_slug(str(g.get('claim', '')))}", "prompt": prompt,
                    "options": options, "recommended": str(g.get("recommended") or options[0])})
    return out


def decisions_from_findings(doc: object) -> list[dict]:
    """Each strategy finding a person has to choose on (``redesign`` / ``options``)."""
    out = []
    for f in _items(doc, "findings"):
        if str(f.get("fix_kind") or "").lower() not in ("redesign", "options"):
            continue
        options = [str(o) for o in f.get("options") or []] or DEFAULT_OPTIONS["finding"]
        detail = str(f.get("detail") or f.get("text") or "").strip()
        rec = str(f.get("fix_recommendation") or "").strip()
        prompt = detail + (f" Recommended: {rec}" if rec else "")
        out.append({"id": str(f.get("finding_id") or f"finding-s{f.get('scene')}-{_slug(detail)}"),
                    "prompt": prompt, "options": options, "recommended": str(f.get("recommended") or options[0])})
    return out


# --------------------------------------------------- canopy-web's decision-row rules
def _django_slugify(value: str) -> str:
    """``django.utils.text.slugify`` (``allow_unicode=False``), verbatim."""
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    value = re.sub(r"[^\w\s-]", "", value.lower())
    return re.sub(r"[-\s]+", "-", value).strip("-_")


def gate_row_key(decision_id: str) -> str:
    """canopy-web ``review_gate.gate_key``, with a stand-in for the review's 8-hex prefix."""
    words = _django_slugify(decision_id).replace("_", "-").strip("-") or "decision"
    return f"gate-00000000-{words}"[:KEY_MAX].rstrip("-")


def _server_options(options: list) -> list[str]:
    """The options canopy-web stores: strings and ints, stripped, blanks dropped."""
    return [s for s in (str(o).strip() for o in options or [] if isinstance(o, (str, int))) if s]


def row_problems(d: dict) -> list[str]:
    """Why canopy-web would skip this decision instead of making it a row ([] = it keeps it).

    Mirrors ``review_gate._gate_specs`` -> ``decisions.validate`` (stored=True): words are
    counted with ``str.split()`` after the option is stripped; ``recommended`` must equal a
    stripped option exactly whenever there are options; the row key must be lowercase kebab.
    ``scope`` (the narrative slug) is not checked: canopy-web refuses the whole post (422)
    before a slug that long could reach it."""
    problems = []
    if not str(d.get("prompt") or d.get("question") or d.get("id") or "").strip():
        problems.append("question is required")
    options = _server_options(d.get("options") or [])
    for o in options:
        if len(o.split()) > MAX_OPTION_WORDS:
            problems.append(f"option {o!r} is longer than {MAX_OPTION_WORDS} words")
        if len(o) > VALUE_MAX:
            problems.append(f"an option is longer than {VALUE_MAX} characters")
    recommended = str(d.get("recommended") or "").strip()
    if options and recommended not in options:
        problems.append(f"recommended {recommended!r} is not one of the options {options!r}")
    if len(recommended) > VALUE_MAX:
        problems.append(f"recommended is longer than {VALUE_MAX} characters")
    if not _ID_RE.match(gate_row_key(str(d.get("id") or ""))):
        problems.append(f"id {d.get('id')!r} does not make a valid row key ({gate_row_key(str(d.get('id') or ''))!r})")
    return problems


def _too_long(option: str) -> bool:
    return len(option.split()) > MAX_OPTION_WORDS or len(option) > VALUE_MAX


def fit_to_canopy_web(decisions: list[dict]) -> tuple[list[dict], list[dict], list[dict]]:
    """``(fitted, relabelled, would_drop)``.

    Options are stripped (blanks dropped) and ``recommended`` stripped, as canopy-web does.
    A decision with an option too long for a row keeps its full options in the prompt and
    offers ``Option A``, ``Option B``… instead, its recommendation carried across. What
    still breaks a rule after that is in ``would_drop`` with canopy-web's reasons."""
    fitted, relabelled, would_drop = [], [], []
    for d in decisions:
        d = {**d, "options": _server_options(d.get("options") or []),
             "recommended": str(d.get("recommended") or "").strip()}
        if any(_too_long(o) for o in d["options"]):
            labels = [f"Option {chr(ord('A') + i)}" for i in range(len(d["options"]))]
            listing = " ".join(f"{label}: {o}." if not o.endswith(".") else f"{label}: {o}"
                               for label, o in zip(labels, d["options"]))
            rec = d["recommended"]
            d = {**d, "prompt": f"{d['prompt'].rstrip()}\n\n{listing}", "options": labels,
                 "recommended": labels[d["options"].index(rec)] if rec in d["options"] else rec}
            relabelled.append({"id": d["id"], "options": labels})
        problems = row_problems(d)
        if problems:
            would_drop.append({"id": d["id"], "problems": problems})
        fitted.append(d)
    return fitted, relabelled, would_drop


def build_request(run_id: str, gate: str, decisions: list[dict], *, narrative: str = "") -> ReviewRequest:
    if gate not in GATES:
        raise ValueError(f"unknown gate {gate!r} (known: {', '.join(GATES)})")
    if not decisions:
        raise ValueError("no decisions: nothing to ask a person")
    return ReviewRequest(
        run_id=run_id,
        narrative_slug=narrative,
        gate=gate,
        video={},
        narration=[],
        decisions=[Decision(id=d["id"], prompt=d["prompt"], options=d["options"],
                            recommended=d["recommended"], **{"class": gate})
                   for d in decisions[:MAX_DECISIONS]],
    )


def _decisions(args: argparse.Namespace) -> list[dict]:
    if args.decisions:
        return decisions_from_file(_load(args.decisions))
    if args.from_gaps:
        return decisions_from_gaps(_load(args.from_gaps))
    return decisions_from_findings(_load(args.from_findings))


def _main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m scripts.ddd.gate")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("post", help="build, post and resolve one pause gate")
    p.add_argument("--run-id", required=True)
    p.add_argument("--gate", required=True, choices=GATES)
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--decisions", help="JSON list of {id, prompt, options, recommended}")
    src.add_argument("--from-gaps", help="gaps.json: ask about its kind: decision gaps")
    src.add_argument("--from-findings", help="findings JSON: ask about its redesign / options findings")
    p.add_argument("--narrative", default="", help="the narrative slug the review files under")
    p.add_argument("--dry-run", action="store_true",
                   help="print the request, the relabelled decisions and those canopy-web would skip; post nothing")
    args = ap.parse_args(argv)

    try:
        decisions = _decisions(args)
        dropped = max(0, len(decisions) - MAX_DECISIONS)
        fitted, relabelled, would_drop = fit_to_canopy_web(decisions[:MAX_DECISIONS])
        request = build_request(args.run_id, args.gate, fitted, narrative=args.narrative)
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 2
    if args.dry_run:
        print(json.dumps({"request_json": request.model_dump(by_alias=True), "dropped": dropped,
                          "relabelled": relabelled, "would_drop": would_drop}, indent=1))
        return 0
    if would_drop:
        print(json.dumps({"ok": False, "error": "canopy-web would skip these decisions, so nobody would be "
                          "asked them; fix them and post again", "would_drop": would_drop}), file=sys.stderr)
        return 2

    from scripts.ddd import review

    posted = review.post_review_request(request)
    outcome = gates.resolve(args.gate, review_id=posted.get("id"), review_url=posted.get("url"))
    print(json.dumps({**outcome.as_dict(), "workspace": posted.get("workspace"), "asked": len(request.decisions),
                      "dropped": dropped, "relabelled": relabelled}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
