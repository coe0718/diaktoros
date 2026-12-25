# Desktop settings guide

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
| Plugin settings form | The fields in [the table below](#every-form-field): defaults, identities and PAT/App paths, and loop policy | `init`/`setup` consume effective defaults for a new loop; `apply` overlays explicitly stored nonblank fields on one named loop. |
| Per-loop JSON | Repository, allowlists, routes, seats, consent policy, observer/triage and all effective loop settings | Use `set`, `triage`, `fixer-push`, or a carefully reviewed manual edit plus route reconciliation. See [Configuration](configuration.md). |
| Private runtime JSON | Host Hermes/Python/Rust paths and optional model overrides | `setup` detects/writes it; workers resolve models through the runtime. See [Configuration](configuration.md). |

`SETTINGS_SCHEMA` in `diaktoros/config/settings_form.py` is the one definition of the form:
`plugin.yaml:config_schema`, which Hermes renders, is generated from it
(`python3 tests/plugin_schema.py --write`; `tests/test_plugin_schema.py` fails when the block was
edited by hand), and every field has a row below (a test checks it). The schema supplies types, labels and defaults, not a complete
validation contract. The CLI handlers validate the resulting loop before their own writes.

## Every form field

One row per field: the label the form shows, its type and fresh default, and the loop-file key it
writes. What the setting does, the values it accepts and a loop's default are in
[Configuration](configuration.md), at the linked key. Blank string defaults mean **not set here**,
not a valid ready-to-run identity. Defaults are for a fresh form; existing loops retain values when
a field is absent/blank.

<!-- form-fields -->
| field | the form shows | type | fresh default | writes |
| --- | --- | --- | --- | --- |
| `cap` | Review cap (verdicts) | int | `3` | [`cap`](configuration.md#repository-and-identity-keys) |
| `reviewer_concurrency` | Reviews at once | int | `1` | [`seats.reviewer.concurrency`](configuration.md#capacity-and-pacing) |
| `fixer_concurrency` | Fixes at once | int | `1` | [`seats.fixer.concurrency`](configuration.md#capacity-and-pacing) |
| `shadow_concurrency` | Shadow reviews at once | str | blank | [`seats.shadow.concurrency`](configuration.md#capacity-and-pacing) |
| `triage_concurrency` | Issue triages at once | str | blank | [`seats.triage.concurrency`](configuration.md#capacity-and-pacing) |
| `clone` | Clone path (optional with the runtime file) | str | blank | [`clone`](configuration.md#paths-and-cleanup-boundaries) |
| `base` | Base branch | str | `main` | [`base`](configuration.md#repository-and-identity-keys) |
| `grace_min` | Watchdog grace (minutes) | int | `35` | [`grace_min`](configuration.md#timers-and-turn-budgets) |
| `ttl_min` | Seat slot TTL (minutes) | int | `45` | [`ttl_min`](configuration.md#timers-and-turn-budgets) |
| `inflight_ttl_min` | In-flight mark TTL (minutes) | int | `10` | [`inflight_ttl_min`](configuration.md#timers-and-turn-budgets) |
| `turn_budget_s` | Turn budget (seconds) | int | `900` | [`turn_budget_s`](configuration.md#timers-and-turn-budgets) |
| `reply_settle_seconds` | Reply settle (seconds) | int | `120` | [`reply_settle_seconds`](configuration.md#timers-and-turn-budgets) |
| `host` | Webhook host | str | blank | [`host`](configuration.md#repository-and-identity-keys) |
| `reviewer_profile` | Reviewer's Hermes profile | str | blank | [`seats.reviewer.profile`](configuration.md#repository-and-identity-keys) |
| `fixer_profile` | Fixer's Hermes profile | str | blank | [`seats.fixer.profile`](configuration.md#repository-and-identity-keys) |
| `reviewer_login` | Reviewer's GitHub login | str | blank | [`seats.reviewer.login`](configuration.md#repository-and-identity-keys) |
| `fixer_login` | Fixer's GitHub login | str | blank | [`seats.fixer.login`](configuration.md#repository-and-identity-keys) |
| `adjudicator_profile` | Adjudicator's Hermes profile (optional) | str | blank | [`adjudicator.profile`](configuration.md#adjudication) |
| `reviewer_token_file` | Reviewer's token file (path only) | str | blank | [`tokens`](configuration.md#repository-and-identity-keys) |
| `fixer_token_file` | Fixer's token file (path only) | str | blank | [`tokens`](configuration.md#repository-and-identity-keys) |
| `adjudicator_login` | Adjudicator's GitHub login (optional) | str | blank | [`seats.adjudicator.login`](configuration.md#adjudication) |
| `adjudicator_token_file` | Adjudicator's token file (path only, optional) | str | blank | [`tokens`](configuration.md#repository-and-identity-keys) |
| `reviewer_app_id` | Reviewer's GitHub App id | str | blank | [`apps`](configuration.md#repository-and-identity-keys) |
| `reviewer_app_key_file` | Reviewer's App key file (path only) | str | blank | [`apps`](configuration.md#repository-and-identity-keys) |
| `fixer_app_id` | Fixer's GitHub App id | str | blank | [`apps`](configuration.md#repository-and-identity-keys) |
| `fixer_app_key_file` | Fixer's App key file (path only) | str | blank | [`apps`](configuration.md#repository-and-identity-keys) |
| `adjudicator_app_id` | Adjudicator's GitHub App id | str | blank | [`apps`](configuration.md#repository-and-identity-keys) |
| `adjudicator_app_key_file` | Adjudicator's App key file (path only) | str | blank | [`apps`](configuration.md#repository-and-identity-keys) |
| `reviewer_max_steps` | Reviewer's agent steps per turn | str | blank | [`seats.reviewer.max_steps`](configuration.md#capacity-and-pacing) |
| `fixer_max_steps` | Fixer's agent steps per turn | str | blank | [`seats.fixer.max_steps`](configuration.md#capacity-and-pacing) |
| `reviewer_daily_tokens` | Reviewer's daily token budget | str | blank | [`seats.reviewer.daily_tokens`](configuration.md#capacity-and-pacing) |
| `shadow_daily_tokens` | Shadow reviews' daily token budget | str | blank | [`seats.shadow.daily_tokens`](configuration.md#capacity-and-pacing) |
| `fixer_daily_tokens` | Fixer's daily token budget | str | blank | [`seats.fixer.daily_tokens`](configuration.md#capacity-and-pacing) |
| `auto_fix_labels` | Auto-fix labels (comma-separated) | str | blank | [`triage.auto_fix_labels`](configuration.md#issue-triage-and-issue-fixes) |
| `auto_fix_daily` | Auto-fix daily cap (issues) | str | blank | [`triage.auto_fix_daily`](configuration.md#issue-triage-and-issue-fixes) |
| `fix_daily_turns` | Issue-fix daily cap (turns) | str | blank | [`triage.fix_daily_turns`](configuration.md#issue-triage-and-issue-fixes) |
| `review_only` | Review-only authors (comma-separated) | str | blank | [`review_only`](configuration.md#write-policy-and-attribution) |
| `maintainers` | Maintainers (comma-separated) | str | blank | [`maintainers`](configuration.md#write-policy-and-attribution) |
| `operator_agents` | Operator agents (comma-separated) | str | blank | [`operator_agents`](configuration.md#write-policy-and-attribution) |
| `review_only_cap` | Review-only verdict cap | str | blank | [`review_only_cap`](configuration.md#write-policy-and-attribution) |
| `review_only_rerequest_grants` | A maintainer's GitHub re-request grants a round | bool | `false` | [`review_only_rerequest_grants`](configuration.md#write-policy-and-attribution) |
| `observer_weekly_report` | Weekly report (weekday and UTC time) | str | blank | [`observer.weekly_report`](configuration.md#observer-configuration) |
| `observer_events` | Observer feed events (comma-separated) | str | blank | [`observer.events`](configuration.md#observer-configuration) |
| `host_notice_route` | Host notice route (refused configs) | str | blank | [`host.notice.route`](configuration.md#observer-configuration) |
| `host_notice_deliver` | Host notice platform | str | blank | [`host.notice.deliver`](configuration.md#observer-configuration) |
| `ci_fix_cap` | CI-fix turns per PR | str | blank | [`ci_fix_cap`](configuration.md#write-policy-and-attribution) |
| `finding_fix_cap` | Fixes before a repeated finding gets a ruling | str | blank | [`finding_fix_cap`](configuration.md#write-policy-and-attribution) |
| `kind_labels` | Label a pull request with its kind | bool | `false` | [`kind_labels`](configuration.md#write-policy-and-attribution) |
| `review_only_daily` | Review-only daily cap (turns) | str | blank | [`review_only_daily`](configuration.md#write-policy-and-attribution) |
| `review_only_update` | Merge the base into review-only PRs | bool | `false` | [`review_only_update`](configuration.md#write-policy-and-attribution) |
| `required_checks` | Required CI checks (comma-separated) | str | blank | [`required_checks`](configuration.md#write-policy-and-attribution) |
| `shadow_profile` | Shadow review profile | str | blank | [`shadow.profile`](configuration.md#shadow-reviews) |
| `shadow_every` | Shadow one in N reviews | str | blank | [`shadow.every`](configuration.md#shadow-reviews) |
| `shadow_escalate` | Shadow review holds the PR | str | blank | [`shadow.escalate`](configuration.md#shadow-reviews) |
| `shadow_file_issues` | File the shadow's issues | str | blank | [`shadow.file_issues`](configuration.md#shadow-reviews) |
| `shadow_issues_daily` | Shadow issues a day | str | blank | [`shadow.issues_daily`](configuration.md#shadow-reviews) |
| `shadow_always_paths` | Always shadow these paths (comma-separated globs) | str | blank | [`shadow.always_paths`](configuration.md#shadow-reviews) |
| `shadow_never_paths` | No shadow when only these change (comma-separated globs) | str | blank | [`shadow.never_paths`](configuration.md#shadow-reviews) |
| `human_paths` | Human-only paths (comma-separated globs) | str | blank | [`human_paths`](configuration.md#write-policy-and-attribution) |
| `ci_coverage` | What each CI check covers (NAME=COVERS, ';;' between entries) | str | blank | [`ci_coverage`](configuration.md#write-policy-and-attribution) |
| `prices` | Model prices (MODEL=INPUT/CACHED/OUTPUT, MODEL=subscription or MODEL=subscription:INPUT/CACHED/OUTPUT, $ per million tokens, commas between) | str | blank | [`prices`](configuration.md#write-policy-and-attribution) |
| `generated` | Generated files (PATH[,PATH]=COMMAND, ';;' between entries) | str | blank | [`generated`](configuration.md#write-policy-and-attribution) |
| `fixer_check` | Fixer's always-run check (command) | str | blank | [`fixer_check`](configuration.md#write-policy-and-attribution) |
| `ingress` | Where events arrive | str | blank | [`ingress`](configuration.md#write-policy-and-attribution) |
| `ingress_app` | Ingress App | str | blank | [`ingress_app`](configuration.md#write-policy-and-attribution) |
| `merge_check` | Post the diaktoros/review merge check | str | blank | [`merge_check`](configuration.md#write-policy-and-attribution) |
| `review_after_ci` | Review after CI finishes | bool | `false` | [`review_after_ci`](configuration.md#write-policy-and-attribution) |
| `fix_ci` | Fix a failed CI check | bool | `false` | [`fix_ci`](configuration.md#write-policy-and-attribution) |
| `ci_webhook` | Act on CI when it finishes | bool | `false` | [`ci_webhook`](configuration.md#write-policy-and-attribution) |
| `comment_webhook` | Wake the fixer on an issue reply | bool | `false` | [`comment_webhook`](configuration.md#write-policy-and-attribution) |
| `protection_webhook` | Re-check protection when it changes | bool | `false` | [`protection_webhook`](configuration.md#write-policy-and-attribution) |
| `fixer_scope_lock` | Hold fixes outside the findings' files | bool | `false` | [`fixer_scope_lock`](configuration.md#write-policy-and-attribution) |
| `bounce_before_review` | Send unfinished fixes back before review | bool | `true` | [`bounce_before_review`](configuration.md#write-policy-and-attribution) |
| `adjudicator_approves` | Approve on an adjudicator ACCEPT | bool | `false` | [`adjudicator_approves`](configuration.md#write-policy-and-attribution) |
| `adjudicator_file_issues` | File the adjudicator's follow-ups | bool | `false` | [`adjudicator_file_issues`](configuration.md#write-policy-and-attribution) |
| `adjudicator_ruled_round` | Grant a ruled round on unfinished work | bool | `true` | [`adjudicator_ruled_round`](configuration.md#write-policy-and-attribution) |
| `main_flake_rerun` | Rerun a flaky red main once | bool | `false` | [`main_flake_rerun`](configuration.md#write-policy-and-attribution) |
| `pr_infra_rerun` | Rerun a PR's infrastructure failure once | bool | `true` | [`pr_infra_rerun`](configuration.md#write-policy-and-attribution) |
| `ci_setup_steps` | Setup steps (exact names, comma-separated) | str | blank | [`ci_setup_steps`](configuration.md#write-policy-and-attribution) |
| `update_behind` | Bring a behind loop PR up to date | bool | `false` | [`update_behind`](configuration.md#write-policy-and-attribution) |
| `change_proof` | Prove the changed tests | bool | `false` | [`change_proof`](configuration.md#write-policy-and-attribution) |
| `change_proof_max` | Changed tests proved per head | str | blank | [`change_proof_max`](configuration.md#write-policy-and-attribution) |
| `provider_breaker_failures` | Provider failures before the account waits | str | blank | [`provider_breaker_failures`](configuration.md#write-policy-and-attribution) |
| `attribution` | Sign what the loop posts | bool | `true` | [`attribution`](configuration.md#write-policy-and-attribution) |
<!-- /form-fields -->

The form deliberately has **no reader login/token field**, no observer destination (only the
weekly report's time and the event list, for a feed that already exists), no way to turn triage on
(only its caps and auto-fix labels, for a loop that already has it), no allowlist editor, no
route-name editor, no per-seat model picker, no roots, marker grace, cooldown or per-seat
`daily_turns` caps, and no unattended-push consent field. A form does not own all repositories.
Supply the reader at installation or with `set --read-token`, configure observer and triage
through their documented commands, and enable push policy only with `fixer-push`. Change a
profile model through Hermes, not through this form. Runtime overrides are separate.

## Defaults, blanks and coercion

For **new loops**, `settings_defaults` substitutes schema defaults for `None`/empty strings.
It converts integer settings with `int(...)`, string settings with `str(...)`, and falls back
to the default when conversion raises `TypeError`/`ValueError`. These are reader behaviors,
not assurances that arbitrary malformed data is harmless: whitespace strings and some
non-finite numeric values can still fail later validation, so do not use that fallback as input
validation for hand edits. Supply properly typed fields. An explicit flag wins over the form's
value (`--reviewer-max-steps`, `--fixer-max-steps`, `--reviewer-daily-tokens`), and a form's
fixer login must be eligible on `init` even if explicit fixer flags were passed.

For **existing loops**, `apply_settings` tests the raw form first: absent, `None`, empty or
whitespace-only fields are not set here and do not reset a loop. This rule includes numeric
knobs, identity strings and attribution. Explicit `false` and zero are supplied values, not
blanks; a supplied zero cap/concurrency/budget is refused, not interpreted as omission.
An empty form preserves a loop's own nondefault settings.

The boolean reader recognizes actual booleans and case-insensitive `true/on/yes/1` or
`false/off/no/0`; other values fall back to schema default. Prefer the form's boolean control.
Loop JSON booleans remain strict. The `set --attribution` CLI accepts only `on` or `off`.

List fields are split on commas: `required_checks` and `ci_setup_steps` on commas outside
parentheses, `prices` entries on commas, and `generated` and `ci_coverage` entries on `;;`.
`ingress` and `merge_check` take any case.

`settings` marks stored values `[set]` and others `[default]`. A display label is not proof
that a field is effective: whitespace-only raw entries can look set yet be ignored by apply.
Check the proposed diff and then the named loop's `status`.

## Concurrency inheritance

Capacity is per seat, not one shared reviewer-plus-fixer pool:

- If **both working-seat fields (`reviewer_concurrency`, `fixer_concurrency`) are supplied and equal**, apply writes that value as the
  loop-level `concurrency` and removes working-seat pins that agree with it.
- If **both are supplied but differ**, the loop default becomes 1, and only the seats that
  differ from it carry pins.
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
A form token path without an effective login is refused. Adjudicator profile/login/token and App fields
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
