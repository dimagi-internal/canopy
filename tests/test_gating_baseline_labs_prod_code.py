"""The fleet rail on free-form code against the labs production database (gating-baseline `always`).

WHY: a snippet run on labs prod runs with the app's write-capable DB login and every app
secret, as nobody in particular. Every agent reaches labs through its MCP tools (ops_* and
indicators_* for reads, data_load_run for reference-data loads, step-up for writes as a
person). connect-labs' run-labs-command workflow is for people only: no agent dispatches it,
not even with a named data load (those are labs' data_load_run tool).

The NEGATIVE half matters as much: reading the workflow's source or its runs, a local
`manage.py shell`, ECS exec on a non-labs cluster and a human's own session stay free.

Run: uv run pytest tests/test_gating_baseline_labs_prod_code.py
"""
import importlib.machinery
import importlib.util
import json
from pathlib import Path

import pytest

PLUGIN = Path(__file__).parent.parent / "plugins" / "canopy"

# Built at runtime so the literals never sit on a Bash command line the guard scans.
WF = "run-labs-" + "command"
DISPATCH = f"gh workflow run {WF}.yml -R dimagi-internal/connect-labs --ref main"
TOOL = "tools/run_labs_" + "command.py"
RDS = "labs-jj-db.abc123.us-east-1.rds." + "amazonaws.com"


