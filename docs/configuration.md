# Configuration reference

[Documentation map](README.md) · [Settings](settings.md) · [Commands](commands.md) · [Operations](operations.md) · [Troubleshooting](troubleshooting.md)

Diaktoros has three configuration layers: a repository's loop JSON, per-profile plugin defaults, and a private host runtime JSON. A Hermes profile supplies the seat's model; it is not an account credential embedded in the loop file. This reference describes the implemented loaders and their limits, not a JSON Schema that rejects every unknown key.

## Contents

- [Files and precedence](#files-and-precedence)
- [Example loop file](#example-loop-file)
- [Repository and identity keys](#repository-and-identity-keys)
- [Capacity and pacing](#capacity-and-pacing)
- [Timers and turn budgets](#timers-and-turn-budgets)
- [Paths and cleanup boundaries](#paths-and-cleanup-boundaries)
- [Write policy and attribution](#write-policy-and-attribution)
- [Adjudication](#adjudication)
- [Observer configuration](#observer-configuration)
- [Issue triage and issue fixes](#issue-triage-and-issue-fixes)
- [Shadow reviews](#shadow-reviews)
- [Plugin settings and safe application](#plugin-settings-and-safe-application)
- [Runtime file and seat models](#runtime-file-and-seat-models-diaktoros-runtimejson)
- [Environment overrides](#environment-overrides)
- [State files](#state-files)
- [Validation and coverage limits](#validation-and-coverage-limits)

## Files and precedence

| Layer | Location | What it controls |
|---|---|---|
| Loop | `$HERMES_HOME/diaktoros.d/<id>.json` | Repository, branches, identities, routes, budgets, policy, and per-loop state paths. `DIAKTOROS_CONFIG_DIR` overrides the directory. |
| Plugin settings | `plugins.entries.diaktoros.settings` in the active Hermes profile's configuration | Defaults for `init`; explicitly named values pushed to one existing loop by `apply`. |
| Host runtime | `$HERMES_HOME/diaktoros-runtime.json` | Three required host installation paths, the runtimes (`rust`, optional on Linux and required on macOS; `node` and `go`, optional) and optional model overrides. |
| Seat profile | The selected Hermes profile's configuration and authentication sources | Provider, model, endpoint, and credentials resolved on the host for that seat. |

`HERMES_HOME` defaults to `~/.hermes`. In this document it means the home used by the Diaktoros host process; do not assume a command launched under another profile sees the same loops or runtime file.

**Names from before the rename.** Diaktoros was called hermes-review-loop before v0.2.0, and what was set or written under the old names keeps working:
- **Host files and the watchdog job:** an install's `review-loops.d`, `review-loop-runtime.json`, `review-loop-runs.sqlite` and the rest are used where they are until `hermes dk migrate` moves them (see [moving to a renamed plugin](operations.md#moving-to-a-renamed-plugin-or-repository)). `doctor` names any that are left. The same goes for the `review loop watchdog` cron job.
- **Environment variables:** every `DIAKTOROS_*` setting is also read as `REVIEW_LOOP_*` when the new name isn't set.
- **Records already written:** fixer-answers comments that carry the old `<!-- review-loop:fixer-answers` marker are still records. Open issue-fix PRs on `review-loop/issue-N` branches still count as issue fixes. Log lines that start with `[review-loop]` are still read by `trace` and `review`.

The plugin itself only writes the new names.

`init` writes a loop file. `set` changes a named loop; `apply` explicitly overlays plugin settings and coordinates identity changes with installed routes/hooks. `fixer-push` separately controls unattended writes. Changing the settings form alone does not update existing loops. See [Operations](operations.md) for lifecycle commands and [Concepts](concepts.md) for roles and review rounds.

Use a regular, non-symlink `<id>.json` file whose `id` matches its filename. ID lookup rejects path components and `.`/`..`. One repository must have exactly one owning loop. Gates select ownership from the webhook's `repository.full_name`, not from a route's prompt or a sandbox request.

A refused sibling file with a readable, different `repo` is skipped with a warning on the wake path. If an invalid file might own the event's repository—including unreadable JSON—or two files claim it, the gate fails closed. Read-only listings and the cron watchdog can report bad files while continuing with readable loops; operations acting on the entire set may instead refuse the set.

## Example loop file

Replace every quoted angle-bracket placeholder before use. These placeholders illustrate structure; they are not valid profile names, identities, or gateway origins. All credential entries below are **file paths, never token values**.

```json
{
  "id": "<loop-id>",
  "repo": "<owner>/<repository>",
  "base": "main",
  "cap": 3,
  "fixers": ["<fixer-login>"],
  "reviewers": ["<reviewer-login>"],
  "reviewer_seat": "<reviewer-login>",
  "seats": {
    "reviewer": {
      "route": "<reviewer-route>",
      "profile": "<reviewer-profile>",
      "login": "<reviewer-login>",
      "agent": "<reviewer-display-name>"
    },
    "fixer": {
      "route": "<fixer-route>",
      "profile": "<fixer-profile>",
      "login": "<fixer-login>",
      "agent": "<fixer-display-name>"
    }
  },
  "read_token": "<reader-login>",
  "tokens": {
    "<reader-login>": "<absolute-reader-token-file>",
    "<reviewer-login>": "<absolute-reviewer-token-file>",
    "<fixer-login>": "<absolute-fixer-token-file>"
  },
  "host": "<https-gateway-origin>",
  "concurrency": 1,
  "turn_budget_s": 900,
  "unattended_fixer_push": false,
  "attribution": true,
  "fixer_check": "",
  "review_after_ci": false,
  "merge_check": "auto",
  "fix_ci": false,
  "required_checks": [],
  "generated": [],
  "ci_coverage": {},
  "prices": {},
  "review_only": [],
  "operator_agents": [],
  "maintainers": [],
  "toolchains_waived": []
}
```

This example leaves adjudication, observer delivery, triage, cleanup roots, and seat-specific overrides off. Add those only when configured. Use [Accounts](accounts.md) for credential preparation and [Getting started](getting-started.md) for an installation sequence.

## Repository and identity keys

Defaults below are loader defaults unless explicitly marked as CLI behavior. A required operational mapping may be checked by installation/preflight or the broker rather than by `normalize()` alone.

| Key | Default | Accepted value and behavior |
|---|---|---|
| `repo` | Required | Repository full name in `owner/name` form. Normalization trims and lowercases it and checks that it contains exactly one slash; that check alone is not complete GitHub name validation. |
| `id` | Repository name component | Loop identifier; must match the JSON filename on ID lookup. Prefer a simple filename-safe identifier; no path components. Generated route names use it as a prefix. |
| `base` | `main` | Branch the loop serves. PRs based elsewhere do not receive ordinary reviewer/fixer authorization. Stacked PR visibility and same-head retarget boundaries are described in [Architecture](architecture.md). |
| `cap` | `3` | Whole number at least `2`; no explicit loader maximum. Counted changes-requested verdicts spend this budget; comments, pending, and dismissed reviews do not. At the cap, no additional ordinary fix round is purchased: the PR is escalated unless approved. Normally this allows `cap - 1` fix turns. |
| `fixers` | Required, non-empty | List of trusted GitHub logins whose PRs the loop serves. Values are lowercased. This is an authorization allowlist, not a list of profile names. |
| `reviewers` | Required, non-empty | List of GitHub logins whose reviews count. Values are lowercased. |
| `reviewer_seat` | Reviewer seat login | Login served by review requests. Required after fallback. Keep it aligned with `seats.reviewer.login` and included in `reviewers`; settings application updates the seat login and this selector together. The loader does not independently enforce their equality or this selector's allowlist membership. |
| `seats.reviewer.route`, `seats.fixer.route` | Required | Non-empty route names; the two must differ even on load. Installed routes must be owned by this loop and run the correct role's gate. |
| `seats.reviewer.profile`, `seats.fixer.profile` | Required | Hermes profiles used by the seats. Installation checks existence and independent profile homes. The reviewer and fixer must not share a profile or login. |
| `seats.reviewer.login` | First `reviewers` entry | GitHub identity used by reviewer writes; must be allowlisted and have its own token mapping when installing/moving the seat. |
| `seats.fixer.login` | Only `fixers` entry, otherwise empty | GitHub identity used by fixer writes. With multiple fixers, explicitly choose the seat login; membership in an author allowlist does not pick a write identity. |
| `seats.<working-seat>.agent` | Profile name capitalized | Display name in prompts and attribution. Attribution sanitizes display text to letters, digits, spaces, and hyphens; this is not an account or model selector. |
| `skill` | Empty | Optional skill the seats are instructed to load. It does not grant network access or broker permissions. |
| `read_token` | Required; never inferred | Reader's own GitHub login. A file without it is refused; a first entry in `tokens` is never treated as the reader. |
| `tokens` | `{}` | Mapping from login to a PAT file path. Installation needs the reader and both write identities mapped. Login lookup is case-insensitive; duplicate identities across `tokens` and `apps`, including case-only variants, are refused at load. |
| `apps` | `{}` | GitHub App identities (#1163): `{"<app-slug>[bot]": {"app_id": N, "key_file": "/abs/key.pem"}}` (`N` a positive App id of at most 20 digits), an identity used instead of a PAT. An identity is in `tokens` or `apps`, never both. The key stays on the host (mode 0600): for each call the host signs an App JWT with it (the Hermes runtime's Python with `cryptography`, else the `openssl` command), mints an installation token for this repository only, and reuses it until ten minutes before it expires. The host's processes share that one token (`diaktoros-app-tokens/`, #1780): GitHub's ETags follow the token, so a token per process would make every conditional read a counted one. Its principal is the App's bot user, since an installation token cannot call `GET /user`. Set with `init --app`/`setup --app` (any identity) or `set --app` (the reader, the adjudicator login or an extra login such as the hook admin, as `--token`). An App can be the hook admin (`--admin-token`) with Webhooks: Read and write, and Administration: Read and write for `protect` (#1196); `doctor`, `selftest` and backup check and record App keys like PAT files, and the settings form and Desktop take them too. GitHub cannot request an App reviewer, so the host delivers the fixer's request to the reviewer gate (`hermes dk review` asks by hand), and the `diaktoros/review` merge check (`merge_check`) stands in for the approval GitHub does not count. Setting up a loop with Apps: [Getting started with GitHub Apps](github-apps.md). |
| `host` | Empty | Gateway HTTP(S) origin, optional on loader-only reads but required by `init`/installation. No path other than an optional trailing `/`, query, fragment, userinfo, whitespace, or malformed authority; explicit ports must be 1–65535. A trailing `/` is removed. Use HTTPS for public GitHub hooks. |

A named profile must start with an ASCII letter or digit and then contain only letters, digits, `.`, `_`, or `-`. Installation accepts `default` as the launch Hermes home; other profiles need a non-symlink directory under `$HERMES_HOME/profiles/` with a non-empty `config.yaml`. It also compares actual profile directory identity, so different names do not make aliases independent.

### Credential separation

The reader, reviewer, fixer, and optional adjudicator comment identity must be separate accounts, each with its own credential (a PAT's token file, or a GitHub App's key file). Three identities suffice when rulings are operator-only. The adjudicator comment login must also be outside `fixers` and `reviewers`. File identity checks include resolved paths and, where available, filesystem identity: symlinks or hardlinks do not establish independence. Runtime broker checks additionally verify live principals before writes: a PAT's is the account `GET /user` returns; an App's installation token cannot call `/user`, so its principal is the App's bot user, read through `GET /app` and `GET /users/<slug>[bot]`. GitHub login matching is case-insensitive; duplicate identities across `tokens` and `apps`, including case-only variants, are refused when the loop is loaded.

On a user-owned repository, a separate reader account is a collaborator, not a read-only repository role, and commonly needs a classic `repo` PAT because of fine-grained collaborator restrictions. Repository access and token scope are separate from the reader's read-only loop role. Do not assume collaborator access grants hook administration; use an authorized, mapped hook admin where needed. An unknown hook listing/state is not evidence that hooks are paused. See [Accounts](accounts.md#choose-pat-type-and-permissions).

A relative path in a loop file's `tokens` map is refused when the file loads ("not an absolute path (use /… or ~/…)"); `read_token` is a login, not a path, so it is not checked. Token paths supplied through settings and the optional adjudicator identity are inspected for an absolute path (`~` expands), regular-file target, current-user ownership, and no group/other permissions. Mode `0600` is the recommended shape; the metadata check is not a requirement for an exact `0600` bit pattern. GitHub token-path inspection follows symlinks and checks their targets. General installation credential verification also reads mapped files to reject empty/unreadable credentials. Metadata inspection and model-description preflight are not the same as credential verification or a live selftest.

To repair a missing reader, `set` has a narrow path that first verifies the rest of the file as if the reader were present:

```bash
hermes dk set --loop "<loop-id>" \
  --read-token "<reader-login>" \
  --token "<reader-login>=<absolute-reader-token-file>"
```

Do not paste PATs into JSON, plugin settings, command arguments, issue text, or model prompts. See [Security](security.md) and [Accounts](accounts.md) for scopes and account isolation.

## Capacity and pacing

| Key | Default | Accepted value and behavior |
|---|---|---|
| `concurrency` | `1` | Whole number at least `1`, with no explicit loader maximum. Default simultaneous runs **per working seat**, not a combined loop-wide total. Effective capacity above `1` for any seat with its own capacity (reviewer, fixer, and `shadow` / `triage` when the loop runs them or pins their `concurrency`) needs either `clone` or the isolated worker's runtime file (`diaktoros-runtime.json`, written by `setup`). With that file every production turn is launched by the isolated worker into its own exact-head export and sandbox, so no checkout is shared and no `clone` is needed. With neither, the loader refuses (`seats.<seat>.concurrency > 1 requires 'clone'`). The loader checks only that the file exists when the config loads (`doctor` and `selftest` validate its content), so a loop file copied to a host without the file is refused until `clone` is set or `setup` has run. |
| `seats.reviewer.concurrency`, `seats.fixer.concurrency` | Loop `concurrency` | Whole number at least `1`. An explicit value pins that seat: later loop-wide changes do not override it. Missing, `null`, or empty values inherit. |
| `seats.adjudicator.concurrency` | `1` | Whole number at least `1`; does not inherit loop capacity. |
| `seats.shadow.concurrency` | `1` | Whole number at least `1`; does not inherit loop capacity. Takes effect only while the loop has a shadow profile. Above `1` (even while shadow is off) it needs `clone` or the isolated worker's runtime file, like reviewer/fixer (see `concurrency`). |
| `seats.triage.concurrency` | `1` | Whole number at least `1`; does not inherit loop capacity. Takes effect only while the loop has issue triage on. Above `1` (even while triage is off) it needs `clone` or the isolated worker's runtime file, like reviewer/fixer (see `concurrency`). |
| `seats.<seat>.daily_turns` | No cap | JSON integer 1–1000 for `reviewer`, `fixer`, `adjudicator`, or `triage`. Booleans and numeric strings are refused. Omit to remove the cap; zero is not a valid stored cap. |
| `seats.<seat>.daily_tokens` | No budget | JSON integer 1–10,000,000,000 for `reviewer`, `fixer`, `adjudicator`, or `triage` (#480). Tokens in + out, counted by the inference proxy from the `usage` the provider reports. Once the day's spend reaches it, the next turn is held until local midnight (`held: … daily token budget`); a turn in flight is never killed, so a day can overshoot by one turn. An issue fix spends and is held by the fixer's budget. Spend is counted when a turn ends, so concurrent turns launched together can all start. A provider that reports no usage (or a turn that never reaches the proxy) adds 0, so the budget cannot fire for it. Set with `set --reviewer-daily-tokens N` / `--fixer-daily-tokens N` (0 removes it), `init`/`setup` flags of the same name, the Desktop form (`reviewer_daily_tokens`, `fixer_daily_tokens`), or the loop file. Per-turn tokens and cost are in the run ledger (`tokens_in`, `tokens_out`, `cost`; cost only where the provider reports one) and summed per seat and model by `stats`. |
| `seats.<seat>.max_steps` | 60 (reviewer); 40 (adjudicator); 24 (triage); 80 (fixer) | Agent steps one turn may take, JSON integer 8–200, for any of those four seats. An issue fix takes the fixer's value. The turn's model-call quota follows (`steps + max(8, steps/4)`: 24 → 32, 60 → 75, 80 → 100, 200 → 250). A reviewer or fixer turn is nudged to submit on every model request from five steps before this cap: the host appends one message to each of those requests — "submit now through the broker with what you have verified, and put the rest under `Not verified:`" — so a thin review that is published beats a turn that runs out of steps and is retried from scratch (#554, #1789). A turn that finishes early never sees it, and an adjudicator or triage turn is not nudged. A review turn (the reviewer, and the shadow with its own `seats.shadow.max_steps`) is also told its budget in its prompt, and to submit by ten steps before it (half the budget at least), so a body the broker refuses still has steps left for a resubmit (#2199). Set with `set --reviewer-max-steps N` / `--fixer-max-steps N` (0 returns to the default), or in the file for the adjudicator and triage. The turn budget still bounds the wall clock. |

The host run ledger enforces capacity. Every isolated turn receives its own exact-head export and sandbox, so increasing concurrency does not permit a shared writable checkout. One PR is not authorized for conflicting seats at once. Legacy files that explicitly pin each working seat to `1` retain those pins; `status` can explain why raising loop `concurrency` alone did not increase them. The capacity summary (`set`, `init`, `status`, `list`; `doctor`'s sandbox-caps turn count, which also adds the adjudicator at its own `seats.adjudicator.concurrency` and, when issue fixes are on, the issue fixer) names `shadow` and `triage` as well once the loop runs that seat or pins its own `concurrency`; a seat that is off and unset is left out.

Daily caps count turns started per loop/seat per **local day**. A capped turn waits until midnight without spending a retry. Provider usage-window holds are account-level and can affect several seats or loops using the same provider account. Subscription limits are shared with the operator's ordinary use; separate GitHub identities do not imply separate inference quotas. See [Operations](operations.md) for pacing status and recovery.

```bash
hermes dk set --loop "<loop-id>" --concurrency 2 --clone "<absolute-clone-path>"
hermes dk set --loop "<loop-id>" --reviewer-concurrency 2 --fixer-concurrency 1
hermes dk set --loop "<loop-id>" --shadow-concurrency 3 --triage-concurrency 2
hermes dk set --loop "<loop-id>" --reviewer-daily-turns 20
hermes dk set --loop "<loop-id>" --reviewer-daily-turns 0
```

The last command removes the reviewer's stored cap. Adjudicator overrides are file-level settings. Shadow and triage concurrency are set with `--shadow-concurrency` / `--triage-concurrency` on `set`, `init` and `setup`, or with the settings form; the loop's `--concurrency` never reaches them. The triage turn budget (`seats.triage.turn_budget_s`) is file-only; `triage --enable --daily-turns` changes its daily cap (zero removes it). `issue_fixer` has no independent persisted seat configuration; see [Issue triage and issue fixes](#issue-triage-and-issue-fixes).

## Timers and turn budgets

| Key | Default | Meaning |
|---|---|---|
| `turn_budget_s` | `900` | One agent turn's wall-clock budget, 60–14400 seconds. Includes reading, building, testing, and submission inside the turn, not host prefetch/drain. |
| `seats.<seat>.turn_budget_s` | Loop budget | Override for reviewer, fixer, adjudicator, or triage; same 60–14400 range. Missing, `null`, or empty inherits. The fixer's also bounds issue fixes. |
| `grace_min` | `35` | Quiet-head stall grace in minutes, raised per seat to cover its whole worst-case turn. A whole number of minutes from 1 to 525600 (one year; a numeric string such as `"40"` reads as its number); missing, `null`, or empty means the default; anything else (other text, a fraction, a bool, zero, a negative, more than 525600) is refused when the loop file loads. |
| `marker_grace_min` | `60` | Grace for a marker awaiting adjudication. For an `adjudicating` marker without a live run, the threshold is at least the adjudicator's whole turn; with a live run it is not a stall. A positive number up to 525600 (one year); fractions are kept (`60.9` is 60.9 minutes on both marker clocks and in doctor); a string that spells one (`"6"`) reads as its number; `null` or the empty string `""` means the default; anything else (other text, a bool, zero, a negative, a non-finite number, more than 525600) is refused when the loop file loads. |
| `cooldown_h` | `6` | Hours between repeated alerts for the same persistent stall or stuck entry. A cleared condition that returns can alert immediately. A positive number up to 8760 (one year); a string that spells one (`"6"`) reads as its number; `null` or the empty string `""` means the default; anything else (other text, a bool, zero, a negative, a non-finite number, more than 8760) is refused when the loop file loads. |
| `ttl_min` | `45` | Seat-claim backstop in minutes, raised to the seat's whole worst-case turn. The watchdog's dead-claim threshold is twice that effective TTL. A whole number of minutes from 1 to 525600 (one year; a numeric string such as `"40"` reads as its number); missing, `null`, or empty means the default; anything else (other text, a fraction, a bool, zero, a negative, more than 525600) is refused when the loop file loads. |
| `inflight_ttl_min` | `10` | Minutes a same-head in-flight mark suppresses duplicate handling. The run ledger provides additional durable deduplication. |
| `reply_settle_seconds` | `120` | Seconds an issue-fix turn woken by a maintainer's reply (`comment_webhook`'s delivery, the watchdog sweep's reply wake, or an answered ask's resume) waits before it may start (#2248). A maintainer who comments "Fixed on main" and closes the issue a few seconds later then costs no turn: when the run falls due, its pre-launch read finds the issue closed and ends it `cancelled` before any model runs, with one log line and no observer notice. A fix turn queued any other way (a fix label, a released hold) starts at once. A whole number 0-3600; `0` starts a reply's turn at once (the behavior before #2248); missing, `null`, or empty means the default; anything else (other text, a fraction, a bool, a negative, more than 3600) is refused when the loop file loads. Set with `init`/`setup`/`set --reply-settle-seconds N`, the settings form, or the loop file; `show` lists it. A worker waits up to about two and a half minutes for the window to end; a longer window is started by the next armed watchdog sweep. |

Use positive JSON integers for minute/hour timers. `grace_min`, `ttl_min`, `marker_grace_min` and `cooldown_h` are checked when the loop file loads (rows above); `inflight_ttl_min` is not type/range-checked there, and its readers fall back to the default on a value they cannot read. A malformed hand edit of an unchecked timer may survive load; zero can trigger fallback behavior in some consumers. This is not a supported way to disable a timer.

Budgets accept values convertible to integer seconds within range, but use JSON integers: the current budget checker rejects booleans yet can truncate a fractional numeric value through `int()`. Do not rely on that coercion. `cap` and concurrency use a stricter whole-number check.

### The complete turn clock

A production turn can include:

1. Host dependency prefetch, bounded at 300 seconds, before the agent budget starts.
2. The selected seat budget, passed to Hermes as `--run-budget`.
3. A 30-second sandbox kill grace after the agent budget.
4. Up to 600 seconds of broker drain for a write already in flight.

The default worst case is **1830 seconds (30.5 minutes)**. Grace/TTL calculations use the relevant seat's complete clock, not another seat's larger budget. The budget is recorded on the ledger row at enqueue; changing it affects new turns, not an already queued row. A claim's recorded budget prevents lowering a setting from shortening its live claim protection. The worker keeps its lease heartbeating through drain.

Hermes prompts the agent to wrap up near 80% of its budget; the sandbox's complete process tree is killed after the kill grace. A budget-exhausted turn is not automatically replayed. If no write occurred, increase the budget and use `retry` or a new eligible event. If a write completed during drain, that run is final and retry refuses it; a new head can have a fresh turn. If broker drain cannot settle a possible write, the run becomes `uncertain` and requires reconciliation, not automatic replay. A killed adjudicator returns its marker for re-arming. Other timeouts retain their own failure/retry classification.

```bash
hermes dk set --loop "<loop-id>" --turn-budget 1200
hermes dk set --loop "<loop-id>" --reviewer-turn-budget 1500 --fixer-turn-budget 1800
hermes dk doctor --loop "<loop-id>"
```

`status` and `doctor` show effective seat budgets and raised thresholds. `selftest --live-turn` uses the reviewer budget unless `--timeout` overrides it. See [Troubleshooting](troubleshooting.md) for timeout and uncertain-write recovery.

## Paths and cleanup boundaries

| Key | Default | Behavior |
|---|---|---|
| `clone` | Empty | Optional local clone. Required when effective reviewer/fixer/shadow/triage concurrency exceeds `1` only if the isolated worker's runtime file is absent (see `concurrency`); production turns never build in it. Cleanup uses its registered worktrees. A loader accepting a path is not proof of a valid Git clone; preflight checks the installation. |
| `roots` | `[]` | Dedicated cleanup discovery directories. Filesystem root, the current home directory, and ancestors of home are refused. Shared roots do not authorize deletion of another repository's PR artifacts. |
| `state_dir` | `$HERMES_HOME/state/diaktoros/<id>` | Per-loop locks, queues, markers, observations, diagnostics, run working directories, and dependency caches. Use a dedicated absolute path if overriding. |

The `config.expand_path()` helper expands `~`; it does not generally expand shell variables inside JSON paths. Runtime host-path consumers use literal `Path` values, so use absolute paths there rather than `~` or `$VARIABLE` strings. Do not use relative paths merely because a loader can retain them: their meaning depends on the launch directory.

Cleanup considers configured roots and the per-loop artifacts tree, rejects symlink components, and applies ownership checks. A plain child in a shared root must carry both the repository name and the PR token; a PR number alone is insufficient. Registered worktree ownership and detached-state checks also matter. The clone itself and unrelated paths are outside scope. These are discovery/deletion boundaries, not permission to delete every child. See [Security](security.md) for filesystem trust requirements.

## Write policy and attribution

| Key | Default | Accepted value and behavior |
|---|---|---|
| `unattended_fixer_push` | `false` | Strict JSON boolean. Only literal `true` in trusted host configuration opts into unattended fixer writes. Not inherited from plugin defaults. |
| `fix_ci` | `false` | Strict JSON boolean (#306). Set with `init`/`setup`/`set --fix-ci on\|off`, the settings form, or the loop file; `doctor` shows its state and reports a mismatch when it is on but `unattended_fixer_push` is off (the setting then does nothing). `true`, with `unattended_fixer_push` on: a failed *required* check (every check when `required_checks` is empty) on a fixer's PR becomes one fixer turn per head. The host gives the fixer the failing jobs' name, failing step and last 60 log lines as data; it fixes and pushes, and CI's next result answers it (no answers comment). Bounds: `ci_fix_cap` CI-fix turns per PR, outside the verdict `cap` (#539); once it is spent the red head's review waits for you, until the checks pass on a re-run or a new head is pushed (#1110; the `ci_failed` notice says so); the fixer's daily cap and pacing apply. A red head goes to the fixer first and no review verdict is spent on it while the budget lasts, whatever `review_after_ci` says (#579; that setting only decides whether a review waits for *running* checks). A head that only merged the base since the PR's last head (merge-only, #2743), red on checks that are all red on the base commit it merged too, is the base's failure: no CI-fix turn is spent on it, the `ci_failed` notice names that base commit, and the review waits for green, as a spent budget's does. That `ci_failed` notice is the base-failure notice, sent once per head even after an earlier one at the head said the fixer takes it, and while that fixer turn still waits: `main_red` reports only main's tip, so a merged commit main has since moved past to a green tip gets none. A base whose red clears while the head stays red gets the fixer's `ci_failed` notice again: each change of attribution at a head is a fresh notice, and an unchanged one is none (#2790). It is checked again when a queued CI-fix turn launches: one queued before the base's checks turned red ends without running and spends none of `ci_fix_cap`. The host's base merges themselves (`update_behind`, `review_only_update`) are no turn: they count against no pacing, CI-fix or verdict budget. It never re-runs jobs, edits workflows or merges. |
| `ci_webhook` | `false` | Strict JSON boolean (#681). `true`: a finished CI run is acted on when GitHub reports it (`check_suite` `completed`), not at the next watchdog sweep: a red required check at an open loop PR's current head gets its `ci_failed` notice and, with `fix_ci`, its CI-fix turn within `ci_fix_cap`; a red base head gets its `main_red` notice, and one a re-run turns green is recorded green; a review held for CI at that head is woken, and its claim reads CI again; green after a CI fix with no review turn at that head, the review request is delivered to the reviewer gate (as the sweep delivers one that started no review). The delivery only names the commit: the host re-reads GitHub and runs the sweep's own passes for that commit, under the sweep's lock (a sweep that holds it acts on the suite as its last step, including one noted while it acts), and a suite on an older head does nothing. The fixer's route and repo hook carry `check_suite` (after `set --ci-webhook on`, run `hermes dk apply --loop <id> --hooks`; `doctor` names either one that lacks it); an `app-webhook` loop's App must subscribe to it (`app-webhook`). Set with `init`/`setup`/`set --ci-webhook on\|off`, the settings form, or the loop file. `false`: the sweep acts on CI. |
| `comment_webhook` | `false` | Strict JSON boolean (#680). `true`: a maintainer's comment on an issue (`issue_comment` `created`) wakes the issue fixer at once instead of at the next watchdog sweep: a reply after the fixer's comment queues its next fix turn on the terms the sweep uses (#663, [issues](issues.md#when-the-fixer-commented-instead-of-fixing)), and an answer to an open ask resumes it. Only the sender and the issue number are taken from the delivery; the sender must be a maintainer and never a seat login, checked before any GitHub read. A maintainer's comment on a loop PR whose fix turn ended at its head without pushing re-arms that turn at once (#2025, below); any other PR comment is data the seats read in their next turn (#666). An edited or deleted comment and a stranger's do nothing. The triage route and repo hook carry `issue_comment` (after `set --comment-webhook on`, run `hermes dk apply --loop <id> --hooks`; `doctor` names either one that lacks it); an `app-webhook` loop's App must subscribe to it. Set with `init`/`setup`/`set --comment-webhook on\|off`, the settings form, or the loop file. `false`: the sweep wakes it. |
| `protection_webhook` | `false` | Strict JSON boolean (#683). `true`: when a classic branch protection rule or a repository ruleset is created, edited or deleted (`branch_protection_rule`, `repository_ruleset`), the base's protection is read again at once, rulesets and classic protection as `doctor` reads them, and one urgent `protection` notice names every check the loop expects (each of `required_checks`, and `diaktoros/review` when `merge_check` posts it) that the base no longer requires. The same checks are not named twice until the base requires them again (`protection-lost.json`). A created or deleted rule that cannot cover the base (another branch's pattern, a tag or push ruleset, a ruleset that excludes the base) reads nothing when its `changes` is empty or absent; any other change (a non-empty `changes`, an edited rule, or an unknown or missing action) is always read, since the event does not carry what it targeted before and the change may have narrowed it off the base (#2030, #2672). Neither event says which rules now apply, and organization rulesets may send none, so `doctor` stays the check of record. The reviewer's route and repo hook carry both events (after `set --protection-webhook on`, run `hermes dk apply --loop <id> --hooks`; `doctor` names either one that lacks them); an `app-webhook` loop's App must subscribe to them (the reader App's Administration permission covers both). Set with `init`/`setup`/`set --protection-webhook on\|off`, the settings form, or the loop file. `false`: only `doctor` checks it. |
| `ci_fix_cap` | `null` | CI-fix turns per PR (across its heads) before a red head waits for you, whole number 1-10; `null` = 3 (#539). Set with `init`/`setup`/`set --ci-fix-cap N` (`set` 0 = the default), the settings form, or the loop file; `doctor` names it with `fix_ci`. |
| `ingress` | `"repo-hooks"` | Where the loop's GitHub events arrive (#1239). `repo-hooks`: a repo hook per seat (and triage), created with `init --hooks`. `app-webhook`: a GitHub App's own webhook (`ingress_app`), so the loop needs no repo hooks and no PAT to manage them. One App's webhook serves every repository it is installed on, so its route (`dk-app-<slug>`, script `gate_app.py`, profile `default`) is shared by every loop it delivers for; the gate reads the event from the payload (a review, a pull request, an issue) and runs that loop's reviewer, fixer or triage gate. Loops sharing an App must use the same `host`. GitHub can't pause an App's webhook for one repository, so `arm --pause` on such a loop sets the loop's own flag, and the App's deliveries for it are dropped before any gate runs (a watchdog re-drive of a delivery taken before the pause is dropped by the gate too; `hermes dk review` still runs by hand) (other loops on the App are unaffected; Desktop shows the state and points at `arm`). A loop on `repo-hooks` is never woken from an App's route. Set with `init`/`setup`/`set --ingress`, the settings form or the loop file; `hermes dk app-webhook --loop ID --set` points the App's webhook at its route with the route's secret. |
| `ingress_app` | `""` | With `ingress: app-webhook`: the bot login (`<slug>[bot]`) of the App whose webhook delivers, mapped in `apps` (normally the reader). Its webhook must subscribe to `pull_request`, `pull_request_review`, `issues` with triage on, `check_suite` with `ci_webhook` on, `issue_comment` with `comment_webhook` on, and `branch_protection_rule` and `repository_ruleset` with `protection_webhook` on (`app-webhook` says what's missing). |
| `merge_check` | `"auto"` | `auto`, `on` or `off` (#1163). Whether the host posts `diaktoros/review` at every open loop PR's head: the loop's own merge verdict, from the same reasons `ready` gives. **success** once the head is approved and nothing holds it; **failure** when something needs a change or a person (changes requested, red or missing required CI, a conflict, a stale approval, a human-paths or shadow hold, a ruling left to you (linking the ruling's PR comment when it was posted: in a check run's summary, or as a commit status's target URL, #2889), a stacked PR whose base is no longer an open PR's branch because its parent merged or closed: the loop never retargets it); **pending** while a review, the shadow, CI or a ruling is still out. GitHub's own `blocked` is left out while the PR's base (the branch it targets, a stacked PR's parent branch included; each is read once per refresh) requires the check, so the required check cannot wait on itself; on a base whose protection was read and does not require it, `blocked` is another rule (required reviews, another required check) and keeps the check **pending**, as `ready` does (#1227). A base whose protection cannot be fully read (the classic branch-protection read needs admin access), or a PR whose base ref is missing from GitHub's answer (an unknown base, never taken as the loop's), is taken as requiring it, so there `blocked` is still left out and the check can read success while GitHub refuses the merge. `auto`: on when the reviewer is a GitHub App, which posts a check run (needs **Checks: write**; branch protection can pin the check to that App, the block GitHub's own reviews cannot give an App); off for a PAT reviewer. `on` with a PAT reviewer posts a commit status instead (needs `repo:status` or **Commit statuses: write**; it cannot be pinned, so anyone with write access could post a green one). Posted as pending the moment a review is queued for a head (#1242), and also when the reviewer gate declines an event at a head the check has not been decided for (#1797: a review-only author's push, a kick declined at the cap or by another hold), so the status names why at once; a redelivery at a head already recorded posts nothing, and a PR outside the loop or a check that is off gets none. Then after every verdict, shadow review and ruling, and on every watchdog sweep; written only when the head, state or summary changes. A PR outside the loop gets none. Set with `init`/`setup`/`set --merge-check auto\|on\|off`, the settings form or the loop file; `show` says whether it posts. Require it on the base with `hermes dk protect` (or setup's step 5); `doctor`'s `merge-check` line checks the base. |
| `review_after_ci` | `false` | Strict JSON boolean. `true`: a reviewer turn whose head still has checks running waits instead of starting, with no model call, daily turn or retry spent, re-reading CI about every 90 seconds. Each of those polls reads only the PR (to see whether it moved, closed or went draft) and the head's check-runs and statuses; the full claim reads (reviews, maintainer hold) run once, when the hold ends, and a moved head ends the hold as before (#1648). Each poll also checks two local records first: a head the operator escalated for a ruling (#459), or a PR the watchdog sweep has recorded as held by a maintainer (#477), sends the row to the full claim at once, which retires the escalated row or parks the held one (#1708); the sweep's record can lag (no sweep yet, a failed hold read, or the first sweep, which stops before its hold scan), so once a row has been held 10 minutes, and then every 10 minutes, the poll also reads the hold from GitHub itself (two more calls), and a held or unreadable hold sends the row to the full claim: a hold the sweep has not recorded is seen within about 10 minutes, even under a red hold with no time limit. An unreadable escalation record also sends the row to the full claim, which backs it off as a failed read. It starts once nothing is running, or an hour after it was queued, and its prompt says what never finished. `status` and `explain` show the wait (`held: waiting for CI …`); no notice is sent for it. A *cancelled* check holds every review the same way, with this setting on or off, and sends one notice, since it needs a re-run by a person. A *failed* required check holds the review of a review-only PR, or of a fixer's PR whose CI fixes are done, the same way, with no time limit, until it passes on a re-run or a new head is pushed (#1110). Set with `init`/`setup`/`set --review-after-ci on\|off` or the settings form. |
| `generated` | `[]` | Generated files the host settles on a merge conflict, with no fixer turn (#551): a list of `{"paths": [...], "command": "..."}`, e.g. `{"paths": ["docs/commands.md"], "command": "python3 tests/commands_doc.py --write"}` (at most 20 entries and 20 paths each; paths repo-relative with no `..`, `.git`, comma or `=`, each in one entry only; the command one printable line of up to 500 characters). Empty = off. It comes from the loop file only (the trusted side), never from a PR. Only when **every** conflicted path is a registered one does the host run the entry's command in the sandbox (no model, no tokens, no network, 120 s) on the merged tree as it is, conflict markers included; the generator rewrites what it owns. The host reads back only the registered paths (each up to 64 KiB) and ignores anything else the sandbox wrote; if no marker remains in them, it pushes the merge commit through the broker's push path (live authorization, exact-head lease). Any other outcome runs the normal conflict turn and logs why: a non-registered path also conflicts (a `.py` file the generator imports included), the command failed or timed out, markers remain (a conflict in hand-written prose), the size cap was hit, or the push was refused before writing. The generator's own test is not run on the host; CI runs it on the pushed head. Needs `unattended_fixer_push` (without it the shortcut cannot push, and the conflict turn is held as before). Set with `init`/`setup`/`set --generated PATH[,PATH]=COMMAND` (repeat; `set --no-generated` clears), the settings form (entries joined by ` ;; `) or the loop file; `show` lists it. |
| `ci_coverage` | `{}` | What each CI check covers, for the reviewer (#756): an object of check name to a one-line text, e.g. `{"tests (3.14)": "full unit suite and harness"}` (at most 50 unique names, each up to 100 characters with no `=` or `;;`; each text 1-200 printable characters, no `;;`; never `diaktoros/review`). Empty: the reviewer's prompt is unchanged. Set: a reviewer's prompt gets a section that splits verification into what it ran in the sandbox, **CI at this head** (each mapped check that is green, as the host read it from GitHub, with what it covers) and what ran nowhere; a mapped check that failed, is running, was cancelled or never reported is listed as not citable. The host's read decides, so a model cannot claim a check green. **What cannot fire:** with `required_checks` set, only a check named there can be cited (an optional one is listed as not citable); a head whose CI cannot be read cites nothing; it is prompt text, so the broker does not refuse a review that ignores it; and only the reviewer seat gets it (not the fixer or adjudicator). It describes your workflow, so keep it true: a wrong map misleads the reviewer. Set with `init`/`setup`/`set --ci-covers 'CHECK=COVERS'` (repeat; `set --no-ci-coverage` clears), the settings form (entries joined by ` ;; `) or the loop file; `show` lists it. |
| `prices` | `{}` | What each model costs, for `stats`' cost estimate (#1790): an object of model name (as `stats` names it, matched case-insensitively) to `{"input", "cached", "output"}`, each 0-10,000 US dollars per million tokens of uncached input, cached input and output, e.g. `{"deepseek-flash": {"input": 0.14, "cached": 0.014, "output": 0.28}}` (at most 50 models; a name is 1-100 printable characters with no space, `=` or `,`). No provider the loop runs reports a cost, so `stats` estimates one per seat and model from this table. A model with no entry is shown as `unpriced`, never $0. A model on a subscription (#2241) is `{"subscription": true}`: `stats` shows it as `subscription` and leaves it out of the estimated-spend total. Adding its API list prices, `{"subscription": true, "input": …, "cached": …, "output": …}`, makes `stats` also show an API-equivalent column and total, which is what its tokens would have cost at API rates. That figure is on its own line, never added to spend, and `show` lists subscription models after the per-token ones. Input a turn did not report as cached is priced as uncached, so where some turns did not report their cache the estimate is a bound: `at most` when cached input is priced below uncached, `at least` when above (#1826), exact when the two are equal. A cache write is priced as input. `show` prints each price exactly as stored, so what it prints reads back as the same table (#1827). The operator maintains the table: the loop never fetches prices. Set with `init`/`setup`/`set --price MODEL=INPUT/CACHED/OUTPUT`, `--price MODEL=subscription` or `--price MODEL=subscription:INPUT/CACHED/OUTPUT` (repeat it; `set` replaces the table, `--no-prices` clears it), the settings form (`prices`) or the loop file. |
| `human_paths` | `[]` | Glob patterns (#478; at most 50, unique, one printable line of up to 200 characters each; `fnmatch` rules, case-sensitive, `*` also matches `/`, so `.github/**` covers everything below it). If the PR's diff (read live from GitHub, including a renamed file's old name) touches one and the reviewer would approve, the approval is left to a person: no approval is written, the reviewer's turn ends as done (not retried, not a failure), the head is held (no further loop review there; `explain` says a person must approve; the watchdog does not call it a stall), and one `human_paths` notice per PR and head names the paths. A diff too large for GitHub to list in full (3,000 files) is held the same way. REQUEST_CHANGES and issue filing work as usual. An unreadable file list refuses the approval, and the reviewer may retry. A new head is reviewed afresh. Only the reviewer's approval through the broker is covered: it does not stop a person, another tool or branch protection from approving or merging. With no observer configured, or `human_paths` left out of its events, the refusal still happens but no notice is sent. Set with `init`/`setup`/`set --human-path GLOB` (repeat; `set --no-human-paths` clears), the settings form (comma-separated) or the loop file. |
| `required_checks` | `[]` | The check runs or status contexts that gate an approval, named exactly as GitHub shows them (at most 50, unique, one printable line of up to 100 characters each; never `diaktoros/review`, the loop's own merge check, which is required in branch protection instead, #1233). Empty: every check gates. Set: only these gate the broker's APPROVE (a failed one is refused, a cancelled one is refused as needing a re-run), the red-CI hold of a PR no fixer will fix (#1110) and the CI-fix hand-off (`fix_ci`, #306). A required check that never reported at the head is `missing`, not running: it refuses an approval and holds the review whatever `review_after_ci` says. Others are shown to the reviewer as *optional* and never block. Host-owned: never read from a PR. Set with `init`/`setup`/`set --required-check NAME` (repeat; `set --no-required-checks` clears) or the settings form (comma-separated; a comma inside parentheses, as in a matrix name, stays part of the name). |
| `review_only` | `[]` | GitHub logins (at most 50, unique, lowercased) whose PRs the reviewer reviews but the fixer never touches, for example your own account. A review-only author's PR gets reviewer turns like a fixer's; a changes-requested verdict goes back to the author (the notice says "returned to the author") and starts no fixer turn. Automatic adjudication is disabled for these PRs; a person may explicitly request an advisory ruling with `hermes dk escalate --pr N` after a verdict. A maintainer's PR can be escalated this way only when the maintainer is review-only too (#1165). The adjudicator never pushes or merges. The watchdog never reports a fixer stall for them (a missing review is still reported). They have their own verdict cap, `review_only_cap` (below); at the cap the author re-requesting the reviewer is no bypass, and only a maintainer's `review --another-round` allows one more verdict. Below the cap the author may re-request the reviewer on their own PR. A login can't be both review-only and a fixer or a reviewer. Set with `init`/`setup`/`set --review-only LOGIN` (repeat; `set --no-review-only` clears) or the settings form (comma-separated). |
| `maintainers` | `[]` | GitHub logins (unique, lowercased; an App's `name[bot]` login is allowed; no length limit) trusted to direct the loop, whether issue triage is on or off (#1222): only their comments on a PR and on the issues it closes reach both seats (#511), their request for the reviewer seat starts a fresh review at a PR's head (#375; it never frees a fixer still holding the PR), they may hold a PR, and their applying `triage.fix_label` hands an issue to the fixer (a fix label needs at least one listed maintainer). **The operator counts too** (#521): the operator's own logins are maintainers without being listed: the reader's login (`read_token`) and every other login the loop maps a token for in `tokens`, such as a human hook admin, unless it is a seat's account (a fixer, a reviewer, the triage or adjudicator login) or a GitHub App (#2941). `doctor` and `triage` status name each as `the operator`, and `triage` status names every reason a login counts, so a listed login that is also the operator or an operator agent says both (`listed; the operator: …`). Logins in `operator_agents` count as well (#757). Set with `init`/`setup`/`set --maintainer LOGIN` (repeatable; `set --no-maintainers` clears), `triage --maintainer`, the settings form or the loop file. Typed text (`init`, `setup`, `set`, `triage --maintainer`, `apply` and the settings form) is split on commas and checked: a stray comma, something that is not a login, or a login listed twice is refused and nothing is written. An entry in the loop file stays one literal, never split. Turning triage off keeps them. `doctor`'s `maintainers` line names them whether triage is on or off. |
| `operator_agents` | `[]` | GitHub logins (at most 50, unique, lowercased; none a fixer, a reviewer or another seat's account) of agents that post as the operator's own account (#757). They count as maintainers (their comments reach the seats, they may hold a PR, `continue` and the fix label work for them) without being listed in `maintainers`, and they are named apart: `operator agent` in the seats' comment section, `explain`, `doctor`, `show`, and the weekly report (their holds on issue-fix PRs proposed in the report's window count as `agent hold`, only if a watchdog sweep observed it begin and the ledger write succeeded, both after the proposal (the report compares when the row was written with the proposal, not when the hold began, so a hold that began before the proposal but was first observed after it still counts): a hold released before a sweep sees it, or one whose ledger write failed, leaves no row; see [holding one PR](operations.md#holding-one-pr)). Set with `init`/`setup`/`set --operator-agent LOGIN` (repeat; `set --no-operator-agents` clears) or the settings form (comma-separated). The authorship check (`doctor`, `explain`) is separate from this list: it flags a commit shown as a seat's account that no seat turn pushed, and never blocks. |
| `toolchains_waived` | `[]` | Runtimes from the registry (`rust`, `node`, `go`) that this loop's repository needs but its seats review by reading instead. Without a waiver, a runtime the repository's root names (`Cargo.toml`, `package.json`, `go.mod` on the base branch) that the host's runtime file does not record fails `doctor`'s `toolchains:repo`. Unknown names are refused. Set with `set --waive-toolchain RUNTIME` (repeatable; `--no-waived-toolchains` clears) or the loop file; it is not in the settings form. |
| `fixer_scope_lock` | `false` | Strict JSON boolean (#482). Set with `init`/`setup`/`set --fixer-scope-lock on\|off`, the settings form or the loop file. On: a fixer push on a PR with open numbered findings (#475) may change the files those findings name, plus tests (`tests/`, `test_*`, `*_test.*`) and docs (`docs/`, `*.md`, `*.rst`, `*.txt`); any other changed file holds the push: nothing is written, the host records the extra files and sends one `held` notice listing them, and `status` shows the hold. `hermes dk retry --loop L --pr N` releases it for that head and those files; the fixer's next push of the head goes through. It runs in the broker's push path, so it does nothing while `unattended_fixer_push` is off (`show` says so), and it is not applied to conflict-merge or CI-fix pushes, nor to a PR with no open finding. |
| `bounce_before_review` | `true` | Strict JSON boolean (#2795). Set with `init`/`setup`/`set --bounce-before-review on\|off`, the settings form or the loop file. On: a fixer's head goes back to the fixer before a review verdict is spent on it when the PR's diff against its base changes code but no test file (a path `ci_fix.TEST_PATH` matches), or when the fixer's last answers mark a finding `not-fixed` (`request_review --findings`). At most two bounces per verdict; after that the review runs as before. A bounce is a fixer turn (it counts against the fixer's daily cap) and spends no verdict. Only takes effect with `unattended_fixer_push` on. Off: every fixer head is reviewed as it comes. |
| `adjudicator_approves` | `false` | Strict JSON boolean (#905). Set with `init`/`setup`/`set --adjudicator-approves on\|off`, the settings form or the loop file. On: the watchdog sweep acts on an `ACCEPT` ruling, as the adjudicator's comment login (`seats.adjudicator.login`). It checks all of these again, live, before **each** write: the PR's newest ruling is an `ACCEPT` at its current head, and it overruled one review, the reviewer's latest verdict at that head, a change request submitted before the ruling (a full second before, since GitHub dates reviews only to the second) (a shadow escalation's `ACCEPT` leaves an approval standing, so nothing is done); for the approval, the required checks are green at that head (the dismissal after it doesn't wait for them, #2402: the required checks still hold the merge, and a pending dismissal would hold the `update_behind` merge that may turn the head green); the diff touches no `human_paths` path and no human hold stands; no maintainer holds the PR; and it is open, not a draft, by an authorized fixer. The sweep **approves** the head, and records which review the ruling overruled; then it **dismisses** that one review, so a base that requires a review lets the PR merge. The dismissal follows in the same sweep once the posted approval reads back from GitHub, so the merge check turns green in that sweep (#2619); an approval GitHub doesn't show yet, or one left uncertain or refused, leaves the dismissal to a later sweep. Merging stays yours. Both messages link to the ruling's PR comment. When it was not posted as one, they name the host command that prints that ruling's full text, however old (`python -m diaktoros.run_supervisor rulings <ledger> <run-id>`). A newer verdict from the reviewer after the approval wins, and nothing is dismissed. Only the overruled review is ever dismissed: a change request from anyone else (a maintainer, the adjudicator itself, another reviewer account) or at another head, which GitHub also still counts, is left alone, and the merge check names it for you. Each write is recorded in the run ledger (`ruled_approvals`, a record per ruling) before it is sent, and never sent again. A later `ACCEPT` at the same head is acted on afresh, so an earlier one's refusal doesn't stop it, once any earlier write there that may have landed is settled. A lost response is `uncertain`, and so is a write the process was stopped in the middle of (a step left `posting` for over five minutes). The merge check stays red and says so until a later sweep reads GitHub and records it `posted` or `denied`. A refusal (a `human_paths` diff, a human hold at the head, an identity or PR the broker refuses) is `denied`, and the merge check shows its reason. A denied step is not retried for that ruling: once a human hold is cleared, a person (or a new `ACCEPT`) has to finish it. Red or running checks before the approval, a maintainer hold or an unreadable read (including a GitHub read the broker's identity or live-PR check could not make, #1704, such as a GitHub App identity's installation token that could not be minted, #2750) wait for the next sweep and write nothing. A missing token file is a refusal, not a wait. A wait on the broker's check is bounded (#2751): while it lasts the merge check names its reason, and once the same step's check has failed for an hour (with no gap of over an hour between two failures) the step is `denied` with that reason, for you to fix the credential. A check that passes starts the hour again. A wait that can't be recorded in the loop's state dir, or that a passed check can't clear there (the file can't be written or read, or the state lock can't be taken), makes the step `denied` at once with that cause, since nothing would bound it. The approval counts only while the ruling backs it (see *An approval on an ACCEPT counts* above). The adjudicator login needs write access to approve and dismiss. Off, or without the login: an `ACCEPT` is left to you (`show` says it is inert). |
| `adjudicator_file_issues` | `false` | Strict JSON boolean (#1864). Set with `init`/`setup`/`set --adjudicator-file-issues on\|off`, the settings form or the loop file. On: the adjudicator's ruling turn is told to ask for one issue per finding it rules valid but not blocking (on an `ACCEPT` every such finding it lets through; on a `REJECT` or `RESPEC`, those apart from what the next round must fix), with `broker_client file_issue`, checked exactly as the reviewer's are (title, body, labels from `triage.labels` with a type label, never the fix label; at most 3 a ruling). Asking never spends the ruling, and the seat posts nothing: each request is recorded in the run ledger. Once that run has ruled, the watchdog sweep files them as the **reader**, labelled `adjudicator-found`, headed "Follow-up to #N" with the verdict and head, so `fix_hold` holds each until the PR merges and its lineage is counted, as for the reviewer's. Not filed: a finding the reviewer or a shadow review already filed from the PR (`duplicate`); a finding the shadow review it ruled over asked for at that PR and head (#2209); both by the rule any filed issue is held to (#2809): a title close to the other's (85% alike), or the same file and overlapping lines cited first in both bodies with titles at least half alike. At the same place with titles 35% to 50% alike it is filed with a line naming the other ("May be the same finding as #N"). The ruling's copy of the shadow's is `duplicate` once the shadow's is `posted`, `unlabelled`, `uncertain` or itself a `duplicate`, even if `shadow.file_issues` was turned off since; while the shadow's is still to be filed the ruling's waits, and it is filed if the shadow's never is (`denied`, or only recorded while `shadow.file_issues` is off); while an issue with a close title is still being sent (a shadow's or an adjudicator's POST under way) the ruling's waits for its outcome rather than being dropped (#2585); a title an earlier request filed or may have filed is refused when the adjudicator asks, a shadow's still to be filed (while `shadow.file_issues` is on) takes the adjudicator's same title beside it as that fallback, and one that never will be filed gives way to it; one from a run that ended without a ruling (`denied`); any past 25 a day, which wait for a later sweep (a full day's bound stops only the POSTs, so a later one from a run without a ruling is still `denied`, #1982). A POST refused with nothing written is retried (up to 12 times); any other failure is `uncertain` and never replayed. Each one that ends `uncertain` or `denied` is named in the watchdog log with its reason (#1359). The reader needs Issues write. Off: the ruling's follow-ups stay in its comment. |
| `adjudicator_ruled_round` | `true` | Strict JSON boolean (#2793). Set with `init`/`setup`/`set --adjudicator-ruled-round on\|off`, the settings form or the loop file. On: an unfinished-work `REJECT` grants its ruled round (see *A ruled round* below). Off: every `REJECT` waits for the operator, as before. |
| `change_proof` | `false` | Strict JSON boolean (#1782). Set with `init`/`setup`/`set --change-proof on\|off`, the settings form or the loop file. On: before each reviewer turn, after the head is exported and before the turn budget starts, the host stages the PR's merge base and runs the test methods the PR adds or changes (found by comparing the two trees, at most `change_proof_max`) in the seat's sandbox: on the merge base with every file under the PR's test paths applied (its tests, fixtures and data files, and its deletions), where they should fail, and at the head, where they should pass; when they can't be applied faithfully (a test-path file where the base has a directory that isn't one, or the reverse), nothing runs. A test module that does not import on the base counts as failing there, and the reviewer is told so. A failure on the base counts whatever its cause, so a test that fails there only for want of a file the PR adds outside its test paths reads as proven. The verdict (proven, weak, unproven, no test changed, or not run) goes into the reviewer's host note; the rows, whose test ids are the PR's, follow the PR record. It is kept per head in the run ledger (`change_proofs`), so the shadow review and a re-review of the head read it rather than running it again; a run that could not happen (no sandbox, an unreadable merge base) is not kept, and the reviewer is told only which step failed and the error's type: the error's message can carry the PR's paths, so it goes to the host log. An issue fix's head whose fixer named its reproduction tests is left to that proof (#484). It informs and never blocks. It can't see a changed fixture or `setUp`, a test a subclass inherits, or anything but Python `unittest`. Off: nothing runs, and the reviewer proves it by hand |
| `main_flake_rerun` | `false` | Strict JSON boolean (#1784). Set with `init`/`setup`/`set --main-flake-rerun on\|off`, the settings form or the loop file. On: before a `main_red` notice, the watchdog reruns the failed jobs of main's head once when every failed required check looks like a flake: each failing test passed in a passed required job at the same head (a sibling shard or Python version), or each failure is a timeout (the job's own time limit, or a `TimeoutExpired`/`TimeoutError` traceback). It reruns as the first listed `maintainers` login the loop holds a token for (`tokens`), never a seat's login; that token needs Actions write on the repository. Nothing is sent while the rerun runs; green sends one routine `main_flaked` notice naming the test(s), and a second red sends `main_red` saying a rerun was tried. Once per main head, never on a PR; anything unreadable is no flake. Off: every red main is a `main_red` notice. |
| `update_behind` | `false` | Strict JSON boolean (#1785). Set with `init`/`setup`/`set --update-behind on\|off`, the settings form or the loop file. On: a loop PR (not a review-only author's, which is `review_only_update`) that GitHub reports as `behind` is brought up to date by the host, in the sweep and in the conflict scan a merge starts. It merges only when no turn of the PR is queued or in flight, the fixer owes no answer to a change request at the head, the head is not held for a person or escalated, and no adjudicator's ACCEPT at the head is still being acted on (its approval or the dismissal of the change request it overruled not yet settled, #2364); then it merges the base's tip into the head as the fixer seat and pushes the merge commit with a lease on the head (the same isolated merge as `review_only_update`). Only a clean merge with no workflow change is pushed; one that is not is remembered for that (head, base tip) and not tried again, the tip being the one the merge fetched (it may have moved since the sweep read it). A merge left out because the base changed workflow files is a person's to make (#2621): `ready`, the merge check and `explain` name it, with GitHub's update (`gh api -X PUT repos/<repo>/pulls/<n>/update-branch`, as a maintainer) as the next step, and one `held` notice goes out per head and base tip. They name it only at the PR's own head and base sha, as GitHub reports them, so a new head or a new base tip clears it (a base tip the host has not tried yet, say one that reverted the workflow change, is plain `behind` until the sweep tries it). They read the record of the declined pair (`behind-updates.json`, even one a long base name cut short), so a decline recorded before this was added is said too. **The approval carries over** only when both hold: the head before was ready to merge but for being behind (the reviewer's approval at it, or the adjudicator's on its ACCEPT ruling, #2364, and nothing else `ready` names: CI, the shadow, a hold, a change request still to dismiss), and the merge is an exact tree identity: the base's new commits touch no path the PR changed, and the merged tree is the base's with the PR's diff applied. The host then records the new head as carried from the old one (`carried-approvals.json`) before it pushes, so the reviewer gate queues no review there, and `ready`, the merge check, `explain` and the shadow count the approval at the new head; CI must still pass there. The record is read against the PR's live reviews: a dismissed or superseded approval at the old head carries nothing. GitHub itself moves an approval to the merged head after a clean base merge; the adjudicator's approval read there still counts when the carry records link it, by its review id, back to the head its `ACCEPT` was ruled at (#2402), and no verdict from the reviewer or the adjudicator was left after it at any head on the way (a change request stays where it was submitted, and voids the moved approval as it would have there). Anything short of that is reviewed as usual, and a merge sends one `updated` notice saying which. GitHub reports `behind` only when the base requires branches to be up to date, so without that rule nothing is merged; `doctor` checks it and the fixer's push access. Needs `unattended_fixer_push`. |
| `change_proof_max` | `null` | Changed test methods `change_proof` runs per head, whole number 1-50; `null` = 20 (#1782). Past it the first ones (in file order) run and the reviewer is told how many there were. Set with `init`/`setup`/`set --change-proof-max N` (`set` 0 = the default), the settings form, or the loop file. |
| `provider_breaker_failures` | `null` | Turns in a row on one account that a provider error killed before the account is held, whole number 0-20; `0` = off, `null` = 3 (#1155). A failed turn counts when the inference proxy recorded an HTTP error from the provider or an unreachable upstream, never the proxy's own refusal. The hold is the provider-unavailable one (15 minutes, doubling up to 2 hours; see [operations](operations.md#pacing-usage-windows-and-daily-caps)): every seat on that account waits, spending no retry. Any other failure of a turn that ran resets the count, and a success clears it (a turn that never reached the provider leaves it). `retry --seat <seat> --clear-hold` reopens it by hand. Set with `init`/`setup`/`set --provider-breaker-failures N` (`set ''` = the default), the settings form, or the loop file. |
| `review_only_update` | `false` | Strict JSON boolean (a successful push sends an `updated` notice). A review-only PR that conflicts after a merge always gets one notice per head naming the merged PRs (read from the base's commit subjects, so a direct push ending in `(#N)` is counted as a PR too, and the notice says so; a reference of more than 10 digits names no PR, which the notice does not say, #2440), the conflicting files (a host dry merge, nothing pushed) and the commands. `true`, with `unattended_fixer_push` on, also lets the host push a clean merge of the base into a same-repository review-only branch with a lease on the head it read, then one notice ("merged into #N at sha; review resumes"). A real conflict, a workflow change or a fork gets the notice only; a `behind` PR held back by a workflow change is named in `ready`, the merge check and `explain`, with one `held` notice per head and base tip (#2621), sent from the cached dry merge even while a turn of the PR waits (the push still waits). **It can push only a PR GitHub reports as `behind`**: a conflicting (`dirty`) PR is never a clean merge, and GitHub reports `behind` only when the base requires branches to be up to date (`strict_required_status_checks_policy` in a ruleset, or "Require branches to be up to date" in classic branch protection). Without that setting on the base, which includes `coe0718/diaktoros` today, the setting never pushes and only the notice applies; `doctor` says so (or says it could not read the rule). The watchdog assesses a conflicted review-only PR once per (head, base tip): a dry merge that ran is cached for that pair, so a later sweep does not repeat the assessment's fetch and dry merge until the head or the base moves. An attempt that stopped for a reason about the pair after the dry merge ran (a workflow change, a real conflict, a merge that is not clean) is remembered too and is not retried. A stop that is not about the pair (unattended pushes off, a broker refusal, a failed push, or a push whose own fetch met a base that moved since the dry merge, #2621) keeps the cached dry merge but is attempted again on the next sweep. The cache saves the assessment's fetch and dry merge only. A retry that is an authorized update attempt (the setting on, unattended pushes on, and the broker's pre-fetch checks passed: seat and token mappings, a safe branch ref, and the live PR still open, not a draft, at the same head and base, same-repository and by a review-only author) calls the update, which fetches the branch and the base again and computes its own merge before it pushes. A retry that stops before that point fetches nothing: while unattended pushes are off the sweep does not call the broker's update at all, and a broker refusal before its fetch ends the attempt there; both are tried again on the next sweep. **What is not cached:** a fork branch (or a PR with no branch) never gets a dry merge, so nothing is saved for it: every sweep assesses it again (the conflict notice itself is still sent once per head), but it never fetches or pushes. A dry merge that could not run (the broker refused it) is not saved either, and neither is anything while the base tip is unreadable: each sweep then repeats the dry merge until the tip can be read. It never pushes while a turn of the PR is queued or running, as `update_behind` does not: the merge would move the head out from under a queued review, which is then cancelled (#2468). Both look at the run ledger when the sweep picks the PR, and again just before the push: that second look also takes a short hold on the PR in the ledger, in the same transaction. A turn queued while the merge was built stops the push (the next sweep tries again), and while the hold stands no turn of the PR is claimed: one queued meanwhile waits, then reads the moved head, and a review cancelled that way is asked for again at the new head. A claim whose GitHub reads overlapped a hold waits too, even if the push landed before it commits, so no turn starts at the head the push replaced; a head that moves between a review's claim and its launch cancels it the same way. A hold is released when the push lands or fails, and one left by a process that died holds nothing after 5 minutes. With no run ledger yet, the push creates it before taking the hold. Turning it on needs `--acknowledge-branch-push` (`init`, `setup`, `set`); `doctor` checks the pushing token can push. |
| `review_only_cap` | `null` | Verdicts per review-only PR, whole number 1-1000; `null` = `cap`. At the cap the reviewer declines with nothing spent until `hermes dk review --pr N --another-round` grants one more verdict on the current head, or, with `review_only_rerequest_grants` on, a maintainer's re-request on GitHub does. |
| `review_only_rerequest_grants` | `false` | Strict JSON boolean (#2496). Set with `init`/`setup`/`set --review-only-rerequest-grants on\|off`, the settings form or the loop file. On: at a review-only PR's `review_only_cap`, a `review_requested` for the reviewer seat from a maintainer (`maintainers`, the operator or `operator_agents`) grants one more verdict, as `review --another-round` does: once per head and verdict count, so repeated requests change nothing, and never for a head that already has a verdict (push first). Each grant is announced first, by an urgent `granted` notice naming who re-requested (never held for a digest), and takes effect only once the observer ledger records that notice delivered: a failed, uncertain or unfinished POST grants nothing yet (the gate's decision says which, and how to settle an uncertain one; a failed one, which never reached the gateway, is resent by the sweep while attempts remain and by a maintainer's re-request whatever they are), and the first gate pass that finds it delivered, such as a re-request after the sweep resent it, writes the grant. With no observer feed, a muted one, a route the gateway can't deliver to (`urgent_route` when one is set, since `granted` is urgent and goes there), or `observer.events` leaving out `granted` (add it to an existing list), a re-request grants nothing; `show`, `doctor` and the gate's decision say so. The cap notice and `explain` name the re-request as a way past the cap. GitHub can't tell a person's click from a token's call, so anything holding a maintainer's token (an agent posting as you) can grant a round too; `doctor` (`rerequest-grants`) says so. At the cap the host removes the reviewer's pending request (as the fixer seat, audited), since GitHub sends nothing for a re-request of a reviewer still pending (#2620). Off: only `--another-round` lifts the cap, and the author's own re-request at the cap is still no bypass. Needs a reviewer GitHub can request: a GitHub App reviewer can't be, so there only `--another-round` grants. |
| `review_only_daily` | `null` | Reviewer turns per local day on review-only PRs, whole number 1-1000; `null` = no cap. A separate pool: review-only turns count only against this cap, and other reviewer turns only against `daily_turns`, so neither spends the other's allowance (unset: review-only turns count against `daily_turns`). `seat_daily_tokens` stays shared by every reviewer turn. Once spent they wait until midnight. Upgrade note: with both set, the reviewer can run up to `daily_turns` + `review_only_daily` turns a day. |
| `fixer_check` | `""` | One command, one printable line of at most 500 characters (chain several with `&&`). Fixer and issue-fix turns are told to run it from `/work` with `CHANGED` set to the paths they changed (space-separated), and make it pass before they publish, besides the tests they touched: name the checks CI always runs (a lint, a suite-wide guard test) so a fix doesn't go red on them. `""` names none. A check can use `$CHANGED` to pick the tests that depend on the change; this repository's own is `python3 tests/affected.py --run $CHANGED` (#362), which runs the dependent test modules and the harness within a time budget. Set with `init`/`setup --fixer-check`, `set --fixer-check` (`''` clears it) or the settings form. Alongside it, every fixer turn gets a host-written registry checklist (#577): what else to update when a change adds a CLI command or flag, an observer event, a doctor check, a setting or a broker refusal, and the test that checks each. A fix round lists only the kinds its PR's diff adds; issue-fix, CI-fix and conflict turns list them all. |
| `attribution` | `true` | Strict JSON boolean. Adds footers to the loop's own reviews/comments/PR descriptions where applicable and an `Automated-By:` commit trailer. `false` adds neither. It does not rewrite manual posts. |

While unattended fixer pushes are off, a changes-requested verdict is held for the operator: no fixer ledger row, worker, or model turn starts. The command below is the supported policy-change path; `set` and `apply` do not change this switch.

```bash
hermes dk fixer-push --loop "<loop-id>" --enable --acknowledge-pr-race
hermes dk fixer-push --loop "<loop-id>" --disable
hermes dk set --loop "<loop-id>" --attribution off
```

Enabling is **host-operator consent**, not proof that a PR owner or repository maintainer consented. The acknowledgement concerns the unavoidable race between checking a live PR and publishing. CLI policy writes serialize with broker admission/final push checks; uncoordinated manual edits are not an equivalent authorization mechanism. Opt-in does not upgrade old runs into write-authorized ones. See [Security](security.md) before enabling it.

### A maintainer's comment on a PR re-arms its ended fix turn

When the newest verdict at a PR's head requests changes and the fix turn there ended without pushing (failed, or cancelled by policy or an operator), a maintainer's comment on the PR re-arms that turn (#2025). It is the step `hermes dk unstick` would take, decided by the same rule: a maintainer's hold, a spent cap, a ruling, a review-only author, fixer pushes off or a turn already queued leave it alone, and `retry`'s refusals (a run that may have written, a moved head) still apply. The re-armed turn reads the comment with the PR's other maintainer comments (#666). Only a comment written after the turn ended counts, never a seat login's or a stranger's.

It does not depend on `comment_webhook`. The watchdog sweep reads the comments of each open PR whose fix turn ended at its head, however long ago. Its work is bounded by the open PRs: it reads a PR only when GitHub shows it was updated since the turn ended and since its last read (`pr-reply-reads.json`), at most 10 a sweep, the least recently tried first. So a lost delivery or a failed read is picked up by a later sweep, and a PR whose reads keep failing never starves another. GitHub stamps comments in whole seconds, so a comment stamped in the second the turn ended counts as after it. With `comment_webhook` on, the comment acts when GitHub reports it. Each comment acts at most once: `pr-replies.json` in the loop's state records it before the re-arm and marks it done after, and one attempt at a time holds `pr-replies.lock` from that record to the re-arm. A record left by an attempt that failed or crashed is settled against the run ledger by the next attempt, never while its own attempt still runs. If the file is there but unreadable, no comment acts until it is repaired (the sweep says so).

## Adjudication

| Key | Default | Accepted value and behavior |
|---|---|---|
| `adjudicator` | `{}` | Disabled unless it has a route. A profile-only block normalizes to disabled; a nontrivial route-less block is refused. |
| `adjudicator.route` | None | Enables an isolated ruling when the cap is spent, or when the operator escalates a PR sooner with `escalate --pr N`. The legacy gateway route remains silent: it does not run a credential-owning adjudicator agent. |
| `adjudicator.profile` | `default` when enabled | Profile used to resolve the ruling model; installation requires independence from both working seats. |
| `seats.adjudicator.login` | Unset | Optional fourth GitHub identity used **only** to also post the ruling as a PR comment. Needs its own token mapping and private file. The comment goes on a fixer's PR and on a review-only author's (#2755: there it is the only record of the decision on GitHub, and it starts no fixer turn), at the live head the ruling was made on. A cap ruling's comment is refused once that head has been approved; a shadow escalation's is not, since the reviewer's approval is what the shadow review disputed. The observer feed's `ruling` notice and the operator notice link a posted comment; the operator notice waits for the comment while the ruling's run can still deliver it, and a run that ends or is lost first releases it as interrupted or POST unknown. |
| `seats.adjudicator.concurrency` | `1` | Independent capacity, not inherited from loop concurrency. |
| `seats.adjudicator.turn_budget_s` | Loop budget | Ruling-turn budget override. |
| `seats.adjudicator.daily_turns` | No cap | Optional local-day cap, 1–1000. |
| `seats.adjudicator.daily_tokens` | No cap | Optional local-day token budget, 1–10,000,000,000. |
| `seats.adjudicator.max_steps` | `40` | Agent step ceiling for a ruling turn, 8–200. |

`seats.adjudicator` accepts only `login`, `concurrency`, `turn_budget_s`, `daily_turns`, `daily_tokens`, and `max_steps`. Its profile and enabling route belong in the separate `adjudicator` block, not in that seat object.

```json
{
  "adjudicator": {
    "route": "<adjudicator-route>",
    "profile": "<adjudicator-profile>"
  },
  "seats": {
    "adjudicator": {
      "login": "<adjudicator-login>",
      "concurrency": 1,
      "turn_budget_s": 1200,
      "daily_turns": 10
    }
  }
}
```

This is a fragment: merge it into the existing loop without replacing the working seats, and add the adjudicator's token path. Omit `login` and its token entirely for operator-only rulings.

`init --adjudicator-route` and `setup` (which asks "Adjudicate a PR whose rounds are spent? Profile") create the route at install. On an existing loop, turn adjudication on or off with `set`:

```bash
hermes dk set --loop "<loop-id>" --adjudicator-profile "<profile>"   # route <id>-breach; --adjudicator-route NAME overrides
hermes dk set --loop "<loop-id>" --adjudicator off                   # removes the route and block; markers and rulings stay
```

It writes the route through the same path `init` uses (ownership check, intent record, gate shim) and the `adjudicator` block. Then add the optional comment identity:

```bash
hermes dk set --loop "<loop-id>" \
  --adjudicator-login "<adjudicator-login>" \
  --token "<adjudicator-login>=<absolute-adjudicator-token-file>"
```

`set --adjudicator-login ""` clears the comment identity. A settings form's blank identity instead means “leave unchanged.”

The gate writes a durable breach marker, then enqueues a ruling keyed by `breach:<rounds>` at the head. The worker rechecks PR state, draft/base/head/author, spent cap, approval, and marker before exporting the head read-only. The adjudicator may record one `ACCEPT`, `REJECT`, or `RESPEC` ruling through the broker; it never merges, pushes, or submits a review. A `REJECT` also gives its kind (#2793): `unfinished`, when both sides agree on the goal and the findings and the work is incomplete, with 1 to 10 `--must` items the next round must do; or `disagreement`, when they disagree about the work itself. The broker refuses a REJECT without one, or an ACCEPT or RESPEC with one, before the ruling is spent, so the adjudicator resubmits. The ledger keeps both (`rulings.kind`, `rulings.must`), the PR comment ends with them, and the `ruling` notice names the kind and the item count, never the items' text. The host records the ruling, issues the observer notice, and optionally posts the PR comment. The watchdog's operator outbox carries every ruling's reason even with no feed, a muted feed, or event filtering.

**An approval on an ACCEPT counts (#905).** If the adjudicator's comment login (`seats.adjudicator.login`) approves a head whose newest ruling on that PR is `ACCEPT`, the loop counts that approval as the head's verdict, just like the reviewer's. `ready`, the `diaktoros/review` merge check and `explain` then stop waiting for a person, and no seat treats the head as needing a fix or another review. GitHub keeps counting the reviewer's change request until that review is dismissed (with a required review, only a dismissal or that reviewer's own approval lifts it), so the merge check stays failing until then and names the review. The ruling backs the approval only on its own PR and head: it must be the PR's newest ruling, so a later ruling on another head voids it, even if the branch returns to that commit. A ruling judges a commit, not a push: if the branch moves away and is force-pushed back to that exact commit with no ruling in between, the ruling still stands, because the code it judged is the same. A ruling on another PR at the same commit backs nothing and cancels nothing. An approval by that login counts for nothing at a head with no ruling, or whose newest ruling is `REJECT` or `RESPEC`; once the same login posts a later change request there; when the review doesn't name its PR (`pull_request_url`); and when the run ledger can't be read. With `adjudicator_approves` on, the watchdog posts the approval and the dismissal itself (see the table above); otherwise a person can.

**A ruled round (#2793).** When the cap is spent and the adjudicator rules `REJECT` with `--kind unfinished`, the ruling already says what the next round must do, so the host grants that round on its own instead of waiting for the operator. It does so once per PR, only on a fixer's PR with unattended fixer pushes on, and only while `adjudicator_ruled_round` is on (the default). The ruling's own delivery queues a fixer turn at the ruled head, keyed `ruled:<ruling time>`; the watchdog sweep queues the same turn if that delivery did not. The turn's prompt carries the must-do list as its work order and tells it to work from that list alone. Its claim and launch check that the ruling is still the PR's newest at that head, and it answers the change request at the head like any fix turn, so its push needs that verdict to stand. Once the round is granted, the PR's cap is one higher at every head after the ruled one, so the head the round pushes is reviewed instead of handed straight back to the adjudicator; the ruled head itself keeps the loop's cap, and its breach marker still parks it for every other turn. A change request after the round reaches the raised cap and goes to the adjudicator again. A second unfinished `REJECT` finds the round spent and is the operator's, as is a `disagreement`, a `RESPEC`, a review-only author's PR, and any `REJECT` on a loop with fixer pushes off. An upheld shadow review keeps its own fix (`shadow:`), not a ruled round. A run ledger that cannot be read grants nothing and leaves the loop's cap.

Without a route, only the marker is written and the operator decides what to do; run `set --loop ID --adjudicator-profile PROFILE` (above) to add adjudication later. Failed enqueue leaves `delivery-pending` for watchdog retry while the head is still held (verdict count at the cap, or an operator escalation); once a raised `cap` or a dismissed verdict ends that, the watchdog clears the pending marker (unless a delivery is in flight) and the head is judged by the ordinary stall scan again; ledger uniqueness deduplicates re-delivery. An ambiguous ruling-comment POST is `uncertain` and is never posted again. The watchdog sweep settles it from the PR (#2909): a comment by the login the POST went out as that names the ruling's run (`run <id>` in its header) is recorded `posted` with its id, so `explain`, the merge check and the notices link it. With no such comment ten minutes after the outcome became unknown (GitHub's listing can lag a POST), it is recorded `denied` (not posted). A ruling from before the posting login was recorded is left `uncertain`: with that login unknown, no comment can be shown to be its own. An unreadable PR leaves it for the next sweep, behind the rulings not yet checked. A comment left `posting` is settled the same way once its run has ended (succeeded, failed or cancelled; a lost run held `uncertain` may still record the outcome), and its ten minutes start then. Nothing is posted.

## Observer configuration

The `observer` block is an optional **delivery-only feed**, not a model seat. It consumes no seat slot and has no agent on its route. `{}` or an absent block means no feed. See [Observer](observer.md) for notices, destination binding, and delivery recovery.

| Key | Default | Accepted value and behavior |
|---|---|---|
| `observer.route` | None | Required for a hand-written active feed. CLI `init`/`set` can generate `<id>-observe` when only a profile is named. |
| `observer.profile` | `default` | Hermes profile supplying the delivery destination. |
| `observer.deliver` | `telegram` | Gateway-supported real delivery target, such as `telegram` or `discord`. `init`/`set` refuse `log`: a delivery-only file/log destination cannot provide the feed. |
| `observer.events` | All 22 events | List or comma/whitespace-separated string. Missing or empty means **all**, not none. Normalization lowercases, deduplicates, and sorts strings. Unknown names remain stored without a misconfiguration warning; unknown-only input silently matches no transitions. Use the event names below. |
| `observer.urgent_route` | unset | Second delivery-only route for urgent notices (`failed`, `held`, `escalation`, `ruling`, `stall`, `conflict`, `main_red`, `stale_approval`, `human_paths`, `protection`, `ci_declined`, uncertain); must differ from `observer.route`. Unset: one feed. `urgent_profile` and `urgent_deliver` default to the feed's. |
| `observer.digest_min` | `0` | Positive integer minutes batch routine notices (urgent ones are never batched) for a watchdog flush. Unparseable/non-positive values silently normalize to immediate mode, not a misconfigured feed. CLI flags require integers. No explicit upper bound. |
| `observer.weekly_report` | unset | A weekday and a UTC time, `mon 09:00`, at which the watchdog sends the week's report to the feed (see [observer](observer.md#weekly-report)). Normalized to lower case. An unreadable value in the file misconfigures the feed (said by `status`); `init`/`set` refuse it by name. The settings form's **Weekly report** field is `init`'s default for a new feed and what `apply` pushes (`off` clears it; blank leaves the loop's value; refused for a loop with no feed). Blank or missing: no weekly report. |
| `observer.mute` | `false` | Stop delivery while retaining configuration. Use a JSON boolean: this lenient loader uses truthiness, so the string `"false"` is truthy and would mute it. |

| Event | Transition |
|---|---|
| `opened` | Initial look at opened, ready-for-review, or reopened PR. |
| `handoff` | Fixer pushed and requested review. |
| `verdict` | Changes requested: fixer queued or held for the operator under push-off policy. |
| `approved` | Reviewer approved. |
| `escalation` | Durable breach marker written (the spent cap, or an escalation for a ruling before it); next is adjudication or the operator. |
| `ruling` | Isolated adjudicator recorded a ruling; the reason also reaches the operator outbox. Sent after the PR comment (`seats.adjudicator.login`), it links a posted comment or says it was not posted or its POST outcome is unknown (#2755). A ruling whose run ended or was lost before it was sent gets it once from the operator outbox drain, saying how far the comment got. |
| `stall` | Watchdog reports a quiet/stuck head. |
| `closed` | PR merged or abandoned and cleanup attempted; sent only for PRs this loop worked on (reviewed author, or breach, transition, queue or observer-ledger state). |
| `triaged` | Issue triage ended (labels, none fit, skipped, denied, uncertain). Links the issue. |
| `fixing` | Fix label handed an issue to the fixer, or the handoff was held. Links the issue. |
| `fixed` | Issue-fix write ended: PR opened/review requested, a posted plan or question (waits for a maintainer; next: you), could-not-fix comment, or uncertain. Links the issue. |
| `failed` | Any isolated run's first failed attempt and its terminal failed/uncertain state. Links the issue for triage and issue-fix runs. |
| `held` | A run waiting on its seat's daily cap, its provider's usage window, or an unavailable provider (#1325): when it resumes, and how to run it sooner: a raised cap, or `retry --seat <seat> --clear-hold` for a closed account (#619). Once per hold. Also a behind PR the host will not bring up to date because the base changed workflow files (#2621): GitHub's update-branch, as a maintainer, once per head and base tip. Also an install left paused by a `migrate` that died before it finished (#1077): the marker file and `hermes dk migrate`, once per loop per interrupted run. |
| `conflict` | A loop PR no longer merges into its base (GitHub reports a merge conflict): once per head. Urgent tier. |
| `ci_failed` | A required check is red at a loop PR's current head: once per head (and again when its red is attributed to the merged base, or no longer is, #2790), naming the failed check(s) and linking the run. |
| `updated` | With `review_only_update` on, the host merged the base into a review-only PR's branch and pushed it (clean merge only); or, with `update_behind` on, into a loop PR that fell behind, saying whether its approval carried over (#1785). |
| `main_red` | A required check is red at the head of the base branch: once per main head, naming the failed check(s) and the PRs merged since main's last green head (marked partial when GitHub truncated the compare; read from commit subjects, so a direct push ending in `(#N)` is counted as a PR too, and the notice says so; a reference of more than 10 digits names no PR). Urgent tier. |
| `stale_approval` | A loop PR is approved at head H, and a required check at H is then red, cancelled, or never reported within 30 minutes of the approval: once per PR and head. Urgent tier. |
| `human_paths` | The reviewer would approve, but the diff touches a `human_paths` glob (or is too large to list), so the approval is left to a person: once per PR and head. Urgent tier. |
| `ready_set` | The set `hermes dk ready` lists changed (including becoming empty): once per change, found by the watchdog sweep; the first sweep records it silently. Routine tier. |
| `protection` | A branch protection rule or ruleset that may cover the base changed, and the base no longer requires a check the loop expects (`required_checks`, and `diaktoros/review` when posted): once per set of lost checks, naming them. Only with `protection_webhook` on (#683). Urgent tier. |
| `ci_declined` | A CI-fix turn declined to push because no push of this PR fixes the failure (only a file over a size limit, or a function over one it can't split keeping what it does, fails: `size-limit`, #1737; or a failure outside the PR), or a conflict-resolution turn declined a file it cannot resolve honestly (`needs-a-person`, #2034), labelled by which (`CI fix declined, no push` or `conflict resolution declined, no push`, #2667) and naming the kind, the fixer's reason and the maintainer's move: once per run, and only once the reason was posted or its POST's outcome is unknown (#1526). Urgent tier. |
| `main_flaked` | With `main_flake_rerun` on, a red main head that looked like a flake was rerun once and passed: once per main head, naming the test(s). Routine tier (#1784). |
| `granted` | With `review_only_rerequest_grants` on, a maintainer's GitHub re-request granted one more verdict on a review-only PR at its cap: once per head and verdict count, naming who re-requested. Urgent tier (#2496). |
| `retargeted` | A stacked child retargeted to the base at the same head has its old reviews quarantined and its fresh review queued: once per retarget head. One whose fresh review could not be queued is a `stall`. Routine tier (#2153). |
| `shadow` | A shadow review ended at a head the reviewer approved (#1424): approved (with the merge check's state; routine tier), disagrees (with whether it was sent for a ruling; urgent tier), or, with `shadow.escalate` on, ended with no verdict (urgent tier). Once per shadow run and outcome; nothing on a head the reviewer did not approve. |

```bash
hermes dk set --loop "<loop-id>" --observer-profile "<observer-profile>"
hermes dk set --loop "<loop-id>" --observer-route "<observer-route>"
hermes dk set --loop "<loop-id>" --observer-events "verdict,escalation,closed"
hermes dk set --loop "<loop-id>" --observer-digest-min 30
hermes dk set --loop "<loop-id>" --observer-mute
hermes dk set --loop "<loop-id>" --observer-unmute
hermes dk set --loop "<loop-id>" --observer-disable
```

A malformed feed is deliberately not a loop-load failure: unusable shape/missing route is reported as `misconfigured`, while seats can continue. Notices carry transition metadata and a PR link, not PATs, signing secrets, diffs, or review bodies. The destination can still reveal private repository metadata; choose its audience accordingly.

Delivery is durably keyed by transition. Only definite **pre-POST** failures with explicit retryable evidence receive automatic retry, up to three attempts. A failed/ambiguous POST, stale delivery claim, or legacy failure without that evidence becomes `uncertain` for reconciliation; “HTTP 500” is not proof that nothing was delivered. Disabling/muting stops sending but does not erase owed records or their original destination binding. Re-enabling onto another host, route, profile, or target is refused while those records remain unsettled.

## Issue triage and issue fixes

`triage` is off by default. An enabled block uses an `issues` webhook and `gate_triage.py`; it is separate from review events. See [Issues](issues.md) for enablement, label creation, and maintainer handoff.

```json
{
  "triage": {
    "route": "<triage-route>",
    "profile": "<triage-profile>",
    "authors": ["<issue-author-login>"],
    "labels": ["<allowed-label>"],
    "max_labels": 3,
    "comment": false,
    "login": "<triage-login>"
  }
}
```

| Key | Default | Accepted value and behavior |
|---|---|---|
| `triage.route`, `triage.profile` | Required when enabled | Non-empty route/profile; the profile supplies the model. |
| `triage.authors` | Required | Non-empty list of non-blank author logins, trimmed/lowercased/deduplicated. Other authors are ignored before a model sees their issue. |
| `triage.labels` | Required | 1–100 case-insensitively distinct label names, each 1–50 characters without surrounding whitespace, commas, braces, backticks, or control characters matched by the loader. Only these labels may be applied. |
| `triage.max_labels` | `3` | JSON integer 1–10, not a boolean or string. Maximum labels applied to an issue, and to an issue the reviewer files: with `1` and a list that has both kinds, a filed issue gets its type label and no priority label (a list of only types or only priorities takes one of them). |
| `triage.comment` | `false` | Strict JSON boolean; enables one optional comment of at most 1000 characters. |
| `triage.login` | Reviewer seat login | Identity performing labels/comments; requires its own mapped token with `issues: write`, never the reader. It need not be a separate fourth adjudicator account. |
| `triage.fix_label` | Unset | Maintainer-applied label that hands an issue to issue-fixing. Same label syntax; must **not** be among `triage.labels`, so triage cannot authorize its own fixes. |
| `triage.auto_fix_labels` | Empty (person-only trigger) | Labels from `triage.labels` (never P0, P1 or P2) that hand an issue to the fixer automatically, host-side, after the triage write is recorded; the triage seat never applies `fix_label`. Needs `fix_label`. The lineage depth, held-for-unmerged-PR and already-claimed-by-a-PR guards apply; an issue also labelled P0–P2 is never offered. Set with `triage --auto-fix-label`, the settings form (`auto_fix_labels`) or the loop file. |
| `triage.auto_fix_daily` | 25 | Automatic issue fixes per loop per local day, 1–1000; separate from the fixer's turn cap, and it holds a hand-off once spent. Needs `auto_fix_labels`. Set with `triage --auto-fix-daily`, the form (`auto_fix_daily`) or the loop file. |
| `triage.maintainers` | Moved | Where an older loop file kept `maintainers` (#1222). It still loads as it always did (any non-empty strings, each kept as one literal, never split on commas; no length limit): the list is moved up to the top-level `maintainers` (joined with any list already there, and the joined list loads again unchanged), and the next write of the loop file saves it there and drops it here. Turning triage off no longer clears it. |
| `triage.fix_daily_turns` | 10 | Issue-fix turns per local day, JSON integer 1–1000 (`triage --fix-daily-turns N`; 0 there restores the default). Issue fixes are **always** capped: each opens a new PR, so the per-PR verdict cap never bounds how many happen (#247). |
| `seats.triage.concurrency` | `1` | Whole number at least `1`. |
| `seats.triage.turn_budget_s` | Loop budget | 60–14400 seconds. |
| `seats.triage.daily_turns` | No cap | JSON integer 1–1000. |
| `seats.triage.daily_tokens` | No cap | JSON integer 1–10,000,000,000. |
| `seats.triage.max_steps` | `24` | Agent step ceiling for a triage turn, 8–200. |

Only the listed keys are allowed in `triage`. `seats.triage` accepts only `concurrency`, `turn_budget_s`, `daily_turns`, `daily_tokens`, and `max_steps`; put its identity in `triage.login` and model profile in `triage.profile`.
The turn budget must be edited in the loop file. Concurrency is set with `--triage-concurrency` on `set`, `init`
and `setup`, or with the settings form's `triage_concurrency`; the `triage` command exposes `--daily-turns` but no
capacity or budget flags.

### Issue-fixer inheritance

An authorized handoff uses the runtime seat `issue_fixer`, but that seat has no independent persisted configuration:

- Profile/model and GitHub write identity come from the fixer.
- Capacity is one issue fix at a time, independently of fixer concurrency.
- Turn budget is the fixer's: `seats.fixer.turn_budget_s` (`set --fixer-turn-budget`), else loop `turn_budget_s` (#2754).
- No daily cap is inherited from `seats.fixer.daily_turns`.
- Agent steps **are** the fixer's: `seats.fixer.max_steps` (default 80) applies to issue fixes too.
- It creates only a fresh branch `diaktoros/issue-N`, not an existing branch.
- It requires enabled triage, a configured `fix_label`, and `unattended_fixer_push: true`.

Do not add `seats.issue_fixer` and expect it to tune this behavior: normalization does not retain it as a configurable seat. Its inference resolution uses the fixer seat; the runtime override seat names likewise do not include `issue_fixer`.

## Shadow reviews

A shadow review runs a second reviewer model on a head the real reviewer was queued for, in no-write mode. It authorizes with live reads, records what it would have submitted, and posts nothing. The recorded reviews are for comparing models on the same PRs. Nothing in the loop decides from them.

```json
"shadow": {"profile": "shadow", "every": 5},
"seats": {"shadow": {"daily_turns": 10}}
```

- `shadow.profile`: the Hermes profile shadow reviews run as. Its model and account are the shadow's. Without it, shadow reviews are off. Doctor fails a shadow that runs as the reviewer's own profile: it would compare a model with itself, and a 429 on the shared account would hold the real reviewer.
- `shadow.every`: shadow one in this many reviewer turns, 1-1000, default 5. The choice is made from the repo, PR and head, so a redelivered event chooses the same way.
- `shadow.always_paths` and `shadow.never_paths` (#1788): choose by what the PR changes rather than by sampling alone. A PR that changes a path matching an `always_paths` glob gets a shadow review at every head, whatever `shadow.every` says: name the code where a missed bug is a bad write or a leak, such as `["src/auth/*", "deploy/*"]`. A PR that changes only paths matching `never_paths` gets none, for example `["docs/*", "*.md"]`. Any other PR is sampled by `shadow.every`. The globs match like `human_paths` (`*` also matches `/`). A renamed file counts under both its names, and a path in both lists counts as an always path. The changed paths are GitHub's file listing for the PR, read once per head as the reader. A read that fails shadows the head when the loop has always paths (it may change one), and otherwise samples; a listing GitHub cut short (3,000 files) is treated the same way, since it may leave an always path out. The choice is kept per reviewer turn at a head, so a redelivery chooses the same, and a new turn at the same head (a retarget's fresh review, whose base and so whose file listing changed) chooses again; a change to either list or to `shadow.every` makes it again at the next reviewer turn queued there. `explain --pr N` says which it was and why; `status` lists the newest. With neither list set nothing is read, and sampling is exactly as before. At most 50 globs a list.
- Set them with `hermes dk set --loop ID --shadow-profile P [--shadow-every N] [--shadow-always-path GLOB ...] [--shadow-never-path GLOB ...]` (`--no-shadow` turns it off; `--no-shadow-always-paths` and `--no-shadow-never-paths` clear a list), with the same flags on `init` and `setup`, or with the settings form's *Shadow review profile*, *Shadow one in N reviews*, *Always shadow these paths* and *No shadow when only these change* (`apply` pushes them; `off` as the profile turns it off).
- `seats.shadow`: the seat's limits, like any seat's: `daily_turns`, `daily_tokens`, `turn_budget_s` (default: the loop's), `concurrency` (default 1, never the loop's) and `max_steps` (default 100, not the reviewer's 60: another model may explore more before it submits). There is no route, login or token: a shadow never writes.

A shadow turn gets the reviewer's prompt and change view at that head, minus any review posted after it was queued (the real one included). GitHub stamps reviews to the whole second, so a review from the second the shadow was queued in, or with no readable time, is left out too (#1684).

**It runs only on a head its reviewer turn approved (#1647).** The shadow's row is queued with its reviewer turn, on a findings snapshot taken before that turn's row exists. When the shadow is claimed, it reads from the run ledger, with no GitHub read, what that same reviewer turn decided (same PR, head and turn key):
- **A confirmed APPROVE:** it runs.
- **A change request, or a reviewer turn that succeeded without a verdict:** it is skipped (`cancelled`, "shadow review skipped: …"), with nothing spent. On a head the reviewer sent back, a second opinion decides nothing, because the PR isn't ready either way and the fixer pushes a new head. A week of the ledger had about 46% of the shadow's tokens spent on such heads.
- **A reviewer turn that failed, or that an operator or the push policy cancelled, without a verdict:** it waits, if that turn never wrote. A redelivered event or `hermes dk retry` can re-arm that same turn, and if the turn then approves, the shadow runs on that approval. A moved head or a closed PR ends the wait, as it does for any shadow.
- **A reviewer turn that ended and can never be re-armed:** it is skipped. That is a turn cancelled because a review already answers its head ("superseded: reviewed at this head by …"), or one that may have written. `retry` refuses such a turn, and a redelivered event re-arms it only to be cancelled again, so a wait would hold the head for ever.
- **A newer reviewer turn at the same head:** it is skipped. That newer turn's shadow is the one that counts, so an older approval never runs a shadow on a head since sent back.
- **A review receipt that can never confirm:** it is skipped ("the reviewer's review at … was never confirmed"). That is a receipt left `posted` (the review is on GitHub, but its PR was closed, made a draft or retargeted under it), or one still `claimed` on a reviewer turn that has ended, such as an uncertain turn an operator reconciled. A wait would hold the head for ever, because nothing confirms such a receipt.
- **Anything still in flight** (the reviewer's turn running, its review being claimed or confirmed, an uncertain or unreadable record): it is held ("held: waiting for the reviewer's verdict") and polled again like a CI hold, for as long as that lasts. There is no time bound. A bound would end it with the head clear, and a late APPROVE would then be green with no shadow review.
- **Then CI, as for any shadow:** it waits while a required check runs, is missing or can't be read, and gives the head up past the CI wait. That wait's clock starts when the reviewer's APPROVE was confirmed, not when the shadow was queued. Otherwise a slow verdict could spend the CI wait before CI is first read, and one unreadable CI answer would then end the shadow with the head clear.
- **If the findings snapshot can't be taken before the reviewer is queued:** the reviewer isn't queued either, since its shadow would be missing, and the gate holds the event (#2634). A snapshot taken later could already hold the review's own findings. A later event queues the reviewer and its shadow once a snapshot can be kept.
- **If a shadow's row is already queued and its snapshot is gone (#1139):** the gate does not queue it again. It takes no new snapshot and re-arms nothing, and the log says why. A snapshot taken now would be the live findings ledger, which the real review may have changed. `hermes dk retry --seat shadow` refuses the same row for the same reason. The snapshot has to be that reviewer turn's own: snapshots are kept per PR, head and reviewer turn, so a snapshot another turn took at the same head does not count for the row of an earlier turn, and neither the gate nor `retry` re-arms it on that one; the shadow's broker reads its own turn's snapshot too, never another's. A new turn at a head whose earlier turn still has a snapshot takes its own. The row is looked up in the ledger of the supervisor the shadow is submitted to. Snapshots written before they were kept per turn (key `PR:head`, no turn on record) are never used: nothing shows which row they belong to. After an upgrade, `retry` and the gate refuse a shadow row that had only such a snapshot, and a new head gets a fresh shadow. A shadow still running then has no snapshot of its own, so its broker refuses its verdict rather than judge it on the live findings ledger, where an approval its snapshot forbids could pass. It ends without a review, which holds nothing, as for any shadow that ends so. A reviewer turn queued again at the head (a redelivery, or one `retry` re-armed) takes no snapshot either, when its shadow row exists and that row's snapshot is gone: the snapshot it would take is the live ledger's, and the shadow row would then pass `retry`.

Its row is open from the moment the reviewer is queued, so with `shadow.escalate` the head holds the whole time, including while the reviewer's APPROVE is being posted.

A reviewer row with no shadow row (one from before shadow rows were written with it, or one first queued while its head was not sampled) gets one whenever that reviewer turn is queued again while the turn is sampled: by a redelivered event that re-arms it or finds it still waiting to start, and by `hermes dk retry` (#2072, #2076, #2627, #2628). Its findings snapshot is taken as for a new reviewer row, and its row is written in the same transaction that re-arms or redelivers the reviewer's, so the head never shows a re-queued reviewer with no shadow to wait for. That holds even when a worker claimed or launched the reviewer turn between the snapshot and that transaction (#2634): the shadow row still goes in, as long as the turn has not begun to post its review. A reviewer's findings are recorded only after its review receipt is claimed, so the snapshot holds none of its own. A turn that had already begun to post before the event could decide is left as it is, like any turn queued while unsampled. A shadow row already there is left as it is (above). When the shadow is owed but can't be queued (its findings snapshot can't be written, or `retry` can't read the loop's configuration to tell whether it is owed), the reviewer turn is not armed without it: `retry` is refused, and a redelivered event leaves a failed turn failed and fails one still waiting to start or only claimed (it never ran), with the reason on the row. The same holds when the snapshot is kept but the shadow row can't be written (its insert fails, or the transaction's commit does): the reviewer row is stopped in the same transaction, or in a fresh one after a failed commit, and the gate holds the event. One already launching or running is stopped, and its review receipt is refused from then on, so nothing it posts can approve the head; it ends `cancelled` with that reason, not as an operator's cancel, and `status`, `explain`, the Desktop and `hermes dk retry` offer it. A turn an operator already asked to stop is left as it is: an event never changes its cause, and an operator's cancel of a turn stopped for its shadow makes the stop the operator's, so no event re-arms it. The gate then holds the event, and a later event, or `retry`, re-arms the turn with its shadow once a snapshot can be kept. `retry` takes that snapshot only after every other check passes. A snapshot counts as the turn's first only once its shadow row is in the run ledger, so one left by a refused or rolled-back attempt (a retry, a redelivery or a new turn whose rows failed to write) is taken again by the next attempt, and its shadow is judged on the findings when its row is written. A shadow row whose snapshot is gone still gets no new one (above).

It is not part of the loop:
- it never occupies the PR, so the real reviewer and fixer never wait for it, and it waits for nothing of theirs except its own reviewer turn's verdict (above);
- it claims no seat and marks no head in flight;
- it pages nobody when it fails, and a failed one is not retried: it is a lost sample, not stuck work (a closed usage window still waits for its reset, which costs nothing);
- `stats`, `retry` (unless `--seat shadow`) and `escalate` leave it out.

**Holding the PR (`shadow.escalate`, #1004).** Off by default. With it on, a PR is **not ready
to merge** while the shadow review of its head is still running, or after that review requested
changes. `hermes dk ready` and `explain` say which (and `explain` won't recommend merging it);
the ready-set notice leaves it out of the set. It needs `shadow.every: 1`,
because a head blind sampling skips would have no second review to hold it, or a
`shadow.always_paths` list (#1788): then every head of a PR that changes an always path is
shadowed and held, a PR that changes only never paths is not, and any other head is held only
when `shadow.every` samples it (a later head of the same PR may not be). A head with no shadow
review to wait for is not held when it has a single reviewer turn: one queued before escalate was
on, or a shadow run that ended without a review, or a loop whose run ledger doesn't exist yet
(`explain` notes it). A head with an earlier turn's shadow is different (see the active reviewer
turn, below). A shadow run
queued after the newest review of the head, such as a re-review, holds until it lands, even past
an earlier approval. The hold judges the **active reviewer turn** (#1683), the newest reviewer run at the head, by its turn key: only a shadow queued with that turn counts. After a same-head re-review (`review --reconsider`), an older turn's finished shadow review never clears the newer turn; the head holds ("the newest reviewer turn has none queued yet") until the newer turn's own shadow has a review. That includes a newer turn whose shadow run ended failed, cancelled or skipped without a review: it is no second opinion, so the head still holds. If the newest turn's shadow is never queued or never produces a review, the head holds until `shadow.escalate` is turned off (`set --shadow-escalate off`, which clears the hold), a push gives the PR a new head, or a newer reviewer turn at the head gets a shadow review of its own. A newer turn there is a maintainer's review request after the fixer disputed the verdict, a review after the verdict was dismissed, or a same-head retarget's fresh review. Each has its own turn key and its own shadow choice, so it may get no shadow, and then the head still holds. Another `review --reconsider` is refused there (one per head), and a plain `review` at a head that already has a verdict is refused ("head … already has a reviewer's verdict"), so it queues no new reviewer turn and no new shadow. A ledger with no reviewer run at the head (from before the shadow rows carried turns) counts every shadow at the head, as before. A run ledger that exists but can't be read holds, because unknown isn't ready. Set it with `set`/`init`/`setup --shadow-escalate on|off`, the settings form's *Shadow
review holds the PR*, or the loop file.

**The ruling.** With an adjudicator configured, a head where the reviewer **approved** and the
shadow review **requested changes** is sent to the adjudicator once. The shadow's own finish
sends it, and the watchdog sweep does too if the shadow finished before the reviewer. The ruling
prompt says the head is approved and includes the shadow review as host-recorded data. An
approval a stale check no longer backs (#473, `stale_approval`: a required check at the head went
red, was cancelled or never reported) sends nothing (#1117): `ready` and `explain` already deny it,
and the prompt would call the head approved. The check reads the finding the previous watchdog
sweep left, so a head can go for a ruling in the one sweep before the finding lands. The head goes
once the finding clears: no required check at the head is red, cancelled or missing any more (a
check still running is not a finding). A sweep that fails, or cannot read the PR's reviews or CI,
keeps the last finding, so the finding can land or clear more than one sweep late.
- **ACCEPT** overrules it: the hold lifts, and `ready` and `explain` treat the approval as standing.
- **REJECT** upholds it (#1004 part 3). The hold stays, and the shadow's findings go to the fixer as a
  turn of their own (`shadow:<ruling time>`), as a changes-requested verdict would. Its prompt
  carries the shadow review and the ruling as the work order. It is claimed, launched and allowed
  to push only while that same ruling still stands at the head. A ruling that changes, or a head
  that moves, ends it. The pushed head is reviewed fresh by the reviewer and the shadow. The
  ruling's own delivery queues the turn, and the watchdog sweep does as a backstop (same key, so
  never twice). Nothing is queued on a loop without unattended fixer pushes, or on a review-only
  author's PR: there the decision stays yours. `ready`, `explain` and the ruling's notice say the
  same (#1353): where the fixer takes the findings, none reports "a person decides" or "your
  decision" (the PR stays not ready on the shadow hold, and `explain`'s next step is the fixer's
  push), until that `shadow:<ruling time>` turn ends with no fix pushed and no watchdog sweep
  re-arms it: then the decision is yours, and `explain` names the retry or a fix by hand (#2564);
  elsewhere all three leave the ruled head to you. That holds with `shadow.escalate` off too: the
  fix is still queued, and with no shadow hold to keep the head not ready, the ruling's escalation
  line does, saying the fixer answers it (#2269).
- **RESPEC** keeps the hold, and the decision is yours.

If a later shadow review at the same head requests changes again after the ruling, that review goes for a ruling of its own.

**Filing its issues (`shadow.file_issues`, #914).** Off by default. A shadow review runs in no-write
mode, so an issue it asks to file is recorded in the run ledger (`shadow_issues`), checked exactly as
the reviewer's would be: a title, a body, labels from the loop's triage list and never the fix label,
and, when that list holds a label that is not a priority (`bug`, … rather than `P0`, `P1`, …), at
least one such type label. A shadow filing with no type label is refused as the reviewer's is, and
nothing is recorded; a list of priorities only cannot ask for a type, so none is required there.
The shadow gets the same "accepted" a filing gets. With `file_issues` on, the watchdog sweep files
each one once the real review exists at that head:
- **Who files it:** the **reader**, not the reviewer, since the reviewer didn't find it. So the reader
  needs issue write access (a PAT with `repo`, or a reader App with Issues: Read and write).
- **How it reads:** it's labelled `shadow-found`, and opens with a line naming the shadow model, the
  PR and the head.
- **Its labels:** GitHub silently drops the labels a new issue is created with when the token
  can't set them (push access), so any it drops are added right after, with the labels endpoint.
  If they still don't land, the issue stays filed (never again), the watchdog log names the
  labels and why, the broker audit records the gap, and its `shadow_issues` row is `unlabelled`,
  not `posted`. Only a 403 (not a rate limit) from the labels endpoint is reported as the reader
  needing permission to label issues; a write that got no answer (a timeout) is reported as an
  unknown outcome (check the issue's labels), and any other failure is named as it is.
- **A refusal with nothing written:** if the broker refuses it before sending anything (no reader
  identity, a repository mismatch, a reader token file that is missing or unreadable), or GitHub answers the POST with a 4xx other than 408 (a reader App without
  Issues write gets 403; the status is the response's own, never one named in an error text), no issue exists, so it stays `recorded` with the reason in its `error`,
  the watchdog log names it, and each later sweep tries again, so fixing the permission is enough. The refusals are counted (`shadow_issues.attempts`): after 12 of them (about 3 hours at the default 15-minute watchdog interval) the issue is `denied`, with the last reason in its `error`, and no sweep tries it again. A reader that never gets Issues write therefore loses its waiting findings instead of re-sending them for ever.
  A POST that timed out or failed in transit (whatever the error text says), got a 408, a 5xx or an answer that isn't an issue is `uncertain` and is never
  replayed, since GitHub may have created it; the watchdog log names it with its reason, so you can
  check GitHub for it (#1359). A refused one is retried each sweep, up to that bound, and takes no
  room under the daily cap.
  An `uncertain` filing does not reserve its title against the reviewer (#1360): if the reviewer
  later files the same finding from that PR, its filing goes ahead, and the uncertain row stays
  in the ledger (still never replayed) under a title key that steps aside. A filing confirmed
  `posted`, or one still being sent, keeps refusing the reviewer's title.
  A filing the sweep was stopped in the middle of (left `posting` for over five minutes, as for
  the adjudicator's approvals) is settled by a later sweep (#2585): if its POST was never sent,
  it goes back to `recorded`, counted as a refusal, and is filed later; if it may have been, it is
  `uncertain` and named in the watchdog log, as above. A sweep that was only delayed, not
  stopped, finds its claim ended when it resumes and sends nothing.
- **What's skipped:** an issue the reviewer already filed from that PR is marked `duplicate` and
  never filed, and so is one an adjudicator ruling over this shadow review already filed at that
  PR and head (`adjudicator_file_issues`, #2603). Either counts when its title is close (85%
  alike), or when the same file and overlapping lines are cited first in both bodies and the
  titles are at least half alike (#2809); at that place with titles 35% to 50% alike the shadow's
  is filed with a line naming the other ("May be the same finding as #N"). For instance the ruling's
  fallback, filed while `file_issues` was off, is not filed again once it is turned back on. While
  that ruling's copy is being sent the shadow's waits for its outcome.
- **Limits:** at most `shadow.issues_daily` a day per loop, counted over a rolling 24 hours (#1515;
  whole number 0-1000, default 25, `0` = no cap). Issues over the cap stay `recorded` and wait for a
  later sweep. A full cap stops only the POSTs: the sweep still goes through every waiting issue,
  so one behind the cap is still marked `duplicate` or dropped (#1982). The setting needs a shadow profile and does nothing while `file_issues` is off; a loop
  file without the key gets 25. An unreadable review files nothing that sweep, and a head the
  real review never reaches is dropped after 7 days (`denied`, named in the watchdog log, #1359).
- **In the report:** `hermes dk report` and the weekly report count the filed ones per shadow
  model, and how many were later fixed (an issue-fix PR the loop proposed for it merged; a fix
  made outside the loop is not counted): see [`report`](commands.md#report).

Set it with `set`/`init`/`setup --shadow-file-issues on|off`, the settings form's *File the shadow's
issues*, or the loop file. The cap is `set`/`init`/`setup --shadow-issues-daily N`, the form's
*Shadow issues a day*, or `shadow.issues_daily` in the loop file.

A ruling answers the shadow review its prompt showed, not whichever review is newest when the ruling lands: the host records that review's run id with the ruling (`rulings.shadow_run`), and the hold, `ready`, `explain` and the sweep's re-escalation all count an ACCEPT against that review only. A second shadow review that lands during the adjudicator's turn therefore stays held and is sent for its own ruling. A ruling recorded before this column existed has no run id and is matched by time, as before.

Without an adjudicator, the hold just waits for you.

It reviews only code CI has passed, which is stricter than the reviewer. It waits, with nothing
spent, while the PR conflicts or a required check is running, cancelled, missing or unreadable,
whatever `review_after_ci` says (the reviewer waits for running checks only with it on). It never
reviews a red head: that shadow is cancelled, and the fixed head gets its own. And it never reviews
unfinished CI after the hour's wait; it gives that head up instead.

Its records are the `shadow_reviews` table in the run ledger (run, PR, head, model, verdict, body, and whether the broker would have authorized it or left an approval to a person under `human_paths`). `hermes dk report` and the weekly report set each one beside the real review at the same head: see [`report`](commands.md#report). For one PR, `hermes dk explain --pr N` prints a `shadow:` line per shadow review (model, head, would-be verdict, the real reviewer's verdict there and whether they agree, its first findings), and the Desktop PR drawer shows the same under *Shadow reviews*. A failed shadow run appears in neither `status` nor the drawer's stuck list: it is never one to act on (`retry --seat shadow` re-arms it).

## Plugin settings and safe application

The desktop renders `plugin.yaml`'s `config_schema` under **Capabilities → Plugins → diaktoros**. `diaktoros/config/settings_form.py::SETTINGS_SCHEMA` mirrors the manifest; tests check agreement. Settings are per Hermes profile and written through Hermes's configuration writer. See [Operations](operations.md) for the settings workflow.

| Setting | New-loop default | Loop destination |
|---|---|---|
| `cap` | `3` | `cap` |
| `reviewer_concurrency`, `fixer_concurrency` | `1` each | Working-seat capacities; placement rules below. |
| `shadow_concurrency`, `triage_concurrency` | Blank | `seats.shadow.concurrency` / `seats.triage.concurrency` (>= 1); the loop default never reaches these seats. Inert while the loop has no shadow profile / no issue triage. Blank keeps the loop's own value. |
| `clone` | Blank | `clone`; blank preserves an existing clone. |
| `base` | `main` | `base` |
| `grace_min`, `ttl_min`, `inflight_ttl_min` | `35`, `45`, `10` | Same loop timer keys. |
| `turn_budget_s` | `900` | Loop budget; explicit seat budgets still win. |
| `reply_settle_seconds` | `120` | `reply_settle_seconds`; `0` starts a reply-woken fix turn at once. |
| `host` | Blank | Gateway origin; blank preserves an existing explicit host. |
| `reviewer_profile`, `fixer_profile` | Blank | Working-seat profiles; agent display name follows only when no explicit name exists. |
| `reviewer_login` | Blank | `seats.reviewer.login` and `reviewer_seat` together. |
| `fixer_login` | Blank | `seats.fixer.login`. |
| `reviewer_token_file`, `fixer_token_file` | Blank | `tokens` entry for the selected login; path only, with metadata checks before writes. |
| `adjudicator_profile` | Blank | `adjudicator.profile`, only on a loop already having an adjudicator route. |
| `adjudicator_login`, `adjudicator_token_file` | Blank | Optional adjudicator comment identity/path, only when an adjudicator route exists. |
| `review_after_ci` | `false` | Overlay targets `review_after_ci` when explicitly named. |
| `ingress`, `ingress_app` | Blank | `ingress` (`repo-hooks` or `app-webhook`, any case) and `ingress_app` (an App's bot login); blank keeps the loop's own. |
| `merge_check` | Blank | `merge_check` (`auto`, `on` or `off`, any case); blank keeps the loop's own value. |
| `fix_ci` | `false` | Overlay targets `fix_ci` when explicitly named. |
| `required_checks` | Blank | `required_checks`, split on commas outside parentheses; blank keeps the loop's own list. |
| `review_only` | Blank | `review_only`, split on commas; blank keeps the loop's own list. |
| `maintainers` | Blank | `maintainers`, split on commas; blank keeps the loop's own list. |
| `operator_agents` | Blank | `operator_agents`, split on commas; blank keeps the loop's own list. |
| `generated` | Blank | `generated`, entries split on `;;`; blank keeps the loop's own list. |
| `ci_coverage` | Blank | `ci_coverage`, entries `CHECK=COVERS` split on `;;`; blank keeps the loop's own map. |
| `prices` | Blank | `prices`, entries `MODEL=INPUT/CACHED/OUTPUT`, `MODEL=subscription` or `MODEL=subscription:INPUT/CACHED/OUTPUT` split on commas; blank keeps the loop's own table. |
| `fixer_check` | Blank | `fixer_check`; blank keeps the loop's own check. |
| `attribution` | `true` | Overlay targets `attribution` when explicitly named. For an explicit signing change, use `set --attribution on` or `off` for the named loop. |

Use `hermes dk set --loop "<loop-id>" --attribution on` or `--attribution off`
to change signing, then verify `status`.

For a new loop, CLI flags and supplied settings contribute to its initial values. For `apply`, absent, blank, or whitespace-only form values mean **not set here**, not “reset to schema default.” An empty form leaves an existing loop's numbers and identities alone. Form booleans accept `true/on/yes/1` and `false/off/no/0`; loop JSON booleans remain strict. Invalid setting conversions can fall back to schema defaults before loop validation; do not use that as input validation for hand edits.

Concurrency placement is significant:

- Both seat values explicitly set and equal: write their value as loop `concurrency`, remove redundant seat pins.
- Both explicitly set and different: loop default is `1`; only seats differing from it carry pins.
- Only one set: change only that seat's pin; leave loop capacity and the other seat alone.
- Neither set: leave all capacity values unchanged.

Allowlists, route names, reader identity, roots, marker grace, cooldown, the per-seat `daily_turns` caps and unattended push consent are not settings-form subscriptions. The form can't create the observer or triage block; on a loop that has them it sets only the weekly report time, the issue-fix and auto-fix caps and the auto-fix labels. A form does not own all repositories.

```bash
hermes dk settings
hermes dk apply --loop "<loop-id>" --dry-run
hermes dk apply --loop "<loop-id>"
hermes dk apply --loop "<loop-id>" --while-busy
```

### Identity changes are staged

Installation/application checks profiles, allowlist membership, identity/file distinctness, credentials, and route ownership before writing. An installed route is the loop's to rewrite when it runs one of its role's gates (an older release's included) and either carries this version's gate prompt or is held by the loop's `route-intent.json` with the live route's gate, profile and secret — so a release that rewords a prompt does not lock `apply` out of the loop's own routes, even when the seat's profile has moved in the config since the route was written, while a route re-created under a recorded name with another secret is still refused. Profile existence/allowlist checks can be scoped to the roles being changed for legacy compatibility; do not mistake a successful numeric-only update for a full installation audit. `apply` checks the resulting reader separation even when it did not move the reader.

Moving a profile changes its webhook path (`/p/<profile>/webhooks/<route>`), so `apply` first reads repository hooks, snapshots owned routes, rebinds and reads routes back, updates and reads matching hooks back, then writes loop config. Failed writes/readbacks attempt rollback; incomplete rollback is reported for manual repair. Other loops' routes/secrets are not rewritten. `init` also restores previous owned state after partial route-installation failure.

`apply` refuses identity/token-path moves for a live seat unless `--while-busy` explicitly overrides that protection. The old run finishes under the identity it started with. Numeric changes are not protected by this busy-seat guard; they do not change an existing row's recorded budget. A dry run previews changes; it is not proof that live hooks or providers will work.

Use `doctor` for preflight, `status` for mapping/registry drift, and `selftest` only when ready for its live credential/provider probes. Ordinary `doctor` is read-only; `doctor --repair` is a different, state-changing operation. See [Troubleshooting](troubleshooting.md).

## Runtime file and seat models (`diaktoros-runtime.json`)

The isolated worker requires a private regular host runtime file at `$HERMES_HOME/diaktoros-runtime.json`. `setup` detects and atomically writes it with mode `0600`, preserving usable chosen paths and existing model overrides. Missing/invalid runtime configuration is a fail-closed hold, not permission to dispatch a gateway agent.

```json
{
  "source": "<absolute-hermes-source-path>",
  "venv": "<absolute-hermes-venv-path>",
  "runtime": "<absolute-python-installation-path>",
  "rust": "<absolute-rust-toolchain-path>"
}
```

| Key | Requirements and detection |
|---|---|
| `source` | Hermes Git checkout with `run_agent.py` committed in HEAD (turns snapshot HEAD, not the working tree; `doctor` checks this, `selftest` catches it in `sandbox:snapshot`). Detection uses the imported `hermes_cli` location, then the virtualenv's parent. |
| `venv` | Has `bin/python` and `bin/hermes`. Detection tries the running interpreter's prefix, Hermes on `PATH`, then checkout `venv/` or `.venv/`. Packaged Hermes may run on a bundled interpreter outside this venv. |
| `runtime` | Directory containing both the venv interpreter's literal symlink target and its resolved installation. Detection finds their common installation root, not `/`. This path is bound at its same absolute location in the sandbox. |
| `rust` | Optional on Linux: absent or `""` is none, and nothing is mounted at `/opt/rust`. A seat then runs only a cargo already on its PATH (the Hermes venv, a recorded Node, `/usr`). The host does not work that out from the filesystem: for a Rust head it runs one short probe in a sandbox mounted as the turn's is, asks which `cargo` and which `rustc` the PATH finds (each on its own), whether each runs and what each one's sha256 is, and fetches crates with those two files only when the host's copies have the same digests. So the seat builds with the cargo the host fetched with, and a cargo that is shadowed, dangling or unmounted in the sandbox is never the basis for telling a seat it can build. With none found, the seat is told so and told to confirm it with `cargo --version` before treating the build as unavailable. A recorded toolchain is asked about the same way, mounted at `/opt/rust` as the turn mounts it (#2841): `/opt/venv/bin` is ahead of `/opt/rust/bin` on a seat's PATH, so a `cargo` or `rustc` in the Hermes venv is the one a seat runs, and the host fetches with that pair, not the recorded one. The question is asked with everything a turn puts on PATH mounted (the venv, the recorded toolchain, Node and Go), since any of them can hold a `cargo`. With a toolchain recorded the host fetches only on a confirmed pair. If the seat's pair is one the host cannot identify, if no pair runs there, or if the question gets no answer (the sandbox did not start, or the probe timed out), it fetches nothing and tells the seat which, and the seat is told to check with `cargo --version`. `doctor`'s `runtime:rust:seat` shows which it is: verified when a seat runs the recorded pair; a warning that names the pair when it is shadowed; a warning when the pair cannot be identified or the question got no answer; a mismatch when the recorded toolchain does not run in a seat. The native macOS backend is asked too. It has no mount namespace, so its answer is two host paths, taken when each is a file under a root the turn reads. A recorded path without `bin/cargo` fails `setup`, `doctor` and `selftest`, and `setup` never drops it on its own: only `--rust ""` records none. Detection prefers rustup's default, then stable/available toolchains, then a system cargo prefix; not the `~/.cargo/bin` rustup proxy. The experimental native macOS backend still requires it. |
| `node` | Optional (#1149): the Node install root seats get read-only at `/opt/node`, with `/opt/node/bin` on their PATH, so `node --version` and `node --test <file>` work in a turn. Absent or `""` is none. `setup` detects it in your shell (`~/.hermes/node`, `~/.local/bin/node`, then `node` on PATH). The seat's PATH holds only `/usr/bin` and `/bin`, so a Node there (`/usr`) is recorded but needs no mount, while one in `/usr/local` or anywhere else is mounted. A home directory or credential store is never a Node root, checked on the real directory a link names, and the real directory is what is mounted. A mounted root's `bin/node` must be reached by relative links that stay inside it: a seat sees only that directory, at `/opt/node`, so an absolute link (or a loop) is refused. Re-running `setup` refreshes it: `--node PATH` chooses one and `--node ""` records none, else the Node detected now is recorded, else the recorded one is kept while it still works. Updating the plugin doesn't change it; while the file records no Node (the key absent or `""`), `doctor` warns when your host has one outside `/usr`, and with a Node recorded it checks only that one (#2488). A `/usr` Node stays on every seat's PATH whether or not it is recorded, so `""` doesn't take it away; a recorded Node that is mounted comes ahead of it on that PATH and is the one seats run. |
| `go` | Optional: the Go install root seats get read-only at `/opt/go`, with `/opt/go/bin` on their PATH. Absent or `""` is none. The recorded path is resolved first, and that real directory is what is checked and mounted: a link to a home directory or a credential store is refused as that directory. Because the Go root is always bound whole, a root must pass two tests. It must be a Go distribution: its top level has a `VERSION` file naming a go release, as every Go distribution's does (record the directory `go env GOROOT` prints), so a home or a profile directory with a `bin/go` in it is not one. And it must be nowhere a seat may not see, with no exemptions (Node's rule lets `/` and `/usr` through; Go's does not): not the filesystem root; not a directory that is or contains a home (the operator's or anyone's under `/home` or `/Users`), the Hermes home, or `/root`, `/etc`, `/var` and the like; and not anything inside a credential store (the Hermes home, `~/.ssh`, `~/.gnupg`, `~/.aws`, `~/.config`, `~/.kube`, `~/.docker`). An install elsewhere in a home (`~/sdk/go1.23.4`, a version manager's directory) is that install and is fine. `bin` must be a real directory and `bin/go` a real, executable file, because the root is mounted under another name and a link out of it, or back to its host path, dangles in the seat. `doctor`'s `runtime:go` is verified only by a seat's sandbox: this root's binary is first on the seat's PATH, `go version` runs, and a one-file program that imports only the standard library builds there (a root whose `src` or `pkg/tool` is not reachable at `/opt/go` runs `go version` and builds nothing, #2851; the cold build takes a few seconds); with no sandbox to ask it is undecided, never verified on the host's word. A root that fails any of this is not mounted, and `setup` and `doctor` say why. Detection tries `/usr/local/go`, then the `go` on `PATH`, each resolved to its real tree. Go runs offline in a turn (`GOPROXY=off`, `GOTOOLCHAIN=local`, caches in the `/tmp` scratch), and the host fetches no modules. |

The worker never looks for Node itself: it runs with a clean `PATH` and `HOME` that hide your install, so seats get only the Node this file records, plus a system one (`/usr`) the sandbox already sees (#1149, #685). A recorded Node that is gone mounts nothing (a logged note, never a failed turn). `doctor` and `selftest` (`runtime:node`) run `node --version` inside a seat's sandbox, found on the seat's `PATH` as a turn finds it, for the recorded Node, or, with none recorded, for the host's Node when it is a system one (`/usr`), and report its version. These are warnings: a Node that runs on the host but not there (a script whose interpreter, or a binary whose loader or libraries, the sandbox lacks), another `node` ahead of it on the seat's `PATH` (in the venv's or the Rust toolchain's `bin`), and a host where no sandbox can start. A Node elsewhere on the host (not `/usr`) that the file does not record, while it records none (absent or `""`), is a warning: re-run `setup` to give it to seats. With a Node recorded, only that one is checked, and another Node on the host is not mentioned (#2488). A `/usr` Node is verified in a seat as it is, whether it is the recorded one or, with none recorded, the one found on the host (#2486); a seat that cannot start or run it is a warning, as above. With no Node, `runtime:node` is a reported skip (doctor) or warning (selftest), and JavaScript suites stay unverified. Nothing is downloaded, and a seat can't choose it.

`source`, `venv` and `runtime` are mandatory non-empty strings; `node` and `go` are optional, and so is `rust` on Linux; on macOS a file with no `rust` is refused when it is read, before any turn is launched or counted (#2845); extra top-level runtime keys are rejected. Path-shape parsing does not prove the installation is usable: detection/selftest check the filesystem and interpreter. Use absolute paths. Unlike GitHub token-path helpers, runtime host paths are not generally tilde-expanded by consumers.

### What a repository needs

The runtime file says what this host has. What a loop needs comes from its repository: `doctor` reads the root of the base branch with the reader's token and looks for each registry runtime's manifest.

| Runtime | Root file that means the repository uses it | Recorded with |
|---|---|---|
| Rust | `Cargo.toml` | `setup --rust PATH` |
| Node | `package.json` | `setup --node PATH` |
| Go | `go.mod` | `setup --go PATH` |

`toolchains:repo` is a mismatch when the repository needs a runtime the runtime file does not record, and its fix line names the way out for each one: how to install it on this host, how to record it (`setup --<runtime> PATH`), and then one waiver command for the loop so seats review those languages by reading. That is a single `set --loop ID --waive-toolchain …` naming every missing runtime and the ones the loop already waives, because the flag replaces the list.

The install line is a suggestion: `doctor` runs nothing. When the base branch names a version, the line gives it with where it was read: `rust-toolchain.toml` or `rust-toolchain` (the `[toolchain]` table's `channel`), `.nvmrc` or `.node-version` (the first line that is not a comment), or `go.mod` (its `toolchain` line, else its `go` line, which is said to be a minimum). A file longer than 256 KiB is not judged. A version is printed only when it is a plain release number or a Rust channel name, so nothing else a repository writes in those files reaches the line. For Rust and Node with a version, the suggestion is the project's own release of exactly that; without one, this host's package manager (`apt-get`, `dnf`, `pacman` or `apk` as root, or `brew`), or the project's download page. For Go the suggestion is always the upstream archive from `https://go.dev/dl/`, unpacked into a directory of its own outside every credential store, because a Go root is mounted whole and only that layout is known to work there. Having `setup` do the install itself is #2838.

`setup` runs this check even when a current onboarding record lets it skip `doctor`: what a repository needs is not a recorded fact, and a base branch can gain a `go.mod` after the record was written. A mismatch stops setup before arming.

A seat is told about these runtimes at the start of its turn, ahead of the PR's own text, and only what the host did. For Go that is mounted: what the host read at the head's root and checked no further (a `vendor/modules.txt` exists; `go.mod` has or has no `require` directive; or `go.mod` is longer than the 256 KiB the host reads, in which case "no require" is not said of it), and to run the builds and tests that apply and report what happened. The host does not decide whether a failure is the sandbox's missing network or the change itself. For a runtime the host does not mount, waived or not: that it mounts none, the command that confirms it (`go version`, `node --version`, `cargo --version`), and that the "review by reading" guidance applies only if that command does not answer, and only to that runtime's part of the change. The host never tells a seat a build will fail or succeed.

### Reasoning effort

A seat thinks as hard as its own Hermes profile says: `agent.reasoning_effort` in the profile's `config.yaml` (`minimal`, `low`, `medium`, `high`, `xhigh`, `max`, `ultra`, or `none`), read with the seat's model and written into the sandboxed Hermes's config for every turn (#874). Unset, the turn takes Hermes's default (`medium`). Doctor's `model:<seat>` line names it (`· reasoning high`), refuses a value Hermes would not accept, and the ledger records what each turn's first request actually asked for (the thinking level, #513: `budget:<tokens>`, `effort:<level>`, `off`, or `adaptive` for a Claude request using adaptive thinking without an `output_config.effort`; Claude's adaptive thinking is read from `output_config.effort`, #1929; a `thinking` of type `disabled` or an `enabled` one with a positive `budget_tokens` decides first (`off`, `budget:<tokens>`) whatever `output_config` holds; otherwise an `output_config` or `effort` that is malformed or explicitly `null` is recorded as unknown, NULL, never `off`, #2461).

Before #874 the sandbox config had no `agent:` section, so no seat's setting reached its turns: a reviewer set to `high` reviewed at `medium`, and a Claude-subscription fixer sent no reasoning at all.

### Model precedence

For reviewer, fixer, adjudicator, triage and shadow, resolution is:

1. Runtime `seats.<seat>` override, if explicitly present.
2. The seat's selected Hermes profile.
3. Legacy runtime top-level `model`, `upstream`, and `key_file`, only if profile resolution fails.

The normal path is each profile's model, resolved with Hermes's own provider/auth logic in a separate host child process. That child starts with a fresh environment, rather than inheriting another seat's key. Credentials remain in the host inference proxy; sandbox configuration contains the resolved model and local bridge with a dummy key. Change a profile's model with:

```bash
hermes -p "<seat-profile>" model
hermes dk models --profile-name "<seat-profile>"
hermes dk models --seat reviewer --loop "<loop-id>"
```

An unresolved seat never borrows another seat's credentials. With no explicit/legacy override it fails before its turn proceeds; the reason is recorded in the run ledger. Legacy fallback is warned about because all falling-back seats share one model/key.

### Explicit model overrides

A runtime `seats` object permits only `reviewer`, `fixer`, `adjudicator`, `triage` and `shadow`. Each override must contain **exactly** these three non-empty strings:

```json
{
  "seats": {
    "reviewer": {
      "model": "<model-id>",
      "upstream": "<full-https-chat-completions-url>",
      "key_file": "<absolute-model-key-file>"
    }
  }
}
```

This is a fragment to merge with the three required host-path keys (`source`, `venv`, `runtime`) and whichever runtimes the file records (`rust` is one of the required keys on macOS). `upstream` must be a full HTTPS endpoint ending in `/chat/completions`, without credentials, query, or fragment. `key_file` holds a non-empty single-line static key, is a regular non-symlink file owned by the current user, and has no group/other permissions. These model-key checks differ from GitHub token references, which can follow symlinks.

Overrides always use `chat_completions` with a static key; OAuth seats come from profiles. A legacy top-level trio must supply all three keys or none. `setup` preserves overrides; it does not silently migrate or remove a legacy shared-model fallback.

### Interpreter dependencies and preflight limits

The runtime venv's interpreter must read the seat's `config.yaml` and import Hermes from `source`. YAML reading tries PyYAML (`yaml`), then `ruamel.yaml`, then JSON (valid YAML). A real YAML file with neither parser cannot resolve. A packaged launch interpreter having no YAML package does not imply the selected runtime venv lacks one; check the actual interpreter named here.

Every `anthropic_messages` seat needs the `anthropic` optional Hermes package in that runtime venv. This includes Claude subscription/API-key seats, MiniMax, and any other provider Hermes resolves onto Messages. `doctor`'s `extras:<seat>` is:

- Pass when the required import is available or no extra is needed.
- Fail when a known required package is absent.
- Warn when the wire is credential/session-dependent or the probe cannot decide.
- Skipped when the model itself is unresolved.

The documented install command is `hermes pm install --extra anthropic`; ensure it installs into the runtime venv used here. Named custom providers take their wire from their provider entry (`api_mode`/`transport` or URL), not simply `model.api_mode`. Built-in Anthropic, MiniMax OAuth, Nous, and OpenCode families can fix/derive their wire themselves. For example, Nous `anthropic/*` with `nous.anthropic_wire: native` needs Messages; `auto` can promote a session; unset/`chat` does not. Kimi Code without explicit endpoint/mode can depend on key type. OpenCode model-family decisions can depend on credential pooling. Doctor does not read those credentials to guess.

Description asks the selected runtime's own Hermes resolver helpers for endpoint/wire facts without credential lookup. If Hermes cannot be imported, the model fails; if required helper functions have moved, the result warns that Hermes was not asked rather than claiming agreement. A provider Hermes itself refuses fails preflight. Read-only model description is not proof of login validity, quota, or upstream success; `selftest` performs credential resolution and a small request per distinct resolution. See [Development](development.md) for pinned-Hermes agreement tests and [Troubleshooting](troubleshooting.md) for model failures.

### Supported inference wires

Support follows the **resolved `api_mode`**, not a promise that every provider name works. Upstream URLs/headers/model are host-selected. Streams relay as they arrive.

| Resolved mode | Typical supported providers/auth | Sandbox request path | Host upstream suffix |
|---|---|---|---|
| `chat_completions` | API-key custom/OpenRouter/DeepSeek providers; `qwen-oauth`; Nous on chat wire | `/v1/chat/completions` | `/chat/completions` |
| `codex_responses` | `openai-codex`, `xai-oauth`; API-key providers Hermes routes to Responses | `/v1/responses` | `/responses` (including the host-selected Codex backend path) |
| `anthropic_messages` | `anthropic`/Claude aliases with subscription or API key; `minimax-oauth`; other Messages endpoints | `/anthropic/v1/messages`, except the Claude-subscription bridge's Anthropic client path | `/v1/messages` |

A Claude subscription uses host-resolved Claude Code identity/headers and sandbox Anthropic configuration with a dummy OAuth-shaped token, preserving the system/tool-name conventions that subscription transport requires. API-key Messages seats use the named `review-loop-seat` provider at the bridge. Responses seats also use that named provider with their resolved wire.

The proxy drops sandbox authorization, API-key, beta/account/user-agent headers; only permitted Responses session-affinity headers (`session_id`, `x-client-request-id`) pass through. On the ChatGPT Codex backend, where Hermes behind the proxy sends neither, the host adds both itself: one session id per turn, on every request, with the body's `prompt_cache_key` (the agent's own, or that id), as Hermes's own Codex client does, so the backend's prompt cache follows the turn (#1790). Host Hermes supplies upstream authentication and provider headers. A turn's model-call quota follows its seat's agent steps (`seats.<seat>.max_steps`, see above). Output-token caps are proxy policy, not loop JSON keys. In every mode a request for more than the cap is **clamped** to it, never refused; only a malformed or ambiguous limit is refused:

- Chat completions: 16384 output tokens.
- Responses: 16384. On the ChatGPT Codex backend the validated token-limit field is dropped because that backend rejects it, so call quota and subscription limits—not that field—bound output.
- Messages: 16384, including extended-thinking budget adjustment below the ceiling.

The experimental provider `claude-subscription-directsdk-experimental` is a host-process backend, not an HTTP upstream. It uses the plugin's DirectSDK client/native Claude login on the host; the sandbox still speaks chat completions to its bridge. It requires the experimental Hermes plugin and profile setup. Consult [Security](security.md) and [Troubleshooting](troubleshooting.md) before treating experimental transport as equivalent to an API-key provider.

Refused provider names include `copilot`, `copilot-acp`, `github-copilot`, `bedrock`, `aws-bedrock`, `vertex`, `google-vertex`, `vertex-ai`, `gcp-vertex`, `vertexai`, `azure-foundry`, and `moa`. Auto-detected/missing `model.provider`, `model.openai_runtime: codex_app_server`, and `bedrock_converse` are not supported. Other non-API-key authentication types outside explicitly supported OAuth/process paths are refused; resolved modes outside the three proxied modes are refused. Name/config policy refusals occur before credential lookup where possible; an unknown resolved wire can only be refused after Hermes resolution.

### OAuth refresh and shared limits

OAuth refresh happens on the host through Hermes's own profile/auth stores and lock behavior. The sandbox never receives refresh tokens. The proxy resolves again within 60 seconds of reported expiry (or a JWT's expiry when needed), and once after upstream 401, requesting rotation of that rejected token and retrying once. Per-profile thread/file locks under `$HERMES_HOME/state/diaktoros-seat-locks/` serialize concurrent refresh.

`openai-codex`, Claude subscriptions, `xai-oauth`, `qwen-oauth`, and Nous draw from their configured accounts' existing plans/windows. A busy loop can exhaust the operator's subscription, and operator use can starve the loop. Setting more concurrency or changing GitHub accounts does not create more provider quota.

## Environment overrides

Set production limits in the environment of the process launching the supervisor, normally the gateway, then restart that process. The worker launcher propagates the three size-limit variables. A shell-only export does not reconfigure an already running gateway.

| Variable | Default / accepted value | Effect |
|---|---|---|
| `HERMES_HOME` | `~/.hermes` | Host loop/runtime/state home; `~` expands. |
| `DIAKTOROS_CONFIG_DIR` | `$HERMES_HOME/diaktoros.d` | Alternative loop-file directory; `~` expands. |
| `DIAKTOROS_SUBS` | Default gateway subscriptions location | Alternative subscription/route registry path; useful only when the serving gateway reads the same registry. |
| `DIAKTOROS_HERMES` | `hermes` found on `PATH` | Hermes executable used when composing scheduler commands. |
| `HERMES_REAL_HOME` | Current home | Operator-home hint used by runtime detection when a gateway profile has redirected `HOME`. |
| `RUSTUP_HOME` | Operator home's `.rustup` | Toolchain discovery input to runtime detection. |
| `DIAKTOROS_CHECKOUT_SIZE_GIB` | `8`; integer 1–1024 | Writable `/work` tmpfs cap for working seats; also `/target` build tmpfs cap when checkout is read-only. |
| `DIAKTOROS_SCRATCH_SIZE_GIB` | `2`; integer 1–1024 | `/tmp` tmpfs for scratch, `TMPDIR`, `CARGO_HOME`, and `RUSTUP_HOME`. |
| `DIAKTOROS_CRATE_CACHE_GIB` | `2`; integer 1–1024 | Per-repository host dependency-cache byte cap. Prefetch exceeding it is killed and its additions removed. |
| `DIAKTOROS_GATE_BUDGET_S` | `20`; numeric seconds, `0 < value < 600` | Requested webhook gate clock; effective clock also fits the serving gateway script timeout. |
| `DIAKTOROS_WATCHDOG_BUDGET_S` | `600`; numeric seconds, `0 < value <= 86400` | Watchdog sweep clock. A gate-initiated drain supplies a shorter budget from its remaining time. |

Unparseable/out-of-range size limits fall back to defaults and are reported by `selftest`; mount-size refusals are also reported by `doctor`. They do not remove containment. Invalid gate/watchdog budgets fall back to defaults. The gate reads possible gateway timeout configurations and fits the smaller applicable limit when topology is ambiguous; increasing the requested budget alone cannot override the gateway's script timeout. See [Operations](operations.md).

### Resource bounds are not complete host quotas

The sandbox has no host networking; Cargo stays offline and prefetched registry data mounts read-only. Reviewer/fixer `/work` is a sized writable tmpfs populated from a read-only staged export. Adjudicator `/work` remains read-only and gets a separate sized `/target` for builds. The namespace root and `/dev` are read-only. Size values are caps, not reservations.

Tmpfs sizes bound data, not all inode metadata or process memory. `/home/agent` is a per-turn **host-backed writable bind** for Hermes state/output; these size caps do not bound that filesystem. Set host service memory limits and disk quotas where required, and account for simultaneous seats. No JSON setting enables arbitrary host binds, disables containment, or grants the sandbox network access. See [Security](security.md).

### Test-only and internal variables

`DIAKTOROS_GH_STUB` substitutes a test executable for GitHub responses; live selftest refuses it. `DIAKTOROS_TEST` makes watchdog probes bypass pause/grace checks and can operate on real data: it is **not** a dry run and should not be inherited by production services.

`DIAKTOROS_TEST_HOME_GUARD` plus `DIAKTOROS_TEST_GUARD_SENTINEL` arm the test harness's real-home/network tripwires; the guard variable alone does not. Related `DIAKTOROS_TEST_*`, `DIAKTOROS_GATE_REDRIVE`, `DIAKTOROS_WORKER`, `DIAKTOROS_WORKER_LOG`, sandbox workspace markers, `DIAKTOROS_TURN_BUDGET`, token-file handoff variables, and `DIAKTOROS_LEAK_LOG` are internal/test plumbing, not supported operator configuration. Follow [Development](development.md) rather than exporting them into a gateway.

## State files

State is operational data, not additional user configuration. Do not hand-edit locks, delivery statuses, or run rows to bypass admission or replay an uncertain write. See [Operations](operations.md) and [Troubleshooting](troubleshooting.md) for supported retry/reconcile paths.

| Per-loop location under `state_dir` | Purpose |
|---|---|
| `locks.json` | Visible copy of seat claims with head, timestamp, budget, and run identity; a run's own release frees only the claim that run wrote, but the gate handoffs (approval, verdict, review request, no-workspace requeue) free the seat's claim for that PR without naming a run, and a claim written before the run field existed carries none, so a release that names a run leaves it to its seat TTL. An uncertain run retains its claim until reconciliation. Capacity is enforced by the host ledger. |
| `pending.json` | Held turns, including runtime-unavailable and unattended-push-off holds; watchdog drains eligible entries. |
| `inflight.json` | Same-head reviewer/fixer marks written/cleared by workers and subject to in-flight TTL. |
| `breach.json` | Durable cap marker: `delivery-pending`, `awaiting-adjudication`, or `adjudicating`; current-head checks protect re-arming. |
| `route-intent.json` | Private mode-0600 record of owned installed routes, **including signing secrets**. Watchdog/doctor repair uses it; never share it as a diagnostic attachment. |
| `watchdog.json`, `watchdog.log` | Arming/head-observation clocks, alerts, sweep history and diagnostics. `watchdog.log` is bounded: a line is cut at 4096 characters, and past 256 KiB the log is rewritten to its last 1000 lines that fit in 256 KiB. Invalid arming clocks re-baseline on a successful listing rather than pretending old heads are newly stalled. |
| `gate-failures.json`, `gate-failures/` | Failed gate events, bounded errors/tracebacks, and saved payloads for reporting/re-drive. |
| `github-reads.json` | Failed GitHub-read evidence used by diagnostics. |
| `stack-transitions.json` | Same-head base-retarget holds/fresh-review boundaries; old approvals and verdicts cannot authorize the new situation. |
| `observations.json` | Observer delivery ledger, receipts, attempts, destination binding, digest membership, and uncertain outcomes. |
| `held-prs.json` | PRs a maintainer holds (#477): `{PR: {by, at, how}}`. A held PR gets no further ordinary turns until the hold is released. |
| `held-scope.json` | Fixer scope-lock holds (#482): `{PR: {head, files, released}}` for a fix round that changed files its findings do not name. |
| `human-holds.json` | `human_paths` holds (#478): a head whose diff touches an operator-named glob waits for a person. |
| `review-only-conflicts.json` | Per review-only PR, the watchdog's cached dry merge of the base into the branch (#504): `{PR: {head, base, update, facts, tried, retry}}`, valid only for that exact head, base tip and `review_only_update` setting. `tried` is why an update stopped; `retry` is true when that stop is not a fact about the pair (pushes off, a broker refusal, a failed push), so the next sweep reads the cached dry merge but attempts the update again. Nothing is written for a fork, a PR with no branch, a dry merge that could not run or an unreadable base tip. |
| `carried-approvals.json` | Per new head, the approval the host's base merge carried to it (#1785, `update_behind`): `{head: {number, from, review, base, at}}`, written before the merge is pushed; the newest 200 are kept. `gate` counts the approval at `head` only while review `review` is still the latest effective verdict at `from` (the reviewer's, or the adjudicator's while its ACCEPT is the PR's newest ruling there, #2364), on PR `number`. |
| `behind-updates.json` | Per (PR, head, base tip), why the host's merge of the base into a behind loop PR was not clean (#1785): that pair is not tried again. |
| `review-only-caps.json` | Per review-only PR, a maintainer-granted extra round (`{head, rounds}`) and its one notice state. |
| `review-situations.json` | Per-PR base situation for counting reviews. It has no webhook writer, so an externally posted review event cannot create an association. |
| `ci-cache/` | What a CI-fix prompt read about objects that never change (#1074): a *completed* Actions job's failing step and log tail (keyed by repository and job id), and the test files of a CI-fix commit (keyed by sha), so later turns, and the reviewer's and fixer's prompts on the same red head, cost no API call. A job still running is never kept, nor is an empty log or a job whose metadata could not be read; entries never expire. It saves API calls only: every turn is a fresh session and still gets the log in its prompt. Written only when `state_dir` already exists (a worker never creates it). Files are mode 0600 and hold GitHub's text, never a token. Disposable: delete it any time. |
| `findings.json` | The reviewer's numbered findings (`F1`, `F2`, …) and their latest state (#475). |
| `fix-asks.json` | The issue fixer's one open question or plan per issue (#483): `open`, `count`, `approved`, `handoff`. |
| `protection-lost.json` | The expected checks the last `protection` notice named as no longer required by the base (#683), so the same loss is not said twice; emptied when the base requires them all again. |
| `fix-replies.json` | The issues waiting at the last watchdog sweep for a maintainer's reply to the issue fixer's comment (#663), for `status` and `explain`; rewritten by every sweep. |
| `held-fixes.json`, `held-fixes-said.json` | Issue-fix hand-offs waiting for their origin PR to merge (#324), and the one "waiting for PR" comment already posted for an issue. |
| `issue-deps.json`, `issue-deps-waivers.json`, `dep-waits.json`, `dep-waits-said.json` | Declared issue dependencies (#671): `{issue: {prerequisite: {by, at}}}`; the waivers (#1301), same shape, recording who waived each and when (history only: nothing holds on it; absent in an older state, read as none); the issues whose hand-off waits on one; and the one dependency-wait comment already posted. An unreadable `issue-deps.json` holds every issue fix until it can be read (#2150). |
| `*.lock` | Advisory lock files (`state.lock`, `breach.lock`, `stack-transitions.lock`, `review-requests.lock`, `watchdog.log.lock`). Never delete one while a process may be running. `backup` leaves out the empty lock files the plugin's own writers create (each writer registers its lock name with `util.register_lock`, e.g. `.onboarding.lock`, `conflict-scan.lock`) and the half-written temp files of the plugin's atomic writes that a writer is holding open right now (named `.<file>.<8 characters>.dktmp`, with or without the file beside them; the writer holds an `flock` on the temp until it is renamed into place; the manifest `skipped` lists them). Any other `*.lock`, and any file nobody holds open, even one named `.<file>.<8 characters>.dktmp`, is kept. A temp a crashed writer left behind is therefore archived like any unknown file (litter, not loss). On a filesystem without `flock` a live temp is archived too. |
| `artifacts/<PR>/` | Legacy per-PR workspaces still eligible for cleanup; production isolated turns do not use a shared clone-per-run workspace here. |
| `isolated-runs/`, `deps/` | Host-created private run work roots and dependency caches for isolated workers. |

| Host-wide location under `$HERMES_HOME/state/` | Purpose |
|---|---|
| `diaktoros-runs.sqlite` | Isolated run states/leases/budgets/retries, broker write-ahead records, rulings, triage and issue-fix results, operator steps on PRs (retry, escalate, review, reconsider, cancel, a maintainer's hold, an operator agent's hold) and verified regression links (`hermes dk regression`) for the report. |
| `diaktoros-runs.sqlite.workers.log` | Detached worker diagnostics and wait lines, rotated once to `.1` after 256 KiB by the host's spawn. A worker never grows it past 256 KiB: it opens it only below that size, and what its Python code writes to its stderr (the log's descriptor) is cut at 256 KiB, whether or not another spawn follows, and also when another spawn rotated the log before the worker started (the host names the file it handed over in `DIAKTOROS_WORKER_LOG`). Bytes written to that descriptor natively (a fatal interpreter error) are not cut, and workers appending at the same moment can pass the cap by one write each. |
| `diaktoros-runs.sqlite.linger.<pid>` | Present only while worker `<pid>` sleeps in `linger_for_ci` (#1811), not while it reads the ledger or runs `recover()`; removed when it wakes. The file is empty: what marks the worker is an `flock` it holds on it until it wakes, however it leaves, so a mark left by a killed worker, by a removal that failed or by a process that later reused the PID is not held and vouches for nobody. A worker that sleeps removes the unheld marks of others. Beside it is an empty gate file `<mark>.end`: a test signals a lingering worker only through `workers.signal_lingerer`, which checks the mark and sends the signal under the gate's lock, and a worker leaving its sleep takes that lock first (#1830), so a worker that woke after it was picked is never ended. The signal goes to the process pinned before the check, not to its PID number (#2448): a worker that dies after the check and whose PID is reaped and reused is never signalled in the new holder's place. With pidfds (Linux 5.3+, through ctypes where Python lacks `os.pidfd_open`) that holds outright; without them the process's start time is read again just before the send, from `/proc/<pid>/stat` or, where there is no `/proc` (macOS), from `ps -o lstart=`, which narrows the window but does not close it (`ps` gives the time to the second, so a PID reused within the same second as the worker started is not told apart); with none of them (no pidfds, no readable `/proc/<pid>/stat` and no `ps` that answers when the process is pinned, e.g. Linux with `pidfd_open` denied and `/proc` hidden) nothing is sent: the signal fails closed, so a lingering worker there is not ended and a test fails its exit check instead. Such a host is outside what the tests of that signal support: they skip there on `pidpin.can_pin`, rather than fail, and the send is not relaxed (#2788). The pin is read before the gate's lock is taken, and the recheck under it is given at most half of `GATE_WAIT`: a `ps` that has not answered by then counts as no identity and sends nothing, so a slow `ps` never holds the gate past what a worker leaving its sleep waits for, and `signal_lingerer` never reports a signal unsent while that worker ends itself (#2787). A worker holds the gate's lock while it takes its mark, and a sweeper removes a stale mark and its gate under that lock, so a sweep never removes the gate of a worker that is marking itself. A gate whose mark is gone (a worker killed between taking or removing the two) is swept too, under its lock (#1842). A worker that cannot open its gate, or finds its gate or mark locked by someone else for more than `GATE_WAIT` (1 s), takes no mark and lingers unmarked, so a leftover gate never vouches for it; one that cannot get its gate's lock within `GATE_WAIT` on the way out, or gets an error trying, does not go on to work: its holder may be a signaler that has already found the mark held, so the worker ends itself in its wait by SIGTERM, as that signal would, and leaves its files for the next sweep (#1842). Only names whose PID is in ASCII digits are taken for marks or gates. Tests end a lingering worker by a held mark, never by the ledger's rows. Failing to create, lock or remove a mark never stops the worker. A worker never creates the ledger's directory, so with it gone or unwritable the worker is unmarked; on a filesystem without `flock` it is unmarked too, and a test then fails its exit check rather than ending it. |
| `diaktoros-runs.sqlite.poller` | The CI poller's lock (#2609). Only one worker at a time lingers to poll the rows held for CI and the claim reads backed off: the worker holding an `flock` on this file. The others leave the polling to it and exit, and any worker takes the polling up when rows are due soon and nobody holds the lock. The poller stays while held rows keep falling due, waking at least every 30 seconds to see rows held meanwhile. After an hour it starts a successor and stops. The kernel drops the lock when the poller exits or is killed. The file is empty and is made again when missing, but never delete it while a worker may be running (#2624): the poller keeps its lock on the deleted file, so the next worker locks the new one and two poll at once until the first stops. |
| `diaktoros-pacing.json` | Account usage-window holds and local-day start counts; account metadata, not credentials. |
| `diaktoros-seat-locks/` | Per-profile model-resolution/refresh serialization locks. |
| `diaktoros-gh-cache/` | GitHub GET answers that carried an `ETag`, per login and path (#1646), so the next read of each asks GitHub whether it changed; a `304 Not Modified` doesn't count against the rate limit. A 304 vouches for the body only, so its answer carries just its own headers; the credential probes (`/user`, `/rate_limit`, `/app`), whose scopes, expiry and limits are read from headers, are never conditional. Only the writer processes keep it (the watchdog, the gates and the workers; a worker only once the directory exists). `doctor`, `explain`, `status` and the Desktop routes use what is stored but never write, mark or prune an entry. Files are mode 0600, at most 1 MB each, and hold GitHub's response bodies, never a token or a header. A writer prunes entries unused for two days, on about one store in 50, so an old entry can outlive two days on a quiet host. Disposable: delete it any time, and it isn't backed up. |
| `diaktoros-app-tokens/` | Each GitHub App identity's current installation token and its expiry (#1780), one 0600 file per App, repository and App id, named by a hash, so that the watchdog, the gates and the workers present one token and GitHub's ETags keep matching. Only the host's own processes read it; a sandboxed turn never sees the host's state. A token is for one repository and lives an hour, and the App's key, which can mint one any time, is on the same host. A token GitHub refuses (401) is dropped for every process. Never backed up. Delete it any time: the next call mints a new token. |
| `diaktoros-gh-calls/` | The host's own count of its GitHub calls, read by `hermes dk calls`: by login, method, path shape and outcome (spent, free, limited, unsent, error), in whole hours, with the newest rate-limit headers GitHub sent each login. One small file per process, rewritten every 25 calls and at exit. Only the writer processes keep it, as for `diaktoros-gh-cache/`. Holds logins and path shapes only, never a token, a body or an error text. Files older than two days are pruned by a later write. Disposable: delete it any time, and it isn't backed up. |

`status` reports these structures; `explain` combines their non-pruning read views with live GitHub facts. It does not claim, prune, drain, or submit a write. Diagnostic files can still contain private repository metadata even when credentials are redacted. See [Architecture](architecture.md) for ledger ownership and [Security](security.md) before exporting logs/state.

## Validation and coverage limits

The authoritative implementation is `diaktoros/config/`, with host-path detection in `runtime_detect.py`, model resolution in `seat_model.py` (the program it runs in Hermes' python is `seat_resolver.py`), containment in `contained.py`, and wake/admission behavior in `gate/`. CLI installation, broker checks, the run supervisor, observer, watchdog, dependency prefetch, and cleanup add validations that cannot be inferred from a successfully parsed JSON file.

Important boundaries:

- An unknown loop top-level key, an unknown key inside `seats.reviewer` or `seats.fixer`, and an unknown name directly under `seats` (anything but `reviewer`, `fixer`, `adjudicator`, `triage`, `shadow`; for example a misspelled seat or `issue_fixer`) are a `ConfigError` on load (`check_known_keys`). Keys inside the `adjudicator`, `triage` and `shadow` seat objects are checked by their own validators.
- `seats.adjudicator`, `seats.triage`, `triage`, and runtime files/override blocks have explicit allowed-key checks. Observer parsing is deliberately lenient.
- Loader validation is not a complete credential, profile, route, hook, model-package, clone, or safety audit. Some identity checks are deferred/scoped for legacy updates; live principals and current PR facts are rechecked before writes.
- No configuration selects automatic merging, makes an observer an agent, grants an adjudicator push/review permission, or turns an unknown write outcome into permission to retry.
- This reference covers supported configuration surfaces and named operational state, not every internal/test environment variable or all provider-specific Hermes authentication options. Hermes provider behavior depends on the installed runtime revision; use preflight and live selftest rather than assuming a provider name proves compatibility.

Before arming a changed loop, run `doctor` for the named installation checks and review `status`. Follow [Getting started](getting-started.md) for first setup, [Operations](operations.md) for arming/applying/recovery, [Troubleshooting](troubleshooting.md) for holds, [Issues](issues.md) for issue workflows, and [Development](development.md) for offline tests. Keep loop configuration operator-owned and out of repository-controlled sandbox input.
