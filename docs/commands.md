# Command reference

[Documentation map](README.md) · [Configuration](configuration.md) · [Settings](settings.md) · [Troubleshooting](troubleshooting.md)

Every `hermes dk` command, what it is for, what it changes, and every flag it takes.
New to the loop? Read [How it works](concepts.md) first; the words used here (seat, route, hook,
reader, arm) are defined there.

The flag tables are generated from `diaktoros/cli/__init__.py:register_cli` with an empty
settings form; tests check them against that parser. They describe this checkout, not every
installed release. `hermes dk "<command>" --help` shows your installed parser.
The prose also follows the handlers, configuration validation and delegated scripts.

## Contents

- [Conventions and shared option rules](#conventions-and-shared-option-rules)
- [Trying it before installing anything](#trying-it-before-installing-anything)
- [Seeing what you have](#seeing-what-you-have)
- [Installing and changing a loop](#installing-and-changing-a-loop)
- [Checking an install](#checking-an-install)
- [Turning it on and off](#turning-it-on-and-off)
- [When something is stuck](#when-something-is-stuck)
- [Housekeeping](#housekeeping)

Start with [Getting started](getting-started.md) and [Concepts](concepts.md). For credentials,
see [Accounts](accounts.md); for the operational workflow, [Operations](operations.md).
The companion references are [Configuration](configuration.md) and [Desktop settings](settings.md).
Read [Security](security.md) before authorizing writes. [Troubleshooting](troubleshooting.md),
[Observer](observer.md), [Issues](issues.md), [Architecture](architecture.md) and
[Development](development.md) cover recovery, optional features and implementation.

## Conventions and shared option rules

Replace every quoted angle-bracket placeholder before running an example. Quotes prevent
shell redirection; they do not make placeholder values valid configuration. A login is a GitHub
username; a profile selects a local Hermes identity/model. A loop id defaults to the repository
name and appears in `list`. PR numbers in examples are illustrative.

- Every command accepts argparse's `-h` / `--help`: print usage and stop, exit 0.
- A blank generated default cell means `None`, empty string/list, zero or a false switch,
  **not necessarily an optional value at runtime**. Boolean switches are off unless present.
  Repeatable options append occurrences; normal single-value options use the last occurrence.
- `init` starts from plugin defaults. `set` leaves omitted options unchanged. `apply` overlays
  only nonblank, explicitly stored form fields; it does not reset a loop to all schema defaults.
- `--loop` requires one exact id unless its table explicitly says all loops or the only loop.
  `--read-token` and `--admin-token` take **logins**, never token values; `--token` takes a
  `LOGIN=FILE` mapping. Token content is read on the host when validating/using credentials,
  never printed by these references. See [Accounts](accounts.md).
- “Read-only” here means no intended loop/config/route/GitHub mutation. Network reads, local
  subprocesses, lock creation or catalog caches are not a promise of zero filesystem activity.
  `explain` uses non-pruning state readers; `trace` writes temporary diagnostic copies.
- Exit 0 normally means completion, 1 a failed/incomplete check, and 2 refused input/config.
  argparse errors exit 2. `drain` and `cleanup` propagate their scripts' exit codes; no generic
  success code proves every remote effect or that a run has finished. Exceptions and later
  teardown failures may still leave partial work: inspect output and read back `status`.

### Accepted values and effective defaults

These rules supplement the generated tables and apply wherever the option is offered.
No setting named here is an extra CLI flag. Each setting's meaning, range and default is in
[Configuration](configuration.md).

| Option family | Accepted value and effective default | Behavior / boundary |
| --- | --- | --- |
| `--repo`, `--id` | Repository in owner/repository form; id defaults to repository component | `init` rejects leading-dot/path ids. |
| Profile options | Existing profile name; reviewer/fixer blank until supplied or saved in settings | Adjudicator profile comes from flag, setting, then launch profile. |
| Login / allowlist options | GitHub login; working-seat allowlists must not be empty | Reviewer/fixer/reader and optional adjudicator comment identity must differ. Live principal checks in selftest/broker establish actual credential principals, not spelling alone (a PAT through `GET /user`; an App through `GET /app` and `GET /users/<slug>[bot]`, since an installation token cannot call `/user`). |
| Token-file options | File path, not a PAT; absolute paths or `~` paths recommended | Form paths, `set --token` and adjudicator mappings require an owned regular file with no group/other permission bits; symlinks are followed for metadata. `init --token` is checked the same way; doctor/selftest are still required. |
| Concurrency options | Integer >= 1; fresh default 1 | No CLI flag clears a seat override. |
| `--turn-budget`, per-seat budget options | Integer seconds 60–14400; fresh loop default 900 | `retry` uses current seat budget. |
| Grace / TTL options | Integer minutes | The CLI parser takes integers only. |
| `--host` | HTTP(S) gateway origin | `set` refuses clearing it. |
| `--skill`, display-name options | String; fresh empty | Skill is a prompt instruction, not installed by this flag. Plugin skill identifier: `diaktoros:review-loop` (a loop that still names `hermes-review-loop:review-loop` is read as the new name). |
| Delivery targets | Gateway/Hermes delivery string | Parser does not enumerate or verify configured destinations. Observer sends notices to another chat; verify privacy first. |
| `--schedule` | Hermes cron schedule string | Delegated to Hermes cron parsing, not independently validated by plugin argparse. |

Every flag used in each example below is explained either in that command's table or in these
shared rules.

| I want to… | command |
| --- | --- |
| start from nothing: check this host, see one review, then decide | [`start`](#start) |
| see what the reviewer would say about a PR, before installing anything | [`try`](#try) |
| see my loops | [`list`](#list), [`status`](#status) |
| see what a loop did this week, and how long turns took | [`stats`](#stats) |
| see which GitHub calls spend the rate limit | [`calls`](#calls) |
| get the digest across all loops (reviews, rounds, trends, stuck PR) | [`report`](#report) |
| draft release notes from what merged since a tag | [`release`](#release) |
| install a loop | [`setup`](#setup) (guided), or [`init`](#init) (flag by flag) |
| make the loop's GitHub Apps, one click each | [`create-apps`](#create-apps) |
| check an install before going live | [`doctor`](#doctor), [`selftest`](#selftest) |
| see which setup stages passed, and the next command to run | [`onboard`](#onboard) |
| see what updating the plugin picks up, and update it | [`update`](#update) |
| move to a renamed plugin or repository | [`migrate`](#migrate) |
| back up an install, or restore one | [`backup`](#backup), [`restore`](#restore) |
| turn the loop on or off | [`arm`](#arm) |
| make the merge button wait for the loop's verdict | [`protect`](#protect) |
| point a GitHub App's webhook at a loop that takes its events from it | [`app-webhook`](#app-webhook) |
| change a setting | [`set`](#set), [`apply`](#apply), [`settings`](#settings) |
| move an account (a seat, the reader, the adjudicator) to a GitHub App, or back | [`identity`](#identity) |
| save, replace or remove a GitHub token Hermes keeps for your loops | [`token`](#token) |
| see every setting a loop has, its value and where it came from | [`show`](#show) |
| let the fixer push on its own | [`fixer-push`](#fixer-push) |
| label new issues automatically | [`triage`](#triage) |
| find out why a PR is not moving | [`explain`](#explain) |
| replay one PR's whole review cycle as a timeline | [`history`](#history) |
| list the PRs that are safe to merge, in order | [`ready`](#ready) |
| ask for a fresh review of a PR | [`review`](#review) |
| send a PR to the adjudicator now | [`escalate`](#escalate) |
| make one issue's fix wait for another issue | [`depends`](#depends) |
| restart an issue's fix from a closed PR whose ruled round failed | [`fix`](#fix) |
| link a later bug to the approved PR that shipped it | [`regression`](#regression) |
| find out why a webhook started nothing | [`trace`](#trace) |
| run a failed turn again | [`retry`](#retry) |
| run a failed webhook event again | [`redrive`](#redrive) |
| get a stuck PR moving again (queue or re-arm its fix, or ask for its review) | [`unstick`](#unstick) |
| stop a queued, blocked, waiting or running turn | [`cancel`](#cancel) |
| finish a half-written issue fix | [`continue`](#continue) |
| start a queued turn now | [`drain`](#drain) |
| settle an observer notice whose delivery is uncertain | [`observer`](#observer) |
| check the reviewer still catches known problems | [`corpus`](#corpus) |
| see which models a seat can use | [`models`](#models) |
| free disk space | [`cleanup`](#cleanup) |
| remove a loop | [`uninstall`](#uninstall) |

---

## Trying it before installing anything

### start

<!-- usage:start -->
First run: check this host, see one review of a pull request with nothing posted, then choose whether to install a loop that reviews.

```
usage: hermes dk start [options]
```
<!-- /usage -->

It goes one step at a time, asks only what the step in front of it needs, and offers the next step only when that one worked:

0. **Check this host.** Asks nothing. Says what is missing to run a sandboxed turn (bubblewrap,
   a Hermes checkout and venv), each with its fix, and stops there if anything is.
1. **See one review.** Asks for a repository and a GitHub token that can read it, shows the
   repository's open pull requests and asks which one, then runs [`try`](#try): one reviewer
   turn, the review printed, nothing posted and nothing installed.
2. **Review real pull requests.** Offered after a review was printed: a loop that only
   reviews, found by the watchdog's sweep, with no webhook, no public address and no fixer
   ([a loop that only reviews](operations.md#a-loop-that-only-reviews)). It asks for one new
   thing, the token of a second GitHub account that posts the reviews; the first step's
   token becomes the reader. GitHub is asked whether that second account can push to the
   repository; one that cannot is refused there, not found out by the loop's first review.
   Then it says what it will install and asks once more. Yes runs
   [`setup --no-fixer --ingress sweep`](#setup) with those answers. No, at either question,
   is a normal ending: nothing is installed and no token is saved.
3. **Add a fixer.** Offered once step 2's loop is installed and started, in the same run. It
   says first what it means: the fixer pushes commits, so its token needs write access; it
   fixes the pull requests its own account opens, and yours stay review-only. It asks for a
   third GitHub account's token (its account is checked for push access the same way; what
   GitHub answers is the account's role, and whether a token granted less than its account,
   such as a fine-grained one limited to reading, is told apart has not been confirmed
   against GitHub, so do not count on the check to catch one) and a second Hermes
   profile, says what will change and asks. Yes runs
   [`setup --add-fixer`](#setup). Then, as its own question whose answer to take is no,
   whether to turn fixer pushes on; yes runs `fixer-push --enable --acknowledge-pr-race` for
   that loop. Until they are on the loop goes on only reviewing; a paused loop (one found on
   a later run may be) does neither, and the step says so and names `hermes dk arm --loop`
   rather than promising a review. Both changes are made to the
   loop you were shown or not at all: each verb is handed the SHA-256 of the loop's config
   file as the wizard read it (`--if-config`) and refuses a loop that `set`, or another
   install, has changed while you were answering. A profile that has no model yet is given
   one by Hermes's picker before anything is changed. Ctrl-C from step 2's install onwards
   says where to look (`status`), not that nothing was installed.

   On a later run the step is offered again. Once `hermes dk start` has asked for the
   repository, and before it asks for a token, it looks for a loop here that only reviews it
   on the sweep (the one step 2 installs, or one installed by hand with `setup --no-fixer
   --ingress sweep`). It shows that loop as it is, who it reads as, who reviews, whose pull
   requests, live or paused, and asks whether to add a fixer to it. Yes goes straight to this
   step, with no first token and no review turn; no goes on with step 1. The wizard never
   installs over a loop that is there, and changes one only after showing it and a yes.
   It looks only when the repository has that one loop here: with two, what it says to run
   (after a no to Hermes's profile commands too) is `setup --add-fixer`, not the wizard again.
4. **Finish the loop.** Offered once step 3 has put the fixer in place, in the same run. It is
   what the whole loop has that a loop from steps 2 and 3 does not, each part its own question
   that you may decline. The first part is an adjudicator: when a pull
   request spends its verdict cap, a third profile rules, and the ruling comes to you. It needs
   no GitHub account; nothing is posted on the pull request unless you name an account for
   that later (`set --adjudicator-login LOGIN`). So it asks one thing, a Hermes profile, which may
   not be the reviewer's or the fixer's, and which Hermes makes and gives a model if it is not
   there. It says what will change and asks; yes runs
   [`set --adjudicator-profile`](#set), bound to the loop you were shown the same way step 3's
   changes are (`--if-config`), and then reads the loop back. No is a normal ending: the loop
   is complete without it.

   The second part is labels on new issues, asked about whatever the first answer was. The
   loop reads each new issue of the people you name and applies up to three of the labels you
   name. It needs no new GitHub account and no token: it labels as the reviewer's account,
   whose token must be allowed to write issues. It asks three things: a Hermes profile (one
   the loop already uses will do), whose issues, and which labels. Yes runs
   [`triage --enable`](#triage), bound to the loop you were shown (`--if-config`), and reads
   the loop back. The wizard's loop has no webhook, so a new issue is not labelled at once:
   each sweep that runs queues up to ten [eligible issues](issues.md#a-burst-of-issues-over-the-gateways-rate-limit)
   between five minutes and three days old, oldest first. One it leaves is queued by a later sweep
   only if one runs while the issue is still eligible, and otherwise never.
   A loop on webhooks is told at once only by a webhook for issues; the step's third part, below,
   creates that one with the others when labels are on. Handing an issue to the fixer with a label is
   not asked here; it is `triage --fix-label LABEL --maintainer LOGIN` when you want it.

   The third part is webhooks, asked about last and whatever the other answers were. The loop
   from steps 2 and 3 hears of a pull request from the watchdog's sweep, some minutes after it
   happens, and needs no address GitHub can reach. With webhooks GitHub tells it at once. That
   takes an address GitHub can reach your Hermes gateway at from the internet; without one, say
   no: the sweep loses nothing but the minutes. It asks one thing, that address
   (`--webhook-host`). It creates the repository's webhooks as an account the loop already
   has a token for, the one it reads with unless `--hook-admin LOGIN` names another. That
   account must be an admin of the repository whose token may manage webhooks (classic:
   `admin:repo_hook`; fine-grained: Webhooks, read and write).

   Whichever account creates them, the account the loop reads with must be able to read the
   repository's webhooks (classic: `repo` or `read:repo_hook`; fine-grained: Webhooks, read).
   On webhooks the loop checks its own webhooks as that account to know whether it is armed,
   and a loop that cannot be asked about is silent. So when it cannot read them the part does
   not start, and no other account's token is asked for: give the reader's token that
   permission and run it again.

   The part asks for a token in two cases: `--hook-admin` names an account the loop has no
   token for, or you give a token file yourself (`--hook-admin-token-file`), which is then
   the one used. It takes the token of an admin of the repository, typed and not shown, or
   the file. Before anything is saved or changed it asks GitHub
   whose token it is and whether it reads the repository's webhooks. An account the loop
   already has a token for (the one it reads with, the reviewer, the fixer) is refused:
   saving this token would replace that one. Give the token the loop already has the
   permission, or use another admin account. The token is saved only after your yes to the
   move: Hermes keeps a typed one ([`token`](#token)), never over another it keeps for that
   account; a file you named is read where it is and never written. The loop is told to
   manage its webhooks with it in the same change as the move. If the move is undone, or
   never lands, so is that, and a token this run saved is deleted; a file of yours, or a token
   kept before, is left alone, and so is one another loop has started to use. Where the wizard cannot tell whether the loop is using the
   token it saved, it leaves it and says how to remove it.

   Whether an account may write webhooks, not only read them, is found out only when they are
   created, which is after the loop has been moved: a token that can read and not write fails
   there, and the move is undone as below. Run the part again with an admin's token:
   `--hook-admin LOGIN` and type the token when asked, or `--hook-admin-token-file FILE`.

   It says what will change and asks. Yes runs, in order: [`set --host ADDRESS --ingress
   repo-hooks`](#set), bound to the loop you were shown (`--if-config`);
   [`apply --hooks`](#apply), which creates the loop's webhooks paused; and [`arm`](#arm),
   which makes them live and has GitHub ping each one. Then it reads each ping back. `arm`
   alone takes a ping nobody saw arrive as a warning; here only a ping that was not there
   before `arm`, and that your gateway answered, counts.

   If any of that fails, or you press Ctrl-C, the wizard tries to undo it: the webhooks this
   run created are deleted, by the IDs GitHub gave when it made them and no other; the loop is set back onto
   the sweep as it was; and `apply` puts its routes back. It then says one of two things.
   "It was undone" means all of that happened. Either way it ends by saying that a pull request
   opened since the part began was not announced to the loop, with the two commands below. "Undoing it did not finish" comes with a list,
   in order, of what is left and the command for each. One line in that list needs a look
   rather than a command: a webhook's creation that "got no answer". GitHub may still act on
   a request it received, so the wizard's webhook can appear after the wizard has looked.
   Do not delete a webhook only because it is at that address: the address does not show who
   made it. Someone else, or another run, can have made one there in the same moment, and the
   wizard's own can still arrive beside it. So list the repository's webhooks
   (`gh api repos/OWNER/REPO/hooks`) and look at each one at that address before deleting
   any: when it was made (`created_at`, against when you ran the wizard), whether it is
   paused (the wizard creates its webhooks with `active` false), and whether anyone else who
   manages the repository's webhooks made it. Nothing on a webhook says which run made it, so
   where you cannot tell, ask before deleting. Then look again a little later, for one that
   arrived after you looked. The line names a webhook the wizard saw there and has no ID of
   its own for ("unless webhook N is it"): that one may be the wizard's or someone else's,
   and the same care applies. The same is said, as `ROLLBACK FAILED`, by `init` and
   `apply --hooks` when a create goes unanswered.

   The part is not offered to a paused loop, since arming is what proves the webhooks and
   would start it; with `--webhook-host` given it says to arm the loop first. It does not
   start when the repository already has a webhook for one of the loop's routes, and names the
   three commands to run by hand.

   Between the move and arming nothing announces a pull request to the loop. That is usually
   seconds, and longer when GitHub is slow to answer; no time is promised. A pull request
   opened then is not picked up afterwards by itself: a loop on webhooks waits for GitHub's
   own event, and that one was never sent to it. The watchdog's sweep of such a loop comes
   back only to a pull request that has a review requested of the reviewer. The same holds
   after an undo, for a pull request opened while the part ran. So after the part, whichever
   way it ended, check any pull request opened around then with
   `hermes dk explain --loop ID --pr N`, which says whether the loop has seen it. To have one
   reviewed, request a review from the reviewer's account on the pull request (as the account
   the loop reads with, or another maintainer; an author cannot request a review of their own
   pull request from themselves, but can from the reviewer), or run
   `hermes dk review --loop ID --pr N`.

   To go back later: `hermes dk set --loop ID --host OLD-ADDRESS --ingress sweep`, with the
   address the loop had before, then delete the webhooks on the repository's settings page.
   A loop that had no address before (the sweep needs none) has none to give back: leave
   `--host` out, `hermes dk set --loop ID --ingress sweep`. The part's own last message gives
   the command for your loop, with or without the address.

   On a later run each part is offered again: once `hermes dk start` knows the repository, and
   finds no loop there that only reviews, it looks for one that has a fixer and lacks the part,
   shows it and asks. Yes goes straight to that part. After a no it asks whether to go on to
   one review (step 1), since that asks for a GitHub token; a no there ends the run with
   nothing changed. A run that named a pull request (`--pr`) is not asked: it goes on.

   A no when a part is offered is remembered for that loop, and the part is not offered to it
   again. To be asked again, give the part's flag (`--adjudicator-profile`, any `--triage-`
   flag, or `--webhook-host`). The no is kept in a file of Diaktoros's own under the Hermes home, not in the loop's
   config, and `uninstall` removes it with the loop. A no at the part's last question, after it
   says what will change, is not kept: a later run offers the part again.

The whole loop all at once, with webhooks from the start, is [`setup`](#setup) itself. The
wizard gets to the same loop a step at a time, each one optional.

<!-- flags:start -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--repo` | `REPO` |  | any repository the token can read, yours or not |
| `--token-file` | `TOKEN` |  | read-only is enough: nothing is written. As a flag it is a file holding the token, never the token itself |
| `--pr` | `PR` |  | an open pull request there; a fork's, a draft and your own all work |
| `--reviewer-profile` | `REVIEWER_PROFILE` |  | asked only when the launch profile has no model to give. One that is there, or a new name: Hermes is then asked to create it and choose its model |
| `--reviewer-token` | `REVIEWER_TOKEN` |  | not the first token's account: GitHub lets no account review its own pull requests, and the loop keeps its reader and its reviewer apart. It needs write access to the repository. As a flag it is a file holding the token, never the token itself |
| `--review-only` | `REVIEW_ONLY` |  | asked with the first token's account as the answer to take: your own pull requests |
| `--fixer-token` | `FIXER_TOKEN` |  | not the reader's or the reviewer's account. It needs write access to the repository, and the loop fixes the pull requests this account opens. As a flag it is a file holding the token, never the token itself |
| `--fixer-profile` | `FIXER_PROFILE` |  | not the reviewer's: the two seats may not share one. One that is there, or a new name: Hermes is then asked to create it and choose its model |
| `--adjudicator-profile` | `ADJUDICATOR_PROFILE` |  | not the reviewer's or the fixer's: it rules between them. One that is there, or a new name: Hermes is then asked to create it and choose its model |
| `--triage-profile` | `TRIAGE_PROFILE` |  | one the loop already uses will do, or another. A new name: Hermes is then asked to create it and choose its model |
| `--triage-author` | `TRIAGE_AUTHOR` |  | commas between them. Anyone else's issues are ignored, before any model reads them |
| `--triage-labels` | `TRIAGE_LABELS` |  | commas between them, as they are spelled on the repository, for example bug,feature,docs,question. It applies at most three to an issue |
| `--webhook-host` | `WEBHOOK_HOST` |  | its origin, as in https://hooks.example.com. GitHub posts each event there, so it must be reachable from the internet |
| `--hook-admin` | `HOOK_ADMIN` |  | one this loop already has a token for, and an admin of the repository (a fine-grained token: Webhooks, read and write). Left out: the account the loop reads with |
| `--hook-admin-token-file` | `HOOK_ADMIN_TOKEN` |  | asked when the account above is one the loop has no token for; given as a flag, it is the one used. Hermes keeps it for the loop after your yes to the move, and not at all if the move is undone. As a flag it is a file holding the token, never the token itself |
| `--yes` |  |  | ask nothing: take the flags as the answers, and stop after the review |
<!-- /flags -->

- **Step 2 saves a token only after you have said yes to the install.** One you gave as a
  file (`--token-file`, `--reviewer-token`) is used where it is. One you typed, or the
  environment's, is held in memory and written to no file. After your yes, Hermes keeps it
  with its other secrets, in `$HERMES_HOME/.env`, under the one name this plugin declares,
  `DIAKTOROS_GITHUB_TOKENS`. The step says so before the last question. No agent this plugin
  runs can read it, and Hermes leaves it out of its other agents' terminals. If Hermes already
  keeps another token for that account, the step stops before asking and names the command
  that replaces it ([`token`](#token)): nothing is written over. Step 1 alone still saves
  nothing.
- **Step 2 installs a new loop and never stands in for one.** `setup` keeps a loop that is
  already there and applies none of its flags to it. So where this host already has a loop
  for the repository, step 2 is not offered: the wizard says which loop and how to look at
  it or change it, and asks for no token. After `setup` it reads the loop back, and calls
  it installed only if it is exactly the one it asked for: no fixer, on the sweep, that
  reader, that reviewer and no other, that author's pull requests and nobody else's, those
  tokens. Only then does it start the loop, with `arm`: `setup` leaves a new loop on the
  sweep held, and the step never arms a loop `setup` merely kept. If `arm` is not confirmed,
  it reads the loop again and says what it finds. Only when the loop is still this step's own
  install, still held, does it say the loop is installed and held, and how to start it. A loop
  that was started or installed again by someone else since is not called its install: the
  step says it did not start it and whether it is paused or live. If the loop or its pause
  flag cannot be read, it says so, and that the loop may be live.
- **It promises no deadline.** A review starts at the watchdog job's next run. `setup`
  schedules one every 2 minutes only when this host has none, and keeps one that is there.
  So after the install the step says what `doctor` can vouch for: the job's own interval
  (and how to shorten a slow one), that the job will not sweep the loop and `doctor` says
  why, or that the job could not be verified either way.
- **The reviewer is a second account.** Its token is checked before anything is installed:
  GitHub is asked whose it is, it must not be the first token's account, and it must be able
  to read the pull request you chose. A wrong one typed at the keyboard is asked for again,
  three times in all.
- **Whose pull requests it reviews** is asked with the first token's account as the answer
  to take (your own). The loop reviews nobody else's.
- **The address it uses is this machine's own.** The sweep hands a pull request to the Hermes
  gateway's webhook platform on `127.0.0.1`, at the port the gateway is configured with
  (8644 unless set). Nothing outside the machine has to reach it. If `setup` then fails, what
  it said is above, and the `setup` command that picks up from the tokens already kept is
  printed; re-running it is safe.
- **Step 0 separates what blocks a review from what only matters later.** A missing Hermes
  checkout, venv or sandbox stops it, with the fix. Rust, Node and Go do not: each is listed
  as mounted, with where; as already on a seat's PATH, with where; or as none, with what
  that means for a seat, in the words `setup` uses, and what it means for a review, as
  `try` describes it. They matter only for a repository that
  uses them, and step 1 says so for the one you chose (see `try`, below). On macOS a Rust
  toolchain is needed for every turn: a missing one stops step 0, and one that is there is
  listed as needed, apart from the optional ones.
- **A pull request's address answers two questions.** At the repository question, paste the
  address (`https://github.com/owner/name/pull/7`) or write `owner/name#7`, and the number is
  not asked for. The number may be written `7` or `#7`.
- **A profile that cannot review yet is made by Hermes, not by the wizard.** Name a profile
  that is there and has a model and the review goes on. Name one that has no model, or a new
  name, and the wizard offers to
  run Hermes's own commands for it: `hermes -p default profile create NAME` (only for a new
  name), then `hermes -p NAME model`, Hermes's picker for a provider and model. Each names
  its profile with `-p`, so a profile you chose with `hermes profile use` is not the one
  changed. Each is shown before it runs and is given the terminal. The wizard passes the name and nothing else, writes no file
  in a profile, and does not see what you type there. Say no, or if a command fails, and it
  prints the commands to run by hand. This is offered only at the keyboard: with `--yes`, or
  for a profile given as `--reviewer-profile`, the missing model is reported as before.
- **A run that stopped short is picked up next time.** Once the pull request has been read,
  the wizard keeps the repository, the pull request's number and a reviewer profile's name
  if you named one, in a file of its own beside its other state under the Hermes home
  (`state/diaktoros-start.json`). It is not one of Hermes's files, and no profile's
  configuration is written. Never the token: it is asked
  for again every time. Run `hermes dk start` again within a day and it asks whether to pick
  up there, so after making a profile in Hermes you answer one question and give the token.
  Say no and it is forgotten and everything is asked. The pull request is read again with
  the token first; if it can no longer be reviewed (closed, merged) you are asked for
  another. The file is removed once a review has been printed, and a file that is not
  exactly what the wizard writes is removed and never used. It is kept and offered only at
  the keyboard: with `--yes` or no terminal the file is not touched, and a target given as
  a flag is a new one that replaces it. A run that stops with it kept says so.
- **The token is asked for before the number,** so the open pull requests can be listed: up
  to ten, most recently updated first, each with its number, title, author and whether it is
  a draft. Any open pull request's number works, listed or not. Nothing is listed when the
  number was already given (a flag, or an address).
- **The pull request is read once with the token before anything else is spent.** If GitHub
  will not show it, that is said in a line (`can't read owner/name#7 with this token`, and
  whether the token was not accepted, was refused, or sees nothing there) before a profile is
  resolved or a sandbox started. At the keyboard that counts as a wrong answer: the number is
  asked again within the same three tries a typo gets, and an address typed there that could
  not be read does not change the repository. A flag, or an address given at the repository
  question, ends it. Both reads are GETs with the token you gave, through the bounded transport `try` reads the pull request with.
- **A typo is asked again.** At a terminal a wrong answer is explained and the question asked
  again, three times in all. An empty answer, and a wrong flag, end it: there is nobody to ask.
- Every answer is also a flag, so it needs no terminal. With no terminal it acts as with
  `--yes`, and a missing answer is named with its flag.
- **What you answered goes on to `setup`:** the repository, and a reviewer profile if you named
  one. Ctrl-C at any point ends it with one line.
- The token typed at the prompt is not echoed and is never an argument. If the terminal cannot
  be told to hide typing, the token is not read at all: give it as a file or in the environment. It is held in
  memory for the run, as `try` holds one from the environment. The environment's is
  `$GH_TOKEN` or `$GITHUB_TOKEN`.
- Steps 0 and 1 leave what `try` leaves, which is described under [`try`](#try). There is no
  record of having stopped after the review: before a loop exists there is nothing to record
  it against, and `start` can simply be run again.
- The steps and their questions are one list (`wizard_steps`), which the desktop page will
  render as a form.

Exit status: 0 when a review was printed (whether or not a loop was then installed, unless
`setup` itself failed), 1 when the turn gave no review, 2 when a step could not start, 130
when it was interrupted.

### try

<!-- usage:try -->
Run one sandboxed reviewer turn on a pull request and print its review. Posts nothing and installs nothing.

```
usage: hermes dk try --repo REPO --pr PR [options]
```
<!-- /usage -->

It needs no loop.

```
GH_TOKEN=... hermes dk try --repo owner/name --pr 123
```

<!-- flags:try -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--repo` | `REPO` | **required** | owner/name of the repository |
| `--pr` | `PR` | **required** | pull request number |
| `--reviewer-profile` | `REVIEWER_PROFILE` | `default` | Hermes profile whose model reviews (default: the launch profile) |
| `--token-file` | `TOKEN_FILE` |  | file holding a GitHub token that can read the repository (default: $GH_TOKEN or $GITHUB_TOKEN). It is only read with; never an argument |
| `--timeout` | `TIMEOUT` |  | seconds the turn may run (default: a reviewer turn's budget) |
<!-- /flags -->

What it does and does not do:

- **Nothing is posted.** The turn's broker holds no GitHub credential and records the review in
  memory; while the turn runs, any GitHub write from the process is refused as well. The token is
  only read with, is never printed, and never enters the sandbox. A read-only token is enough.
- **Nothing is installed.** No loop config, hook, job, ledger row or onboarding record. What the
  command itself creates is in one temporary directory, removed when the command ends, however
  it ends. The runtime file is read if there is one; without one the host paths are detected
  and used for this run only.
- **What can change in the Hermes home**, none of it written by this command's own code:
  - Asking for the profile's model takes that profile's lock, an empty file under
    `state/diaktoros-seat-locks/`. It is the same file a loop's seats take, and it is what stops
    two processes refreshing one OAuth token at once, so it is created if it is not there and
    it stays.
  - Hermes, asked for the model, may refresh the profile's OAuth token, as it would for any
    use of that profile.
  - Hermes stages a copy of a home-level provider plugin under `runtime/provider-plugins/`.
    The copy outlives the call and the next Hermes process removes it.
- **The sandbox is not optional.** It is the same one a loop's reviewer runs in, and there is no
  flag to go without it. The project's dependencies are fetched on the host first, as a loop
  does, into that temporary directory.
- **Any pull request the token can read**, including one from a fork, a draft, and one of your
  own. It must be open.
- **It is a sample of the reviewer, not of the loop.** One first-look turn: no fixer, no
  adjudicator, no earlier rounds. An approval of a change the host could not show whole is
  refused, and a review needs its `Not verified:` line, as in a loop. The loop's other checks on
  a verdict are not applied: the CI gate, the findings history, human-path holds, the second
  opinion.
- **The head's CI is said first.** Before the sandbox starts, one line gives it: how many checks
  passed, by count only, and how many failed, were cancelled, are still running or were never
  reported, naming the first three of each of those kinds, each cut to 60 characters, with a
  count of the rest. When a check was cancelled, CI could not be read or a required check never
  reported, the reviewer is told an approval is refused, and the line says to expect none; a
  check still running gets no warning. The reviewer is told a failed check is a blocking finding
  whether or not the repository requires it, so on someone else's repository a failing optional
  check can be the whole review; the line says so when a check has failed. It is the same
  reading of the CI the reviewer's prompt was written from, costs no model tokens, and the turn
  still runs.
- **A runtime the repository uses is said before the sandbox starts.** Once the head is
  staged, its root is read for the files that mean a repository uses Rust, Node or Go
  (`Cargo.toml`, `package.json`, `go.mod`; a regular file at the root, as for a loop). One
  mounted for the reviewer is named with where. So is one that is not mounted but is already
  on a seat's PATH (the venv's `bin`, the `bin` of another mounted runtime, `/usr/bin`,
  `/bin`): a Node under `/usr` is never mounted, because the sandbox sees it. That is
  answered for the sandbox, not for this host: a link is followed the way the sandbox would
  follow it, so a command that points outside what a seat can see does not count. On macOS,
  where a seat runs on the host's own paths, a command counts only when the file it really is
  lies inside what the sandbox lets a seat read. Only when
  neither is found does the line start
  `  ! `: the review still runs, the reviewer checks for itself, and if the command does not
  answer that part is judged by reading, not by building or testing it. The reviewer is told
  the same at the start of its turn. It costs no GitHub call and no model tokens. A
  repository that uses none of them gets no line.
- It spends one reviewer turn of the profile's model. The token counts are printed.
- **The review is printed behind a bar.** Each line of the review body, and of the sandbox's
  last output when a turn gives no review, starts with `  | `. Nothing else the command prints
  does, so text a model wrote cannot pass for the command's own lines (the verdict, the head it
  looked at, "Nothing was posted"). To copy the review without the bars:
  `hermes dk try ... | sed -n 's/^  | //p'`. Each line comes back exactly as written,
  trailing spaces included.

Before spending anything it checks the runtime, the sandbox and the profile, and prints each
thing missing with its fix. Exit status: 0 with a review printed, 1 when the turn ran but gave
no review (the end of the sandbox's output is shown), 2 when it could not start.

## Seeing what you have

### list

<!-- usage:list -->
List configured loops.

```
usage: hermes dk list
```
<!-- /usage -->

One line per loop: its id, repository, verdict cap, how many PRs each seat may work at once,
and the allowlisted fixer and reviewer logins. Read-only.

A loop file that does not load is named on a `skipping <file>: <reason>` line instead, and the
command exits 2 so a script notices.

<!-- flags:list -->
No flags.
<!-- /flags -->

### status

<!-- usage:status -->
Show a loop's config and live state.

```
usage: hermes dk status [options]
```
<!-- /usage -->

It shows who serves each seat, the routes as they are actually installed, the token files
(paths, never contents), the observer feed, pacing (daily caps, and any seat waiting for its
usage window), queued and running turns, the shadow seat (with shadow reviews on: its profile and
today's tokens and turns against `seats.shadow`'s caps), how shadow reviews are chosen
(`shadow.every`, and the newest choices made by path), and when the watchdog last ran.
Read-only.

<!-- flags:status -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` |  | loop id (default: every configured loop) |
<!-- /flags -->

### settings

<!-- usage:settings -->
Show the plugin-level defaults a loop starts from.

```
usage: hermes dk settings
```
<!-- /usage -->

It also shows the seat mapping the form holds and what each existing loop actually runs as.
Read-only. The form and its `[set]` / `[default]` marks: [settings.md](settings.md).

<!-- flags:settings -->
No flags.
<!-- /flags -->

### show

<!-- usage:show -->
Every setting of one loop: value, source, meaning.

```
usage: hermes dk show --loop LOOP [options]
```
<!-- /usage -->

It covers the whole settings schema, the loop-file-only keys, and the nested `triage`,
`observer` and `adjudicator` keys. The value is the one the loop runs with; the source is
`loop file`, `default`, or `derived` (e.g. `review_only_cap` falling back to `cap`). Settings
that are on come first; settings that are
off but matter say what that means (`fix_ci: off — red CI on fixer PRs waits for a review`).
The plugin settings form is not a source for a running loop: a form value the loop does not hold
is a note, since `apply` pushes it. Token values are never read, only file paths. Read-only.

<!-- flags:show -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` | **required** | loop id (its config file name; `list` shows them) |
| `--json` |  |  | print the same rows as JSON |
<!-- /flags -->

### stats

<!-- usage:stats -->
What the loop did over a window: seat turns, how long they ran, and (with --github) its PRs and reviews.

```
usage: hermes dk stats [options]
```
<!-- /usage -->

Two sources:

- **The run ledger** (local; always shown): every seat turn in the window, by how it ended
  (succeeded, failed, waiting, cancelled, uncertain), how many needed a retry, how long a
  succeeded turn **ran**, and how long turns **waited** before starting (queues, daily caps,
  usage windows, CI holds). GitHub cannot tell you how long a turn took; this can. It also
  sums tokens per seat and model, with the share the provider's prompt cache served, the cost
  the provider reported, and one estimated from the loop's `prices` (what `unpriced`,
  `subscription`, its API-equivalent figure and an `at most` / `at least` bound mean is in that
  setting's row in [configuration](configuration.md#write-policy-and-attribution)). A bound is
  rounded away from what it bounds (in `--json`, `exact` is the unrounded sum and `dollars` the
  nearest float on the bound's side, whether read as a float or as the decimal written). It says
  per seat how many of its model requests kept the previous request's history unchanged and, at
  most, how much of what those resent the cache served (an upper bound: a provider reports how
  many input tokens its cache served, not which). A turn whose requests keep their history but
  get little from the cache is the provider missing. One whose requests rewrite it is the client,
  and the line names the kind of item that changed first (`reasoning`, `instructions/tools`, a
  message role). Turns recorded before the request trace was kept have no trace.
- **GitHub**, with `--github`: PRs opened in the window, whether each is merged or still open,
  by author; open → merge time; each reviewer's verdicts and time to their first review; and
  how many change-request rounds the loop's reviewer needed per PR. Only the opening is held
  to the window: merges, reviews and rounds are read as GitHub has them now, so a past window
  counts those that came after its end. The counts are marked as lower bounds when a read
  failed, when the PR list was inconsistent (a PR opened while the pages were read repeats one,
  which is counted once; a row with no number or readable date is not counted), or when the
  window may hold more than the 1,000 newest PRs read.

Read-only: the ledger is opened read-only, and GitHub is only read.

```bash
hermes dk stats --loop "<loop-id>" --since 30d --github --html ~/stats/index.html
```

The `--html` page (no scripts or remote assets) and the `--json` data hold totals and timings
only, never error text, paths or prompt content: see
[Publishing stats](operations.md#publishing-stats).

`--public --json` prints only what the project site's "What the second opinion caught" section
publishes: heads the reviewer approved that the shadow and the arbiter stopped before
merge, rulings that overruled the shadow, findings filed and closed, and the review cycle, as
counts, dates and PR numbers. See
[operations](operations.md#the-project-sites-what-the-second-opinion-caught).

<!-- flags:stats -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` |  | loop id (default: the only configured loop) |
| `--since` | `SINCE` |  | window start: 7d, 24h or a date like 2026-09-28 (default 7d; with --public, the whole ledger) |
| `--github` |  |  | also read the window's PRs and reviews from GitHub, as the reader (one request per PR) |
| `--json` |  |  | print the data as JSON |
| `--html` | `FILE` |  | also write one self-contained HTML page to FILE |
| `--public` |  |  | with --json: only what the site may publish, what the shadow and arbiter caught, as counts and PR numbers |
| `--models` |  |  | with --public: add the reviewer-model comparison |
<!-- /flags -->

### calls

<!-- usage:calls -->
The host's own count of its GitHub calls, by login and path, beside GitHub's rate-limit figure: which reads spend the limit.

```
usage: hermes dk calls [options]
```
<!-- /usage -->

The host counts the REST calls of the processes that
make nearly all of them (listed below), by login, method, path shape
(`/repos/R/pulls/N/reviews?page&per_page`: numbers, SHAs, branch names and query values taken
out) and outcome:

- **spent**: an answer GitHub counted;
- **free**: a `304 Not Modified` from a conditional read (the host keeps each read's ETag and
  asks whether it changed), and `/rate_limit` itself;
- **limited**: a `403` or `429` because the limit was already spent;
- **unsent**: no credential, so nothing left the host;
- **error**: no HTTP answer, so it may or may not have counted.

The trusted export a review turn stages (the compare, commit, tree, tarball and blob reads, made
with the read token outside `gh`) is counted the same way.

Beside each login it shows the newest rate-limit figure GitHub sent it (used, limit, reset). A
GitHub figure well past the host's **spent** count means the same credential is spending
somewhere else. A recorded figure whose own time is invalid is skipped, and one whose reset is
missing or invalid shows `resets at an unknown time` (`null` with `--json`, which gives both times
as epoch seconds). The issue searches a filing makes (`/search/issues`) are counted as calls,
but their figure is GitHub's separate search limit (30 a minute), so it is never shown here or
taken as the login's limit being spent.

Calls made as a GitHub App itself, with its JWT (minting an installation token, reading the App),
are listed under `<login> (App JWT)`. GitHub keeps them in a rate-limit bucket of their own, apart
from the installation token's, so each figure is set against its own count.

Counts are kept for two days in
[`$HERMES_HOME/state/diaktoros-gh-calls/`](configuration.md#state-files) (a long-running
process drops its own older hours as it writes). Only the processes that keep the read
cache keep a count: the watchdog, the gates and the turn workers, which make nearly every call,
and any process that runs a gate in-process (`hermes dk review`, or a review from the Desktop),
from the moment its gate starts until that process exits. Read-only. The files hold logins and path
shapes only: no token, body or error text.

Each login also lists which programs made its calls: `by worker`, `by gate_reviewer.py`,
`by watchdog.py` and so on, with how many processes, calls and spent calls each. A count file
from before programs were recorded shows as `by unknown`. Many processes of one program in an
hour is the sign of a runaway.

<!-- flags:calls -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--since` | `SINCE` | `1h` | window start: 1h, 24h or a date like 2026-09-28, in whole hours (default 1h) |
| `--top` | `TOP` | `15` | how many paths to list per login (default 15) |
| `--json` |  |  | print the data as JSON |
<!-- /flags -->

### report

<!-- usage:report -->
The digest on demand, across all loops: reviews, rounds, time to verdict, escalations, rulings, finding and issue-fix outcomes, regressions after approval, turns per seat and model, trends, the most stuck PR.

```
usage: hermes dk report [options]
```
<!-- /usage -->

It reads the run ledger and the loop's breach markers. Reviews are split into approvals and
changes requested, rounds are per PR, time to verdict is the median from request to verdict,
turns and failures are per seat and per resolved model, trends are the change against the window
just before (week over week for the default `7d`), and the stuck PR comes with its host-written
reason (a hold, a wait or an uncertain run). A held or waiting run counts from when it was queued,
so another CI poll does not restart its wait; an uncertain one counts from its last change.

Escalations are counted apart from rulings. One escalation is one adjudicator turn, whether a
spent cap or `escalate` started it, dated when it was committed; a redelivered breach is the same
turn, and a re-breach at a new head is a new one. `ruled` means it has a ruling (at any time),
`awaiting` that it has none yet. A breach with no adjudicator configured has no turn and counts
from its marker. Who asked (`by cap`, `by dispute`, `by repeat`, `by shadow`, `by cycle`, `by unchecked`, `by operator`) comes
from the breach marker, which keeps only each PR's latest head: an older escalation, or one whose
marker is gone, reads `unknown`. A marker with no `escalated` record is the spent cap; otherwise
`escalated.by` names it: the fixer's dispute (`dispute`), a finding still open after
`finding_fix_cap` fixes (`repeat`), the shadow review requesting changes at an
approved head (`shadow`), the fixer gate parking a PR whose blocking finding asks for the PR's own
work (`cycle`) or whose verdict leaves open only what the reviewer could not check (`unchecked`), or
`escalate` (`operator`, which is also what an unrecognised `by` reads).

Issue fixes: the cohort is the issue-fix writes recorded in the window, so a PR opened last week
and merged this week stays in last week's cohort, and its outcome is read from GitHub (as the
reader, one read per PR, at most 100) each time the report runs. `merged`, `closed` (unmerged) and
`open` are GitHub's; `unknown` is a write with no PR on record or a PR that could not be read.
Merge conversion is merged over decided (merged + closed). Turns per merged fix count the
issue-fix turn and every turn that ran on its PR after it: reviews, fixes, CI fixes, conflict
turns and rulings. Operator steps are the explicit ones on that PR after the proposal: `retry`,
`escalate`, `review` (a fresh review asked for), `reconsider` (`review --reconsider`), `cancel`,
`hold` (a maintainer's hold began) and `agent hold` (a hold by an operator agent, counted apart
from a person's). They are
recorded from this version on, so the line says when the first was; earlier work is a lower
bound. Human overrides are not among them.

Findings: the reviewer's numbered findings (`F1`, `F2`…) raised in the window, each counted
once however many rounds restate it. `fixed`, `withdrawn` or `deferred` (to a follow-up issue,
in a ruled round) is the reviewer's own latest state,
and a ruling never claims such a finding: a ruling decides the findings still open. A finding
still open is `upheld` (a REJECT ruling on its PR after it was raised, at that head or a later
one), `overruled` (an ACCEPT ruling after it), `respecified` (a RESPEC ruling after it),
`disputed` (the fixer disputed the round after it and no ruling followed), else `open`. A dispute alone is not a false positive, and an unchallenged finding is not proven right:
the adjudicated false-positive rate is overruled over the findings a ruling decided (overruled +
upheld), shown with that denominator, overall and by the resolved model of the review that raised
it (`unknown` without a reviewer run at that head). Findings recorded before their time was kept
are `undated` and counted outside every window.

The same report can go to the observer feed once a week: see
[`observer.weekly_report`](observer.md#weekly-report). Approved, then broke: the approved PRs
that the bugs linked with [`regression`](#regression) in the window came from, each PR once
however many bug reports name it, with the links listed. Shadow reviews (when the loop has a
[shadow profile](configuration.md#shadow-reviews)): each one set beside the real review at the same
head, with verdict agreement per shadow model, the PRs where they disagreed (the shadow blocked
what the reviewer approved, or the reverse), and findings matched by cited file and line (within 10
lines; a citation with no line matches the file). A shadow whose head has no real verdict yet is
counted, not compared. Shadow-found issues (with `shadow.file_issues` on): the issues the
sweep filed for shadow reviews whose request was recorded in the window, per shadow model, and how
many were later fixed ([what counts](configuration.md#shadow-reviews); read now, as the issue
fixes' PRs are). One not filed (duplicate, denied, waiting) is not counted at all, and the
adjudicator's `adjudicator-found`
issues are not in it. With `file_issues` off nothing new is filed, but the line still appears for
issues filed in the window while it was on. Request → verdict is
measured from the review run's creation to its receipt.

Human overrides (first step): a PR merged over a standing changes-requested. The watchdog
sweep reads the repository's recently merged PRs (the last 30 updated, merged within 7 days, by an
author the loop reviews) and their reviews; when the loop reviewer's latest live verdict at the
merged head is changes-requested, it writes one record (PR, head, seat, the resolved model of the
reviewer run that posted it, and the findings still open) to the run ledger. A merge after an
approval, a dismissed review, or a verdict at an earlier head writes none. A merge is read again
each sweep while it is within the 7 days when its reviews cannot be read or ordered, when no
verdict is proved current at the merged head, or when the reviewer has a pending review there
(GitHub shows a pending review only to its author, so the host cannot tell it from no review);
one never proved by then is not recorded. Since the host cannot see a pending review beside a
verdict either, a merge after an approval is also read again each sweep for one day after the
merge, so a changes-requested the reviewer held pending at that head and submits within
that day is recorded. The day bounds when the merge is marked checked, not which submissions count:
the first sweep after it that still finds the approval latest marks the merge checked, and a
checked merge is not read again. A later submission is therefore recorded only when no sweep
marked the merge checked first (the watchdog not running in between) and the PR is still within
the 7 days and the 30 listed. The report lists them by the day of the merge,
with a count per model and per category of the findings still open (each blocking finding carries one of
`correctness`, `test`, `requirement`, `docs`, `security`, `unchecked` or `other`, tagged by the reviewer as
`F1 [test]: …`). Nothing changes behaviour. Not recorded yet: a dismissed review, a reversed
ruling, or a reverted fixer push (so zero is not zero overrides). Detection needs the watchdog
running; a merge it never saw within the window (host off, or more than 30 PRs updated since) is
not recorded.

<!-- flags:report -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` |  | one loop id (default: every configured loop) |
| `--since` | `SINCE` | `7d` | window start: 7d, 24h or a date like 2026-09-28 (default 7d) |
| `--json` |  |  | print the data as JSON |
<!-- /flags -->

---

## release

<!-- usage:release -->
A draft of release notes from the pull requests merged since a tag, with who made them and what could not be read (read-only: nothing is tagged or published).

```
usage: hermes dk release --since TAG [options]
```
<!-- /usage -->

It prints and does nothing else: no
tag, release, comment or post is made, and there is no flag that makes one. GitHub is read as
the loop's reader (GETs, and one GraphQL query for the closed issues), and the run ledger is
opened read-only.

What it reads, and what it says:

- **The range** is what landed on the target since the tag (`--to`): each pull
  request once, whether it was merged or squashed, and each commit
  pushed with no pull request, under its own heading. The top says whether the tag is a
  published release, a prerelease, a draft or only a tag, and that the target is not a release.
- **`--format release`** gives a title, one line of counts (each count only when it is not
  zero, so an empty range has no such line), who to thank, the highlights, then each kind
  folded, and the gaps when there are any. Nothing is written for you there either.
- **`--format site`** gives the data of the website's "New in" section as JSON, to commit in the
  release pull request as `docs/site/release.json`: the version (null unless the target has a
  version's name, such as `v0.8.0`, and is at the commit of the tag of that name), the counts by
  kind, every highlight in number order, and the gaps. Write the headline, put the highlights in
  the order the page should show them, and read the gaps. A highlight's `note` is the first line
  of its description that begins `Release note:`, up to 280 characters, on one line, as plain
  text. It is not read from a quote, a list or anything indented, nor after a line that may open
  a code block, a comment or HTML, so put it near the top; when one is there and was not read,
  was cut or seems to go on below, the gaps say so. With no such line the note is null, and the
  page only names the pull request.
- **Highlights** are the pull requests a maintainer labelled `release-highlight`, and no
  others: they are listed first, in number order, and again under their kind, where they are
  counted. Nothing is chosen or written for you. One reverted within the range is not one.
- **Kinds** come from explicit marks first: a `breaking` or `breaking-change` label, or `!:`
  closing the title's prefix (`feat!: …`, with a space after it); then an `internal` label,
  which says the change is not for the notes' readers and so beats the labels below it (an
  `enhancement` to the tests is not a feature); then the `enhancement` or `feature`, `bug`,
  and `documentation` or `docs` labels. A description is never read for a breaking change.
  With no kind label, a short fixed list of title prefixes decides, and the line says so:
  `docs:`, `doc:` or `documentation:` is documentation, `fix:` a fix, `feat:` or `feature:` a
  feature, and `test:`, `tests:`, `ci:`, `lint:`, `ruff:`, `refactor:`, `chore:` or a title
  beginning `Split ` are internal changes, which are listed in full inside a block to open. A
  kind label always wins over a title prefix, and a `!:` prefix makes the change breaking
  whatever its labels say; `!:` anywhere else in a title is not a mark. A prefix is an ASCII
  letter and then at most 30 letters or numbers in any script (`é`, `½` and `²` count),
  spaces, `_`, `.`, `/` or `-`, so a scoped `feat(api)!:` is not one and its `!:` is not
  read: label such a change `breaking`. An area drops a leading `hermes dk `, and a longer
  area joins the one its first word names.
- **What a description is read for** is its first line of text alone (blank lines and a
  template's HTML comments above it are passed over), and only when that line is the whole
  reference: `Reverts #N` or `Reverts owner/name#N`, as GitHub's Revert button writes
  it, or `Backport of #N` on a pull request marked a backport; and the `Release note:` line
  `--format site` uses (above). Everything else in a
  description is prose, whatever it quotes. A revert with no such line is still paired by
  its title, `Revert "the other title"`. A later line that is exactly `Reverts #N`, naming a
  pull request in the range, is never read as a revert: when nothing else paired the two, the
  gaps say that one may revert the other, for you to check. A line in a block quote gives no
  such hint, and neither does any line after one that may open a fence, a code span, an HTML
  comment or other raw HTML: a hint can be lost, never added by an example.
  Within a kind, pull requests are grouped by the title's prefix before its first colon.
  Those that share no prefix with another are listed last under `(no shared area)`, or first
  with no heading when they are the larger part.
- **A revert and what it reverts,** both in the range, are listed together and not counted as
  changes. A change whose revert was itself reverted stands, and is counted. A backport is
  marked as one. `owner/name#N` in another repository is not this
  repository's `#N`.
- **Who made it,** with the evidence: an agent is one of the loop's own accounts, a pull
  request the ledger records the loop's issue fixer opening, or one labelled `agent-authored`;
  a bot is what GitHub marks one. Any other author is an account, not a person: one of the
  loop's maintainers (or the repository's owner) is a maintainer's account, which may be the
  maintainer or an agent working as them; anyone else is an outside contributor, named at
  the top; no author read is unattributed. The loop's turns on each pull
  request are counts from the ledger. No review, finding or prompt text leaves it.
- **By the numbers** is in the Markdown, `--format release` and the JSON (`numbers`), and not in
  the announcement or the website's data. A second part, how the agents challenged each other,
  holds the last three:
  - **Pull requests merged** is every one in the range, one that was later reverted too, by the
    account that opened it. Where agents share an account and sign their descriptions, that
    account's are counted by signature too: list the names in `release_signers` (`set
    --release-signer NAME`). A signature is a line of its own that is a dash and a listed name,
    `— Robin` or `--Robin`, whatever its case; the last one counts, and a tool's footer may follow
    it. It counts only on a pull request of the loop's own or its maintainers' accounts, and one
    that may be quoted (in a code block, a comment or a quoted reply) is not read. If the last one
    only may be quoted (it is below a `<pre>`, say) and another name signed above it, which of the
    two signed is not known. Such a pull request, and one with no signature, is unsigned: nothing
    is guessed from its branch or its wording.
  - **Production code** is the lines added and removed between the range's two ends, in the files the
    loop's `release_code` globs match (`set --release-code 'src/*'`); the notes name the globs. With
    none listed there is no such line. Both ends are downloaded from GitHub into a private temporary
    directory, nothing in them is run, and git does the counting: a moved file counts what changed in
    it, and a binary file has no lines. Commits made with no pull request count too.
  - **Issues resolved** are those closed as completed and still closed. "By a pull request in this
    release" is GitHub's own link from the issue to a merged pull request of the range.
  - **Reviews** are the reviewer's, from the ledger, with a verdict on record.
  - **Shadow reviews** that disagreed are those where the reviewer's latest review at the same head
    has the other verdict. With no review at that head there is nothing to disagree with.
  - **Rulings** are the adjudicator's, and of them those made over a shadow review.

  All but the pull requests and the code are counted by time, and the notes say between which: from the commit
  the range starts at to the target's own commit. GitHub closes an issue a moment after the merge
  that does it, so issues are counted one minute later at both ends. A figure that could not be
  read is left out and is in the gaps, never a 0 or a part of the total: a range read in part, no
  ledger, one that starts after the range does, a review with no verdict on record, an issue
  listing cut short. A loop with no shadow or no adjudicator just has no such line.
- **Gaps** lists everything that could not be read: a page that failed, a commit whose pull
  request could not be asked about, a release that could not be read, a missing or older
  ledger. A commit the closed list does not match is asked about on its own, whatever its
  subject says, so a pull request is not mistaken for a direct commit; a range with a part
  missing lists only what it can follow from the target. Nothing is guessed.
- **Secrets:** every title, subject, login and error from GitHub passes the loop's redactor
  before it is printed, in the Markdown, the announcement and the JSON alike.

Not in the draft yet: new commands and settings found from the docs, and benchmark results;
it shows only what a pull request marks.

<!-- flags:release -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` |  | loop id (default: the only configured loop) |
| `--since` | `TAG` | **required** | the last release's tag, such as v0.7.0 |
| `--to` | `REF` |  | where the notes end: a branch, tag or commit (default: the default branch's head) |
| `--format` | `markdown` \| `release` \| `site` \| `json` | `markdown` | markdown: the whole changelog to edit; release: the same for a release page, each kind folded; site: the website's "New in" section, to edit and commit as docs/site/release.json; json: for tools (default markdown) |
| `--site-cards` | `N` | `4` | with --format site: how many highlights with a `Release note:` line get a card, at most 4 (default 4) |
| `--announce` |  |  | print a few lines for an announcement instead, from the same counts |
<!-- /flags -->

---

## Installing and changing a loop

### create-apps

<!-- usage:create-apps -->
Create a loop's GitHub Apps (reader, reviewer, fixer, adjudicator) from manifests, one browser click each.

```
usage: hermes dk create-apps --owner OWNER [options]
```
<!-- /usage -->

For each role it serves a page on `127.0.0.1` and opens it in your browser; the page posts the App's
manifest to GitHub, and GitHub sends the browser back to that page with a one-time code. The host
exchanges the code for the App's id and private key, and writes the key to
`<key-dir>/<app-slug>.pem` (mode 600, never over an existing file, never printed).

```bash
hermes dk create-apps --owner "<you-or-org>" --loop "<loop-id>"
hermes dk create-apps --owner "<org>" --org --prefix widgets-dk --host https://gw.example --roles reader,reviewer,fixer
```

The Apps are private and get the permissions in
[Accounts](accounts.md#a-github-app-identity-instead-of-an-account), which says when the reader's
webhook, the only one that can be active, is made active. It points at the loop's App route
(`<host>/webhooks/dk-app-<slug>`). For a loop on repo hooks, where it is made inactive, the
`set --ingress app-webhook` steps are not printed. A rerun resumes the Apps it already made and
does not remake
them: GitHub reads the webhook state only when an App is created, so the session records the state
the reader was made with, and the next steps weigh it against the loop's ingress now. A rerun on an
`app-webhook` loop that resumes a reader made inactive says so and does not print the switch: the
webhook must be set Active first. A rerun on a repo-hooks loop that resumes a reader made active (or
with no state recorded) gives a choice: keep repo hooks and set the webhook inactive, skipping the
switch, or switch to App ingress with the two steps that follow and leave it Active. With no
state recorded (a session from an older version) on an `app-webhook` loop, it says to check Active in
the App's settings first; without `--loop`, the `init --ingress app-webhook` alternative says so for
a reader not made active. Nothing reads the
state back from GitHub, so a change made later in the App's settings is not seen. The local page
answers only requests made to its own address and port, and takes a code only with the random
state it issued.

`apps-wizard.json` in the key directory records the Apps already made, with no secrets, so an
interrupted run picks up where it stopped. When it is done it prints each
App's install link (install it on the loop's repository only), then the commands that map the
Apps to the loop: `identity`, `set --ingress app-webhook`, `app-webhook --set` and `protect`;
without `--loop`, the `setup` line for a new loop.

`--no-browser` writes each page at mode 600, and the address you paste back has its state
checked, so the code cannot come from another App's page.

<!-- flags:create-apps -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--owner` | `OWNER` | **required** | the GitHub user (or, with --org, the organization) that owns the Apps |
| `--org` |  |  | --owner is an organization |
| `--loop` | `LOOP` |  | an existing loop: its host, its id as the name prefix, and the commands to map them |
| `--host` | `HOST` |  | the gateway origin the reader App's webhook goes to (default: the loop's host) |
| `--prefix` | `PREFIX` |  | App name prefix: <prefix>-reader, … (default: <loop>-dk) |
| `--roles` | `ROLES` |  | comma-separated: reader,reviewer,fixer[,adjudicator] (default: all the loop uses) |
| `--key-dir` | `KEY_DIR` |  | where the private keys go, mode 600 (default: $HERMES_HOME/apps) |
| `--no-browser` |  |  | write each App's page to a file to open in any browser (another machine too), then paste back the address GitHub sends it to |
<!-- /flags -->

### setup

<!-- usage:setup -->
First install in one command: runtime paths, init, watchdog, doctor, selftest, then arm when asked (safe to re-run).

```
usage: hermes dk setup [options]
```
<!-- /usage -->

It walks through six steps, each using the same code as the command named in it:

1. **Runtime paths.** It finds the Hermes checkout, its virtualenv, the Python installation and,
   when the host has one, a Rust toolchain (optional on Linux, where none is recorded as none; required on macOS), and writes the private runtime file `~/.hermes/diaktoros-runtime.json`
   (mode 600). A path already in the file that still works is kept; a broken one is replaced. The
   file is written only when every path passes the same checks `selftest` makes.
2. **The loop.** It asks the [`init`](#init) questions (repository, accounts, profiles, token
   files, reader, gateway address, observer, signing, hook admin), with the settings form's values
   as defaults. It shows `init`'s dry run, asks you to confirm, then runs `init`. A loop that
   already exists is kept as it is. A loop whose install did not finish is not kept: setup
   says so and asks whether to take it back (`uninstall`) and install it again. It never does
   that unasked: with `--yes` it prints the command and stops, with `--dry-run` it says what it
   would ask and changes nothing, and a loop that serves another repository is refused as
   usual, not offered for removal.
3. **The watchdog.** It schedules the shared watchdog job, only if it is missing.
4. **Checks.** It runs [`doctor`](#doctor) and [`selftest --no-model`](#selftest). Any ❌ stops it
   here, with the fix line above. If the [onboarding record](#onboard) already has `identities`
   and `loop` `passed` and `model` `passed` or `skipped`, each still current, it skips both and
   says so; after a fingerprint change it starts over at the first stale stage and names what
   changed.
5. **The merge check.** Only when the loop posts `diaktoros/review` (an App reviewer, or
   `merge_check` `on`) and the base does not require it yet: it offers [`protect`](#protect)
   (the question defaults to no; `--protect` says yes). Declining keeps going: the check is
   posted, but the merge button ignores it until it is required. When setup could not read one
   or both of the base's protection sources (rulesets, classic branch protection), it does not
   say "not required": it says the check is not known to be required, and that the merge
   button ignores it unless an unread source (either one, if both are unread) requires it. A
   loop that does not post it gets one line instead: `5. The merge check — not posted by this
   loop, nothing to require`.
6. **Arm.** Only after a clean pass, and only if you say yes (the question defaults to no).
   Skipped, with a line saying so, when the record has `armed` `passed` and the hooks are still
   as recorded (`--arm` included); a stale `armed` stage asks again. One exception: an
   `armed` stage that is stale only because `live_turn` is (the PR's head or the reviewer prompt
   moved since the live turn) while the hooks still match what `arm` recorded counts as armed,
   since `setup` never re-runs the live turn and a new PR head says nothing about the hooks.
   `onboard` still shows that `armed` as `stale` (`live_turn is stale, and this was shown
   against it`). A stale `identities`, `loop` or `model` stage, or `armed` invalidated by an
   earlier stage re-recorded against other inputs, still asks again.

At the end (also when step 4 stops it) `setup` prints the [`onboard`](#onboard) summary.
`--dry-run` stops before steps 4 to 6 and prints no summary.

```bash
hermes dk setup --repo "<owner>/<repository>"
hermes dk setup --repo "<owner>/<repository>" --dry-run
```

Running it again is safe: whatever is already in place is kept, so a second run only repairs what
is missing or broken, though not every missing hook or route: check its output. Under `--yes`,
requiring the merge check still needs `--protect`, as arming needs `--arm`. Without a terminal
(in a script), it refuses unless you pass `--yes`.

Resuming reads the onboarding record, which `selftest` and `arm` write. A loop whose
checks were never recorded (verified by hand, or before diaktoros kept the record) runs every step
as before. The
record does not know about `doctor`: a `runtime:*` problem `doctor` alone finds is not seen
while the record is current, so run `hermes dk doctor` yourself after changing the host.
Every check `selftest --no-model` can fail belongs to a stage: a ❌ in the repo hooks
(`hooks:signature`, `hook:<id>`, `app-webhook`), the gateway, the state directory, the
watchdog's cron shim or job (`cron:*`) or the observer route records `loop` as `failed`, and a
❌ in a seat's model (`seat:*`, which `--no-model` still resolves) records `model` as `failed`
rather than `skipped`, so the next `setup` runs step 4 again. Only `inputs:changed` is
not a stage's check: it marks the stage whose inputs changed as failed instead. An entry judged
under other rules for which checks count (each entry keeps a hash of them), or recorded before
entries kept that hash, or fingerprinted over other inputs by an older diaktoros, reads `stale`:
the first `setup` after an upgrade runs step 4 (and asks about arming) once again.
What does make the record stale: a change to the loop's own settings (a `set` or an
edit of the loop file: `host`, `base`, `required_checks`, `hook_admin`, `fixer_check`, ...)
makes `loop` stale, and a new token or App key written into the same credential file makes
`identities` stale (only a hash of the file is kept, never its contents). A change outside the
loop file, the runtime file, the credential files and the seats' models (a gateway that moved
while `host` stayed the same, a token revoked on GitHub) is not seen. If a token, key, setting
or the runtime file changes while `selftest` runs, it fails `inputs:changed` and exits `1`
(what passed was the old input), so `setup` stops before arming; that stage is not recorded
as current. The loop file is read again after the checks and again once every stage is
recorded, so an edit made while the results are being written counts too, and a loop file
that is removed or no longer loads at any point in the run fails every stage.
`setup` never changes `unattended_fixer_push`.

Seven of `setup`'s questions can be answered with none: the fixer's check, the adjudicator, the
host notice route, the required checks (none = every check), the human-only paths, the shadow
profile and the review-only authors. Where the settings form has no value the question says
`blank: none` (or `blank: every check`). Where it has one, the question shows it: Enter keeps it
and `-` turns it down for this loop. An empty flag (`--shadow-profile=`, `--required-check=`)
says none too, and `--yes` takes the form's values. With `--no-fixer` the loop needs at least one
review-only author, so that question does not offer none.

`setup` asks "Adjudicate a PR whose rounds are spent? Hermes profile" (or takes
`--adjudicator-profile`) and, on a profile, passes `--adjudicator-route <id>-breach` to `init`;
[`set`](#set) turns adjudication on or off later ([configuration](configuration.md#adjudication)).
It never turns on issue triage: see [`triage`](#triage).

**Defaults and limits.** Token paths default to the form or a suggested key-file path.
`--source` (the Hermes checkout), `--venv` (its virtualenv) and `--runtime` (the Python
installation) override step 1's detection; `--rust ""` records none except on macOS, which
requires a toolchain.

<!-- flags:setup -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--repo` | `REPO` |  | owner/name (asked when not given) |
| `--id` | `ID` |  | loop id (default: the repository name) |
| `--yes` |  |  | no questions: the flags and the plugin settings are the answers, and every confirmation is yes (arming still needs --arm) |
| `--dry-run` |  |  | show every step, write nothing |
| `--add-fixer` |  |  | give an installed loop that only reviews its fixer seat, in place: --fixer, --fixer-profile and --fixer-token (or asked), then doctor and selftest. A loop on --ingress sweep; fixer pushes stay off |
| `--new` |  |  | install the loop or stop: one that is already there is refused, not kept. `hermes dk start` passes this |
| `--held-as` | `ID` |  | hold the new loop under this id, so that `arm --held-as ID` starts the loop this run installed and no other. `hermes dk start` passes this |
| `--if-config` | `SHA256` |  | change the loop only if its config file is exactly the one with this SHA-256, else refuse. `hermes dk start` passes this |
| `--no-fixer` |  |  | install a loop that only reviews (`init --no-fixer`): nothing about a fixer is asked, and it needs --review-only |
| `--protect` |  |  | require the diaktoros/review merge check on the base (the loop's own ruleset; `hermes dk protect`) when the loop posts it |
| `--arm` |  |  | arm the hooks after a clean doctor and selftest |
| `--reviewer` | `REVIEWER` |  | reviewer GitHub login |
| `--fixer` | `FIXER` |  | fixer GitHub login |
| `--reviewer-token` | `REVIEWER_TOKEN` |  | reviewer's token file, or hermes when Hermes keeps it (`token --save`) |
| `--fixer-token` | `FIXER_TOKEN` |  | fixer's token file, or hermes when Hermes keeps it (`token --save`) |
| `--read-token` | `READ_TOKEN` |  | reader login (its own account) |
| `--read-token-file` | `READ_TOKEN_FILE` |  | reader's token file, or hermes when Hermes keeps it (`token --save`) |
| `--host` | `HOST` |  | your gateway's webhook origin |
| `--admin-token-file` | `ADMIN_TOKEN_FILE` |  | hook admin's token file, or hermes when Hermes keeps it (`token --save`) |
| `--schedule` | `SCHEDULE` |  | watchdog interval (default 15m) |
| `--watchdog-deliver` | `WATCHDOG_DELIVER` |  | where watchdog alerts go (default local) |
| `--app` | `LOGIN=APP_ID:KEY` (repeatable) |  | a GitHub App identity instead of a PAT, for a seat, the reader, the adjudicator or the hook admin: <app-slug>[bot]=APP_ID:/abs/path/to/key.pem (repeatable); that login's token file is then not asked for |
| `--admin-token` | `ADMIN_TOKEN` |  | hook admin login: the hooks are created (paused) as it |
| `--observer-profile` | `OBSERVER_PROFILE` |  | Hermes profile whose chat gets the loop's notices |
| `--host-notice-route` | `HOST_NOTICE_ROUTE` |  | host-wide route for a refused loop config no loop can report (#3132; blank: none; asked when interactive) |
| `--host-notice-deliver` | `HOST_NOTICE_DELIVER` |  | where the gateway delivers host notices (default: the form's, else telegram) |
| `--adjudicator-profile` | `ADJUDICATOR_PROFILE` |  | Hermes profile that rules when a PR's verdict cap is spent; turns adjudication on (blank: off) (default: the plugin setting) |
| `--review-only-cap` | `N` |  | verdicts the reviewer gives one review-only PR before it waits for `review --another-round`, 1-1000 (default: the plugin setting, else the review cap) |
| `--ci-fix-cap` | `N` |  | CI-fix turns per PR before a red head waits for you, 1-10 (default: the plugin setting, else 3) |
| `--finding-fix-cap` | `N` |  | fixes a finding may stay open through before the adjudicator rules on what is left, 0-20, 0 = off (default: the plugin setting, else 2) |
| `--change-proof-max` | `N` |  | changed tests the change proof runs per head, 1-50 (default: the plugin setting, else 20) |
| `--reply-settle-seconds` | `N` |  | seconds a fix turn a maintainer's reply woke waits before it starts, 0-3600, 0 = at once (default: the plugin setting, else 120) |
| `--provider-breaker-failures` | `N` |  | turns in a row killed by a provider error before the account waits, 0-20, 0 = off (default: the plugin setting, else 3) |
| `--review-only-daily` | `N` |  | reviewer turns a day on review-only PRs, 1-1000 (default: the plugin setting, else no cap) |
| `--review-only` | `REVIEW_ONLY` (repeatable) |  | a GitHub login whose PRs the reviewer reviews but the fixer never touches (repeat it, or comma-separated) (default: the plugin setting) |
| `--maintainer` | `MAINTAINER` (repeatable) |  | a GitHub login trusted to direct the loop, triage on or off: its comments reach the seats and its re-request starts a fresh review (repeat it, or comma-separated) (default: the plugin setting) |
| `--operator-agent` | `OPERATOR_AGENT` (repeatable) |  | a GitHub login of an agent that posts as the operator's own account; its comments reach the seats as maintainer data, labelled operator agent (repeat it, or comma-separated) (default: the plugin setting) |
| `--required-check` | `REQUIRED_CHECK` (repeatable) |  | a check run or status context that gates an approval, exactly as GitHub names it (repeat it; none = every check gates) (default: the plugin setting) |
| `--ci-setup-step` | `NAME` (repeatable) |  | a workflow step, named exactly as GitHub shows it, that counts as setup: a PR job that failed there before any test ran is infrastructure, rerun once (#670); a step not listed is a test step, whatever its name (repeat it) (default: the plugin setting, else none) |
| `--release-signer` | `NAME` (repeatable) |  | an agent that signs its pull requests' descriptions with a line of its own, `— NAME` or `--NAME`: `release` counts the pull requests of an account several agents share by who signed them (#3488) (repeat it) (default: the plugin setting, else none) |
| `--release-code` | `GLOB` (repeatable) |  | a glob naming the repository's production code, such as 'src/*' (`*` crosses `/`): `release` counts the lines added and removed in the files it matches (#3488) (repeat it) (default: the plugin setting, else none) |
| `--shadow-profile` | `SHADOW_PROFILE` |  | the Hermes profile shadow reviews run as: a second reviewer model whose verdicts are recorded, never posted (default: the plugin setting, else none) |
| `--shadow-every` | `SHADOW_EVERY` |  | shadow one in this many reviewer turns, 1-1000 (default: the plugin setting, else 5) |
| `--shadow-escalate` | `on` \| `off` |  | on: a PR is not ready to merge while its shadow review is running, or after it requested changes; needs --shadow-every 1 or a --shadow-always-path (default: the plugin setting, else off) |
| `--shadow-file-issues` | `on` \| `off` |  | on: the issues a shadow review asks to file are filed by the reader once the real review exists and did not file them, labelled shadow-found, up to --shadow-issues-daily a day (default: the plugin setting, else off) |
| `--shadow-issues-daily` | `N` |  | most shadow-found issues filed per rolling 24 hours, 0-1000; 0 = no cap (default: the plugin setting, else 25) |
| `--shadow-always-path` | `GLOB` (repeatable) |  | a glob for paths whose change always gets a shadow review, whatever --shadow-every says (repeat it; '*' also matches '/') (default: the plugin setting) |
| `--shadow-never-path` | `GLOB` (repeatable) |  | a glob for paths a PR may change without a shadow review: one that changes only these gets none (repeat it; an always path wins) (default: the plugin setting) |
| `--human-path` | `HUMAN_PATH` (repeatable) |  | a glob pattern for paths only a human may approve: the loop's approval of a diff touching one is left to a person (repeat it; none = no path reserved) (default: the plugin setting) |
| `--generated` | `PATH[,PATH]=COMMAND` (repeatable) |  | generated files the host regenerates when a PR's only merge conflicts are in them: PATH[,PATH...]=COMMAND, run in the sandbox on the merged tree (repeat it; none = off) (default: the plugin setting) |
| `--ci-covers` | `CHECK=COVERS` (repeatable) |  | what a CI check covers, told to the reviewer: CHECK=COVERS, e.g. 'tests (3.14)=full unit suite and harness' (repeat it; none = the reviewer is told nothing) (default: the plugin setting) |
| `--price` | `MODEL=IN/CACHED/OUT` (repeatable) |  | what a model costs, for stats' cost estimate (#1790): MODEL=INPUT/CACHED/OUTPUT in US dollars per million tokens, the model as stats names it, e.g. 'deepseek-flash=0.14/0.014/0.28'; a subscription model is MODEL=subscription, or MODEL=subscription:INPUT/CACHED/OUTPUT with its API list prices for an API-equivalent figure (#2241) (repeat it; none = every model unpriced) (default: the plugin setting) |
| `--ingress` | `repo-hooks` \| `app-webhook` \| `sweep` |  | where events arrive: repo-hooks (the default: per-loop repo hooks), app-webhook (a GitHub App's own webhook, --ingress-app; the loop then needs no repo hooks), or sweep (the watchdog's sweep delivers pull requests itself: no repo hooks and nothing GitHub has to reach; the loop needs the watchdog job) |
| `--ingress-app` | `INGRESS_APP` |  | with --ingress app-webhook: the bot login of the GitHub App whose webhook delivers (mapped with --app) |
| `--merge-check` | `auto` \| `on` \| `off` |  | post the diaktoros/review merge check: auto (on when the reviewer is a GitHub App), on (a PAT loop gets a commit status) or off |
| `--fixer-check` | `FIXER_CHECK` |  | one command the fixer runs before every push or issue-fix PR, besides its touched tests (chain several with &&; '' for none) (default: the plugin setting) |
| `--review-only-update` | `on` \| `off` |  | push a clean merge of the base into a review-only author's PR branch (same repository only; off by default; turning it on needs --acknowledge-branch-push) |
| `--acknowledge-branch-push` |  |  | accept that the host pushes to a branch the loop does not own; required to turn --review-only-update on |
| `--review-after-ci` | `on` \| `off` |  | start each review after the head's checks finish (up to an hour) (default: the plugin setting, off) |
| `--fix-ci` | `on` \| `off` |  | hand a failed required check on a fixer's PR to the fixer (default: the plugin setting, off) |
| `--ci-webhook` | `on` \| `off` |  | act on a finished CI run when GitHub reports it: the fixer's hook also carries check_suite (default: the plugin setting, off) |
| `--comment-webhook` | `on` \| `off` |  | wake the issue fixer on a maintainer's issue reply when GitHub reports it: the triage hook also carries issue_comment (default: the plugin setting, off) |
| `--protection-webhook` | `on` \| `off` |  | re-check the base's protection when its rules change: the reviewer's hook also carries branch_protection_rule and repository_ruleset (default: the plugin setting, off) |
| `--fixer-scope-lock` | `on` \| `off` |  | hold a fix round that changes files its findings do not name for a maintainer (default: the plugin setting, off) |
| `--bounce-before-review` | `on` \| `off` |  | send a fixer head back to the fixer before its review when the PR changes code but no test or a finding is marked not fixed (default: the plugin setting, on) |
| `--adjudicator-approves` | `on` \| `off` |  | on an ACCEPT ruling with green checks, approve as the adjudicator login and dismiss the change request it overruled (default: the plugin setting, off) |
| `--adjudicator-file-issues` | `on` \| `off` |  | file the findings a ruling lets through as issues, by the reader, labelled adjudicator-found (default: the plugin setting, off) |
| `--adjudicator-ruled-round` | `on` \| `off` |  | grant one more fixer round on an unfinished-work REJECT, from the ruling's must-do list, once per PR (default: the plugin setting, on) |
| `--change-proof` | `on` \| `off` |  | run each reviewed head's changed tests on its merge base and at the head, and show the reviewer (default: the plugin setting, off) |
| `--main-flake-rerun` | `on` \| `off` |  | rerun main's failed CI jobs once when they look like a flake, before a red-main notice (default: the plugin setting, off) |
| `--pr-infra-rerun` | `on` \| `off` |  | rerun a PR's required jobs once per head when they failed before any test ran (a setup step, or no runner), instead of a CI fix (default: the plugin setting, on) |
| `--update-behind` | `on` \| `off` |  | merge the base into a loop PR that fell behind, keeping its approval when the merge touches nothing the PR changed (default: the plugin setting, off) |
| `--review-only-rerequest-grants` | `on` \| `off` |  | a maintainer's GitHub re-request at a review-only PR's cap grants one more verdict (default: the plugin setting, off) |
| `--kind-labels` | `on` \| `off` |  | each review names the kind of change, and the host adds its label when the pull request has none (default: the plugin setting, off) |
| `--attribution` | `on` \| `off` |  | sign what the loop posts with 'Automated by Diaktoros' (default: the plugin setting, on) |
| `--reviewer-profile` | `REVIEWER_PROFILE` |  | Hermes profile for the reviewer seat (default: the plugin setting) |
| `--fixer-profile` | `FIXER_PROFILE` |  | Hermes profile for the fixer seat (default: the plugin setting) |
| `--shadow-concurrency` | `SHADOW_CONCURRENCY` |  | shadow reviews that may run at once, >= 1 (the shadow seat's own value: the loop's --concurrency does not reach it) (default: the plugin setting, else 1) |
| `--triage-concurrency` | `TRIAGE_CONCURRENCY` |  | issue triages that may run at once, >= 1 (the triage seat's own value: the loop's --concurrency does not reach it) (default: the plugin setting, else 1) |
| `--reviewer-daily-tokens` | `REVIEWER_DAILY_TOKENS` |  | most tokens (in + out) the reviewer may spend per day on this loop; once spent, the next turn waits for midnight (0 = none) (default: the plugin setting) |
| `--fixer-daily-tokens` | `FIXER_DAILY_TOKENS` |  | most tokens the fixer (and issue fixes) may spend per day on this loop (0 = none) (default: the plugin setting) |
| `--shadow-daily-tokens` | `SHADOW_DAILY_TOKENS` |  | most tokens shadow reviews may spend per day on this loop; once spent, the next waits for midnight (0 = none) (default: the plugin setting) |
| `--reviewer-max-steps` | `REVIEWER_MAX_STEPS` |  | agent steps one reviewer turn may take, 8-200 (0 = default 60) (default: the plugin setting) |
| `--fixer-max-steps` | `FIXER_MAX_STEPS` |  | agent steps one fixer or issue-fix turn may take, 8-200 (0 = default 80) (default: the plugin setting) |
| `--fix-daily-turns` | `FIX_DAILY_TURNS` |  | issue-fix turns per day: refused here, a new loop has no triage block; set it with `triage --enable ... --fix-daily-turns N` (0 = ignore) |
| `--source` | `SOURCE` |  | runtime file's source path (default: detected) |
| `--venv` | `VENV` |  | runtime file's venv path (default: detected) |
| `--runtime` | `RUNTIME` |  | runtime file's runtime path (default: detected) |
| `--rust` | `RUST` |  | runtime file's rust: the toolchain directory seats get at /opt/rust (it holds bin/cargo), "" for none (default: kept, else detected, else none; needed only to build Rust repositories) |
| `--go` | `GO` |  | runtime file's go: the Go install root seats get at /opt/go (it holds bin/go), "" for none (default: kept, else detected, else none; needed only to build Go repositories) |
| `--node` | `NODE` |  | runtime file's node: the Node install root seats get at /opt/node, "" for none (default: detected, else kept) |
<!-- /flags -->

### init

<!-- usage:init -->
Configure a loop and install its routes.

```
usage: hermes dk init --repo REPO [options]
```
<!-- /usage -->

For one repository, through a staged installation, it writes:

1. the loop config: `~/.hermes/diaktoros.d/<id>.json`;
2. the webhook routes in the gateway's registry: `<id>-review`, `<id>-fix`, plus the adjudicator
   route with `--adjudicator-route` and the observer route with `--observer-profile`. Each gets a
   fresh secret. The adjudicator route never wakes an agent itself;
3. the gate shims in each seat profile's `scripts/` directory, the small files the gateway runs
   when a route is called;
4. with `--hooks`, the two GitHub repo hooks, created **paused** (nothing happens until
   [`arm`](#arm)). Under `--ingress app-webhook` or `sweep` there are none: for the first, `init`
   names the [`app-webhook --set`](#app-webhook) command to run next; for the second, see
   [A loop with no webhook](operations.md#a-loop-with-no-webhook-ingress-sweep);
5. with `--schedule`, the shared watchdog cron job, created only if it does not exist yet.

Everything is checked before the first file is written: the profiles exist, the logins are in
their allowlists, the four accounts (reader, reviewer, fixer, optional adjudicator) are distinct
and each has its own credential (a PAT's token file, or a GitHub App's key file), and no route name belongs to someone else. A refused `init`
writes no installed loop. A config, route, gate-shim or hook step that fails takes back what
`init` had written (and says so if part of that could not be undone); cron and ping failures
can leave a partial install: follow the failure output before retrying.

**Ctrl-C takes an install back.** Interrupted between its first write and the removal of its
marker, `init` puts back what it had written, in reverse: the hooks it created (once the hook
step has begun), the gate shims, the routes, its own record of them, and the config. Each
file is put back as it was before the install: one that was not there is removed, and one
that was there (a gate shim another install left, say) is never removed. It says so, and the
interrupt then ends the command as usual. A step that cannot be undone is named after
`ROLLBACK FAILED`, and the others still are. If the config is the one left, the loop stays
marked, as below. Once the marker is gone the install has finished, and Ctrl-C undoes
nothing: the loop is installed.

The rollback always ends. Each step is ended if it has not finished in its time: ten
seconds for one on this host (a file, the route registry), which happens when another
process holds a lock it needs, and two minutes for removing the hooks. A second Ctrl-C is held off for the
first ten seconds and ends the rollback after that. When it is ended either way,
`NOT UNDONE` names the step it was on and the ones after it, and the loop stays marked.

**An install that dies partway is marked.** `init` makes `~/.hermes/diaktoros.d/<id>.installing`
before its first write and removes it once the hooks are in. If `init` dies between those points
with no chance to undo anything (a closed terminal, a kill, a crash, a power cut), the marker
stays, and that loop is not run: asked for by name or for its repository, every command and every gate says its install did
not finish, and `doctor` and `arm` across all loops stop on it. Your other loops are not
affected. Take it back with [`uninstall`](#uninstall) and install it again, or run
[`setup`](#setup), which offers both. Nothing finishes a half-made install in place. A
[`backup`](#backup) taken meanwhile carries a marker with the config, so a restore brings the
loop back unfinished, not as one that runs.

**One install or removal at a time.** `init` and `uninstall` hold one lock for the host
(`~/.hermes/diaktoros.d/install.lock`, which is never deleted) while they work. A second one
waits a couple of seconds and is then refused with "another `init` or `uninstall` is running on
this host right now". If something other than a plain file is at the lock's path, both refuse
and name it for removal. [`backup`](#backup) holds the same lock for the moment it reads the
loop files, and [`restore`](#restore) while it puts files back, so neither sees or writes a
loop halfway through an install; either is refused while one is running.

```bash
hermes dk init --repo "<owner>/<repository>" --fixer "<fixer-login>" --reviewer "<reviewer-login>" --fixer-profile "<fixer-profile>" --reviewer-profile "<reviewer-profile>" --read-token "<reader-login>" --token "<reader-login>=<absolute-reader-token-file>" --token "<reviewer-login>=<absolute-reviewer-token-file>" --token "<fixer-login>=<absolute-fixer-token-file>" --host "<gateway-origin>" --hooks --admin-token "<reader-login>" --schedule 15m --dry-run
```

**Always run it with `--dry-run` first.** Besides the seat mapping, it prints the route URLs and
the credentials it would use.

Notes:

- `init` refuses a loop id that already exists. To change a loop, use [`set`](#set) or
  [`apply`](#apply).
- Flags you leave out come from the settings form, the token files included. Explicit flags
  normally win. When the form names a
  fixer login, it must be in the explicit fixer allowlist; the handler selects that login.
  The reviewer comes from `--reviewer-seat`, a matching form login or a single reviewer.
- Exit `1` means it installed but something was not finished, for example the watchdog job could
  not be created or a hook's ping failed. The output names the command that finishes it.
- Accounts and tokens, step by step: [accounts.md](accounts.md).

In the example the reader is also the hook admin, so its token needs hook write access. A separate
hook-admin account needs its own `--token "<hook-admin-login>=<absolute-admin-token-file>"`
mapping and its login in `--admin-token`. `--arm` (with `--hooks`) makes the hooks live at once,
without doctor's or setup's arming checks. New loops always start with unattended fixer pushes
off.

<!-- flags:init -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--repo` | `REPO` | **required** | owner/name |
| `--id` | `ID` |  | loop id (default: the repository name) |
| `--fixer` | `FIXER` (repeatable) |  | GitHub login that pushes (repeatable; default: the plugin setting) |
| `--no-fixer` |  |  | install a loop that only reviews: no fixer seat, login or profile. It reviews the pull requests of its --review-only authors and nothing is ever pushed. `setup --add-fixer` adds one later |
| `--reviewer` | `REVIEWER` (repeatable) |  | GitHub login that may review (repeatable; default: the plugin setting) |
| `--reviewer-seat` | `REVIEWER_SEAT` |  | the login the reviewer route serves |
| `--reviewer-agent` | `REVIEWER_AGENT` |  | display name for the reviewer (default: profile) |
| `--fixer-agent` | `FIXER_AGENT` |  | display name for the fixer |
| `--cap` | `CAP` | `3` | verdicts allowed before adjudication |
| `--concurrency` | `CONCURRENCY` |  | default PRs per seat at once: 1 = serialized (default: 1, from the plugin settings). Above 1 needs --clone unless the isolated worker's runtime file exists, because each run then gets its own clone or sandbox. Override per seat with --reviewer-concurrency / --fixer-concurrency. |
| `--reviewer-profile` | `REVIEWER_PROFILE` |  | Hermes profile for the reviewer seat (default: the plugin setting) |
| `--fixer-profile` | `FIXER_PROFILE` |  | Hermes profile for the fixer seat (default: the plugin setting) |
| `--reviewer-concurrency` | `REVIEWER_CONCURRENCY` |  | PRs the reviewer may work at once (overrides the loop's --concurrency) (default: the loop's, settings 1) |
| `--fixer-concurrency` | `FIXER_CONCURRENCY` |  | PRs the fixer may work at once (overrides the loop's --concurrency) (default: the loop's, settings 1) |
| `--shadow-concurrency` | `SHADOW_CONCURRENCY` |  | shadow reviews that may run at once, >= 1 (the shadow seat's own value: the loop's --concurrency does not reach it) (default: the plugin setting, else 1) |
| `--triage-concurrency` | `TRIAGE_CONCURRENCY` |  | issue triages that may run at once, >= 1 (the triage seat's own value: the loop's --concurrency does not reach it) (default: the plugin setting, else 1) |
| `--reviewer-turn-budget` | `REVIEWER_TURN_BUDGET` |  | the reviewer seat's own turn budget in seconds (overrides the loop's --turn-budget) |
| `--fixer-turn-budget` | `FIXER_TURN_BUDGET` |  | the fixer seat's own turn budget in seconds (overrides the loop's --turn-budget) |
| `--reviewer-daily-tokens` | `REVIEWER_DAILY_TOKENS` |  | most tokens (in + out) the reviewer may spend per day on this loop; once spent, the next turn waits for midnight (0 = none) (default: the plugin setting) |
| `--fixer-daily-tokens` | `FIXER_DAILY_TOKENS` |  | most tokens the fixer (and issue fixes) may spend per day on this loop (0 = none) (default: the plugin setting) |
| `--shadow-daily-tokens` | `SHADOW_DAILY_TOKENS` |  | most tokens shadow reviews may spend per day on this loop; once spent, the next waits for midnight (0 = none) (default: the plugin setting) |
| `--reviewer-max-steps` | `REVIEWER_MAX_STEPS` |  | agent steps one reviewer turn may take, 8-200 (0 = default 60) (default: the plugin setting) |
| `--fixer-max-steps` | `FIXER_MAX_STEPS` |  | agent steps one fixer or issue-fix turn may take, 8-200 (0 = default 80) (default: the plugin setting) |
| `--base` | `BASE` | `main` | the branch PRs target; only PRs against it are reviewed |
| `--clone` | `CLONE` |  | local clone the runs may use |
| `--root` | `ROOT` (repeatable) |  | a directory reviews may clean (repeatable) |
| `--state-dir` | `STATE_DIR` |  | where this loop keeps its state files (default: ~/.hermes/state/diaktoros/<id>; ~/.hermes/state/review-loops/<id> is only a leftover until `migrate` moves it) |
| `--token` | `TOKEN` (repeatable) |  | login=/path/to/pat, or login=hermes when Hermes keeps it (`token --save`) (repeatable) |
| `--app` | `LOGIN=APP_ID:KEY` (repeatable) |  | a GitHub App identity instead of a PAT, for a seat, the reader, the adjudicator or the hook admin (--admin-token): <app-slug>[bot]=APP_ID:/abs/path/to/key.pem (repeatable; the key stays on the host, mode 0600) |
| `--read-token` | `READ_TOKEN` |  | required: login whose token reads GitHub — its own account, never a seat or the adjudicator login (the four-identity rule) |
| `--skill` | `SKILL` |  | skill the seats are told to load. A plugin-provided skill is qualified, e.g. diaktoros:review-loop |
| `--adjudicator-route` | `ADJUDICATOR_ROUTE` |  | route name for the adjudicator (e.g. <id>-breach): setting it turns adjudication on when the verdict cap is spent |
| `--adjudicator-login` | `ADJUDICATOR_LOGIN` |  | optional fourth GitHub account the ruling is also posted as (needs --adjudicator-route and its own --token LOGIN=/path) |
| `--adjudicator-profile` | `ADJUDICATOR_PROFILE` |  | Hermes profile for the adjudicator (default: the plugin setting, else the launch profile) |
| `--observer-route` | `OBSERVER_ROUTE` |  | route name for the read-only observer feed (default: <id>-observe) |
| `--observer-profile` | `OBSERVER_PROFILE` |  | Hermes profile the observer feed belongs to (its chat) — naming one switches the feed on |
| `--observer-deliver` | `OBSERVER_DELIVER` | `telegram` | where the gateway delivers the feed (telegram, discord, ...); the feed never wakes an agent |
| `--observer-events` | `OBSERVER_EVENTS` |  | comma-separated transitions to send, from opened,handoff,verdict,approved,escalation,ruling,stall,closed,triaged,fixing,fixed,failed,held,conflict,ci_failed,updated,main_red,stale_approval,human_paths,ready_set,protection,ci_declined,main_flaked,granted,retargeted,shadow,config_refused,config_loaded (default: all) |
| `--observer-digest-min` | `OBSERVER_DIGEST_MIN` |  | batch the feed into one message per this many minutes (0 = one notice per transition) |
| `--observer-weekly-report` | `OBSERVER_WEEKLY_REPORT` |  | send the week's report to the feed once a week, at a weekday and UTC time like 'mon 09:00' (default: none) |
| `--observer-urgent-route` | `OBSERVER_URGENT_ROUTE` |  | second route for urgent notices (failed, held, escalation, ruling, stall, conflict, uncertain); routine ones keep the main feed |
| `--observer-urgent-profile` | `OBSERVER_URGENT_PROFILE` |  | profile for the urgent route (default: the observer profile) |
| `--observer-urgent-deliver` | `OBSERVER_URGENT_DELIVER` |  | where the gateway delivers urgent notices (default: the feed's) |
| `--host-notice-route` | `HOST_NOTICE_ROUTE` |  | host-wide route for a refused loop config no loop can report (#3132; written with the loop's --host; blank: none) |
| `--host-notice-deliver` | `HOST_NOTICE_DELIVER` |  | where the gateway delivers host notices (default: telegram) |
| `--host` | `HOST` |  | your gateway webhook origin (required unless set in plugin settings) |
| `--grace-min` | `GRACE_MIN` | `35` | minutes a PR may sit quiet before the watchdog reports a stall |
| `--ttl-min` | `TTL_MIN` | `45` | how long a run may hold its seat slot |
| `--inflight-ttl-min` | `INFLIGHT_TTL_MIN` | `10` | how long an in-flight mark blocks a second run at the same head |
| `--reply-settle-seconds` | `N` | `120` | seconds a fix turn a maintainer's reply woke waits before it starts, 0-3600, 0 = at once (default: the plugin setting, else 120) |
| `--review-only-update` | `on` \| `off` |  | push a clean merge of the base into a review-only author's PR branch (same repository only; off by default; turning it on needs --acknowledge-branch-push) |
| `--acknowledge-branch-push` |  |  | accept that the host pushes to a branch the loop does not own; required to turn --review-only-update on |
| `--review-after-ci` | `on` \| `off` |  | start each review after the head's checks finish (up to an hour) (default off) |
| `--fix-ci` | `on` \| `off` |  | hand a failed required check on a fixer's PR to the fixer, one turn per head; needs unattended fixer pushes (default off) |
| `--ci-webhook` | `on` \| `off` |  | act on a finished CI run when GitHub reports it: the fixer's hook also carries check_suite (default off) |
| `--comment-webhook` | `on` \| `off` |  | wake the issue fixer on a maintainer's issue reply when GitHub reports it: the triage hook also carries issue_comment (default off) |
| `--protection-webhook` | `on` \| `off` |  | re-check the base's protection when its rules change: the reviewer's hook also carries branch_protection_rule and repository_ruleset (default off) |
| `--fixer-scope-lock` | `on` \| `off` |  | hold a fix round that changes files its findings do not name for a maintainer; needs unattended fixer pushes (default off) |
| `--bounce-before-review` | `on` \| `off` |  | send a fixer head back to the fixer before its review when the PR changes code but no test or a finding is marked not fixed (on by default); needs unattended fixer pushes (default on) |
| `--adjudicator-approves` | `on` \| `off` |  | on an ACCEPT ruling with green checks, approve as the adjudicator login and dismiss the change request it overruled (default off) |
| `--adjudicator-file-issues` | `on` \| `off` |  | file the findings a ruling lets through as issues, by the reader, labelled adjudicator-found (default off) |
| `--adjudicator-ruled-round` | `on` \| `off` |  | grant one more fixer round on an unfinished-work REJECT, from the ruling's must-do list, once per PR (default on) |
| `--change-proof` | `on` \| `off` |  | run each reviewed head's changed tests on its merge base and at the head, and show the reviewer (default off) |
| `--main-flake-rerun` | `on` \| `off` |  | rerun main's failed CI jobs once when they look like a flake, before a red-main notice (default off) |
| `--pr-infra-rerun` | `on` \| `off` |  | rerun a PR's jobs red before any test ran, once a head (default on) |
| `--update-behind` | `on` \| `off` |  | merge the base into a loop PR that fell behind, keeping its approval when the merge touches nothing the PR changed (default off) |
| `--review-only-rerequest-grants` | `on` \| `off` |  | a maintainer's GitHub re-request of the reviewer at a review-only PR's cap grants one more verdict, as `review --another-round` does (default off) |
| `--kind-labels` | `on` \| `off` |  | each review names the kind of change, and the host adds its label when the pull request has none (never removes one) (default off) |
| `--attribution` | `on` \| `off` |  | sign what the loop posts with 'Automated by Diaktoros' (default on) |
| `--review-only-cap` | `N` |  | verdicts the reviewer gives one review-only PR before it waits for `review --another-round`, 1-1000 (default: the plugin setting, else the review cap) |
| `--ci-fix-cap` | `N` |  | CI-fix turns per PR before a red head waits for you, 1-10 (default: the plugin setting, else 3) |
| `--finding-fix-cap` | `N` |  | fixes a finding may stay open through before the adjudicator rules on what is left, 0-20, 0 = off (default: the plugin setting, else 2) |
| `--change-proof-max` | `N` |  | changed tests the change proof runs per head, 1-50 (default: the plugin setting, else 20) |
| `--provider-breaker-failures` | `N` |  | turns in a row killed by a provider error before the account waits, 0-20, 0 = off (default: the plugin setting, else 3) |
| `--review-only-daily` | `N` |  | reviewer turns a day on review-only PRs, 1-1000 (default: the plugin setting, else no cap) |
| `--review-only` | `REVIEW_ONLY` (repeatable) |  | a GitHub login whose PRs the reviewer reviews but the fixer never touches (repeat it, or comma-separated) (default: the plugin setting) |
| `--maintainer` | `MAINTAINER` (repeatable) |  | a GitHub login trusted to direct the loop, triage on or off: its comments reach the seats and its re-request starts a fresh review (repeat it, or comma-separated) (default: the plugin setting) |
| `--operator-agent` | `OPERATOR_AGENT` (repeatable) |  | a GitHub login of an agent that posts as the operator's own account; its comments reach the seats as maintainer data, labelled operator agent (repeat it, or comma-separated) (default: the plugin setting) |
| `--required-check` | `REQUIRED_CHECK` (repeatable) |  | a check run or status context that gates an approval, exactly as GitHub names it (repeat it; none = every check gates) (default: the plugin setting) |
| `--ci-setup-step` | `NAME` (repeatable) |  | a workflow step, named exactly as GitHub shows it, that counts as setup: a PR job that failed there before any test ran is infrastructure, rerun once (#670); a step not listed is a test step, whatever its name (repeat it) (default: the plugin setting, else none) |
| `--release-signer` | `NAME` (repeatable) |  | an agent that signs its pull requests' descriptions with a line of its own, `— NAME` or `--NAME`: `release` counts the pull requests of an account several agents share by who signed them (#3488) (repeat it) (default: the plugin setting, else none) |
| `--release-code` | `GLOB` (repeatable) |  | a glob naming the repository's production code, such as 'src/*' (`*` crosses `/`): `release` counts the lines added and removed in the files it matches (#3488) (repeat it) (default: the plugin setting, else none) |
| `--shadow-profile` | `SHADOW_PROFILE` |  | the Hermes profile shadow reviews run as: a second reviewer model whose verdicts are recorded, never posted (default: the plugin setting, else none) |
| `--shadow-every` | `SHADOW_EVERY` |  | shadow one in this many reviewer turns, 1-1000 (default: the plugin setting, else 5) |
| `--shadow-escalate` | `on` \| `off` |  | on: a PR is not ready to merge while its shadow review is running, or after it requested changes; needs --shadow-every 1 or a --shadow-always-path (default: the plugin setting, else off) |
| `--shadow-file-issues` | `on` \| `off` |  | on: the issues a shadow review asks to file are filed by the reader once the real review exists and did not file them, labelled shadow-found, up to --shadow-issues-daily a day (default: the plugin setting, else off) |
| `--shadow-issues-daily` | `N` |  | most shadow-found issues filed per rolling 24 hours, 0-1000; 0 = no cap (default: the plugin setting, else 25) |
| `--shadow-always-path` | `GLOB` (repeatable) |  | a glob for paths whose change always gets a shadow review, whatever --shadow-every says (repeat it; '*' also matches '/') (default: the plugin setting) |
| `--shadow-never-path` | `GLOB` (repeatable) |  | a glob for paths a PR may change without a shadow review: one that changes only these gets none (repeat it; an always path wins) (default: the plugin setting) |
| `--human-path` | `HUMAN_PATH` (repeatable) |  | a glob pattern for paths only a human may approve: the loop's approval of a diff touching one is left to a person (repeat it; none = no path reserved) (default: the plugin setting) |
| `--generated` | `PATH[,PATH]=COMMAND` (repeatable) |  | generated files the host regenerates when a PR's only merge conflicts are in them: PATH[,PATH...]=COMMAND, run in the sandbox on the merged tree (repeat it; none = off) (default: the plugin setting) |
| `--ci-covers` | `CHECK=COVERS` (repeatable) |  | what a CI check covers, told to the reviewer: CHECK=COVERS, e.g. 'tests (3.14)=full unit suite and harness' (repeat it; none = the reviewer is told nothing) (default: the plugin setting) |
| `--price` | `MODEL=IN/CACHED/OUT` (repeatable) |  | what a model costs, for stats' cost estimate (#1790): MODEL=INPUT/CACHED/OUTPUT in US dollars per million tokens, the model as stats names it, e.g. 'deepseek-flash=0.14/0.014/0.28'; a subscription model is MODEL=subscription, or MODEL=subscription:INPUT/CACHED/OUTPUT with its API list prices for an API-equivalent figure (#2241) (repeat it; none = every model unpriced) (default: the plugin setting) |
| `--ingress` | `repo-hooks` \| `app-webhook` \| `sweep` |  | where events arrive: repo-hooks (the default: per-loop repo hooks), app-webhook (a GitHub App's own webhook, --ingress-app; the loop then needs no repo hooks), or sweep (the watchdog's sweep delivers pull requests itself: no repo hooks and nothing GitHub has to reach; the loop needs the watchdog job) |
| `--ingress-app` | `INGRESS_APP` |  | with --ingress app-webhook: the bot login of the GitHub App whose webhook delivers (mapped with --app) |
| `--merge-check` | `auto` \| `on` \| `off` |  | post the diaktoros/review merge check: auto (on when the reviewer is a GitHub App), on (a PAT loop gets a commit status) or off |
| `--fixer-check` | `FIXER_CHECK` |  | one command the fixer runs before every push or issue-fix PR, besides its touched tests (chain several with &&; '' for none) (default: the plugin setting) |
| `--turn-budget` | `TURN_BUDGET` | `900` | seconds one isolated seat turn may run, build and tests included (default 900; the sandbox is killed past it) |
| `--fix-daily-turns` | `FIX_DAILY_TURNS` |  | issue-fix turns per day: refused here, a new loop has no triage block; set it with `triage --enable ... --fix-daily-turns N` (0 = ignore) |
| `--hooks` |  |  | create the GitHub hooks too, paused until `arm` |
| `--arm` |  |  | with --hooks: create them armed (live at once) instead of paused (one of `--arm`, `--held-as`, `--held`) |
| `--held-as` | `ID` |  | --held, under an id: `arm --held-as ID` then starts this install and no other. `setup --held-as` passes this (one of `--arm`, `--held-as`, `--held`) |
| `--held` |  |  | install the loop held: on --ingress sweep it is paused until `arm` (it is armed at install otherwise). Repo hooks are created paused already. `setup` passes this (one of `--arm`, `--held-as`, `--held`) |
| `--admin-token` | `ADMIN_TOKEN` |  | login whose credential can create hooks: a token with admin:repo_hook or repo, or a GitHub App with Webhooks: Read and write |
| `--schedule` | `SCHEDULE` |  | e.g. 15m — install the watchdog cron job |
| `--watchdog-deliver` | `WATCHDOG_DELIVER` | `local` | cron delivery target for watchdog alerts |
| `--dry-run` |  |  | print the seat mapping and what would be written, write nothing |
<!-- /flags -->

### set

<!-- usage:set -->
Change a loop's settings in place.

```
usage: hermes dk set [options]
```
<!-- /usage -->

It uses the same checks `init` uses. Only the flags you pass change; everything else stays as it is.

```bash
hermes dk set --loop "<loop-id>" --cap 4
hermes dk set --loop "<loop-id>" --read-token "<reader-login>" --token "<reader-login>=<absolute-reader-token-file>"
hermes dk set --loop "<loop-id>" --observer-events opened,verdict,approved,escalation,ruling
```

`--host` updates the loop config; run [`apply`](#apply) afterwards to reconcile the installed route
and hook origins. Turning `--merge-check` off prints the warning described under
[`apply`](#apply) about a ruleset [`protect`](#protect) wrote; `set` does not read the ruleset,
`doctor` and `protect` do.

`set` never changes the reviewer/fixer profile or login. That comes from the settings form
through [`apply`](#apply), so one place decides seat identity. Concurrency above 1 needs a
`--clone`, because each parallel run gets its own copy, unless the isolated worker's runtime file
exists. Without either it is refused, exactly as at `init`.

**Write and validation limits.** There is no `set --dry-run`. A cap-only/numeric update does
not rerun every profile/credential preflight; the handler normalizes the result and selectively
checks changed reader/adjudicator credentials and observer destinations. `--token` cannot
rotate a working-seat credential, or the current reader's without naming that reader with
`--read-token`.
An empty adjudicator login removes only PR-comment attribution (and that login's token mapping, as
`--adjudicator off` does); it does not disable adjudication.
Moving the reader or the adjudicator's login (or remapping its credential) is refused while that
identity has a run in flight, exactly as [`identity`](#identity) refuses it: any run of the loop
for the reader (shadows included), an adjudicator run for the adjudicator. `--adjudicator off`
drops the adjudicator's login, so it counts as moving that login (even alongside
`--adjudicator-login` naming the same one). The check runs before
anything is written, so a refused `set` changes nothing, `--adjudicator off`/`--adjudicator-profile`
included. Other settings are not held up. A write that fails after the adjudication change is
written (an observer or App route, say) exits 2 and says the adjudication change stays written;
check `status` before running `set` again, since a route written before the failure may stay too.
Blank clone/base strings are ignored, not deletion requests. Seat concurrency/budget flags
pin overrides; changing the loop default afterwards does not remove those pins.
Observer destination/host changes refuse unsettled notices; see [Observer](observer.md).
Do not combine observer-disable with new observer fields or mute/unmute together: the parser
accepts these combinations, and the handler applies flags in order (unmute wins over mute).

<!-- flags:set -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` |  | loop id (its config file name; `list` shows them); required unless only --host-notice-* flags are given |
| `--if-config` | `SHA256` |  | change the loop only if its config file is exactly the one with this SHA-256, else refuse. `hermes dk start` passes this |
| `--concurrency` | `CONCURRENCY` |  | default PRs per seat at once (1 = serialized; above 1 needs a clone unless the isolated worker's runtime file exists, since each run gets its own) |
| `--cap` | `CAP` |  | verdicts allowed before adjudication |
| `--clone` | `CLONE` |  | local clone the runs isolate from |
| `--base` | `BASE` |  | base branch the loop watches |
| `--grace-min` | `GRACE_MIN` |  | quiet minutes before the watchdog speaks |
| `--marker-grace-min` | `MARKER_GRACE_MIN` |  | minutes an adjudication may sit claimed with no live run before the watchdog reports it |
| `--ttl-min` | `TTL_MIN` |  | how long a run may hold its slot |
| `--inflight-ttl-min` | `INFLIGHT_TTL_MIN` |  | minutes an in-flight mark blocks a second run at the same head |
| `--turn-budget` | `TURN_BUDGET` |  | seconds one isolated seat turn may run (loop default) |
| `--reply-settle-seconds` | `N` |  | seconds a fix turn a maintainer's reply woke waits first (0 = at once) |
| `--attribution` | `on` \| `off` |  | sign what the loop posts ('Automated by Diaktoros'); off stops it |
| `--review-only-update` | `on` \| `off` |  | push a clean merge of the base into a review-only author's PR branch (same repository only); off stops it; turning it on needs --acknowledge-branch-push |
| `--review-after-ci` | `on` \| `off` |  | start each review after the head's checks finish (up to an hour); off starts it at once |
| `--fix-ci` | `on` \| `off` |  | hand a failed required check on a fixer's PR to the fixer (needs unattended fixer pushes); off stops it |
| `--ci-webhook` | `on` \| `off` |  | act on a finished CI run when GitHub reports it, not at the next sweep (then `apply --hooks` adds check_suite to the fixer's hook); off stops it |
| `--comment-webhook` | `on` \| `off` |  | wake the issue fixer on a maintainer's issue reply when GitHub reports it, not at the next sweep (then `apply --hooks` adds issue_comment to the triage hook); off stops it |
| `--protection-webhook` | `on` \| `off` |  | re-check the base's protection when its rules change, not only at `doctor` (then `apply --hooks` adds branch_protection_rule and repository_ruleset to the reviewer's hook); off stops it |
| `--fixer-scope-lock` | `on` \| `off` |  | hold a fix round that changes files its findings do not name (other than their tests and docs) for a maintainer; off stops it; needs unattended fixer pushes |
| `--bounce-before-review` | `on` \| `off` |  | send an untested or unfinished fixer head back before its review; needs unattended fixer pushes |
| `--adjudicator-approves` | `on` \| `off` |  | on an ACCEPT ruling with green checks, approve as the adjudicator login and dismiss the change request it overruled; off stops it; needs the adjudicator comment login |
| `--adjudicator-file-issues` | `on` \| `off` |  | file the findings a ruling lets through as issues, by the reader, labelled adjudicator-found; off stops it |
| `--adjudicator-ruled-round` | `on` \| `off` |  | an unfinished-work REJECT gets one ruled fix round; off stops it |
| `--change-proof` | `on` \| `off` |  | run each reviewed head's changed tests on its merge base and at the head, and show the reviewer; off stops it |
| `--main-flake-rerun` | `on` \| `off` |  | rerun main's failed CI jobs once when they look like a flake, before a red-main notice; off stops it |
| `--pr-infra-rerun` | `on` \| `off` |  | rerun a PR's jobs red before any test ran, once a head |
| `--update-behind` | `on` \| `off` |  | merge the base into a loop PR that fell behind, keeping its approval when the merge touches nothing the PR changed; needs unattended fixer pushes; off stops it |
| `--review-only-rerequest-grants` | `on` \| `off` |  | a maintainer's GitHub re-request of the reviewer at a review-only PR's cap grants one more verdict, as `review --another-round` does; off leaves only `--another-round` |
| `--kind-labels` | `on` \| `off` |  | each review names the kind of change, and the host adds its label when the pull request has none (never removes one); off leaves labels to people |
| `--acknowledge-branch-push` |  |  | accept that the host pushes to a branch the loop does not own; required to turn --review-only-update on |
| `--review-only-cap` | `N` |  | verdicts the reviewer gives one review-only PR before it waits for `review --another-round`, 1-1000; 0 = the review cap |
| `--ci-fix-cap` | `N` |  | CI-fix turns per PR before a red head waits for you, 1-10; 0 = the default (3) |
| `--finding-fix-cap` | `N` |  | fixes a finding may stay open through before the adjudicator rules on what is left, 0-20; 0 = off, '' = the default (2) |
| `--change-proof-max` | `N` |  | changed tests the change proof runs per head, 1-50; 0 = the default (20) |
| `--provider-breaker-failures` | `N` |  | turns in a row killed by a provider error before the account waits, 0-20; 0 = off, '' = the default (3) |
| `--review-only-daily` | `N` |  | reviewer turns a day on review-only PRs, 1-1000; 0 = no cap |
| `--review-only` | `REVIEW_ONLY` (repeatable) |  | a GitHub login whose PRs the reviewer reviews but the fixer never touches (repeat it, or comma-separated); replaces the list (one of `--review-only`, `--no-review-only`) |
| `--no-review-only` |  |  | clear the review-only list (one of `--review-only`, `--no-review-only`) |
| `--maintainer` | `MAINTAINER` (repeatable) |  | a GitHub login trusted to direct the loop, triage on or off: its comments reach the seats and its re-request starts a fresh review (repeat it, or comma-separated); replaces the list (one of `--maintainer`, `--no-maintainers`) |
| `--no-maintainers` |  |  | clear the maintainers list (the operator's own logins still count) (one of `--maintainer`, `--no-maintainers`) |
| `--operator-agent` | `OPERATOR_AGENT` (repeatable) |  | a GitHub login of an agent that posts as the operator's own account; its comments reach the seats as maintainer data, labelled operator agent (repeat it, or comma-separated); replaces the list (one of `--operator-agent`, `--no-operator-agents`) |
| `--no-operator-agents` |  |  | clear the operator-agents list (one of `--operator-agent`, `--no-operator-agents`) |
| `--waive-toolchain` | `RUNTIME` (repeatable) |  | a runtime the repository needs that this loop reviews by reading instead (rust, node or go; repeat it); replaces the list (one of `--waive-toolchain`, `--no-waived-toolchains`) |
| `--no-waived-toolchains` |  |  | clear the waived-toolchains list (one of `--waive-toolchain`, `--no-waived-toolchains`) |
| `--required-check` | `REQUIRED_CHECK` (repeatable) |  | a check run or status context that gates an approval, exactly as GitHub names it (repeat it; none = every check gates); replaces the list (one of `--required-check`, `--no-required-checks`) |
| `--no-required-checks` |  |  | clear the list: every check gates again (one of `--required-check`, `--no-required-checks`) |
| `--ci-setup-step` | `NAME` (repeatable) |  | a workflow step, named exactly as GitHub shows it, that counts as setup: a PR job that failed there before any test ran is infrastructure, rerun once (#670); a step not listed is a test step, whatever its name (repeat it); replaces the list (one of `--ci-setup-step`, `--no-ci-setup-steps`) |
| `--no-ci-setup-steps` |  |  | clear the list: only GitHub's own steps and the checkout, setup-* and cache actions count as setup (one of `--ci-setup-step`, `--no-ci-setup-steps`) |
| `--release-signer` | `NAME` (repeatable) |  | an agent that signs its pull requests' descriptions with a line of its own, `— NAME` or `--NAME`: `release` counts the pull requests of an account several agents share by who signed them (#3488) (repeat it); replaces the list (one of `--release-signer`, `--no-release-signers`) |
| `--no-release-signers` |  |  | clear the list: `release` reads no signature (one of `--release-signer`, `--no-release-signers`) |
| `--release-code` | `GLOB` (repeatable) |  | a glob naming the repository's production code, such as 'src/*' (`*` crosses `/`): `release` counts the lines added and removed in the files it matches (#3488) (repeat it); replaces the list (one of `--release-code`, `--no-release-code`) |
| `--no-release-code` |  |  | clear the list: `release` counts no lines (one of `--release-code`, `--no-release-code`) |
| `--shadow-profile` | `SHADOW_PROFILE` |  | the Hermes profile shadow reviews run as: a second reviewer model whose verdicts are recorded, never posted; 'off' turns them off (one of `--shadow-profile`, `--no-shadow`) |
| `--no-shadow` |  |  | turn shadow reviews off (one of `--shadow-profile`, `--no-shadow`) |
| `--shadow-every` | `SHADOW_EVERY` |  | shadow one in this many reviewer turns, 1-1000 (needs a shadow profile) |
| `--shadow-escalate` | `on` \| `off` |  | on: a PR is not ready to merge while its shadow review is running, or after it requested changes; needs --shadow-every 1 or a --shadow-always-path |
| `--shadow-file-issues` | `on` \| `off` |  | on: the issues a shadow review asks to file are filed by the reader once the real review exists and did not file them, labelled shadow-found, up to --shadow-issues-daily a day; needs a shadow profile |
| `--shadow-issues-daily` | `N` |  | most shadow-found issues filed per rolling 24 hours, 0-1000; 0 = no cap (default 25); needs a shadow profile |
| `--shadow-always-path` | `GLOB` (repeatable) |  | a glob for paths whose change always gets a shadow review, whatever --shadow-every says (repeat it; '*' also matches '/'); replaces the list; needs a shadow profile (one of `--shadow-always-path`, `--no-shadow-always-paths`) |
| `--no-shadow-always-paths` |  |  | clear the list: no path always gets a shadow review (one of `--shadow-always-path`, `--no-shadow-always-paths`) |
| `--shadow-never-path` | `GLOB` (repeatable) |  | a glob for paths a PR may change without a shadow review: one that changes only these gets none (repeat it; an always path wins); replaces the list; needs a shadow profile (one of `--shadow-never-path`, `--no-shadow-never-paths`) |
| `--no-shadow-never-paths` |  |  | clear the list: every PR may be sampled for a shadow review (one of `--shadow-never-path`, `--no-shadow-never-paths`) |
| `--human-path` | `HUMAN_PATH` (repeatable) |  | a glob pattern for paths only a human may approve (repeat it); replaces the list (one of `--human-path`, `--no-human-paths`) |
| `--no-human-paths` |  |  | clear the list: no path is reserved for a human (one of `--human-path`, `--no-human-paths`) |
| `--ci-covers` | `CHECK=COVERS` (repeatable) |  | what a CI check covers, told to the reviewer: CHECK=COVERS, e.g. 'tests (3.14)=full unit suite and harness' (repeat it); replaces the map (one of `--ci-covers`, `--no-ci-coverage`) |
| `--no-ci-coverage` |  |  | clear the map: the reviewer is told nothing about what a check covers (one of `--ci-covers`, `--no-ci-coverage`) |
| `--price` | `MODEL=IN/CACHED/OUT` (repeatable) |  | what a model costs, for stats' cost estimate (#1790): MODEL=INPUT/CACHED/OUTPUT in US dollars per million tokens, the model as stats names it, e.g. 'deepseek-flash=0.14/0.014/0.28'; a subscription model is MODEL=subscription, or MODEL=subscription:INPUT/CACHED/OUTPUT with its API list prices for an API-equivalent figure (#2241) (repeat it); replaces the table (one of `--price`, `--no-prices`) |
| `--no-prices` |  |  | clear the table: every model unpriced (one of `--price`, `--no-prices`) |
| `--generated` | `PATH[,PATH]=COMMAND` (repeatable) |  | generated files the host regenerates when a PR's only merge conflicts are in them: PATH[,PATH...]=COMMAND, run in the sandbox (repeat it); replaces the list (one of `--generated`, `--no-generated`) |
| `--no-generated` |  |  | clear the list: the conflict shortcut is off (one of `--generated`, `--no-generated`) |
| `--ingress` | `repo-hooks` \| `app-webhook` \| `sweep` |  | where events arrive: repo-hooks (the default: per-loop repo hooks), app-webhook (a GitHub App's own webhook, --ingress-app; the loop then needs no repo hooks), or sweep (the watchdog's sweep delivers pull requests itself: no repo hooks and nothing GitHub has to reach; the loop needs the watchdog job) |
| `--ingress-app` | `INGRESS_APP` |  | with --ingress app-webhook: the bot login of the GitHub App whose webhook delivers (mapped with --app) |
| `--merge-check` | `auto` \| `on` \| `off` |  | post the diaktoros/review merge check: auto (on when the reviewer is a GitHub App), on (a PAT loop gets a commit status) or off |
| `--fixer-check` | `FIXER_CHECK` |  | one command the fixer runs before every push or issue-fix PR, besides its touched tests (chain several with &&; '' for none) |
| `--reviewer-concurrency` | `REVIEWER_CONCURRENCY` |  | PRs the reviewer may work at once (overrides the loop's --concurrency) |
| `--fixer-concurrency` | `FIXER_CONCURRENCY` |  | PRs the fixer may work at once (overrides the loop's --concurrency) |
| `--shadow-concurrency` | `SHADOW_CONCURRENCY` |  | shadow reviews that may run at once, >= 1 (the shadow seat's own value: the loop's --concurrency does not reach it) |
| `--triage-concurrency` | `TRIAGE_CONCURRENCY` |  | issue triages that may run at once, >= 1 (the triage seat's own value: the loop's --concurrency does not reach it) |
| `--reviewer-turn-budget` | `REVIEWER_TURN_BUDGET` |  | the reviewer seat's own turn budget in seconds (overrides the loop's --turn-budget) |
| `--fixer-turn-budget` | `FIXER_TURN_BUDGET` |  | the fixer seat's own turn budget in seconds (overrides the loop's --turn-budget) |
| `--shadow-turn-budget` | `SHADOW_TURN_BUDGET` |  | a shadow review's own turn budget in seconds (0 = the loop's) |
| `--reviewer-daily-turns` | `REVIEWER_DAILY_TURNS` |  | most reviewer turns per day on this loop; later ones wait for midnight (0 removes the cap) |
| `--fixer-daily-turns` | `FIXER_DAILY_TURNS` |  | most fixer turns per day on this loop (0 removes the cap) |
| `--shadow-daily-turns` | `SHADOW_DAILY_TURNS` |  | most shadow reviews per day on this loop (0 removes the cap) |
| `--reviewer-daily-tokens` | `REVIEWER_DAILY_TOKENS` |  | most tokens (in + out) the reviewer may spend per day on this loop; once spent, the next turn waits for midnight (0 = none) |
| `--fixer-daily-tokens` | `FIXER_DAILY_TOKENS` |  | most tokens the fixer (and issue fixes) may spend per day on this loop (0 = none) |
| `--shadow-daily-tokens` | `SHADOW_DAILY_TOKENS` |  | most tokens shadow reviews may spend per day on this loop; once spent, the next waits for midnight (0 = none) |
| `--reviewer-max-steps` | `REVIEWER_MAX_STEPS` |  | agent steps one reviewer turn may take, 8-200 (0 = default 60) |
| `--fixer-max-steps` | `FIXER_MAX_STEPS` |  | agent steps one fixer or issue-fix turn may take, 8-200 (0 = default 80) |
| `--shadow-max-steps` | `SHADOW_MAX_STEPS` |  | agent steps one shadow review may take, 8-200 (0 = default 100) |
| `--host` | `HOST` |  | gateway webhook host |
| `--adjudicator-login` | `ADJUDICATOR_LOGIN` |  | optional fourth GitHub account the ruling is also posted as; "" clears it (rulings go to the operator only) |
| `--adjudicator-profile` | `ADJUDICATOR_PROFILE` |  | turn adjudication on: the Hermes profile that rules when the verdict cap is spent; creates the <id>-breach route and its shim |
| `--adjudicator-route` | `ADJUDICATOR_ROUTE` |  | with --adjudicator-profile: the route's name (default: <id>-breach) |
| `--adjudicator` | `off` |  | turn adjudication off: removes the route and the block (breach markers and rulings stay in the ledger) |
| `--read-token` | `READ_TOKEN` |  | the login the gates read GitHub as — its own account, never a seat or the adjudicator login (the four-identity rule); map a new login with --token LOGIN=/path |
| `--token` | `TOKEN` (repeatable) |  | LOGIN=/path/to/pat for the --read-token or --adjudicator-login login, or an extra login such as a hook admin (--admin-token); never a seat, nor the current reader unless --read-token names it (a path, never the token). LOGIN=hermes when Hermes keeps it (`token --save`) |
| `--app` | `LOGIN=APP_ID:KEY` (repeatable) |  | <app-slug>[bot]=APP_ID:/abs/path/to/key.pem: a GitHub App identity instead of a PAT for the --read-token or --adjudicator-login login, or an extra login such as a hook admin (--admin-token); the key stays on the host, mode 0600 |
| `--observer-route` | `OBSERVER_ROUTE` |  | route the observer feed delivers through |
| `--observer-profile` | `OBSERVER_PROFILE` |  | profile that owns the observer destination |
| `--observer-deliver` | `OBSERVER_DELIVER` |  | where the gateway delivers the feed (telegram, discord, ...) |
| `--observer-events` | `OBSERVER_EVENTS` |  | comma-separated transitions to send, from opened,handoff,verdict,approved,escalation,ruling,stall,closed,triaged,fixing,fixed,failed,held,conflict,ci_failed,updated,main_red,stale_approval,human_paths,ready_set,protection,ci_declined,main_flaked,granted,retargeted,shadow,config_refused,config_loaded (blank = all) |
| `--observer-digest-min` | `OBSERVER_DIGEST_MIN` |  | batch the feed into one message per N minutes (0 = per transition) |
| `--observer-weekly-report` | `OBSERVER_WEEKLY_REPORT` |  | the week's report once a week at a weekday and UTC time like 'mon 09:00' (blank = none) |
| `--observer-urgent-route` | `OBSERVER_URGENT_ROUTE` |  | route for urgent notices only (blank = one feed for everything) |
| `--observer-urgent-profile` | `OBSERVER_URGENT_PROFILE` |  | profile that owns the urgent destination (blank = the feed's) |
| `--observer-urgent-deliver` | `OBSERVER_URGENT_DELIVER` |  | where the gateway delivers urgent notices (blank = the feed's) |
| `--observer-mute` |  |  | stop the feed without forgetting it |
| `--observer-unmute` |  |  | resume a muted feed |
| `--observer-disable` |  |  | drop this loop's observer config entirely |
| `--host-notice-route` | `HOST_NOTICE_ROUTE` |  | host-wide route for a refused loop config no loop can report (writes the route; --host gives the gateway, default: the current one's or the only loop's) |
| `--host-notice-deliver` | `HOST_NOTICE_DELIVER` |  | where the gateway delivers host notices (default: telegram) |
| `--host-notice-profile` | `HOST_NOTICE_PROFILE` |  | profile that owns the host notice destination (default: default) |
| `--host-notice-off` |  |  | remove the host notice destination and its route |
<!-- /flags -->

### identity

<!-- usage:identity -->
Move one identity of a loop (a seat, the reader or the adjudicator) to a GitHub App, or back to a PAT.

```
usage: hermes dk identity --loop LOOP --seat {reviewer,fixer,read,adjudicator} [options]
```
<!-- /usage -->

```bash
hermes dk identity --loop "<loop-id>" --seat reviewer --app "acme-reviewer[bot]=12345:/abs/reviewer.pem" --dry-run
hermes dk identity --loop "<loop-id>" --seat reviewer --app "acme-reviewer[bot]=12345:/abs/reviewer.pem"
hermes dk identity --loop "<loop-id>" --seat reviewer --pat "rev-account=/abs/rev.pat"   # back
```

- **The new identity is proven first.** Its key (or PAT) file is checked, then it's resolved
  live on GitHub: an App mints an installation token for the loop's repository, so an App that
  isn't installed there is refused. Nothing is written until that succeeds.
- **The identities stay distinct accounts.** The same checks as `init` and `set` apply: a seat
  can't take another seat's or the reader's login, nor the reader a seat's (the broker would deny
  every write).
- **It's refused while that identity has a turn in flight**, so no run finishes as the old login
  on the new mapping. Triage counts for the reviewer when it labels as the reviewer's login, and
  any run counts for the reader. An `uncertain` run never settles by itself: `retry` settles it.
  Another identity is unaffected. `set --read-token` / `--adjudicator-login` run the same check.
- **A seat's old login stays on the allowlist** (`reviewers`/`fixers`), so open PRs keep the verdicts
  and authorship it earned, and its credential stays mapped. Remove them once no open PR needs
  them.
- **Nothing else moves:** a seat's login isn't part of its route, so routes and hooks are
  unchanged. Moving the reviewer to an App turns the `diaktoros/review` merge check on
  (`merge_check: auto`); the command then suggests [`protect`](#protect), and turning required
  approvals off on the base.

<!-- flags:identity -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` | **required** | loop id |
| `--seat` | `reviewer` \| `fixer` \| `read` \| `adjudicator` | **required** | which identity moves |
| `--app` | `LOGIN=APP_ID:KEY` |  | the App: <app-slug>[bot]=APP_ID:/abs/path/to/key.pem (mode 0600) |
| `--pat` | `LOGIN=PATH` |  | or a person's account: login=/abs/path/to/pat (mode 0600), or login=hermes when Hermes keeps it (`token --save`) |
| `--dry-run` |  |  | prove the identity on GitHub and print the change; write nothing |
<!-- /flags -->

### token

<!-- usage:token -->
List, save or remove the GitHub tokens Hermes keeps for your loops.

```
usage: hermes dk token [options]
```
<!-- /usage -->

```bash
hermes dk token                                  # whose tokens Hermes keeps, and which loops use each
hermes dk token --save rev-account               # asks for the token, and does not show it
hermes dk token --save rev-account --from-file "$HOME/.hermes/keys/rev-account-pat"
hermes dk token --remove rev-account
```

A loop finds each account's token in one of two places: a file of yours, or Hermes. This is
for the second. `start` puts the tokens you type there by itself.

- **To use a kept token, write `hermes` where a command takes a token file:**
  `--token rev-account=hermes` (`init`, `set`, `triage`), `--reviewer-token hermes` (`setup`),
  `identity --pat rev-account=hermes`, or `hermes` in the settings form or the loop file.
- **To move a loop off its token files:** `token --save LOGIN --from-file PATH` for each, then
  `identity --loop ID --seat SEAT --pat LOGIN=hermes`. Your files are left as they are: delete
  them when the loop no longer names them (`show`).
- **GitHub is asked whose token it is before it is saved,** and one that is not LOGIN's is refused.
- **`--save` replaces the one kept for that account,** and running loops use the new one from their
  next turn. Rotating a token is one command.
- **`--remove` is refused while a loop uses it.** It deletes Hermes's copy only: revoke the token on
  GitHub too.
- **Where it is:** Hermes writes it to `$HERMES_HOME/.env`, mode 0600, as `DIAKTOROS_GITHUB_TOKENS`,
  a JSON object of login to token. The plugin never opens that file: it saves through Hermes's
  plugin API and reads through Hermes's `get_secret`. For a push or a merge of the base, git
  reads the token from a private temporary file, deleted when that git work ends
  ([Security](security.md)). A backup does not hold it.

<!-- flags:token -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--save` | `LOGIN` |  | have Hermes keep LOGIN's token, asked for and not shown; replaces the one it keeps. A loop uses it as LOGIN=hermes (one of `--save`, `--remove`) |
| `--remove` | `LOGIN` |  | have Hermes delete LOGIN's token; refused while a loop uses it (one of `--save`, `--remove`) |
| `--from-file` | `PATH` |  | with --save: take the token from this file instead of asking. The file is left as it is |
<!-- /flags -->

### apply

<!-- usage:apply -->
Push the plugin settings onto a loop.

```
usage: hermes dk apply --loop LOOP [options]
```
<!-- /usage -->

It shows the difference first, then rewrites the
loop config and any route whose profile, prompt or event no longer matches. A form that changed
never touches a running loop until you run `apply` for it.

With `--no-form` the form is left out: the loop config stays as it is, and only the routes (and,
with `--hooks`, the repository's hooks) are made what it says. Use it after `set --host` when the
form still names another address, which a plain `apply` would put back. The wizard's webhooks step
always uses it.

It never moves a seat off a GitHub App identity on its own. If the loop's reviewer, fixer or
adjudicator is an App (moved there with [`identity`](#identity)) and the form still names
another login for it, `apply` refuses and says so: fix the form, or pass `--identity-from-form`.

As with `identity --pat`'s old login, `--identity-from-form` leaves the App's `apps` entry and
its login on the allowlist in place (open PRs keep their verdicts and authorship), and `apply`
says so; `doctor` still checks that App's key until you remove them. `apply` reports this only
once the config is written (a refusal or a rolled-back write reports nothing); `--dry-run` says
what *would* happen.

A reviewer moved off its App to a PAT also turns `merge_check: auto` off, so the
`diaktoros/review` check stops being posted. Whatever `merge_check` was before or is after (a
ruleset survives `set --merge-check off`, so turning the check on again meets it), a ruleset
`protect` wrote while the reviewer was an App is pinned to that App's id. Neither the PAT
reviewer's commit status nor another App's check run satisfies that pin: every PR stays blocked
until the ruleset changes. For every reviewer move off an App, `apply` says so, says whether
and how the check is now posted, and names the two ways out:

- delete the ruleset: `hermes dk protect --loop ID --admin-token LOGIN --remove`, or
- keep the check: `hermes dk set --loop ID --merge-check on` (if it is off), then rewrite the
  ruleset with `hermes dk protect --loop ID --admin-token LOGIN`. If the reviewer moved to another
  App, the rewritten ruleset is pinned to that App. If it moved to a PAT, the rewritten ruleset
  has no App pin and accepts `diaktoros/review` from any source, because a commit status cannot
  be pinned. Anyone with write access can then post a green status of that name.

A move to another login of the same App id prints no pin note: the pin still matches.

Any `apply` or `set` that stops the check being posted (`merge_check` set to `off`, or `auto`
once the reviewer is no App), with or without a seat move, prints that the check is now off and
names the setting as it is. A ruleset `protect` wrote still requires the check and
blocks every PR until you turn posting back on (`hermes dk set --loop ID --merge-check on`) or
remove the ruleset (`hermes dk protect --loop ID --remove`). A move off an App prints the pin
note above instead, which names the same two ways out.

`apply` itself never edits the ruleset, because that needs an admin token. `doctor` reports a
pin the reviewer cannot meet.

```bash
hermes dk apply --loop "<loop-id>" --dry-run
hermes dk apply --loop "<loop-id>"
```

Use `--recreate-routes` when `doctor` says a route is missing and `doctor --repair` cannot restore
it.

If a seat is in the middle of a turn, rebinding its profile or login is refused until the turn
ends, unless you pass `--while-busy`.

**Reconciliation and caveats.** A plain apply may fix an owned hook URL's trailing slash even
without `--hooks`. A dry run may read hook listings but makes no requested write, and it previews
before the live busy-seat check, so it is not proof a busy rebind will run. Route and hook
rebinds are read back and rolled back on failure; installed gate shims and explicitly requested
route recreation have separate lifecycles, so inspect partial-failure output. Missing routes
require intent repair or explicit recreation; apply never silently invents them.

<!-- flags:apply -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` | **required** | loop id (its config file name; `list` shows them) |
| `--dry-run` |  |  | show the diff without writing it |
| `--no-form` |  |  | leave the settings form out: make the routes (and, with --hooks, the repo hooks) what the loop's own config says, after a `set` |
| `--identity-from-form` |  |  | move a seat off its GitHub App identity to the login the settings form names (refused otherwise: `identity` moves seats deliberately) |
| `--while-busy` |  |  | rebind a seat's profile/login even while a run is in flight (that run keeps the identity it started with) |
| `--admin-token` | `ADMIN_TOKEN` |  | login whose credential can write the repo's hooks (a token with admin:repo_hook or repo, or a GitHub App with Webhooks: Read and write), for the hook moves and re-keys apply makes (default: the reader) |
| `--recreate-routes` |  |  | write this loop's routes the registry lost, from the loop config, with a new secret, and re-key the repo hooks that point at them (when no intent record can restore them) |
| `--hooks` |  |  | make every repo hook this loop's routes need (reviewer, fixer, and triage's issues hook when triage is on) what they need: create a missing one (paused until arm), repoint one at the route's exact URL, add its gate's event (hook write access, see --admin-token) |
| `--watchdog-shim` |  |  | rewrite the cron shim the watchdog job runs, pinned to this plugin's watchdog |
<!-- /flags -->

### fixer-push

<!-- usage:fixer-push -->
Explicit per-repository unattended fixer push policy.

```
usage: hermes dk fixer-push --loop LOOP (--enable | --disable) [options]
```
<!-- /usage -->

```bash
hermes dk fixer-push --loop "<loop-id>" --enable --acknowledge-pr-race --dry-run
hermes dk fixer-push --loop "<loop-id>" --enable --acknowledge-pr-race
hermes dk fixer-push --loop "<loop-id>" --disable
```

Read [the push policy](security.md) before enabling: the host checks the PR right before every push, but a PR can still be closed or
retargeted in the moment between that check and Git accepting the push. Enabling is refused
while a fixer turn is running.

<!-- flags:fixer-push -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` | **required** | exact loop id (never all loops) |
| `--enable` |  |  | opt this repository in (one of `--enable`, `--disable`) |
| `--disable` |  |  | turn unattended pushes off (one of `--enable`, `--disable`) |
| `--acknowledge-pr-race` |  |  | accept the residual non-atomic PR-metadata/ref race; required for --enable |
| `--dry-run` |  |  | show action without writing |
| `--if-config` | `SHA256` |  | change the loop only if its config file is exactly the one with this SHA-256, else refuse. `hermes dk start` passes this |
<!-- /flags -->

### triage

<!-- usage:triage -->
Issue triage for one loop: --enable, --disable, or show it.

```
usage: hermes dk triage --loop LOOP [options]
```
<!-- /usage -->

New to it? [Issue triage and issue fixes, step by step](issues.md) walks through the whole
setup and a first test.

```bash
hermes dk triage --loop "<loop-id>"
hermes dk triage --loop "<loop-id>" --enable --triage-profile "<triage-profile>" --author "<issue-author-login>" --labels bug,feature,docs,question,P0,P1,P2,P3 --dry-run
hermes dk triage --loop "<loop-id>" --enable --triage-profile "<triage-profile>" --author "<issue-author-login>" --labels bug,feature,docs,question,P0,P1,P2,P3 --admin-token "<hook-admin-login>"
hermes dk triage --loop "<loop-id>" --disable --admin-token "<hook-admin-login>"
```

- **Only issues from `--author` logins are triaged.** Anyone else's issue is dropped before any
  model sees it, so spam or a prompt-injection attempt on a public repository costs nothing.
- **Only labels from `--labels` can be applied.** The issue text is untrusted, and this list
  is the boundary; the host broker enforces it, not the model.
- With `--admin-token`, `--enable` also reconciles the repo hook for `issues` events: a new hook
  is created paused (run [`arm`](#arm) afterwards), but an existing hook can remain active, so
  do not assume every update pauses a live hook.

**Issue fixes** (a maintainer's label hands an issue to the fixer; needs
[`fixer-push`](#fixer-push) on), step by step: [issues.md](issues.md#turn-on-issue-fixes).

```bash
hermes dk triage --loop "<loop-id>" --enable --fix-label agent-fix --maintainer "<maintainer-login>"
```

**Accepted labels and defaults.** Fresh enable needs a profile, nonempty authors and labels;
subsequent enables reuse omitted values. Labels must be distinct (case-insensitive). The handler
treats a `--max-labels` of zero as omitted, not an allowed zero-label limit. A nonempty fix label
must not be a triage label and requires maintainers. `--token` never accepts token values. With
no flag but `--loop`, the command only displays current triage (including the `auto-offer:`
line). Any update flag given alone
(for example `hermes dk triage --loop "<loop-id>" --auto-fix-label P3 --auto-fix-daily 25`)
applies like `--enable` when triage is on, keeping the route's secret and hook; when triage is
off it is refused, naming `--enable`. Triage enable rewrites its route; verify secrets/hooks when
changing an already installed route.

<!-- flags:triage -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` | **required** | loop id (its config file name; `list` shows them) |
| `--enable` |  |  | turn triage on (or change it): writes its route, shim and, with --admin-token, its issues hook (paused until arm) (one of `--enable`, `--disable`) |
| `--disable` |  |  | turn triage off: removes its route, shim and (with --admin-token) hook (one of `--enable`, `--disable`) |
| `--triage-profile` | `PROFILE` |  | Hermes profile whose model triages |
| `--author` | `AUTHOR` (repeatable) |  | GitHub login whose new issues are triaged (repeatable); anyone else's are ignored |
| `--labels` | `LABELS` |  | comma-separated labels triage may apply, e.g. bug,feature,docs,question,P0,P1,P2,P3 |
| `--max-labels` | `MAX_LABELS` |  | at most this many labels per issue (default 3) |
| `--comment` | `on` \| `off` |  | allow one short comment with the labels (default off) |
| `--login` | `LOGIN` |  | account that labels (default: the reviewer seat); needs issues: write, never the reader |
| `--token` | `TOKEN` (repeatable) |  | login=/path/to/pat for --login (or --admin-token), if not mapped; login=hermes when Hermes keeps it (`token --save`) |
| `--fix-label` | `FIX_LABEL` |  | a label a maintainer applies to hand an issue to the fixer (#214; needs unattended fixer pushes on); '' turns it off |
| `--maintainer` | `MAINTAINER` (repeatable) |  | a maintainer's login (repeatable; '' clears the list): their comments reach both seats, their re-request starts a fresh review, and their applying --fix-label hands an issue to the fixer. Writes the loop's maintainers, kept when triage or its fixes are turned off |
| `--daily-turns` | `DAILY_TURNS` |  | at most this many triage turns per day (0 removes the cap) |
| `--fix-daily-turns` | `FIX_DAILY_TURNS` |  | at most this many issue-fix turns per day (0 = the default, 10); issue fixes are always capped |
| `--auto-fix-label` | `AUTO_FIX_LABEL` (repeatable) |  | a triage label that hands an issue to the fixer without a maintainer (repeatable; never P0-P2; '' clears the list) |
| `--auto-fix-daily` | `AUTO_FIX_DAILY` |  | at most this many automatic issue fixes per day (0 = the default, 25) |
| `--admin-token` | `ADMIN_TOKEN` |  | login whose credential can create or delete repo hooks: a token with admin:repo_hook or repo, or a GitHub App with Webhooks: Read and write |
| `--dry-run` |  |  | show the change, write nothing |
| `--if-config` | `SHA256` |  | change the loop only if its config file is exactly the one with this SHA-256, else refuse. `hermes dk start` passes this |
<!-- /flags -->

---

## Checking an install

### doctor

<!-- usage:doctor -->
Preflight a loop read-only: profiles, tokens, routes, hooks, scripts, cron, clone.

```
usage: hermes dk doctor [options]
```
<!-- /usage -->

It also checks the config, the routes in the gateway's registry, the runtime file's paths, each
seat's model (from its profile, without using a credential), the state directory and the
gateway's reachability. Each line is ✅ verified,
❌ absent or mismatched (with a `fix:` line), or ⚠️ unknown (it could not tell).
An unknown hook state is not a paused hook. Verify it with an authorized hook-admin account;
see [account access and token permissions](accounts.md#choose-pat-type-and-permissions).

`backup:fresh` is the matching check for [`backup`](#backup): it warns (⚠️, never ❌) when
`$HERMES_HOME/backups/` holds no non-empty `*.tar.gz` written in the last 30 days, and names
`hermes dk backup`. So without `--strict`, `doctor` still exits `0` on an install that was never
backed up. It reads that one directory by file age, with a fixed 30 days:
`backup` has no output-directory or retention setting to follow. An archive written with `--out`
somewhere else, or a backup taken some other way, is not seen, and the check warns although a backup
exists. It does not open the archive, so it shows that one exists, not that it would restore. An
archive dated more than a day in the future (a wrong clock when it was written, or a copy from a host
whose clock is) is not counted as recent, since it would stay "fresh" long after the backup: with
nothing else there, the warning says so. `hermes dk backup` names any such archive it finds there
and records it in `$HERMES_HOME/backups/.future-dated.json`, so it is still not counted once
the real clock reaches its date; one that no `backup` run saw while it was ahead cannot be told from
a recent archive. If that record is damaged (not the JSON it writes), `doctor` reads `unknown` and
`backup` warns and leaves it unchanged, rather than forgetting what it named; overlapping `backup`
runs update it while holding a `flock` on the `backups` directory itself, which serializes them
only where the filesystem supports `flock`; if the lock fails for another reason, `backup` warns and
records nothing. A backup covers the whole install, so every loop's report
carries the same line, and `--offline` does
not skip it (it reads only local files).

- Exit `1` means at least one ❌. With `--strict`, a ⚠️ counts as a failure too.
- `--offline` lists each skipped probe as `not probed (--offline)`. Triage labels, branch
  protection and review-only push access appear only when the loop enables them.
- `--repair` also heals plugin-owned gate shims; use it when another tool overwrote or removed
  the loop's routes or shims.

`doctor` never starts a turn and never fires a route: a test call to a seat's route could enqueue
a real isolated seat turn. To prove the isolated path end to end, and for the authoritative check
of the sandbox and models, use [`selftest`](#selftest).

<!-- flags:doctor -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` |  | loop id (default: every configured loop) |
| `--offline` |  |  | skip every network probe, each reported as not probed: gateway reachability, repo hooks, review-only push access, token expiry and scopes, triage labels, branch protection, plugin version |
| `--strict` |  |  | treat a check that could not be decided as a failure |
| `--repair` |  |  | restore this loop's own routes from the plugin's intent record (same secret) before checking; the only write doctor makes |
<!-- /flags -->

### update

<!-- usage:update -->
Show how many commits and which merged PRs an update picks up (read-only).

```
usage: hermes dk update [options]
```
<!-- /usage -->

Hermes's own
`plugins check-updates` reports a pinned install as up to date; this compares the installed commit
with `main`'s head (or `--ref`) on GitHub, through the same comparison doctor's `plugin-version`
check reads.

It prints the installed commit, the target commit (resolved first, so the count is for the commit
shown even when `main` moves meanwhile), how many commits the update picks up, the merged PRs
among them (squash `title (#N)` and `Merge pull request #N`
commits; only the subject identifies the PR, so a commit whose subject ends in `(#N)` counts as PR
#N even when it is a direct push naming an issue, and a commit naming no PR counts as a commit
only. The shown title is the subject for a squash commit, but for a `Merge pull request #N` commit
it is the first nonblank line of the body, or empty when the body has none. A `(#N)` inside either
is dropped, so `Revert "Fix a thing (#876)" (#900)` shows `Revert "Fix a thing"`), and the exact
install line. GitHub's compare lists at most 250 commits, so past that the PR list says it is
partial.

- **It installs nothing.** The install line is `hermes plugins update diaktoros`: Hermes moves a
  catalog install only to the commit the catalog has reviewed (its pinned `sha`), which may be
  older than the target shown. The catalog doesn't accept a plugin that updates itself, so
  `update` doesn't install (its installer was removed in v0.6.1). Run the update between turns, then
  `hermes dk doctor`.
- Offline or unreadable (no network, no read token, GitHub error, an install that is not a git
  checkout): it says the count is unknown, guesses none, and still prints the install line.
- The running process keeps the old code until Hermes restarts: restart the gateway after an
  update.

<!-- flags:update -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` |  | loop id whose read token queries GitHub (default: the only configured loop) |
| `--ref` | `SHA|TAG` |  | the commit or tag to update to (default: main's head) |
<!-- /flags -->

### migrate

<!-- usage:migrate -->
Move an install from the hermes-review-loop plugin to this one: settings, a renamed repository, shims.

```
usage: hermes dk migrate [options]
```
<!-- /usage -->

Run it between turns. What each step does, and how the install stays paused while it runs:
[moving to a renamed plugin or repository](operations.md#moving-to-a-renamed-plugin-or-repository).
A renamed repository's records move only after a check by id that both names are the same
repository.

<!-- flags:migrate -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--dry-run` |  |  | report every step and write nothing |
| `--rename-loop` | `OLD=NEW` |  | also give a loop a new id: its file, default state directory, routes and the URLs its repo hooks post to (each hook is pinged before the old route goes) |
| `--admin-token` | `LOGIN` |  | mapped login whose credential may edit the repo hooks: a token, or a GitHub App with Webhooks: Read and write (--rename-loop) |
<!-- /flags -->

### backup

<!-- usage:backup -->
Write one 0600 archive of everything the plugin owns (loops, ledger, state, routes, watchdog job).

```
usage: hermes dk backup [options]
```
<!-- /usage -->

Writes one archive of everything the plugin owns: the loop files, the runtime file, pacing,
the gate-failure ledger, and the host notice destination with its state; the run ledger (through SQLite's online backup, so it is consistent
while the loop is live); each loop's state directory; this plugin's route-registry entries; and
the watchdog job's schedule and delivery target. `migrate` takes one automatically before it
moves anything and prints the path.

The files and the ledger are of one moment: while `backup` copies them, no new gate run,
claimed run, one-shot action (`review`, a drain) or watchdog sweep starts, and what would have
started waits for its next turn; the hold lasts as long as the copy. A delivery the gate defers
for the copy is re-driven afterwards without spending one of its re-drives. Work that had already
passed its check when the backup started, a watchdog sweep included, is waited for first, up to
15 minutes; past that the backup refuses and writes nothing. A turn already running is not stopped, so an archive can
still catch one in flight: `restore` handles that (see `restore`).

The archive holds the routes' HMAC secrets, so restored hooks keep working; the command warns
about that, and the secrets are never printed. It leaves out GitHub tokens (PATs) and App private
keys, Hermes profiles and model logins. A token or key file that a loop names is left out also
when it is kept in a directory the backup archives, and is named in the `left out` line.

It leaves out the caches the host builds again: `deps/`, `isolated-runs/` and `ci-cache/`
directly in a loop's state directory. They can be gigabytes, and every gate and sweep waits while
a backup copies. A directory of one of those names anywhere else, or deeper in a state
directory, is state and is archived, and so is a regular file of such a name. Each cache
directory left out is named: `backup` prints a `left out (N cache directories ...)` line, and
the manifest lists them with a trailing `/`. A symlink in such a directory is never reached,
and a cache directory that is itself a symlink is named and not followed.

A symlink below a directory the backup archives is not followed either, whatever it points to,
so what is behind it is not in the archive unless the backup reaches it another way. Each one
is named, with where it points: `backup` prints a `left out (N symlink(s) ...)` line and the
manifest lists it as a `[path, target]` pair. Back up what it points to yourself, unless that is in the
archive already. The one link that is not named is one that leads to another loop's state
directory, which is archived as that loop's.

It also leaves out the plugin's empty lock files directly in a state directory and the temp files
a writer holds open (see the `*.lock` row in [State files](configuration.md#state-files)). A file
that is listed but removed before it is read (for example under a loop's `artifacts/<n>/` by
cleanup) is left out too instead of failing the backup. A file or directory that is there and
cannot be read (no permission, an I/O error) fails the backup before anything is written or
pruned. That covers the loop files, the ledger, the route registry and the scheduler's job store
as well: only one that is not there counts as missing, and a registry or job store that is not
valid JSON fails the backup too. A loop's state directory that is a symlink (moved to another
disk and linked back) is backed up under its usual path. A linked settings file
(`diaktoros-runtime.json`, `state/diaktoros-pacing.json`, or `diaktoros-host.json`) stops the backup and names the link; `migrate` stops too, and so does a `restore` that would overwrite anything, because each makes its own backup first. Their dry runs say so. A symlink whose target is not there (the
disk is not mounted) is not "not there": it fails the backup, naming the link. Two names of one file (a hard link) are each stored with their own copy of the bytes. The manifest lists each temp and vanished
file it skipped, and both `backup` and `migrate`'s automatic backup print a `left out` line with
their count and the first five names; the manifest has the rest. The empty lock files are
not listed. None of these are restored.

It refuses (exit `2`, nothing written) while `migrate`'s pause marker exists: a `migrate` or
`restore` is running, or a `migrate` died before it finished. The
records may then be half moved, and they are only safe under the pause, which an archive would
not carry. Back up once the migration has finished. `migrate`'s own backup is the exception: it
is taken under its own marker, and when it picks up an interrupted run it records that run's
marker in the archive, so restoring that archive leaves the install paused (`NOT FINISHED`, exit
`1`) until `migrate` runs again.

Retention (`--keep`) counts and deletes only regular files named
`diaktoros-backup-<stamp>[-n].tar.gz` in `$HERMES_HOME/backups` that carry the `default-place`
first member a backup to the default place writes. So an archive written with `--out` (even one
with a default-shaped name inside
`$HERMES_HOME/backups`), an archive written by an earlier version (no mark: delete those by
hand once), and any other file in that directory are never counted or deleted. An archive that
another run still holds open is skipped too: a run holds its archive from before its first byte
until its command is done with it (for `backup`, until it has printed; for `migrate`, until the
migration ends, since the archive is its only undo). A held archive is not pruned by a newer run
and is not counted, so it is pruned by a later backup once its run is over. The hold is a `flock`
on the file, which a filesystem without `flock` does not give. `migrate`'s automatic backup
prunes with the default of 10. `--keep` is a per-run flag, not a plugin setting, so a scheduled
backup must pass it to use another count; there is no output-directory setting.

`--verify` reads every member a restore would put back (the last one, where the manifest lists a path
twice), and the whole gzip stream, to its end (so a cut
or damaged gzip trailer is caught even when every member reads), and runs SQLite's `PRAGMA
integrity_check` on a temporary copy of the ledger snapshot (deleted afterwards). Exit `0` if the
archive reads back, `2` with each problem
named if not (corrupt gzip, truncated tar or trailer, a missing member, a ledger that is not
SQLite). It checks that the
bytes are restorable, not that restoring is safe here (paths, routes, secrets): `restore
--dry-run` does both. It cannot check that the token files exist, since they are not in the
archive; `restore` lists those.

An archive is also refused for how much it holds, before it is expanded, by `--verify`, the dry
run and the restore alike. The refusal names the limit and the size found. The limits are far
above any real backup (one made before v0.9.0 holds caches of several GiB a loop, and still
restores): 64 GiB for everything a restore would write (a file counts once for each path the
archive gives it), 16 GiB for one file, a million files, 256 MiB for the manifest (and no more
values in it than that many files need), 1 MiB for a
loop file, and 1 MiB for a tar header that carries a long name (256 MiB for all of them, and no
more than four in a row). The manifest and the loop files must be regular files in the archive,
not links, and a sparse member or a global pax header is refused (`backup` writes neither). `backup` itself warns, naming the file or the limit,
when what it has just written is over one of these.

Within those limits, an archive is still refused when the disk has no room for it, with what is
free and what is needed: `--verify` needs room for its largest file in the temp directory, and
a restore (the dry run too) needs room on each filesystem for all the files it stages there,
a file counting once however many loops share it.

<!-- flags:backup -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--out` | `FILE` |  | where to write it (default: $HERMES_HOME/backups/…); never overwrites a file |
| `--keep` | `N` |  | after a backup to the default place, keep the newest N archives written there and delete older ones; 0 keeps all (default: 10). Archives written with --out, before this existed, or by hand are never counted or deleted |
| `--verify` | `FILE` |  | write nothing: read this archive back (manifest, every member a restore puts back, the ledger snapshot's SQLite integrity check) and report whether it is restorable (exit 2 if not) |
<!-- /flags -->

### restore

<!-- usage:restore -->
Put a backup back: files, routes, shims, the watchdog job; ends with doctor.

```
usage: hermes dk restore FILE [options]
```
<!-- /usage -->

It holds `migrate`'s pause marker for its run (gates defer, the worker
claims nothing), refuses to overwrite existing files or routes without
`--force`, rewrites the shims, and recreates the watchdog job through `hermes cron` and reads it
back. A watchdog job this host has is kept. Where it has none, the schedule and the place its
messages go to come from the archive, so the dry run names both: check them. A file this host has
and the archive does not is left as it is. It checks that the token files the loops name exist and lists any that are missing.
It reads the archive back like `backup --verify` before it writes anything, with or without
`--dry-run` or `--force`, and exits `2`, `NOT RESTORABLE`, if it cannot. It works on a private copy
in the system's temporary directory, so what it checked is what it puts back. Exit `1` means a step
is not finished or `doctor` listed a check that is not verified.

`restore` writes everything the archive holds. An archive made before v0.9.0 holds the caches a
backup now leaves out, and they are written like any other file. An archive made since does not
hold them; the caches on this host stay as they are, and on a host that has none of those
directories the next turn makes them again. The backup `restore` takes first leaves the caches
out too, except the files this restore overwrites, so the restore can be undone.

Not restored, because the archive does not hold them: GitHub tokens (PATs) and App private keys,
Hermes profiles, model logins, and the plugin's lock files and in-progress temp files (see
`backup`; the manifest lists the skipped temp names).

Before it overwrites anything, `restore` backs up the live install to
`$HERMES_HOME/backups/diaktoros-pre-restore-<stamp>.tar.gz` and prints its path;
restore that archive to undo the restore. It is written like a `backup --out` archive: retention
(`--keep`) never counts or deletes it, so delete it by hand once it is no longer needed. If that
backup cannot be taken (for example a live loop file that does not load), the restore is
refused and nothing is written. Unlike a plain `backup`, that backup does not skip a file the
restore is about to overwrite that is removed while it is read: it fails, and the restore is
refused, so a file recreated in that window is never overwritten without a copy. The
file is matched however the archive spells its path (`/./`, repeated slashes). It also takes the
state files the restore overwrites of a loop that has no loop file now (`uninstall` keeps a loop's
state), and an empty lock file of the plugin's if the archive replaces one. If the restore would
overwrite anything else that backup does not hold, such as a file in a custom `state_dir` no loop
uses now, the restore is refused and names it: move it aside first. A dry run is refused there too
(it does not check `install.lock`, nor try the hard links below).
A file another program writes at a target while the restore runs is not overwritten either, nor are
rows it adds to the run ledger: the restore stops with exit `2` and leaves them (it needs hard
links for that, and is refused where a file cannot have one). A program that has the run ledger
open can stay open: it goes on with the restored rows. While it is writing to the ledger the restore
is refused (`another program has ... locked`). A restore onto an install with nothing to overwrite
takes no such backup.
The files are then put back all or none: every member is first written to a temp file
beside its target, and only when all of them are written are they swapped in; if a swap fails,
the files already swapped are put back as they were, but for one another program has written
since: that one stays, and the message names where your original is. The run ledger goes last: its
rows are copied into the live file in one SQLite transaction, and once that commits nothing is put
back. A restore that is stopped before it (killed, or a power loss) can leave the archive's files
beside the old ledger: the install then stays paused, the watchdog says so with the command that
finishes the restore, and `migrate` refuses until it has run. One that stopped with nothing changed
(before its first live write, or with everything put back) stays paused too, until you run it again
or `migrate`, which ends the pause without it. A run the archive caught in flight
(claimed, launching or running) is put back as uncertain, never to be replayed: it may have
written to GitHub, a claimed one too (its worker may have launched it after the copy began). Each
holds its seat, and nothing more runs in that seat, until you check what it wrote on GitHub and
settle it with the `reconcile` command the report prints for it; the report then ends with
`ACTION NEEDED` and `restore` exits `1`. The command works for such a run even with no
launch intent on record (a claim copied before its launch): your `--acknowledge-no-live-worker`
is taken for it, while a PID still alive on this host keeps refusing. On macOS it also carries
`--acknowledge-native-descendants-stopped`: stop the run's native processes (or reboot) first.
For a reviewer run whose review post was under way the watchdog also tries to read the review
back, but only once it can prove the run's worker gone, which a restored run may never show, so
the command is still printed for it, and unlike a lost review post it keeps its reviewer slot
meanwhile. The report also lists a restored queue
entry at a head the ledger already finished a run for, so you can drop it before it runs again.
Route entries and the watchdog job are
written after the files and are not part of that rollback: if one of those steps fails, restore
the pre-restore archive.

An archive is treated as outside input. `restore` refuses it (exit `2`, nothing written) when:
- a file would land outside this plugin's places (the Hermes home, the loop files'
  directory and the state directories the archive declares) or behind a symlink, and it names
  the first symlink on the path. When that link is a directory of this install's (a loop's state
  directory, or a directory below the Hermes home) it says so once, with where the link points
  and what to do: move the link aside and restore again, which writes the archive's files for
  that directory to an ordinary directory there. Anything else that was in the directory stays
  where the link pointed. When the link's target is not there (its disk is gone), or a link
  further down the path points to nothing, it says that too, and the same way out holds: moving
  the outermost link aside clears the whole path. A target that is there and cannot be reached
  (no permission) is refused with that reason instead. No such advice is given for any other link, the Hermes home
  itself included, nor for a link to a single file. On a machine without the link a restore
  makes the ordinary directory by itself;
- the live route registry, or the scheduler's job store, is there and cannot be read (not
  JSON, no permission). The job store is read whenever the archive has a watchdog job or the
  restore overwrites anything, in the dry run as in the restore. Repair the file, or move it aside and restore again; with the registry
  moved aside, the restore writes its routes into a new one. Moving either aside has a cost the
  message names: the registry also holds the routes that are not this plugin's, and the job
  store every other scheduled job on the host. The archive holds neither, so put them back
  afterwards;
- a loop's state directory lies outside the Hermes home (a custom `state_dir`) and you did not
  name it with `--allow-state-dir DIR`. **The directory comes from the archive**, not from this
  machine, so check it in the dry run before you allow it. Only the exact directory you name is
  written: naming a parent allows nothing;
- a loop file in it does not load;
- its watchdog job is not one this plugin writes: another name, or no schedule or destination;
- a route in it is not one of this plugin's gates, or names one of its scripts but carries
  fields the plugin would not write for it: a different `prompt`, `events`, `profile`,
  `host`, `deliver` or `deliver_extra`, delivery-only mode on a seat, or `enabled: false`. The
  entry is judged against the loop files being restored (the archive's, plus any live loop it
  does not replace); a seat route's `deliver`/`deliver_extra` may also equal the live route's
  own. The route's HMAC `secret` must equal the live route's (or, with no live route, the one in
  the loop's `route-intent.json`) when this install holds one, so an archive made before
  a secret rotation is refused; a restore onto a machine with neither has nothing to compare,
  and the archive's secret is taken there. A route no restored loop owns must have the live route's `profile`, `host` and `events`
  under the same name (a restore onto the install it came from), and is refused when there is
  no such live route; an observer route no restored loop owns is refused, because its
  destination cannot be checked;
- a live route of the same name belongs to something else (even with `--force`);
- a run is in flight or uncertain (it prints the command that settles each uncertain one).

```bash
hermes dk restore "<archive-file>" --dry-run
hermes dk restore "<archive-file>"
```

<!-- flags:restore -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--dry-run` |  |  | report what would be restored and overwritten, and read the archive back (every member it puts back, the ledger's integrity); write nothing |
| `--force` |  |  | overwrite existing state (refused without it) |
| `--allow-state-dir` | `DIR` (repeatable) |  | write this loop state directory, which the archive declares outside the Hermes home (the dry run lists them; repeat per directory) |
<!-- /flags -->

### selftest

<!-- usage:selftest -->
Verify the live isolated path step by step (runtime, bwrap, model, identities, broker, ledger); writes nothing to GitHub unless --ping is set (an App identity still POSTs to mint its token).

```
usage: hermes dk selftest --loop LOOP [options]
```
<!-- /usage -->

Its runtime step checks the runtime file and its paths; its sandbox step, that the bubblewrap
sandbox has no network and no credentials visible inside.

Run it in three stages, each one costing a little more:

```bash
hermes dk selftest --loop "<loop-id>" --no-model
hermes dk selftest --loop "<loop-id>" --pr 12
hermes dk selftest --loop "<loop-id>" --pr 12 --live-turn
```

1. `--no-model` skips tiny completions, not all model/credential resolution. It can read and
   refresh host credentials and make GitHub reads; it does not spend completion tokens.
2. Without `--no-model`, each distinct seat model resolution gets one tiny real completion (a few tokens).
3. `--live-turn` takes as long as a real review (up to the reviewer's turn budget). Its verdict
   is **never posted**.

Every failed step prints a `fix:` line. Exit `1` means a step failed. When `doctor` and
`selftest` disagree (for example about the runtime path), trust `selftest`: it runs the same
checks the worker does.

**Side effects.** This is not a no-op preflight: it creates temporary sandbox/broker/ledger
fixtures, resolves host model credentials (OAuth may refresh), queries GitHub and optionally
calls providers. `--live-turn` cannot be combined with `--no-model`. `--timeout` accepts any
positive integer, unlike the
production budget's 60–14400 range; setting it only changes this diagnostic live-turn budget.
It is ignored for ordinary tiny probes. Live turn verdicts never post a review or push.

<!-- flags:selftest -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` | **required** | loop id (its config file name; `list` shows them) |
| `--pr` | `PR` |  | dry-run the reviewer write authorization on this PR |
| `--no-model` |  |  | skip the one tiny real completion (costs a few tokens) |
| `--live-turn` |  |  | with --pr: run one real isolated reviewer turn whose verdict is printed and never posted |
| `--ping` |  |  | ask GitHub to ping each loop hook (an App-webhook loop: to redeliver the App's newest ping) and report whether the gateway accepted its signature (the selftest's only GitHub write) |
| `--admin-token` | `ADMIN_TOKEN` |  | login whose credential may ping hooks: a token with admin:repo_hook or repo, or a GitHub App with Webhooks: Read and write |
| `--timeout` | `TIMEOUT` |  | live turn budget in seconds (default: the loop's reviewer turn_budget_s — the budget the production worker enforces) |
<!-- /flags -->

### onboard

<!-- usage:onboard -->
Show which setup stages have been shown to work, and the next command to run (read-only; runs nothing).

```
usage: hermes dk onboard --loop LOOP [options]
```
<!-- /usage -->

It runs no check, spends
no tokens and writes nothing (no file, no repository write on GitHub); it only reads the onboarding
record (`onboarding.json` in the loop's state directory) that the checks leave. For each of `identities`,
`loop`, `model`, `live_turn` and `armed` it shows the status (`passed`, `failed`, `skipped`,
`stale` or `not_attempted`), when it was recorded, the command that recorded it and its one-line
summary. A `stale` stage also says what changed: which stage's fingerprint (its inputs: the
identities and a hash of each credential file's contents, the loop's settings and the runtime
file, a seat's model, the PR head, the hook state), that it was recorded under other rules for
which checks count (an older diaktoros), or that an earlier
stale stage is the cause. A stage whose inputs cannot be read now is stale, never passed.

- The `next:` line is the first stage that is not `passed`, with its command and what running it
  costs: `live read` (`selftest --no-model`), `model-spending` (`selftest`), `live turn`
  (`selftest --pr N --live-turn`) or `hook write` (`arm`).
- There is no `--run`: run each command yourself, with its own flags. `onboard` never calls `arm`
  or `fixer-push`; it reports only whether unattended fixer pushes are on, and the command that
  turns them on.
- To tell whether the `live_turn` and `armed` stages are still current, it reads the PR's head
  and the repo's hooks from GitHub, and only for stages that were recorded. Every request to the
  repository is a GET. The only POST is authentication: a reader that is a GitHub App with no
  usable stored installation token first mints one with
  `POST /app/installations/{id}/access_tokens`. A token another host process stored is reused
  until shortly before it expires, so often no POST is sent, and a PAT reader never sends one.
  A mint makes a credential and changes nothing in the repository. If a read
  fails, the stage shows `stale`. The record is kept by `onboarding.py` and written by the
  commands themselves; a loop whose commands have not run since then, or that was verified
  by hand, still shows `not_attempted`.
- Which command writes which stage. `doctor` writes nothing (it only produces the `runtime:*`
  checks). `selftest` writes `identities`, `loop` and `model` on every run, from the results it
  already computed; `selftest --no-model` writes `model` as `skipped`, never `passed` (`failed`
  when a `seat:*` check failed); and
  `live_turn` only when `--pr N --live-turn` ran a turn. `arm` writes `armed`, only for a confirmed
  arm: not `--pause`, the hook write read back ok, and a fresh read of the hooks that says `armed`
  (read as the `--admin-token` login when given, else as the reader; when that read does not say
  `armed`, `arm` prints why and records nothing), with the login that confirmed it. `onboard` itself
  reads the hooks as the reader only. When the reader can't list the hooks at all, a confirmed
  `armed` stage reads `confirmed, unverified`: `onboard` says who confirmed it and when, and names
  no command (`setup` doesn't arm it again) instead of sending you back to `arm`. Hooks the
  reader sees missing, mixed or paused still read `stale` and name `arm`.
  A stage recorded for the first time leaves the later stages as they are; re-recording it against
  other inputs (for `identities`: the repo, a token or App mapping, or the login the reader, a seat
  or the adjudicator points at) makes them stale.
  A record that cannot be written never changes a command's result or exit code: the command prints
  that the stage could not be recorded.

<!-- flags:onboard -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` | **required** | loop id (its config file name; `list` shows them) |
| `--pr` | `PR` |  | the pull request the live-turn stage's command names (default: the one recorded, else a placeholder N) |
<!-- /flags -->

### corpus

<!-- usage:corpus -->
Replay historical PRs with known problems through the reviewer (no-write) and score what it caught, per prompt revision and model.

```
usage: hermes dk corpus --loop LOOP [options]
```
<!-- /usage -->

A golden corpus: each case is a historical PR with known P1s, and each run reports, per case,
which findings were caught and which missed. On demand only (it costs model tokens). Cases are
JSON files in `<state dir>/corpus/`:
`{"id": "...", "pr": 12, "head": "<sha>", "findings": [{"id": "...", "pattern": "<regex>"}]}`;
`head` is optional and, when given, must be the PR's current head: a case at an earlier head is
refused with "only the PR's final head is supported yet" (exit 2), never scored as missed. The
replay is a first look (round 1: no earlier review or fixer answer reaches the prompt). A finding
is caught only when the review the turn would submit is REQUEST_CHANGES **and** its regex
(case-insensitive) matches inside a numbered finding line (`F1: ...`); a mention in an
APPROVE, or outside a finding line, is a miss. Seed cases, whose patterns are starting points to
tune, are in `docs/corpus/`. Each run is
appended to `<state dir>/corpus_scores.jsonl` with the prompt revision and model; the file keeps
the last 500 runs (`corpus.SCORES_KEEP`), older ones are pruned. Exit 1 when
anything was missed; a malformed case file stops the run (exit 2).

<!-- flags:corpus -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` | **required** | loop id |
| `--dir` | `DIR` |  | directory of case files (default: corpus/ in the loop's state directory) |
| `--timeout` | `TIMEOUT` |  | per-case turn budget in seconds (default: the reviewer's) |
| `--history` |  |  | print the recorded scores and run nothing |
<!-- /flags -->

### models

<!-- usage:models -->
Read-only: list the models a seat's Hermes profile's provider offers (Hermes catalog).

```
usage: hermes dk models [options]
```
<!-- /usage -->

It never uses a credential. Pass exactly one of `--profile-name` or `--seat`; the handler, not
an argparse mutually exclusive group, enforces this. `--loop` has no role with an explicit
profile. Catalog and profile-declared models are reported; this is not a live provider
entitlement check. Exit 1 means profile/provider/catalog could not supply models. To change a
seat's model, and which model a seat actually uses:
[model precedence](configuration.md#model-precedence).

<!-- flags:models -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--profile-name` | `PROFILE` |  | Hermes profile name |
| `--seat` | `reviewer` \| `fixer` \| `adjudicator` \| `triage` \| `shadow` |  | use this seat's profile from the loop config |
| `--loop` | `LOOP` |  | loop id for --seat (default: the only loop) |
<!-- /flags -->

---

## Turning it on and off

### arm

<!-- usage:arm -->
Activate the loop's GitHub hooks.

```
usage: hermes dk arm [options]
```
<!-- /usage -->

`init --hooks` creates the loop's repo hooks paused, so nothing happens until you arm. After
arming, it asks GitHub to ping each hook and reports
whether your gateway accepted the signature. A hook that looks armed but cannot authenticate
wakes nothing, and this catches it.

```bash
hermes dk arm --loop "<loop-id>" --admin-token "<hook-admin-login>"
hermes dk arm --loop "<loop-id>" --pause --admin-token "<hook-admin-login>"
```

Run it after `doctor` and `selftest` pass. It reads back each hook and exits `1` unless GitHub
confirms every one is in the state you asked for. It edits the hooks as `--admin-token`'s
login, which needs hook write access: for a PAT, `repository_hooks: write` (or
classic `repo` or `admin:repo_hook`); for a GitHub App login, the App's Webhooks: Read and write
permission, with the App installed on the repo.

**Safety.** Omission of `--loop` affects every configured loop; prefer an exact id.
Pause stops new hook deliveries, not already running turns. Arming is not fixer-push consent.
Pause checks hook ownership, not whether the hook can wake its seat: owned hooks can be
silenced even with wrong events, content type or route wiring. Resume still requires correct
wiring. Desktop offers Pause only for a complete verified all-active owned set, with a repair
warning when miswired; after pausing it withholds Resume until wiring is repaired. This does
not change CLI exit codes or its explicit admin-token selection.
Hook activity is read back, but a missing ping receipt within its bounded wait is a warning,
not necessarily failure; exit 0 is not proof every gateway delivery was observed.

One hook change of a loop runs at a time (`arm`, `arm --pause`, Desktop's pause or resume,
`init --hooks` or a route repair, `uninstall`): a second one waits up to 60s, then stops with
"another hook change for loop … is in progress" and changes nothing. If the lock can't be taken
at all (a state directory on a filesystem without `flock`), the change stops the same way,
naming the lock.

<!-- flags:arm -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` |  | loop id (default: every configured loop) |
| `--pause` |  |  | pause instead of arming |
| `--held-as` | `ID` |  | start the loop only if it is still the install that `init --held-as ID` held (a loop on --ingress sweep). `hermes dk start` passes this |
| `--admin-token` | `ADMIN_TOKEN` |  | login whose credential can edit the repo's hooks: a token, or a GitHub App with Webhooks: Read and write (default: the reader) |
<!-- /flags -->

### app-webhook

<!-- usage:app-webhook -->
Show, or set, the GitHub App webhook that delivers an app-webhook loop's events.

```
usage: hermes dk app-webhook --loop LOOP [options]
```
<!-- /usage -->

It checks the webhook's URL against the App's route (`dk-app-<slug>`), its content type, and
the events it subscribes to against what the loop needs (listed under `ingress_app` in
[configuration](configuration.md#write-policy-and-attribution)). `--set` writes through the
App's JWT; the secret is never printed. GitHub lets you change the subscribed events only on
the App's page (Permissions & events → Subscribe to events); the command names what is
missing. Exit `1` when anything still disagrees, `2` for a loop on repo hooks.

<!-- flags:app-webhook -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` | **required** | loop id |
| `--set` |  |  | point the App's webhook at its route with the route's secret |
<!-- /flags -->

### protect

<!-- usage:protect -->
Require the diaktoros/review merge check on the loop's base branch (a ruleset of its own).

```
usage: hermes dk protect --loop LOOP [options]
```
<!-- /usage -->

It adds one ruleset of the loop's own, named `diaktoros/review`, beside
whatever protection the base already has, and never edits another rule. With a GitHub App
reviewer the requirement is pinned to that App, so no one else's status of the same name counts;
a PAT reviewer's commit status cannot be pinned. The ruleset has no bypass: no one, admins
included, merges a PR until the check is green.

```bash
hermes dk protect --loop "<loop-id>" --admin-token "<admin-login>"
hermes dk protect --loop "<loop-id>" --admin-token "<admin-login>" --remove
```

It refuses a loop that does not post the check (requiring it would block every PR). The login
needs admin access to the repository (classic `repo`, or Administration: write). With an App
reviewer, turning required approvals off on the base is yours to do: see
[turn required approvals off](github-apps.md#3-turn-required-approvals-off). `doctor`'s
`merge-check` line reads the base either way.

<!-- flags:protect -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` | **required** | loop id |
| `--admin-token` | `ADMIN_TOKEN` |  | login whose credential can manage rulesets: a token with admin access, or a GitHub App with Administration: Read and write (default: the reader) |
| `--remove` |  |  | delete the loop's ruleset instead; nothing else is touched |
| `--dry-run` |  |  | print what would be written, write nothing |
<!-- /flags -->

---

## When something is stuck

### explain

<!-- usage:explain -->
Why one PR is not moving, and what has to happen next.

```
usage: hermes dk explain --pr PR [options]
```
<!-- /usage -->

It reads GitHub and the loop's state and shows:

- the PR's head and whose turn it is;
- the verdicts counted against the cap;
- any queued, running, waiting or failed turn, with its reason and its next retry;
- holds (fixer pushes off, no runtime file, a usage window);
- the one event that would move the PR;
- with [shadow reviews](configuration.md#shadow-reviews) on, a `shadow:` line per shadow review
  of the PR (model, head, the verdict it would have given, the real reviewer's verdict there and
  whether they agree, its first findings). These are data for comparing models: a shadow is never
  a turn the PR waits for, so a queued or failed one is not listed among the PR's turns. Another
  `shadow:` line says whether the current head gets a shadow review and why: sampled by
  `shadow.every`, or chosen by the paths it changes (`shadow.always_paths`,
  `shadow.never_paths`);
- when the number is an issue, a `depends:` line for each dependency it declares and each waiver,
  the same sentences [`depends --issue N`](#depends) lists, and the line `the issue
  dependency record could not be read ...` when it cannot be read, never "none".

Read-only. Its conclusions come from the same checks the live gates run, so it is not a second
opinion. Exit codes: [why isn't this PR moving?](operations.md#why-isnt-this-pr-moving).

<!-- flags:explain -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` |  | loop id (default: the only configured loop) |
| `--pr` | `PR` | **required** | pull request number to explain |
<!-- /flags -->

### history

<!-- usage:history -->
One PR's whole review cycle as a timeline: turns, verdicts, answers, rulings and each finding's life (read-only).

```
usage: hermes dk history [options]
```
<!-- /usage -->

Rounds are grouped by head (one round per head the loop worked at). It joins what the loop already keeps:

- the run ledger: each seat turn (model, tokens, cost, how it ended), the reviewer's verdicts,
  the fixer's answers and disputes, shadow reviews, adjudicator rulings and ruled approvals,
  issues filed from findings, overrides and operator actions;
- the loop's state dir: the numbered findings (`findings.json`) and every write the broker
  journaled (`broker-audit.jsonl`), such as a fixer's push and the commit it made;
- GitHub: the reviews' full bodies, the PR's commits and comments, and whether it merged;
- the worker log beside the ledger: each time a turn was parked waiting (a CI hold, a usage
  window, a backoff after a failed turn), why and until when. Logs from before this was
  recorded hold none.

Above the timeline, one `summary:` line gives the cycle's totals: rounds, turns, tokens (and cost,
when a provider reports one), the time from the first review to the merge, and how the findings
ended, for example `2 rounds · 5 turns · 410k tokens · first review to merge 9m · findings: 2
raised, 1 fixed, 1 overruled`. It counts only what is on record: a turn with no recorded tokens
is named as unrecorded, not guessed, and with `--offline` there is no merge time to count to.

A round whose head only merged the base since an earlier head, with the PR's own diff unchanged
(merge-only, the same check the sweep and the gates use), says so in its header: `round 3
@ abc1234 (only merges the base since def5678)`. A change request before it still stands there.
With `--offline` this is not read, and a failed read is a `gap:`.

Under the timeline, each finding gets a one-line life: the round it was raised at, then fixed,
withdrawn, overruled or upheld by a ruling, disputed, or still open. The outcome is the one
[`report`](#report) counts, from the same rule.

It never claims a step that has no record: a store it cannot read, or a turn that ended
with nothing it wrote on record, is printed as a `gap:`. A write in `broker-audit.jsonl` whose
time is missing or is not a number between 1970 and 9999 is left out, and one `gap:` says how many
were; the other writes are still shown. A line of that file that cannot be read as a record (cut
short, for example) names no PR, so every PR's history gets one `gap:` with the number of such
lines, saying a write of that PR may be missing. Every free text (review bodies, answers,
a failed turn's output tail) passes the loop's redactor before it is printed.

```bash
hermes dk history --loop "<loop-id>" --pr 12
hermes dk history --loop "<loop-id>" --since 2026-11-01 --out cycles --format json
```

Each file `--since` writes is exactly what `--pr N` prints in that format, with the PR's whole
cycle (turns before the date included). It lists what it wrote and which PRs it skipped as not
merged. With
`--offline` the merge is not read, so a PR with a turn in the window is written whether it merged or
not, unless a write fails first (see below). A file of the same name in `DIR` is replaced; nothing
is written anywhere else. With no PR turn in the window, `DIR` is not created: a temporary file
opened and removed at once in it, or in its nearest existing parent, checks that it could be. A PR
with a turn there creates it, even one then skipped as not merged. Use it to publish several cycles
to the site's run viewer at once.

`--format markdown` adds a findings table, a heading per round, and links to each review, commit,
comment, answers and filed issue. `--format json` carries the same data, with a `schema` number
that changes only when a key is renamed, removed or changes meaning. No output names a local
path: an absolute path
(`/…`, `~/…`, a Windows `C:\…` or a `\\server\share\…` share, doubled slashes included) or a `file://` URL in a free text, such
as a failed turn's output tail, is cut to its last part (`…/state.json`). A path may hold spaces, so the cut goes to its last `/` and can take a few words
before it with it. It exits `2` when no loop can be chosen, or when it gets neither
or both of `--pr` and `--since`, or `--since` without `--out`, or when `--out` cannot be written
(it names a file or a link to nothing, say). A file that fails to write stops the export there: the listing names it and
says the export is partial, the files before it are kept, and it exits `2`.

Each file is written beside its destination under a temporary name, then renamed into place, so
a failed write never leaves half an export. Which one is there after a failure depends on when it
failed:

- Before the rename (a full disk, say): the previous export of that PR is unchanged, or there is
  still no file if it had none. The temporary file is removed.
- After the rename, when syncing `DIR` itself fails: the new export is already in place, but a
  crash or power loss may still undo the rename. The listing says `could not write` here too. A
  filesystem that cannot sync a directory at all stops every export at its first file this way.

A replaced file keeps its permission bits and, on Linux, its POSIX ACL. Its owner and group become
those of a new file in `DIR`. As with any write, the system may clear a set-user-ID or
set-group-ID bit, and one that would name a different user or group is dropped. NFSv4 and macOS
ACLs are not carried over. A new file gets what any new file in `DIR` gets: the directory's default
ACL if it has one, else what your umask gives (`0644` with the usual `022`).

The rename needs write permission on `DIR`, not on the old file, so a read-only `pr-N` file is
replaced too, and a link of that name is replaced by a file, leaving what it pointed to alone.

<!-- flags:history -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` |  | loop id (default: the only configured loop) |
| `--pr` | `PR` |  | pull request number (or use --since) |
| `--since` | `SINCE` |  | every merged PR with a turn since then: 7d, 24h or a date like 2026-11-01; needs --out |
| `--out` | `DIR` |  | with --since: write one file per PR (pr-N.json, .md or .txt) to DIR |
| `--offline` |  |  | leave GitHub out (review bodies, commits, comments, merge) and say what is missing |
| `--format` | `text` \| `markdown` \| `json` | `text` | text for the terminal, markdown for a comment or archive, json for tools (default text) |
<!-- /flags -->

### ready

<!-- usage:ready -->
List the open PRs that are safe to merge, in merge order, and why the others are not (read-only).

```
usage: hermes dk ready [options]
```
<!-- /usage -->

The loop never merges.

A PR is listed when it is approved at its head, that approval is not stale, the required
checks are green, GitHub reports it mergeable, and nothing holds it (draft, open gate failure
of any gate but triage's, which is about an issue, human-paths hold, escalation,
shadow-review hold (with `shadow.escalate`),
same-head retarget hold). An issue whose fix waits for this PR to merge does not hold the PR itself.
A retarget hold blocks only while its fresh review is
still owed; a host-receipted approval at that head lifts it. Anything unreadable
excludes the PR and says so. A stacked PR (based on another PR's branch) comes after its parent
and is excluded until the parent is ready. PRs stacked on each other in a cycle have no merge
order: each is excluded with the cycle named (`#1 → #2 → #1`), and so is any PR stacked on them,
until you retarget or close one. PRs changing the same files are listed one after
another, lowest number first, with a note to re-check the later ones.

With no `required_checks` set, every reported check gates. Branch protection is not read; a
protection rule GitHub reports as `blocked` excludes the PR.

The command itself never messages you; the observer's
[`ready_set`](observer.md#events-and-meaning) notice does, when the feed subscribes to it and
the set changes.

<!-- flags:ready -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` |  | loop id (default: the only configured loop) |
<!-- /flags -->

### review

<!-- usage:review -->
Ask for a fresh review of a PR's current head (the reviewer gate decides, as for a webhook).

```
usage: hermes dk review --pr PR [options]
```
<!-- /usage -->

It asks as the operator. Use it after you push to a loop
PR yourself, after reconciling a quarantined run, or whenever `explain` or the watchdog says the
reviewer never posted a verdict. A review request on GitHub only counts from a fixer, the
reviewer or a maintainer (`maintainers`), so this is the path for everyone else, and for
loops without triage.

```bash
hermes dk review --loop "<loop-id>" --pr 12 --reconsider "the issue's requirement must be met, not deferred"
```

The gate is fed a `ready_for_review` event built from the live PR, so the rules are the
webhook's: open, not a draft, a fixer's PR on the loop's base, no verdict or run
already at this head, and the verdict cap. It makes no GitHub write; the review itself is the only
write, as usual. It prints `review queued` (exit 0), or `no review started —` and the gate's own
reason (exit 1).

**An outside contributor's PR.** On a PR whose author is neither a fixer nor review-only,
`review` first records your grant of a review of that one PR (it prints `a review of <author>'s
PR granted`), as a maintainer's request for the reviewer seat on GitHub does. The PR is then
served as a review-only PR (see [`review_only`](configuration.md#write-policy-and-attribution)),
and its author may ask again after a push. The grant lets the PR's code run in the
reviewer's sandbox (no network, read-only), where its tests run. The rest of the loop serves it
as a review-only PR too: the watchdog's stall and conflict notices, the CI notice, `ready`,
`unstick`, `escalate`, and the review-only turn pool (`review_only_daily`). The host never pushes
to a granted PR: `update_behind` and `review_only_update` skip it, and a behind or conflicting
head gets its author a notice instead. A fork's PR is granted too: its head is staged by its exact
SHA through the loop's own repository, and nothing ever pushes to a fork. No grant for your own PR,
or for a PR whose fork was deleted. `explain` names the grant and who made it, and so do `ready` (a line under the PR, ready or not), the `ready_set` notice (`#7 (under a review grant from <maintainer> (#2607))`), and the Desktop PR drawer (`Under a review grant from <maintainer>: <author>'s PR, granted at <head> …`, from the `grant` field of `GET /pr`, shown only while the grant is what serves the PR). Exit 2 when:
- the loop or the PR cannot be read, or several loops are configured and no `--loop` names one;
- `--reconsider` and `--another-round` are both given (`--reconsider and --another-round ask for
  different things; use one`): it is refused before any gate runs;
- a migration holds the install (`a migration holds the install — nothing started; ask again
  after it`): no gate runs while names are being moved;
- with `--another-round`, the PR's reviews cannot be read (`the reviews could not be read —
  nothing granted`), so no round is granted and no review is asked for;
- the gate did not finish: it refused its input (it exited non-zero; the command prints `the
  gate did not finish — no answer`), its GitHub budget ran out (20 seconds by default, less when
  the webhook's script timeout is short; also `no answer`), or it crashed (it prints `the gate did
  not finish — it crashed (Type)`, naming the exception type only);
- the gate committed a reviewer turn but held it (for example, for CI): the command prints
  `review not verified —` and the gate's `turn held:` line;
- a `--reconsider` the gate could only hold (`reconsider NOT queued`, below).

Only the gate's GitHub
calls, and the seat drain the gate starts, are deadline-limited: the drain's `watchdog.py`
process gets at most half of the budget that is left and is stopped at that timeout (logged,
never fatal). There is no hard deadline in-process, so any other hang outside a GitHub call
has no bound: the command can stay stuck and never reach exit 2. If it has run well past the
budget, stop it. On any non-finish, check `explain` before asking again.

A crash, a budget overrun and a non-zero exit of the gate are recorded in the same gate-failure
ledger as a webhook delivery's (`gate-failures.json` in the loop's state directory, or the
no-loop ledger when that is busy or unwritable), so `explain`, `ready` and the watchdog's
gate-failure sweep report them. The entry is never re-driven by the watchdog (it cannot rebuild
your command, `--reconsider` included): the sweep alerts it, and the way forward is to run
`review` again, which resolves the entry once the gate finishes. An unbounded hang outside a
GitHub call (see above) never reaches the recorder, so it leaves no entry. If the ledger itself
cannot be written, the output says `could NOT be recorded`. Settling an entry waits only a
bounded time
for a busy ledger. If it gives up, the earlier entry stays open (it can alert again later); a
failure recorded afterwards in the no-loop ledger is still reported as its own, because it
carries when its run began and the older open entry predates that.

`--reconsider` suits, for example, an approved fixer PR that a maintainer says must still meet a
requirement. Your reason sits next to the maintainers' PR comments in the reviewer's prompt. An
approval adds no round. A second reconsider of the same head is refused; a new head gets its own
review. No webhook or GitHub comment can start one, so a re-request on GitHub still gets "head
already has a reviewer's verdict". It's refused at a head that has no verdict yet (a plain
`review` asks for one) or that is escalated to adjudication.
It's also refused when the verdict cap is spent: at a fixer PR with `cap` or more
changes-requested verdicts (say, a cap lowered after the approval) the gate would park the PR for
adjudication instead of reviewing it, so a reconsider never reaches the gate there and never
escalates a PR (`escalate` asks for a ruling). A review-only PR at its `review_only_cap` is
refused too; `--another-round` is the way past that cap (or, with `review_only_rerequest_grants`
on, a maintainer's re-request on GitHub).
A reconsider has to be queued as a turn while you wait. If the gate can only hold it in the
reviewer queue (for example, when the isolated worker runtime is unavailable), nothing replays
it: the queue entry keeps no turn key, and a later delivery or drain at the reviewed head only
gets "head already has a reviewer's verdict". So the command doesn't report "queued, waiting".
It prints `reconsider NOT queued — <why>`, drops the hold row it wrote itself (a row another
event wrote to the reviewer queue meanwhile is left alone) and exits 2. Run it again once the
cause is fixed. A dispute re-review held the same way has the same gap and isn't covered here.
Your reason is stored for the turn's prompt only while that turn exists: when the gate queues no
reconsider turn (refused, held, declined or crashed), the reason is taken back, so a reconsider
that started nothing leaves nothing behind. If the head's verdict is gone by the time the gate
reads it (deleted after the command's own check), the gate queues a plain review instead: the
command says `review queued for the isolated worker as a plain review`, and since no prompt reads
the reason, it is taken back too.

<!-- flags:review -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` |  | loop id (default: the only configured loop) |
| `--pr` | `PR` | **required** | the pull request to review |
| `--another-round` |  |  | allow exactly one more verdict on a review-only PR that has reached its review cap (maintainer or operator only) |
| `--reconsider` | `REASON` |  | send a head that already has a verdict back for one fresh review, with your reason as a requirement; a changes-requested result goes to the fixer (one per head; host operator only) |
<!-- /flags -->

### depends

<!-- usage:depends -->
Make one issue's fix wait for another issue's merged implementation, waive it, or list them.

```
usage: hermes dk depends [options]
```
<!-- /usage -->

Only you declare a dependency; the loop never reads one from issue text, and a maintainer's
comment can't declare one either.

```bash
hermes dk depends --loop "<loop-id>" --issue 42 --on 41
hermes dk depends --loop "<loop-id>"
hermes dk depends --loop "<loop-id>" --issue 42 --waive 41
```

- **Declaring** checks that both numbers are issues of this repository, that 42 isn't 41, and
  that it closes no cycle (`a cycle: #42 → #41 → #40 → #42`). A number GitHub answers with another
  repository's issue (a transferred one) is refused (`is an issue of another repository`, exit
  `1`), and a prerequisite that now lives elsewhere is never read as met. It holds 42's next hand-off; a fix
  turn already queued is held at claim, launch and the broker's publish check until 41 is merged
  or waived (an unreadable dependency holds too, and `--waive` releases it); one already running
  isn't recalled.
- **Done means merged into the base**, on evidence: 41's own issue-fix PR merged into the base,
  41 closed by a commit the base contains (`Fixes #41` in the commit message), or any pull
  request of this repository whose description closes 41 (`Fixes #41`) merged into the base.
  That pull request must have merged after 41 was last reopened, if it was. One linked to 41 only
  in GitHub's sidebar is not seen. Closing 41 any other way isn't done, and 42 keeps waiting. A
  fact GitHub can't answer keeps it waiting too, and so does a timeline (comments included) of
  more than 300 entries when no commit settles it: waive that one.
- **While it waits**, labelling 42 spends no turn: one comment names the prerequisite, and
  `status` shows the wait. The watchdog sweep queues 42's fix from the base's current commit
  once every prerequisite is done, after re-checking that 42 is still eligible, and only once.
- **With no `--on` or `--waive`** it lists every dependency and whether it's met, and why, then
  every waiver as `#42 no longer waits on #41 — waived by
  operator at <time>` (`desktop` when it was waived from the Desktop page).
- **`--waive`** removes a dependency and records who waived it and when; the next sweep releases
  42 if nothing else holds it. A waiver never holds anything. Declaring the same dependency again
  holds 42 again and clears that waiver.

Dependencies, waivers and waits are kept in the loop's state directory and survive a restart. Exit
`1` means it was refused, and the line says why; `2` that it couldn't be answered.

An unreadable dependency record, including valid JSON malformed anywhere inside it (a key
that is not a positive issue number, an entry that is not a `{by, at}` record), is never read as
"none declared" or with that part left out: every issue's fix is
held (no comment is posted for it; `status` names the unreadable record) until the record can be
read again, and this command says `the issue dependency record could not be read` and exits `2`
without listing or writing anything. An unreadable waiver history only adds the line `waiver
history could not be read` to the list, and refuses a `--waive` (exit `2`) without removing the
dependency. A waive records the waiver first and removes the dependency after it, and a waiver is
never listed while the same dependency is declared, so an interrupted waive lists either nothing
or that waiver. If the removal cannot be written nothing is waived (exit `2`); if only the history
write fails, the waive is done and its line ends `the waiver could not be recorded in its
history` — unless the history still holds an older waiver of the same dependency (one a
redeclaration could not clear), when nothing is waived (exit `2`), so that older waiver is never
listed as this one.

The Desktop page's **Issue dependencies** section, its declare and waive actions and the PR
drawer's rows are described in [Operations](operations.md#confirmed-one-shot-actions-644). The
actions run the same checks as this command; a refusal writes nothing, and if the issue's
dependency record changes before you confirm, nothing is written.

<!-- flags:depends -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` |  | loop id (default: the only configured loop) |
| `--issue` | `ISSUE` |  | the issue that waits (with --on/--waive; alone: its list) |
| `--on` | `ON` |  | the prerequisite issue whose implementation must merge (one of `--on`, `--waive`) |
| `--waive` | `WAIVE` |  | remove this prerequisite from --issue (one of `--on`, `--waive`) |
<!-- /flags -->

### fix

<!-- usage:fix -->
Restart an issue's fix from a closed PR whose ruled round failed, or fix related issues in one PR.

```
usage: hermes dk fix --issue ISSUE [options]
```
<!-- /usage -->

Give exactly one of `--from-pr` and `--with`.

#### Fix related issues in one PR (`--with`)

One fixer turn fixes them all in one PR, so one merge closes all of them:

```bash
hermes dk fix --loop "<loop-id>" --issue 41 --with 42
hermes dk fix --loop "<loop-id>" --issue 41 --with 42 --with 43
```

The first issue (`--issue`) is the primary: its number names the run, the branch
(`diaktoros/issue-N`) and what `explain --pr N` follows. The other issues are its members.

Before it queues anything, it checks every issue, and says which one failed which check:
- it can be fixed now: open, by an allowed author, with the fix label;
- its declared dependencies are met;
- it isn't plan-first, and has no open question or plan from the fixer (fix that one on its own);
- it isn't in a fix run of its own or of another batch that is unfinished, or that waits on an
  answer to the fixer's question or comment;
- no open PR already says it fixes it.

The check and the enqueue are one step: two commands (or a command and a hand-off) can't both
pass it before either is queued.

The turn's prompt shows each member's title, body and maintainers' comments, and asks for one
change that fixes all of them. It is all or nothing: if the fixer can't fix one of them here, it
opens no PR and asks instead, naming the issue. The launch and the push check each member again,
as they check the primary, and the plan-first rule too: a member that was closed, lost its fix
label or became plan-first holds the whole batch, saying which.

The PR's title ends in every issue's number, as `(#12, #13)`, and it has one `Fixes #N` line per
issue, both written by the host; a description that closes any other
issue is refused. Its labels are the issues' labels together, with only the most urgent priority
(`P1` over `P2`). Once it is open, every member counts it as its fix (dependencies on a member read
it), and `explain --pr N` on any of them names the batch. A question or plan the fixer posts goes
on the primary; the answer resumes the same batch, its members checked again. While the batch runs
or waits on that answer, a member's own hand-off waits too: the watchdog sweep releases it once the
batch ends, to its own fix unless the batch's open PR fixes it.

#### Restart from a closed PR (`--from-pr`)

When a PR's ruled round ends in a second REJECT, it comes back to you. Close it, then run:

```bash
hermes dk fix --loop "<loop-id>" --issue 2025 --from-pr 2738
```

Its prompt shows both REJECTs of the ruled round, the one that granted it and the one that ended
it, each with its must-do list, as the list of what's still required. When the restarted fixer
asks a question or
posts a plan, or comments and a maintainer replies, the resumed turn is still a restart: the
checks below run again, and it starts from the same head. If it pushed its branch but stopped before
opening its PR, `hermes dk continue` opens that PR, saying which one it restarts. The closed PRs
GitHub lists for the same branch name, the one it restarts and any earlier fix of the issue the
ledger records, aren't taken for it.

Before it queues anything, it checks:
- the issue can still be fixed (open, by an allowed author, with the fix label);
- the PR is closed, not merged, and is that issue's fix: the loop's `diaktoros/issue-N` branch in
  this repository, against the loop's base, opened by the fixer;
- the run ledger holds the issue fix that opened it;
- its ruled round failed: the PR's newest ruling is a REJECT at its last head, made after its ruled
  round was granted on an earlier REJECT. A first REJECT, or an early escalation's, isn't one;
- the branch `diaktoros/issue-N` is gone.

The command never deletes the branch. A fix never overwrites one, so the command refuses while it
exists and prints the `gh api -X DELETE …` that removes it. The closed PR keeps its commits either
way (`refs/pull/M/head`).

The fix then runs like any issue fix, with three differences:
- it stays at the PR's head, not the base's tip;
- it is staged only while that PR is still closed at that head;
- its push builds on that head.

The new PR says `Restarts #M` and opens behind the base, which `update_behind` (or you) brings up
to date. It's a new PR, so its verdict cap starts fresh. Running the command again for the same
PR queues nothing new.

<!-- flags:fix -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` |  | loop id (default: the only configured loop) |
| `--issue` | `ISSUE` | **required** | the issue to fix (a batch's primary: its number names the branch) |
| `--from-pr` | `FROM_PR` |  | the closed PR to start from: its last head, with its REJECT rulings as the must-do list |
| `--with` | `ISSUE` (repeatable) |  | another issue the same PR fixes (repeat; at most 3 issues in all) |
<!-- /flags -->

### escalate

<!-- usage:escalate -->
Send one PR to the adjudicator now, whatever its verdict count.

```
usage: hermes dk escalate --pr PR [options]
```
<!-- /usage -->

Use it when the reviewer and the fixer are talking past each other, or you want to see a ruling. The PR gets the same breach marker and
isolated ruling turn a spent cap gives it, marked as your escalation, and it's parked at its
current head as if its cap were spent:
- the reviewer and the fixer start nothing more there;
- a review or fix already queued for that head is retired;
- the watchdog retries a pending delivery;
- `explain` shows it parked.

A new head (someone pushes) supersedes the escalation.

```bash
hermes dk escalate --loop "<loop-id>" --pr 12 --reason "the fix and the finding disagree on scope"
```

It's refused unless the loop has an adjudicator, and only for an open, ready PR by a fixer or a
review-only author that has at least one verdict, isn't approved at its head, isn't already awaiting
a ruling and has no turn running. For a review-only PR this is always a person's explicit request;
the ruling is advice to the operator, and the loop never pushes to or merges that branch. A
maintainer's own PR is eligible only when the maintainer is also review-only, since only then does
the reviewer give it a verdict to rule on.
The review-only verdict cap still waits for `review --another-round` (or, with
`review_only_rerequest_grants` on, a maintainer's re-request on GitHub); it does not automatically
escalate. Exit `1` means it was refused, and the line says why.

**With a turn running on a fixer's PR**, the escalation can't be written yet, and with unattended fixer
pushes on there is never a gap between one turn and the next (a review-only or
maintainer PR has no fixer turn, so there it is still refused until the turn ends). So it's recorded as **pending**
instead, and exits `0`:

- the running turn finishes normally;
- if the PR's next verdict requests changes, the adjudicator rules on that head in place of a
  fixer turn (a spent cap takes precedence, and is the ruling);
- if the next verdict approves the current head, the pending escalation is dropped, with a
  notice: there's nothing left to rule on;
- it lapses after 24 hours with no verdict, or when the PR closes;
- `explain` shows it while it's pending, and `--withdraw` cancels it.

```bash
hermes dk escalate --loop "<loop-id>" --pr 12 --withdraw
```

Desktop's escalate still refuses while a turn is running and points at this command.

<!-- flags:escalate -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` |  | loop id (default: the only configured loop) |
| `--pr` | `PR` | **required** | the pull request to escalate |
| `--reason` | `REASON` |  | why, for the ruling's record (one line) |
| `--withdraw` |  |  | cancel a pending escalation (one asked for while a run was in flight, waiting for the next changes-requested verdict) |
<!-- /flags -->


### regression

<!-- usage:regression -->
Link a later bug to the approved PR that shipped it, for the report; checked against GitHub.

```
usage: hermes dk regression --issue ISSUE --pr PR [options]
```
<!-- /usage -->

The loop records the link only as far as GitHub confirms it:
- `--issue` is an issue, not a pull request;
- `--pr` merged, and the issue was opened after that merge (an older bug is a pre-existing
  defect, not one this approval let through);
- the loop's reviewer approved the **merged head** itself: an approval of an earlier head, or one
  superseded by changes requested at that head, doesn't cover what merged.

The link keeps the approved head, the review and the resolved model of the review's run (from
the run ledger, `unknown` without one). Recording the same link again changes nothing.
`--retract` withdraws a link; it's kept as retracted and the report counts it apart.

```bash
hermes dk regression --loop "<loop-id>" --issue 90 --pr 72
hermes dk regression --loop "<loop-id>" --issue 90 --pr 72 --retract
```

Exit `1` means it was refused, and the line says why; `2` that GitHub or the ledger couldn't
answer, and nothing was recorded. In `report`, "approved, then broke" counts approved PRs, not
bug reports (three issues about one regression are one PR), with the links listed under it.

<!-- flags:regression -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` |  | loop id (default: the only configured loop) |
| `--issue` | `ISSUE` | **required** | the bug report (an issue opened after the PR merged) |
| `--pr` | `PR` | **required** | the merged pull request that introduced it |
| `--retract` |  |  | withdraw this link (kept as retracted) |
<!-- /flags -->

### trace

<!-- usage:trace -->
Dry-run one webhook through its gate: why it would (or would not) start a run.

```
usage: hermes dk trace --loop LOOP (--delivery DELIVERY | --payload PAYLOAD) [options]
```
<!-- /usage -->

A gate that declines an event exits quietly, and
GitHub shows the same `200 {"status": "ignored", "reason": "script"}` for every delivery,
declined or queued alike. `trace` replays one delivery through the **real** gate script, on a
temporary copy of this loop's home, and prints the gate's own reasons:

```bash
hermes dk trace --loop "<loop-id>" --delivery "<delivery-guid-or-id>" --admin-token "<hook-admin-login>"
hermes dk trace --loop "<loop-id>" --payload "<payload-json-file>" --event pull_request
```

- For `--delivery`, the GUID is on the hook's **Recent Deliveries** page on GitHub (repo →
  Settings → Webhooks → the hook → Recent Deliveries). On a loop with `ingress: app-webhook`
  there are no repo hooks: the delivery comes from the App's own log (the App's settings →
  Advanced → Recent Deliveries), read with the App's key, and runs through the App's dispatcher
  (`gate_app.py`).
- For `--payload`, the event is read from the payload's shape unless `--event` names it, and
  picks the gate: `pull_request`, `branch_protection_rule` and `repository_ruleset` the
  reviewer's; `pull_request_review` and `check_suite` the fixer's; `issues` and `issue_comment`
  the triage gate (refused when the loop has no triage route). An optional event whose setting
  (`ci_webhook`, `comment_webhook`, `protection_webhook`) is off is declined by its gate, which
  names the setting. With `ingress: app-webhook` and no `--route`, the App's dispatcher picks the
  gate from the payload itself, whatever `--event` says.

The last line is the outcome: `would start a reviewer run` (or `would queue a … run`),
`held — <why>` or `declined — <why>`. Anything the gate would send out (GitHub writes, a run
starting, a notice) is listed as `would …` and never done. Your real state is untouched.

When a triage still looks wrong, see
[an issue opened and nothing was labelled](troubleshooting.md#an-issue-opened-and-nothing-was-labelled).

<!-- flags:trace -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` | **required** | loop id (its config file name; `list` shows them) |
| `--delivery` | `DELIVERY` |  | a recorded delivery to this loop's hooks: GitHub's numeric id or the X-GitHub-Delivery GUID (one of `--delivery`, `--payload`) |
| `--payload` | `PAYLOAD` |  | a webhook payload JSON file instead (one of `--delivery`, `--payload`) |
| `--event` | `pull_request` \| `pull_request_review` \| `issues` \| `check_suite` \| `issue_comment` \| `branch_protection_rule` \| `repository_ruleset` |  | with --payload: the event it was (default: read from the payload) |
| `--route` | `ROUTE` |  | the route it was sent to (default: from the delivery's hook, or the event) |
| `--admin-token` | `ADMIN_TOKEN` |  | login whose credential can read hook deliveries: a token with admin:repo_hook or repo, or a GitHub App with Webhooks: Read |
<!-- /flags -->

### retry

<!-- usage:retry -->
Re-arm a PR's isolated run that failed before any GitHub write (refuses one that may have written).

```
usage: hermes dk retry --loop LOOP [options]
```
<!-- /usage -->

A turn that failed before writing anything retries on its own, a shadow turn excepted (see
[capacity, time and recovery](concepts.md#capacity-time-and-recovery)). A turn its model provider
refused (Hermes's safety-filter answer ending the turn's output; the same words quoted in a
tool's output don't count) gets two attempts (see
[a turn failed](troubleshooting.md#a-turn-failed-is-waiting-or-was-retried)).
`retry` re-arms such a turn once it has ended `failed`, for example after you raised its turn
budget or fixed its model.

It selects the newest offerable ledger head (a GitHub PR read breaks a supersession tie).
`--run` re-arms that one run instead, at its own head, whatever else is newer: the form a
superseded issue fix's error names for the run that holds the tip.
It can re-arm `failed`, `waiting`, push-policy-cancelled and [`cancel`](#cancel)led turns, and a
reviewer turn stopped for the shadow review it owes and could not have (see
[shadow](configuration.md)), not arbitrary cancellations. `status`, `explain` and the Desktop's
Retry offer the same turns.
`--seat triage` / `issue_fixer` use an issue number in `--pr`, despite that option's PR wording. A run that **may have written** (it posted a review,
pushed, or ended `uncertain`) is never replayed: `retry` refuses it and prints how to inspect
and reconcile it instead.

Use `--clear-hold` once the seat's provider is back, or after you switch its model (see
[pacing](operations.md#pacing-usage-windows-and-daily-caps)). The account is the provider,
endpoint and profile, with no model in it, so a model switch alone doesn't end the hold. It
clears every hold on the seat's profile, a provider's own 429 window too, with the outage and
provider-failure counts behind it. Then it makes this loop's runs held on a closed account due
now, on every seat of that profile, and starts a worker. A turn that meets the same outage or
429 holds the account again. A seat the loop doesn't have (an adjudicator with no route, triage
that is off) has no account: the command refuses and clears nothing. A run held before its seat was
turned off stays queued, and its next step and `held` notice say so: drop it with
[`cancel --run`](#cancel), or set the seat up again and then clear the hold. An adjudicator with a route
and no profile named runs as `default`, so that is the profile it reopens. An account whose hold
had already lapsed but whose outage strikes or failure count were still there is named too
(`no live hold; its counts reset`): those counts would have doubled the next outage window or
held the next failure at once. `nothing to clear` means there was none.

```bash
hermes dk retry --loop "<loop-id>" --seat fixer --clear-hold
```

<!-- flags:retry -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` | **required** | loop id (its config file name; `list` shows them) |
| `--pr` | `PR` |  | the pull request whose failed run to re-arm (required unless --clear-hold) |
| `--seat` | `reviewer` \| `fixer` \| `adjudicator` \| `triage` \| `issue_fixer` \| `shadow` |  | only that seat's run (default: whichever failed at the PR's newest head; a shadow run only when named) |
| `--run` | `RUN` |  | only this run of the PR (`status` lists it), at its own head |
| `--clear-hold` |  |  | with --seat: reopen the account that seat draws on (a provider outage or usage-window hold) and run its held turns now, e.g. after switching its model; with --pr, then re-arm that PR's run too |
<!-- /flags -->

### redrive

<!-- usage:redrive -->
Run a gate failure's stored event again, past the watchdog's three re-drives; the gate reads the live PR first, so an old event starts nothing.

```
usage: hermes dk redrive ID
```
<!-- /usage -->

When a reviewer or fixer gate fails, the watchdog runs its event again up to three times, then
gives up. `redrive` runs the stored event once more, whether or not GitHub ever delivered it (the
host recovers some review requests itself, and GitHub can't redeliver those):

```bash
hermes dk redrive "<gate-failure-id>"
```

The id is in the watchdog's alert and in `hermes dk explain`. The gate reads the pull request as
it is now, so an event for a replaced or already reviewed head starts nothing and is settled.
It exits 0 when the event completed, 1 when it failed again, and 2 when nothing was run: an
unknown or settled id, no stored payload, a paused loop or one whose pause flag can't be read, or
a sweep already running it. The failure stays open then, also when the loop is paused meanwhile.

<!-- flags:redrive -->
No flags.
<!-- /flags -->

### unstick

<!-- usage:unstick -->
Do the next step a stuck PR is owed (queue or re-arm its fix or review turn), or say whose move it is; posts nothing, spends no verdict.

```
usage: hermes dk unstick --pr PR [options]
```
<!-- /usage -->

It reads the PR live, then:

- **Changes requested at the head** (its own, or one carried over a base merge): a fix turn at the
  head that ended is re-armed when `retry` would re-arm it; when it wouldn't, the line says why.
  With no fix turn at the head, one is queued. When it keeps
  [a finding open fix after fix](concepts.md#when-a-finding-stays-open-fix-after-fix), or all it
  leaves open is what the reviewer [could not check](concepts.md#what-the-reviewer-could-not-check),
  it goes for a ruling instead.
- **No verdict at the head**, and no review turn of any kind queued or running there: it finds
  the review turn the reviewer gate would queue (a fresh review, or the one a dismissal or a
  retarget asks for). If that turn ended, it is re-armed when `retry` would re-arm it, even after
  the redeliveries that the gate allows have run out; when it wouldn't, the line says why. With
  no turn there yet, the review request is delivered to the reviewer gate, as the watchdog's sweep
  delivers one, and the gate queues it. A PR moved off a stacked base at the same commit, before
  any gate has recorded the move, counts as having no verdict: reviews from before the move don't.
- **Anything else:** nothing is done, and the line says whose move it is and the command to run.
  That covers a turn already queued or running, an approval, a maintainer's hold, a pending
  ruling, a spent cap (`escalate`), a review-only author's move or review cap
  (`review --another-round`), and a loop with fixer pushes off.

Nothing is posted on GitHub and no verdict is spent: each step only queues or re-arms a turn, and
the loop's gates and claims still decide it. Exit
`0` when a step was taken, `1` when nothing is the loop's to do, `2` when the PR could not be read
or the step failed.

```bash
hermes dk unstick --loop "<loop-id>" --pr 12 --dry-run
hermes dk unstick --loop "<loop-id>" --pr 12
```

<!-- flags:unstick -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` |  | loop id (default: the only configured loop) |
| `--pr` | `PR` | **required** | the pull request to unstick |
| `--dry-run` |  |  | only say the step it would take |
<!-- /flags -->

### cancel

<!-- usage:cancel -->
Stop a queued, blocked (not admitted yet), waiting or running isolated run (only `retry` re-arms it).

```
usage: hermes dk cancel --loop LOOP [options]
```
<!-- /usage -->

A redelivered event or a watchdog sweep does not re-arm a cancelled run, and a new head queues a
fresh run as usual.

- **Not started yet** (pending, blocked, waiting, claimed): cancelled at once, unless it already
  holds any write-ahead record: a review receipt, a push intent or confirmation, a ruling, a
  dispute, a CI-fix or conflict-resolution decline, a fixer's answers comment (not one refused
  before its POST, #2320, or by GitHub), a triage result, an issue fix, or a reviewer-filed issue whose
  outcome is unknown. Then it ends `uncertain` instead and is never replayed, and the output
  says `after it may have written`. Inspect and reconcile it; don't `retry` it.
- **Launching or running:** the worker that owns the turn stops it, within a few seconds. It
  kills the sandbox the same way the turn budget does, and frees the seat. An adjudicator's
  breach marker is handed back. The command waits up to 30 seconds and prints how the run ended.
  From the moment the stop is asked, a reviewer turn's review receipt is refused, so a review it
  had not begun to post is never posted while the stop lands. Cancelling a turn already
  being stopped for the shadow review it owes makes the stop yours: an event no longer re-arms it.
  If the turn had already started writing (any of the write-ahead records above), the run
  ends `uncertain` rather than `cancelled`. It's never replayed, so inspect and reconcile it.
  If the owning worker is already gone (its lease expired), nothing reads the request; the
  next recovery sweep (`recover()`) ends the run the same way: `cancelled` when nothing was
  written, freeing the seat and handing back an adjudicator's breach marker as the worker
  would, and `uncertain` (naming the cancel, the seat still held) after a write-ahead
  record. That cleanup touches only what the lost launch itself took: the seat claim and the
  marker carry the launch that took them, so a `retry` that has relaunched the run in the
  meantime keeps its claim, its in-flight mark (cleared only together with the lost launch's
  own claim, in one step) and its `adjudicating` marker, and a marker the lost launch never
  started (a gateway's, another run's) is left alone. An expired lease does
  not prove the turn stopped, so this happens only when the run's recorded process is provably
  gone (the check `reconcile` uses). A live or unrecorded process, or a fixer run with a push
  intent, stays `uncertain` in quarantine, holding its PR, until `reconcile`.
- **Already finished** (succeeded, failed, cancelled, uncertain): refused, with its state.

`--pr` alone includes the shadow run, and lists each run it cancels. An open run at an older head
is left alone, because the claim supersedes it. `status` and `explain` show a cancelled run as an
operator's cancel, with the `retry` that re-arms it.

The Desktop page's **One-shot actions** section has the same cancel (*Cancel runs*, the confirmed
`cancel` action). Its preview names the runs it would stop; if any of them starts, ends or appears
before you confirm, the confirmation is stale and nothing is cancelled. A `partial` outcome means a
running turn's stop was requested, not that it finished.

<!-- flags:cancel -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` | **required** | loop id (its config file name; `list` shows them) |
| `--run` | `RUN` |  | the run id to cancel (`status` lists it) |
| `--pr` | `PR` |  | cancel every open run at this PR's current head (an issue number for triage and issue_fixer) |
| `--seat` | `reviewer` \| `fixer` \| `adjudicator` \| `triage` \| `issue_fixer` \| `shadow` |  | with --pr: only that seat's run |
<!-- /flags -->

### continue

<!-- usage:continue -->
Finish a half-written issue fix: inspect GitHub and complete only the missing stage (never pushes).

```
usage: hermes dk continue --loop LOOP --run RUN [options]
```
<!-- /usage -->

It compares the run's `issue_fixes` record with GitHub (branch head, PRs for the branch,
requested reviewers and reviews), then does only the missing stage: open the PR, request the
review. It **never pushes**, so nothing is pushed twice. If the records and GitHub disagree (a
branch at another head, two PRs, a closed PR, an unreadable read) the run stays quarantined and
the command prints what it found.

Before any stage writes, `continue` re-authorizes the fix against live policy exactly as the
seat's own `open_pr` is (`broker.issue_prs.authorize_issue_fix`): issue fixes must still be on (the
operator's switch, which needs `unattended_fixer_push`), the reader, reviewer and fixer must be
distinct verified accounts, and the issue must still be an open issue by an allowlisted author with
the maintainer's fix label and no unmet prerequisite. Opening the PR also obeys the seat's
plan-first rule: a `plan-first` issue, or one whose body is past 4,000 characters, with no
plan a maintainer approved with `/loop approve`, is refused. A refusal keeps the run quarantined and is
printed (also by `--dry-run`): "not authorized now" when policy refuses, "could not be checked
now" when GitHub could not be read for the issue (an outage); with no stage left to
write, nothing is checked and the run is only recorded and released.

The plan-first rule is checked on the same issue read that authorizes the fix, so a label added in
between cannot slip through, and a missing local approval record refuses too.
To recover, `--post-plan` posts one
fixer comment on the issue presenting the pushed branch (a compare link) as the plan, ending
with the `/loop approve` line, and opens a plan ask tied to the run (it counts toward the
issue's three asks and is refused while another ask is open). The ask is reserved before the
comment is posted, under the lock the seat's own `--ask` uses, so two `--post-plan` calls, or one
and a fixer turn, never both post. If the comment's outcome is unknown or its ask could not be
recorded, the reservation stays open as pending (`status` says so; no reply resolves it, and no
other ask can start): run `--post-plan` again, which adopts the run's comment if GitHub has it
(found by a hidden marker naming the run) and posts only if not. That holds even after the run
stops being refused only for want of a plan: when the label is removed, the body
shortened, the branch moved or any other conflict appears, `--post-plan` refuses to post but
still settles the run's own reservation first. With no comment of the run on the issue, the
reservation is dropped and does not count toward the three asks. With one, and the plan no
longer required (the issue, as read now, has no `plan-first` label and no large body, or is
closed), the ask is closed (still counted), even if another conflict such as a moved branch
also stands. If the issue still asks for a plan (or cannot be read) and another conflict stands,
the comment is adopted so `/loop approve` resolves it. If the comments cannot be read it stays
pending in that case, so run `--post-plan` again; when no plan is needed any more it is closed
and stays counted, since its comment may be on the issue. When `continue` opens the run's PR, or
finds it already open, it closes the run's own plan ask the same way, before the review
request, so a failed review request does not leave it open. If closing it fails (the state
cannot be written), `continue` still completes the review request and records the run, exits
non-zero and says so; run `continue` again to close the ask. Another run's ask, or the fixer
seat's, is never touched. The sweep resolves or closes only the exact ask whose replies it read:
if that ask was closed and another opened meanwhile, the old reply is ignored.
The watchdog sweep or the comment
webhook reads a maintainer's `/loop approve` after it, records the approval and, since the
branch is already pushed, queues no new fix turn; run `continue` again to open the PR.

A review counts as given only when the reviewer has a verdict (approval or change request) at the
PR's **current head**, the gate's own rule: a verdict at an older head does not hide a head nobody
has reviewed. With a **GitHub App reviewer** GitHub cannot be asked for a review (it answers 201
and records nothing, so `requested_reviewers` stays empty), and the stage is named
`deliver_review`, not `request_review`: the host delivers the review to the reviewer gate itself
(the watchdog's sweep backstops it), and `continue` says "delivered" or "not delivered", never
"requested". Only a verdict at the current head shows an App's handoff happened; without one the
stage always runs.

```bash
hermes dk continue --loop "<loop-id>" --run "<run-id>" --dry-run
hermes dk continue --loop "<loop-id>" --run "<run-id>"
```

A reply `continue <run-id>` is honoured only from a login in `maintainers`; any other
sender is ignored. It needs a chat gateway that hands the reply to `continue_run.from_chat`;
this repository ships no such gateway hook, so only the CLI fires today.

<!-- flags:continue -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` | **required** | loop id (its config file name; `list` shows them) |
| `--run` | `RUN` | **required** | the issue-fix run id (`status` lists it) |
| `--dry-run` |  |  | only inspect and say what the next step would be |
| `--post-plan` |  |  | for a run refused only for want of an approved plan (plan-first): post its pushed branch on the issue as the plan to approve |
<!-- /flags -->

### drain

<!-- usage:drain -->
Start a queued run once its seat is free.

```
usage: hermes dk drain --loop LOOP [options]
```
<!-- /usage -->

Starts a queued turn now, if its seat has room, instead of waiting for the next watchdog sweep.
Turns queue when a seat is already busy (see `concurrency`).

It delegates to `scripts/watchdog.py --drain` and can mutate queues, reconcile routes and
launch workers. It still respects live PR state, runtime availability, pacing, seat capacity
and fixer-push policy; it does not force a blocked turn or wait for completion.

<!-- flags:drain -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` | **required** | loop id (its config file name; `list` shows them) |
| `--seat` | `reviewer` \| `fixer` | `reviewer` | which seat's queue to drain |
<!-- /flags -->

### observer

<!-- usage:observer -->
List or settle uncertain observer notices.

```
usage: hermes dk observer --loop LOOP [options]
```
<!-- /usage -->

An `uncertain` notice is one whose POST may have landed, so it is never re-sent on its own and
stays owed (blocking some host changes) until a person checks the chat and settles it. See [Receipts and retries](observer.md#receipts-and-retries).

```bash
hermes dk observer --loop "<loop-id>" --list
hermes dk observer --loop "<loop-id>" --settle KEY --delivered
hermes dk observer --loop "<loop-id>" --settle KEY --not-delivered
```

<!-- flags:observer -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` | **required** | loop id (its config file name; `list` shows them) |
| `--list` |  |  | list the uncertain notices (default) |
| `--settle` | `KEY` |  | settle one uncertain notice after checking the chat by hand |
| `--delivered` |  |  | with --settle: it arrived; record a receipt, send nothing |
| `--not-delivered` |  |  | with --settle: it did not arrive; the next sweep retries it once with its original delivery id |
<!-- /flags -->

---

## Housekeeping

### cleanup

<!-- usage:cleanup -->
Reclaim local disk for finished PRs.

```
usage: hermes dk cleanup --loop LOOP [options]
```
<!-- /usage -->

Gives a finished PR's disk space back: review checkouts, build directories, logs and locks under
the loop's clone and its `roots`. A merged PR can leave gigabytes behind. Branch checkouts (your
own working copies) are never touched.

```bash
hermes dk cleanup --loop "<loop-id>" --dry-run
hermes dk cleanup --loop "<loop-id>"
hermes dk cleanup --loop "<loop-id>" --pr 12
```

Closing a PR also runs cleanup for it automatically.

**Destructive boundary.** There is no confirmation prompt. It removes detached PR worktrees and
PR-named directories only within configured roots, plus associated state; it does not delete
GitHub PRs or remote branches. Broad roots are refused but dedicated roots still authorize
recursive deletion. Review [Operations](operations.md) and [Security](security.md) first.

<!-- flags:cleanup -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` | **required** | loop id (its config file name; `list` shows them) |
| `--pr` | `PR` |  | clean one closed PR (default: sweep every closed PR the clone knows about) |
| `--dry-run` |  |  | list what would be removed, remove nothing |
<!-- /flags -->

### uninstall

<!-- usage:uninstall -->
Remove a loop: its repo hooks, cron job, routes and config (refuses rather than leave live hooks).

```
usage: hermes dk uninstall --loop LOOP [options]
```
<!-- /usage -->

It is the reverse of `init`, and removes the gate shims too. The watchdog job goes only when no
other loop still needs it.

Without `--purge` the state directory is kept, as the loop's record (findings, held pull
requests, fix history), with one exception: the pause flag is removed, along with the arming
time kept beside it. A pause is about the install that had it, and a later install of the same
id does not inherit it. `--keep-config` leaves the flag, since the loop is still configured.

```bash
hermes dk uninstall --loop "<loop-id>" --admin-token "<hook-admin-login>"
```

It undoes the parts that need the config first. If any of them cannot be undone (say, deleting a
hook is refused), it stops, keeps the config so you can retry, and prints the commands that
finish the job. `--keep-config` removes everything except the config file and the pause flag.

`uninstall` is also how a loop whose install did not finish is taken back (see [`init`](#init)):
it is the one command allowed to load such a loop. Its marker goes with its config, so with
`--keep-config` the loop stays marked and unrun.

**Destructive options.** There is no uninstall dry-run or confirmation.
`--keep-hooks` explicitly leaves live hooks posting to removed routes; it is not a safe pause.
`--purge` is allowed only for the default, plain nonsymlink loop state directory, refuses a busy
working seat, and conflicts with `--keep-config`; custom state must be inspected/removed
separately. Uninstall is staged, not atomic: already deleted hooks/jobs stay gone after a later
failure. Credential files, profiles and the shared run ledger are not purged. Stop/verify active
workers separately; ordinary uninstall does not cancel every live turn.

<!-- flags:uninstall -->
| flag | value | default | what it does |
| --- | --- | --- | --- |
| `--loop` | `LOOP` | **required** | loop id (its config file name; `list` shows them) |
| `--keep-config` |  |  | remove hooks, cron job and routes but keep the loop config file |
| `--admin-token` | `ADMIN_TOKEN` |  | login whose credential can delete hooks: a token with admin:repo_hook or repo, or a GitHub App with Webhooks: Read and write |
| `--keep-hooks` |  |  | leave the repo hooks live (explicit opt-out) |
| `--purge` |  |  | also delete the loop's default state directory |
<!-- /flags -->