def _guard():
    loader = importlib.machinery.SourceFileLoader(
        "gating_guard_labs_prod", str(PLUGIN / "agent-core" / "gating_guard.py"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    guard = importlib.util.module_from_spec(spec)
    loader.exec_module(guard)
    return guard


@pytest.fixture
def call(monkeypatch, tmp_path):
    monkeypatch.setenv("CANOPY_PLUGIN_DIR", str(PLUGIN))
    guard = _guard()
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "gating.json").write_text(
        json.dumps({"slug": "eva", "channels": [], "deny": [], "approve": []}))
    return lambda cmd: guard.run(
        str(tmp_path), {"tool_name": "Bash", "tool_input": {"command": cmd}})


@pytest.mark.parametrize("cmd", [
    DISPATCH + " -f command='shell -c \"from users.models import User; print(User.objects.count())\"'",
    DISPATCH + ' -f command="run_sealed shell -c print(1)" -f recipient=abc',
    DISPATCH + " -f command=dumpdata",
    DISPATCH + " -f command=load_boundariesX",
    f"gh workflow run {WF} --repo dimagi-internal/connect-labs -F command=clear_sql_cache",
    f"gh api -X POST repos/dimagi-internal/connect-labs/actions/workflows/{WF}.yml/dispatches "
    "-f ref=main -f inputs[command]=load_boundaries",
    f'.venv/bin/python {TOOL} "shell -c print(1)"',
    f"python {TOOL} dumpdata auth",
    "bin/hal-labs-prod-" + "read snippet.py",
    # The named data loads are labs' data_load_run tool now: the workflow is for people only.
    DISPATCH + ' -f command="load_geopode_from_drive --iso NGA"',
    DISPATCH + " -f command=load_boundaries -f recipient=abc",
    DISPATCH + " --field command='load_hdx_cod --country KEN'",
    f'.venv/bin/python {TOOL} "load_indicators --source who"',
    f"python {TOOL} load_ward_populations",
    "aws ecs execute-command --cluster labs-jj-cluster --task abc --container web "
    "--interactive --command 'python manage.py shell'",
    "AWS_PROFILE=labs aws ecs run-task --cluster labs-jj-cluster --task-definition web "
    "--overrides '{\"containerOverrides\":[{\"name\":\"web\",\"command\":[\"python\",\"manage.py\",\"dumpdata\"]}]}'",
    f"psql postgresql://app@{RDS}:5432/labs -c 'select 1'",
    f"DATABASE_URL=postgres://app@{RDS}/labs python manage.py dbshell",
    # command position sees through wrappers, quotes and nested shells
    f"sudo -E env PYTHONPATH=. python3 {TOOL} dumpdata",
    f"uv run {TOOL} dumpdata",
    f"bash -c 'python {TOOL} dumpdata'",
    "out=$(bin/hal-labs-prod-" + "read q.py)",
    f'git status && gh workflow run "{WF}.yml" -f command=dumpdata',
    f"cd x; time {TOOL} dumpdata",
])
def test_free_form_code_on_labs_prod_is_blocked_and_names_the_path(call, cmd):
    code, _, err = call(cmd)
    assert code == 2, cmd
    assert "ops_*" in err and "indicators_*" in err and "canopy act-as" in err
    assert "data_load_run" in err and "data_loads_list" in err


@pytest.mark.parametrize("cmd", [
    f"gh workflow view {WF}.yml --repo dimagi-internal/connect-labs",
    f"gh run list --workflow {WF}.yml --repo dimagi-internal/connect-labs",
    f"grep -n command .github/workflows/{WF}.yml",
    "python manage.py shell -c 'print(1)'",
    "uv run python manage.py dbshell",
    "aws ecs execute-command --cluster dev-cluster --task abc --command bash",
    "aws ecs describe-services --cluster labs-jj-cluster --services labs-jj-web",
    "aws logs tail /ecs/labs-jj-web --profile labs-observe --since 10m",
    # NAMING the workflow, the script or the wrapper is not running it: a grep, a read of the
    # file, a commit message, an echo, a heredoc body.
    f"grep -rn 'run_labs_command.py\\|hal-labs-prod-read' . | head",
    f"grep -rnE '{WF}|ecs execute-command' docs",
    f"cat {TOOL}; git log --oneline -- {TOOL}",
    f"git rm {TOOL} bin/hal-labs-prod-" + "read",
    f'git commit -m "retire bin/hal-labs-prod-read; agents never {DISPATCH}" && git push',
    f"echo 'never run python {TOOL} or aws ecs execute-command --cluster labs-x'",
    f"cat > notes.md <<'EOF'\npython {TOOL} dumpdata\naws ecs execute-command --cluster labs-x\nEOF",
    f"gh pr create --title 'drop {WF}' --body 'aws ecs run-task --overrides x --cluster labs'",
])
def test_everything_else_passes(call, cmd):
    code, _, err = call(cmd)
    assert code == 0, (cmd, err)


RUN = "ecs run-task --cluster labs-jj-cluster --task-definition web --overrides '{}'"
EXEC = "ecs execute-command --cluster labs-jj-cluster --task abc --command 'python manage.py shell'"


@pytest.mark.parametrize("cmd", [f"aws --profile labs-readwrite {RUN}", f"aws --profile=labs-readwrite {EXEC}",
                                 f"cd x && aws --profile labs-readwrite {EXEC}"])
def test_an_emergency_runs_with_the_access_a_person_approved(call, cmd):
    """`labs-readwrite` exists only under a passkey approval; without one AWS refuses the call."""
    code, _, err = call(cmd)
    assert code == 0, (cmd, err)


@pytest.mark.parametrize("cmd", [
    f"aws --profile labs {RUN}",
    f"aws --profile labs-readwrite-x {RUN}",
    f"aws --profile labs-readwrite {RUN} --profile labs",
    f"AWS_PROFILE=labs-readwrite aws {RUN}",
    "aws ecs execute-command --cluster labs-jj-cluster --task abc --command 'echo --profile labs-readwrite x'",
    f"aws --profile labs-readwrite sts get-caller-identity; aws {RUN}",
    f"psql postgresql://app@{RDS}:5432/labs -c 'select 1' # aws --profile labs-readwrite ",
    DISPATCH + " -f command='shell -c x' # aws --profile labs-readwrite ",
])
def test_nothing_else_opens_the_emergency_way(call, cmd):
    code, _, err = call(cmd)
    assert code == 2, cmd
    assert "canopy aws request --role labs-readwrite" in err


def test_a_humans_own_session_is_not_bound(monkeypatch, tmp_path):
    monkeypatch.setenv("CANOPY_PLUGIN_DIR", str(PLUGIN))
    for var in ("CANOPY_AGENT_SLUG", "CANOPY_AGENT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    guard = _guard()
    payload = {"tool_name": "Bash", "cwd": str(tmp_path),
               "tool_input": {"command": DISPATCH + " -f command=dumpdata"}}
    code, _, _ = guard.run_session(payload, env={})
    assert code == 0


def test_every_labs_rail_says_what_to_do_when_the_tools_are_not_there():
    """The tools it names are absent where connect-labs is not signed in, and the message did not say so."""
    rules = json.loads((PLUGIN / "agent-core" / "gating-baseline.json").read_text())
    text = [r["message"] for group in rules.values() if isinstance(group, list) for r in group
            if isinstance(r, dict) and "the ops_* tools" in r.get("message", "")]
    assert len(text) == 3
    assert all("not signed in on this machine" in m and "ToolSearch" in m for m in text)
