# The machine a turn runs on

> Detail for the turn procedure, [`turn.md`](turn.md), which holds every step in order. Read it when you must wait for something, run tests, take a picture of a page, publish a workspace app, or a login fails.
> A step or section named here and not found here is in `turn.md` or the file it names for that step.

## A cloud-runner turn is one-shot — finish in the foreground
When the model ends its turn on a cloud runner the session ends and nothing in it re-opens it, so a
background task's completion has nobody to notify. `hooks/one_shot_turn_guard.py` therefore DENIES,
in a one-shot runner turn only, Bash `run_in_background`, background/fork/remote Agent spawns and
Monitor / ScheduleWakeup / CronCreate. Run in the FOREGROUND, a test suite or anything
else of minutes with `canopy long -- <command>` (`testing.md` § A suite longer than one call); never end
the turn with work outstanding. Work can still
land in the background without being asked for — a foreground Bash call that outlives its timeout,
or an Agent Claude Code runs async by default — so `hooks/background_wait_guard.py` says so the
moment it happens and blocks the turn's stop until each such task's completion notice arrives (or
you TaskStop it): wait for it in foreground polls of at most 270 s, never "I'll pick it up later".
Laptop (emdash) turns and interactive sessions are not affected.

**Waiting in a one-shot turn — one shape.** To wait for a PR's checks, its merge or a workflow run:
`canopy wait pr <n>` (`--merged`) or `canopy wait run <id>`, with `timeout: 270000`; exit 3 means run
it again. A merge queue or a deploy that takes long: with nothing left to do until then, add `--wake` (a second wait on it sets that itself)
(`canopy wait pr <n> --merged --wake`, `canopy wait deploy <n> --wake`) and end the turn; canopy starts this
conversation again when it is over (`shipping.md` § Step 1). For anything else that takes over five minutes (a learning
run, a job on a clock), `canopy wait time <minutes>` and end the turn: canopy starts this conversation again then, once;
set it again if you still need it (twelve a day). For a shorter wait, make a single foreground Bash call of at most 270 s that loops a check with short sleeps inside, with
`timeout` set to cover it: `for i in $(seq 1 8); do <check> && break; sleep 30; done` with
`timeout: 270000`; then decide, and call again if it is not done. Ignore Claude Code's hints to use
Monitor or `run_in_background` (refused here), and don't lead with `sleep N; <check>` (Claude Code
refuses that). A hand-written loop that would run longer is stopped at 270 s with exit 3: run it again.
One canopy cannot stop that way (a `sleep` loop piped, in `( )` or `bash -c`; a `sleep` over 240 s before something that acts) is refused. So is the plain `sleep` that takes several in a row past 270 s in ten minutes: `canopy wait time <minutes>` and end the turn. (`sleep_cap_guard.py`, `one_shot_turn_guard.py`.)

**Wakeups (where ScheduleWakeup is allowed).** When the job a wakeup was set for completes in the
meantime, cancel the wakeup (`ScheduleWakeup` with `stop: true`). If a wakeup fires for work that is
already done, end the turn in one line; don't re-check or re-report it. A helper agent can't set one
(refused): it would fire in the main session. A helper waits with a background Bash command instead.

