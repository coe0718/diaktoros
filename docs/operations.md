# Operating a loop

[Documentation map](README.md) · Previous: [Getting started](getting-started.md) · [Commands](commands.md) · [Troubleshooting](troubleshooting.md)

Use this guide after [getting started](getting-started.md). A queued turn is not a started turn;
a process exit is not proof that GitHub accepted a write. The operator owns push policy,
incident recovery, and the decision to merge.

## Contents

- [Install](#first-install-setup) and [generated files](#what-init-writes)
- [First run and push policy](#first-run)
- [Upgrading from hermes-review-loop](#upgrading-from-hermes-review-loop)
- [Everyday commands](#everyday-commands), [a loop with no webhook](#a-loop-with-no-webhook-ingress-sweep) and [reviewing your own PRs](#reviewing-your-own-prs)
- [Signing](#what-the-loop-signs) and [review findings](#how-the-reviewer-grades-findings)
- [Automatic CI repair](#automatic-repair-for-failed-required-checks)
- [Credential files](#credential-files-one-per-account) and [permissions](#token-scopes-by-role)
- [Doctor](#preflight-doctor) and [selftest](#verifying-the-isolated-setup-selftest)
- [Storage limits](#sandbox-size-caps-the-two-writable-mounts)
- [Explain a PR](#why-isnt-this-pr-moving) and [trace a delivery](#why-did-that-delivery-start-nothing-trace)
- [Pacing](#pacing-usage-windows-and-daily-caps)
- [Issues](#issue-triage)
- [Gate failures](#when-a-gate-crashes-or-runs-out-of-time)
- [A refused loop config](#when-the-host-refuses-a-loop-config)
- [Run recovery](#when-an-isolated-run-fails)
- [Bursts and watchdog](#how-it-handles-a-burst)
- [Conflicts with the base](#conflicts-with-the-base)
- [Publishing stats](#publishing-stats)
- [Moving to a renamed plugin or repository](#moving-to-a-renamed-plugin-or-repository)
- [The Desktop page](#the-desktop-page)

Replace quoted angle-bracket placeholders, including brackets, with your values.
`--loop` is the saved loop ID, not a repo or profile. `--pr` is the numeric PR number
(or issue number when diagnosing an issue run). Commands run on the host, not inside
a seat. Full argument details are in [commands](commands.md).

## First install: `setup`

```bash
hermes dk setup
```

The interactive wizard checks prerequisites, collects configuration/account mappings,
and prepares the runtime and routes. No flags are required. If it stops, see
[troubleshooting](troubleshooting.md#setup-stopped-before-the-loop-was-live). Setup does not grant fixer push permission.

## What `init` writes

`init` is the non-wizard path; what it installs, which hooks start paused and how a failure
leaves a partial install are in [commands](commands.md#init). The configured skill name is a
reference, not a promise to generate a new skill. The private runtime file is separate: having a
route is not enough to launch an isolated turn. See [configuration](configuration.md) for file
layouts.

`status` prints the effective loop state directory. Default state is under
`$HERMES_HOME/state/diaktoros/`. Keep the gateway and CLI on the same Hermes home.

## First run

Verify and arm the loop, then exercise the first review, as
[getting started](getting-started.md#verify-and-arm) walks through. With pushes off, changes
requested produce a held fixer, not a broken loop.

### Choose whether to permit unattended fixer pushes

**Off by default.** The gate records a changes-requested verdict as a queue hold without
launching a model. Policy also gates fixer answers/review-request writes and issue fixes.

```bash
hermes dk fixer-push --loop "<loop-id>" --enable --acknowledge-pr-race --dry-run
hermes dk fixer-push --loop "<loop-id>" --enable --acknowledge-pr-race
hermes dk status --loop "<loop-id>"
```

`--enable` opts this repository into host policy. `--dry-run` validates without writing;
remove it to apply. `--acknowledge-pr-race` accepts the residual race: closing, drafting
or retargeting a PR between the last metadata check and Git's exact-SHA-lease push can
still publish. The lease protects the ref, not PR metadata. This is **host-operator
acknowledgement, not verified GitHub owner/admin consent**. Read [security](security.md).

Enabling is refused while a fixer is active or uncertain. Do not delete state to bypass
that check. Existing push-off queue holds are rechecked by the next armed watchdog
sweep or `drain --seat fixer`. A ledgered fixer cancelled by the push policy for missing push admission
needs explicit `retry` after opt-in; redelivery never upgrades admission. The broker
checks live policy again before writing.

```bash
hermes dk fixer-push --loop "<loop-id>" --disable
```

`--disable` revokes future unattended writes; it cannot undo accepted writes or eliminate
an in-flight metadata/ref race. A deliberate pause of webhook intake is likewise not
a kill switch for a worker already running.

## Everyday commands

| Task | Command | Interpretation |
| --- | --- | --- |
| Inspect wiring and holds | `hermes dk status --loop "<loop-id>"` | Local state and recent problem rows, not a full audit |
| Check prerequisites | `hermes dk doctor --loop "<loop-id>"` | Install checks, not proof every GitHub write will succeed |
| Explain one PR | `hermes dk explain --loop "<loop-id>" --pr "<pr-number>"` | Live facts and `next:` recommendation; how it got there is `history`'s answer |
| Replay one PR's review cycle | `hermes dk history --loop "<loop-id>" --pr "<pr-number>"` | Every round, turn, verdict, ruling and finding's life, from records only; `--format markdown` for a write-up |
| Drain a queue | `hermes dk drain --loop "<loop-id>" --seat reviewer` | State-changing scheduling request with eligibility rechecks |
| Enable and verify hooks | `hermes dk arm --loop "<loop-id>" --admin-token "<hook-admin-login>"` | Activates loop hooks and verifies signed pings |

For a deliberate hook pause use the workflow in
[commands](commands.md), confirm GitHub hook state, and inspect existing runs separately.

## A loop with no webhook: `ingress sweep`

A loop normally hears about a pull request from a GitHub webhook, which needs your gateway to
be reachable from GitHub. With `--ingress sweep` (on `init`, `setup` or `set`) it needs nothing
of the kind: the watchdog's sweep, which already reads GitHub on every run, delivers the loop's
pull requests to the reviewer gate itself. There are no repo hooks, and `--host` can be the
gateway's own local address (`http://127.0.0.1:<port>`).

What it reviews is what a webhook loop would, and no more:

- a pull request the reviewer is a requested reviewer on, whenever that request is seen;
- a pull request opened after the loop was armed, once, at the first sweep that sees it.
  "Armed" is the moment you armed it: `init`, `arm`, or the `set` that moved it onto the sweep;
  `setup` is the exception, below.
  The loop's state keeps that moment, so a pull request opened before the watchdog's first run,
  or before its first run that could list the repository, is still new. GitHub records an
  opening to the second, so "after" means in the second of the arming or later: a pull request
  opened in that very second is reviewed whichever side of the arming it fell. Later pushes to
  it wait for a request, as they do with webhooks: a push is not a review trigger.

The first sweep of an armed loop delivers, like every later one.

So a loop armed on a repository with open pull requests reviews none of them until someone
asks. GitHub does not let a pull request's author be requested as its reviewer; for a pull
request that was already open, `hermes dk review --loop <id> --pr N` asks for the review.
After a delivery everything is the gate's, unchanged: which authors it reviews, the cap, holds,
and the ledger that keeps a head from being reviewed twice.

**How `setup` arms a sweep loop.** `setup` arms only after `doctor` and `selftest` pass, so the
`init` it runs installs the loop held (`init --held`: paused, nothing delivered) and its last
step starts it, when you say so or with `--arm`. A `setup` that stopped at a failed check leaves
the loop paused; `hermes dk arm --loop <id>` starts it once the check is fixed. If the loop's
pause flag cannot be read or is malformed, that last step says so instead of calling the loop
held, and unless you start it there, `setup` exits 1: nothing is delivered, but the state is
damaged. `arm` rewrites the flag and starts the loop; `arm --pause` rewrites it held. The pause
is part of that install: it is written before the install finishes, while nothing runs the loop
yet, and an `init --held` that cannot write it takes the whole install back and exits 2, so
`setup` stops there with nothing installed. `--held-as <id>`, on `init` and `setup`, holds the
loop under an id, and `arm --held-as <id>` starts it only if it is still that install:
uninstalled and installed again by someone else, or started already, it is refused with nothing
changed. That is how `hermes dk start` starts the loop it installed and no other. Ctrl-C after
the install has finished leaves the loop installed and held. A held install carries no arming
time, whatever an earlier install of the same id left in its state directory: `arm` sets it. The
id lasts only while the loop is untouched: any `arm` or `arm --pause` ends it, so a start by id
never undoes an operator's pause. When that start is refused, `hermes dk start` says what the
loop under that id is now (paused, live, or unreadable) and does not call it its own.

A plain `init` on the sweep is armed at install whatever an earlier install of the same id left
behind: `uninstall` removes the pause flag, and `init` writes its own over one that is still
there. Only `init` does: `set` moving a loop onto the sweep keeps that loop's pause.

These things differ from a webhook loop:

- **It is as fast as the watchdog job.** A pull request is reviewed at the job's next run, with
  no further wait, so the job's interval is the longest it waits. `setup` offers such a loop
  `2m` where it offers a webhook loop `15m` (it reads the loop, so a rerun need not repeat
  `--ingress sweep`); `init --schedule 2m` does the same. One job sweeps
  every loop: where it already exists and `doctor`'s checks of the job and its shim pass,
  `init`, `set` and `doctor` say its interval, and for one slower than five minutes the two
  `hermes cron` commands that replace it. A job that is paused, disabled, completed or set up
  wrong promises nothing, and neither does one this loop's record shows has stopped firing
  (its last sweep is older than twice the interval): they say it will not sweep this loop and
  why, and `init` keeps its warning. The interval is what the job is set to do; it holds
  while the scheduler runs it. A job these checks cannot vouch for either way (a cron
  expression with nothing on this host to validate it) is reported as unverified by the same
  readers, and `init` warns for it too: none of them is silent about the job. The loop hears nothing at all without a running job, and `doctor` fails without one.
- **A run with nothing to do is cheap.** Running the job that often would read every open pull
  request every couple of minutes to learn nothing. So a run for this loop stops after listing
  the open pull requests when nothing a sweep acts on has changed since the last full one: the
  same pull requests at the same heads with the same `updated_at`, draft state and requested
  reviewers (a push, a request, a review, a comment and a label each move `updated_at`), the
  same pause flag and arming time, no delivery still owed, nothing queued for a seat, and no
  alert this run. Anything else, or anything it cannot tell, is a full sweep. A full sweep
  also runs once the last one is 12 minutes old, however often the job fires, so stall alerts,
  conflicts caused by the base branch moving, and every other time-based check keep the
  cadence a 15-minute job gives them. A quiet run still records that it ran, heals routes and
  re-drives failed gates. Every loop gets quiet runs, webhook loops too, since one job sweeps
  them all: a job shortened for a sweep loop does not make the others read every pull request
  each time. Two things a pull-request listing cannot show count as change. With triage on,
  the newest activity among the repository's issues is read each run (one request) and any
  difference is a full sweep. And on a webhook loop a pending request for its reviewer keeps
  every run full, because the sweep delivers a request whose webhook was lost after a wait.
  GitHub stamps changes to the second, so a pull request or newest issue updated within the
  last minute gives no fingerprint yet: runs are full until it is older than that, and a
  timestamp that does not parse is never a fingerprint.
  And no run is quiet while the last sweep left something unresolved in its own record: a
  standing stall alert, a GitHub read alert, a stacked pull request waiting on its parent, a
  stale approval, or a gate's failed read whose covering reviewer turn has not settled it yet.
  Nor is one quiet while a change request the last full sweep handed the fixer's gate is
  undecided (below), a gate waiting for a fix that is already out included: the next run
  delivers it again.
  Any other alert already sent (a gate failure, a token's expiry or refusal, an unreadable hook
  list) leaves only its cooldown mark, which does not keep later runs full: those checks run on
  quiet runs too, and the run that alerts again is a full one.
  What a webhook loop gives up, only where its job runs faster than 12 minutes: its
  clock-driven checks come at the full sweep's cadence instead of the job's.
- **Pausing is a flag, not a hook.** `hermes dk arm --pause --loop <id>` sets it in the loop's
  state; `hermes dk arm --loop <id>` clears it. `explain` and `show` say which it is. While it
  is set nothing wakes a seat: the sweep delivers nothing, and the gate drops a delivery the
  sweep made just before the pause, one from a repo hook the loop still has, and a re-drive of
  either. Your own `hermes dk review` still runs. A delivery dropped that way is made again
  once the loop is armed. Arming starts "opened after" afresh: a pull request opened while the
  loop was paused is reviewed when someone asks, as with a webhook loop's paused hooks. `arm`
  writes the cleared flag and the new arming time as one file, so the loop is never armed with
  the time of before its pause; if that write fails it says so and the loop stays paused. A
  pause that lands while a sweep is running stops that sweep's remaining deliveries.
- **A change request reaches the fixer's gate from the sweep too**. When the loop has
  a fixer, the sweep hands its gate the change request at a pull request's head, as the event
  GitHub would have sent, at the first sweep that sees the verdict. The gate decides
  everything it decides for a webhook: a fix turn, a ruling in its place (an operator's
  pending escalation, a finding that names the pull request's own work or
  [stays open fix after fix](concepts.md#when-a-finding-stays-open-fix-after-fix), a verdict that leaves
  open only what the reviewer [could not check](concepts.md#what-the-reviewer-could-not-check)), the cap, the hold
  while fixer pushes are off. The gateway taking the event is not the gate deciding it, so
  the delivery stays owed until the gate records that it decided, and every sweep delivers it
  again until then: after a gate that crashed, ran out of time, could not read GitHub, or
  dropped the event because the loop was paused when it ran, or could not tell (host review
  receipts it could not read). A change request still undecided fifteen minutes after its
  first delivery is raised as that pull request's stall, since a gateway that refuses or loses
  the event runs no gate and so records no gate failure. The review after the fix arrives as
  any requested review does, above.
- **On a sweep loop only the gate queues a fix turn.** Elsewhere the sweep queues two itself,
  as a backstop behind GitHub's event: the turn a change request still lacks fifteen minutes
  on, and the one retry of a turn that ran out of steps. Both skip the gate's decisions, so a
  sweep loop has neither. A change request the gate decided that has no fix turn fifteen
  minutes on goes back to the gate, which decides again with whatever has changed since (an
  escalation asked for in between is taken, not bypassed). While a fix turn is out at the
  head, the gate looks no further and says so; the sweep keeps handing it the change request
  until that turn has ended and the gate has decided, and reports no stall of the gate
  meanwhile (the fixer's own stall, a turn that never pushes, is still raised). That wait
  lasts only as long as the turn's own in-flight mark: once it is gone the change request is
  owed a decision again, and fifteen minutes without one is raised as above, whether or not
  a gate ever runs to say the wait is over. A turn that ran out of steps
  and pushed nothing gets its one retry there too, through the gate: the sweep hands the
  change request back once, and the gate queues the retry under its own key after making
  every decision it makes for a first delivery, if the fixer's daily cap has room.
- **The sweep's own fix turns wait for a pause.** On a loop on an App's webhook, whose pause
  is a flag as the sweep's is, neither of those two turns is queued while the loop is paused:
  the flag is read and the turn queued in one step that `arm --pause` waits for.
- The sweep also runs its checks for a red required check (`fix_ci`), a maintainer's comment
  that re-arms a fix, and issue triage on every loop. Those were built as a backstop behind
  webhooks; how promptly each acts with no webhook at all has not been measured.

Moving a loop onto the sweep with `set --ingress sweep` leaves any repo hooks it had. A head a
hook and the sweep both deliver is reviewed once, and a paused loop acts on neither; delete
them to rely on the sweep alone. `doctor` checks the seats' routes for this loop as for any
other, since the sweep posts to them, and `selftest` has no hook secret to check and says so.

## Reviewing your own PRs

List your login (or any account whose PRs you fix yourself) as review-only:

```bash
hermes dk set --loop "<loop-id>" --review-only "<your-login>"
```

The reviewer then reviews those PRs like a fixer's, but a changes-requested verdict comes back
to you and the fixer never gets a turn on them. Their verdict cap, daily cap, re-request grants,
adjudication and base merges are in [configuration](configuration.md#write-policy-and-attribution)
(`review_only`, `review_only_cap`, `review_only_rerequest_grants`, `review_only_daily`,
`review_only_update`). At the cap the reviewer says so once per head, and `explain` shows
`review cap reached`. With `review_only_rerequest_grants` on, a maintainer's re-request counts from
the web or the mobile app; turn it on only when you trust every agent that holds a maintainer's
token. Set the caps with `set --review-only-cap N --review-only-daily N` (0 clears), `init`,
`setup` or the settings form. Push your fix and re-request the reviewer on the PR to get the next
review: the reviewer gate accepts that request from the PR's own review-only author. `explain`
shows `next: author-push` while a verdict waits for you (once a person has escalated the head it
shows the adjudication next-step instead, then the ruling, as its blockers do).

## A loop that only reviews

A loop does not need a fixer. `init --no-fixer` installs one with the reviewer seat alone:

```bash
hermes dk init --repo "<owner>/<repo>" --no-fixer --review-only "<your-login>" \
  --reviewer "<reviewer-login>" --reviewer-profile "<profile>" --read-token "<reader-login>" \
  --token "<reader-login>=/path/to/reader.pat" --token "<reviewer-login>=/path/to/reviewer.pat"
```

`setup --no-fixer` is the same install with `setup`'s later steps (the watchdog job, `doctor`,
`selftest`, then arming when asked; a loop on the sweep is held until then): it asks nothing about a fixer, asks whose pull requests
the loop reviews, and refuses a fixer flag beside it before it writes anything.

It reviews the pull requests of its review-only authors, as described above, and that is all it
does. A changes-requested verdict goes back to the author, nothing is ever pushed, and there is
no fixer login, profile, credential, route or repo hook. It needs two GitHub identities, not
three: the reader and the reviewer, still each its own account (the reviewer may be a GitHub
App). `--ingress sweep` suits it: nothing GitHub has to reach, and no hooks at all.

- **It must have somebody's pull requests to review.** At least one `--review-only` login;
  `set --no-review-only` is refused on it.
- **What only a fixer could do is refused by name, with nothing written:** unattended fixer
  pushes (`fixer-push --enable`), `--fix-ci`, `--update-behind`, `--review-only-update`,
  `--fixer-check`, `--fixer-scope-lock`, a fixer's own limit (`set --fixer-max-steps` and the like), and `identity --seat fixer`.
  Issue fixes need unattended pushes, so they stay off. An adjudicator is allowed: a ruling is
  between the reviewer and the author.
- **The plugin settings are one form for every loop.** `apply` leaves the form's fixer fields
  out for this loop and names the ones it left out; the rest of the form is applied. `init
  --no-fixer` likewise takes none of them from the form and names the ones it left out, and
  refuses a fixer flag passed beside it, whether or not its value is also the form's.
- **`status`, `list`, `show`, `doctor` and `explain` say it has no fixer seat** and run no
  fixer check.
- **`setup --add-fixer` gives it a fixer seat in place**, when the loop is on the
  sweep:

  ```bash
  hermes dk setup --add-fixer --repo "<owner>/<repo>" \
    --fixer "<fixer-login>" --fixer-profile "<fixer-profile>" --fixer-token "<token-file>"
  ```

  It checks the three as `init` checks a new loop's (a token file that is private, a profile
  and a login that are nobody else's in the loop, a route and a gate shim that are free), shows
  the change, writes the config, the fixer's route and its record as one change that is taken
  back together if any part fails, and then runs `doctor` and `selftest`. Run again, it keeps
  the seat and runs only the checks. The fixer serves the pull requests its own account opens;
  the logins the loop reviews for today stay review-only. **Fixer pushes stay off**, so nothing
  is fixed until `hermes dk fixer-push --loop <id> --enable --acknowledge-pr-race`: that is
  its own decision, and until it is made the loop goes on only reviewing, which is why this
  command does not pause it. A loop that is paused does neither, pushes on or off, and the
  command says so with `hermes dk arm --loop <id>`. A loop on repo hooks or an App's webhook is refused: a fixer
  there needs its route wired to GitHub, which this does not do; move it onto the sweep first
  (`set --ingress sweep`) or install a loop with a fixer.

## Upgrading from hermes-review-loop

Diaktoros was called hermes-review-loop before v0.2.0. Hermes keys a plugin by its manifest name:
- the install folder;
- the `plugins.enabled` entry;
- the settings form (`plugins.entries.<name>.settings`);
- the skill's namespace.

Installing Diaktoros therefore creates a **new** plugin folder, `~/.hermes/plugins/diaktoros`, beside
`hermes-review-loop`, and that plugin isn't enabled yet. `hermes plugins update hermes-review-loop`
isn't the way, and what it does depends on how the old plugin was installed:
- A catalog install takes the catalog update path, not the pinned-install refusal. Hermes looks up
  the catalog name recorded at install and re-pins to the commit the catalog reviewed for it. If the
  catalog no longer lists that name, the update is refused ("no longer in the catalog"); Hermes's
  catalog lists this plugin as `diaktoros`, with no `hermes-review-loop` entry. Where Hermes does
  find the entry and its manifest name changed, it moves the install and its enabled entry to the
  new name.
- A git install pinned to a revision is refused as pinned.

None of these paths runs the migration below (settings, host files, gate shims), so follow the steps.

Between turns:

1. `hermes plugins disable hermes-review-loop`. Its gates keep running by path until step 4
   repoints them.
2. Install Diaktoros from the catalog: `hermes plugins install diaktoros`.
3. `hermes plugins enable diaktoros`.
4. `hermes dk migrate --dry-run`, then `hermes dk migrate`. It takes a backup and copies your
   settings form. Before anything moves, it points every route's gate shim and the watchdog at
   the new plugin, so nothing runs the old code mid-move. It then:
   - moves the watchdog job;
   - gives the host files and the ledger's side files their new names;
   - follows a renamed repository.

   Add `--rename-loop OLD=NEW --admin-token LOGIN` to give a loop the new name too (see
   [renaming a loop](#renaming-a-loop)). See also
   [moving to a renamed plugin or repository](#moving-to-a-renamed-plugin-or-repository).
5. `hermes dk doctor`. When it's green, `hermes plugins remove hermes-review-loop`.

`hermes review-loop` was removed in v0.6.0. From step 3, use `hermes dk`.

## What the loop signs

By default the host adds an automation footer to reviews, fixer answers, ruling comments,
triage comments, issue-fix PR descriptions and issue comments. Fixer commits carry an
`Automated-By: Diaktoros (…)` trailer. Labels cannot carry a signature. Attribution
is added by the host, not parsed from the model's summary.

```bash
hermes dk set --loop "<loop-id>" --attribution off
```

`--attribution off` changes future writes; `on` restores it. `status` and `doctor` report
the effective setting. Keep plugin settings consistent before the next `apply`.
When a later seat reads reviewer history or fixer answers, the host strips only a trailing
footer matching the current Diaktoros signature or its pre-rename signature. The footer is
display attribution, not proof of authorship; receipts and the run ledger establish writes.

## How the reviewer grades findings

The reviewer prompt grades findings P0–P3 and separates **blocks** from **issue**.
P0/P1, regressions, silent data loss, wrong-seat dispatch, false safety greens, and a
build/test broken by the change block and require REQUEST_CHANGES. Other real findings
(usually P2/P3) need not consume another round: the reviewer files them as issues itself and
lists them under **Issues filed**, and lists only the ones the broker refused under **Issues to
file**, with suggested titles ([issues](issues.md#issues-the-reviewer-files)).
Every finding needs `file:line` and observed verification evidence. Only APPROVE or
REQUEST_CHANGES is a valid review verdict; a comment-only review cannot advance the loop.
Missing offline dependencies or insufficient sandbox build space are environment notes,
not automatically PR defects; the seat must state what it did and did not verify. With
nothing verified it still cannot approve. A partial change view cannot authorize approval.

**A conflict during the turn.** A review starts only on a PR that merges cleanly, but the
base can move while the reviewer works. On its last read before posting, the broker refuses an
APPROVE if GitHub reports the PR conflicting. Nothing is posted and the turn ends as done, not retried: the conflict is resolved on a new head,
which gets a fresh review. A REQUEST_CHANGES still goes through, and a merge state GitHub
has not computed yet is not treated as a conflict.

**CI.** The reviewer and fixer prompts carry the head's CI as the reader saw it just before
the turn: failed checks, checks still running, and how many passed. A failed check is a blocking
finding. At the write, the broker re-reads CI and refuses an APPROVE while any check run or
commit status at the head has failed (a re-run that passed replaces its failure), was cancelled,
or while CI cannot be read. A **cancelled** check (GitHub cancelled the run, for example when no
hosted runner could be acquired) is not the change's fault: the reviewer is told not to list it
as a finding, and the review itself waits for the re-run, whether or not `review_after_ci` is
on, sending one notice that the checks need re-running. The loop does not re-run a cancelled
check: on a PR, its own re-runs are for a check that failed before any test ran
([infrastructure failures](#infrastructure-failures-on-a-pr)). On main, with
[`main_flake_rerun`](configuration.md#write-policy-and-attribution) on, it re-runs a red head's
failed jobs once when every failure looks like a flake or a timeout, failed tests included.

With `required_checks` set, the gating rules apply to those checks only. Optional checks
(a bot, a coverage upload) are shown to the reviewer but never block, hold or wake anyone.
A required check that has not reported at this head is **missing**, not passing: it blocks
approval and holds the review (up to an hour) whatever `review_after_ci` is, unless another
required check has already failed, in which case the review runs and names the failure.
Verify the configured check name and workflow: a missing check is not itself a defect in the
PR. The refusal spends nothing, so a REQUEST_CHANGES verdict in the same turn can still be
submitted. Checks still running do not block an approval. With `review_after_ci` on, a review
waits up to an hour for checks to finish before starting.

A **failed** required check holds the review, with nothing spent and no time limit, whether or
not `review_after_ci` is on, on a **review-only** PR and on a fixer's PR once its CI fixes are
done. Only a fixer's PR with `fix_ci` off is still reviewed red, because that verdict is how the
fixer hears of it. A verdict that only said "CI failed" would spend a round of the cap and close
that head to re-review. The review starts once the check passes at the same head (re-run it on
GitHub) or a new head is pushed. The `ci_failed` notice says so, and so do `explain` (its next
step names the failed checks: re-run them or push) and `ready`. On a fixer's merge-only head
whose failed checks are all red on the base commit it merged, the step `explain` and `ready`
give names that base commit instead. A green base does not turn the head green: the base's fix
reaches the PR once it is merged in (a new head), or once the head's own checks are re-run and
pass.

`explain` re-reads the head's CI while that hold stands: it names the required checks failing
now (at most 20 names, each cut at 100 characters, then "and N more"; `ready` and the
`ci_failed` notice share that bound, so see the rest, with full names, on the PR's Checks tab
on GitHub). Within the CI wait, a PR that now conflicts with its base is held for that first,
as the worker holds it: its step is to merge the base into the branch. Past the wait the
conflict no longer holds the turn, so if the merge does not land in time the review starts once
no required check fails. If none fails but one was cancelled or never reported, or one is still
running with `review_after_ci` on, it says the review is still held for that and gives that
hold's own step (re-run the cancelled check, check the missing name, or wait for the running
one), as the worker holds it within its one-hour CI wait. Only once nothing holds it does it say
the held turn's next CI poll starts the review, with nothing for you to do; past that wait, it
names any cancelled or missing check that no longer holds the review but still stands, as
`ready` reports it. When CI cannot be read it shows the hold as last recorded, which lists at
most five checks.

### What every review body needs

The broker checks the body before spending the review write:

- **`Not verified:` line.** Every review ends with one listing what the reviewer did not check,
  or `Not verified: nothing`. A review without it is refused.
- **`Interactions:` line on a broker, gate or check change.** When the PR's diff, as
  GitHub lists it, touches `diaktoros/broker/**`, `diaktoros/gate/**`, `diaktoros/safe_push.py`,
  `diaktoros/findings.py`, `diaktoros/issue_facts.py`, `diaktoros/ci.py`,
  `diaktoros/merge_check.py`, `scripts/gate_*.py` or `scripts/watchdog.py` (a renamed file
  counts by either name), the review needs an `Interactions:` line listing each neighbouring check
  on the same path, which runs first, and whether either asks for what the other refuses. The
  list may follow the label on the same line or sit below a bare `Interactions:` heading (a
  label followed only by another section does not count: a heading, a plain or bold
  `Requirements`, `Issues filed` or `Verification` label, a verdict word, a finding line such as
  `F3 [correctness]: …`, or the `Not verified:` line). A
  review of either verdict without it is refused. The list is fixed in code
  (`broker.INTERACTION_PATHS`), not a setting: it names this plugin's own layout,
  but matching paths in another repository can also trigger the check. A file list that cannot be
  read needs the line too. A PR past GitHub's 3,000-file listing limit is judged on the files GitHub lists, so a path beyond
  them is not seen (list these paths in `human_paths` as well: that holds such a PR for a
  person). A PR touching none of those paths needs no line,
  and neither does a review from a seat the host could not show the whole change (a partial
  view, which cannot approve anyway).
- **A test for every fix.** A fix must come with a test that fails without it and passes with it.
  A fix "verified by reading" with no such test is unfinished, and the next review blocks on it;
  if the defect truly cannot be tested in the repository, the fixer's answers must say why.
- **Tests CI already ran.** A test the reviewer cannot run locally is looked up in the head's
  per-test results. `ok` there counts as executed, and the reviewer cites the check; `skipped` or
  absent goes under `Not verified:` and is not a block unless the requirement is that it runs. Past
  300 passed or 60 skipped tests, the prompt names only those of the modules the PR changes and
  counts the rest (#3661), the skipped ones by module; the refusal below still reads every result. A
  block that rests only on "could not run" is refused when CI ran that test `ok` at the head.

### Automatic repair for failed required checks

The watchdog can ask the fixer to repair a red required check without waiting for a
`CHANGES_REQUESTED` review. It is off by default: set `fix_ci: true` in the loop configuration
**and** enable unattended fixer pushes with
[`fixer-push`](#choose-whether-to-permit-unattended-fixer-pushes).

A sweep considers open, non-draft PRs on the configured base by an allowlisted fixer who
is not in `review_only`. It reads required-check results and queues at most one CI-fix
turn per PR head. The host rechecks CI before launch and gives the fixer the PR's change, as in a
fix round, and up to three failing job logs, including the failing step and bounded log tails, as untrusted data.
GitHub serves each log through a redirect to its log storage; the host follows it over HTTPS
only, and never sends the reader's token to the storage host.
The fixer then asks for the next review. If the reviewer is still requested from before (no
verdict yet), GitHub sends no event for that, so the host delivers the request to the
reviewer gate itself. The watchdog backs this up: a head with a pending review request, no
verdict and no review started gets that delivery once, after one sweep interval.
The fixer may propose a scoped patch through the normal broker; the fixer does not rerun
GitHub Actions (only the host does, once, for an infrastructure failure: below), modify
`.github/` workflow files or merge the PR. A green result on a later
head ends the repair path.

Some failures are not the fixer's to push a fix for: a flaky job, an outage or a workflow
problem (`not-this-pr`), or a file over a size limit the repository enforces, or a function
over one that it can't split without changing what it does, which is a maintainer's split
(`size-limit`). The CI-fix turn then **declines**:
`request_review --answers-file F --decline KIND`, accepted only on a CI-fix turn that pushed
nothing. The host records it in the ledger's `declines` table, posts the reason once on the PR as
the fixer's answers, and sends one urgent `ci_declined` notice naming your move (split the file or
function, or raise its baseline; re-run the job). The run ends succeeded, so nothing retries it, and `explain`
names the decline at that head. A redelivery or `retry` does not re-run it: a new head gets a CI
fix again. A turn that ends without any broker call is still unpublished and retried once.

A conflict-resolution turn that cannot resolve a file honestly declines the same way with
`--decline needs-a-person`, accepted only on a conflict turn that pushed nothing; the
notice's move is to merge the base by hand, and the watchdog queues no new conflict turn for that
head for a day. A decline only counts once its comment was posted or its POST's outcome is
unknown: when the comment is definitely not posted (authorization denied, or its answers record
could not be written), no notice is sent, and neither `explain` nor `retry` counts the decline,
even if its row could not be withdrawn, and the run fails. When the POST's outcome is
unknown, `explain` names the decline and says so: the reason may not be on the PR.

By default the watchdog sweep notices a red check and a maintainer's reply to the issue fixer, so
a CI-fix turn or a `main_red` notice can wait up to a sweep interval. With `ci_webhook` or
`comment_webhook` on, GitHub's event acts when it arrives instead, and the sweep stays the backstop
for a delivery that never arrives.

The sweep does not watch the base's protection: a change to it is otherwise seen only by `doctor`.
With `protection_webhook` on, a rule change is read when GitHub reports it, but a missing event,
or an organization ruleset that sends none, goes unseen until `doctor` runs, so `doctor` stays the
check of record. What each one does: [configuration](configuration.md#write-policy-and-attribution).

CI fixes have their own budget, `ci_fix_cap`, outside the reviewer's verdict cap; a red head goes
to the fixer first, and once the budget is spent the review waits for you, as the `fix_ci` and
`ci_fix_cap` rows in [configuration](configuration.md#write-policy-and-attribution) say. The review
also waits for you when the head's CI-fix turn ended without a new head. While the fixer has a red
head, the watchdog does not call the reviewer's silence a stall. The first review after any CI-fix
commits is shown them, with what each changed in the test files, and blocks one that weakened,
skipped or removed a test. A ruling is shown the same. `explain` shows `CI fixes N/CAP`. Normal fixer capacity, pacing, checks and push
safety still apply. See [observer](observer.md#events-and-meaning) for the `ci_failed` notice.

#### Infrastructure failures on a PR

A job that never got a runner, or that died in `Install bubblewrap` because an apt mirror was
down, says nothing about the PR, and no commit fixes it. Before a red head goes to the
fixer, the host reads each failed required check's job from GitHub's jobs API and classifies it
by its **steps**, never its log text: it is infrastructure when it failed with no steps and no
runner (or a `startup_failure`), or when the step it stopped in is a setup step and every step
before it is one too. Setup steps are GitHub's `Set up job` and `Initialize containers`, the
checkout, `setup-*` and cache actions at a ref (`Run actions/checkout@v7`), and the steps whose
**exact** names the loop lists in `ci_setup_steps` (default none; `set --ci-setup-step NAME`,
repeatable, replaces the list). A name is never guessed from: a step called `Install tests` that
is not listed is a test step, as is any unlisted step, so a test step that ran first makes a
later setup failure the PR's. List your workflow's install steps (`Install bubblewrap`, …) for
their failures to count. This repository's own loop lists `Install bubblewrap`, `Install
bubblewrap and allow unprivileged user namespaces` and `Install locked Desktop cache test
dependency (no lifecycle scripts)`; `tests/test_ci_infra_setting.py` fails if ci.yml renames one
or adds an apt install step that is not listed. Only a job proven to have run at that head
in this repository counts; a status, a fork's run, or anything unreadable goes to the fixer as
an ordinary red head. A head is infrastructure-red only when **every** failed required check is: one failed
test step is the fixer's.

Such a head gets no CI-fix turn (none is spent; one queued before the head read as
infrastructure ends at its launch, spending nothing, and a test failure at that head later is
admitted afresh). Its review is held as any red head's is, whether or not the fixer takes the
PR's red: with `fix_ci` off too, and past the CI wait. With `pr_infra_rerun` on (the default),
the watchdog's sweep reruns each workflow run's infrastructure jobs once, as the first listed
`maintainers` login the loop holds a token for, never a seat (as `main_flake_rerun` does on main).
A run whose one such job is its only failure, besides jobs that failed or timed out in a test step,
reruns that job alone, so an optional job of the same run that failed in a test step is not rerun
with it. Any other run reruns its failed jobs, optional ones included: one with several such jobs
(GitHub takes one job's rerun or all of a run's failed jobs), or with a job cancelled, still
running or without steps, or whose job list can't be read, so no job that failed in setup is left
out. A head whose base is red on the same checks is the base's, not infrastructure, whoever takes
the PR's red: it is not rerun, and its notice names the base, as the launch, `explain` and the
held line do.
The rerun is kept per head, workflow run and the attempt that failed: a second workflow that fails
in setup later gets its own rerun, and a sweep still reading an older head never erases a newer
head's record. When GitHub does not say which attempt of a re-run workflow run a job ran in, the
host does not guess: nothing is posted and the head waits for you. It is reserved in the loop's state before it is posted, so two
sweeps never post it twice, and one whose outcome went unrecorded (the call failed, the process
died) is never posted again: after 10 minutes it is *uncertain* and waits for you.

A rerun that passes lifts the hold; one that fails in a test step goes to the fixer like any red;
one that fails in setup again waits for you, as does one whose run shows no new attempt within
30 minutes (*stalled*), and a head whose rerun is off, has no maintainer token, or was refused.
Each failed job is one `ci_failed` notice, keyed by the job, naming the step it stopped in and
who acts next, and a stalled or uncertain rerun is one more; the worker's held line and `explain`
say the same. A new head starts over.

## Credential files: one per account

Each GitHub login maps to its own nonempty private credential file readable by the gateway user:
a PAT, or a GitHub App's private key (see [GitHub Apps](github-apps.md)). A loop made only of
Apps needs no PAT files.
Reviewer/fixer writes use their own identities; read/control identity is separate. A
profile name does not establish GitHub identity: the broker checks the token principal.
Storing the files, mapping them with `set --token` and rotating them: [accounts](accounts.md).

## Token scopes by role

Each role's permissions are in [accounts](accounts.md#choose-pat-type-and-permissions). The
read/control token also reads issues: a PR hold is read from issue events and comments
([Holding one PR](#holding-one-pr)).

## Preflight: `doctor`

```bash
hermes dk doctor --loop "<loop-id>"
hermes dk doctor --loop "<loop-id>" --repair
```

Inspect the first report before mutating anything. [`--repair`](commands.md#doctor) restores
local routes and shims, not general credential, GitHub, or run recovery. Follow the specific remedy for observer destination mismatches. A push-policy
warning is expected if you intentionally keep pushes off.

## Verifying the isolated setup: `selftest`

```bash
hermes dk selftest --loop "<loop-id>" --no-model
hermes dk selftest --loop "<loop-id>" --pr "<pr-number>"
hermes dk selftest --loop "<loop-id>" --pr "<pr-number>" --live-turn
```

What each stage checks and costs: [commands](commands.md#selftest). Selftest success is not
assurance that every build fits the sandbox or later write remains eligible. See
[configuration](configuration.md) for runtime keys and [troubleshooting](troubleshooting.md)
when doctor and selftest disagree.

## Sandbox size caps: the two writable mounts

Checkout and scratch are independently bounded, and dependency prefetch has a host
cache limit, for the Rust crates, the npm packages and the Python packages each. The variables, their defaults and where to set them (the gateway's launch
environment, then a restart) are in [configuration](configuration.md#environment-overrides).
Raising a cap increases disk exposure, not network permission; verify a fresh turn and the
actual filesystem failure before increasing it.

## The loop stops with RealHomeError or RealNetworkError

These are **test-harness tripwires**, not production sandbox breach reports.
They arm only when `DIAKTOROS_TEST_HOME_GUARD=1` **and**
`DIAKTOROS_TEST_GUARD_SENTINEL` names an existing harness sentinel file
(`diaktoros/config/host_guards.py:test_guard_active`). The variable alone does not arm them.

In a real gateway, inspect its launch environment/service configuration for leaked test
settings, unset `DIAKTOROS_TEST_HOME_GUARD` there, and restart the gateway through your
normal service procedure. Clearing only the CLI shell does not fix the gateway's environment.
In a real test run, keep the guards enabled and fix the escaped fixture/home/network access;
never disable test guards to obtain a passing test or permit publication.

## Why isn't this PR moving?

```bash
hermes dk explain --loop "<loop-id>" --pr "<pr-number>"
```

Read head/base, effective review, queues/claims, cap marker, problem runs and `next:`
together. Expected holds include draft/wrong author/base, no eligible review request,
a same-head verdict, push policy, pacing, spent cap, stacked-base generation changes,
and post-write quarantine. Unreadable GitHub state is unknown, not permission to run.

Exit 0 means the explanation was produced, not that a turn should run. Exit 2 means
an unknown loop, a loop file the loader refuses, no `--loop` when several loop files
exist, or no loop files at all. Parser errors also exit 2: `the following arguments
are required: --pr`, `invalid int value` for a nonnumeric PR, `expected one argument`
for a flag without its value, or `unrecognized arguments` for unsupported options.
A refused invocation is not an instruction to change or replay the PR.

## Why did that delivery start nothing? `trace`

```bash
hermes dk trace --loop "<loop-id>" --delivery "<delivery-id>" --admin-token "<hook-admin-login>"
hermes dk trace --loop "<loop-id>" --payload "<payload-json-file>" --event pull_request_review --route "<fixer-route>"
```

Trace runs the actual gate on a copied home without production writes or model launch; its
flags are in [commands](commands.md#trace). It uses **current** facts, not a historical
reconstruction. Each event replays through the gate it reaches live: a `check_suite` the
fixer's, an `issues` or `issue_comment` the triage gate.

## Pacing: usage windows and daily caps

`waiting` may mean provider usage-window/429 hold or daily cap, not failed work. Read
`retry_at` and the reason. Pacing does not consume the pre-write failure-retry budget.
A provider that is unavailable without saying 429 (the DirectSDK subscription path answers a
closed window with empty streams: "didn't answer after N attempts" / "empty stream with no
finish_reason") holds the **account**, for every seat on it: 15 minutes, doubling on each repeat
up to 2 hours, and a turn that succeeds on the account clears it. Runs read `held: <seat>
provider unavailable (…) — resumes HH:MM` in `status`, `explain` and the observer's `held`
notice, and spend no retry. The signature is matched in the failed turn's own output, so it holds
only after a turn that ran and failed that way (a turn that wrote is never parked), and the
window's length is a guess, not the provider's reset time. A bare 429 with no reset time is still
an ordinary failure on its own.
A run of provider errors holds the account the same way, after `provider_breaker_failures` turns
in a row on one account; what counts and what resets the count are in that setting's row in
[configuration](configuration.md#write-policy-and-attribution). A tripped account reads `held:
<seat> provider unavailable (3 turns in a row: HTTP 400: …)`. The run that trips it spends no
retry, though the ones before it did. Once tripped, the first provider failure after the hold
lapses holds it again at once, for a doubled window. The proxy keeps the turn's **last** provider
error, so a turn that recovered from one error and then failed for another reason still counts.
To reopen an account by hand, for example after switching the seat's model, run
`hermes dk retry --loop <id> --seat <seat> --clear-hold` (see [retry](commands.md#retry)).
A held run's next step in `status` and `explain` gives its recorded recheck by the clock as well
as in seconds, and names that command for a closed account, or the cap setting to raise for a
daily cap. When the run's seat has since been turned off, there is no account to reopen, so it names
`cancel --run` or setting the seat up again. The observer's `held` notice names the same remedy.
Daily caps reset at local midnight; zero removes the cap. An armed scheduling path must
still resume work. Status shows reviewer/fixer daily counts and every closed usage window held for the reviewer, fixer, adjudicator or triage profile (a triage seat's window is listed too, though triage has no daily counts there); `triage --loop` shows triage settings.
Issue fixes have their own limits ([issues](issues.md#caps-and-costs)). Raising
concurrency increases aggregate model/storage use, not individual turn speed.

## Issue triage

Opt-in triage handles only newly opened issues by allowlisted authors. Its sandbox has
**no code checkout** and chooses labels from a list; it is not repository-wide duplicate
search or an ongoing issue discussion agent. See [issues](issues.md).

### Issue fixes: a maintainer hands an issue to the fixer

A configured maintainer applies a separate fix label. With triage and push policy on,
an eligible issue gets one fixer turn from the base commit, which may open one PR or
post one cannot-fix comment. It never merges. A partial branch/PR sequence requires
inspection, not replay. [Issues](issues.md) covers setup and truthful limitations.

## Holding one PR

A maintainer (`maintainers`, the operator's own login, which is the reader's, or an agent in
`operator_agents`, which counts as a maintainer) holds a PR by applying the `diaktoros:hold` label or
commenting `/loop hold`. `/loop release` lifts either; removing the label lifts only a label
hold, never a `/loop hold` comment. The latest
event from a maintainer or operator agent wins, except that a label applied during a `/loop hold`
does not replace it: only `/loop release` ends that hold, whatever happens to the label. Anyone
else's label or comment is ignored and logged.

While held, no review, adjudication, fix, CI-fix or conflict turn is claimed: queued turns stay pending
and start after release (the next watchdog sweep re-arms the worker). A turn already
running is not interrupted. `explain` and `status` show who held it and when, and the
watchdog reports no stall for it. A hold that cannot be read is treated as held.

The operator is always a maintainer: the reader's login and any other login the loop maps a
token for, such as a human hook admin, unless it is a seat's account or a
GitHub App. Only a loop with no such login and neither `maintainers` nor `operator_agents` has
nobody allowed to hold. A loop with only `operator_agents` can hold. The hold is read at claim time and by the watchdog sweep,
so it needs the read token to see issue events and comments.

An operator agent's hold is recorded as `agent hold` (a person's is `hold`) when the watchdog
sweep observes it begin and the ledger write succeeds. The record is best effort: a hold released
before a sweep sees it, or a ledger write that fails (the failure is only logged), leaves no row.
The weekly report shows a recorded one only in its "operator steps" count for issue-fix PRs: the
steps on PRs the issue fixer proposed in the report's window, taken after the proposal. A recorded
hold on any other PR is not in the report. The report also has to exist: `hermes dk report` prints it on demand, and the
watchdog sends it to the observer feed only with `observer.weekly_report` set (and a feed).

## When a gate crashes or runs out of time

Gate failures are separate from model failures, and unknown hook state fails closed. What the
watchdog re-drives and what to inspect first: [gate
troubleshooting](troubleshooting.md#a-gate-crashed-or-timed-out).

## When the host refuses a loop config

A gate finds the loop for its repository by loading each file in the config directory. When a
file there won't load and may own the repository (its `repo` names it, or can't be read), or two
loop files name the repository, ownership has no safe answer: every gate for that repository
declines, and nothing runs. A backup saved into `~/.hermes/diaktoros.d/` is enough, because any
`*.json` there is read as a loop file.

The refusal is said, not just logged:

- Each gate that declines this way records the cause and its event (kind, action, PR or issue
  number, time) in `state/diaktoros-config-refused.json`. Its answer is unchanged.
- The watchdog sweep finds the same causes without any event, and sends one urgent
  `config_refused` observer notice per cause: the file(s), the loader's reason, the events dropped
  so far, and the fix. It repeats every 6 hours while the cause lasts, and a changed cause is a
  new notice. The refused config can't carry it, so it goes through a readable loop for the same
  repository, else any readable loop whose feed sends `config_refused`, else the last-good
  snapshot of a loop's observer settings the sweep keeps, else the **host notice destination**
  (below). With none, the watchdog's stdout line is the notice. It never sends through the
  gateway's route registry alone: that registry is mutable gateway state, not authority for where
  a PR link may go, so a host whose only loop has never loaded with an observer, and with no host
  notice destination, gets the stdout line only.
- **No watchdog sweeping.** The watchdog sends; a gate only records, unless no watchdog
  sweep is recorded or the last is over 15 minutes old. Then the gate that records a refusal not
  yet announced starts one sweep itself, in its own detached process (its answer never waits),
  at most one a minute per cause, so a webhook burst is still one notice and another cause in the
  same minute still gets its own. A sweep that fails to start is tried again by the next gate.
  Its lines go to `state/diaktoros-config-refused-gate.log`; a notice it could send nowhere stays
  due, so the watchdog or a destination set later still sends it. The all-clear needs a sweep, and
  a gate never sees a config that loads, so with the watchdog stopped it waits for the next one
  (`explain`'s `sweep:` line shows when it last ran).
  A cause repaired before any sweep saw it is named in the all-clear instead ("never announced
  while it lasted"), with the file and the reason. The watchdog prints one line per notice, not one per run.
- `hermes dk explain` names the refused config first, instead of only "no gate decision
  recorded", and `hermes dk status` shows a `REFUSED` line for the loop (duplicates included).
- The Desktop page shows a **Config refused** warning above everything else for a selected loop
  whose own file loads while the host refuses its repository: the file(s), the loader's reason,
  since when and how many events were dropped, and the fix. The fix, with its loop id, is never cut:
  when long or many file names, a long reason or a long loop id would not fit, the names are
  shortened, then the list ends with how many more there are (at worst only the count), then the
  since-when is left out, then the reason is shortened. Its button in the loop list reads
  `· refused`, and the status bar says `config refused` beside its run counts. A file that won't
  load is still named under **Config unreadable**.

**The host notice destination.** For a host where no loop can carry the notice, set one
observer destination for the whole host. It lives in `~/.hermes/diaktoros-host.json`, outside
`diaktoros.d/`, and is written only by your own commands, so it is trusted as a loop file is:

```bash
hermes dk set --host-notice-route diaktoros-host-notice --host https://your-gateway.example \
  --host-notice-deliver telegram     # needs no --loop; --host-notice-off removes it
```

`set` writes its delivery-only route (profile `default` unless `--host-notice-profile`), as a
loop's observer route is written. It refuses a name whose owner it can't be sure of: a name a
loop's route uses, including a loop file that doesn't load right now (and any name at all while
such a file can't even be read, so repair or move that file first); and a route already in the
gateway's registry that this destination didn't write. A loop's names are all of its routes: both
seats', the adjudicator's, triage's, the observer's two, and its App's `dk-app-…` route. Moving
or removing the destination deletes its old route only while that route is still the one it
wrote; one replaced since is left, and the command says so. Without `--host` it
keeps the current destination's gateway, else the only loop's. `init --host-notice-route` and
`setup` (which asks) set it with the new loop's gateway, and the settings form's
`host_notice_route` and `host_notice_deliver` are pushed by `apply`. A notice goes through it only
when no loop or snapshot can take it, and only through a route that still matches what the file
authorizes.

To recover, move the stray file out of the config directory, for example to
`~/.hermes/backups/`, or fix it (`hermes dk doctor --loop "<loop-id>"` says what is wrong). The
next sweep sends one `config_loaded` notice listing each PR whose events arrived while the config
was refused, with the command that re-asks for its review:

```bash
hermes dk review --loop "<loop-id>" --pr "<pr-number>"
```

The dropped events are not re-driven on their
own. `explain` keeps naming that command for such a PR for 30 days, across later refusals too. A record that can't be read is never replaced: the watchdog says so on every run
and sends no refusal notice until you move it aside.

## When an isolated run fails

The host commits durable work and launch intent before spawning, and deduplicates deliveries by
key ([security](security.md#ledger-and-ambiguous-outcomes)). The supervisor SQLite ledger is
`$HERMES_HOME/state/diaktoros-runs.sqlite`; **it is safety state, not disposable cache**.
Worker stderr is beside it in `.workers.log`, with bounded rotation. Each time a run is parked
in `waiting`, the worker adds one line there saying when, which run (repo, PR, short head, seat,
id), its retry count, until when (`retry_at`) and why, for example
`2026-11-09T17:40:00Z wait repo=o/r pr=12 head=abc1234 seat=reviewer run=55 retries=0
retry_at=2026-11-09T17:41:30Z reason=ci: …`. A CI hold re-polled with the same reason adds no
line, so the log keeps why a run waited after its row has moved on. Like a worker's stderr, which
is cut at the same size, a wait line is not written once the log is past 256 KiB; the
host's next spawn rotates it.
[`history --pr N`](commands.md#history) shows these lines as the PR's waits.

| State | Meaning | Action |
| --- | --- | --- |
| `pending` | Durable, not yet claimed | Check runtime and scheduling |
| `claimed`, `launching`, `running` | In-flight state | Wait within budget; investigate stale children |
| `waiting` | Backoff/pacing | Read deadline and reason |
| `succeeded` | Worker completed successfully | Verify broker receipts and actual GitHub result |
| `failed` | Error recorded | Retry only proven pre-write work |
| `cancelled` | Superseded, policy refused, or cancelled by an operator (`hermes dk cancel`) | New head gets work; policy and operator cancellations can be explicitly re-armed with `retry` |
| `uncertain` | Launch/worker/write result unknown | Inspect and reconcile; never blindly retry |

Pre-write transient failures wait two, four and eight minutes between attempts;
the fourth failure exhausts the automatic retry chain. Due work resumes through
worker-enabled recovery (events, finishing work or an armed watchdog sweep), not an
independent timer. A turn-budget kill fails immediately rather than automatically repeating
the same over-budget turn. A turn that used up its steps (its error starts `ran out of steps`:
it was nudged near its step cap, exited non-zero and saw no provider error) is run once more, not
three times; a fix turn answering a verdict instead gets
[its one retry](concepts.md#a-fix-turns-note). A separate case is a clean agent exit without any broker call.
The host classifies it as unpublished (no broker write was attempted) and retries it once
with a nudge to publish. If that attempt also exits without calling the broker, it fails
for operator review. This is not a retry path for a denied or uncertain write.

Before that happens, a reviewer or fixer turn is nudged from five steps before its step cap
to submit what it has verified ([`seats.<seat>.max_steps`](configuration.md#capacity-and-pacing)).
An unpublished exit that is retried is separate: its retry's prompt opens with the publish nudge
above.

Write-ahead evidence, not exit code, decides replay safety. Review claims, push intents,
rulings, answers, triage results and issue-fix records may prohibit replay even if a
row is `failed`.

```bash
hermes dk retry --loop "<loop-id>" --pr "<pr-number>" --seat reviewer
```

`--seat` restricts candidates; omitted, it considers eligible problem runs at the newest
offerable ledgered head. Retry resets automatic retry accounting, uses the current seat
budget, and requests worker recovery. It only re-arms `failed`/`waiting` pre-write runs, the supported fixer push-policy
cancellations, or a run an operator cancelled (`hermes dk cancel`); superseded cancellations are refused. Any write-ahead record (a review
receipt, a push intent or confirmation, a ruling, a dispute, a CI-fix or conflict-resolution
decline, a fixer's answers comment, a triage result, an issue fix, or a
reviewer-filed issue whose outcome is unknown) prohibits retry, as does current
uncertainty or an operator-reconciliation/post-write quarantine history. It is not webhook replay.
Even a broker record marked denied or nothing is a record, not permission to re-arm, except a
fixer's answers comment or a reviewer-filed issue marked denied: authorization failed before any
POST, or GitHub refused it (a 4xx), so nothing was written; a re-armed fixer's answers replace its denied record.

### Reconcile an uncertain run only after inspection

1. Preserve run ID, head/base, error, PID and write receipts.
2. Inspect reviews, comments, remote branch refs, PRs and review requests for that exact
   run. A lost response is not proof of a missing write.
3. Establish no worker remains. A live or inaccessible recorded PID prevents release.
4. Record your external-state findings and release the hold using the module command.

```bash
python -m diaktoros.run_supervisor status "<ledger-path>"
python -m diaktoros.run_supervisor reconcile "<ledger-path>" "<run-id>" --reason "<inspection-summary>" --acknowledge-no-live-worker
```

Use an environment where the module is installed, or run from the plugin checkout. The commands that
operator notices, `status`, `explain`, `retry`, `unstick`, `selftest` and `restore` print need neither: each names
the host's Python, Hermes home, loop-file directory (`DIAKTOROS_CONFIG_DIR`), plugin folder and ledger,
so it runs as printed from any directory on that host once you replace `REASON`, even in a shell that
sets those differently. On macOS the printed `reconcile` also carries
`--acknowledge-native-descendants-stopped`, so stop the run's native processes first. The Desktop page
and text posted to GitHub never show host paths: the page points to `hermes dk status`, and an approval
or dismissal on a ruling writes `<ledger>`.
`status`, `rulings` and `reconcile` open an existing ledger only: a missing path exits 2 and
creates nothing. `status` prints JSON for at most 100 problem rows, oldest first: failed, waiting,
uncertain, supported push-policy cancellations and operator-cancelled runs, not every run. `<ledger-path>` is the SQLite file, not a directory;
the next positional argument is the exact run ID. `--reason` stores your investigation (nonempty, at most 512 characters);
`--acknowledge-no-live-worker` is mandatory and cannot replace checking the child.
A missing launch intent also refuses reconciliation: worker identity cannot be established.
An uncertain run retains its seat slot until reconciled; at concurrency one it can stall
other work on that seat. Reconciliation releases the uncertainty hold but **does not replay the old turn**.
It records an operator-reconciliation reason that still prohibits retry; a genuinely
new head gets fresh work. Never delete receipts, launch intent, locks or the database
to make retry pass. Host recreation after ledger loss reports missing history when
presence markers remain; investigate that loss before allowing new writes.

## How it handles a burst

Reviewer/fixer concurrency defaults to one. Excess work queues; live GitHub checks drop
closed, retargeted and superseded queued heads before launch. JSON seat marks and the
supervisor cooperate; a mark alone is not proof of a live process. Long budgets extend
stale-lock thresholds so a healthy long turn is not prematurely declared dead.

Queued turns are claimed by class, not arrival: a CI-fix or conflict turn first, then a fix
round, then a review, then a new issue fix. A waiting row climbs one class every 15 minutes
(900 s), so the lowest class starts within 45 minutes even while higher classes keep arriving.
`status` prints the queue in claim order and says when a row was aged up.

The shared watchdog requires no model conversation. It drains eligible queues, resumes
due pre-write retries, restores recorded routes/shims, reports stalls/read failures,
retries safe observer failures, flushes digests, and emits supervisor operator notices.
The operator outbox is separate from the [observer](observer.md). Known-paused hooks
skip the loop sweep, including scan/drain, route/shim self-heal, observer retries/digest
flushes and pre-write worker retries. Recorded gate-failure alerts can still be reported
without re-drive. Unreadable hooks warn instead of masquerading as a deliberate pause.
Authentication failures alert immediately; other read failures alert after repeated
sweeps, then on cooldown. A first successful armed sweep snapshots old heads rather
than calling old history newly stalled. New head observations, not commit author dates,
drive reviewer stall clocks; an effective current-head approval ends that check.

The default sweep budget is 600 seconds, per-read cap 20 seconds. The cap covers a read's whole
answer, body included: an answer still arriving when it is spent fails as `Late`, one over
64 MiB as `TooLarge`, and one that ends before its declared length as `Short` (reading the status line and headers is limited per network read, not
in total). Slow reads can stop
remaining work; the next scheduled sweep starts fresh. The cron script may report
failure while exiting zero: monitor output and state, not exit code alone. Never set
`DIAKTOROS_TEST` in production: it bypasses pause checks and grace periods.

## Conflicts with the base

When a loop PR stops merging into its base (`main` moved and both changed the same lines), the
watchdog sends one `conflict` notice per head. With unattended fixer pushes on, it also
queues one **resolving fixer turn** per head and base:

1. The host merges the base (pinned at the commit it saw) into the PR head itself, with no
   worktree, and stages the result, conflict markers and all, as the fixer's `/work`. The prompt
   names the conflicted files and shows what each side changed in them.
2. The fixer resolves them, runs the tests, and pushes. The host refuses the push if a marker is
   left or a conflicted file is untouched, and commits it as a merge (both parents) under the
   exact-head lease.
3. The fixer asks for the review, and the merged head is reviewed fresh.

The turn is a merge only, and its summary is posted as **Fixer's merge of `main` at …** with the
note that it answers no review finding. It never appears under the fixer-answers heading.
The reviewer's record shows it as a merge, and it never counts as the fixer's answer to a
finding, even when it names one.

**It waits for a fix that is owed.** While the newest reviewer verdict at the head is a
change request and the PR isn't held for a ruling, no conflict turn is queued. The fixer answers
first, and the next sweep merges the base into the fixed head. Merging first would move the head
under that verdict: the fix turn would then answer a stale head, and the merged head's review
would spend a round with the findings still open. The check is made again wherever a verdict could
have landed since: a conflict turn already queued waits at its claim, its launch is held, and
`safe_push` refuses the merge right before pushing it. A waiting turn is superseded once the fixer
pushes, and the next sweep merges into the fixed head. The `conflict` notice says so. If the fix turn
failed, `hermes dk retry` re-arms it. Reviews that cannot be read wait for a later sweep. An
approved or unreviewed head is merged at once. So is a PR at its verdict cap, since no fix is
coming there.

**It waits for a ruling.** At a head escalated to adjudication, the sweep queues no conflict turn
until the ruling lets it go ahead; the notice says it waits for the ruling, or, once the
ruling is in and does not release the turn, that merging the base is the operator's (after a
`REJECT` that grants the fixer a round, that the fixer's turn is next). The claim still cancels
(`escalated to adjudication at this head`) a turn queued before the escalation. It starts
once the adjudicator's `ACCEPT` answers that escalation and the head is approved: by the adjudicator
on the `ACCEPT`, or by the reviewer. It stays held with no ruling yet, after a `REJECT`, when the
approval was dismissed or never posted, when the head was escalated again after the `ACCEPT`, or
when the ruling can't be read. With `adjudicator_approves` off (the default), nothing posts the
adjudicator's approval, so unless the reviewer's own approval stands at that head, an accepted PR
that conflicts stays yours: merge the base in by hand. The `update_behind` merge follows the same
rule.

**When it is noticed.** A merge into the base is what usually causes a conflict, so the
reviewer gate, on a PR's merged `closed` event, asks for a conflict-only check about 45 seconds
later (`watchdog.py --loop <id> --conflicts`, started detached). A run of merges collapses into one
check after the last of them. The check does only the sweep's conflict step: the same PRs, the same
notice, the same turn, deduplicated the same way. GitHub works out mergeability lazily, so a read
that answers "unknown" is read again once after a few seconds, in the sweep too. A push straight to
the base, or a check that never ran, is still caught by the regular sweep. One checker runs at a
time and stops after about five minutes (half the watchdog's GitHub budget); a merge after that
starts another.

A PR that opens behind is brought up to date before its first review, as the `update_behind` row
in [configuration](configuration.md#write-policy-and-attribution) says. That step's stderr is discarded; what it says (a merge that failed, a review it could not ask for) is in the loop's `watchdog.log`, on lines starting `open-behind:`.

The loop does not resolve, and hands to you instead (the run ends `failed` with
`conflict needs a person: …`):
- a **whole-file** conflict: a modify/delete, a rename, a binary file. Git keeps one side whole,
  so there is nothing to merge line by line;
- a base that **changed workflow files** since the PR branched: GitHub refuses that push from a
  token without the `workflow` scope, which the loop never asks for.

Merge the base into the branch yourself, then `hermes dk review --pr N`. The loop remembers the
refusal for that head: later merges to the base queue no new conflict turn and send no new
failure notice for it. A push to
the PR, yours included, is a new head and clears it. A workflow-files refusal is remembered until
then; a whole-file one only for a day, because a later base can fix it (the base deletes
the same file, or re-adds it as a content conflict). After that day the next new base tip gets one
more conflict turn, which resolves it or hands it back again: at most about one notice a day.
A whole-file refusal recorded by an older version (it has no `until`) is recognized by its
reason and lapses a day after it was recorded, the same way.

## Publishing stats

[`stats`](commands.md#stats) reports what a loop did: seat turns from the run ledger, and with
`--github` its PRs and reviews. `--html FILE` writes one self-contained page (no scripts or remote
assets) and `--json` the same data. Both hold totals and timings only, never error text, paths or
prompt content, so either can be published. The page shows the seat accounts' and PR authors'
logins, as GitHub does. The request-cache line's "first change" names an item only by a fixed
vocabulary (`request_trace.KINDS`: message roles and Responses item types); any other type the
agent sent is shown as `other`, so the agent cannot put text of its choosing on the page. A ledger
row written before that vocabulary is read the same way.

The plugin never publishes anything itself: putting the page on the web is your step, with your
own credentials. For GitHub Pages:

1. Once, create a `gh-pages` branch in a repository you control, checked out at a path of your
   choice (`~/review-loop-stats` here), and turn on Pages for that branch under **Settings →
   Pages**. A public repository publishes the page to anyone.
2. Refresh it on a schedule (a cron entry or a systemd timer), as the operator:

   ```bash
   #!/bin/sh
   set -e
   hermes dk stats --loop "<loop-id>" --since 30d --github --html ~/review-loop-stats/index.html
   git -C ~/review-loop-stats add index.html
   git -C ~/review-loop-stats commit -qm "stats $(date -u +%F)"
   git -C ~/review-loop-stats push -q
   ```

The ledger's turn timings exist only on the host, which is why the page is built there. A
repository that wants GitHub-side numbers alone can compute them in a scheduled Actions workflow
instead; the ledger's columns are not on GitHub.

### The project site's "What the second opinion caught"

The launch page's section on what the shadow review and the arbiter caught comes from
`--public`, refreshed by hand like the run viewer. On the host:

```bash
hermes dk stats --loop "<loop-id>" --public --json > stats.json
python3 docs/site/publish-stats.py stats.json      # writes docs/site/stats.json
```

`--public` prints counts, dates and public PR numbers only, over the whole ledger unless
`--since` says otherwise: never a title, body, turn output, token count, cost, login or local
path. It reads the repository's closed issues and PRs once, as the reader, for which findings
were closed as completed and how long merged PRs took. Triage and issue-fix runs count as turns,
not as PRs. `publish-stats.py` refuses an unknown schema, a value of the wrong type or anything
that looks like a credential, with nothing written.
`--models` (on both commands) adds a per-reviewer-model comparison; without it on the publish
step, a models section is dropped. Commit `docs/site/stats.json` to show the section; with no
such file it stays hidden.

## Moving to a renamed plugin or repository

Hermes knows a plugin by its manifest name. A plugin installed under a new name therefore starts
with a blank settings form, and the gate and watchdog shims still run the old folder's scripts.
A GitHub repository rename moves the repository under the loop: its webhooks then name a repository
no loop file matches, and its fetches are refused. `migrate` closes both gaps in one step.

Run it between turns, once the new plugin is installed and enabled. The old plugin should be
disabled but still installed, so its settings and scripts stay readable:

```bash
hermes dk migrate --dry-run   # every step, nothing written
hermes dk migrate
```

It runs these steps:

1. It writes a backup, as `hermes dk backup` does, and prints its path: `migrate` has no undo,
   and the archive is it. A backup that fails stops it before anything moves.
2. It copies each settings-form value the old plugin holds and the new one does not. A value
   already set on the new plugin is kept.
3. **Before anything moves,** it points every gate shim and the watchdog shim at this plugin's
   scripts. From here on, a delivery runs code that honours the pause; the old plugin's code
   doesn't, and would write under the old file names.
4. It moves the shared watchdog job to the new name. A `diaktoros watchdog` job running
   `diaktoros-watchdog.py` is created with the old job's schedule and delivery target, and read
   back. Only then is `review loop watchdog` removed, along with its shim.
5. It gives the host files under `$HERMES_HOME` their new names. It's refused while any run is in
   flight or uncertain. The files:
   - `review-loops.d/` → `diaktoros.d/`, and `review-loop-runtime.json` →
     `diaktoros-runtime.json`;
   - under `state/`: the run ledger (`review-loop-runs.sqlite` → `diaktoros-runs.sqlite`), then
     the ledger's own side files (its `.present` marker, `.workers.log` and any rotation of it,
     with the WAL folded in first), the loops' default state directories (`review-loops/` →
     `diaktoros/`), the gate-failure log, the pacing file and the seat locks.

   A loop whose state directory moved has its loop file updated. Until a file is moved, it keeps
   working where it is; `doctor` names any that still have their old names, side files included.
   If both names exist, the step leaves that file for you to sort out.
6. For each loop whose repository GitHub now reports under another name, it moves the loop's
   records to the new name: the run ledger, the loop's state files and the loop file.
   - It first checks that both names are the same repository.
   - It refuses while a run for that repository is in flight or uncertain.
7. With `--rename-loop`, it renames the loop (see below).
8. It checks the shims once more, then lists every `doctor` check that isn't verified.

Exit 1 means a step was refused or isn't finished; the line says why. Running it again finishes
whatever an interrupted run began. When everything checks out, remove the old plugin with
`hermes plugins remove <old-name>`. Records kept outside the loop's state, such as the
gate-failure log and the broker audit log, keep the old repository name as history.

**The install is paused while `migrate` runs.** It holds a marker,
`$HERMES_HOME/state/migrating.json`, so nothing writes under a name it's moving:
- a gate records its delivery and answers `[SILENT]`, and the watchdog re-drives the review
  and fix gates' deliveries once the migration ends. The re-drive is quiet when it succeeds;
  other gates' deliveries are reported as usual;
- the worker starts no run;
- the watchdog sweeps nothing and says it's paused.

A `migrate` that dies leaves the marker. The install stays paused, because its records may be
half moved, and the watchdog says so until you run `migrate` again, which finishes the job. A
`restore` holds the same marker; if it dies, the watchdog names the `restore` to run again, and
`migrate` refuses until you have, unless the restore had changed nothing yet.
A marker that cannot be read or parsed also keeps the install paused; it is not safe to
remove it as stale by guesswork. Inspect the filesystem and migration state, then rerun
`migrate` to recover through the supported workflow.

### Renaming a loop

`--rename-loop OLD=NEW` also gives a loop a new id. A loop's id names its file, its default
state directory, and its routes (`<id>-review`, `<id>-fix` and so on), and through those the
URLs its GitHub hooks post to:

```bash
hermes dk migrate --rename-loop "<old-id>=<new-id>" --admin-token "<hook-admin-login>" --dry-run
hermes dk migrate --rename-loop "<old-id>=<new-id>" --admin-token "<hook-admin-login>"
```

It's refused while one of the loop's runs is in flight or uncertain. Then, in this order:

1. Each route named `<old-id>-…` is copied as `<new-id>-…`, **with the same secret**. A route
   you named some other way keeps its name.
2. Each repo hook is moved to its new route's URL, and GitHub is asked to **ping** it.
   - **Answered:** the route is proven.
   - **Refused:** the hook is put back, and nothing else is moved.
   - **No delivery seen**, for example on a paused hook: the hook stays on the new route, but
     the old route is kept. Run `migrate` again later to prove it and finish.
3. The default state directory, today's turn counts and the route intent record move to the new
   id. The new loop file is written and the old one removed.
4. Each old route is removed once every hook that pointed at it has answered on the new one.

Its flags are in [commands](commands.md#migrate). Running it again after it finished is a no-op.

## The Desktop page

In Hermes Desktop, the plugin adds a **Diaktoros** page (with a sidebar entry) and a status-bar
summary such as `loop: 1 running · 1 held`.

The page's **Set up** section is the first-run wizard's guide: the same steps `hermes dk start`
walks in a terminal, which of them this host has done, and which is next. **Check this host**
runs the terminal's host check. For the first step it takes the answers that are not secret (a
repository or a pull request's address, a reviewer profile), checks them by the terminal's own
rules and shows the command to run in a terminal, with a **Copy** button. A profile you name
that Hermes does not have yet is said, with Hermes's own two commands that make it; **Check
again** asks the host again, about the boxes as they are too. It never takes a GitHub token and
runs no step: the terminal asks for each token.

Once a loop has a fixer, the **Finish the loop** step says where each loop stands: what it can
still have (an adjudicator, labels on new issues), with `hermes dk start --repo=...` for a loop
the terminal would offer one to. Under the steps it has boxes for one such loop, only for what
that loop lacks and all optional: name a profile, whose issues, which labels, and **Show the
command** returns the full `hermes dk start` command. Where you said no to an offer, the page
says so, and naming a profile in that part's box is how to be asked again. A loop that shares its
repository with another gets no boxes: `hermes dk start` cannot tell them apart, so the page names
the two commands that add the parts by the loop's id. The boxes ask for no token. The command
asks for one in the terminal only if you set up webhooks and name another account to create
them. If you decline everything the command offers, the wizard asks before
it goes on to one review, which needs a token.

The step's third part, webhooks, has a line and no boxes. For a loop the terminal would offer it
to (one on the watchdog's sweep, with a fixer, the only loop of its repository, and not paused)
the page says what webhooks changes and what it takes, with `hermes dk start --repo=...`. Where
you said no, it gives the command that asks again, ending in `--webhook-host https://YOUR-GATEWAY`:
put your gateway's address in place of the placeholder. The page takes no address itself: the
terminal moves the loop, proves it with GitHub's ping, and if the ping is not answered tries to
undo it and lists anything left for you to do (see [`start`](commands.md#start), step 4). A loop offered webhooks makes the step read "Next",
and one told no "Declined", as the other two parts do.

**Make it here** has Hermes make that profile. Choose one of the providers Hermes says are signed
in and one of its models, or keep the default profile's. A confirmation lists the exact Hermes
commands, which run on the host, and the page then says whether Hermes can review with the
profile, or what is still wrong and which commands were not run. If that answer is lost, the page
says so until you dismiss it, even once the profile is there: its model may not be set. The page never takes a model
key: with no signed-in provider it gives the command to run in a terminal. A profile that is
there already is never changed. The rules are in [security](security.md).

A loop that only reviews is listed with the command that gives it a fixer.

A passive **Diaktoros · Right now** pane initially docks below the conversation as a 200px strip
(the normal Desktop pane chrome still lets you rearrange it). It mounts independently of the page,
shows the selected loop's live and recent failed runs with their host-written reasons, and scrolls
inside its bounds. Its local loop selector does not navigate or change the page's selection.
Unreadable configurations stay named; a selected loop that disappears is marked not read rather
than silently replaced. A loop whose file loads but whose repository the host refuses (a stray
file that won't load and may name it, or a second loop file for it) gets a **Config refused**
warning at the top of the page, not here: see
[a refused loop config](#when-the-host-refuses-a-loop-config). The pane has no mutation controls, row links, toasts or auto-navigation.
It shares the page's validated `/now` React Query key and 30-second polling/freshness configuration,
not a separate polling mechanism; an invalidation socket speeds refreshes where it can, with
polling as the fallback ([security](security.md#scoped-write-policy)). Last-good timestamps, loading, unavailable,
verified-empty and stale disclosures remain visible; missing ledgers are unavailable, not empty.
Successful reads expire after 60 seconds even if refresh hangs or the wall clock moves backward.
Run reasons describe the recorded state, not new remedies inferred by the pane. Use the page for
pacing detail, drawers and confirmed actions. Diaktoros never merges.

The page shows:
- **Right now:** the live usage-window state first — any seat account held for its reset, and
  today's turns (and tokens, where a budget is set) per seat against their caps, from the same
  read [`status`](commands.md#status) prints. Then every queued, running, held or uncertain run,
  and the last day's failures, each with a short host-written reason (a hold's own line, such as
  `held: waiting for CI …`). A run's held line is a **snapshot** from the moment it was held and
  can name a reset that has already passed, which is why the live strip sits above it. It never
  shows a turn's output. **Click a row** for that PR's drawer: the live window state again, one
  line per stuck run saying what would move it (the host's own text, the same `next_step` line
  `retry` names), the reviewer verdicts and adjudicator rulings this ledger recorded, that PR's
  turns (the newest 50, with the title and a line saying how many older ones are not shown
  when the PR has more; rulings are cut the same way), and the cap marker when a head has
  spent its cap. The live round count comes from
  GitHub's reviews — a person's verdict counts too — so the drawer says what the ledger holds
  instead of guessing at it; `explain --pr N` has the GitHub half. Two more sections answer what
  the ledger cannot: **Findings** lists the reviewer's numbered findings across rounds with
  their state — open first, resolved dimmed — and **Why the loop did or did not react** is the
  gate's own decision log: the gate, the event and action, who sent it, and its reason
  (`declined: issues labeled maintainer: not the fix label`), which is the answer to "why did
  nothing happen when I labelled that?". **Retry** sits on a row the host says `retry` would
  re-arm — a failed, waiting, push-policy-cancelled or operator-cancelled run that never wrote. It always asks first,
  naming the loop, PR, seat and head it will re-arm, and then shows the host's own answer and the
  state it read back. A run that may have written (an uncertain run, or one with a receipt, push
  intent or ruling on record) has no button: inspect the PR and reconcile from the CLI. A moved
  head is refused rather than retried, and a fixer run is only offered while unattended fixer
  pushes are on, with the command that turns them on as its hover reason.
- **Local loop records:** bounded local artifacts for the selected loop, served by
  `GET /records?loop=...` with no GitHub calls or mutations:
  - **Unresolved gate failures:** recorded failures to finish (including repository-matched
    fallback records), not quiet gate declines. Safe failure kind, gate, PR/head, attempts,
    re-drives and first/last timestamps are returned; the page shows the last timestamp.
  - **Broker write audit:** role, operation, PR/head, time, phase and outcome. This is not a
    complete authorization/refusal log. An attempt is not proof of publication; reconciled
    `unchanged` remains distinct. Newest appends first from the bounded JSONL tail.
  - **Main CI · local memory:** remembered green and red-notice heads plus configured required
    check names. No current CI conclusions, age or chronology are recorded by this artifact.
  - **Observer · local feed:** event, optional target/head, recorded status, attempts and time.
    Digests may have no single target; report/main notices may use zero. `delivered` is recorded
    delivery memory, not independent proof that a notification arrived. Queued, digesting,
    pending, failed and uncertain remain distinct. Bodies, destinations and delivery IDs are
    withheld; this is not the full observer message history.
  - **Watchdog · local memory:** recorded sweep time, retained PR heads/per-head history with
    first-observed (possibly unknown) and last-seen times, and stall cooldown stamps with safe
    reason categories. These are neither live running/health nor current stall verdicts.
    Cooldown keys contain only seven head characters and are not joined to current heads.
    Queue/lock alert keys, arbitrary branch names and watchdog log prose are omitted.

  Each section distinguishes missing, unreadable and successfully read empty memory. Reads
  admit regular files only, without following any symlink component or blocking on FIFOs;
  artifacts are limited to 256 KiB and returned sections to the newest 50 rows. Observer entries
  and each watchdog map admit at most 1,000 entries. At 50 rows the page warns that older rows
  may be omitted; no total/full-history claim is made. Malformed complete JSONL lines and
  unfinished appends are unreadable, not silently empty. Raw payloads, errors, credentials,
  private prose and host paths are not returned. A successful snapshot is not an atomic
  cross-file read. Loading, unavailable and retained stale data remain explicit; a 60-second
  elapsed deadline expires successful reads. The records query shares the server cache/socket
  invalidation and 30-second polling fallback. The first displayed loop stays selected through
  discovery reorder/removal; without a readable selected identity the page says not read and
  offers no records Retry. No other surface's Retry behavior changes.
- **Seat turns** for the last 24 hours, 7 days or 30 days: the run ledger's half of
  [`stats`](commands.md#stats). The section reads `/stats?view=turns`, which returns the window
  and its seat turns only; plain `/stats` is the whole local report.
- **Health:** [`doctor`](commands.md#doctor)'s checks for this loop, including the GitHub half,
  read automatically when the page opens: the selected loop requests the probed set with its own
  tokens, from this machine only (a forwarded or non-local caller is refused). What is broken
  comes first, then what could not be read — an unread check is not a passing one — and only then
  is there nothing to list. The probed read is cached for ten minutes and is not polled, retried
  or socket-invalidated; **Refresh GitHub** re-reads it on demand and *Show all N* lists them.
  Either way it takes seconds (7.8s probed, 5.1s offline, on the live install). See
  [read diagnostics](desktop-read-diagnostics.md).

The status chip raises a toast when the number of runs waiting on you **rises**. A reload is not
news, so the first read of a session only records the baseline. Three palette rows (⌘K) open the
page, refresh its data, and re-run the health checks.

The chip, the first two palette rows and the page's **Needs you** block share one rule for an empty
answer. "verified-empty" and "No run in any loop is waiting on you" appear only when the loop list
and the all-loops read are both current and every configured loop's ledger was read. A loop with no
ledger, a failed read or no entry is named as not read, and the palette says "status unknown"
instead of a zero. The two reads are separate, so a loop just added can be in the all-loops read and
not yet in the loop list: it is counted and shown like any other, and "no loops configured" appears
only when both reads are current and neither names a loop. When the all-loops read failed, expired
or has not arrived, the chip and the page show that read's state instead. (The **Right now** pane reads only the
loop list, so its "No loops configured" speaks for that list alone.) Runs already known to need you stay listed, marked stale when the read is old.
Before the all-loops read arrives, the palette can show one loop's read; it then names that loop.

It refreshes every 30–60 seconds. Both halves ship **off**:
1. **The Python half**, which serves the page's data: add `diaktoros` to
   `plugins.enabled` in `config.yaml` and restart the gateway.
2. **The Desktop half:** turn on **Diaktoros** under **Capabilities → Plugins**.

The backend (`dashboard/plugin_api.py`, which loads `routes.py` beside it, mounted at `/api/plugins/diaktoros/` behind the
gateway's own auth) has eleven GET routes: `loops`, `stats`, `now`, `overview`, `pr`, `health`, `settings`, `deps`, `hooks`, `actions` and `records`.
They read the loop's config, the run ledger and — for `health` — the installation's own files,
without mutating loop state. `settings` returns the plugin form's schema and effective values plus
each loop's effective seats, budgets and flags, so the Desktop form can render what a loop runs
as without applying anything; a token field is a path and the file is never opened.
A plugin update under a running dashboard waits up to 10 seconds for the requests still running.
One sent meanwhile answers 503 before it does anything; try it again.
Its one ledger write is `POST /retry` with `{loop, pr, seat, head}`, the Retry button's
confirmation; how it re-reads the ledger and what it refuses are in
[security](security.md#scoped-write-policy).
For a loop whose events arrive through the GitHub App's webhook (`ingress: app-webhook`),
`GET /hooks` reads the host's pause flag instead, calls no GitHub API and offers no control:
pause or resume it on the host with `hermes dk arm`. Otherwise `GET /hooks?loop=<id>` reads GitHub
and `POST /hooks` pauses or resumes the hooks with the same action as `hermes dk arm --pause` /
`hermes dk arm`, after a confirmation that names the loop and consequences. Only a fresh, eligible
read offers a control. What each read means, when Pause and Resume are offered, and what a partial
action reports are in [security](security.md#scoped-write-policy); pausing stops webhook delivery,
not turns already running. No merge control exists.

### Confirmed one-shot actions (#644)

The **One-shot actions** panel looks up a PR independently of the live-run table. The panel
offers **Escalate** for a PR number you enter, and **Cancel runs** for a PR and an optional seat;
Re-review and Drain queue are shown as "host CLI only" and can't be chosen. Preview is read-only and returns the host's
per-target eligibility; the page never infers it from a run state.

`GET /actions?loop=<id>&action=escalate&pr=<n>` returns an opaque confirmation bound to
loop config, the exact live PR/head, effective verdicts, escalation marker and ledger rows.
`POST /actions` accepts exactly `{loop, action, pr, seat, confirmation}`; `seat` is null for
escalation and optional for cancel; `pr` is null for drain. A stale/unavailable offer returns 409 rather than acting on
whatever is newest. All routes use gateway authentication. Tokens stay on the host.

**Declare dependency** and **Waive dependency** take two issue numbers: the issue that
waits (`pr`) and the one it waits on (`on`). `GET /actions?loop=<id>&action=depends&pr=<b>&on=<a>`
runs the checks `hermes dk depends` runs (itself, a cycle, a pull request, an issue GitHub
can't read) and refuses in the preview without writing anything. Its confirmation is bound to the
issue's current dependency record. For these two actions only, `POST /actions` takes exactly
`{loop, action, pr, seat, on, confirmation}` (`seat` null). The host reads the record back, and
verified means the dependency is now present (declare) or absent (waive). A waiver is recorded
with who waived it (`desktop` from the page, `operator` from the CLI) and when. The **Issue
dependencies** section lists declared dependencies from `GET /deps?loop=<id>`, then the waivers
(`waivers`, `waivers_total`, `waivers_available`: at most 50, with who and when withheld unless
they are a short plain name and a UTC timestamp; an unreadable waiver history is unavailable,
never "none waived"). That read checks GitHub for each prerequisite (at most 50 rows, with the
total), so the page reads it on selection and on Refresh and never polls it or refreshes it from
socket hints. The PR drawer shows the rows for its issue from that same cached read and never
starts one; `GET /pr` names the issue in `issue` (the number itself when issue-fix turns ran for
it, the issue whose fix run recorded this PR, or null), and leaves it out when the ledger cannot
say. It also carries `grant`: a maintainer's recorded review grant of the PR, as `by`,
`author`, `head` and `at` (a name, head or time of another shape withheld as `""`), while the
grant is what serves the PR. It is null when there is none, when the loop's state can't be read,
or when the author has since been made a fixer or a review-only author (the PR is then served as
theirs, and the host may update it). It is read from the state files, so it is there with no
ledger too. The drawer says the PR is under that maintainer's grant.

**Escalate** parks this head against further review/fix and requests an adjudicator ruling,
spending its configured turn budget. A queued review/fix is retired when the ruling worker
claims it. The confirmation names loop, PR and head, these consequences and the equivalent
CLI command. The backend uses the same selector/operation as `hermes dk escalate`, rechecks
the offer under the existing breach reservation lock and reads back the exact operation's
marker. Verified means parked awaiting adjudication, **not** a completed ruling. Delivery
pending is partial; missing/changed/unreadable read-back is unknown. Neither is success, and
the consumed preview offers no follow-up control without another safe read.

**Re-review and Drain are currently refused in Desktop.** Their core entry points, and how a
drain reports a start, a decline and an unsettled answer, are in
[security](security.md#scoped-write-policy); the marks a drain leaves are in
`drain-acks.json` ([configuration](configuration.md#state-files)). A re-drive that fails again
keeps a mark for manual reconciliation, and a queue or record file that cannot be read is never
taken for an empty one, so nothing is dropped or rewritten until it reads. A request the route
accepted with no answer from the gate is reported as not started, with what the queue says now,
and a claim it left queued is marked an unverified POST. An acknowledged start whose run id could
not be read is uncertain. The watchdog's sweep and `hermes dk drain` send no claim, so they still
read a start from the queue entry leaving the queue. `review --another-round` remains CLI-only.

CLI drain exits 0 when the watchdog script returned, and prints that queue and run outcomes are
unconfirmed. That code does not prove the sweep covered the queue: the script also returns
normally when a migration holds the install, when hooks are paused or unreadable, or when its own
budget ran out (it prints a line saying so first), so read the output. Exit 2 is refused input:
an unknown seat, a loop file `--loop` cannot load (it prints `no such loop: ...`), or a budget that
escaped the script. Exit 1 is only the script refusing a loop that loaded a moment earlier and
then failed to load again. Running `scripts/watchdog.py --drain` directly differs: with an explicit
`--loop <id>`, a refused loop file exits 1; without `--loop`, a refused file is only named on
stderr (`not drained: ConfigError`), the other loops still drain and the exit is 0, so 0 does not
rule out a refused file. A spent budget there prints its line and exits 0. Inspect `explain` and
the queue before asking again. Escalation also refuses corrupt marker stores and unknown ledger
outcomes through either caller. No action grants merge authority.

`health?probe=1` also reads a credential (the loop's own tokens) and is refused unless the caller
is on this machine; Desktop then falls back to offline health and says why, including when an
error body is not brace-delimited. The fallbacks, labels and cache are in [Desktop read
diagnostics](desktop-read-diagnostics.md) and [security](security.md#scoped-write-policy).
GitHub-side numbers stay with `stats --github`.
