# Observer feed

[Documentation map](README.md) · [Configuration](configuration.md#observer-configuration) · [Operations](operations.md) · [Troubleshooting](troubleshooting.md)

The observer delivers short transition notices to an operator's configured chat. It is
**not a review seat**: the delivery-only route starts no model conversation, holds no
seat lock, and does not authorize a GitHub write. The review loop continues if the feed
is absent, muted or broken.

## Contents

- [Enable and tune](#enable-and-tune-the-feed)
- [Events and meaning](#events-and-meaning)
- [Privacy and destination binding](#privacy-and-destination-binding)
- [Receipts and retries](#receipts-and-retries)
- [Digests](#digests)
- [Weekly report](#weekly-report)
- [Mute, disable and restore](#mute-disable-and-restore)
- [Troubleshoot](#troubleshoot-the-feed)
- [Source evidence](#source-evidence)

Replace quoted angle-bracket placeholders, including brackets, with your own values.
`--loop` selects a saved loop ID. The settings live in its `observer` block; see
[configuration](configuration.md) and [commands](commands.md) for the reference.

## Enable and tune the feed

Configure the desired platform/chat on the destination Hermes profile first, then:

```bash
hermes dk set --loop "<loop-id>" --observer-profile "<observer-profile>" --observer-deliver telegram
hermes dk set --loop "<loop-id>" --observer-events verdict,escalation,ruling,closed
hermes dk set --loop "<loop-id>" --observer-digest-min 30
hermes dk set --loop "<loop-id>" --observer-weekly-report "mon 09:00"
hermes dk status --loop "<loop-id>"
hermes dk doctor --loop "<loop-id>"
```

| Option | Effect |
| --- | --- |
| `--observer-profile` | Profile that owns the authorized destination; enables the feed |
| `--observer-deliver telegram` | Gateway delivery platform; default Telegram, another configured adapter such as Discord can be selected |
| `--observer-events` | Comma-separated event filter; blank (or a value naming no event, such as spaces or only commas) or `all` means all events; an unknown event name is refused by name, with nothing written (`init` and `set`; `init` checks the flag even without `--observer-profile`/`--observer-route`) |
| `--observer-digest-min 30` | Batch window in minutes for **routine** events (see [tiers](#urgent-and-routine-tiers)); 0 means per-transition notices |
| `--observer-weekly-report "mon 09:00"` | Send the week's [report](#weekly-report) once a week at this weekday and UTC time; blank turns it off. The settings form's **Weekly report** field is the default for `init` and what `apply` pushes (`off` clears it) |
| `--observer-urgent-route` | A second delivery-only route that receives urgent notices only; blank returns to one feed |
| `--observer-urgent-profile` | Profile that owns the urgent destination (default: the feed's profile) |
| `--observer-urgent-deliver` | Gateway platform for urgent notices (default: the feed's `--observer-deliver`) |

The default route is `<loop-id>-observe`. Use `--observer-route "<observer-route>"` if
you need a distinct route name. Installing this route uses the gateway's signed POST
mechanism but sets `deliver_only: true`; `observe.py` returns an already composed notice
rather than waking a model. It is not an extra repository webhook and does not need
GitHub `issues` events. Profile, platform, prompt/script, host and destination overrides
must match the authorized delivery-only contract.

Enabling does not promise backfill of events that happened while the feed was absent,
muted or filtered. Verify one eligible **new** transition in your intended chat.

## Events and meaning

A notice contains loop/PR/head identity, event, bounded outcome, optional next-turn hint,
and a PR link. It does not contain the diff, review body, GitHub credentials or HMAC secret.

| Event | Meaning | Not a promise that… |
| --- | --- | --- |
| `opened` | Eligible PR needs first review | A reviewer has started |
| `handoff` | Fix published and review requested | The new review has completed |
| `verdict` | Changes requested | The fixer will run when pushes are off |
| `approved` | Approval transition at a recorded head | Approval is still live or the PR can safely be merged now |
| `stale_approval` | A loop PR is approved at head H, and a required check at H is then red, cancelled, or never reported within 30 minutes of the approval. One notice per PR and head ("approval at H is stale: <check> is red"), found by the watchdog sweep, which writes nothing to GitHub (#473). `explain` shows it as a blocker and its `next` is an operator decision (do not merge) | A person has looked at it: re-run the check or push a fix. A new head clears it. A PR not approved at its head is never flagged. "Never reported" can only fire when `required_checks` names checks (with none, every reported check gates and none can be missing). `hermes dk ready` excludes a PR whose approval is stale at its head (#479) |
| `escalation` | Durable breach marker: the spent cap, or an escalation for a ruling raised before it (the notice says which) | Adjudicator received/finished its turn |
| `ruling` | Host recorded ACCEPT/REJECT/RESPEC | Code merged or the cap was reset |
| `stall` | Watchdog decided a stall warrants reporting | The watchdog repaired the underlying defect |
| `closed` | PR merged/closed and cleanup attempted | Cleanup reclaimed disk (cleanup runs for every closed PR, but the notice is sent only for PRs this loop worked on) |
| `triaged` | Issue triage ended: labels applied, none fit, skipped, denied or uncertain (links the issue) | A person agrees with the labels |
| `fixing` | A maintainer's fix label handed the issue to the fixer, or the handoff was held and why | The fix turn has started |
| `fixed` | The issue-fix write ended: PR opened (and review requested), a posted plan or question (names the maintainer's move — `/loop approve` or an answer — with next: you), a could-not-fix comment, or an uncertain write | The PR passes review |
| `failed` | An isolated run's first failed attempt (with the retry time) and its terminal `failed`/`uncertain` state | The cause is transient, or a retry will work |
| `held` | A run is waiting without spending a retry: its seat's daily cap is reached, its provider's usage window is closed, or the provider is unavailable with no 429 (#1325); also when a maintainer's fix label is declined, or a fix push changed files outside its findings (`fixer_scope_lock`); also when a behind PR can't be brought up to date by the host because the base changed workflow files (#2621: once per head and base tip, naming GitHub's update-branch as a maintainer's step); also when a `migrate` died before it finished and left the install paused (#1077: once per loop per interrupted migrate, naming the marker file and `hermes dk migrate`, sent by the watchdog sweep; a loop whose state directory is missing gets none). Says when it resumes and, for a cap, the flag that raises it and the `retry` that runs it sooner | It will run the moment the hold lifts (capacity and pacing still apply) |
| `ci_failed` | A required check is red at a loop PR's current head, once per head (and again when its red is attributed to the merged base, or no longer is, #2790), naming the failed check(s) and linking the run (#306). Found by the watchdog sweep, with no model | With `fix_ci` and unattended fixer pushes on, on a fixer's PR: one fixer turn for that head, which gets the failing jobs' log tails as data. The notice says which CI fix it is ("CI fix 2 of 3"), or that the CI-fix budget is spent (#539). Once the budget is spent, and on a review-only PR, the review waits for green: re-run the check or push (#1110). A head whose every failed required check stopped before any test ran is infrastructure (#670): one notice per failed job, no CI-fix turn, and with `pr_infra_rerun` on the host reruns the failed jobs once per head; a second setup failure is yours. Otherwise you fix it |
| `main_red` | A required check is red at the head of the loop's base branch, once per main head, naming the failed check(s) and the PRs merged since main's last green head (marked partial when GitHub truncated the compare; read from commit subjects, so a direct push ending in `(#N)` is counted as a PR too, and the notice says so; a reference of more than 10 digits names no PR; when the notice is too long, the failed check names are shortened first, so that caveat is never cut off). Found by the watchdog sweep, with no model. Its only GitHub writes come with `main_flake_rerun` on: a red that looks like a flake first has its failed jobs rerun, one `rerun-failed-jobs` request per distinct failed workflow run, so none, one or several, before any notice. GitHub's "Require branches to be up to date before merging" protection prevents this class of breakage | You fix or revert main |
| `main_flaked` | With `main_flake_rerun` on, a red main head that looked like a flake had its failed jobs rerun once, as a maintainer, and the rerun passed: once per main head, naming the test(s) and why it looked like a flake (#1784), and saying that this was read from the jobs' log text, which the tests write to (#2865). No PR is blamed and no `main_red` is sent; a rerun that fails again sends `main_red`, saying so | Nothing, or file the flaky test |
| `conflict` | A loop PR no longer merges into its base (GitHub reports a merge conflict), once per head (#303) | With unattended fixer pushes on, a resolving fixer turn: the host merges the base into the head and the fixer resolves the conflicted files (a whole-file conflict, or a base that changed workflow files, ends that run as "needs a person"). While the head's newest verdict requests changes (and the PR is not at its cap or escalated), the turn waits and the notice says the fixer answers first (#1907). With them off, you merge the base by hand. A new head that still conflicts is reported again |
| `updated` | With `review_only_update` on, the host merged the base into a review-only PR's branch and pushed it (clean merge only); with `update_behind` on, into a loop PR that fell behind, saying whether its approval carried over (#1785) | Nothing: review resumes at the new head through the normal gate, or, with the approval carried, the merge check turns green once CI passes |
| `ready_set` | The set `hermes dk ready` lists changed (a PR became ready or stopped being, the order changed, or nothing is ready now), once per change (#654). Found by the watchdog sweep, which reads GitHub for it only while the feed subscribes to this event; the first sweep records the set silently. Routine tier, so a digest batches it | You merge the listed PRs |
| `human_paths` | The reviewer would approve, but the PR's diff touches a `human_paths` glob (#478) or is too large to list, so the approval is left to a person and the head is held, once per PR and head, naming the paths. Urgent tier | A person has looked at those paths: a human must approve the PR |
| `protection` | A classic branch protection rule or a repository ruleset that may cover the base changed, and the base no longer requires a check the loop expects (each of `required_checks`, and `diaktoros/review` when the loop posts it), naming them, once per set of lost checks (#683). Only with `protection_webhook` on; `doctor` finds the same without it. Urgent tier | You restore the requirement, or change `required_checks` to match |
| `ci_declined` | A CI-fix turn declined to push (#1526): only a file over a size limit, or a function over one it can't split keeping what it does, fails (`size-limit`, #1737), or the failure is not in the PR's code (`not-this-pr`); or a conflict-resolution turn could not resolve a file honestly (`needs-a-person`, #2034). Labelled by which it was (#2667): `CI fix declined, no push`, or `conflict resolution declined, no push` for `needs-a-person`. Once per run, with the fixer's reason, and only once that reason was posted (or its POST's outcome is unknown); the same reason is the fixer's PR comment. The run ends succeeded and nothing retries it. Urgent tier | A maintainer splits the file or function, or raises its baseline, or re-runs the failed job (a new head gets a CI fix again); for `needs-a-person`, merges the base by hand |
| `granted` | With `review_only_rerequest_grants` on, a maintainer's re-request of the reviewer on GitHub granted one more verdict on a review-only PR at its `review_only_cap` (#2496): once per head and verdict count, naming who re-requested. Sent before the grant is written: the grant takes effect only once this notice is recorded `delivered` (a failed, `uncertain` or unfinished one grants nothing until a later gate pass finds it delivered; a failed one is resent by the sweep while attempts remain, and by a maintainer's re-request whatever they are, since it never reached the gateway), so no review starts unannounced, and the ledger keeps it one notice. A feed that leaves `granted` out (an explicit `events` list), a muted one, one whose route the gateway can't deliver to (the `urgent_route` when one is set: that is where `granted` goes), or none means a re-request grants nothing. Urgent tier | The review starts now. If this notice arrived late (resent by the sweep, or settled), re-request once more to start it |
| `retargeted` | A stacked child was retargeted to the loop's base at the same head after its parent merged: its old same-head reviews, rounds and queued work were quarantined and its one fresh review is queued (#2153). Once per retarget head. A retarget whose fresh review could not be queued is a `stall` instead (urgent: the enqueue retries next sweep). Routine tier | Nothing: the fresh review is queued, not necessarily started. It starts through the normal gate (capacity, pacing and holds still apply), so this notice can arrive while it is still queued |
| `shadow` | A shadow review ended at a head whose effective review is the reviewer's own standing approval (#1424): `shadow approved` (with the merge check's state; routine tier), `shadow disagrees` (with whether it was sent for a ruling; urgent tier), or, with `shadow.escalate` on, `shadow ended with no verdict`, naming `hermes dk retry … --seat shadow` (urgent tier). Once per shadow run and outcome: a shadow that failed and is retried (`hermes dk retry`, the same run) still sends the verdict it records after, and the watchdog sweep sends what the shadow's own finish could not (a failed GitHub read, a cancel before launch, a lost worker), however long ago the run ended, never twice, even after the observer ledger forgets the notice. Only the current head's active reviewer turn is sent: an end owed by an older turn's shadow, or at an older head, is superseded and dropped. A shadow on a head the reviewer did not approve sends nothing, and with `shadow.escalate` off a shadow with no verdict sends nothing (#218) | The merge check is green, or a ruling has started |
| `config_refused` | The host refuses a repository's loop config, so every gate for it declines with no decision recorded (#3085): a file in the config directory that will not load and may own the repository (its `repo` names it, or can't be read), or two loop files for one repository. Sent by the watchdog sweep, or by a sweep a gate starts when no watchdog has swept for 15 minutes: once per cause (the refused file names and the loader's reason), again every 6 hours while it lasts, and anew when the cause changes. Names the file(s), the reason, how many events were dropped since, and the fix. The refused config can't carry it, so it goes through a readable loop for the same repository, else any readable loop whose feed sends it, else the last-good snapshot of a loop's observer settings the sweep keeps, else the host notice destination; with none, the watchdog's stdout line is the notice (a gate-started sweep's line goes only to its log beside the record, and the cause stays due for the watchdog). Urgent tier | Nothing runs for that repository until you move the stray file to `~/.hermes/backups` (or fix it: `hermes dk doctor --loop ID`) |
| `config_loaded` | A repository's config that was refused loads again (#3085), once per refusal: how long it was refused, how many events were dropped, and each PR whose events arrived meanwhile with `hermes dk review --loop ID --pr N`, the command that re-asks for its review (issues are named, not re-asked). Every PR is named, however many. Sent by the watchdog sweep, the same way as `config_refused`. Urgent tier, so a digest never reduces it to its event name | The dropped reviews were not re-driven: run the listed commands |

The later events (the last rows of the table) were added after the first eight. A feed with an explicit `events` list
does not get them until they are added to it (`set --observer-events …`); a feed with no list
gets every event.

Opened/handoff/verdict next hints describe queue admission or holds, not child start.
Missing runtime and disabled fixer pushes are common holds; concurrency, pacing and
live eligibility can still delay admitted turns. Escalation with an adjudicator route
says delivery is pending until enqueue; without one, the operator owns the next step.
Ruling notices omit the adjudicator's reason text; the operator outbox and optional
PR ruling comment carry it.

Approval's `next: you merge` hint is revalidated immediately before sending against
current review identity, head/base and post-write holds. If verification fails, the
hint is omitted. A later state change remains possible: inspect GitHub before merging.
An approval is not a merge hand-off when the base branch has moved on since the PR's base
(another PR merged): the review still holds, but the PR's CI ran against the older base, so the
notice names both commits and says to update the branch for CI on the current base first (#595).
"Unverified" is kept for a failed read or a retarget.
Retries and digests omit next-turn hints because the recorded transition may be stale.
Closed notices fire only for PRs this loop worked on (the author is a reviewed author, or the loop holds breach, transition, queue or observer-ledger state for the PR). Other repository PR closures are cleaned up silently.

Issue work does produce observer transitions when the host records an outcome: `triaged`
after the triage result is recorded (including a no-label/no-comment result), `fixing` when a
maintainer handoff is queued or held, and `fixed` when the issue-fixer write ends. These are
outcome notices, not a transcript of the model turn; see the event table above. A PR opened
by an issue fix then becomes a normal loop PR and can produce later PR notices. The watchdog's
failed-run operator outbox is a separate delivery path.

## Privacy and destination binding

A private PR link and repository identifiers still disclose metadata to chat recipients.
Choose a destination whose membership/access policy matches the repository. The feed
is not a confidentiality guarantee merely because it omits diffs.

The route registry is mutable transport state, not authority to redirect private links.
The host checks the configured gateway host, profile/platform, delivery-only contract
and `deliver_extra` against loop-authorized values. Changes to a profile/chat/platform
cannot silently deliver old owed notices to a new destination: unsettled receipts retain
their destination binding and configuration changes can be refused while notices are owed.
Inspect existing debt before moving a feed. Use the specific `doctor` remedy; do not
hand-edit the registry or receipts to bypass a destination mismatch.

## Receipts and retries

Receipts live in `<state_dir>/observations.json`. Logical keys include loop, PR, head,
event and event identity (review/round where applicable); repeated gates/deliveries do
not create another notice for the same transition. A `fixing` notice's key also carries its
outcome kind (`queued` or `held`), so a hand-off held at a base and later queued at the same
base sends two notices (in a digest, two words on the issue's line: `fix held → handed to fixer`,
#1879); a `ci_declined` notice's (`ci` or `conflict`) picks its label. The kind is checked in
`observer.key_for`; an event needs one only if `observer.OUTCOME_KINDS` lists it. Delivery IDs are retained for safe
retry so the gateway can also deduplicate a logical send.

| Receipt | Meaning | Action |
| --- | --- | --- |
| `queued` | Waiting for a digest window/sweep | Check watchdog and batching |
| `digesting` | Member attached to an in-progress batch | Inspect batch receipt, do not send member again |
| `pending` | Sender claimed delivery; `posting_at` is set the moment its POST starts | Wait. A stale claim that never reached its POST is resent (it provably never left the host); one that did, or a legacy claim with no `posting_marked`, becomes uncertain |
| `delivered` | Delivery success recorded | Check intended destination if not visible |
| `failed` with proven pre-POST failure | Route/secret/destination unavailable before send | Fix route; bounded watchdog retry |
| `uncertain` | POST may have landed: the sender died after its POST started, before the receipt. Or a digest claim stopped, or failed, before its POST on its last attempt (#1320, #1970): it never left the host | Inspect chat/gateway logs manually; never blind replay. For such a digest claim (error "... on its last attempt; settle it"), settling it with `--not-delivered` resends it once with its original id |

Only definite pre-POST failures retry automatically, up to three attempts, including a sender that stopped before its POST began (#1314). That proof needs
the claim's `posting_marked` field, which every current sender writes with the claim: a `pending`
claim left by a sender from before #1314 has neither field, whether or not its POST ran, so after an
upgrade it becomes `uncertain` like any claim that reached its POST, never resent (#1319). Each
resend's claim drops the earlier attempt's `posting_at`, so a sweep killed before its own resend's
POST leaves a claim the sweep still resends (#1968). So does a manual resend (a maintainer's
re-request) of a notice the sweep gave up on, past the three attempts: killed before its POST,
it is resent once; if that resend is killed before its POST too, the notice stays `failed`
(retryable) for another manual resend (#2611). Either way the resend comes from the first
watchdog sweep after the claim is stale (15 minutes old): a sweep sooner leaves it `pending`, and
with no watchdog running, nothing resends it (#2633). Each claim carries its own id, which its
sender's posting mark and receipt must match, so a sender that was only slow, not dead, finds its
claim taken over and neither POSTs nor records an outcome on the new one. A digest
claim that stopped, or failed, before its POST on its last attempt is not resent: it and its batch
members become `uncertain`, so `settle` can resend it once or record it (#1320, #1970). A timeout,
5xx or other unconfirmed POST may have sent the message and is quarantined rather than
replayed. Legacy failure receipts without proof of pre-POST failure become uncertain.
These failures never consume a review seat or block PR admission, but may prevent an
unsafe observer destination rebind.

`status` aggregates delivered and owed records rather than proving end-user visibility.
Inspect receipts for the exact error and batch membership when diagnosing a notice.
An `uncertain` notice is never re-sent on its own. After checking the chat by hand, settle it:

    hermes dk observer --loop L --list
    hermes dk observer --loop L --settle KEY --delivered
    hermes dk observer --loop L --settle KEY --not-delivered

`--delivered` records a receipt (status `delivered`, settled by the operator, with when) and
sends nothing. `--not-delivered` makes the entry eligible for one retry by the next watchdog
sweep, with its original delivery id, so the gateway's idempotency still guards against a
duplicate if it did land (with no running watchdog, nothing is sent). Only `uncertain` entries
can be settled; a delivered, pending or failed entry, or an unknown key, is refused (an unknown
key with the settleable keys). A digest's members are settled through the digest's key.
`status` lists each uncertain entry's key, event, number, age and error. Do not delete receipt
files to manufacture a new notice. Supervisor reconciliation does not reconcile observer receipts.

## Urgent and routine tiers

The tier is fixed per event in `diaktoros/observer.py` (`URGENT_EVENTS`):

| Tier | Events | With a digest set |
| --- | --- | --- |
| Urgent | `failed` (first attempt and final), `held`, `escalation`, `ruling`, `stall`, `conflict`, `main_red`, `stale_approval`, `human_paths`, `protection`, `ci_declined`, `granted`, `config_refused`, `config_loaded`, a `shadow` notice that disagrees or ended with no verdict (`URGENT_KINDS`), and any notice whose outcome is `uncertain` | Sent immediately, never batched |
| Routine | `opened`, `handoff`, `verdict`, `approved`, `triaged`, `fixing`, `fixed`, `ci_failed`, `closed`, `updated`, `ready_set`, `main_flaked`, `retargeted`, a `shadow` approval | Queued for the digest |

With no `digest_min`, nothing changes: every event is sent at once. With
`observer.urgent_route` set, urgent notices go to that route (own profile and platform via
`urgent_profile`/`urgent_deliver`) and everything else, including digests, stays on the main
route. The urgent route is a second delivery-only route held to the same contract as the main
one. Unset means one feed gets everything.

## Digests

A positive `digest_min` queues routine transitions until the oldest entry has aged past the
window. The watchdog flushes them on a sweep; it is **not an independent timer** and
30 minutes does not guarantee delivery at minute 30. No scheduled/working watchdog,
no regular digest flush. Known-paused loop hooks skip the loop sweep, so queued batches
can remain owed until normal sweeps resume. That pause also skips route/shim self-heal,
observer retries and pre-write worker retries, not just digest flush/PR scanning.
The digest groups by PR or issue, in event order, one line each, keeping outcomes only where
they matter (changes vs approve; a `fixing` notice that was held reads `fix held`, not
`handed to fixer`), at most 25 lines and then "…and N more":

```
🗂 [<loop-id>] last 30m — 2 PRs, 1 issue
#312 opened → reviewed (changes) → fixed → approved · https://github.com/…/pull/312
#316 opened → approved · …/pull/316
#318 (issue) handed to fixer · …/issues/318
```

Batch claims precede POST; uncertain batches
keep members attached rather than emitting duplicates separately.

## Weekly report

With `observer.weekly_report` set (a weekday and a UTC time, such as `mon 09:00`), the feed gets
the loop's report once a week: the same calculation and text as `hermes dk report`, for the
seven days before the scheduled time. A report scheduled for `mon 09:00` covers the previous
Monday 09:00 UTC up to this Monday 09:00 UTC. Times are UTC only, and there is no time zone
setting.

- **It is sent by the watchdog sweep,** at the first sweep at or after the scheduled time. Like
  the digest, it is not an independent timer, and with no running watchdog nothing is sent.
- **Only the latest week is sent.** A week missed while the host was off is not sent late. The
  first sweep after the setting is turned on sends the latest week already due.
- **One report per week.** The report is claimed in the observer ledger before the POST, keyed
  by the loop and the window's end. A second sweep, a restart or a racing run sends nothing
  more, and a sent week is not even recomputed.
- **Failures** follow the [receipts and retries](#receipts-and-retries) rules: a definite
  failure is retried by later sweeps (at most three attempts), and an unverified POST is left
  uncertain for you to reconcile. Neither blocks reviews or fixes.
- **The setting is the opt-in.** `--observer-events` and the digest don't apply: the report is
  never filtered out or batched. A muted or unconfigured feed sends nothing.
- **Long reports are cut** at about 3,500 characters (under Telegram's 4,096 per message), with a
  pointer to `hermes dk report` for the rest.
- No model is called and no seat turn or budget is spent. Each loop sends its own report.

## Mute, disable and restore

```bash
hermes dk set --loop "<loop-id>" --observer-mute
hermes dk set --loop "<loop-id>" --observer-unmute
hermes dk set --loop "<loop-id>" --observer-disable
```

These are separate choices: `--observer-mute` keeps configuration but stops new sends
and retries/flushes; `--observer-unmute` resumes that same feed. `--observer-disable`
removes the live observer configuration/route, retaining owed history and the old
destination binding. It does not declare debt delivered or erase uncertain sends.
Restoring the original destination can resume safe owed delivery; moving to another
chat is not permission to reroute old debt. Events suppressed while muted/disabled
are not a guaranteed replay backlog.

## Troubleshoot the feed

| Symptom | Likely cause | Safe action |
| --- | --- | --- |
| No notices at all | Muted/absent/filter excludes event | Inspect status and filter; test a new included transition |
| Route warning | Missing route/secret, unauthorized destination or contract mismatch | Run doctor and follow its route-specific remedy |
| Digest late | No watchdog sweep, hooks paused, oldest entry not old enough | Inspect watchdog scheduling and receipts; don't resend members |
| Notice owed after timeout | Outcome uncertain | Search intended chat and gateway logs; preserve receipt |
| Destination change refused | Old owed/uncertain notices bound to prior chat | Inspect old debt; don't bypass binding by deleting state |
| No notice for an issue's triage or fix | `triaged`/`fixing`/`fixed` not in `--observer-events` | Add them, or leave the list blank for all events |
| Closed notice but disk still used | Cleanup attempted, not confirmed | Use [disk troubleshooting](troubleshooting.md#disk-usage-keeps-growing) |

The feed is emitted from host transitions, not agent prose. Do not treat an agent summary
or an observer message as evidence of a completed write, a successful build, or merge safety.

## Source evidence

Implementation boundaries: `diaktoros/observer.py` (`route_contract`, `_target`,
`notify`, `_deliver`, `retry`, `flush`), `scripts/observe.py`, CLI observer setters,
`diaktoros/state/__init__.py` receipt paths, and `scripts/watchdog.py` sweep callers.
For run recovery rather than feed recovery, see [operations](operations.md#when-an-isolated-run-fails).
