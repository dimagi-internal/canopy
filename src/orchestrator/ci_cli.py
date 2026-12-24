"""`canopy ci`: what a repo's CI runs, how fast it is, whether it is down, what keeps failing, and what it catches.

Each command keeps its own argparse parser (`ci_gates`, `ci_speed`, …), so its
`--help` carries the whole explanation; click only routes to it. Nothing here writes: they
read git and the GitHub API through `gh`.
"""
from __future__ import annotations

import sys

import click

_RAW = {"ignore_unknown_options": True, "help_option_names": []}


@click.group("ci")
def ci_group() -> None:
    """CI for any repo: which gates fire, how fast it is, is it down, what keeps failing, what it catches."""


def _command(name: str, short: str):
    @ci_group.command(name, short_help=short, context_settings=_RAW)
    @click.argument("args", nargs=-1, type=click.UNPROCESSED)
    def run(args):
        import importlib  # noqa: PLC0415 - loaded only when asked for

        sys.exit(importlib.import_module(f"orchestrator.ci_{name}").main(list(args)))

    return run


gates = _command("gates", "Which CI gates fire on this branch's changes, and why.")
speed = _command("speed", "Measure PR feedback, merge queue and deploy time from real runs.")
health = _command("health", "Tell a CI outage from repos that were only quiet.")
failing = _command("failing", "Workflows that keep failing on the default branch.")
caught = _command("caught", "What each merge-queue check caught: real problems, or noise?")
