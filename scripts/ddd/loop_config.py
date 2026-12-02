"""Per-repo DDD loop configuration — ``<repo>/.canopy/ddd/config.yaml``.

The same file already carries ``workspace:`` (see :mod:`scripts.ddd.auth`). This
module reads the two blocks the v1/backlog loop adds::

    loop:
      objective: product      # product (default) | demo | auto — WHAT the loop optimizes
                              # (scripts.ddd.objective). product: the demo is a
                              # probe and the product getting better is the goal;
                              # demo: the walkthrough itself is the deliverable.
                              # auto -> product when the first FULL pass has
                              # >= backlog_min_findings open findings, else demo;
                              # chosen once per run and then sticky. A loop whose
                              # deliverable is the video (ACE's) sets demo.
      review_only: false      # true: the run cannot change the product; gaps become
                              # findings and the loop renders + judges what exists
      mode: auto              # auto | backlog | polish — HOW it judges (economics)
      backlog_min_findings: 8 # auto -> backlog when a FULL pass has >= this many open findings
      full_rejudge_every: 3   # backlog: every Nth fix batch is judged in full (= a checkpoint)
      judge_tiering: auto     # auto (on in backlog mode) | on | off — between checkpoints
                              # only the concept judge re-runs, on changed scenes
      inner_loop_hint_minutes: 15  # no inner_loop + a batch waited longer than this on
                              # CI + deploy -> judge_gate prints a one-line
                              # recommendation to configure one (0 = never)
      floor_first: true       # between checkpoints, the judge holding the gating
                              # floor re-judges its capping scene(s) every pass, and
                              # the next batch fixes the floor's findings first
                              # (scripts.ddd.floor)
      narrative_mode: auto    # auto | build | polish — how the narrative is reviewed
                              # (scripts.ddd.narrative_guard). build: a
                              # living spec the loop may evolve, every revision
                              # guarded autonomously, nothing waits on a human;
                              # polish: the first version blocks on the human gate.
                              # auto -> polish for the demo objective, else build.
      fixed_surfaces:         # what this loop may NOT edit. A finding whose detail/fix
        - billing service     # names one is OUT of edit scope; a cell whose findings
                              # are all out is PINNED (reported, parked) and the loop
                              # keeps optimizing the rest (scripts.ddd.floor). A
                              # plain string is a regex; the mapping form names the
                              # surface's owner and tracking issue, which the
                              # blocked report (scripts.ddd.predict) prints:
        - match: "Ask an agent|floating .*launcher"
          name: connect-labs-chrome
          owner: Connect Labs
          issue: dimagi/connect-labs#N  # the run comments its evidence here
          repo: dimagi/connect-labs        # no issue -> find/open one here (owner_routing)
      writable_scopes: [data, registry, seed]  # [DATA]/[REGISTRY]/[SEED] fixes are
                              # out by default; list the ones this loop CAN write
                              # (live data behind an API, not another team's code)
      product_repo: dimagi/connect-labs  # product-clarity findings -> doc/UI-copy
                              # issue here, and the run's project tag (default: the
                              # target repo's origin / checkout; set, it WINS over both)
      max_new_issues: 3       # new issues one run may open across all owners
      recurring_after: 2      # a cell with an open finding this many passes running is
                              # stamped `recurring` and briefed first
      plateau_rounds: 3       # this many full judges with neither the score nor the
                              # open backlog improving -> stop with a direction
                              # question, even while the findings churn
      scoped_capture: true    # between checkpoints, re-film only the scenes a batch
                              # changed, as stills; narration-only batches film
                              # nothing (scripts.ddd.capture_scope)

    deploy_gate:
      health_url: https://labs.connect.dimagi.com/health/
      sha_field: git_sha      # dotted path into the JSON body
      samples: 5              # every sample must report the expected SHA
      interval_seconds: 5     # between samples
      attempts: 12            # rounds of sampling before reporting not_ready
      retry_seconds: 30       # between rounds

    inner_loop:               # see scripts.ddd.target (required with a deploy_gate)
      base_url: http://localhost:8000          # a locally served build of the fix branch
      setup: make serve-demo                   # (re)start it; run under the watchdog
      health_url: http://localhost:8000/health/  # optional readiness probe
      ready_timeout_seconds: 120
      deploy_checkpoints: false                # true = every full pass on deploy;
                                               # default: only the pass that decides

    # ...or, deliberately without one (the reason is recorded in run_state and
    # printed by every assemble):
    inner_loop: off
    inner_loop_off_reason: the product has no locally servable build yet
    # (equivalently: inner_loop: {off: true, reason: "..."})

    timeouts:                # sub-step watchdog (scripts.ddd.watchdog)
      default_minutes: 45     # any step without its own key
      heartbeat_minutes: 15   # no heartbeat for this long -> timed_out
      fixer_minutes: 45       # <step>_minutes overrides default_minutes per step
      render_minutes: 20
      judge_minutes: 20       # every judge:<name> step (built-in default 20 — judges
                              # take 2-10 min; one hung 98 min under the old 45-min
                              # default). A timed-out judge's cells are carried from
                              # the last pass and the pass cannot decide (assemble).

    product:                  # the product objective (scripts.ddd.objective) — all optional
      floor: 3                # every PRODUCT dimension's weakest cell must reach this
      presentation_floor: 2   # a presentation cell below this still blocks (broken, not unpolished)
      block_severities: [high, medium]  # product findings at these severities block
      polish_pass: true       # one batch of the deferred polish findings before stop_done
      entry_urls: []          # pages people open cold (first-use-review walks them every full pass)
      lint:                   # scripts.ddd.product_lint — deterministic, every render
        max_words_per_screen: 800
        max_long_lines_per_screen: 3   # a "long line" = >= long_line_words words of UI text
        long_line_words: 20
        max_new_long_lines: 0          # explanatory lines a run may ADD over its baseline
        glossary: {round: tender}      # banned term -> the product's word for it
        fonts: [Inter]                 # allowed first font family of rendered text
        jargon:                        # pre-judge frame lint: regex -> what to say instead.
          DQA: "an acronym ('DQA') — spell it out"   # MERGED onto DEFAULT_JARGON
                                       # (a default's regex mapped to null drops it)

    fix_gate:                 # scripts.ddd.fix_gate — every fix batch's diff, every objective
      prose_words: 7          # a new string / template text of this many words is a sentence
      template_comment_words: 15  # a template comment this long explains the UI — flagged
      demo_terms: [Spark]     # names banned from product code beyond the spec's personas
      allow:                  # regexes over path or flagged text that waive a finding
        - "Quantity must be"  # (the waiver lives here, never as a note in the product)
      skip_paths: []          # extra regexes of paths the gate never reads

    auth_preflight:           # run before every iteration (scripts.ddd.preflight)
      timeout_seconds: 20     # per command
      commands:               # a string, or {name, run}
        - name: aws-labs
          run: aws sts get-caller-identity --profile labs
        - gh auth status

A top-level ``target_rubric:`` block (outcomes, blocking dimensions, bar, draws)
is the repo's default convergence target; it is read by
:mod:`scripts.ddd.target_rubric`, not here.

Every key is optional. A missing file, a missing block, or a malformed value
falls back to the defaults below — a config problem must never stop a run, it
only turns the optional behaviour off (the deploy gate reports ``skipped``).

One deliberate exception (:func:`scripts.ddd.target.inner_loop_policy`):
a repo whose ``deploy_gate`` is configured — every fix batch merges, waits on CI
and deploys before a frame can be judged — must also say how it renders BETWEEN
checkpoints. Without ``inner_loop:`` (or ``inner_loop: off`` plus a reason)
``assemble`` refuses to continue a backlog (v1-product) loop.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

MODES = ("auto", "backlog", "polish")
OBJECTIVES = ("auto", "product", "demo")
TIERING = ("auto", "on", "off")
NARRATIVE_MODES = ("auto", "build", "polish")


@dataclass(frozen=True)
class FixedSurface:
    """A surface the loop may not edit, and who can (``loop.fixed_surfaces``).

    Configuration, not text-matching after the fact, is the primary way a finding
    becomes out of scope: with no
    ``fixed_surfaces`` entry, every reworded finding about the same labs
    template needs its own text-matched decline (``out_of_scope.json`` grows to
    145 entries) and none of them says who owns the fix.
    """

    match: str
    name: str = ""
    owner: str | None = None
    issue: str | None = None
    # ``owner/repo`` the owner tracks work in: where the run-ending router
    # (scripts.ddd.owner_routing) comments on / opens an issue for a finding on
    # this surface when ``issue`` is not set. No repo -> listed, never guessed.
    repo: str | None = None

    @property
    def label(self) -> str:
        return self.name or self.match


@dataclass(frozen=True)
class LoopConfig:
    objective: str = "product"
    review_only: bool = False
    mode: str = "auto"
    backlog_min_findings: int = 8
    full_rejudge_every: int = 3
    judge_tiering: str = "auto"
    inner_loop_hint_minutes: float = 15.0
    floor_first: bool = True
    # The regexes of every fixed surface (back-compat view of ``surfaces``).
    fixed_surfaces: tuple[str, ...] = ()
    surfaces: tuple[FixedSurface, ...] = ()
    narrative_mode: str = "auto"
    scoped_capture: bool = True
    recurring_after: int = 2
    plateau_rounds: int = 3
    # Run-end routing (scripts.ddd.owner_routing): where product-clarity
    # findings are filed (``owner/repo``; default: the target repo's GitHub
    # origin), and how many NEW issues one run may open across all owners.
    product_repo: str | None = None
    max_new_issues: int = 3
    # Scopes canopy treats as out by default (data / registry / seed / external
    # / upstream) that THIS target's loop can in fact write — e.g. a product
    # whose registry, pipelines and seed data are live data behind an API.
    writable_scopes: tuple[str, ...] = ()

    def tiered(self, loop_mode: str | None) -> bool:
        """Concept-only judging between checkpoints? ``auto`` = on in backlog mode."""
        if self.judge_tiering == "on":
            return True
        if self.judge_tiering == "off":
            return False
        return loop_mode == "backlog"


@dataclass(frozen=True)
class InnerLoopConfig:
    base_url: str | None = None
    setup: str | None = None
    health_url: str | None = None
    ready_timeout_seconds: float = 120.0
    # Full passes between decisions run locally; true = every full
    # pass on the deploy target.
    deploy_checkpoints: bool = False
    # ``inner_loop: off`` — declared deliberately, rather than just missing.
    off: bool = False
    off_reason: str | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.base_url) and not self.off


@dataclass(frozen=True)
class DeployGateConfig:
    health_url: str | None = None
    sha_field: str = "git_sha"
    samples: int = 5
    interval_seconds: float = 5.0
    attempts: int = 12
    retry_seconds: float = 30.0

    @property
    def enabled(self) -> bool:
        return bool(self.health_url)


#: Built-in per-step budgets (minutes), under any configured ``<step>_minutes``.
#: Judges: measured 2-10 min per judge on ACE runs; a user judge that ran 98 min
#: under a 45-min default made the whole pass wait on it. 20 is twice the slowest healthy judge.
STEP_DEFAULT_MINUTES: dict[str, float] = {"judge": 20.0}


@dataclass(frozen=True)
class TimeoutsConfig:
    default_minutes: float = 45.0
    heartbeat_minutes: float = 15.0
    per_step: dict[str, float] = field(default_factory=dict)

    def for_step(self, step: str) -> float:
        """Total budget (minutes) for ``step``: ``<step>_minutes``, else the built-in
        step default (:data:`STEP_DEFAULT_MINUTES`), else ``default_minutes``."""
        base = str(step).split(":", 1)[0]
        if step in self.per_step:
            return self.per_step[step]
        if base in self.per_step:
            return self.per_step[base]
        return STEP_DEFAULT_MINUTES.get(base, self.default_minutes)


@dataclass(frozen=True)
class AuthCommand:
    name: str
    run: str


@dataclass(frozen=True)
class AuthPreflightConfig:
    commands: tuple[AuthCommand, ...] = ()
    timeout_seconds: float = 20.0

    @property
    def enabled(self) -> bool:
        return bool(self.commands)


#: The pre-judge frame lint's jargon list (:mod:`scripts.ddd.product_lint`):
#: regex over captured page text -> what to say instead. Shorthand a
#: non-technical reader cannot parse. ``product.lint.jargon`` is MERGED onto
#: this (a repo — ACE — adds its own terms; ``null`` drops a default), so a repo
#: that sets one term does not silently lose the built-in ones.
DEFAULT_JARGON: dict[str, str] = {
    r"\bn\s*[<≤]\s*\d+": "statistical shorthand ('n<N') — say it in words, e.g. 'too few records to score'",
}


@dataclass(frozen=True)
class LintConfig:
    max_words_per_screen: int = 800
    max_long_lines_per_screen: int = 3
    long_line_words: int = 20
    max_new_long_lines: int = 0
    glossary: dict[str, str] = field(default_factory=dict)
    fonts: tuple[str, ...] = ()
    jargon: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_JARGON))


def _parse_jargon(raw: Any) -> dict[str, str]:
    """``product.lint.jargon`` merged onto :data:`DEFAULT_JARGON`.

    A mapping ``{regex: hint}`` (``null`` / ``false`` removes that default) or a
    bare list of regexes (generic hint). A regex that does not compile is
    dropped — a config problem must never stop a run.
    """
    import re

    out = dict(DEFAULT_JARGON)
    if isinstance(raw, list):
        raw = {p: None for p in raw}
        generic = True
    else:
        generic = False
    if not isinstance(raw, dict):
        return out
    for pat, hint in raw.items():
        pat = str(pat).strip()
        if not pat:
            continue
        if not generic and (hint is None or hint is False):
            out.pop(pat, None)
            continue
        try:
            re.compile(pat)
        except re.error:
            continue
        out[pat] = str(hint).strip() if hint not in (None, True, "") else (
            f"jargon ('{pat}') — say it in plain words"
        )
    return out


@dataclass(frozen=True)
class ProductConfig:
    floor: float = 3.0
    presentation_floor: float = 2.0
    block_severities: tuple[str, ...] = ("high", "medium")
    polish_pass: bool = True
    lint: LintConfig = field(default_factory=LintConfig)
    entry_urls: tuple[str, ...] = ()


@dataclass(frozen=True)
class FixGateConfig:
    prose_words: int = 7
    template_comment_words: int = 15
    demo_terms: tuple[str, ...] = ()
    allow: tuple[str, ...] = ()
    skip_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class DDDConfig:
    loop: LoopConfig = field(default_factory=LoopConfig)
    deploy_gate: DeployGateConfig = field(default_factory=DeployGateConfig)
    timeouts: TimeoutsConfig = field(default_factory=TimeoutsConfig)
    inner_loop: InnerLoopConfig = field(default_factory=InnerLoopConfig)
    auth_preflight: AuthPreflightConfig = field(default_factory=AuthPreflightConfig)
    product: ProductConfig = field(default_factory=ProductConfig)
    fix_gate: FixGateConfig = field(default_factory=FixGateConfig)


def _int(raw: Any, default: int, *, minimum: int = 1) -> int:
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return default
    return val if val >= minimum else default


def _float(raw: Any, default: float) -> float:
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    return val if val >= 0 else default


def _positive(raw: Any, default: float) -> float:
    val = _float(raw, default)
    return val if val > 0 else default


def _patterns(raw: Any) -> tuple[str, ...]:
    """A list of regexes; an invalid one is dropped (a config typo must not stop a run)."""
    import re

    if isinstance(raw, str):
        raw = [raw]
    out: list[str] = []
    for item in raw or []:
        pat = str(item or "").strip()
        if not pat:
            continue
        try:
            re.compile(pat)
        except re.error:
            continue
        out.append(pat)
    return tuple(out)


def _surfaces(raw: Any) -> tuple[FixedSurface, ...]:
    """``loop.fixed_surfaces`` — strings (regexes) or ``{match, name, owner, issue}``.

    An invalid regex or an entry without ``match`` is dropped: a config typo must
    not stop a run.
    """
    import re

    if isinstance(raw, (str, dict)):
        raw = [raw]
    out: list[FixedSurface] = []
    for item in raw or []:
        if isinstance(item, dict):
            pat = str(item.get("match") or item.get("pattern") or "").strip()
            name = str(item.get("name") or "").strip()
            owner = str(item.get("owner") or "").strip() or None
            issue = str(item.get("issue") or "").strip() or None
            repo = str(item.get("repo") or "").strip() or None
        else:
            pat, name, owner, issue, repo = str(item or "").strip(), "", None, None, None
        if not pat:
            continue
        try:
            re.compile(pat)
        except re.error:
            continue
        out.append(FixedSurface(match=pat, name=name, owner=owner, issue=issue, repo=repo))
    return tuple(out)


def _parse_timeouts(raw: Any) -> TimeoutsConfig:
    raw = raw if isinstance(raw, dict) else {}
    per_step: dict[str, float] = {}
    for key, val in raw.items():
        key = str(key)
        if key in ("default_minutes", "heartbeat_minutes") or not key.endswith("_minutes"):
            continue
        minutes = _positive(val, 0.0)
        if minutes > 0:
            per_step[key[: -len("_minutes")]] = minutes
    return TimeoutsConfig(
        default_minutes=_positive(raw.get("default_minutes"), 45.0),
        heartbeat_minutes=_positive(raw.get("heartbeat_minutes"), 15.0),
        per_step=per_step,
    )


def _tiering(raw: Any) -> str:
    if raw is True:
        return "on"
    if raw is False:
        return "off"
    val = str(raw or "auto").strip().lower()
    return val if val in TIERING else "auto"


_OFF_WORDS = ("off", "false", "no", "disabled", "none")


def _parse_inner(raw: Any, off_reason: Any = None) -> InnerLoopConfig:
    """``inner_loop:`` — a mapping, or ``off`` (YAML reads a bare ``off`` as False).

    ``off`` takes its reason from ``inner_loop_off_reason:``; the mapping form
    ``{off: true, reason: ...}`` carries its own.
    """
    reason = str(off_reason or "").strip() or None
    if raw is False or (isinstance(raw, str) and raw.strip().lower() in _OFF_WORDS):
        return InnerLoopConfig(off=True, off_reason=reason)
    raw = raw if isinstance(raw, dict) else {}
    if raw.get("off") is True or str(raw.get("off") or "").strip().lower() in ("true", "yes", "on"):
        return InnerLoopConfig(off=True, off_reason=str(raw.get("reason") or "").strip() or reason)
    base = str(raw.get("base_url") or "").strip().rstrip("/") or None
    return InnerLoopConfig(
        base_url=base,
        setup=str(raw.get("setup") or "").strip() or None,
        health_url=str(raw.get("health_url") or "").strip() or None,
        ready_timeout_seconds=_positive(raw.get("ready_timeout_seconds"), 120.0),
        deploy_checkpoints=raw.get("deploy_checkpoints") is True,
    )


def _command_name(run: str) -> str:
    return " ".join(run.split()[:3]) or run


def _parse_auth(raw: Any) -> AuthPreflightConfig:
    raw = raw if isinstance(raw, dict) else {}
    cmds: list[AuthCommand] = []
    for item in raw.get("commands") or []:
        if isinstance(item, str) and item.strip():
            cmds.append(AuthCommand(name=_command_name(item.strip()), run=item.strip()))
        elif isinstance(item, dict) and str(item.get("run") or "").strip():
            run = str(item["run"]).strip()
            cmds.append(AuthCommand(name=str(item.get("name") or _command_name(run)).strip(), run=run))
    return AuthPreflightConfig(
        commands=tuple(cmds),
        timeout_seconds=_positive(raw.get("timeout_seconds"), 20.0),
    )


def _parse_product(raw: Any) -> ProductConfig:
    raw = raw if isinstance(raw, dict) else {}
    lint_raw = raw.get("lint") if isinstance(raw.get("lint"), dict) else {}
    glossary_raw = lint_raw.get("glossary")
    glossary = (
        {str(k).strip().lower(): str(v).strip() for k, v in glossary_raw.items() if str(k).strip()}
        if isinstance(glossary_raw, dict)
        else {}
    )
    fonts_raw = lint_raw.get("fonts")
    if isinstance(fonts_raw, str):
        fonts_raw = [fonts_raw]
    fonts = tuple(str(f).strip() for f in fonts_raw or [] if str(f).strip())
    sev_raw = raw.get("block_severities")
    sev = (
        tuple(str(s).strip().lower() for s in sev_raw if str(s).strip())
        if isinstance(sev_raw, list)
        else ("high", "medium")
    )
    lint = LintConfig(
        max_words_per_screen=_int(lint_raw.get("max_words_per_screen"), 800),
        max_long_lines_per_screen=_int(lint_raw.get("max_long_lines_per_screen"), 3, minimum=0),
        long_line_words=_int(lint_raw.get("long_line_words"), 20),
        max_new_long_lines=_int(lint_raw.get("max_new_long_lines"), 0, minimum=0),
        glossary=glossary,
        fonts=fonts,
        jargon=_parse_jargon(lint_raw.get("jargon")),
    )
    return ProductConfig(
        floor=_positive(raw.get("floor"), 3.0),
        presentation_floor=_float(raw.get("presentation_floor"), 2.0),
        block_severities=sev,
        polish_pass=raw.get("polish_pass") is not False,
        lint=lint,
        entry_urls=tuple(str(u).strip() for u in (raw.get("entry_urls") or [])
                         if isinstance(u, str) and u.strip().startswith(("http://", "https://"))),
    )


def _parse_fix_gate(raw: Any) -> FixGateConfig:
    raw = raw if isinstance(raw, dict) else {}
    terms = raw.get("demo_terms")
    if isinstance(terms, str):
        terms = [terms]
    return FixGateConfig(
        prose_words=_int(raw.get("prose_words"), 7, minimum=2),
        template_comment_words=_int(raw.get("template_comment_words"), 15, minimum=2),
        demo_terms=tuple(str(t).strip() for t in terms or [] if str(t).strip()),
        allow=_patterns(raw.get("allow")),
        skip_paths=_patterns(raw.get("skip_paths")),
    )


def _scopes(raw: Any) -> tuple[str, ...]:
    """``loop.writable_scopes`` — a list (or comma string) of scope names, lowercased."""
    if isinstance(raw, str):
        raw = raw.split(",")
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(dict.fromkeys(str(x).strip().lower() for x in raw if str(x).strip()))


def parse(data: dict | None) -> DDDConfig:
    """Build a config from an already-parsed ``config.yaml`` mapping."""
    data = data if isinstance(data, dict) else {}
    loop_raw = data.get("loop") if isinstance(data.get("loop"), dict) else {}
    mode = str(loop_raw.get("mode") or "auto").strip().lower()
    objective = str(loop_raw.get("objective") or "product").strip().lower()
    narrative_mode = str(loop_raw.get("narrative_mode") or "auto").strip().lower()
    surfaces = _surfaces(loop_raw.get("fixed_surfaces"))
    loop = LoopConfig(
        objective=objective if objective in OBJECTIVES else "product",
        review_only=loop_raw.get("review_only") is True,
        mode=mode if mode in MODES else "auto",
        backlog_min_findings=_int(loop_raw.get("backlog_min_findings"), 8),
        full_rejudge_every=_int(loop_raw.get("full_rejudge_every"), 3),
        judge_tiering=_tiering(loop_raw.get("judge_tiering")),
        inner_loop_hint_minutes=max(_float(loop_raw.get("inner_loop_hint_minutes"), 15.0), 0.0),
        floor_first=loop_raw.get("floor_first") is not False,
        fixed_surfaces=tuple(s.match for s in surfaces),
        surfaces=surfaces,
        narrative_mode=narrative_mode if narrative_mode in NARRATIVE_MODES else "auto",
        scoped_capture=loop_raw.get("scoped_capture") is not False,
        recurring_after=_int(loop_raw.get("recurring_after"), 2),
        plateau_rounds=_int(loop_raw.get("plateau_rounds"), 3),
        product_repo=str(loop_raw.get("product_repo") or "").strip() or None,
        max_new_issues=_int(loop_raw.get("max_new_issues"), 3, minimum=0),
        writable_scopes=_scopes(loop_raw.get("writable_scopes")),
    )
    gate_raw = data.get("deploy_gate") if isinstance(data.get("deploy_gate"), dict) else {}
    url = str(gate_raw.get("health_url") or "").strip() or None
    gate = DeployGateConfig(
        health_url=url,
        sha_field=str(gate_raw.get("sha_field") or "git_sha").strip() or "git_sha",
        samples=_int(gate_raw.get("samples"), 5),
        interval_seconds=_float(gate_raw.get("interval_seconds"), 5.0),
        attempts=_int(gate_raw.get("attempts"), 12),
        retry_seconds=_float(gate_raw.get("retry_seconds"), 30.0),
    )
    return DDDConfig(
        loop=loop,
        deploy_gate=gate,
        timeouts=_parse_timeouts(data.get("timeouts")),
        inner_loop=_parse_inner(data.get("inner_loop"), data.get("inner_loop_off_reason")),
        auth_preflight=_parse_auth(data.get("auth_preflight")),
        product=_parse_product(data.get("product")),
        fix_gate=_parse_fix_gate(data.get("fix_gate")),
    )


def load(ddd_dir: str | Path | None = None) -> DDDConfig:
    """Load ``<ddd_dir>/config.yaml`` (resolved like every other DDD state)."""
    try:
        if ddd_dir is None:
            from scripts.ddd.runstate import _resolve_ddd_dir

            ddd_dir = _resolve_ddd_dir()
        cfg = Path(ddd_dir) / "config.yaml"
        if not cfg.exists():
            return DDDConfig()
        return parse(yaml.safe_load(cfg.read_text()) or {})
    except Exception:
        return DDDConfig()
