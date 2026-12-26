<p align="center"><img src="docs/assets/diaktoros-logo.webp" alt="Diaktoros" width="600"></p>

# Diaktoros

**Bounded, autonomous software maintenance for Hermes.**

## Try it

You need Linux with working bubblewrap (`bwrap`) and unprivileged user namespaces, Hermes as a Git checkout with its venv, one Hermes profile with a model, and one GitHub token that can read the repository. No loop, second account, webhook or gateway.

```bash
hermes plugins install diaktoros
GH_TOKEN=... hermes dk try --repo "<owner>/<repository>" --pr <number>
```

Hermes scans a plugin before it installs it. For Diaktoros, expect the verdict `caution` and one question when you install from the Git URL, or from a catalog entry that has not been reviewed at this release yet; answer yes, or pass `--force`. The findings behind it are true and few: the plugin drives a sandbox, so its self-test tries to read protected host paths from inside to prove it cannot, and it prints the root command that turns user namespaces on. Each one is listed with its reason in [`catalog/scan-reviewed.json`](catalog/scan-reviewed.json), and CI checks that list against Hermes's scanner on every change.

It runs the reviewer once, in the sandbox, on any open pull request the token can read, and prints the review it would post. Nothing is posted and nothing is installed. It spends one reviewer turn of the profile's model. A run on a fork's pull request, trimmed:

```text
hermes dk try: one reviewer turn on pytest-dev/pluggy#856. Nothing is posted; nothing is installed.
  reviewer: profile vex: openai-codex / gpt-6.1-terra via chatgpt.com [codex_responses, OAuth (host-refreshed)]
  CI at head: 19 passed, 1 failed (Timeline protection). ...
  running in the sandbox (up to 900s)...

== the review it would post: REQUEST_CHANGES ==
  | F1 [other]: CI check "Timeline protection": P1 (blocks under the CI policy; ...
  | ...
  | Not verified: Timeline protection logs and underlying cause; ...
== end ==

  head b00b61b062d5 (fix-typos-in-tests into main), from a fork
  model tokens: 113,181 in / 1,877 out
...
Nothing was posted to GitHub and nothing was installed.
```

