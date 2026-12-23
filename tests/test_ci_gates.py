"""Which CI gates apply to a branch (`canopy ci gates`), each case a real workflow shape that misleads."""
import pytest

from orchestrator import ci_gates as g


# ---- normalise_on: the three shapes an `on:` block comes in -------------------------

def test_yaml_parses_the_bare_key_on_as_the_boolean_true():
    """YAML 1.1 treats `on` as a boolean, so `doc.get("on")` is None for every
    workflow and a naive enumerator reports them all as having no trigger. This
    is the single most likely way for this tool to be silently useless."""
    import yaml
    doc = yaml.safe_load("on: [push, pull_request]\njobs: {}\n")
    assert "on" not in doc and True in doc, "if this ever changes, simplify main()"


def test_list_form():
    assert g.normalise_on(["push", "pull_request"]) == {"push": {}, "pull_request": {}}


def test_scalar_form():
    assert g.normalise_on("push") == {"push": {}}


def test_mapping_form_keeps_the_filters():
    out = g.normalise_on({"pull_request": {"paths": ["a/**"]}})
    assert out["pull_request"]["paths"] == ["a/**"]


def test_mapping_with_a_null_value_does_not_crash():
    """`on:\n  push:\n  pull_request:` parses each value as None."""
    assert g.normalise_on({"push": None}) == {"push": {}}


# ---- paths_match --------------------------------------------------------------------

def test_double_star_matches_a_nested_file():
    """`apps/**` must match `apps/inbound/schemas.py` — plain fnmatch does not
    treat `**` specially, which is why there is a prefix branch."""
    assert g.paths_match(["apps/inbound/schemas.py"], ["apps/**"])


def test_a_glob_with_a_suffix_matches():
    assert g.paths_match(["apps/inbound/schemas.py"], ["apps/**/schemas.py"])


def test_a_non_matching_path_is_false():
    assert not g.paths_match(["src/orchestrator/agent_cli.py"], ["plugins/canopy/mcp/**"])


# ---- verdict: the judgments that were actually got wrong ----------------------------

def test_a_pull_request_gate_with_no_paths_filter_always_fires():
    fires, why = g.verdict({"pull_request": {}}, ["anything.py"], "feature")
    assert fires and "no paths filter" in why


def test_regen_openapi_shape_fires_when_its_path_is_touched():
    """dismissed UNOPENED because the filename reads like a
    scheduled regeneration job. It is `on: pull_request` with a paths filter,
    it was required, and it failed 37s after the push."""
    events = {"pull_request": {"paths": ["apps/**/api.py", "apps/**/schemas.py"]}}
    fires, why = g.verdict(events, ["apps/inbound/schemas.py"], "feature")
    assert fires and "paths filter matched" in why


def test_regen_openapi_shape_does_not_fire_on_an_unrelated_change():
    """Path filters cut both ways — a gate in the listing can be irrelevant."""
    events = {"pull_request": {"paths": ["apps/**/schemas.py"]}}
    fires, why = g.verdict(events, ["frontend/src/App.tsx"], "feature")
    assert not fires and "excludes every changed file" in why


def test_a_release_workflow_pinned_to_main_does_not_fire_on_a_feature_branch():
    """canopy's release.yml is `push: branches: [main]`. Reporting it as a gate
    to wait for sends the turn waiting for something that can never arrive."""
    fires, why = g.verdict({"push": {"branches": ["main"]}}, ["x.py"], "agent/my-fix")
    assert not fires
    assert "only on branch(es) main" in why and "agent/my-fix" in why


def test_the_same_workflow_does_fire_once_you_are_on_main():
    fires, _ = g.verdict({"push": {"branches": ["main"]}}, ["x.py"], "main")
    assert fires


def test_a_tag_triggered_publish_never_fires_on_a_branch_push():
    """a package publisher is `push: tags: [canopy-ui-v*]` with no
    `branches:` — a branch push does not trigger it at all."""
    fires, why = g.verdict({"push": {"tags": ["canopy-ui-v*"]}}, ["x.py"], "feature")
    assert not fires and "only on tags" in why


def test_a_schedule_only_workflow_is_reported_with_its_real_triggers():
    """The reason matters as much as the verdict — 'no push/pull_request trigger'
    plus what it DOES have, so nobody re-derives it by opening the file."""
    fires, why = g.verdict({"schedule": {}, "workflow_dispatch": {}}, ["x.py"], "feature")
    assert not fires
    assert "schedule" in why and "workflow_dispatch" in why


def test_paths_ignore_excluding_everything_means_it_does_not_fire():
    events = {"pull_request": {"paths-ignore": ["docs/**"]}}
    fires, _ = g.verdict(events, ["docs/a.md", "docs/b.md"], "feature")
    assert not fires


def test_paths_ignore_still_fires_when_one_real_file_changed():
    events = {"pull_request": {"paths-ignore": ["docs/**"]}}
    fires, _ = g.verdict(events, ["docs/a.md", "src/app.py"], "feature")
    assert fires


def test_pull_request_branches_filter_is_not_applied_to_the_head_branch():
    """A pull_request's `branches:` filters the BASE, not the head — judging it
    against the head branch would wrongly drop gates from the denominator."""
    events = {"pull_request": {"branches": ["main"]}}
    fires, _ = g.verdict(events, ["x.py"], "agent/my-fix")
    assert fires, "the PR targets main; the head branch name is irrelevant here"


# ---- commands -----------------------------------------------------------------------

def test_run_lines_are_extracted_so_the_gates_are_visible():
    doc = {"jobs": {"t": {"steps": [
        {"uses": "actions/checkout@v4"},
        {"run": "uv sync --extra browser\nuv run pytest -q"},
    ]}}}
    assert g.commands(doc) == ["uv sync --extra browser", "uv run pytest -q"]


def test_comment_lines_are_dropped_from_the_command_list():
    doc = {"jobs": {"t": {"steps": [{"run": "# set up\nmake test"}]}}}
    assert g.commands(doc) == ["make test"]
