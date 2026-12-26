# Documentation

[Project overview](../README.md) · [Start installation](getting-started.md) · [Find a command](commands.md) · [Fix a symptom](troubleshooting.md)

## First installation

1. [Concepts](concepts.md): roles, eligible events, review budget and safety switches.
2. [Accounts and tokens](accounts.md): prepare distinct accounts, repository access and private token files.
3. [Getting started](getting-started.md): prerequisites, installation, guided or explicit configuration, checks and first PR. Running the seats as GitHub Apps instead of PATs? Follow [Getting started with GitHub Apps](github-apps.md) here.
4. [Operations](operations.md): watch the loop, change it, diagnose failures and remove it.

## What it does

Every capability below is on `main` and driven by the command named beside it. Run `hermes dk <command> --help` for the exact flags; [Commands](commands.md) is the full reference.

| Capability | What happens | Command |
| --- | --- | --- |
| **Try it first** | One sandboxed reviewer turn on any open PR you can read, printed and not posted; no loop is installed. `start` asks for what it needs and then offers a loop that only reviews, after that a fixer for it, and then an adjudicator and labels on new issues | `hermes dk start`, `hermes dk try` |
| **Review** | An isolated reviewer posts a real GitHub review at the exact head | hooks, or `hermes dk review` |
| **Fix** | The fixer answers the findings on the PR branch | hooks, or manual |
| **Issue triage** | New issues are classified; small ones are fixed | `hermes dk triage` |
| **CI repair** | Red CI goes to the fixer before the reviewer spends a verdict | `hermes dk set` |
| **Affected tests** | The fixer runs only the tests its change touches | `hermes dk set` |
| **Change proof** | Off until turned on: before each review the host runs the PR's new or changed Python `unittest` tests on its merge base, where they should fail, and at the head, where they should pass, and tells the reviewer which it found ([Change proof](change-proof.md)) | `hermes dk set --change-proof on` |
| **Rounds and the cap** | Verdicts are counted; at the cap the PR escalates | built in |
| **Adjudication** | A dispute goes to an adjudicator for a ruling | `hermes dk escalate` |
| **Shadow review** | Off until a shadow profile is set: a second model reviews the same head in no-write mode and posts nothing; where it disagrees with the real review is recorded | `hermes dk set --shadow-profile`, then `hermes dk report` |
| **Stalls** | A watchdog reports sleeps, drains queued work, repairs owned routes | scheduled job |
| **Merge readiness** | Open PRs that are safe to merge, in a safe order | `hermes dk ready` |
| **History** | Seat turns, timings, verdicts and cost over a window | `hermes dk stats` |
| **Why a PR is stuck** | The current gate, and what has to happen next | `hermes dk explain` |
| **Re-arm a failed run** | Retry a run that failed before writing anything | `hermes dk retry` |
| **Unstick a PR** | Take the next step a stuck PR is owed (queue or re-arm its fix, or ask for its review), or say whose move it is | `hermes dk unstick` |
| **Stop a run** | Cancel a queued, blocked, waiting or running run; only a retry re-arms it | `hermes dk cancel` |
| **Queue** | A queued run starts once its seat frees | `hermes dk drain` |
| **Disk** | Local review artifacts for merged or closed PRs are reclaimed | `hermes dk cleanup` |
| **Backup and restore** | One private archive of everything the plugin owns | `hermes dk backup`, `hermes dk restore` |
| **Desktop** | An optional page and status-bar item in Hermes Desktop | Desktop -> Capabilities |
| **Notices** | An optional observer feed posts transitions to a chat | [Observer](observer.md) |
| **Diagnosis** | Preflight, live-path selftest, and a webhook dry-run | `hermes dk doctor`, `hermes dk selftest`, `hermes dk trace` |
| **Regression replay** | Historical PRs with known problems, run end to end | `hermes dk corpus` |

## Choose by task

| Task | Page | Scope |
| --- | --- | --- |
| Install a first loop | [Getting started](getting-started.md) | Copyable examples, every example option explained, expected effects and verification |
| Understand the vocabulary | [Concepts](concepts.md) | Seats, profiles, hooks, gates, runtime, turns, handoffs and escalation |
| Provision or rotate credentials | [Accounts](accounts.md) | Distinct identities, token kinds/scopes, storage and verification |
| Look up an exact flag | [Commands](commands.md) | CLI reference; use for syntax, not as an installation tutorial |
| Edit defaults in the desktop or CLI | [Settings](settings.md) | Per-profile plugin defaults and staged `apply` |
| Inspect JSON and runtime settings | [Configuration](configuration.md) | Loop keys, runtime paths, models, state and environment overrides |
| Run a loop day to day | [Operations](operations.md) | Wiring, watchdog, preflight, selftest, explain, trace, pacing and recovery |
| Investigate a failure | [Troubleshooting](troubleshooting.md) | Symptom → cause → action |
| Add issue automation | [Issues](issues.md) | Opt-in triage and maintainer-label issue fixing |
| Prove a PR's tests fail without its change | [Change proof](change-proof.md) | Opt-in host run of a PR's changed tests on its merge base and at the head, before each review |
| Add a notification feed | [Observer](observer.md) | Delivery-only notices, destination binding, batching and retries |
| Evaluate trust and push risks | [Security](security.md) | Host/sandbox/broker boundary and explicit unattended-push policy |
| Review the Node/Python dependency plan | [Dependency prefetch design](dependency-prefetch-design.md) | Threat model, measured coverage and decision for fetching npm and PyPI dependencies (Rust and npm are built; Python is not yet) |
| Check the dependency plan's numbers | [Dependency prefetch sample](dependency-prefetch-sample.md) | The 69 projects measured for the design, each pinned to a commit and blob, with how each was classified and its per-project results |
| Run a loop as GitHub Apps | [Getting started with GitHub Apps](github-apps.md) | Make the Apps, set up or move a loop, events through the App's webhook, the merge check |
| Evaluate GitHub App identities | [GitHub App support](github-app-support.md) | What App bots can and can't do on GitHub, observed |
| Understand implementation | [Architecture](architecture.md) | Gates, ledgers, exact-head isolation, adjudication and reconciliation |
| Read why a run is held | [Hold explanations](hold-explanations.md) | The shared hold-reason contract behind `explain`, the watchdog and Desktop |
| Diagnose the Desktop page | [Desktop read diagnostics](desktop-read-diagnostics.md) | Telling a transport failure from a rejected payload or a missing prerequisite |
| Test or contribute | [Development](development.md) | Development workflow and verification |

## Conventions and boundaries

Shell examples quote angle-bracket placeholders so the shell does not interpret them as redirects. Replace them with your own values, keeping quotes. `ID` and `N` are generic loop-id and PR-number placeholders. Paths using `~/.hermes` assume the default Hermes home; select the operator/gateway home consistently and substitute its paths when using another profile or `HERMES_HOME`.

Fixer pushes are **off by default**. Arming hooks enables eligible reviewer turns; it does not authorize fixer pushes, triage or issue fixes. Commands that run inference can spend model quota. A no-model check is not an offline check, and an offline test result is not live acceptance evidence.

For Hermes itself, use the [authoritative Hermes documentation](https://hermes-agent.nousresearch.com/docs).
