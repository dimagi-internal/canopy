#!/usr/bin/env python3
"""Rail: in a ONE-SHOT runner turn, nothing may be left running in the background.

A cloud-runner turn is one prompt. When the model ends its turn, `claude -p` exits
(or, under the ACP executor, the prompt request resolves and the runner closes the
agent — canopy-web `runner/ec2/cloud_runner.py::run_acp`, `agent.close()` in its
`finally`). A background task's completion notification then has nobody to deliver
to: the session is gone, and nothing re-opens it. Typical failures (ACP): a sync turn
starts collection as background Bash jobs, says "I'll pick this back up as soon as each
one reports back" and ends — the sync stalls; a fix turn runs its full test suite with
run_in_background, says "I'll wait for the task notification", and the fix is never
committed.

**Scoped to where that is true.** A LAPTOP runner turn is different: the runner
types the prompt into a persistent, interactive emdash session
(canopy_runner/execute.py), which stays open after the turn and IS woken by a
background task's notification. So the rail fires only when the session's
environment says it was spawned by a one-shot runner:

  CANOPY_ONE_SHOT_TURN=1|0   explicit — wins either way (a runner that knows)
  CANOPY_REQUESTED_BY        set (even blank) on EVERY cloud-runner turn by
                             `_github_turn_env`, and by nothing else — not the
                             laptop runner, not an interactive human session

Interactive human sessions and laptop emdash turns are untouched.

The ONE sanctioned wait shape (`ONE_SHOT_POLL`, also in sleep_cap_guard.py, background_wait_guard.py
and agent-core/turn.md) is named in every refusal, because Claude Code's own hints point at exactly
the tools denied here (Monitor, run_in_background) and it refuses a leading `sleep N; check`.

Denied in a one-shot turn:
  Bash  with run_in_background: true
  Agent / Task  with run_in_background: true, a `fork` subagent, or remote
        isolation (all of which run detached and report back by notification)
  Monitor, ScheduleWakeup, CronCreate — waits that resume a session later

Stdlib only (system python3, like every canopy hook).
"""
import json
import os
import sys

#: The one wait shape a one-shot turn may use — the same words as sleep_cap_guard.ONE_SHOT_POLL
#: (tests/test_one_shot_wait_shape.py pins the two, background_wait_guard.py and turn.md together).
ONE_SHOT_POLL = (
    "`canopy wait pr <n>` (its checks; `--merged` for its merge) or `canopy wait run <id>`, with the "
    "Bash call's `timeout: 270000`: it waits at most 240 s, prints the states, and exits 0 good, "
    "1 not good, 3 not yet (run it again). For anything else, "
    "a single foreground Bash call of at most 270 s that loops a check with short sleeps inside, "
    "with the call's `timeout` set to cover the loop: "
    "`for i in $(seq 1 8); do <check> && break; sleep 30; done` with timeout: 270000 — then "
    "decide, and make another such call if it is still not done. Not a leading `sleep N; <check>` "
    "(Claude Code refuses it), and not Monitor or a background command (a one-shot turn refuses "
    "them, whatever Claude Code's hints say)"
)

FIX = ("run the work in the FOREGROUND — split long runs into chunks under 10 minutes (the Bash "
       "timeout cap is 600000 ms) and loop; never end the turn with work outstanding. To WAIT "
       "for something (CI, a merge, a deploy, another turn), use " + ONE_SHOT_POLL)

#: What to do instead of a background or forked sub-agent: the split itself is fine.
FOREGROUND_AGENTS = (" Sub-agents still work here, and still in parallel: use one that is not a "
                     "fork (subagent_type: general-purpose, with the context it needs in its "
                     "prompt) and run_in_background: false. Several in one message run at the "
                     "same time and all return before you go on. The same refusal meets every "
                     "fork in this turn, so change them all.")

#: Tools whose whole job is to resume the session later. Never useful in a one-shot turn.
_WAIT_TOOLS = {"Monitor", "ScheduleWakeup", "CronCreate"}
_SUBAGENT_TOOLS = {"Agent", "Task"}


def one_shot_turn(env=None) -> bool:
    """True when this session is an unattended runner turn that ends for good when the
    model stops — see the module docstring for why the laptop runner is excluded."""
    env = os.environ if env is None else env
    flag = (env.get("CANOPY_ONE_SHOT_TURN") or "").strip().lower()
    if flag:
        return flag not in ("0", "false", "no", "off")
    return "CANOPY_REQUESTED_BY" in env


def _truthy(v) -> bool:
    return v is True or (isinstance(v, str) and v.strip().lower() in ("true", "1", "yes"))


def decide(tool: str, tool_input: dict):
    """None to allow, else the reason to refuse — for a session already known one-shot."""
    ti = tool_input if isinstance(tool_input, dict) else {}
    if tool == "Bash" and _truthy(ti.get("run_in_background")):
        return "a background Bash command"
    if tool in _SUBAGENT_TOOLS:
        if _truthy(ti.get("run_in_background")):
            return f"a background {tool} (run_in_background)"
        if str(ti.get("subagent_type") or "").strip().lower() == "fork":
            return f"a forked {tool} (a fork always runs in the background)"
        if str(ti.get("isolation") or "").strip().lower() == "remote":
            return f"a remote {tool} (remote isolation always runs in the background)"
    if tool in _WAIT_TOOLS:
        return f"{tool} (it resumes the session later)"
    return None


def main() -> int:
    if not one_shot_turn():
        return 0                            # interactive / laptop session: not ours to judge
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return 0
    tool = data.get("tool_name", "")
    what = decide(tool, data.get("tool_input") or {})
    if what:
        print(f"canopy: blocked {what}. This is a one-shot runner turn: when you end your "
              f"turn the session ends, and a background task's notification can never "
              f"resume it — the work would be silently dropped. Instead, {FIX}."
              + (FOREGROUND_AGENTS if tool in _SUBAGENT_TOOLS else ""),
              file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
