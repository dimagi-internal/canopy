# Shipping: what gates a PR, and waiting on it

> Detail for the ship loop, [`shipping.md`](shipping.md). Read it when the short form there does not settle what you see: which checks gate a repo, a wait that ends oddly, a check log, several PRs, or a `gh` command that errored. A step named here and not found here is there.

## Step 0 — is there anything to wait FOR?

**This is the step that pays**, because most of the time the answer removes the wait entirely. One
call, and the answer is **not guessable** ("agent repos have no CI" is not a safe assumption;
re-derive each repo's row, do not carry a table of them):

```bash
gh run list --commit "$(gh pr view <n> --json headRefOid -q .headRefOid)"   # no rows => nothing to wait for, merge now
```

An agent's lent token is refused `gh pr checks` ("Resource not accessible by personal access token"), so ask
this way. If this is refused too, the token was not given Actions on that repo: that is not "no rows". Use the
login your repo's own shipping notes name for it, or say the checks could not be read.

⚠️ **No rows has TWO meanings and this command cannot tell them apart.** It is also
what you get when a provider outage DROPPED the `pull_request` event on a repo that does have
gates — and merging on the Step-0 reading then ships unverified code. Disambiguate before acting on it:

```bash
# Best, WHEN IT WORKS: the repo's own list of required checks.
gh api repos/<owner>/<repo>/branches/main/protection --jq .required_status_checks.contexts
```

**Required contexts non-empty + no runs = the event was dropped**, not "no
CI here."

⚠️ **That call 403s on a private repo without branch protection** (`Upgrade to GitHub Pro or make
this repository public…`), as agent repos typically are. A 403 is NOT "no required checks"; it
means you cannot ask. Fall back to the workflow files plus the run list, which work everywhere:

```bash
grep -l 'pull_request' .github/workflows/*.yml   # does this repo gate PRs at all?
gh run list --branch <branch> --limit 5          # did anything actually fire?
```

**Workflows trigger on `pull_request` + zero runs for the branch = dropped.**
**No workflow triggers on `pull_request` = genuinely no gates; merge.**
See `shipping-cases.md` § Dropped events.

**A repo can be gated two different ways and NEITHER endpoint sees both — read both.** GitHub
has legacy *branch protection* and newer *rulesets*. The `branches/main/protection` endpoint above
is blind to rulesets, and its blindness is a **404** (`Branch not protected`) on a branch that is in
fact protected — failing toward **"no gates"**, the expensive direction. The rules endpoint has the
mirror-image blind spot: it reports ruleset rules and omits legacy protection. Run both and union
them:

```bash
# rulesets (invisible to the legacy endpoint)
gh api repos/<owner>/<repo>/rules/branches/main --jq '[.[].type]'        # merge_queue? pull_request?
gh api repos/<owner>/<repo>/rules/branches/main \
  --jq '[.[]|select(.type=="required_status_checks").parameters.required_status_checks[].context]'
# legacy protection (invisible to the rules endpoint; 404 simply means "none of this kind")
gh api repos/<owner>/<repo>/branches/main/protection --jq .required_status_checks.contexts
```

The `[.[].type]` call is also how you learn the **merge shape** without discovering it from a
rejected merge: a `merge_queue` rule means no strategy flag (`shipping-cases.md` § Merge-queue repos). Repos without a queue take
`gh pr merge <n> --squash` (or `--auto` when gates are required).

**No required checks (most private agent repos): nothing holds a merge back, and `--auto` merges at
once,** with the tests still running. Join the wait to the merge with `&&`, never `;`, so a check that
failed, is still running (exit 3: run it again) or cannot be read stops it. Never pipe that wait
(`| tail`): the merge then sees the pipe's answer.
`canopy wait pr <n> --repo <owner>/<repo> && gh pr merge <n> --repo <owner>/<repo> --squash`.
A `gh pr merge` without `--auto` is refused in an agent's session while the PR's runs are going, failed or about to
start, and in the same command that opens the PR.

**Which gates fire on this branch, and what they run:** `canopy ci gates` (`--show-commands`) reads
every workflow's triggers and path filters against your changed files, committed or not. A
workflow's file name does not say when it runs. `canopy ci speed <owner>/<repo>` measures where
CI and deploy time goes; `canopy ci health --org <org> --since <date>` tells an Actions outage from
repos nobody pushed to; `canopy ci failing --org <org> --repos <a,b>` names the scheduled and post-merge
workflows that keep failing on the default branch, which no PR shows.

**Know the merge latency too, not just the shape.** Time the first merge on a repo; a poll interval
longer than the merge costs more than the thing it waits on.

## Also check the org: an empty answer from `gh`

`gh … -R` against the wrong org answers `[]` / "no results" with **exit 0** — and an empty answer
is exactly the shape of "nothing to worry about." When a `gh` query returns nothing and the
conclusion you're about to draw is *"clear to proceed"*, confirm the repo first:
`gh repo view -R <owner>/<name> --json name` errors loudly where `pr list` stays quiet.
(canopy-web is `dimagi-internal/canopy-web`, not `jjackson/…`.)

## Step 1 — the wait: `canopy wait`

```bash
canopy wait pr <n> --repo <owner>/<repo>            # until every check has finished
canopy wait pr <n> --repo <owner>/<repo> --merged   # until it is merged, or nothing will merge it
canopy wait run <run-id> --repo <owner>/<repo>      # until a workflow run has finished
canopy wait deploy <n> --repo <owner>/<repo>        # until a deploy that carries merged PR <n> has finished
```

Run it in the FOREGROUND with the Bash call's `timeout: 270000`, in any kind of turn. Each call waits
at most 240 s, so the prompt cache stays warm, prints the state table, and its exit code is the answer:

| exit | means | do |
|---|---|---|
| 0 | settled and good | go on |
| 1 | settled and not good: a check failed, it conflicts with its base branch or is behind one that must be up to date, a required check never started, no check started within 5 minutes of the push, the PR closed, it left the merge queue unmerged, or the queue calls it unmergeable or is testing a commit from before your last push (it prints the steps) | read the table, fix |
| 3 | not settled | checks: the same command again. A merge, a deploy or a run: other work, then `--wake` and end the turn (below). A second wait on it in the same turn (not a helper agent's) does not wait: it sets that wake-up itself, and says so in the line with the state |
| 4 | GitHub could not be read | see below. A used-up limit is named with its reset time: stop reading until then |

**A merge queue or a deploy that takes long: end your turn, don't hold it open.**

```bash
canopy wait pr <n> --repo <owner>/<repo> --merged --wake   # canopy starts this conversation again when it is over
canopy wait deploy <n> --repo <owner>/<repo> --wake        # the same for the deploy; before the merge too
canopy wait run <run-id> --repo <owner>/<repo> --wake      # the same for a workflow run you started
```

canopy starts this conversation's next turn once, with a message that says what happened and the link: merged,
closed, conflict, a failed check, out of the queue, deployed, deploy failed, the run ended, or `--hours` (6) are over. When it says
canopy waits, finish the rest, say in your reply what is left, and end the turn. When it is refused (a private repo, a
turn that may not set up a schedule) it says so: wait as above. It is the conversation that is started, so a helper
agent leaves this to the main session. The MCP tool is `watch_pull_request`; `stop_watching_pull_request` takes it back.
A `canopy wait` that reads the merge, the finished deploy or the passed run takes back a wake-up set for just that, and says
so. A `canopy wait deploy` that finds only the merge done takes back the one for the merge: to be woken for the deploy, add `--wake`.

**Is a canopy merge live on this machine?** The `canopy` command updates first, the plugin (rules, hooks, skills) later:

```bash
canopy wait plugin --for-pr <n>     # or a version: canopy wait plugin 1.2.3. Reads once
```

Exit 0: that version or a later one is installed, so a session that starts now loads it; one already running, yours
included, may keep the old hooks until it restarts. Exit 3: not yet. Don't poll the plugin folder or hold the turn for
it, and there is no `--wake` for this: say in your reply what is left to check, end the turn, and run it in a later one.

**Did a merged rail do its job?** That needs no installed version: `canopy rails try '<command>'` runs one call through the
rails on `main` (`--at <pr>` for a pull request, `--at installed` for the ones here now), as your session would send it, and
says who refused or changed it. Nothing is executed. Repeat the reported case that way, on the old rails and the new ones. A
case the installed rails would refuse goes in a file (`--file`); `--agent echo` judges it by that agent's rules; `--after 200 'sleep 200'` gives it calls made before.

**Neither a pull request, a deploy nor a workflow run** (a learning run you started, a job on a clock): `canopy wait time <minutes>`, 5
minutes to a day, then end your turn. canopy starts this conversation again then, once.

**Merge in one Bash call, wait in the next.** A wait that has to be refused takes the whole call with it, so
merges in the same command are lost too. Several PRs: merge them all, then wait for them.

```bash
for n in 11 12 13; do gh pr merge $n --repo <owner>/<repo> --auto; done             # one call
for n in 11 12 13; do canopy wait pr $n --repo <owner>/<repo> --merged; done        # the next, timeout: 270000
```

**Several PRs in a repo with no merge queue:** `canopy queue merge 11 12 13 --repo <owner>/<repo>` (same `timeout`, exit 3:
run it again) brings each up to date with its base, waits for its checks, squash-merges it and goes on, then names what it left and why.

Exit 1 ends with each failed job's own error lines. For more of that log, also while the rest of its run is
still going (`gh api` refuses a log's colour codes without the flag; the wait prints the job id):

```bash
gh api repos/<owner>/<repo>/actions/jobs/<job id>/logs --allow-escape-sequences | grep -aE "FAILED|Error|error" | tail -20
```

A PR with no checks at all is never 0: exit 3 for 5 minutes after the push, then 1. Go back to Step 0. If a PR
stays at 3 far past the repo's usual time, look at the run itself instead of waiting on.

With other work to do meanwhile, a laptop or interactive session may run the same command with
`run_in_background: true`. A one-shot cloud-runner turn may not
(`plugins/canopy/hooks/one_shot_turn_guard.py`): the session ends with the turn, so the notification
never arrives.

**Don't write the polling loop by hand.** Checking every few seconds makes nobody's queue faster and uses up the
hourly GitHub allowance every session on the account shares. Advice to make a slow command faster is about your own
work, not about waiting for somebody else's queue: one 240 s wait is the cheap way. The seventh look at one PR or
run within 10 minutes is refused and names the `canopy wait` to use. Claude Code refuses a leading `sleep 30; <check>`,
`plugins/canopy/hooks/sleep_cap_guard.py` stops a foreground wait at 270 s, and `gh pr checks
--watch` misleads: with `--fail-fast` it returns while checks still run, its exit 0 does not mean every
check passed, and a `tail` after it drops the failing rows. **If you cannot point at a state table, you
have not verified CI; you have verified that a command exited.**

**"Resource not accessible by personal access token" (exit 4) is not "no checks".** Your token
cannot read check status (a GitHub App's says "by integration"). Read the runs instead, and merge only when every one succeeded:
`gh run list --commit "$(gh pr view <n> --json headRefOid -q .headRefOid)" --json name,status,conclusion`.

**The same trap catches any gate you run through a pipe, not just `gh`.** A backgrounded
`make test … 2>&1 | tail -25` reports the *pipeline's* status, which is `tail`'s, so a gate that
never ran (say `pytest -n auto` copied from CI into a venv without `pytest-xdist`:
`unrecognized arguments`) comes back as exit 0. **Confirm the gate printed its OWN success output
— a pass count, an `ok`, a named verdict — before believing it.**

## Step 1b — a `gh` command that ERRORS may still have DONE the thing

Most `gh` subcommands that write or read structured data go through **GraphQL**; `gh api repos/…`
goes through **REST**. GitHub degrades them independently, so you can see
`HTTP 503: No server is currently available…` from one while the other is fine.

**A failed `gh pr create` is AMBIGUOUS about whether the PR was created** — the mutation may have
committed before the response died. Retrying blind is how one branch gets two PRs. Confirm through
the *other* transport first, then retry there:

```bash
gh api "repos/<owner>/<repo>/pulls?head=<owner>:<branch>&state=all" --jq '.[] | "#\(.number) \(.state)"'
gh api --method POST repos/<owner>/<repo>/pulls --input -    # {title, head, base, body}
```

**Check the provider before blaming your branch — the FEED, never a hunch.** One call, checkable:

```bash
curl -s https://www.githubstatus.com/api/v2/summary.json | python3 -c "import json,sys; d=json.load(sys.stdin); print(d['status']['description']); [print(' ',c['name'],c['status']) for c in d['components'] if c['status']!='operational']; [print(' incident:',i['name'],i.get('shortlink')) for i in d['incidents']]"
```

A named incident plus a working control is evidence; "several calls failed" is not. **A CI gate can
go red for the outage rather than for your diff — read the job log before you touch the code**, and
never force-merge past a CI system that is genuinely down. Say so and leave the PR open.
