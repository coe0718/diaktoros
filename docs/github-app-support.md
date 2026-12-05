# GitHub App support

[Documentation map](README.md) · [Getting started with GitHub Apps](github-apps.md) · [Accounts](accounts.md)

What three GitHub App identities (reader, reviewer, fixer) can actually do on GitHub, observed on
2026-10-21 against a throwaway repository in the M0 feasibility spike (#1164). This evidence
shaped the App mode built in #1163, and the sections below record how each finding was answered.
To set a loop up with Apps, see [Getting started with GitHub Apps](github-apps.md).

## How it was measured

- A throwaway public repository with `main` protected (one required approval, stale approvals
  dismissed) and a second branch protected with no required approvals.
- Three GitHub Apps registered by hand, each installed on that repository only, each with its
  webhook active. Their webhook URL pointed at an address that refuses deliveries: GitHub still
  records every delivery, and the harness reads them back through each App's
  `GET /app/hook/deliveries` API, so no receiver was needed.
- Permissions: reader — contents, pull requests, checks, commit statuses and issues, all read
  (a live loop's reader also needs Webhooks: Read and Administration: Read, #1241; the full
  table is in [Accounts](accounts.md));
  reviewer — contents read, pull requests and issues read and write (and checks write, for 9);
  fixer — contents, pull requests and issues read and write. Both writers need issues: the
  reviewer files issues and labels for triage; the fixer comments on issues it fixes.
- [`tools/github_app_spike.py`](../tools/github_app_spike.py) repeats most of the observations
  below on fresh branches and prints one JSON line per step. The results below are from the
  hand-run measurement of 2026-10-21 (and the later runs noted in each section); the harness
  as it now stands, with the person-token, label, reopen and re-check steps, has not been run
  against GitHub. It sets up none of the repository, the branch protection or the Apps (an App
  has no Administration permission). What it does and does not repeat:
  - Row 6 needs a person's token (a personal access token with write access to the repository)
    in the variable named by `--person-token-env` (default `SPIKE_PERSON_TOKEN`): the harness
    opens a PR as that person, has the reviewer App approve it, commits to the branch as that
    person (contents API), and prints `reviewDecision`, `mergeStateStatus` and the App's reviews
    again. The person's `git push` is not repeated: only the commit through the contents API is.
    Without the token the `stale_approval` step prints `skipped` and row 6 is not reproduced.
    The same re-check is printed after the fixer's own `git push` (`git_push`). After the App's
    approval and after each push or commit it waits 6 seconds and asks again while GitHub still
    answers `UNKNOWN` (at most 5 asks); if it is still unsettled the printed value says so.
  - A request the run cannot go on without (an App's identity, the `main` ref, creating a branch,
    reading or committing `app.py`, opening a PR, reading a commit) that is refused or answers
    without the field the next step needs ends the run: the last JSON line is
    `{"step": ..., "status": ..., "error": ...}` (the step is `identity`, `branch`, `put_file`,
    `open_pr`, `fixer_pr`, `git_push` or `reviewer_permissions`) and the exit code is 1. The error
    is GitHub's `message` (or a text answer) and nothing else of the body, cut to 240 characters.
    Before it is printed, anything shaped like a credential (a `ghp_`/`ghs_`/`github_pat_` token,
    an `Authorization` header value or a `Bearer` value of any length, a `token` value that has a
    digit or is 20 or more characters, a bare `Basic` value that decodes as base64 to something
    holding a `:` (a `user:password`, however short) or that has a digit, `+`, `/` or `=`, a
    capital after its first letter or is 20 or more characters, an App JWT, a private key) and
    every token this run holds, the person's included, is replaced by `[REDACTED]`. "Basic" followed
    by most ordinary words ("Basic authentication failed") is kept, but not by every one: a
    lower-case word that happens to decode as base64 to bytes holding a `:` ("Basic chorizo") is
    cut too, the price of catching a short credential (#2523). A credential
    GitHub echoes in some other shape
    that this run does not hold would not be recognised: the log is still a spike's, read before
    it is shared. The review, reviewer-request and check-run steps are
    not covered by this: they still print the status they got, and a refused review or check run
    can still end the run with a traceback.
  - Row 3 is repeated only for the App bot (both login forms, `request_reviewer`). The human
    reviewer request, and the remove and re-request of it, are **not** repeated: by hand only.
  - Rows 9a, 9b, 9c, 9e, 9f and 9g run only with `--check-branch BRANCH`, naming a branch
    that is protected by hand to require `diaktoros/review` with no approvals (step
    `required_check`); every other step opens its PRs against `main`. Rows 9d (a person's
    competing commit status), 9h and 9i (an administrator's merge with *include administrators*
    on and off) are **not** repeated: they need a person's status and an administrator's merge,
    and the harness does not change the protection. Measure them by hand.
  - Rows 1, 3 and 5 rest on the webhook deliveries each App recorded (the `deliveries`,
    `deliveries_after_reviewer_requests` and `review_deliveries` steps). Each of those lines
    carries `read_status`, the HTTP status of `GET /app/hook/deliveries`. When it is not 200 the
    list field (`since_start` or `reader`) is `null`, not `[]`: an unread list is not "no event
    was sent", and a `null` list proves nothing about rows 3 and 5. Each event also carries
    `detail_status`, the status of the read of its own payload; when it is not 200 every payload
    field (`sender`, `review_state`, `review_commit`, `installation` and the rest) is `null`
    because it was not read.
  - The permission probes in "The reviewer App's permissions are wider than its seat" (contents
    push, merge, title edit, adding a label, close and then reopen) are the `reviewer_permissions`
    step.

## Results

| # | Question | Observed | Consequence for App mode |
| --- | --- | --- | --- |
| 1 | Do the fixer App's PR and pushes send webhooks? | **Yes.** `pull_request` `opened` and `synchronize`, and `push`, with `sender` = `<fixer-slug>[bot]`, `type: Bot`. | The reviewer's trigger exists: a fixer push is a `synchronize`. |
| 2 | Can the reviewer App submit real reviews at an exact commit? | **Yes.** `REQUEST_CHANGES` with an inline comment and `APPROVE`, both at the requested `commit_id`, by `<reviewer-slug>[bot]`, `type: Bot`. The `pull_request_review` `submitted` payload carries `review.state`, `review.user` (login, `type: Bot`, numeric id), `review.commit_id` and `installation`. | Verdicts and the fixer's trigger work as today. |
| 3 | Can an App bot be requested as a reviewer? | **No, silently.** `POST …/requested_reviewers` with `<reviewer-slug>[bot]` or `<reviewer-slug>` answers **201**, but `requested_reviewers` stays empty and no `review_requested` event is sent. A human reviewer on the same PR is requested normally, and DELETE then POST fires `review_request_removed` and `review_requested`. | App mode must not use review requests at all: the 201 would read as success. The host delivers the fixer's request to the reviewer gate itself (#1203); `hermes dk review` asks by hand. |
| 4 | Does an App's review count for branch protection? | **No, either way.** After the App's `APPROVE` the PR stays `reviewDecision: REVIEW_REQUIRED`, `mergeStateStatus: BLOCKED`. Its `REQUEST_CHANGES` is not counted either. | GitHub will not block a merge on the reviewer's verdict, nor allow one on its approval. The block comes from the required `diaktoros/review` check instead, pinned to the reviewer App (9; posted since #1163 M2b, required with `hermes dk protect`). The merge stays a person's. |
| 5 | Does each App's webhook see the other Apps' activity? | **Yes, all of it.** With all three webhooks active, each recorded the same deliveries, so every event arrives three times. | One designated App receives events; the others keep their webhooks off. |
| 6 | The reviewer App on a person's PR, and a push after its approval | The App's approval on a person's PR is accepted. After the person pushes, GitHub does **not** dismiss the App's approval, even with stale-approval dismissal on: it stays `APPROVED` at the old commit. | Fine for Diaktoros, which counts only a verdict at the exact head; never rely on GitHub dismissing it. |
| 7 | How are the fixer App's commits attributed? | Through the contents API: author `<fixer-slug>[bot]` `<<bot-id>+<fixer-slug>[bot]@users.noreply.github.com>`, committer GitHub, **verified** (GitHub signs them). Through `git push` over HTTPS (`x-access-token` user, the token via `GIT_ASKPASS`): the commit links to `<fixer-slug>[bot]` when that noreply address is the author, but is **unsigned**. | The fixer's git identity is the bot's noreply address. Signed commits would need the API path or a signing key. |
| 8 | What does an installation token look like? | `ghs_` prefix, **390 characters**, valid one hour, scoped to the repositories and permissions it was minted for. | Treat tokens as opaque strings; never assume a length. Mint on the host per write, not per turn. |

### The reviewer App's permissions are wider than its seat

With `Pull requests: write` and `Contents: read`, the reviewer App was refused a contents push
(403) and a merge (403), but it **could** edit the PR's title, add labels, and close and reopen
the PR (200). GitHub permissions cannot express "reviews only", so in App mode, as today, the
host broker decides which operations each seat may perform, and no App credential or token
enters a seat's sandbox.

## A merge gate that GitHub does enforce: a required check

App reviews don't count for branch protection (4). A **check run** posted by the reviewer App
does, when the branch requires it. Measured on a base branch that requires the check
`diaktoros/review` **pinned to the reviewer App's id** (and no approvals), with the reviewer App
given `Checks: write` (harness `--check-branch`):

| # | State of `diaktoros/review` at the PR head | Merge state |
| --- | --- | --- |
| 9a | none yet | `BLOCKED` |
| 9b | `in_progress` (pending) | `BLOCKED` |
| 9c | `failure` | `BLOCKED` |
| 9d | `failure`, plus a person's commit **status** of the same name set to `success` | `BLOCKED`: the pin to the App ignores it |
| 9e | the fixer App tries to create the check (no `Checks` permission) | refused, 403; still `BLOCKED` |
| 9f | `success` | `CLEAN` |
| 9g | a new push after `success` | `BLOCKED`: the check belongs to the old commit |
| 9h | the repository admin merges while the check is missing, with *include administrators* on | refused: "Required status check "diaktoros/review" is expected." |
| 9i | the same with *include administrators* off | merged: admins can bypass |

So a check that follows the loop's own merge gate (pending while a review or the shadow is out,
failure on blocking changes, a shadow hold or a REJECT ruling, success only when approved at this
exact head with nothing holding it) gives back a block the merge button honours, and a stricter
one than the review alone: it covers everything `ready` knows and resets on every new head. With
*include administrators* on, no one can click past it. It works in PAT mode as well (#753 already
proposes posting turn state as a commit status).

**As built (#1163 M2b):** the host posts this check with the reviewer App, on by default
(`merge_check: auto`). It is posted as pending the moment a review is queued for a head, then written after every verdict, shadow review and ruling, and on every
watchdog sweep, only when the head, state or summary changes; the summary lists what holds the
head. GitHub's own `blocked` is not counted while the PR's own base (a stacked PR's parent
branch, not the loop's base) requires the check (GitHub reports
`blocked` *because* the check is not green); on a base read as not requiring it, `blocked` is
another rule and keeps the check pending (#1227). A base whose protection could not be fully read,
or a PR whose base ref is missing from GitHub's answer, is taken as requiring the check. A required
check that has not reported for 15 minutes after the
head was seen (or, for a head already open when the loop was armed, since arming) counts as a
failure, not a wait. Don't list `diaktoros/review` in `required_checks`: the loop never reads its
own check as CI, so `required_checks` refuses it. An escalated head with no adjudicator route is a
failure (a person decides). A PAT loop can opt in with `merge_check: on` and gets a commit
status, which branch protection cannot pin to one identity. To make it the block, run
`hermes dk protect --loop ID --admin-token LOGIN` (#1163 M2c): it adds a ruleset of the loop's
own that requires `diaktoros/review`, pinned to the reviewer App, with no bypass. `doctor`'s
`merge-check` line says whether the base requires the check and from which App, and flags a base
that still requires approvals (an App's never count, so each PR would need a person's), and one
that requires the check while the loop does not post it, or from an App that is not the reviewer (a PAT reviewer's commit status never satisfies a pinned check): every PR would stay blocked. A base it could only half read is never reported as verified. For a loop that does not post the check, a half-read base is silent unless the half that answered requires other status checks: then `merge-check` is ⚠️, since the unread half (usually classic protection, which needs admin access to read) may require `diaktoros/review` too. A half-read base whose readable half requires no checks stays silent, so a requirement in the unread half goes unreported there; give the reader admin access to read classic branch protection (a PAT reader: classic `repo` on an admin account; an App reader: **Administration: Read**), or check repo settings → rules by hand.

## An App as the hook admin (#1196)

Measured on the same repository (2026-10-25) with the reader App given **Webhooks: Read and
write** and **Administration: Read and write**, through the plugin's own App-token path:

| Operation, as the App | Answer |
| --- | --- |
| create a repository hook (inactive) / read it / activate / pause / delete | 201 / 200 / 200 / 200 / 204 |
| create a ruleset / update it / delete it | 201 / 200 / 204 |
| read the base's classic branch protection | 200 |
| `hermes dk arm --admin-token <app>[bot]` on hooks a PAT created | pinged (signature accepted), read back active |
| `hermes dk protect --admin-token <app>[bot]` | updated the loop's ruleset |

So an App can be `--admin-token` everywhere a PAT can (`init --hooks`, `arm`, `uninstall`,
`triage`, `trace`, `protect`), and a loop needs no PAT at all for its hooks or its merge check.

## Events through the App's own webhook (#1239)

A loop with `ingress: app-webhook` takes its events from one App's webhook instead of repo hooks,
so it needs no PAT at all. The Hermes gateway runs a route's script with the payload only (not
the event name), so the App's route runs `gate_app.py`, which reads the event from the payload's
shape and runs that loop's own gate in the same process, under the gate's own name. One App's
webhook has one URL for every repository it is installed on, so its route is shared by every loop
it delivers for, and every one of those loops must name the same `--host`: writing the route is
refused while another loop on it names a different host or none at all. GitHub cannot pause an
App's webhook for one repository: pausing such a loop is a flag the gate reads. `hermes dk app-webhook --set` writes the URL and secret onto the App.
`doctor`'s `app-webhook` line reads that webhook with the App's own key, and `arm` refuses
"armed" until it posts to the route with every event the loop needs (`init` names the step).

An existing loop moves over with `hermes dk set --ingress app-webhook --ingress-app <app>[bot]`,
which installs the App's route, then `app-webhook --set`. Its repo hooks are not deleted for you:
until you delete them, a gate the gateway runs straight from one of them drops the delivery
(only the App's dispatcher, `hermes dk review` and a watchdog re-drive reach an App loop's
gates), so nothing runs twice and `arm --pause` holds. A gate whose process has no script file
as `__main__` (an embedded interpreter, `python -c`) cannot tell how it was woken, so it drops
the delivery too (#1289). `doctor`'s `hooks` line names each
leftover hook by id.

## Recommendation: go, with a host-delivered handoff

The core loop works with App identities: PRs, pushes, exact-commit reviews and their webhooks all
behave as Diaktoros needs. The two native features that do not work for Apps are not ones the
loop depends on for safety:

- **Reviewer requests (3):** never sent for an App reviewer; the host delivers the fixer's
  request to the reviewer gate itself (#1203), the watchdog's sweep backstops it, and
  `hermes dk review` asks by hand. `explain` reads that handoff as the pending request (#1213)
  once the reviewer's gateway acknowledged it: `review_kick.kick` records the head in the
  loop's `review-handoffs.json` after a 2xx (every acknowledged head of the PR, the 16 most
  recently *requested*, so late acknowledgements for older heads never erase the current one's,
  #1946; the watchdog's sweep sets a PR's entry aside, in `review-handoffs-closed.json`, once
  the PR is missing from its open-PR listing *and* a fresh read of that PR says it is closed,
  and the entry did not change in between, so a PR reopened after the listing keeps its entry;
  a failed read keeps it too, and at most 20 such reads are made per sweep, each sweep starting
  after the last PR the one before it read, so entries whose reads keep failing cannot starve
  later ones, #2663; a set-aside entry still counts for `explain`, beside any handoff recorded
  for the PR since, comes back when a later sweep lists or reads the PR open, and goes for good
  on a second closed read; an entry is moved only once its new file was written, #2664), whether
  the
  fixer's `request_review`, the sweep or
  `hermes dk continue` delivered it, and the request stays pending until a verdict lands at that
  head. A request the broker audited but could not deliver is not counted, so `explain` keeps
  saying no request exists until a retry lands. A `hermes dk review`, the watchdog's queue
  drain and an issue fix's first handoff (its `opened` wakes the gate) do not go through that
  path, so `explain` does not show those as a pending request.
- **Branch protection (4):** GitHub neither counts nor enforces the App's reviews, but it does
  enforce a required check pinned to the reviewer App (9). App mode posts `diaktoros/review`
  from the loop's merge gate (#1163 M2b, the `merge_check` setting); `hermes dk protect` (or
  setup's step 5) requires it, pinned to the reviewer App, and `doctor` checks it (M2c).

Also carried into #1163: one designated App for events (5), numeric bot ids rather than logins
(2, 7), opaque tokens (8), and the broker as the only enforcement of what each seat may do.
