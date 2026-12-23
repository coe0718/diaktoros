# Architecture

[Documentation map](README.md) · [Security](security.md) · [Development](development.md) · [Operations](operations.md)

## Contents

- [Execution flow](#execution-flow)
- [Seats and scheduling](#seats-and-scheduling)
- [Per-turn staging](#per-turn-staging)
- [Inference and publication](#inference-and-publication)
- [Durable state and recovery](#durable-state-and-recovery)
- [Routing and observation](#routing-and-observation)
- [Source map](#source-map)

## Execution flow

The plugin is a host-side control plane around isolated Hermes turns. Gate scripts do not dispatch credential-owning gateway agents: eligible events enqueue isolated work and return `[SILENT]`. A configured runtime and armed hooks are prerequisites for production execution; an event reaching a route is not evidence that a turn launched. See [configuration](configuration.md) and [troubleshooting](troubleshooting.md).

```text
GitHub webhook -> Hermes route -> gate script -> SQLite run ledger
                                               |
                                         supervisor worker
                                               |
                                  fresh reads, exact-head export
                                               |
                                    bubblewrap-contained Hermes
                                      /                 \
                            model.sock                 broker.sock
                                |                           |
                      host inference capability      host scoped broker
                                |                           |
                      model provider/native client   GitHub REST / leased Git

watchdog -> recovery, pacing, route checks, operator notices
observer -> event delivery, not another agent seat
```

A production turn proceeds as follows:

1. **Admission:** the gate filters the event, checks current facts and queues a deduplicated row with a seat and turn budget. The worker launch is separate from the webhook response.
2. **Claim:** the supervisor transaction checks seat capacity and PR occupancy. It records launch intent before entering the launch path and maintains a lease/heartbeat.
3. **Revalidation:** the production worker reloads runtime settings and reads the current PR or issue. Closed, moved, draft, unreadable and policy-held work are handled differently; unknown state is not an eligible state.
4. **Preparation:** the host creates the prompt/change record, records incomplete-view reasons, exports the exact commit and prepares permitted dependencies. This preparation precedes the sandbox's turn clock.
5. **Execution:** the worker exposes two per-turn Unix-socket capabilities and starts Hermes inside bubblewrap. The sandbox has no host network namespace or real seat credentials.
6. **Publication:** the sandbox proposes a bounded operation. The broker—not the model—selects the destination and identity, checks live authorization and records intent before external writes.
7. **Completion:** the worker records the outcome and releases ordinary completed claims. An uncertain run keeps its occupancy until reconciled; failure notices use a host outbox.

The sandbox process exiting successfully is not enough: `trusted_turn.run_turn` rejects a zero exit without a completed scoped submission. A recorded adjudicator ruling is complete even if a later optional comment/notice delivery fails. See [security](security.md#scoped-write-policy).

## Seats and scheduling

| Seat | Work | Boundary |
|---|---|---|
| `reviewer` | Review an eligible PR | One `APPROVE` or `REQUEST_CHANGES`; no `COMMENT` verdict |
| `fixer` | Answer a changes-requested review and fix its scoped head | Push is disabled by default; publication requires host opt-in and admission |
| `adjudicator` | Rule after an opted-in escalation | Read-only checkout; `ACCEPT`, `REJECT` or `RESPEC` |
| `triage` | Classify an opted-in, allowlisted issue | No repository checkout; configured labels and optional comment |
| `issue_fixer` | Fix an opted-in issue | Scoped base export; new-branch/PR workflow or explanation comment |
| `shadow` | Second reviewer model on sampled heads (opt-in) | No-write broker; verdict recorded in `shadow_reviews`, nothing posted |

The main seats have effective per-seat concurrency, falling back to the loop limit and then serialized operation. Adjudicator, triage and shadow seats default to one but have independently configurable concurrency (in the loop file, or `--triage-concurrency` / `--shadow-concurrency`); they do not inherit the loop limit. Issue fixing remains fixed at one concurrent `issue_fixer` turn. The ledger also prevents concurrent active runs on the same repository/PR. Capacity is not enforced by sharing a checkout: each turn has a private export. A configured `clone` is still required when effective reviewer, fixer, shadow or triage concurrency exceeds one and the isolated worker's runtime file is absent; with the file it is not, and isolated exports do not build in that clone.

Reviewer event filtering deliberately ignores `synchronize`. Initial eligible open/ready/reopen events and the fixer's authorized review request are handoffs; intermediate pushes are not review triggers. The round cap is based on effective GitHub verdicts rather than a local incrementing round counter. Without the opt-in adjudicator route, escalation records a breach/operator handoff instead of launching another seat; [add adjudication to an existing loop](configuration.md#adjudication) when wanted. See [concepts](concepts.md) and [issues](issues.md).

Profiles, GitHub logins, credentials and webhook routes are distinct pieces of seat configuration. Changing identity can require rebinding a route, not merely changing a config field. See [accounts](accounts.md) and [configuration](configuration.md).

## Per-turn staging

There are two different source trees:

- **Hermes executable source:** `trusted_turn._safe_code_snapshot` exports allowed regular blobs from the configured Git repository's committed `HEAD`, not its mutable worktree or index. It verifies blob hashes, filters paths/content, skips gitlink (submodule) entries rather than refusing the snapshot and records their paths (in the worker log `<ledger>.workers.log`, the regeneration log and selftest's `sandbox:snapshot` line), and mounts the snapshot as `/opt/code`. Uncommitted Hermes changes therefore do not enter a turn by this path.
- **Repository under review:** `trusted_fetch.stage` validates identity and live head, obtains commit/tree metadata and a bounded tarball (plus a bounded read of a blob by id for a file the tarball leaves out, or holds in a form that cannot be turned back into the committed blob, #2976), verifies every file against the Git tree, rechecks the head, then publishes the export without replacing an existing directory. It carries no `.git` checkout or remote.

The latter accepts regular files and executable regular files, not symlinks, submodules or `.gitmodules`; a truncated tree or unsafe path refuses the export. A tarball member that is not its tree's blob (`.gitattributes` can make GitHub's `git archive` differ from the tree) is not a refusal: a file written with CRLF is turned back into LF, and one that still differs or is left out is read by its blob id (at most 64 files of at most 4 MiB each, #2873); a member is written into the private staging directory as it arrives and checked there, so only bytes that hash to the tree's blob id reach the published export, and anything else, a blob answer that is not that id among them, refuses it (#2885, #2980). Bounds are 10,000 tree entries and 100 MiB of file bytes, with separate metadata/response bounds. Triage uses an empty read-only directory instead; issue fixing stages a commit still on the configured base branch.

Writable seats copy the read-only export into a sized `/work` tmpfs. Adjudicator and triage `/work` mounts stay read-only; a separate sized `/target` supports builds without editing their export. `/tmp` is also a sized tmpfs. The per-turn home is a writable host bind, so not every sandbox write surface is size-capped; [security limitations](security.md#limitations-and-operator-responsibilities) matter here.

Dependency prefetch implements Rust, npm and Python. For Rust, the host parses the root `Cargo.lock`, downloads supported crates.io sources using a synthetic manifest and scrubbed environment, and never runs the PR's build scripts on the credentialed host. A held cache generation is mounted read-only; Cargo runs offline in the sandbox. Missing dependencies, Git sources or alternate registries are reported as unavailable, not silently fetched from PR-selected URLs. This is not universal dependency support.

For npm, the host reads the root `package-lock.json` as data and fetches each package from the public registry by name and version, checked against its hash. It never runs npm and never unpacks a package. The tarballs are stored where npm looks for a package by its hash, and mounted read-only at `/opt/npm-deps` with the install's copy of the lockfile. The seat installs from there with no network and no install scripts; see [npm packages](security.md#npm-packages).

## Inference and publication

The inference proxy fixes the model and upstream from host configuration and owns API-key/OAuth authentication. Its local bridge is inside the sandbox network namespace; it is not an exposed gateway service. Wire contracts cover `chat_completions`, `codex_responses` and `anthropic_messages`. A host-only DirectSDK backend additionally adapts `claude-subscription-directsdk-experimental` behind the same inference socket. The sandbox does not choose or launch that native executable. See [security](security.md#inference-policy-and-directsdk).

Fixers do not push their checkout. They supply whole-file bytes, hashes and a scoped base SHA in a manifest. The host validates it and constructs one direct-child commit in a fresh bare repository, then updates the scoped branch using an exact-SHA lease. The host verifies the resulting ref and PR again. This protects the branch SHA, **not atomic PR metadata authorization**: closing, drafting or retargeting can race the last check and Git's receive-pack. [Security](security.md#push-policy-and-the-pr-race) states the policy and residual risk.

A reviewer submission is associated with a host-owned generation and an exact review-ID receipt, not just a matching head SHA in arbitrary review text. `review_receipt.generation_for` currently resolves the configured root base and records an empty, unverified parent chain. Stacked-state/reconciliation machinery exists elsewhere, but this receipt implementation is not a complete stacked-parent provenance resolver.

## Durable state and recovery

Host-wide state includes `diaktoros-runs.sqlite` and pacing state beneath `$HERMES_HOME/state/`. The run ledger contains run claims, review receipts, push intents, rulings, triage/issue-fix results, answers and notice delivery state. `ledger.connect` wraps transaction semantics and closes connections deterministically.

Each run's `runs.detail` keeps what is left of the turn's output once its sandbox is discarded (#1658): the last 8 KB of stdout (`DETAIL_STDOUT_BYTES`) and 2 KB of stderr (`DETAIL_STDERR_BYTES`), with token-shaped text (`ghp_…`, `github_pat_…`, `sk-…`, `Bearer …`, `token …`; `selftest.Redactor`) redacted before it is stored. Redaction runs on four times that window, before the final cut, so a token the cut splits is still matched whole (#2083); the window's own edge drops the run of token characters it starts with, the tail of a token whose prefix lay outside it (#2176), unless that run is the whole window. Only a window something cut has such an edge: `output_detail`'s own cut, or the capture's, which the capture reports apart from the text (`observed['detail_cut']`), so a stream that prints `[…]` itself is stored whole (#2697); a stream of exactly the window's size, or one that stripping or the non-printable replacement shrinks into it, is whole and keeps its first word. Secrets that do not match those shapes are not redacted there. Operator notices still show only the last 1200 bytes (`DETAIL_SHOWN_BYTES`) and `explain` its last 6 lines. Ledger growth: up to about 10 KB per run, so at the rate seen live (about 2,300 runs between 2026-10-03 and 2026-11) about 25 MB a year.

Per-loop JSON files provide visible claims, pending/in-flight work, breach markers, observations, route intent and other operational records; `broker-audit.jsonl` journals broker metadata. See [configuration](configuration.md) for locations and [operations](operations.md) for reconciliation. Do not treat deleting these files as clearing a harmless cache.

Recovery distinguishes an expired claim before launch from an ambiguous launched run. Pre-write failures may wait with backoff and retry; write evidence or an uncertain outcome prevents automatic replay. Runtime reload failures, turn-budget kills, policy cancellation and provider pacing have their own handling. Retry decisions come from host records, not a successful/failed child exit alone. Daily caps and provider rate limiting postpone admission/execution rather than authorizing unbounded retries.

Notices are not an exactly-once distributed delivery guarantee. The outbox claims `sending` before a transport call; explicit failure can return it to `pending`, while a crash can leave ambiguous sending state. Operators should retain run IDs and inspect unresolved state.

## Routing and observation

`routes.py` edits Hermes's subscription registry with locking, conflict checks and durable replacement, preserving unrelated entries. Route intent supports restoring missing or still-owned entries; a name now owned by another script is reported as a conflict, not overwritten. Watchdog recovery cannot substitute an arbitrary route for an owned seat gate.

Profile binding and actual registered route must agree. Gateway route-script resolution is part of the integration boundary and is tested against pinned Hermes source in CI. Observer routes use Hermes's `deliver_only` mode to deliver events without another model turn. The observer is neither an adjudicator nor a security audit service. See [observer](observer.md).

## Source map

Links point to implementation, not an assertion that a test ran on this machine.

| Concern | Implementation | Regression evidence |
|---|---|---|
| Admission and event filtering | [`gate/`](../diaktoros/gate/__init__.py), [`scripts/`](../scripts/) | [`test_fixer_gating.py`](../tests/test_fixer_gating.py), [`tests/harness/gates.py`](../tests/harness/gates.py) |
| Worker lifecycle, capacity and recovery | [`run_supervisor/`](../diaktoros/run_supervisor/__init__.py), [`state/ledger.py`](../diaktoros/state/ledger.py) | [`test_run_supervisor.py`](../tests/test_run_supervisor.py), [`test_retryable_turns.py`](../tests/test_retryable_turns.py), [`test_ledger_close.py`](../tests/test_ledger_close.py) |
| Launch, snapshots and mounts | [`trusted_turn.py`](../diaktoros/trusted_turn.py), [`contained.py`](../diaktoros/contained.py) | [`test_contained_agent.py`](../tests/test_contained_agent.py), [`test_snapshot_secrets.py`](../tests/test_snapshot_secrets.py), [`test_sandbox_limits.py`](../tests/test_sandbox_limits.py) |
| Exact-head export and dependencies | [`trusted_fetch.py`](../diaktoros/trusted_fetch.py), [`deps/`](../diaktoros/deps/__init__.py) | [`test_trusted_fetch.py`](../tests/test_trusted_fetch.py), [`test_deps.py`](../tests/test_deps.py) |
| Inference and native adapter | [`inference_proxy.py`](../diaktoros/inference_proxy.py), [`directsdk_backend.py`](../diaktoros/directsdk_backend.py), [`directsdk_guard.py`](../diaktoros/directsdk_guard.py) | [`test_inference_proxy.py`](../tests/test_inference_proxy.py), [`test_directsdk_backend.py`](../tests/test_directsdk_backend.py), [`test_directsdk_guard.py`](../tests/test_directsdk_guard.py) |
| Scoped writes and receipts | [`broker/`](../diaktoros/broker/__init__.py), [`broker/ipc.py`](../diaktoros/broker/ipc.py), [`safe_push.py`](../diaktoros/safe_push.py), [`review_receipt.py`](../diaktoros/review_receipt.py) | [`test_broker_ipc.py`](../tests/test_broker_ipc.py), [`test_safe_push.py`](../tests/test_safe_push.py), [`test_review_receipt.py`](../tests/test_review_receipt.py) |
| Operator CLI | [`cli/__init__.py`](../diaktoros/cli/__init__.py), [`cli/install.py`](../diaktoros/cli/install.py), [`cli/setup_command.py`](../diaktoros/cli/setup_command.py), [`cli/setup_parser.py`](../diaktoros/cli/setup_parser.py), [`cli/checks.py`](../diaktoros/cli/checks.py), [`cli/update.py`](../diaktoros/cli/update.py), [`cli/settings.py`](../diaktoros/cli/settings.py), [`cli/set_command.py`](../diaktoros/cli/set_command.py), [`cli/set_parser.py`](../diaktoros/cli/set_parser.py), [`cli/set_adjudication.py`](../diaktoros/cli/set_adjudication.py), [`cli/seat_flags.py`](../diaktoros/cli/seat_flags.py), [`cli/apply_command.py`](../diaktoros/cli/apply_command.py), [`cli/merge_check_off.py`](../diaktoros/cli/merge_check_off.py), [`cli/triage_command.py`](../diaktoros/cli/triage_command.py), [`cli/identity_command.py`](../diaktoros/cli/identity_command.py), [`cli/route_sync.py`](../diaktoros/cli/route_sync.py), [`cli/lifecycle.py`](../diaktoros/cli/lifecycle.py), [`cli/operations.py`](../diaktoros/cli/operations.py), [`cli/reports.py`](../diaktoros/cli/reports.py), [`cli/common.py`](../diaktoros/cli/common.py) | [`test_cli_modules.py`](../tests/test_cli_modules.py), [`test_commands_doc.py`](../tests/test_commands_doc.py) |
| Registry and installed integration | [`routes.py`](../diaktoros/routes.py), [`route_intent.py`](../diaktoros/route_intent.py), [`CI`](../.github/workflows/ci.yml) | [`test_routes_atomic.py`](../tests/test_routes_atomic.py), [`test_gate_shims.py`](../tests/test_gate_shims.py), [`test_route_worker_vertical.py`](../tests/test_route_worker_vertical.py) |
