# Accounts and tokens

[Documentation map](README.md) · Previous: [Concepts](concepts.md) · Next: [Getting started](getting-started.md)

Prepare GitHub identities before installing a loop. A **PAT** (personal access token) acts as its issuing GitHub account. A **token file** contains one PAT; the loop stores only its path. A Hermes profile chooses inference, not GitHub identity.

## Contents

- [Choose the accounts](#choose-the-accounts)
- [Create accounts and grant repository access](#create-accounts-and-grant-repository-access)
- [Choose PAT type and permissions](#choose-pat-type-and-permissions)
- [Store token files privately](#store-token-files-privately)
- [Map accounts to the loop](#map-accounts-to-the-loop)
- [Verify files, accounts and access](#verify-files-accounts-and-access)
- [Rotate or revoke](#rotate-or-revoke)
- [Least privilege and remaining risk](#least-privilege-and-remaining-risk)

## Choose the accounts

The reader, reviewer and fixer must be three distinct GitHub accounts with three distinct files. If an adjudicator posts rulings as comments, that login/file must be a fourth. This is the source's **four-identity rule**; the fourth role is optional. Separate tokens for the same account are not separate principals. Symlink/hardlink aliases of the same file do not create distinct files.

| Role | Account placeholder | Purpose | Configuration |
| --- | --- | --- | --- |
| Reader | `"<reader-login>"` | Trusted PR/review/ref/hook reads; normally the repository owner on a user-owned repo | `--read-token` plus its file mapping |
| Reviewer | `"<reviewer-login>"` | Post bounded review verdicts | Reviewer allowlist/seat plus its file mapping |
| Fixer | `"<fixer-login>"` | Publish authorized fixes and request review; issue fixer reuses it | Fixer allowlist/seat plus its file mapping |
| Adjudicator comment account (optional) | `"<adjudicator-login>"` | Post an isolated ruling as a PR comment; with `adjudicator_approves` on, also approve the head on an ACCEPT and dismiss the review it overruled | Adjudicator route, distinct profile, login and file mapping |
| Hook admin | `"<admin-login>"` or reader | Create/arm/pause/delete repository hooks | `--admin-token`; file must already be mapped |
| Triage (optional) | Reviewer by default | Apply bounded issue labels, optionally comment | Issue configuration; never the reader |

### One GitHub account per agent

Give every agent that writes to the repository its own GitHub account and its own git author email (the account's `ID+login@users.noreply.github.com` address, or a verified email on that account only). GitHub shows a commit under the account its **author email** belongs to, not the account that pushed it. An agent that commits with another agent's email (a leftover `git config user.email`, a shared machine) makes the pull request history say that account wrote code it did not, and nothing fails when it happens.

Agents that have to post as your own account (an assistant, a docs agent, a bug-hunting agent) are named in `operator_agents`: `set --operator-agent LOGIN` (repeatable; `--no-operator-agents` clears it), `init`, `setup` or the settings form. A login there:

- speaks with maintainer authority, as if it were in `maintainers`: its comments reach the seats, it can hold a PR, and its `continue` reply and fix label are honoured. This is no extra trust: whatever your account can do, the agent can;
- is **labelled** as an operator agent, not as you, in the comments the seats read, in `explain`, in `doctor`, and in the weekly report (an agent's hold on an issue-fix PR proposed in the report's window is counted as `agent hold`, apart from a person's `hold`, only if a watchdog sweep observed it begin and the ledger write succeeded, both after the proposal (the report compares when the row was written with the proposal, not when the hold began, so a hold that began before the proposal but was first observed after it still counts): a hold released before a sweep sees it, or one whose ledger write failed, leaves no row; holds on other PRs are not in the report; see [holding one PR](operations.md#holding-one-pr));
- cannot also be a fixer, a reviewer or another seat's account.

The loop cannot tell two agents that share one account apart: the list names logins, not agents. If you need to tell them apart, give them accounts.

**Authorship check.** `doctor` (check `authorship`) and `explain` list a commit on a loop PR that GitHub attributes to a seat's account, but that no seat turn pushed (the broker's `broker-audit.jsonl` has no push that made it). It is a warning: it never blocks a turn, a push or a merge. It cannot fire when the commit's author email maps to no GitHub account, for a commit pushed before the audit journal began, or with `doctor --offline`; `doctor` reads the commits of at most 30 open PRs and starts no further PR once it has spent 40 GitHub reads on their commit pages (one per 100 commits a PR has, plus one when its last page is full; an unreadable PR counts as 6), so a repository with many large open PRs has fewer of them read, and the check names how many were (#1338), also when it reports a misattributed commit or an unreadable PR. A PR with more than 500 commits reads as "not checked"; both are said, never taken as clean.

The owner-reader often also serves as hook admin. That PAT then has hook-write permission even though gate decisions use it for reads. “Reader” describes its role, **not an assertion that the token is always read-only**. For strict read-only reader credentials, use a separately mapped admin where supported, or create/toggle hooks manually.

A distinct adjudicator profile can rule without a fourth GitHub token: its ruling is recorded and reported to the operator, not posted as a comment. An observer feed uses a chat destination, not a GitHub identity or review seat.

## Create accounts and grant repository access

1. Choose logins for the roles above. Use dedicated automation accounts with narrow repository access where possible. Check GitHub's current account/automation terms before creating additional accounts.
2. Create each needed account in a separate browser session. Use its own email, strong password and required 2FA; store recovery codes securely. Do not share passwords, PATs or verification codes in chat.
3. As repository administrator, open the repository's **Settings → Collaborators / access management** and invite the seat accounts.
4. Sign in as each invited account and **accept the invitation**. An unaccepted invitation does not grant access.
5. For an organization, assign roles that support the required operations and obtain any token approval/SSO authorization required by its policy.

| Repository ownership | Practical access model |
| --- | --- |
| Personal/user-owned | Seats are collaborators. A read-only collaborator role is not available; owner commonly fills reader/admin roles. Do not assume a collaborator can administer hooks |
| Organization-owned | Dedicated reader can use Read; reviewer/fixer need sufficient access for reviews/contents. Hook administration requires an authorized role, independently of the seat's token scope |

Repository role, token type/scope and organization policy all matter. A permission selected on a PAT cannot grant access that its account lacks.

## Choose PAT type and permissions

The plugin uses token files and Python REST calls; **`gh auth login` is not required** and is not the credential source for gates or broker writes.

| Role | User-owned repository | Fine-grained permissions when supported for an organization/resource owner |
| --- | --- | --- |
| Owner-reader | Fine-grained selected-repo token is appropriate | `contents: read`, `pull_requests: read`, `repository_hooks: read`, `checks: read`, `statuses: read` |
| Separate collaborator reader | Classic `repo`; cannot administer the owner's hooks, so hook state is **unknown**, not paused | Read-only fine-grained credentials can be used where the account/resource-owner model supports them |
| Reviewer | Collaborator seats commonly require classic `repo` | `pull_requests: write`; add `statuses: write` with `merge_check` `on` (a PAT reviewer's commit status) |
| Fixer | Classic `repo` for collaborator seat | `contents: write`, `pull_requests: write` |
| Adjudicator comment login | Classic `repo` for collaborator | `pull_requests: write` |
| Hook admin | Classic `repo` or `admin:repo_hook`, or fine-grained owner token | `repository_hooks: write` (Webhooks: Read and write) |
| Ruleset admin (`protect`, setup step 5) | Classic `repo` on an account with admin access to the repository | `administration: write` (Administration: Read and write) |
| Reader with issue automation | Add issue-reading access | Add `issues: read` |
| Reader with `shadow.file_issues` or `adjudicator_file_issues` on | The reader files shadow- and adjudicator-found issues | Add `issues: write` |
| Triage account | Classic `repo` covers issue writes | Add `issues: write` |
| Issue fixer | Classic `repo` covers issue/branch/PR operations | `contents: write`, `pull_requests: write`, `issues: write` |

Fine-grained PATs have contribution restrictions for repository/outside collaborators; moving a repo into an organization does not automatically make every outside collaborator eligible. Verify account membership and current GitHub token policy. Dedicated accounts with classic `repo` should have access only to repositories the loop needs: classic scope extends to every repo that account can access.

GitHub UI labels are **Contents**, **Pull requests**, **Webhooks**, **Issues**, **Checks** and **Commit statuses**. The reader reads a head's checks and statuses so the reviewer sees CI, and the broker refuses an APPROVE while a check has failed or CI cannot be read: a fine-grained reader without Checks and Commit statuses read access blocks every approval; Metadata read is normally implicit for fine-grained PATs. A reader also used as hook admin needs Webhooks **Read and write**, not just Read-only. Classic `admin:repo_hook` allows hook deletion for rollback/removal; the narrower `write:repo_hook` is not sufficient for that lifecycle. No `workflow`, `admin:org` or `delete_repo` scope is required by the loop; protected-path changes remain a human task.

[Operations](operations.md) contains the detailed role/scopes rationale. Organization approval, SSO and branch protections can still reject an operation after token creation; validate them with the actual repository.

### Create each token as its own account

1. Sign in as the role's account; verify the login before creating a token.
2. Open **Settings → Developer settings → Personal access tokens**.
3. For **fine-grained**: generate a token, choose the correct resource owner, select only the target repository and set the permissions above. Obtain organization approval if needed.
4. For **classic**: generate a classic token with the required scope (normally `repo` for collaborator seats). Authorize SSO if your organization requires it.
5. Choose an expiration you can operationally manage; schedule rotation before expiry.
6. Copy the once-shown PAT directly into its private token file using your local editor/secure credential workflow. Do not put the value in shell history, a command argument, a screenshot or a checked-in file.

## Store token files privately

These examples assume the operator Hermes home is `~/.hermes`; change paths consistently for another home. Replace the quoted account placeholders in filenames.

```bash
(umask 077; mkdir -p "$HOME/.hermes/keys")
(umask 077; "$EDITOR" "$HOME/.hermes/keys/<reader-login>-pat")
(umask 077; "$EDITOR" "$HOME/.hermes/keys/<reviewer-login>-pat")
(umask 077; "$EDITOR" "$HOME/.hermes/keys/<fixer-login>-pat")
chmod 600 "$HOME/.hermes/keys/<reader-login>-pat" \
  "$HOME/.hermes/keys/<reviewer-login>-pat" \
  "$HOME/.hermes/keys/<fixer-login>-pat"
```

| Shell element | Explanation |
| --- | --- |
| `umask 077` | Newly created files/directories deny group/other access; does not repair permissions of existing files |
| `mkdir -p` | Create the token directory if missing; use `chmod 700` on an existing directory if necessary |
| `"$HOME/…"` | Expands to an absolute path while preserving spaces and literal placeholder angle brackets |
| `"$EDITOR"` | Your chosen local editor executable; set it first. If it contains arguments, invoke the editor explicitly rather than treating the whole value as one executable |
| `chmod 600` | Set only the named account files to owner read/write, not unrelated credential files |

**The way to a token file has to be yours too.** A loop reads the file by its path every time it acts, so a private file is not enough: whoever can write a directory on the way to it can swap that directory for one of their own. Every directory from `/` down to the file must be owned by you or root and not writable by group or other (a sticky directory such as `/tmp` is fine), and a link on the way must be yours or root's. Group write is refused whoever is in the group, as ssh does for a home directory. On an account whose umask is 002, `~/.hermes` is typically group-writable: `chmod go-w ~/.hermes` settles it. `init`, `set`, `identity`, `apply` and `setup` refuse a token file or App key that fails this, naming the directory and the command; `doctor` reports it on an installed loop, which keeps running meanwhile (the check is made when a credential is configured, not on each read). Only owners and mode bits are read: access granted by an ACL is not seen.

Paste one PAT per file, with no login, JSON or shell assignment; a trailing newline is fine. For an optional adjudicator/admin, create its own file by the same procedure. Token-path settings validate absolute paths (after `~` expansion), existing regular files, ownership, restrictive permissions and non-empty contents; a symlink's target must meet the checks. Supply mode 600 for predictable behavior.

Do **not** copy GitHub tokens into seat `.env` files or put PAT values into plugin settings, loop JSON or runtime JSON. `GH_TOKEN` in a profile is not a substitute for the broker's mapped file. The installed host plugin/broker reads secrets when needed; “not mounted into the sandbox” does not mean the trusted host never opens a token file.

## Map accounts to the loop

For a first installation, follow the full [getting-started examples](getting-started.md), not a partial `init` command missing repository/profile/host arguments.

| CLI surface | Login | Token path |
| --- | --- | --- |
| `setup` reader | `--read-token "<reader-login>"` | `--read-token-file "<absolute-reader-token-path>"` |
| `setup` reviewer | `--reviewer "<reviewer-login>"` | `--reviewer-token "<absolute-reviewer-token-path>"` |
| `setup` fixer | `--fixer "<fixer-login>"` | `--fixer-token "<absolute-fixer-token-path>"` |
| `setup` separate admin | `--admin-token "<admin-login>"` | `--admin-token-file "<absolute-admin-token-path>"`; unused if login already maps to reader/seat |
| `init` | `--read-token`, `--reviewer`, `--fixer` | Repeated `--token "<login>=<absolute-token-path>"` |
| `init` optional adjudicator | `--adjudicator-login "<adjudicator-login>"` plus adjudicator route/profile | Its own `--token` mapping |

`--token` is a mapping **argument**, never the secret itself. The desktop form supplies reviewer/fixer/adjudicator login and token-path defaults; it has no reader field. Explicit flags normally win over defaults, but invalid stored token-path settings are still refused. An adjudicator comment login only works when an adjudicator route is configured.

### Change the reader or add an admin later

```bash
hermes dk set --loop ID \
  --read-token "<reader-login>" \
  --token "<reader-login>=$HOME/.hermes/keys/<reader-login>-pat"
hermes dk set --loop ID \
  --token "<admin-login>=$HOME/.hermes/keys/<admin-login>-pat"
```

| Option | Meaning |
| --- | --- |
| `--loop ID` | Select installed loop |
| `--read-token` | Assign a distinct reader; also repairs a loop lacking explicit `read_token` |
| `--token LOGIN=PATH` | Map that reader in the same command, or an extra hook admin; cannot move a reviewer/fixer seat's file through `set` |

Seat logins/file paths move through plugin settings and `apply`; preview first with `apply --loop ID --dry-run`. A changed seat path is an identity change and is refused while that seat is busy unless explicitly overridden. The running turn keeps its starting identity. [Settings](settings.md) and [configuration](configuration.md) explain this staging.

If the reader is changed, default hook-editing commands now act as the new reader. Give it hook write or explicitly pass a mapped `--admin-token "<admin-login>"` to each hook operation. Naming an admin does not bypass repository access checks.

### A GitHub App identity instead of an account

A seat or the reader can be a GitHub App's bot instead of a person's account (#1163): register
an App, install it on the repository only, keep its private key in a 0600 file, and map it by its
bot login, App id and key path.

`hermes dk create-apps --owner <you> --loop <id>` registers them for you, one click each in your
browser, with the permissions below (the reader with Webhooks and Administration **Read and
write**, so it is also the hook admin), and writes each key at mode 600 ([`create-apps`](commands.md#create-apps)).
It prints the install links and the commands that map the Apps. To map one by hand:

```bash
hermes dk init --repo owner/repo --reviewer "acme-reviewer[bot]" --fixer fix-bot \
  --reviewer-profile critic --fixer-profile coder \
  --read-token reader-bot --host https://gateway.example \
  --token reader-bot=/abs/reader.pat --token fix-bot=/abs/fixer.pat \
  --app "acme-reviewer[bot]=5416187:/abs/acme-reviewer.pem"
```

`setup --app` does the same and does not ask that login's token file. `doctor` checks an App
identity's key file (present, private, never opened) and the host's JWT signer; `selftest` resolves
it to its bot user. `set --read-token LOGIN --app
LOGIN=ID:KEY` (or with `--adjudicator-login`) moves the reader or the adjudicator to an App, as
`--token` does for a PAT. An identity has a PAT or an App, never both: mapping one replaces the
other. The key never leaves the host and is never read by the CLI. GitHub cannot request an App bot
as a reviewer, so when the reviewer is an App the host delivers the fixer's request to the
reviewer gate itself; to ask for a review by hand, use `hermes dk review --loop ID --pr N`
(a review request on GitHub does nothing for it). What App bots can and cannot do on GitHub, and
how the `diaktoros/review` merge check stands in for the review GitHub does not count, is in
[GitHub App support](github-app-support.md). The reviewer App needs **Checks: write** to post that
check (`merge_check`, on by default for an App reviewer).

Each App's **repository permissions** (Metadata: Read is always added), as proven end to end on a
live loop (#1163). Install each App on the loop's repository only. Only one App's webhook is
active: none when repo hooks deliver the loop's events, the reader's when its webhook does
(`ingress: app-webhook`). `create-apps` makes the reader's webhook active, with its events, for a
new loop (no `--loop`) or a `--loop` on `ingress: app-webhook`; for a `--loop` on repo hooks it
makes it inactive (that loop has no App route), so set it Active in the App's settings before
moving that loop to `--ingress app-webhook`. Every
other App's webhook stays inactive with no events:

| App | Permissions | Why |
| --- | --- | --- |
| Reader | Contents, Pull requests, Checks, Commit statuses, Issues: **Read** (Issues: **Read and write** when `shadow.file_issues` or `adjudicator_file_issues` is on, since it files those issues; `create-apps` always grants Read and write, and the broker still decides every write); **Webhooks** and **Administration**: **Read**, or **Read and write** as the hook admin (`create-apps` grants that) | The gates' reads and the CI the reviewer sees; Webhooks and Administration let `doctor`, `selftest` and `explain` see the hooks and the base's classic protection (without them those lines stay ⚠️). As the hook admin (`--admin-token`, so a loop needs no PAT for hooks) it needs both **Read and write**: then it creates, arms and pauses the hooks and runs `protect` (#1196) |
| Reviewer | Contents: Read; Pull requests, Issues: **Read and write**; **Checks: Read and write** | Reviews; issues it files and triage labels; the `diaktoros/review` check |
| Fixer | Contents, Pull requests, Issues: **Read and write** | Pushes and PRs; comments on the issues it fixes. Never Workflows: a merge that carries workflow changes comes back to you |
| Adjudicator (optional) | Pull requests: **Read and write** | The ruling's PR comment; with `adjudicator_approves` on, also the approval on an ACCEPT and the dismissal of the review it overruled |

After adding a permission, accept it on the App's installation (GitHub asks the owner first);
until then the App's tokens do not carry it.

### Moving an existing loop to GitHub Apps

An installed loop moves one identity at a time with [`hermes dk identity`](commands.md#identity),
keeping every open PR's history:

1. Register the Apps (permissions above) and install each on the loop's repository only. Keep
   each private key in a 0600 file.
2. For each identity, a dry run, then the move, then `doctor`:
   `hermes dk identity --loop ID --seat read --app "<slug>[bot]=APP_ID:/abs/key.pem" --dry-run`
   (then without `--dry-run`); the same for `--seat fixer`, `--seat reviewer` and, with an
   adjudicator, `--seat adjudicator`.
   If the plugin settings form names that seat's login (`reviewer_login`, `fixer_login`,
   `adjudicator_login`), set it to the App's login or blank it: `identity` says so, and until
   then `apply` refuses rather than move the seat back off its App.
3. After the reviewer moves, require the merge check (`hermes dk protect --loop ID --admin-token
   LOGIN`) and turn required approvals off on the base, since GitHub never counts an App's
   approval.
4. An App can be the hook admin too (Webhooks and Administration: Read and write), so no PAT
   is left: `hermes dk arm --loop ID --admin-token <reader-slug>[bot]` re-arms the hooks as it.
5. Once no open PR still needs the old logins' verdicts or authorship, remove them from
   `reviewers`/`fixers` and their PAT files from `tokens`.

Each step is reversible the same way: `hermes dk identity … --pat LOGIN=/abs/path`.

## Verify files, accounts and access

```bash
hermes dk doctor --loop ID
hermes dk selftest --loop ID --no-model
```

| Check | Evidence | Does not establish |
| --- | --- | --- |
| `doctor` credential/token checks | Mapped file exists, private/non-empty; reader/seat/configuration wiring | Actual identity of every PAT or successful future broker write |
| `selftest --no-model` GitHub identities | Each mapped role resolves to the expected distinct principal (a PAT through `GET /user`; an App through `GET /app` and `GET /users/<slug>[bot]`, since an installation token cannot call `/user`); reader can read repository | A model completion; future token validity; every organization/branch policy |
| Hook lines | Matching live hooks and armed/paused state where listing is permitted | Unknown is not paused; seat access does not imply hook administration |
| Production broker | Revalidates principals and live situation before bounded writes | Atomic coupling of PR metadata and Git ref publication |

`--loop ID` selects the installed loop. `--no-model` skips inference requests but still performs GitHub reads and sandbox/runtime checks. It is not offline. Fix every mismatch/refusal before arming.

### Common refusals and their fixes

| Symptom | Action |
| --- | --- |
| Reader is also a seat | Choose a third account/file and change reader with the command above |
| Files shared, including aliases | Give each required identity its own file; verify actual principals too |
| Token belongs to a different login | Replace contents with the expected account's PAT, or stage the intended identity change |
| File missing/empty/public/relative | Fix path/content/ownership; use absolute path and mode 600 |
| `/user` authentication fails (PAT) | Check expiry/revocation, then replace PAT for that account. An App identity never calls `/user`: check its `GET /app` and `GET /users/<slug>[bot]` answers, its `app_id` and its key file instead |
| Repository inaccessible | Accept invitation, choose correct resource owner/repo, check approval/SSO and permissions |
| Hooks unknown or edit refused | Verify hook-admin account/permission and reader hook-read access; pass explicitly mapped admin |
| Write still refused | Inspect exact-head eligibility, policy and scope; do not weaken identity checks to make a test green |

See [troubleshooting](troubleshooting.md) for exact diagnostic messages and recovery.

## Rotate or revoke

For ordinary rotation, keep the same path and replace its contents with a new PAT from **the same account**. Loop config/settings/routes name the path, so no `apply` is needed when identity/path stays unchanged.

1. Create the replacement with the required repository access, scopes and policy approvals.
2. Replace the existing file privately and enforce mode 600.
3. Run `selftest --loop ID --no-model` to check the mapped principal/access.
4. Revoke the old PAT after the replacement is verified. For a suspected leak, revoke first even if that causes downtime.

A GitHub App's key rotates the same way. On the App's settings page, generate a new private key,
then write it over the same file privately (mode 600). Run `selftest --loop ID --no-model`, and
once it passes, delete the old key on that page. A suspected leak: delete the old key first.

Token files are read at use time; running work can encounter either credentials or an authentication gap depending on when it calls the host broker. Rotation is not an atomic transaction with all in-flight requests. Do not claim verification proves an already-running write was undone. A failed pre-write run may be retried; an ambiguous write must be reconciled rather than replayed.

## Least privilege and remaining risk

Read-only fine-grained reader credentials limit compromise to readable repo data; adding hook write also permits webhook mutation. Classic `repo` exposes every repository accessible to the issuing account. A user-owned collaborator reviewer/adjudicator may have push authority even though the broker exposes no push to that seat.

The defense is both narrow account access and the [host/sandbox/broker boundary](security.md): PATs never enter the seat sandbox, and bounded host operations decide how they can be used. Installed plugins remain trusted host code. Fine-grained permissions are useful where supported, not a replacement for isolation, distinct identities or the explicit fixer-push decision.

Continue with [Getting started](getting-started.md), or return to the [documentation map](README.md).