[`try`](docs/commands.md#try) says exactly what it does and does not apply.

## Then start a loop

```bash
hermes dk start
```

`start` checks the host, asks for the repository and token, lists open pull requests to pick from, and prints the review. It then offers a loop that only reviews (a second GitHub account's token, for the reviewer), and after that a fixer (a third account's token and a second Hermes profile; it pushes nothing until you turn fixer pushes on). With a fixer in place it offers to finish the loop: an adjudicator, and labels on new issues, each its own question. Saying no at any step is a normal ending. `hermes dk` is short for `hermes diaktoros`; either works.

## What it is

Diaktoros is a Hermes plugin that keeps a repository moving while you're away. One agent reviews pull requests; another fixes what it finds. New issues are triaged and small ones fixed automatically, red CI goes to the fixer first, a watchdog reports stalls, disputes go to an adjudicator, and rounds are capped. **The loop never merges.**

**Read next:** [What it does](docs/README.md#what-it-does) · [Project site](https://diaktoros.patchhive.dev/) · [Documentation map](docs/README.md)

## Why it exists

Coding agents now open pull requests faster than people can review them, and an agent that reviews and merges its own work is a liability, not a teammate. Diaktoros puts agents to work on a repository under rules a maintainer can read and audit:

- **Bounded.** Every PR gets a fixed number of review verdicts (3 by default). At the cap the PR stops and goes to an adjudicator or to you. Daily token and turn budgets cap each seat's spend.
- **Separated.** The reviewer and the fixer are distinct GitHub accounts (or GitHub Apps) running distinct Hermes profiles, so the account that writes a fix never reviews it. No seat can merge.
- **Contained.** Every agent turn runs in a bubblewrap sandbox with no GitHub token, no model key and no direct network. The host brokers each write and rechecks the live PR before sending it.
- **Accountable.** Every turn and its outcome is recorded in a local run ledger. `hermes dk explain` says why a PR is stuck and what has to happen next; `hermes dk stats` says what the loop did and what it cost.

## It maintains itself

Diaktoros runs on its own repository. Between the v0.5.0 release (October 26, 2026) and November 9, 2026, **328** pull requests merged. The loop's fixer seat ([`drey-coe1`](https://github.com/coe0718/diaktoros/pulls?q=is%3Apr+is%3Amerged+author%3Adrey-coe1)) opened **229** of them, each fixing an issue. Its reviewer seat ([`vex-coe`](https://github.com/coe0718/diaktoros/pulls?q=is%3Apr+is%3Amerged+reviewed-by%3Avex-coe)) reviewed **327**. The loop's own accounts (the reviewer seat and the reader) filed **264** of the 439 new issues. The loop merged none of them: every merge came from the maintainer's account. The counts are GitHub search results, and the links re-run them. [One PR, start to finish](docs/concepts.md#an-example-from-this-repository) follows one of them.

## How it works

```mermaid
flowchart LR
    issue[Issue labelled for a fix] --> fixer
    hook[PR event] --> gate{Python gates:<br/>eligible? capacity?<br/>under the cap?}
    gate -->|queue a turn| reviewer[Reviewer seat]
    reviewer -->|changes requested| fixer[Fixer seat]
    fixer -->|push, then ask for review| gate
    reviewer -->|approved| human([You merge])
    gate -->|cap reached| adjudicator[Adjudicator seat]
    adjudicator -->|ruling| human
```

A webhook reaches your Hermes gateway, and a **gate** script reads live GitHub state and decides, in plain Python, whether the event earns a turn. It answers `[SILENT]`, so no ordinary credential-owning Hermes agent handles the event. A host **worker** claims the turn, rechecks the PR at its exact head and runs the seat in bubblewrap. Model calls and GitHub writes go through bounded host capabilities: the **broker** allows each seat only its own writes (the reviewer one review, the fixer one push and its answers, the adjudicator one ruling) and rechecks the PR before sending them. The **watchdog**, a scheduled job and not an agent, reports stalls, drains queued work and repairs the loop's own routes.

[Concepts](docs/concepts.md) defines each piece; [Architecture](docs/architecture.md) shows how the gates, ledgers and reconciliation fit together.

## Safety model

> With a valid private `diaktoros-runtime.json` and hooks activated by `arm`, an eligible reviewer turn posts a real GitHub review. Gates answer `[SILENT]` so a normal credential-owning gateway agent does not handle the event. Agents run in bubblewrap without GitHub/model credentials or direct network access; host processes provide bounded inference and broker writes. Unattended fixer pushes stay **off** until the host operator explicitly runs `hermes dk fixer-push --loop ID --enable --acknowledge-pr-race`. A Git ref lease cannot atomically enforce GitHub PR metadata: the PR can close or retarget between the final API check and push. Read the [security boundary and push policy](docs/security.md) before opting in. No seat can merge; uncertain writes are not automatically replayed.

Isolation is not immunity: installed plugins are trusted host code, and a kernel or bubblewrap escape would run as the host user. Offline tests do not establish provider-policy approval or live credentials. Issue triage, issue fixing and the Desktop forms have offline coverage, not a claimed live acceptance test here. See [Security](docs/security.md) and [Development](docs/development.md).

## Install a full loop

A full loop also needs Hermes **>=0.21.5**, your own HTTPS-reachable Hermes gateway, a repository whose hooks you can administer, separate reviewer and fixer Hermes profiles, and three distinct GitHub accounts or [GitHub Apps](docs/github-apps.md): reader, reviewer and fixer. Native macOS is an [explicit opt-in](docs/native-macos.md), off by default. [Getting started](docs/getting-started.md#prepare-the-host-and-identities) lists every prerequisite; [Accounts](docs/accounts.md) says which token each role needs.

```bash
hermes dk setup --repo "<owner>/<repository>"
```

`setup` detects runtime paths, installs the loop, schedules the watchdog and runs `doctor` and `selftest --no-model`. It asks before arming; **decline arming until ready**. To wire it flag by flag instead, use [explicit `init`](docs/getting-started.md#b-explicit-init-for-controlled-wiring).

Then verify and arm the paused hooks with `doctor`, the three `selftest` stages and `arm`, in the order [Verify and arm](docs/getting-started.md#verify-and-arm) gives. The selftests with `--pr` spend model quota, and `arm` sends each hook a GitHub ping, a write.

Coming from hermes-review-loop? `hermes review-loop` was removed in v0.6.0: use `hermes dk`, and follow [Upgrading from hermes-review-loop](docs/operations.md#upgrading-from-hermes-review-loop).

## License

MIT. See [LICENSE](LICENSE).
