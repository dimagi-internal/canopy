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
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from scripts.ddd import gates
from scripts.ddd.schemas.models import Decision, ReviewRequest

MAX_DECISIONS = 3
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
    p.add_argument("--dry-run", action="store_true", help="print the request; post nothing")
    args = ap.parse_args(argv)

    try:
        decisions = _decisions(args)
        dropped = max(0, len(decisions) - MAX_DECISIONS)
        request = build_request(args.run_id, args.gate, decisions, narrative=args.narrative)
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 2
    if args.dry_run:
        print(json.dumps({"request_json": request.model_dump(by_alias=True), "dropped": dropped}, indent=1))
        return 0

    from scripts.ddd import review

    posted = review.post_review_request(request)
    outcome = gates.resolve(args.gate, review_id=posted.get("id"), review_url=posted.get("url"))
    print(json.dumps({**outcome.as_dict(), "workspace": posted.get("workspace"), "asked": len(request.decisions),
                      "dropped": dropped}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
