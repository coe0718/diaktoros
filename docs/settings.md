# Desktop settings reference

[Documentation map](README.md) · [Configuration](configuration.md) · [Commands](commands.md#apply) · [Operations](operations.md)

The form at **Capabilities → Plugins → diaktoros** holds plugin-level defaults in the
Hermes profile that saved them. It is not a live editor for every repository. A loop's
JSON file remains its effective configuration; changes reach an existing loop only through
an explicit `apply --loop "<loop-id>"`.

The **Diaktoros page → Settings** section is a read-only inspection of `GET /settings`:
all schema fields show their type, description, effective plugin value and source, alongside
reference defaults. Existing loops have a separate projected seat/flag view; omitted settings
(such as shadow activation) are not inferred to be off. This page has no save or apply action.
An unavailable settings store shows reference defaults only, while failed refreshes retain the
last good read with a stale disclosure. PAT and App-key fields display paths, never file contents. Each seat explicitly distinguishes
PAT token files from App ids and private-key paths; a PEM path is never a token file.
Editing remains in the native Capabilities → Plugins form and the checked CLI operations below.

## Contents

- [The three configuration surfaces](#the-three-configuration-surfaces)
- [Every form field](#every-form-field)
- [Defaults, blanks and coercion](#defaults-blanks-and-coercion)
- [Concurrency inheritance](#concurrency-inheritance)
- [Identity and token-file validation](#identity-and-token-file-validation)
- [Preview and apply](#preview-and-apply)
- [Safety and implementation limits](#safety-and-implementation-limits)
- [Related documentation](#related-documentation)

## The three configuration surfaces

| Surface | Owns | How changes take effect |
| --- | --- | --- |
| Plugin settings form | Numeric defaults, gateway/clone defaults, working-seat identities and PAT/App paths, optional adjudicator identity, attribution, the weekly report's time | `init`/`setup` consume effective defaults for a new loop; `apply` overlays explicitly stored nonblank fields on one named loop. |
| Per-loop JSON | Repository, allowlists, routes, seats, consent policy, observer/triage and all effective loop settings | Use `set`, `triage`, `fixer-push`, or a carefully reviewed manual edit plus route reconciliation. See [Configuration](configuration.md). |
| Private runtime JSON | Host Hermes/Python/Rust paths and optional model overrides | `setup` detects/writes it; workers resolve models through the runtime. See [Configuration](configuration.md). |

The form and `SETTINGS_SCHEMA` in `diaktoros/config/settings_form.py` mirror the keys declared in
`plugin.yaml:config_schema`, and every one of them has a row below (a test checks both). The schema supplies types, labels and defaults, not a complete
validation contract. The CLI handlers validate the resulting loop before their own writes.

## Every form field

Blank string defaults below mean **not set here**, not a valid ready-to-run identity.
Defaults are for a fresh form; existing loops retain values when a field is absent/blank.

| Field | Type / fresh default | Accepted value | Destination and behavior |
| --- | --- | --- | --- |
| `cap` | int / `3` | Whole verdict count >= 2 | `cap`; at the cap, a configured adjudicator can rule. The cap counts verdicts, not pushes. |
| `reviewer_concurrency` | int / `1` | Whole number >= 1 | Effective reviewer capacity; see inheritance below. Above 1 requires a nonblank clone unless the runtime file exists (see configuration). |
| `fixer_concurrency` | int / `1` | Whole number >= 1 | Effective fixer capacity; above 1 requires a nonblank clone unless the runtime file exists. Does not enable unattended pushes. |
| `shadow_concurrency` | str / `""` | Whole number >= 1, or blank | `seats.shadow.concurrency`: shadow reviews that may run at once; the rest queue. Always the seat's own value, since the loop-level `concurrency` does not reach this seat. Takes effect only while the loop has a shadow profile. Above 1 it needs `clone` or the isolated worker's runtime file, like reviewer/fixer. Blank keeps the loop's own value (default 1). |
| `triage_concurrency` | str / `""` | Whole number >= 1, or blank | `seats.triage.concurrency`: issue triages that may run at once; the rest queue. Always the seat's own value (the loop default does not reach it). Takes effect only while the loop has issue triage on. Above 1 it needs `clone` or the isolated worker's runtime file, like reviewer/fixer. Blank keeps the loop's own value (default 1). |
| `clone` | str / `""` | Local clone path | `clone`; a blank form keeps the loop's clone. Actual checkout usability is a separate doctor/selftest check. |
| `base` | str / `main` | Branch string | `base`; gates use it to select PR targets. The loader does not enforce full Git ref syntax. |
| `grace_min` | int / `35` | Whole minutes 1–525600 | `grace_min`; watchdog quiet-head grace is at least the relevant seat's full worst-case turn. In the loop file, `null` or a blank string means the default (#2416); anything else is refused when it loads. |
| `ttl_min` | int / `45` | Whole minutes 1–525600 | `ttl_min`; a seat claim survives at least its whole turn, including recorded budget. In the loop file, `null` or a blank string means the default (#2416); anything else is refused when it loads. |
| `inflight_ttl_min` | int / `10` | Integer minutes; use positive values | `inflight_ttl_min`; age limit for duplicate-head in-flight marks. No explicit positive range is enforced here. |
| `turn_budget_s` | int / `900` | Seconds 60–14400 | `turn_budget_s`; wall-clock model turn budget. Existing per-seat overrides win, and queued runs keep recorded budgets. |
| `reply_settle_seconds` | int / `120` | Whole seconds 0–3600 | `reply_settle_seconds` (#2248); how long an issue-fix turn a maintainer's reply woke waits before it starts, so a close right after the reply ends it before any model runs, with no notice. `0` starts it at once. Other fix turns are unaffected. |
| `host` | str / `""` | HTTP(S) gateway origin, optional port, no path/query/fragment/userinfo | `host`; required for route installation. HTTPS recommended. Blank does not erase an existing origin. Applying a changed origin can move remote hooks and is refused while observer notices are unsettled. |
| `reviewer_profile` | str / `""` | Existing Hermes profile | `seats.reviewer.profile`; a blank field keeps it. Must use a different profile home from the fixer. |
| `fixer_profile` | str / `""` | Existing Hermes profile | `seats.fixer.profile`; blank keeps it. Must use a different profile home from reviewer. |
| `reviewer_login` | str / `""` | GitHub login in this loop's reviewers allowlist | `seats.reviewer.login` and `reviewer_seat` together. Does not add the login to the allowlist. |
| `fixer_login` | str / `""` | GitHub login in this loop's fixers allowlist | `seats.fixer.login`; does not add the login to the allowlist. On init a saved fixer login must be eligible even if explicit fixer flags were passed. |
| `adjudicator_profile` | str / `""` | Existing Hermes profile distinct from the working-seat homes | `adjudicator.profile`, only if the loop already names an adjudicator route. Does not enable adjudication by itself. |
| `reviewer_token_file` | str / `""` | Owned private regular file; absolute path or `~` path | Maps the effective reviewer login into `tokens`. This is a path, never a PAT value. Blank keeps the mapping. |
| `fixer_token_file` | str / `""` | Owned private regular file; absolute path or `~` path | Maps the effective fixer login into `tokens`; path only, blank keeps mapping. |
| `adjudicator_login` | str / `""` | Optional fourth GitHub login distinct from reader, seats and their allowlists | `seats.adjudicator.login`, only with an adjudicator route; adds a PR comment identity for rulings. Without it rulings remain operator/ledger output. |
| `adjudicator_token_file` | str / `""` | Owned private regular file; absolute path or `~` path, not shared with another login | Maps the optional adjudicator comment login into `tokens`, only with an adjudicator route. Needs an effective adjudicator login. |
| `reviewer_app_id` | str / `""` | Positive ASCII decimal App id (at most 20 digits), paired with key path | Selects an App for the effective login; blank pair preserves mapping. |
| `reviewer_app_key_file` | str / `""` | Owned private regular file; absolute or `~` path, paired with App id | Maps `apps[login].key_file`; metadata only, never key contents. Adjudicator requires an existing route. |
| `fixer_app_id` | str / `""` | Positive ASCII decimal App id (at most 20 digits), paired with key path | Selects an App for the effective login; blank pair preserves mapping. |
| `fixer_app_key_file` | str / `""` | Owned private regular file; absolute or `~` path, paired with App id | Maps `apps[login].key_file`; metadata only, never key contents. Adjudicator requires an existing route. |
| `adjudicator_app_id` | str / `""` | Positive ASCII decimal App id (at most 20 digits), paired with key path | Selects an App for the effective login; blank pair preserves mapping. |
| `adjudicator_app_key_file` | str / `""` | Owned private regular file; absolute or `~` path, paired with App id | Maps `apps[login].key_file`; metadata only, never key contents. Adjudicator requires an existing route. |
| `review_after_ci` | bool / `false` | Boolean; CLI reader also recognizes boolean words | `review_after_ci`: a review waits while the head's checks are still running (up to an hour), then starts with their results. |
| `ingress` | str / `""` | `repo-hooks` or `app-webhook`; blank = not set here | `ingress`: where the loop's events arrive; `app-webhook` takes them from a GitHub App's own webhook, so the loop needs no repo hooks. |
| `ingress_app` | str / `""` | A mapped App's bot login, or blank | `ingress_app`: with `app-webhook`, the App whose webhook delivers. |
| `merge_check` | str / `""` | `auto`, `on` or `off` (any case); blank = not set here | `merge_check`: post the `diaktoros/review` merge check: a check run from a GitHub App reviewer (`auto`), a commit status from a PAT reviewer (`on` only). |
| `ci_webhook` | bool / `false` | Boolean; CLI reader also recognizes boolean words | `ci_webhook`: a finished CI run is acted on when GitHub reports it (the fixer's route and hook carry `check_suite`), not at the next watchdog sweep. Run `hermes dk apply --hooks` after turning it on. |
| `comment_webhook` | bool / `false` | Boolean; CLI reader also recognizes boolean words | `comment_webhook`: a maintainer's reply on an issue the fixer commented on or asked about queues its next fix turn when GitHub reports the comment (the triage route and hook carry `issue_comment`), not at the next watchdog sweep. A maintainer's comment on a PR whose fix turn ended unpushed re-arms it at once; the sweep does the same with this off (#2025). Run `hermes dk apply --hooks` after turning it on. |
| `protection_webhook` | bool / `false` | Boolean; CLI reader also recognizes boolean words | `protection_webhook`: when the repository's branch protection or rulesets change, the base's protection is checked at once and a `protection` notice names any expected required check it no longer requires (the reviewer's route and hook carry `branch_protection_rule` and `repository_ruleset`), not only at `doctor`. Run `hermes dk apply --hooks` after turning it on. |
| `fix_ci` | bool / `false` | Boolean; CLI reader also recognizes boolean words | `fix_ci`: a failed required check on a fixer's PR becomes one fixer turn per head. Only takes effect with `unattended_fixer_push` on; `doctor` reports a mismatch otherwise. |
| `review_only` | str / `""` | Comma-separated GitHub logins; at most 50 unique, none a fixer or a reviewer | `review_only`: their PRs are reviewed, never fixed; a verdict goes back to the author. Automatic adjudication is off, but a person may request an advisory ruling with `hermes dk escalate --pr N` after a verdict; no push or merge. Verdicts are capped by `review_only_cap`. |
| `maintainers` | str / `""` | Comma-separated GitHub logins (an App's `name[bot]` too); unique | `maintainers` (#1222): logins trusted to direct the loop, triage on or off. Their comments reach the seats, their re-request starts a fresh review, they may hold a PR, and their applying the fix label hands an issue to the fixer. The operator's own logins (the reader's, and any other login with a mapped token that is not a seat or an App, such as a hook admin) count without being listed. Blank keeps the loop's own list. |
| `operator_agents` | str / `""` | Comma-separated GitHub logins; at most 50 unique, none a fixer, a reviewer or another seat's account | `operator_agents`: agents that post as the operator's own account. Each speaks with maintainer authority (as in `maintainers`; no extra trust) and is labelled `operator agent` in the comments the seats read, `explain`, `doctor`, `show` and the weekly report. See [accounts](accounts.md). Blank = not set here. |
| `review_only_cap` | str / `""` | Whole number 1-1000, or blank | `review_only_cap`; verdicts the reviewer gives one review-only PR before it waits for `review --another-round`. Blank keeps the loop's own value (unset: the loop's `cap`). |
| `review_only_rerequest_grants` | bool / `false` | Boolean | `review_only_rerequest_grants` (#2496): on, a maintainer's re-request of the reviewer on GitHub (the web or mobile app) at a review-only PR's `review_only_cap` grants one more verdict, as `review --another-round` does: one per head and verdict count, never for a head that already has a verdict. An urgent `granted` notice says who granted it, at once; without an observer feed whose events include `granted`, a re-request grants nothing. Anything holding a maintainer's token can grant a round too, since GitHub can't tell a click from a token's call. At the cap the host removes the reviewer's pending request (as the fixer seat, audited), since GitHub sends nothing for a re-request of a reviewer still pending (#2620). Off: only `--another-round` lifts the cap. |
| `ci_fix_cap` | str / `""` | Whole number 1-10, or blank | `ci_fix_cap`; CI-fix turns per PR before a red head waits for you. Blank = the loop's own value, else 3. |
| `review_only_daily` | str / `""` | Whole number 1-1000, or blank | `review_only_daily`; reviewer turns per local day on review-only PRs. Blank keeps the loop's own value (unset: no cap (review-only turns then count against the reviewer's daily turns). Set, it is a separate pool from them. |
| `fixer_scope_lock` | bool / `false` | Boolean | `fixer_scope_lock`: on, a fixer push on a PR with open numbered findings may change only the files those findings name, plus tests and docs; any other file holds the push for a maintainer (nothing written, one `held` notice listing the files). `hermes dk retry --loop L --pr N` releases it. Only takes effect with `unattended_fixer_push` on; not applied to conflict-merge or CI-fix pushes, or when no finding is open. |
| `bounce_before_review` | bool / `true` | Boolean | `bounce_before_review`: on, a fixer's head goes back to the fixer before its review when the PR changes code but no test, or the fixer's answers mark a finding not fixed; at most twice per verdict, no verdict spent. Only takes effect with `unattended_fixer_push` on. |
| `adjudicator_approves` | bool / `false` | Boolean | `adjudicator_approves`: on, an `ACCEPT` ruling at a PR's current head (a fixer's or a review-only author's, #2952) over the reviewer's change request is acted on once the required checks are green: the adjudicator's comment login approves the head and dismisses that change request, so the PR can merge. Never for a `human_paths` diff or a held PR. Needs `seats.adjudicator.login`; `show` says when it is inert. |
| `adjudicator_file_issues` | bool / `false` | Boolean | `adjudicator_file_issues` (#1864): on, the findings the adjudicator rules valid but not blocking (every one it lets through on an `ACCEPT`; on a `REJECT` or `RESPEC`, those apart from what the next round must fix) are filed as issues after the ruling, by the reader, labelled `adjudicator-found`, as follow-ups to the PR; at most 3 a ruling and 25 a day. |
| `adjudicator_ruled_round` | bool / `true` | Boolean | `adjudicator_ruled_round` (#2793): on, when the cap is spent and the adjudicator rules `REJECT` because the work is unfinished (`--kind unfinished`, with its must-do list), the host grants one more round on its own, once per PR: a fixer turn works from the list, and the head it pushes gets one more verdict, scoped to the list and the round's changes (other findings become follow-up issues). A change request after that round goes to the adjudicator again; a second `REJECT` is the operator's. Only on a fixer's PR with unattended fixer pushes on. Off: every `REJECT` waits for the operator. |
| `change_proof` | bool / `false` | Boolean | `change_proof` (#1782): on, before each reviewer turn the host runs the test methods the PR adds or changes against its merge base (with the PR's test files) and at the head, in the sandbox, and tells the reviewer whether they fail without the change and pass with it; at most `change_proof_max` tests, kept per head; informs, never blocks |
| `main_flake_rerun` | bool / `false` | Boolean | `main_flake_rerun` (#1784): on, a red main head that looks like a flake (every failing test passed in a sibling job, or every failure is a timeout) has its failed jobs rerun once, as the first maintainer whose token the loop holds, before any `main_red` notice; a rerun that passes sends a routine `main_flaked` notice. Off: every red main is a `main_red` notice. |
| `pr_infra_rerun` | bool / `true` | Boolean | `pr_infra_rerun` (#670): when every failed required check on a PR stopped before any test ran (no runner, or a setup step with no test step before it: GitHub's own, a checkout, `setup-*` or cache action, or a step named exactly in `ci_setup_steps`), it is infrastructure: no CI-fix turn, and on, the watchdog reruns each workflow run's infrastructure jobs once (one such job alone; several with the run's other failed jobs) as the first maintainer whose token the loop holds, never a seat. One `ci_failed` notice per failed job. A second setup failure, or a rerun that never starts or whose outcome went unrecorded, waits for you; a test failure after the rerun goes to the fixer. Off: no rerun, still no CI-fix turn; the head waits for you. |
| `ci_setup_steps` | str / `""` | Comma-separated step names (a comma inside parentheses stays in the name); at most 50 unique names, each one printable line of up to 100 characters | `ci_setup_steps` (#670): the workflow steps, named exactly as GitHub shows them, that count as setup for `pr_infra_rerun`, besides GitHub's own and the checkout, `setup-*` and cache actions (e.g. `Install bubblewrap`). A failure in any other step, whatever its name, is a test failure and goes to the fixer. Blank = not set here: the loop keeps its own list (default none). |
| `update_behind` | bool / `false` | Boolean | `update_behind` (#1785): on, a loop PR GitHub reports as behind its base is brought up to date by the host: with no turn of the PR queued or running, no change request the fixer still owes, no adjudicator's ACCEPT still being acted on (#2364) and no hold for a person, it merges the base in as the fixer seat (a clean merge with no workflow change only, under a lease on the head). When the head before was approved (by the reviewer, or by the adjudicator on its ACCEPT) and ready to merge but for being behind, and the base's new commits touch no path the PR changed, the approval carries over to the merged head (CI must still pass there); otherwise the new head is reviewed as usual. Needs unattended fixer pushes, and a base that requires up-to-date branches. Off: a behind loop PR waits for a person or the fixer. |
| `change_proof_max` | str / `""` | Whole number 1-50, or blank | `change_proof_max`; the changed test methods the change proof runs per head. Blank = the loop's own value, else 20. |
| `provider_breaker_failures` | str / `""` | Whole number 0-20, or blank | `provider_breaker_failures` (#1155): turns in a row that die on a provider error (an HTTP error or an unreachable provider) before every seat on that account waits, 15 minutes and doubling up to 2 hours, spending no retry. 0 = off. Blank = the loop's own value, else 3. |
| `review_only_update` | bool / `false` | Boolean | `review_only_update`: on, the host also pushes a clean merge of the base into a conflicting review-only PR's same-repository branch, with a lease on the head it read. Needs unattended fixer pushes; never resolves a real conflict or a workflow change. Pushes only a PR GitHub reports as behind, which needs the base to require up-to-date branches; without that, only the notice applies. Off: a notice names the merged PRs, the files and the commands. A dry merge that ran is cached per head and base tip (that saves the assessment's fetch and dry merge; a retried update that reaches the broker's update fetches the branch and base again, and one that stops before it, such as while unattended pushes are off, fetches nothing); a fork, an unreadable base tip or a dry merge that could not run is not, so each sweep repeats it (a fork never fetches or pushes). |
| `observer_weekly_report` | str / `""` | A weekday and a UTC time, `mon 09:00`; `off`; or blank | `observer.weekly_report`: when the observer feed gets the week's report (see [observer](observer.md#weekly-report)). `init` uses it for a new feed when `--observer-weekly-report` isn't given; `apply` sets it, and `off` clears it. Refused for a loop with no observer feed or an unreadable time. Blank = the loop's own value. |
| `observer_events` | str / `""` | Comma-separated event names from [observer](observer.md) (for example `approved, escalation, shadow`), `all`, or blank | `observer.events`: which transitions the observer feed sends (#1424: add `shadow` here to hear what the shadow review decided at an approved head). `apply` sets the list, sorted and deduplicated; `all` removes it, so every event is sent, including ones added later. `init` uses it for a new feed when `--observer-events` isn't given. Refused for a loop with no observer feed or an unknown event name. Blank = the loop's own list, else all. |
| `host_notice_route` | str / `""` | A route name no loop uses | The host notice destination (#3132): one route for the whole host for a refused loop config no loop can report, written to `~/.hermes/diaktoros-host.json`, never a loop file. `apply` sets it with the loop's gateway when it differs; `init`/`setup` use it as their default. Blank = the host keeps its own (`hermes dk set --host-notice-route`, [operations](operations.md)). |
| `host_notice_deliver` | str / `""` | A platform (telegram, discord, ...) | Where the gateway delivers host notices. Blank = telegram, or the host's own destination's. |
| `required_checks` | str / `""` | Comma-separated check names (a comma inside parentheses stays in the name); at most 50 unique names, each one printable line of up to 100 characters; never `diaktoros/review` (require it in branch protection) | `required_checks`: only these gate an approval and the CI hold; others are optional. A required check that never reports at the head is refused on approval and holds the review (up to an hour) whatever `review_after_ci` is. |
| `ci_coverage` | str / `""` | `CHECK=COVERS` entries separated by ` ;; `; at most 50 unique names (each one printable line of up to 100 characters, no `=` or `;;`), each text one printable line of up to 200 characters | `ci_coverage` (#756): what each CI check covers, for the reviewer. A covering check that is green at the head, as the host read it, moves its item out of the review's `Not verified`; a red, running, cancelled or missing one does not. Blank keeps the loop's own map; empty = the reviewer is told nothing. |
| `prices` | str / `""` | `MODEL=INPUT/CACHED/OUTPUT`, `MODEL=subscription` or `MODEL=subscription:INPUT/CACHED/OUTPUT` entries separated by commas, US dollars per million tokens, each 0-10,000; at most 50 models (each 1-100 printable characters, no space, `=` or `,`) | `prices` (#1790): what each model costs, for `stats`' cost estimate; a model with no entry is unpriced, a subscription model is shown as `subscription` and its API list prices, when given, add an API-equivalent figure that is never counted as spend (#2241). Blank keeps the loop's own table |
| `generated` | str / `""` | `PATH[,PATH...]=COMMAND` entries separated by ` ;; `; paths repo-relative (no `..`, `.git`, comma or `=`), command one printable line | `generated`: files the host regenerates when a PR's only merge conflicts are in them (#551). Blank keeps the loop's own list; empty = off. Takes effect only with `unattended_fixer_push` on. |
| `shadow_profile` | str / `""` | A Hermes profile name, or `off` | `shadow.profile`: the profile shadow reviews run as (#218), a second reviewer model in no-write mode whose verdicts are recorded and never posted. Never the reviewer's own profile (doctor fails it). `off` turns shadow reviews off. Blank keeps the loop's own value. |
| `shadow_daily_tokens` | str / `""` | A whole number of tokens, or blank | `seats.shadow.daily_tokens`: tokens (in + out) shadow reviews may spend per local day; once spent, the next shadow waits for midnight. Blank keeps the loop's own value. |
| `shadow_every` | str / `""` | A whole number, 1-1000 | `shadow.every`: one in this many reviewer turns also gets a shadow review (default 5), which runs only once that turn approves the head; a turn that requests changes gets none (#1647). Needs a shadow profile. Blank keeps the loop's own value. |
| `shadow_escalate` | str / `""` | `on` or `off` | `shadow.escalate` (#1004): on, a PR is not ready to merge while its shadow review is running, or after it requested changes. Needs `shadow_every` 1, or `shadow_always_paths` (#1788: those PRs are held at every head, the rest only when sampled). Blank keeps the loop's own value (default off). |
| `shadow_file_issues` | str / `""` | `on` or `off` | `shadow.file_issues` (#914): on, the issues a shadow review asks to file are filed by the reader once the real review exists and didn't file them, labelled `shadow-found`, up to `shadow_issues_daily` a day. Needs a shadow profile. Blank = not set here: the loop keeps its own value (default: off) |
| `shadow_issues_daily` | str / `""` | Whole number 0-1000 | `shadow.issues_daily` (#1515): the most shadow-found issues filed per repo in a rolling 24 hours; `0` = no cap. Issues over the cap stay `recorded` and are filed on a later sweep. Needs a shadow profile, and does nothing unless `shadow_file_issues` is on. Blank = not set here: the loop keeps its own value (default: 25) |
| `shadow_always_paths` | str / `""` | Comma-separated glob patterns; at most 50 unique, each up to 200 characters | `shadow.always_paths` (#1788): a PR that changes a matching path gets a shadow review at every head, whatever `shadow_every` says. Needs a shadow profile. Blank = not set here: the loop keeps its own list (unset: sampling alone) |
| `shadow_never_paths` | str / `""` | Comma-separated glob patterns; at most 50 unique, each up to 200 characters | `shadow.never_paths` (#1788): a PR that changes only matching paths gets no shadow review; an always path wins. Needs a shadow profile. Blank = not set here: the loop keeps its own list (unset: sampling alone) |
| `human_paths` | str / `""` | Comma-separated glob patterns; at most 50 unique, each up to 200 characters | `human_paths`: a diff touching one is never approved by the loop; when the reviewer would approve, the approval is left to a person and the head is held. Blank keeps the loop's own list. |
| `fixer_check` | str / `""` | One printable line, at most 500 characters | `fixer_check`: one command the fixer and issue-fix turns run before publishing, besides the tests they touched. Blank keeps the loop's value; `set --fixer-check ''` clears it. |
| `reviewer_max_steps` | str / `""` | Whole number 8-200, or blank | `seats.reviewer.max_steps`; agent steps one reviewer turn may take. `init`/`setup` start a new loop from it (`--reviewer-max-steps` overrides). Blank = not set here: the loop keeps its own value or the role default. |
| `fixer_max_steps` | str / `""` | Whole number 8-200, or blank | `seats.fixer.max_steps`; agent steps one fixer turn (and an issue fix) may take. `init`/`setup` start a new loop from it (`--fixer-max-steps` overrides). Blank = not set here. |
| `reviewer_daily_tokens` | str / `""` | Whole number of tokens, 1-10000000000, or blank | `seats.reviewer.daily_tokens`; tokens (in + out) the reviewer may spend per local day. Once spent, the next turn waits for midnight; a turn in flight is not killed. Only fires where the provider reports usage. `init`/`setup` start a new loop from it (`--reviewer-daily-tokens` overrides). Blank = not set here. |
| `fixer_daily_tokens` | str / `""` | Whole number of tokens, 1-10000000000, or blank | `seats.fixer.daily_tokens`; the same for the fixer and issue fixes. Blank = not set here. |
| `auto_fix_labels` | str / `""` | Comma-separated labels from `triage.labels`, never P0-P2, or blank | `triage.auto_fix_labels`; issues triage labels with one are handed to the fixer host-side, no maintainer needed. Needs the loop's `triage.fix_label`, else apply is refused. Blank = not set here (default: person-only trigger). |
| `auto_fix_daily` | str / `""` | Whole number 1-1000, or blank | `triage.auto_fix_daily`; automatic issue fixes per local day (default 25). Needs `auto_fix_labels`. Blank = not set here. |
| `fix_daily_turns` | str / `""` | Whole number 1-1000, or blank | `triage.fix_daily_turns`; issue-fix turns per local day. Needs the loop's triage block (issue triage on), else apply is refused; it does not need `triage.fix_label` — without one the cap is kept but inert (no issue is handed to the fixer). A new loop has no triage block, so `init` (and `setup`) refuses a non-blank value and writes nothing; turn triage on and set it with `triage --loop LOOP --enable --triage-profile P --author A --labels L --fix-daily-turns N`, or `apply` once triage is on. Blank = not set here. |
| `attribution` | bool / `true` | Boolean; CLI reader also recognizes boolean words | `attribution`; signs plugin-mediated reviews/comments and commit trailers. See the attribution-only apply limitation below. |

The form deliberately has **no reader login/token field**, no observer destination (only the
weekly report's time, for a feed that already exists), no way to turn triage on (only its caps
and auto-fix labels, for a loop that already has it),
no allowlist editor, no route-name editor, no per-seat model picker and no unattended-push
consent field. Supply the reader at installation or with `set --read-token`, configure observer
and triage through their documented commands, and enable push policy only with `fixer-push`.
Change a profile model through Hermes, not through this form. Runtime overrides are separate.

## Defaults, blanks and coercion

For **new loops**, `settings_defaults` substitutes schema defaults for `None`/empty strings.
It converts integer settings with `int(...)`, string settings with `str(...)`, and falls back
to the default when conversion raises `TypeError`/`ValueError`. These are reader behaviors,
not assurances that arbitrary malformed data is harmless: whitespace strings and some
non-finite numeric values can still fail later validation. Supply properly typed fields.

For **existing loops**, `apply_settings` tests the raw form first: absent, `None`, empty or
whitespace-only fields are not set here and do not reset a loop. This rule includes numeric
knobs, identity strings and attribution. Explicit `false` and zero are supplied values, not
blanks; a supplied zero cap/concurrency/budget is refused, not interpreted as omission.
An empty form preserves a loop's own nondefault settings.

The boolean reader recognizes actual booleans and case-insensitive `true/on/yes/1` or
`false/off/no/0`; other values fall back to schema default. Prefer the form's boolean control.
The `set --attribution` CLI accepts only `on` or `off`.

`settings` marks stored values `[set]` and others `[default]`. A display label is not proof
that a field is effective: whitespace-only raw entries can look set yet be ignored by apply.
Check the proposed diff and then the named loop's `status`.

## Concurrency inheritance

Capacity is per seat, not one shared reviewer-plus-fixer pool:

- If **both working-seat fields (`reviewer_concurrency`, `fixer_concurrency`) are supplied and equal**, apply writes that value as the
  loop-level `concurrency` and removes working-seat pins that agree with it.
- If **both are supplied but differ**, the loop default becomes 1 and each differing seat
  gets its own explicit override.
- If **only one is supplied**, only that seat gets a pin; the loop default and other seat
  remain unchanged.
- If **neither is supplied**, loop default and pins remain unchanged.

The other two concurrency fields, `shadow_concurrency` and `triage_concurrency`, are not part of this rule:
each writes only its own `seats.shadow.concurrency` / `seats.triage.concurrency`, never the loop default, and
never touches the working-seat pins. Blank keeps the stored value.

`set --concurrency` subsequently affects only unpinned working seats. A form that explicitly
owns both seat values can reconcile their pins again. Adjudicator/triage do not inherit the
working-seat concurrency default. Concurrency above 1 requires a clone for reviewer/fixer, and for shadow/triage
at normalization unless the isolated worker's runtime file (`diaktoros-runtime.json`) exists:
with it every production turn is sandbox-isolated, so nothing is shared.

`turn_budget_s` is a loop default, not a reset of `seats.<seat>.turn_budget_s`. Form apply does
not clear per-seat turn budgets or daily caps. Queued and running ledger rows retain the
budget they were given; a later CLI retry records the current seat budget.

## Identity and token-file validation

Profile names start alphanumeric and contain letters, digits, `.`, `_` or `-`. Named
profiles must exist with a nonempty `config.yaml`; symlinked profile directories are refused.
Reviewer/fixer profile homes and logins must differ. An adjudicator profile must be independent
of both seats when checked for a moved role.

Changing a login does **not** change repository allowlists. The reviewer login must already
be in `reviewers`, the fixer in `fixers`. The form moves `reviewer_seat` with the reviewer login
so the route and counted verdict selector remain aligned. Display names already supplied by
the loop are preserved rather than treated as identities.

Only selected effective credential paths are checked before init/apply writes; ignored stale
PAT fields on App seats cannot refuse the push, even when their files are missing. Metadata validation expands `~`, requires an
absolute path, follows symlinks, and rejects missing files, directories, foreign ownership
and **any** group/other permission bit. A mode-0600 file is the recommended shape; the rule is
not exactly “must equal 0600.” It does not open the file during this metadata check.

Subsequent credential-reference validation **does read files** to establish nonempty readable
content; never assume init/apply are credential-free simply because the first check uses stat.
Tokens are not printed. Live principal checks belong to selftest and the write broker (a PAT through `GET /user`; an App
through `GET /app` and `GET /users/<slug>[bot]`, since an installation token cannot call `/user`): distinct
file paths and claimed login strings do not prove distinct actual GitHub principals.
See [Accounts](accounts.md) and [Security](security.md).

A credential-kind, App-id or key/token-path change is an identity change for busy-seat checking,
just like a profile/login move.
A form token path without an effective login is refused. Adjudicator profile/login/token fields
land only with an existing adjudicator route; no adjudicator route is created from these fields.
Blank cannot clear a saved identity: for the optional comment login, `set --adjudicator-login ""`
is the explicit clearing path.

### Selecting an App credential

For reviewer, fixer and optional adjudicator, set the existing login plus both App fields.
An App id is positive ASCII decimal (at most 20 digits); the key is an absolute (or `~/`) private-key path.
The App-id/key pair must be complete: a partial pair refuses, while a blank pair preserves
the loop’s current mapping. A complete pair selects `apps` and removes all case-variant
`tokens` entries for that target login.

Do not supply two credential choices: a simultaneous PAT path and App pair refuses unless
the PAT path matches the existing PAT mapping or the App tuple already matches the loop,
in which case it is stale data, not a new App choice.
Clear the PAT form field when selecting App. With no App pair, a PAT field for an existing
App login is ignored with a note; it never silently migrates App to PAT. To move a seat
between App and PAT deliberately, use `hermes dk identity --loop ID --seat SEAT --pat LOGIN=PATH`
(or `--app`). `apply` refuses a form login that would move an App seat back to a PAT unless you pass
`--identity-from-form`.

The reader has no App form fields: use `set --read-token LOGIN --app LOGIN=APP_ID:/abs/key.pem`,
where `LOGIN` is the App's bot login (`<app-slug>[bot]`). `--app` refuses any other login, so
moving a person's reader account to an App changes `--read-token` to the bot login as well.
An App can also be the hook admin (`--admin-token`, with Webhooks and Administration: Read
and write; #1196). These fields don't make Apps, install them or set their webhooks: see
[Getting started with GitHub Apps](github-apps.md) (`create-apps`, `app-webhook`). Nor do they
change branch protection: `protect` requires the `diaktoros/review` check.
The Desktop inspection is GET-only and does not open PEMs or mint credentials.

## Preview and apply

Replace the quoted placeholders with actual values; quoting only protects shell syntax.

```bash
hermes dk settings
hermes dk apply --loop "<loop-id>" --dry-run
hermes dk apply --loop "<loop-id>"
hermes dk status --loop "<loop-id>"
hermes dk doctor --loop "<loop-id>"
```

- `settings` takes no plugin flags and displays current-profile defaults plus current loops.
- `--loop` selects exactly one existing loop; it is required for apply.
- `--dry-run` previews form/route changes without requested writes. Hook listings may be read;
  the live busy-seat check happens after the dry-run path, so preview is not approval to rebind.
- Omitting dry-run performs the apply. Status reads effective configuration and actual route
  profile side by side; doctor checks installation health, including routes/hooks/model setup.

Identity/route reconciliation stages owned route updates and hook URL moves before publishing
the changed loop config. Route/hook readback must agree. Failures attempt rollback and report
any rollback failure. Never treat this as a single atomic filesystem-plus-GitHub transaction:
shims, explicit missing-route recreation and optional hook/cron repairs have separate steps.

If a role being rebound has a live turn, normal apply refuses. The override is explicit:

```bash
hermes dk apply --loop "<loop-id>" --while-busy --admin-token "<hook-admin-login>"
```

Here `--while-busy` permits the rebind while the live turn retains its starting identity;
`--admin-token` selects a previously mapped account with hook write access for remote moves
(the default is the reader). This is not a kill/restart command and does not convert an old
run into the newly selected identity. Prefer waiting for the turn to finish.

Apply also reconciles drifted plugin-owned route profiles/contracts and older adjudicator gate
scripts. If routes are missing, try intent-based `doctor --repair` first. Explicit extras:

```bash
hermes dk apply --loop "<loop-id>" --recreate-routes --hooks --watchdog-shim --admin-token "<hook-admin-login>" --dry-run
```

- `--recreate-routes` writes missing routes with new secrets from loop config and re-keys owned
  hooks; use only when the original intent cannot restore the route/secret.
- `--hooks` reconciles owned repository hooks, including enabled triage; missing hooks start paused.
- `--watchdog-shim` rewrites the shared cron entry script pinned to this plugin's watchdog.
- The admin account authorizes hook changes; dry-run previews without requested writes.

These extras do not come from form fields and do not edit other loops' repository configs.
The watchdog and some profile shims are shared infrastructure; see [Architecture](architecture.md).
Full options and exit codes: [Command reference](commands.md).

## Safety and implementation limits

- **Attribution follows the form and `set`.** `apply_settings` moves attribution only when the
  form explicitly stores a value, and `apply` includes it in its change list, so a form change
  affecting attribution alone is written and reported. `set --attribution` is the direct path
  for one loop:

  ```bash
  hermes dk set --loop "<loop-id>" --attribution off
  ```

  `--loop` names the repository loop; `--attribution off` disables its plugin-added signatures.
  Use `on` to restore them. Verify with `status` after either path.
- **No implicit push consent.** Arming hooks, selecting a fixer or increasing concurrency never
  enables unattended pushes. `fixer-push --enable` requires its separate race acknowledgement.
- **Selective validation.** Apply checks moved/rebound roles; an unchanged legacy profile may
  keep loading. A successful apply is not a full installation health report. Run doctor/selftest.
- **Not all previews are offline.** Dry-run apply can read remote hooks. Doctor's `--offline`
  skips its named network probes; selftest may resolve/refresh credentials and call providers.
- **Privacy and recovery.** Token paths belong in the form, never PAT strings. Do not copy
  runtime credentials into repository JSON. Origin/destination changes cannot forward unsettled
  observer outbox entries to another chat; reconcile notices first.
- **Existing data survives blanks.** Clearing a form field does not erase its effective loop
  identity, clone, origin or nondefault number. Use the documented loop-specific clearing paths,
  or a reviewed manual edit for fields without a CLI deletion flag.

## Related documentation

[Getting started](getting-started.md) · [Concepts](concepts.md) · [Commands](commands.md) ·
[Configuration](configuration.md) · [Accounts](accounts.md) · [Operations](operations.md) ·
[Security](security.md) · [Troubleshooting](troubleshooting.md) · [Observer](observer.md) ·
[Issues](issues.md) · [Architecture](architecture.md) · [Development](development.md)
