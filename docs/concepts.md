# How Diaktoros works

[Documentation map](README.md) · Next: [Accounts](accounts.md) and [Getting started](getting-started.md)

The plugin reviews eligible GitHub PRs with an isolated reviewer. If you opt into unattended pushes, an isolated fixer answers changes and requests another review. Python—not a model—decides eligibility, capacity, handoff, retry and escalation. Merging remains your decision.

**The default is review automation, not unattended fixing.** A changes-requested verdict is held for you while fixer pushes are off. The fixer-push policy is independent of hook arming.

## Contents

- [Glossary](#glossary)
- [Event path: hook → route → gate → worker](#event-path-hook--route--gate--worker)
- [One PR, start to finish](#one-pr-start-to-finish)
- [The switches](#the-switches)
- [Capacity, time and recovery](#capacity-time-and-recovery)
- [Trust boundary and limits](#trust-boundary-and-limits)
- [Where things live](#where-things-live)

## Glossary

### Roles and identities

| Term | Meaning | Consequence |
| --- | --- | --- |
| Loop | One repository's configuration and state, named by an id | Commands select it with `--loop ID`; default id is the repository name |
| Seat | An agent role with a bounded capability | A seat is not the reader or a notification destination |
| GitHub login | Account a seat's writes appear under | Distinct reviewer/fixer logins are required, each with its own credential: a mapped PAT file, or a GitHub App's private key ([GitHub Apps](github-apps.md)) |
| Hermes profile | Host-side model/provider configuration and authentication | Reviewer/fixer profiles and actual homes must differ; a profile name does not create a GitHub account or a separate subscription |
| Agent display name | `seats.<seat>.agent`, a prompt/attribution label | It grants no permissions and is not the account identity |
| Reader | Explicit `read_token` login for trusted GitHub reads | Must be a third account with its own credential file (PAT or App key), not inferred from the first mapping |
| Hook admin | Login whose mapped credential (a PAT, or an App's key) manages repo hooks | Defaults to reader for hook-editing commands; not an additional mandatory seat |
| Allowlists | `fixers` and `reviewers` GitHub logins | Limit eligible authors/events and reviews that count; seat logins must belong to the corresponding list |
| Token file | One account's private PAT file; config stores its path | Contents remain on the trusted host, not in the agent's environment. An App identity has a private key file instead, never a token file; a loop made only of Apps needs no PAT files |

The **four-identity rule** requires reader, reviewer, fixer and optional adjudicator comment login to resolve to distinct GitHub accounts with distinct credential files (a PAT file or an App's private key). Without an adjudicator comment login, three suffice. Offline checks compare names/files; `selftest` and broker authorization resolve actual principals. Different filenames containing tokens for one account do not satisfy the rule.

Distinct models are a useful review strategy, but source validation requires distinct profiles/homes and GitHub identities, not distinct model ids. [Accounts](accounts.md) covers repository access and permissions.

| Role | Work | Broker capability / limit |
| --- | --- | --- |
| Reviewer | Inspect exact-head code/diff and run tests | One APPROVE or REQUEST_CHANGES review; plain COMMENT reviews are not permitted. A REQUEST_CHANGES is refused unless each numbered blocking finding (`F1 [category]: path:line: ...`, the category one of `correctness`, `test`, `requirement`, `docs`, `security` or `other`) cites a line inside the PR's diff, or, for a missing test or docs update, names a changed file and says `missing`; anything outside the diff is an issue to file, not a block. In a PR past GitHub's 3,000-file listing limit, a file the host names from the merge-base and head trees beyond that prefix counts as inside the diff (any line; it has no patch), and such a new finding in a later round needs `missed earlier` only when that round's compare reached 300 files (the host then takes the PR's capped listing as the round's files and cannot tell which round changed it); a round whose compare lists fewer counts its own files, so a finding on one of them needs no marker; when the trees cannot be read the citation is refused as before. Not enforced for a seat shown only part of the change (it may block and say what it could not see) |
| Fixer | Answer a current changes-requested verdict | With push opt-in: one bounded push, then answers/review-request handoff; partial-view restrictions can limit it to answers only |
| Adjudicator (optional) | Rule after the changes-requested budget is exhausted | One ACCEPT / REJECT / RESPEC ruling; optional distinct account posts a comment and, with `adjudicator_approves`, the host's approval on an ACCEPT; no merge or push |
| Triage (optional) | Label allowlisted issues from a configured label set | Bounded labels and optional comment; defaults to reviewer login, never reader |
| Issue fixer (optional) | Fix a maintainer-labelled issue | Uses fixer profile/login; bounded issue branch/PR handoff or explanatory issue comment |
| Observer (optional, **not a seat**) | Deliver notices of already-made transitions | Delivery-only route, no agent, no PR lock, no model turn |

A basic PR loop does not create the initial code or PR for you. You or your coding workflow opens it under a fixer-allowlisted login. Issue fixing is a separate opt-in workflow that can open a PR.

## Event path: hook → route → gate → worker

1. A **repository hook** on GitHub sends `pull_request` events to the reviewer route or `pull_request_review` events to the fixer route. Issue automation adds an issues hook. With `ci_webhook` on, the fixer's hook also carries `check_suite`, so a finished CI run is acted on at once (#681). With `comment_webhook` on, the issues hook also carries `issue_comment`, so a maintainer's reply to the issue fixer wakes its next turn at once (#680). With `protection_webhook` on, the reviewer's hook also carries `branch_protection_rule` and `repository_ruleset`, so a change to the base's protection is checked at once (#683). Newly created hooks are paused unless explicitly armed.
2. A **gateway route** binds the webhook URL/secret, serving profile and gate script. The public origin belongs to your gateway; its profile-qualified URL is part of seat identity.
3. A **gate** reads live GitHub facts, checks eligibility and either holds/declines the event or queues an isolated turn.
4. A host **worker** claims the queued turn, rechecks the live PR, prepares an exact-head snapshot and launches the seat inside bubblewrap.
5. The seat accesses inference and writes through bounded host capabilities, not direct credentials/network.

Gates answer `[SILENT]` so Hermes does **not** launch a normal gateway agent for the PR. An ignored-script webhook response is therefore not proof of failure or success. Inspect `status`, `explain` or `trace`. An adjudicator route is a configuration switch for isolated adjudication; the legacy adjudicator gateway gate stays silent rather than running a credential-owning agent.

## One PR, start to finish

| Step | Event / decision | Result |
| --- | --- | --- |
| Open, reopen or mark ready | Eligible non-draft, same-repository PR, allowlisted author, configured base; current head unreviewed and under cap | Reviewer turn may queue |
| Run review | Worker and broker recheck the exact live head | Reviewer posts one real review; stale/closed work is cancelled rather than silently retargeted |
| Approve | Current-head approval | No fixer turn; you decide whether to merge |
| Request changes below cap | Current latest allowlisted changes-requested verdict | Default: held for you. With push opt-in: fixer turn may queue |
| Fix and hand off | Authorized fixer push followed by answers and explicit review request | Request frees handoff and may queue review of the new head |
| Push without requesting | `synchronize` alone | No new review; explicitly request the configured reviewer |
| Reach cap | Configured number of counted changes-requested verdicts | No additional fix; breach marker and optional isolated adjudicator turn |
| Rule | Adjudicator route configured and current situation still eligible | Record/report ACCEPT, REJECT or RESPEC; optional comment; human decides |
| Close or merge | Closure event and cleanup | Cancel/reconcile work and clean owned local artifacts; no automatic merge |

Explicit `review_requested` events must name the configured reviewer seat and come from an allowlisted fixer/reviewer sender, or from a loop maintainer (`maintainers`). A maintainer's request asks for a fresh review at the current head; unlike the fixer's own request, it is not a hand-back, so it never frees a fixer that still holds the PR (the review queues behind it). Anyone else's request is ignored. Without maintainers, toggling the PR to draft and back starts a review too (`ready_for_review`). Out-of-scope authors, fork PRs, draft PRs and wrong-base PRs do not qualify for the ordinary loop. Stacked PR/retarget handling has additional reconciliation rules; see [architecture](architecture.md), not assumptions based only on this simplified lifecycle.

### An example from this repository

[#1988](https://github.com/coe0718/diaktoros/pull/1988) shows the whole loop. Every commit in it was written by the fixer seat:

1. Issue [#1362](https://github.com/coe0718/diaktoros/issues/1362), a `P3` bug, is labelled `agent-fix`, which hands it to the fixer seat.
2. The fixer opens #1988 from a `diaktoros/issue-1362` branch. CI goes red on a file handle a test leaked; the fixer repairs CI before the reviewer spends a verdict, and says how in a comment.
3. The reviewer requests changes with numbered findings, each cited to a line in the diff. The fixer answers every finding and pushes a new head. That happens twice.
4. The third change request reaches the cap (3 of 3). The adjudicator checks each finding against the code at that head, rules **ACCEPT** because the one finding left is a gap in the review's evidence rather than a defect, approves the head and dismisses the overruled request.
5. The maintainer merges.

### What the reviewer could not check

An approval must not rest on a claim the reviewer could not check, so such a claim is a change
request too. But it names no defect: the author has nothing to fix, and the next review has the
same sandbox and the same limits. The reviewer tags that finding `[unchecked]` and says, on its
own line, what is missing and where it looked; the broker refuses one that leaves either out:

```text
F5 [unchecked]: src/scan.py:12: the real scan passes. Missing: the scanner's own run. Looked: /work, CI
```

When every finding a verdict leaves open is `[unchecked]`, the PR goes to the adjudicator at that
verdict, once per head (`by: unchecked`). No fix turn starts, and the PR isn't returned to its
author. This includes a `review_only` author's PR, whose other rulings are only on request. If GitHub
never delivers the verdict, the sweep or `unstick` sends it there. The ruling's brief lists each
claim with its tag, so a defect tagged that way is ruled on as a defect. It is not an approval:
only the ruling or a later APPROVE clears it. After the ruling the decision is a person's, on a
head that a base merge carries the verdict to as well. With no adjudicator the head is held for a
person, and `explain` gives the reason, at the verdict cap too. One defect among them, and the verdict goes to the author
or the fixer as usual; a later round moves a finding to or from the kind by tagging
its state line, `F5 [correctness]: open — …`.

### When the fixer disputes the review

A fixer turn may answer a changes-requested verdict with a **dispute** instead of a fix: it marks
every finding `not a defect` in its answers file and passes `--dispute` with its review request,
pushing nothing. The host publishes the answers, records the dispute in the ledger's `disputes`
table, and requests no review. Those findings read `disputed` in the report rather than `upheld`
or `overruled`.

### The fixer's status of each finding

With its answers, a fixer turn may give its own status of each finding it answers:
`request_review --answers-file F --findings "F1=fixed,F2=not-fixed,F3=disputed"` (#2795). The
broker refuses, before the request is spent, an id that is not a finding open at the head, a
status other than those three, and `--findings` without answers or on a `--decline`. The host adds
one line naming each status at the end of the answers comment and keeps the statuses per PR
(in the answers' own ledger row, written with them), with the head they answered. Answers
without `--findings` clear them. A CI-fix turn's and a conflict-resolution turn's answers answer
no finding: they leave the statuses as they were, and `--findings` is refused on them.

### A fix turn's note

A fix turn that runs out of steps before a fix is ready to push can keep its draft answers and
plan for the next fix turn: `note --body-file F` (#2789, at most 8 KiB). The host keeps it in the
ledger's `fixer_notes` table and shows the newest one to the next fix turn at the same head, as a
previous turn's unverified plan. A note is never posted, answers no finding and spends no write,
so a turn that leaves only a note still ends unpublished. Near its step cap, a fixer's nudge says
to push only finished, tested work and to leave a note otherwise. `hermes dk history --pr N` shows
each note.

A fix turn that reached that nudge and ended without a write (no push, no answers, no dispute)
is retried once, unless its turn budget killed it. A fix turn records which change request it
answered when it launches. The watchdog's sweep queues one more fix turn at the same head, keyed
`nudged:<review id>`, when all of these hold:

- the change request the turn answered is still the latest effective verdict at the head;
- no fixer turn is queued or running there;
- the fixer's daily turn cap has room.

The retry's claim and launch check that the change request it was queued for is still the latest
one there. The retry is told that the turn before it ran out of steps, and it sees that turn's
note. Like the fixer's nudge, it is told to push only finished, tested fixes.

A fix turn gets one re-run, whichever comes first:

- A turn that exits without calling the broker gets #144's re-run of the same row. The re-run
  is recorded when it is granted, so a re-run that fails before it launches (a read error, a
  policy hold) is still the re-run. The sweep then queues no retry after it, however it ends.
  An operator's retry (`hermes dk retry` or `unstick`) clears that record: the row gets the
  worker's usual retries again, and #144's re-run unless its last attempt also exited without
  calling the broker.
- Otherwise there is one retry per head.

Once that re-run's or that retry's model has answered, the attempt is its last: a non-zero exit
is not retried, and it does not wait out a held account (the hold still stands for other turns).
"Answered" means the proxy relayed a reply from the provider that was not an error, whether or
not the reply reported its token usage. A retry that ends without calling the broker is not run
again either. An attempt that never reached the model (staging, prefetch, a provider that never
answered) keeps the worker's usual retries.

A fix turn that ends without a write sends a `failed` notice (urgent) that says what comes next,
however it ended: the retry, or `hermes dk unstick --loop <loop> --pr N`, which re-arms the fix
turn. `unstick` covers a retry that ended the same way, a turn that was never nudged, was killed
by its budget or already had #144's re-run, and a retry that could not run.

### A head sent back before its review

With `bounce_before_review` on (the default; it needs unattended fixer pushes), the reviewer gate
does not queue the review of a head the fixer hands over (its review request) when the head is
plainly not ready (#2795). Instead it queues a **bounce** turn: a fixer turn at the same head,
keyed `bounce:<verdicts so far>:<n>`. It does this when either holds:

- before the first verdict, the PR's diff against its base changes code but no test file (a path
  `ci_fix.TEST_PATH` matches; docs count as neither). Later rounds are covered by the next rule;
- the fixer's last answers mark a finding `not-fixed`.

Only the PR author's own request is sent back. An opened, reopened or ready-for-review PR is
not: the fixer may still be working on it, and its review request comes once it is done. The
exception is an issue fix's PR: its fix was pushed before the PR was opened, so its `opened` is
its handoff (with an App reviewer, the only event it has). Another
fixer's request on the PR is not the author's handoff either: it is reviewed and frees no fixer
seat. A pending request the host delivers
itself (the watchdog's sweep, `unstick`) names the author as its sender only by stand-in, since
GitHub never said who asked. It counts as the author's handoff only when the fixer's own handoff
of that head is on record. The broker writes each one as pending before it sends the request,
confirms it once the request is made, and withdraws it if the request fails. A pending record
proves nothing: a request of another origin that the host recovers while the fixer's request is in
flight is not taken for it. The request's own event, which can arrive before the request returns,
spends the record even while it is pending. Only the fixer's own events spend it: a maintainer's
or another fixer's request at that head leaves it to the fixer's. An issue fix's is recorded
before its PR is opened. The record is kept by the head's repository and branch as well as the
head, since two PRs can point at the same commit, and a fork's branch can share a name with one in
the loop's repository: one PR's handoff proves nothing on another. It proves the next event at
that head only: once the gate has acted on it, or a review of that head has been submitted since,
it proves nothing. Otherwise the request is reviewed, never
sent back, and frees no fixer seat.

The bounce turn is told why and shown the open findings with its own statuses. It pushes the missing
work and requests the review again, which goes through the same check. If it finds nothing to
change, it posts its answers with nothing pushed. While a bounce turn at the head is queued, paced
or running, the gate queues no review of that head for any request, whoever sent it (only
`--reconsider` and a dispute go ahead): the head is with the fixer, and the bounce's end hands it to
the review. A ledger that cannot be read (locked, say) is not taken for "no bounce": the gate queues
nothing, and the watchdog's sweep neither delivers nor calls a stall, until it reads. An event the
gate sets aside this way, or for an open bounce, leaves the fixer's handoff record as it was, so the
sweep's later delivery of the request is still known as the fixer's. The gate acts on the handoff
(spends the record, frees the fixer's seat) only once the whole decision has been read, the fixer's
statuses included; a read that fails partway decides nothing. A request the sweep delivers is
recorded as owed a decision before it is sent, and the gate clears that record only when it answers
the request: not when it sets the request aside for a ledger it cannot read, nor when it crashes or
the clearing fails. A request still owed is delivered again by the next sweep that reads the ledger.
A bounce spends no verdict and counts against the fixer's daily cap. At most two happen per verdict.
After that, and at a head whose bounce turn has ended, the review runs as before. A bounce turn that
ends without a push (done, failed or cancelled, or a claim whose read failed for good) hands its
head to the reviewer gate itself. If that hand-off does not get through, the watchdog's next sweep
delivers the head's pending review request, as it does any request the gate never saw. It does so
even when the sweep had already delivered that request before the bounce: each bounce that ends at
the head is owed one more delivery.

A maintainer's review request, a `review --reconsider` and a dispute are never sent back. While a
bounce is open:

- `explain` says the head "was sent back to the fixer before its review (a bounce; no verdict
  spent)" and names the fixer turn as the bounce turn;
- `ready` says "not approved at head …: sent back to the fixer before its review", with that
  turn's state;
- the watchdog neither delivers the head's review request nor calls the head a stall.

The watchdog does not call the head a stall. With an adjudicator route it hands the head to a
ruling (`escalated: the fixer disputed the review …`, `by: dispute`); without one, the notice
names the operator's choices: dismiss the review and ask for a fresh one, `escalate`, or merge on
the evidence. A maintainer's review request after a dispute still gets one fresh review at that
head. A dispute alone is not a false positive; only a ruling decides.

### Findings across rounds

The reviewer numbers each blocking finding, one per line in the review body:

```
F1: src/a.py:12: the retry loop never resets the counter
F2: tests/test_a.py: missing: no test covers the reset
```

A later round states what became of each open finding instead of restating it:

```
F1: fixed
F2: open — still no test
F3: missed earlier: src/b.py:40: the same leak here
```

The broker enforces these rules before it spends the review write (#475):

- From the second review on, every finding still open must be given `fixed`, `open` or
  `withdrawn`. Leaving one out refuses the review. In the review of a ruled round's head
  (#2793), a finding outside the round's scope that still stands may be given `deferred #N`
  instead, where #N is an issue filed from the PR (one issue may carry several). Only when
  filing can give no number (the review reached its issue limit, or one of its own filings has
  an unknown outcome) is a bare `deferred` accepted. A finding an earlier review already filed,
  whose outcome is unknown, can't be filed again; the broker names that filing's title, and the
  review gives `deferred "<title>"`. Anywhere else `deferred` is refused.
- At a later head, a new finding must cite a file changed in that round (the host compares the
  previous head with this one), or say `missed earlier`; the report counts those against the
  reviewer. GitHub cuts a compare's file list at 300 files without saying so, so a list that
  reaches 300 is not trusted: the PR's files against base count as changed that round, up to
  GitHub's own limit of 3,000 files in a PR's file listing (a PR past it lists only its first
  3,000, so a new finding citing a file beyond them is refused too). A file the round
  reverted to base is not among them, so a new finding citing it is still refused (it can
  say `missed earlier`).
- An `APPROVE` is refused while any finding is open (not `fixed`/`withdrawn`/`deferred`) and while the
  review raises a new one. Mark them fixed or withdrawn, or request changes.
- A finding that was **answered** since the review that last stated it cannot be restated as a
  bare `F1: open` (#703). An answer is a fixer-answers comment on the PR that names the finding
  (`F<n>`), or any comment by a loop maintainer (`maintainers`) on the PR or on an issue
  it closes, posted after that review. The reviewer's prompt lists each answered finding with
  the answer quoted as data. The line must carry a reason (`F1: open — <why the answer does not
  hold>`) that is not the finding's previous text again, or the finding is withdrawn
  (`F1: withdrawn — <reason>`); otherwise the review is refused, naming the finding and the
  answer, and the seat resubmits in the same turn. An unanswered finding can still be restated
  bare. The broker cannot judge whether a reason really addresses the answer, only that there is
  one and that it is new. A finding recorded before the host kept the time
  of each statement (`stated_at`) is compared from the submission time of the reviewer's
  newest review on the PR (which stated every open finding); if the reviews cannot be read,
  from the time it was first raised, which can count an older comment as an answer once but
  never misses a real one; a finding with neither time is not counted as answered. GitHub
  stamps comments to the second, so a comment in the same second as the statement counts as
  later. A reason that holds the previous text (however short) plus a path or fewer
  than four new words is still a copy. The check cannot see a maintainer comment beyond the
  newest 20 of a thread. When GitHub's comments cannot be read, a
  review that keeps a finding open is refused as a read failure (retry shortly); a review
  that keeps none open reads nothing. The host's clock stamps the statement and GitHub's the
  comment, so a skew of seconds can place a comment on the wrong side.
- A state for an id that was never recorded is refused, as is restating a known id as a new
  finding or repeating an id within one review.

A blocking finding's citation (#476) is `path:12`, `path:12-20` or `path#L12` inside the PR's
diff, and the path must match as a whole token (`a.py` does not match `data.py`). For a missing
test or docs update, name a changed file and say `missing` (or `absent`, `not tested`,
`undocumented`). Naming a failed or missing required check also counts, because CI is the
evidence. A REQUEST_CHANGES with no numbered finding, or with one outside the diff, is refused:
anything outside the diff is an issue to file, not a block. A seat shown only part of the change
is exempt from the citation check and may block while saying what it could not see.

### When a finding stays open fix after fix

A fix answers a finding, and the next review keeps the same finding open with a narrower case. Each
case is real, but nobody asks whether the one that is left matters. So when a verdict states a
finding still open after `finding_fix_cap` fixes (default 2, `0` = off), the PR goes to the
adjudicator at that verdict (`by: repeat`) instead of back to the fixer or the author, a
`review_only` author's PR included. If GitHub never delivers the verdict, the sweep or `unstick`
sends it there. The ruling's brief has the finding's text from every round, with
any output it shows (a line in a code block never counts as a finding of its own), and
asks one thing: does the case that is left block the PR, should it be filed as an issue, or can it
be dropped?

- **It blocks:** a `REJECT`. On a fixer's PR an unfinished-work `REJECT` queues the next fix round
  with the ruling's list ([a ruled round](configuration.md#write-policy-and-attribution), but an
  ordinary one: no extra verdict, and it can happen again). A `review_only` author pushes the fix.
- **It can wait, or doesn't matter:** an `ACCEPT`, with an issue asked for where
  `adjudicator_file_issues` is on.
- **No adjudicator:** the head is held for a person, and `explain` says how many fixes the finding
  has been open for.

The count is per finding ID, over verdicts at different heads: a second review of the same head adds
nothing. It starts again when a finding that was closed is raised again, and after a ruling asked
for this way. At the verdict cap it is asked for with this reason too, and an unfinished-work `REJECT`
there grants what it does at any spent cap: the one extra round.

### PRs that close an issue: the Requirements check

When a PR closes an issue, the host gives the reviewer and the
fixer the closing issues' title and body, plus the loop maintainers' comments, as data. The
closing issues are GitHub's own list (`closingIssuesReferences`, one GraphQL query as the reader,
the first ten), so an issue linked in the "Development" sidebar counts (#2310), followed by the
closing references in the body: `Fixes #N` (or `Closes`/`Resolves`), `Fixes owner/repo#N` or
`Fixes https://github.com/owner/repo/issues/N`, for this repository only; another repository's
issue is never one. When the query fails, or GitHub lists nothing (it lists only a PR into the
default branch), the body alone decides. The fixer gate's cycle check (#754: a blocking finding
that names an issue the PR closes goes to a ruling, not a fix round) counts the same issues: it
sends that query only when a blocking finding names a number the body and the branch don't
already make the PR's own, and with no answer the body alone decides there too. Bounds:
at most three issues; title 256 bytes and body 8,000 bytes; the 20 newest maintainer comments,
4,000 bytes each and 16 KiB in total. Anyone else's comment is not shown. Maintainers' comments
on the PR itself are read too, so a deferral can live there (#666). Those PR comments, with the
same bounds, reach both seats even on a PR that closes no issue (#2311); strangers' comments
still do not.

Every other issue or pull request the PR names by number (`deferred to #N`, `Follow-up to #N`,
any `#N` in its description or in any maintainer's comment on it, including those older than
the 20 shown) is shown too, under "Referenced
issues", with its live state alone (#1783): whether it is an issue or a pull request; open, closed
with GitHub's reason, or merged; and its title and labels, quoted. Its body is not shown, unless
an issue the PR closes names it too. The seats
have no network, so without this a reviewer could only list such a state as not verified. A
`deferred to #N` that names anything but an open issue is flagged. An issue the host can't read is
said to be unknown, never taken as open, and when the PR's comments can't be read the section says
so, so an issue named only there is known to be missing. Bounds: the first ten numbers, one reader call each (the
reader's ETag cache makes a repeat free); the rest are counted. This applies whether or not the PR
closes an issue; `owner/repo#N` (another repository) is not read.

An issue named by an issue the PR closes, in its body or in a maintainer's comment on it, is listed
there as well, and its own text follows the list (#3397): a requirement can be about what that issue
says, such as "#2857's remaining items are closed or moved". The text is its author's words, quoted
line by line as data. A pull request named that way shows its state alone. Bounds, apart from the ten
above: the first ten numbers, 16 KiB of text each and 32 KiB in total; a text that is cut or left out
says so.

A review of such a PR must contain a `Requirements` section with one line per requirement, each
marked. The section starts at a line that is the heading alone (`## Requirements`,
`**Requirements:**`) or the heading with a note after it (`## Requirements (all met)`,
`## Requirements — met`, `Requirements: met`); a sentence that merely starts with the word is
not one. Each requirement is marked:

- `met`, with the evidence;
- `not met` — a blocking finding (number it `F<n>`) and therefore REQUEST_CHANGES;
- `deferred to #N`, where `#N` is an existing issue other than the ones this PR closes.
- `manual`, only for an item under a closing issue's `Manual checks` heading (#3065). It is the
  whole answer after the item's colon, `- Check layout: manual`, with the item's own text before
  it; the word inside a sentence is not a status.

**Manual checks.** Some checks only a person can make, such as a layout on a phone, a page with
JavaScript off or a keyboard pass in a browser. An issue lists those under a heading of their own,
`## Manual checks`, apart from its acceptance checks. They are the maintainer's to do before
merging. The reviewer answers each `manual`, lists it under `Not verified:` and never blocks on
it. The issue fixer and the fix rounds answer them the same way and never claim them done. The
heading is the words alone (`## Manual checks`, `**Manual checks:**`), or the words with a short
note in parentheses or after a dash (`## Manual checks (by hand)`, `## Manual checks (mobile (iOS))`,
`## Manual checks — iOS #1`). A note that is, as a whole, one of none, none needed, none required,
n/a, nothing, not needed or not required (case and a closing `.` or `!` aside: `(none)`, `— Not
needed.`) makes it no such heading, and so does any other wording (`## Manual checks not
required`). Any other note keeps it the section, `(no browser automation)` or `(no checks)` alike:
its items alone say what is the maintainer's, and a section with no checks lists none (#3139). The broker reads the
top-level items under the closing issues' `Manual checks` headings and refuses `manual` when there
are none, when more requirements carry it than those sections hold, or when the requirement's text
is not one of those items word for word (case, spacing, punctuation and markup aside), each item
answering once. An item wrapped onto the next line is read whole. Status words in an item's own
text (`Check the page is not met with an error`, or an item ending `: not met`) are its words, not
an answer.
Every other requirement stays the PR's to meet. When a CI check can show the thing instead, such
as the `browser` job (#3064), the item belongs with the acceptance checks, not under
`Manual checks`. The issue template (`.github/ISSUE_TEMPLATE/change.md`) carries the section.

Write each requirement as a Markdown list item. Evidence can go in nested items, fenced or
indented code, or code spans. Raw HTML (a tag, a CDATA section, a declaration, a processing
instruction or an HTML block outside code) is not read, so an APPROVE that contains any is refused
(#2636). In other verdicts nothing from the first raw HTML on is read, since an element left open
runs on into later lines: no status after it counts. An HTML comment is hidden text and is fine.

The broker refuses a review with no Requirements section, one with no status at all, a deferral
to a missing issue or to one of the issues the PR closes, a `manual` answer the
closing issues' `Manual checks` don't cover, an APPROVE containing `not met`, an
APPROVE with an unmarked top-level item, and an APPROVE whose section holds raw HTML. A PR that
closes no issue is unaffected.

### Verdict budget, not a timer

`cap` defaults to 3 and must be at least 2. The gate counts **CHANGES_REQUESTED** reviews by allowlisted reviewers from GitHub history. Approvals end the relevant situation; a comment neither counts nor wakes the fixer. With cap 3, the ordinary path permits three changes-requested verdicts and at most two intervening fixes. The third escalates instead of buying a third fix. A new commit does not erase the accumulated review budget.

An approval belongs to the head it was given at, with one exception (#1785, `update_behind`, off by default). When a loop PR that was ready to merge falls behind its base and the host merges the base in, the approval carries over to the merged head only under an exact tree identity: the base's new commits touch no path the PR changed, and the merged tree is the base's with the PR's diff applied. The carry-over is recorded with both heads, so the reviewer gate, `ready`, the merge check, `explain` and the shadow all read the same fact, and CI must still pass at the new head. A merge that touches a file the PR changed is reviewed as usual. The adjudicator's approval on its ACCEPT ruling (#905) carries the same way, once its approval and the dismissal of the change request it overruled are both settled; until then the host doesn't merge (#2364). GitHub moves that approval to the merged head, while the ruling stays at the old one; the carry record links the two, so the approval still counts there (#2402), unless the reviewer or the adjudicator left a verdict at an old head after it: a change request stays where it was submitted, and still supersedes the approval.

Reviewer findings are graded P0–P3 and classified as blocking or issue-tier. Blocking findings request changes; the reviewer files nonblocking ones as issues itself (#247), and with `adjudicator_file_issues` the adjudicator's ruling does too (#1864). An adjudicator ruling is not a GitHub approval or a merge instruction enforced by the plugin.

## The switches

| Switch | Purpose | When absent/off |
| --- | --- | --- |
| Loop config and routes | Bind repository, allowlists, profiles and gates | No valid installed event path |
| Private runtime file | Provide working Hermes/venv/Python paths (and a Rust toolchain: optional on Linux, required on macOS) | Eligible work is held with its reason |
| Active matching repo hooks | Deliver events and authorize armed queue draining | Paused loop does not drain or report ordinary stalls; unknown hook state is not treated as armed |
| Unattended fixer-push policy | Explicit per-loop host authorization to publish fixes | Changes-requested work is held for operator decision |
| Watchdog schedule | Poll for stalls, drain eligible work, retry safe failures, repair owned routes | No scheduled sweep; events/manual operations must drive eligible work |
| Adjudicator route | Enable isolated ruling at the cap | Marker and human decision only |
| Observer route | Send transition notices to a configured chat | No notification feed; not a blocker for turns |
| Triage / issue-fix settings | Allow issue labeling or maintainer-triggered fixing | No issue automation; issue fixing also needs unattended-push authorization |

Setup writes runtime paths and can install paused hooks, but does not enable issue automation or fixer pushes. It turns adjudication on only when you name an adjudicator profile. The [getting-started guide](getting-started.md) explains the checks before arming.

```bash
hermes dk fixer-push --loop ID --enable --acknowledge-pr-race
hermes dk arm --loop ID --pause
```

`--loop ID` selects one loop. `--enable` opts into unattended fixer publication; `--acknowledge-pr-race` explicitly acknowledges non-atomic GitHub metadata checks. The second command's `--pause` deactivates matching existing repo hooks; add the mapped `--admin-token "<admin-login>"` if reader lacks hook write. These switches do not undo a completed write. Read [security](security.md) before enabling publication.

## Capacity, time and recovery

- **One PR, one seat:** reviewer/fixer activity is serialized per PR even when other PRs run in parallel. The handoff—not a model's assertion—releases the next role.
- **Per-seat concurrency:** each seat has its own slots. Above one, a local clone is required unless the isolated worker's runtime file exists; every turn still gets an independent exact-head export, not a shared working checkout.
- **Turn budget:** default 900 seconds, builds/tests included; valid range 60–14400. The agent is asked to wrap up at 80%; the sandbox is terminated shortly after the limit. Budget-exhausted work is not automatically retried unchanged.
- **Run ledger:** shared SQLite state deduplicates turns, tracks leases/capacity and records writes. Failed pre-write turns can retry after 2, 4 and 8 minutes (four total attempts); a shadow turn gets one attempt and is not retried automatically. A lost worker or ambiguous write can become `uncertain`; it is not automatically replayed.
- **Pacing:** provider usage-window holds and optional daily turn caps limit starts without treating every quota wait as a spent retry. Profiles alone do not isolate provider quota.
- **Watchdog:** one shared cron job reads GitHub, reports stalls, drains eligible work, repairs owned routes and warns about reader-token expiry when GitHub supplies it. It uses no model; it is not purely read-only.

[Operations](operations.md) covers reconciliation, raising budgets, retry/drain and pacing. Do not treat a queued run, webhook 200 or agent summary as proof of a completed external write.

## Trust boundary and limits

The agent sees the staged checkout/diff, disposable environment and capability sockets, not PAT files, profile auth stores or a model key. Direct network access is unavailable. Trusted dependency prefetch can provide pinned Rust, npm and Python dependencies; this is not general Internet access for arbitrary package installation. Sandbox visibility is bounded, not simply a promise that the agent will behave.

The host broker constrains operations, principals, paths and live-head authorization. Sensitive changes such as `.github/`, `.gitmodules`, `.gitattributes` and `CODEOWNERS` are blocked by push policy. A ref lease rejects concurrent branch movement, **but cannot atomically enforce PR state**. A PR can close, become draft or retarget after the last API read and before Git updates the ref. Readback may detect a problem without undoing the published commit.

A reviewer can still post a wrong verdict, and an authorized fixer can still publish a bad bounded change. Kernel/bubblewrap escapes and trusted-host plugin compromise are outside the credentialless-turn guarantee. The plugin never supplies a merge capability. [Security](security.md) is the detailed authority for the boundary.

## Where things live

Paths below assume `HERMES_HOME=~/.hermes`; configuration describes supported overrides. Angle brackets in paths are placeholders, not literal names.

| Data | Location / ownership |
| --- | --- |
| Loop config | `~/.hermes/diaktoros.d/<id>.json`; one repository's explicit settings |
| Gateway registry | `~/.hermes/webhook_subscriptions.json`; shared with other plugins |
| Runtime | `~/.hermes/diaktoros-runtime.json`; private host directories, not the basic model selection |
| Per-loop state | `~/.hermes/state/diaktoros/<id>/`; queues, locks, markers, audits, route intent, artifacts |
| Run ledger | `~/.hermes/state/diaktoros-runs.sqlite`; shared isolated-run state |
| Credentials | Private absolute PAT files, conventionally `~/.hermes/keys/<login>-pat`, or GitHub App private keys (mode 600); host only |
| Serving-profile scripts | Gate shims in the corresponding profile's `scripts/` directory |
| Watchdog shim | `~/.hermes/scripts/diaktoros-watchdog.py`; shared cron entry calls it |

Use `status` and `explain` instead of editing state/ledger files. `doctor` checks installation; `selftest --no-model` verifies runtime/sandbox and actual GitHub identities without inference. Neither an offline suite nor a no-model selftest proves a real provider turn succeeded.

## Continue

[Accounts](accounts.md) → [Getting started](getting-started.md) → [Operations](operations.md). For exact flags use [commands](commands.md); for a symptom use [troubleshooting](troubleshooting.md); for every page use the [documentation map](README.md).
