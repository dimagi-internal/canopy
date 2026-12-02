"""DDD UnifiedSpec structural QA (SP2.2).

Pure-python, no LLM.  Delegates structural + semantic rules to validate.py;
adds QA-specific falsifiability checks on Scene.concept_claim.

Exposes:
    spec_qa(spec_obj_or_path) -> Verdict

Rules checked:
    (via validate.py → _semantic_unified_spec)
    (b) Scene.provenance must match a SpineItem.id in the linked why_brief
    (e) Scene.persona must be defined in the personas dict
    (f) why_brief declared but not resolvable → problem
    Plus Pydantic-required fields (name, narrative, base_url, personas, scenes)

    (QA-specific, not in validate.py)
    (g) every Scene.concept_claim must be non-empty / non-whitespace
    (h) every Scene.concept_claim must be falsifiable — fails if it matches
        a banned list of pure-marketing phrases, OR is too short to be specific.
    (i) ${...} placeholders in scene URLs / action targets ⇒ the spec must
        declare a `setup:` block with `outputs:` (the synthetic generator that
        mints those variables) OR bind them on camera with a `capture` action.
        Validation is ORDER-AWARE: a ${var} is valid iff a setup output OR a
        `capture` in an EARLIER scene provides it (a var used before anything
        binds it is a violation). Declared-but-unused outputs are fine.
    (j) "show, don't tell" — a scene that DECLARES actions but scripts ONLY
        non-effecting ones (hover/scroll_to/wait_for) while its narration /
        concept_claim promises an effecting verb (create/fill/submit/award/
        select/publish/enter/type) is a hover-only "claimed, not shown" demo.
        Scoped to the actions list (NOT a prose-only verb check — a scene with
        no actions is exempt). Distinct from the removed falsifiability
        verb-check, which scanned prose alone and false-positived.

Returns the ``Verdict`` model from scripts/ddd/schemas/models.py.
``verdict="pass"`` when all rules pass; ``verdict="fail"`` with a
``blocking_reason`` listing every violation when any rule fires.

On missing path, malformed input, or None, returns a ``fail`` Verdict
instead of raising — consistent with the ``-> Verdict`` contract.

CLI:
    python -m scripts.ddd.spec_qa <spec_path>
    exits 0 on pass, 1 on fail, 2 on usage error
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Union

import yaml

from scripts.ddd.identity import slugify
from scripts.ddd.recorded import is_recorded, lint_recorded_spec
from scripts.ddd.schemas.models import UnifiedSpec, Verdict
from scripts.ddd.spec_io import load_spec
from scripts.ddd.validate import validate
from scripts.narrative.models import scene_narration_text
from scripts.narrative.substitution import (
    ordered_placeholder_violations,
    scene_capture_vars,
    scenes_placeholders,
)

# ---------------------------------------------------------------------------
# Banned marketing phrases (case-insensitive substring match).
# If a concept_claim contains any of these, it is considered non-falsifiable.
# ---------------------------------------------------------------------------

_BANNED_PHRASES: list[str] = [
    "world-class",
    "world class",
    "seamless",
    "powerful",
    "robust",
    "best-in-class",
    "best in class",
    "cutting-edge",
    "cutting edge",
    "state-of-the-art",
    "state of the art",
    "revolutionary",
    "game-changing",
    "game changing",
    "innovative",
    "next-generation",
    "next generation",
]


# ---------------------------------------------------------------------------
# Status-tag parentheticals that don't belong in a story-beat scene title.
# A scene title is a moment in the demo the viewer watches ("Maya picks the
# district"), NOT a design-doc status annotation ("Pick an area (frontier)").
# These leak build-status thinking into the narrative; the build status lives
# in the why_brief spine + feature provenance, not the title.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# "Show, don't tell" gate (action-fidelity).
#
# A scene that NARRATES an effecting act — "create / fill out / submit / award /
# select / publish / enter / type" — but scripts only NON-effecting actions
# (hover / scroll_to / wait_for) is the "claimed, not shown" demo: the
# walkthrough asserts an action it never performs. The judge can only see one
# still frame per scene, so a hover-only "create the solicitation" scene scores
# the same as one that genuinely fills + submits. Catch it structurally, before
# any render or judge, at the spec gate.
#
# SCOPE — deliberately narrow, to stay clear of the removed falsifiability
# verb-check (which scanned the claim for verbs and caused FALSE POSITIVES):
#   * This rule is about the ACTIONS LIST, not the prose. It fires ONLY when the
#     scene DECLARES actions (a non-empty `actions:` block) that are ALL
#     non-effecting. A scene with NO actions at all is the legacy scroll-pan
#     narrative beat — exempt (the narration is the whole point; there is no
#     "action it should have performed").
#   * The effecting verbs below are matched as whole words in the scene's
#     narrative / concept_claim only to decide whether the narration PROMISES an
#     action. The decision to BLOCK is gated on the actions list, never on the
#     prose alone — so a nominalized claim with no scripted actions never trips.
# ---------------------------------------------------------------------------

# Action kinds (from scripts.narrative.models.ACTION_KINDS) that EFFECT a state
# change. Defined locally so this structural gate has no recorder dependency.
_EFFECTING_ACTION_KINDS: frozenset[str] = frozenset(
    {"click", "click_menu", "fill", "select", "type", "press", "draw", "upload"}
)

# Concrete effecting verbs a narration uses to PROMISE an action happened.
# Matched as whole words (case-insensitive) against narrative + concept_claim.
_EFFECTING_VERBS: list[str] = [
    "create", "creates", "created", "creating",
    "fill", "fills", "filled", "filling", "fill out", "fills out",
    "submit", "submits", "submitted", "submitting",
    "award", "awards", "awarded", "awarding",
    "select", "selects", "selected", "selecting",
    "publish", "publishes", "published", "publishing",
    "enter", "enters", "entered", "entering",
    "type", "types", "typed", "typing",
]


# A narration can name an effecting verb in order to say it does NOT happen.
# "there is no field anybody types into", "machine to machine, no typing", and
# "no cell to change" are all describing the ABSENCE of the act — and reading
# them as a promise to perform it is how a correct scene gets told to add a
# click it must not make. The negation almost always sits immediately before
# the verb, so a short left-context window is enough and avoids swallowing a
# negation belonging to an earlier clause.
_NEGATION_RE = re.compile(
    r"\b(?:no|not|never|without|cannot|can't|nobody|nothing|neither|nor)\b[^.;:]{0,40}$"
)


def _narrated_effecting_verb(text: str) -> str | None:
    """Return the first effecting verb the text PROMISES (whole-word), or None.

    A verb inside a negated clause is skipped: the narration is describing what
    the product refuses to do, not an act the demo has to perform.
    """
    lowered = (text or "").lower()
    for verb in _EFFECTING_VERBS:
        # whole-word / phrase boundary match so "create" doesn't hit "created"
        # twice and "type" doesn't hit "prototype".
        for match in re.finditer(rf"(?<!\w){re.escape(verb)}(?!\w)", lowered):
            if _NEGATION_RE.search(lowered[: match.start()]):
                continue  # "no field anybody types into" — an absence, not an act
            return verb
    return None


_BANNED_TITLE_TAGS: list[str] = [
    "(frontier)",
    "(gap)",
    "(the hero)",
    "(hero)",
    "(built)",
    "(wip)",
    "(future)",
    "(planned)",
    "(stretch)",
    "(tbd)",
    "(todo)",
    "(coming soon)",
    "(not built)",
    "(unbuilt)",
]


def _is_falsifiable(claim: str) -> bool:
    """Return True if the claim is falsifiable (not vacuous marketing copy).

    A claim is NOT falsifiable if:
    1. It is empty or whitespace-only.
    2. It contains any banned marketing phrase.
    3. It is fewer than 5 words (too short to be specific).

    Verb-pattern detection has been intentionally removed.  It caused false
    positives (blocking legitimate nominalized claims like "GPS pinning accuracy
    within 5 meters" or "Per-stratum allocation proportional to population") and
    false negatives (accepting fluff containing a copula like "The system is
    good").  Subtle vacuousness judgment — distinguishing a real claim from an
    articulate-but-empty one — belongs to the LLM concept judge (SP3), not this
    binary structural gate.
    """
    stripped = claim.strip()
    if not stripped:
        return False

    # Check for banned phrases (case-insensitive)
    lower = stripped.lower()
    for phrase in _BANNED_PHRASES:
        if phrase in lower:
            return False

    # Minimum specificity: a falsifiable claim needs enough substance.
    # Subtle vacuousness is the LLM concept judge's job (SP3), not this regex gate.
    if len(stripped.split()) < 5:
        return False

    return True


_SCENE_ID_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
"""A scene id: lowercase alphanumerics, single hyphens, no leading/trailing."""


# A verify that names an exact test node, an HTTP call, or a file path is as
# concrete as a verify can get — and several of them are ONE token. The word
# count alone therefore rejects the best verifies in the corpus:
# "pytest connect_labs/supply/tests/test_demand.py::test_the_queue_ranks_everything_in_one_unit"
# scores 2 and fails, while the vacuous "it should work fine" scores 4 and passes.
#
# The word count stays as the fallback for prose. A string carrying a pytest
# node id (`::`), a path, or an HTTP verb + route is accepted on that evidence
# instead, because it points at something a reader can actually go and run.
_CONCRETE_VERIFY_RE = re.compile(
    r"::\w|"                                   # pytest node id
    r"(?:^|[\s(])/[\w./<>-]+|"                  # a route or path
    r"\b(?:GET|POST|PUT|PATCH|DELETE)\b|"      # an HTTP call
    r"\.\w{2,4}\b.*\b\w+\(",                   # a file + a callable
)


def _verify_is_vacuous(verify: str) -> bool:
    """True when a feature's verify is too vague to be a real validation step."""
    stripped = (verify or "").strip()
    if not stripped:
        return True
    if _CONCRETE_VERIFY_RE.search(stripped):
        return False
    return len(stripped.split()) < 3


def resolve_objective(objective: str | None = None, *, run_id: str | None = None) -> str:
    """The objective spec QA holds a spec to: ``demo`` or ``product``.

    Precedence: an explicit ``objective``; the run's resolved ``state.objective``
    (``run_id``, stamped by ``assemble``); ``loop.objective`` from
    ``.canopy/ddd/config.yaml``; ``product``. ``auto`` counts as ``demo``: it is
    resolved only at the first assemble, after spec QA has run, and an ``auto``
    run that becomes a demo must not have skipped the overview requirement.
    """
    if not objective and run_id:
        try:
            from scripts.ddd.runstate import load

            objective = getattr(load(run_id, sync=False), "objective", None)
        except Exception:  # noqa: BLE001 — a missing run falls back to the config
            objective = None
    if not objective:
        try:
            from scripts.ddd import loop_config

            objective = loop_config.load().loop.objective
        except Exception:  # noqa: BLE001
            objective = "product"
    return "demo" if objective in ("demo", "auto") else "product"


def spec_qa(
    spec_obj_or_path: Any,
    *,
    objective: str | None = None,
) -> Verdict:
    """Run structural QA on a UnifiedSpec.

    Delegates structural + semantic rules to ``validate("unified_spec", ...)``
    (which covers persona-defined, provenance-to-spine-id, and required-field
    checks), then adds QA-specific falsifiability checks on every
    ``Scene.concept_claim`` that ``validate`` does not enforce.

    The why_brief is resolved by validate() from the spec file's own
    ``why_brief`` field (relative to the spec file path) — no separate
    path argument is needed.

    Parameters
    ----------
    spec_obj_or_path:
        Either a ``UnifiedSpec`` instance, a ``Path`` / string path to a
        YAML or JSON file containing a UnifiedSpec, or a plain dict.
    objective:
        The run's objective (``scripts.ddd.objective``). The opening ``overview``
        scene exists so the VIDEO opens on the why; it is required only of a
        ``demo`` run, whose deliverable is the video. ``None`` reads
        ``loop.objective`` from ``.canopy/ddd/config.yaml`` (:func:`resolve_objective`;
        ``auto`` counts as ``demo``).

    Returns
    -------
    Verdict
        ``verdict="pass"`` if all structural rules pass.
        ``verdict="fail"`` with ``blocking_reason`` listing every violation.
        Never raises — missing files and parse/validation errors are returned
        as a ``fail`` Verdict.
    """
    # ------------------------------------------------------------------ guard
    if spec_obj_or_path is None:
        return Verdict(
            schema_version=1,
            dimensions={},
            overall_score=0.0,
            verdict="fail",
            blocking_reason="spec_obj_or_path is None",
            fix_recommendation="Provide a valid UnifiedSpec object or path.",
        )

    # -------------------------------------------------------------- delegate
    # validate() handles loading, Pydantic validation, persona check, and
    # provenance cross-check.  We collect its problems and add our own.
    _ok, _validate_problems = validate("unified_spec", spec_obj_or_path)
    violations: list[str] = list(_validate_problems)

    # ------------------------------------------------- load spec for QA checks
    # We need the parsed spec object to run QA-specific checks.
    # If validate() already failed on loading, we may not be able to parse.
    spec: UnifiedSpec | None = None

    if isinstance(spec_obj_or_path, UnifiedSpec):
        spec = spec_obj_or_path
    elif isinstance(spec_obj_or_path, (str, Path)):
        try:
            # spec_io composes recipe+lock when that is the on-disk shape, and
            # reads a legacy unified spec otherwise. Structural/loading errors
            # are already captured via validate().
            spec = load_spec(spec_obj_or_path)
        except Exception:
            spec = None
    elif isinstance(spec_obj_or_path, dict):
        try:
            spec = UnifiedSpec(**spec_obj_or_path)
        except Exception:
            spec = None

    # --------------------------------------------------- QA-specific checks
    if spec is not None:
        # (0) Stable scene identity (L0). The id is the join key between the
        # web-owned narrative and the local render recipe, and the key
        # canopy-web's vN→vN+1 diff pairs on. A missing id silently falls back
        # to the title slug — which is precisely the mutable-identity bug this
        # check exists to stop recurring.
        seen_ids: set[str] = set()
        for i, sc in enumerate(spec.scenes, start=1):
            sid = (sc.id or "").strip()
            if not sid:
                violations.append(
                    f"scene {i} ({sc.title!r}) has no scene id — add a stable `id:` "
                    f"(suggested: {slugify(sc.title)!r}). Ids are permanent: renaming "
                    f"one is deleting a scene and adding another."
                )
                continue
            if not _SCENE_ID_RE.match(sid):
                violations.append(
                    f"scene {i} has a malformed scene id {sid!r} — use lowercase "
                    f"alphanumerics separated by single hyphens."
                )
            if sid in seen_ids:
                violations.append(
                    f"scene {i} has a duplicate scene id {sid!r} — ids must be "
                    f"unique within a narrative."
                )
            seen_ids.add(sid)

        # (i) data-setup contract + late binding: ${...} placeholders in scene
        # URLs / action targets are resolved either UP FRONT from setup.outputs
        # (ids minted before the render) or AT RUNTIME by an on-camera
        # ``capture`` action (ids minted during the render). A spec that uses a
        # ${var} with NEITHER source records a literal "/runs/${run_id}/" URL.
        # (The converse is fine: a setup block whose outputs declare variables
        # the scenes never use is not an error.)
        scene_dicts = [s.model_dump() for s in spec.scenes]
        placeholders = scenes_placeholders(scene_dicts)
        capture_bound: set[str] = set()
        for sd in scene_dicts:
            capture_bound.update(scene_capture_vars(sd))
        if placeholders:
            # Vars NOT bound by any capture must come from setup.outputs.
            from_setup_needed = placeholders - capture_bound
            if from_setup_needed:
                if spec.setup is None:
                    violations.append(
                        f"spec uses ${{...}} placeholder(s) ({', '.join(sorted(from_setup_needed))}) "
                        "that no `capture` action binds, but declares no `setup:` block — declare "
                        "setup.command + setup.outputs (the synthetic generator that mints these "
                        "variables), add a `capture` action that mints them on camera, or remove them"
                    )
                elif not spec.setup.outputs:
                    violations.append(
                        f"spec uses ${{...}} placeholder(s) ({', '.join(sorted(from_setup_needed))}) "
                        "that no `capture` action binds, but setup.outputs is not declared — the "
                        "recorder has no variables file to resolve them from; point setup.outputs at "
                        "the JSON the command emits (or bind them with a `capture` action)"
                    )
            # Order-aware: a ${var} used BEFORE any setup/capture provides it is
            # a violation even if SOME later capture binds the same name. Setup
            # outputs aren't known structurally (we don't run the command in QA),
            # so treat any non-capture-bound placeholder as a presumptive setup
            # output for ordering — only a use-before-capture of a CAPTURE-only
            # var is a hard order error here.
            setup_provided = placeholders - capture_bound
            for v in ordered_placeholder_violations(scene_dicts, setup_vars=setup_provided):
                violations.append(v)

        for scene in spec.scenes:
            title_lower = scene.title.lower()
            for tag in _BANNED_TITLE_TAGS:
                if tag in title_lower:
                    violations.append(
                        f"scene '{scene.title}': title contains the status tag '{tag}' — "
                        "a scene title is a story beat in the demo (what the viewer watches), "
                        "not a build-status annotation. Move build status to the why_brief "
                        "spine / feature provenance and retitle as a story moment."
                    )
                    break

            claim = scene.concept_claim
            if not _is_falsifiable(claim):
                if not claim.strip():
                    violations.append(
                        f"scene '{scene.title}': concept_claim is empty — "
                        "must describe an observable, falsifiable outcome"
                    )
                else:
                    violations.append(
                        f"scene '{scene.title}': concept_claim is not falsifiable — "
                        f"'{claim[:80]}' uses marketing language or is too short (fewer than 5 words); "
                        "write a specific, observable outcome instead"
                    )

            # "Show, don't tell" gate: a scene that scripts ONLY non-effecting
            # actions (hover/scroll_to/wait_for) while its narration promises an
            # effecting act is a hover-only "claimed, not shown" demo. Scoped to
            # the actions list — a scene with NO actions is exempt (legacy
            # narrative beat).
            # `overview` scenes (the goal-setting "why" opening) demonstrate no
            # capability — they set up the WHY, scripting only context actions
            # (wait_for/hold). Exempt them from the show-don't-tell gate.
            scene_actions = scene.actions or []
            if scene_actions and scene.role != "overview":
                action_kinds = {
                    (a.kind if hasattr(a, "kind") else (a.get("kind") if isinstance(a, dict) else ""))
                    for a in scene_actions
                }
                has_effecting = bool(action_kinds & _EFFECTING_ACTION_KINDS)
                if not has_effecting:
                    narrated = _narrated_effecting_verb(
                        f"{scene_narration_text(scene.narrative)} "
                        f"{scene.concept_claim or ''}"
                    )
                    if narrated:
                        non_effecting = ", ".join(sorted(k for k in action_kinds if k))
                        violations.append(
                            f"scene '{scene.title}' narrates '{narrated}' but performs no "
                            f"effecting action — its actions are only [{non_effecting}] "
                            "(hover/scroll/wait). Add the fill/click that effects the "
                            "narrated act, or soften the narration to match what the demo does."
                        )

            # DDD v3: every DEMO scene must have ≥1 feature with a non-vacuous
            # verify. An `overview` scene (the goal-setting "why" opening)
            # demonstrates no capability, so it is EXEMPT — it's judged on
            # whether its concept_claim + provenance establish the goal, not on
            # a feature. (A whole spec of overview scenes would build nothing;
            # keep them rare, usually exactly one, first.)
            if scene.role == "overview":
                pass
            elif not scene.features:
                violations.append(
                    f"scene '{scene.title}': has no features — "
                    "every demo scene must declare ≥1 Feature(id, description, verify) "
                    "so the narrative is buildable and verifiable "
                    "(or mark it `role: overview` if it only sets up the goal/why)"
                )
            else:
                for feature in scene.features:
                    if _verify_is_vacuous(feature.verify):
                        violations.append(
                            f"scene '{scene.title}' feature '{feature.id}': "
                            f"verify is non-vacuous (needs ≥3 words) — "
                            f"'{feature.verify[:80]}' is too vague to be a real validation step; "
                            "write a concrete check (e.g. 'pytest: POST /form returns 200', "
                            "'assert confirm_message visible in DOM')"
                        )

    # A full narrated DEMO (objective `demo`: the video is the deliverable) must
    # open with a goal-setting `overview` scene (the
    # holistic "why", whose `narrative` is the opening voiceover) and give every
    # scene a `narrative` VO. Without them the render opens cold on scene 1 and
    # reads `show` aloud as the voiceover — narrating a screen description
    # instead of the story (the nutrition-demo regression). Scoped to real
    # walkthroughs (≥4 scenes); small utility demos and single-scene fixtures
    # are exempt. The 3 canonical narratives (verified-monitoring /
    # create-survey-solicitation / microplans-study-groups) are the template.
    # A `style: recorded` spec is N standalone cuts, not one arc: each cut opens
    # on its own "This is a quick overview of how we …" line (checked below), so
    # the single opening `overview` scene is not required of it.
    recorded = spec is not None and is_recorded(spec)
    if recorded:
        for issue in lint_recorded_spec(spec):
            if issue["level"] == "error":
                where = f"cut '{issue['cut']}': " if issue["cut"] else ""
                violations.append(f"recorded style — {where}{issue['message']}")

    objective = resolve_objective(objective)
    if spec is not None and spec.scenes and len(spec.scenes) >= 4:
        overviews = [s for s in spec.scenes if (getattr(s, "role", "") or "") == "overview"]
        if not overviews and not recorded and objective == "demo":
            violations.append(
                "spec has no `role: overview` scene — a full demo (≥4 scenes) must open "
                "with a goal-setting overview scene (the holistic 'why', carrying its own "
                "`narrative` VO) so the video opens with an overview instead of cold on "
                "scene 1. See verified-monitoring / create-survey-solicitation / "
                "microplans-study-groups."
            )
        for s in spec.scenes:
            if not scene_narration_text(getattr(s, "narrative", "")):
                role = getattr(s, "role", "") or ""
                what = "the overview's narrative IS the opening voiceover" if role == "overview" else (
                    "without it the render reads `show` aloud as a screen description "
                    "instead of narrating the story"
                )
                violations.append(
                    f"scene '{s.title}': has no `narrative` VO — {what}. Write a "
                    "`narrative:` for the scene."
                )

    # --------------------------------------------------------------- verdict
    if not violations:
        return Verdict(
            schema_version=1,
            dimensions={},
            overall_score=1.0,
            verdict="pass",
            blocking_reason=None,
            fix_recommendation=None,
        )

    blocking_reason = "; ".join(violations)
    return Verdict(
        schema_version=1,
        dimensions={},
        overall_score=0.0,
        verdict="fail",
        blocking_reason=blocking_reason,
        fix_recommendation=(
            "Fix the listed violations before running the concept judge. "
            "Each concept_claim must describe a specific, observable, falsifiable "
            "outcome — e.g. 'Users can filter the task list by status and see only "
            "open tasks' not 'a world-class seamless experience'. "
            "Each scene must declare ≥1 Feature(id, description, verify) where verify "
            "is a concrete validation step of ≥3 words — e.g. "
            "'pytest: POST /form returns 200' or 'assert confirm_message visible in DOM'. "
            "Persona must be defined in the personas dict. "
            "Provenance must match a SpineItem.id in the linked why_brief. "
            "All required fields (name, narrative, base_url, personas, scenes) must be present."
        ),
    )


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def _main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="python -m scripts.ddd.spec_qa")
    ap.add_argument("spec_path")
    ap.add_argument("--run-id", default=None,
                    help="read the run's state.objective (else loop.objective; auto counts as demo)")
    ap.add_argument("--objective", choices=("demo", "product", "auto"), default=None)
    args = ap.parse_args(argv)  # a usage error exits 2
    result = spec_qa(args.spec_path, objective=resolve_objective(args.objective, run_id=args.run_id))
    if result.verdict == "pass":
        print("spec_qa: pass")
        return 0
    print("spec_qa: fail")
    print(f"  blocking_reason: {result.blocking_reason}")
    if result.fix_recommendation:
        print(f"  fix_recommendation: {result.fix_recommendation}")
    return 1


if __name__ == "__main__":
    sys.exit(_main())