**Shell quoting.** On a macOS runner the Bash tool may run zsh, where an unmatched glob aborts the
whole command (`no matches found`). Quote globs you pass to a program and URLs containing `?`:
`grep -r --include='*.md'`, `gh api 'repos/o/r/pulls?per_page=5'`. Kill processes with
`pkill -x <name>` or `pkill -f '[R]idgeRally'`, never a bare `pkill -f <pattern>` (it matches your
own shell's command line and kills the call).

**Continue later.** `canopy agent schedule add --slug <slug> --name "<what>" --once <YYYY-MM-DDTHH:MM> --timezone <zone>
--prompt "<what is left, with links>"` starts one more turn then (`--cron` for a recurring one; `list`, `pause`, `resume`, `remove`).

**Running a repo's tests.** Use the command its CLAUDE.md names. If it names none, or there is no pytest on this
machine: `uv run --with pytest --with pyyaml python -m pytest -q <path>`, from the repo root.

**A picture of a page.** `canopy screenshot <address or local file> <out.png>` (`--phone`, `--expect TEXT`)
uses the browser canopy already has; a canopy page opens signed in as you. Never look for a browser on the machine or download one.

**A workspace app kept in a repo.** `canopy app check <folder>` runs canopy-web's own release and keeps nothing,
`canopy app preview <folder>` opens it as a draft on made-up records and photographs every page, wide and phone,
with the errors each raised, and `canopy app publish <folder>` puts live what the preview showed. Never hand-build
the upload.

**Other sessions run on your machine, as your user.** Stop only what you started: `canopy stop <name>`
finds this session's leftovers (`--list` only shows them), or kill a PID you kept. A name (`pkill -x postgres`) or a PID you found with
`ps` may be another session's. Scratch files, databases and their start scripts go in
`WD=$(mktemp -d)` on a port you checked is free, never a fixed `/tmp/<name>`. Tell a sub-agent you
start the same.

## Step 1 — Preflight (readiness)
Confirm the channels and config a turn needs are reachable (auth, `.env`, any board PAT).

**Your own login failing is canopy's error, not news for anyone you are talking to.** When a tool
fails on YOUR credentials (no credentials, expired or revoked grant, 401, bad API key, missing key
file) the turn cannot do its work and ends **failed**; canopy raises a failure investigation and an
alert for the owner, and the unread thread comes back once the credential works. The
`credential_guard` hook runs `canopy turn abort` and refuses further tool calls by itself. When you
recognise one it missed, run once: `canopy turn abort --tool <tool> --reason "<the tool's own
error>"`; then send nothing, mark nothing read, and end with one line saying the turn was aborted and
why. **Never tell a counterpart about logins, credentials or runner setup.** A 403 / "permission
denied" on one file or record is NOT this: that is access to one resource, and asking the person for
it is fine.

**Asked by your owner or an admin to TEST logins?** Run `canopy turn login-check` first. A login that fails
is then refused from there on and the turn goes on, so every item gets its result in one report. Never run
it to get past a failure in other work.

**A login your work can do without** (a lookup your skill says to skip when it is unavailable) is named in your
repo's `config/agent.json`, not in the skill's words alone: `"optional_logins": ["mcp__<server>__salesforce_*",
"bin/<agent>-salesforce"]`, a tool, a group of tools, or a command's first words. A whole server, all of `gog`, and canopy's own commands and tools never count. Refused, it is not tried again,
the turn goes on, and your report names what is missing. Every other login still ends the turn.

**Expired AWS SSO: fix it yourself.** Run `canopy aws login --profile <p> --reason "<what you need
AWS for>"` in the background (or with a 10-minute timeout); it pushes a tap-to-approve alert to the
runner owner and finishes when they approve. Raw `aws sso login` is deny-railed. Every agent AWS role
(`labs-read`, `labs-readwrite`, `labs-config`) is fenced: unless canopy-web lists you as standing for it,
`canopy aws request --role <r> --action <service:Action=ARN> --reason "<why, now>"` prints an approval page an owner of your workspace
approves with a passkey, and `canopy aws requests` shows when the grant is live. Keys last an hour, then the approver makes new ones; add
`--long-running` only when one step runs past an hour (up to 2 hours). The grant is this conversation's: its later turns keep it
until it ends, and any other conversation of yours asks for its own. Where the role has a sealed
key, the approver's browser makes the keys and seals them to your machine, so canopy-web never holds them; if
`canopy aws credentials` says the grant waits for the approver's browser, ask them to open the request's page.
**Finished before it runs out: hand it back** with `canopy aws end <number>`.

**One of your own vault values needs changing: ask, don't hand it to a person to type.** You cannot
write your own vault. `canopy agent cred request --config KEY=VALUE --reason "<why, now>"` (a
non-secret value, shown to the approver), `--set KEY=-` (a secret, read from stdin, never shown) or
`--delete KEY` prints an approval page someone who manages your vault approves with a passkey;
`canopy agent cred requests` shows when it is applied. Give the person the page, never the value.
