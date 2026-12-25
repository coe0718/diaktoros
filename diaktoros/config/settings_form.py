"""The plugin settings form (#676): its schema, the defaults it gives a new loop, and the push
``apply`` makes of it onto an existing one.

What the form holds is plugin-level and per Hermes profile; a loop's own file stays its effective
configuration. The rules a value must pass are the core's (``config.check_*``), called through
the package so a test that patches one reaches this module too.
"""
from __future__ import annotations

from .. import config, util
from ..config import blocks
from ..config import lists
from ..config import prices


# Plugin-level settings: the one definition of the form. The desktop's Capabilities → Plugins form
# renders `config_schema` from plugin.yaml, and that block is generated from this table during
# development (`python3 tests/plugin_schema.py --write`, #3311), never at plugin startup; the CLI
# reads this table directly, without a YAML parser (the package is stdlib-only on purpose).
# `tests/test_plugin_schema.py` fails when the checked-in block differs from this table.
SETTINGS_SCHEMA: dict = {
    "cap": {"label": "Review cap (verdicts)", "type": "int", "default": 3,
            "description": "Verdicts before the loop stops and hands the PR to an adjudicator "
                           "(cap - 1 fixes)"},
    "reviewer_concurrency": {"label": "Reviews at once", "type": "int", "default": 1,
                             "description": "Reviews that may run at once; everything above this "
                                            "queues. Above 1 needs a clone path or the isolated worker's runtime file (`setup` writes it), so each run gets "
                                            "its own sandbox."},
    "fixer_concurrency": {"label": "Fixes at once", "type": "int", "default": 1,
                          "description": "Fixes that may run at once; everything above this queues"},
    "shadow_concurrency": {"label": "Shadow reviews at once", "type": "str", "default": "",
                           "description": "Shadow reviews (#218) that may run at once, a whole "
                                          "number >= 1; everything above this queues. Takes "
                                          "effect only while the loop has a shadow profile. Blank "
                                          "= not set here: the loop keeps its own value (default: "
                                          "1, serialized)"},
    "triage_concurrency": {"label": "Issue triages at once", "type": "str", "default": "",
                           "description": "Issue triages that may run at once, a whole number "
                                          ">= 1; everything above this queues. Takes effect only "
                                          "while the loop has issue triage on. Blank = not set "
                                          "here: the loop keeps its own value (default: 1, "
                                          "serialized)"},
    "clone": {"label": "Clone path (optional with the runtime file)", "type": "str", "default": "",
              "description": "Local clone the runs isolate from; above 1 it is required unless the isolated worker's runtime file exists, because a "
                             "parallel run in a shared checkout produces wrong verdicts"},
    "base": {"label": "Base branch", "type": "str", "default": "main",
             "description": "Base branch the loop watches"},
    "grace_min": {"label": "Watchdog grace (minutes)", "type": "int", "default": 35,
                  "description": "Minutes a quiet PR may sit before the watchdog speaks"},
    "ttl_min": {"label": "Seat slot TTL (minutes)", "type": "int", "default": 45,
                "description": "Minutes a seat slot survives — the backstop for a run that died "
                               "without a verdict"},
    "inflight_ttl_min": {"label": "In-flight mark TTL (minutes)", "type": "int", "default": 10,
                         "description": "Minutes an in-flight mark blocks a second run at the "
                                        "same head"},
    "turn_budget_s": {"label": "Turn budget (seconds)", "type": "int", "default": 900,
                      "description": "Wall-clock seconds one isolated seat turn may run: Hermes's "
                                     "--run-budget, and the sandbox is killed shortly after. A "
                                     "real review builds and tests, so keep it generous "
                                     "(60-14400)"},
    "reply_settle_seconds": {"label": "Reply settle (seconds)", "type": "int", "default": 120,
                             "description": "Seconds a fix turn woken by a maintainer's reply "
                                            "waits before it starts, so a close right after the "
                                            "reply costs no turn (0-3600; 0 = start at once)"},
    "host": {"label": "Webhook host", "type": "str", "default": "",
             "description": "Your gateway's public webhook origin (required to create GitHub hooks)"},
    "reviewer_profile": {"label": "Reviewer's Hermes profile", "type": "str", "default": "",
                         "description": "Profile the reviewer seat runs as. Blank = not set here: "
                                        "a new loop still needs one, and it must differ from the "
                                        "fixer's"},
    "fixer_profile": {"label": "Fixer's Hermes profile", "type": "str", "default": "",
                      "description": "Profile the fixer seat runs as. Blank = not set here: a new "
                                     "loop still needs one, and it must differ from the reviewer's"},
    "reviewer_login": {"label": "Reviewer's GitHub login", "type": "str", "default": "",
                       "description": "GitHub login the reviewer seat acts as — the login the "
                                      "review route serves. Must be in the loop's reviewers "
                                      "allowlist. Blank = not set here"},
    "fixer_login": {"label": "Fixer's GitHub login", "type": "str", "default": "",
                    "description": "GitHub login the fixer seat acts as. Must be in the loop's "
                                   "fixers allowlist. Blank = not set here"},
    "adjudicator_profile": {"label": "Adjudicator's Hermes profile (optional)", "type": "str",
                            "default": "",
                            "description": "Profile that rules when the verdict budget is spent. "
                                           "Blank = not set here: a loop with no adjudicator route "
                                           "is left exactly as it is"},
    # Token *paths* only. A token value typed into a settings form would be stored in plain text in
    # a config file this plugin never owns, so these keys hold where the PAT lives — never the PAT.
    "reviewer_token_file": {"label": "Reviewer's token file (path only)", "type": "str",
                            "default": "",
                            "description": "Absolute path (~ allowed) to the file holding the "
                                           "reviewer login's GitHub PAT — the path only, never the "
                                           "token itself. Must be your own mode-600 regular file. "
                                           "Blank = not set here"},
    "fixer_token_file": {"label": "Fixer's token file (path only)", "type": "str", "default": "",
                         "description": "Absolute path (~ allowed) to the file holding the fixer "
                                        "login's GitHub PAT — the path only, never the token "
                                        "itself. Must be your own mode-600 regular file. Blank = "
                                        "not set here"},
    "adjudicator_login": {"label": "Adjudicator's GitHub login (optional)", "type": "str",
                          "default": "",
                          "description": "Optional fourth account the ruling is also posted as, "
                                         "as a PR comment. Must differ from the reader and both "
                                         "seats, with its own credential (a PAT file, or a GitHub App). Lands only on a loop "
                                         "with an adjudicator route. Blank = not set here"},
    "adjudicator_token_file": {"label": "Adjudicator's token file (path only, optional)",
                               "type": "str", "default": "",
                               "description": "Absolute path (~ allowed) to the file holding the "
                                              "adjudicator login's GitHub PAT — the path only, "
                                              "never the token itself. Must be your own mode-600 "
                                              "regular file, not shared with any other login. "
                                              "Blank = not set here"},
    "reviewer_app_id": {"label": "Reviewer's GitHub App id",
                              "type": "str", "default": "",
                              "description": (
                                  "Positive ASCII decimal App id (at most 20 digits), paired with this seat's App key "
                                  'file and bot login. Blank pair = not set here. A complete pair selects App, never PAT.'
                              )},
    "reviewer_app_key_file": {"label": "Reviewer's App key file (path only)",
                              "type": "str", "default": "",
                              "description": (
                                  'Absolute path (~ allowed) to your mode-600 regular private-key file; the path '
                                  'only, never the key itself. Set with the App id. Blank pair = not set here.'
                              )},
    "fixer_app_id": {"label": "Fixer's GitHub App id",
                              "type": "str", "default": "",
                              "description": (
                                  "Positive ASCII decimal App id (at most 20 digits), paired with this seat's App key "
                                  'file and bot login. Blank pair = not set here. A complete pair selects App, never PAT.'
                              )},
    "fixer_app_key_file": {"label": "Fixer's App key file (path only)",
                              "type": "str", "default": "",
                              "description": (
                                  'Absolute path (~ allowed) to your mode-600 regular private-key file; the path '
                                  'only, never the key itself. Set with the App id. Blank pair = not set here.'
                              )},
    "adjudicator_app_id": {"label": "Adjudicator's GitHub App id",
                              "type": "str", "default": "",
                              "description": (
                                  "Positive ASCII decimal App id (at most 20 digits), paired with this seat's App key "
                                  'file and bot login. Blank pair = not set here. A complete pair selects App, never PAT.'
                              )},
    "adjudicator_app_key_file": {"label": "Adjudicator's App key file (path only)",
                              "type": "str", "default": "",
                              "description": (
                                  'Absolute path (~ allowed) to your mode-600 regular private-key file; the path '
                                  'only, never the key itself. Set with the App id. Blank pair = not set here.'
                              )},
    "reviewer_max_steps": {"label": "Reviewer's agent steps per turn", "type": "str", "default": "",
                           "description": "Agent steps one reviewer turn may take, 8-200. Blank = "
                                          "not set here: the loop keeps its own value or the "
                                          "role default"},
    "fixer_max_steps": {"label": "Fixer's agent steps per turn", "type": "str", "default": "",
                        "description": "Agent steps one fixer turn (and an issue fix) may take, "
                                       "8-200. Blank = not set here: the loop keeps its own value "
                                       "or the role default"},
    "reviewer_daily_tokens": {"label": "Reviewer's daily token budget", "type": "str", "default": "",
                              "description": "Tokens (in + out) the reviewer may spend per local "
                                             "day, a whole number. Once spent, the next turn "
                                             "waits for midnight; a turn in flight is not "
                                             "killed. Counted by the inference proxy from what "
                                             "the provider reports. Blank = not set here: the "
                                             "loop keeps its own value (default: no budget)"},
    "shadow_daily_tokens": {"label": "Shadow reviews' daily token budget", "type": "str",
                            "default": "",
                            "description": "Tokens (in + out) shadow reviews (#218) may spend per "
                                           "local day, a whole number. Once spent, the next "
                                           "shadow waits for midnight; a review in flight is not "
                                           "killed. Blank = not set here: the loop keeps its own "
                                           "value (default: no budget)"},
    "fixer_daily_tokens": {"label": "Fixer's daily token budget", "type": "str", "default": "",
                           "description": "Tokens (in + out) the fixer, and issue fixes, may "
                                          "spend per local day, a whole number. Once spent, the "
                                          "next turn waits for midnight; a turn in flight is not "
                                          "killed. Blank = not set here: the loop keeps its own "
                                          "value (default: no budget)"},
    "auto_fix_labels": {"label": "Auto-fix labels (comma-separated)", "type": "str", "default": "",
                        "description": "Triage labels (from triage.labels) that hand an issue to "
                                       "the fixer without a maintainer, e.g. P3, documentation. "
                                       "Needs the loop's triage.fix_label. P0-P2 are never "
                                       "auto-offered. Blank = not set here: the loop keeps its "
                                       "own value (empty by default: person-only trigger)"},
    "auto_fix_daily": {"label": "Auto-fix daily cap (issues)", "type": "str", "default": "",
                       "description": "Automatic issue fixes per loop per local day, 1-1000 "
                                      "(default 25). Needs the loop's triage.auto_fix_labels. "
                                      "Blank = not set here: the loop keeps its own value or "
                                      "the default"},
    "fix_daily_turns": {"label": "Issue-fix daily cap (turns)", "type": "str", "default": "",
                        "description": "Issue-fix turns per local day, 1-1000. Needs issue triage "
                                       "on for the loop; without triage.fix_label it is kept but "
                                       "inert. Blank = not set here: the loop keeps its own "
                                       "value or the default"},
    "review_only": {"label": "Review-only authors (comma-separated)", "type": "str",
                    "default": "",
                    "description": "GitHub logins whose PRs the reviewer reviews but the fixer "
                                   "never touches: a changes-requested verdict goes back to the "
                                   "author. Not a fixer or a reviewer. Blank = not set here"},
    "maintainers": {"label": "Maintainers (comma-separated)", "type": "str", "default": "",
                    "description": "GitHub logins trusted to direct the loop, triage on or off: "
                                   "their comments reach the seats, their re-request starts a "
                                   "fresh review, their fix label hands an issue to the fixer. "
                                   "The reader's login counts too. Blank = not set here"},
    "operator_agents": {"label": "Operator agents (comma-separated)", "type": "str",
                        "default": "",
                        "description": "GitHub logins of agents that post as the operator's own "
                                       "account (an assistant, a docs or bug-hunting agent). Their "
                                       "comments reach the seats as maintainer data, labelled "
                                       "operator agent; not a fixer, a reviewer or another seat's "
                                       "account. Blank = not set here"},
    "review_only_cap": {"label": "Review-only verdict cap", "type": "str", "default": "",
                        "description": "Verdicts the reviewer may give one review-only PR before it "
                                       "stops until a maintainer grants another round, a whole "
                                       "number 1-1000. Blank = not set here: the loop's own value, "
                                       "else the review cap"},
    "review_only_rerequest_grants": {"label": "A maintainer's GitHub re-request grants a round",
                                     "type": "bool", "default": False,
                                     "description": "Off (default): at a review-only PR's verdict "
                                                   "cap only `hermes dk review --another-round` "
                                                   "grants one more verdict. On: a maintainer's "
                                                   "re-request of the reviewer on GitHub (the web "
                                                   "or mobile app) at the cap grants it too, under "
                                                   "the same rules: one verdict at that head, "
                                                   "never for a head that already has one, and an "
                                                   "urgent granted notice says who granted it, at "
                                                   "once. At the cap the host removes the "
                                                   "reviewer's pending request, as the fixer seat, "
                                                   "since GitHub sends nothing for a re-request of "
                                                   "a reviewer still pending (#2620). GitHub "
                                                   "can't tell a person's click from a token's "
                                                   "call, so anything holding a maintainer's token "
                                                   "(an agent posting as you) can grant a round. "
                                                   "Needs a reviewer GitHub can request (not a "
                                                   "GitHub App), and an observer feed whose "
                                                   "events include granted: without one, a "
                                                   "re-request grants nothing"},
    "observer_weekly_report": {"label": "Weekly report (weekday and UTC time)", "type": "str",
                               "default": "",
                               "description": "When the observer feed gets the week's report: a "
                                              "weekday and a UTC time like 'mon 09:00'. Needs the "
                                              "loop's observer feed. 'off' turns it off. Blank = "
                                              "not set here: the loop's own value, else none"},
    "observer_events": {"label": "Observer feed events (comma-separated)", "type": "str",
                        "default": "",
                        "description": "Which transitions the observer feed sends, e.g. "
                                       "'approved, escalation, shadow', from the event names in "
                                       "the observer docs (shadow: what the shadow review "
                                       "decided at an approved head). Needs the loop's "
                                       "observer feed. An unknown name is refused. 'all' "
                                       "sends every event, including ones added later. "
                                       "Blank = not set here: the loop's own list, else all"},
    "host_notice_route": {"label": "Host notice route (refused configs)", "type": "str",
                          "default": "",
                          "description": "Host-wide route for a refused loop config no loop can report (#3132): one notice destination for the whole host, used after every loop's observer and their snapshots. init and setup write it with the loop's gateway host, and apply writes it when it differs; never a route a loop uses. Blank = not set here: the host keeps its own (set with `hermes dk set --host-notice-route`)"},
    "host_notice_deliver": {"label": "Host notice platform", "type": "str", "default": "",
                            "description": "Where the gateway delivers host notices (telegram, discord, ...). Blank = telegram, or the host's own destination's"},
    "ci_fix_cap": {"label": "CI-fix turns per PR", "type": "str", "default": "",
                   "description": "CI-fix turns per PR (across its heads) before a red head's "
                                  "review waits for green or a new head, a whole number 1-10. Red "
                                  "required CI goes to the fixer first and spends no review "
                                  "verdict. With fix_ci off a fixer's PR is still reviewed red. "
                                  "Blank = not set here: the loop's own value, else 3"},
    "finding_fix_cap": {"label": "Fixes before a repeated finding gets a ruling", "type": "str",
                        "default": "",
                        "description": "When a review keeps the same finding open after this many "
                                       "fixes, the adjudicator says whether the case that is left "
                                       "blocks, is filed as an issue or is dropped; with no "
                                       "adjudicator a person does. A whole number 0-20, 0 = off. "
                                       "Blank = not set here: the loop's own value, else 2"},
    "kind_labels": {"label": "Label a pull request with its kind", "type": "bool",
                    "default": False,
                    "description": "Off (default): a pull request has only the labels people give "
                                   "it. On: each review names the kind of change (breaking, "
                                   "feature, fix, docs or internal), and the host adds the "
                                   "matching label (breaking, enhancement, bug, documentation or "
                                   "internal) when the pull request has no kind label. It never "
                                   "removes one: when they disagree, the review says so. Uses "
                                   "only labels the repository has"},
    "review_only_daily": {"label": "Review-only daily cap (turns)", "type": "str", "default": "",
                          "description": "Reviewer turns per local day on review-only PRs, a whole "
                                         "number 1-1000; once spent they wait until midnight. "
                                         "Blank = not set here: the loop's own value, else no cap"},
    "review_only_update": {"label": "Merge the base into review-only PRs", "type": "bool",
                           "default": False,
                           "description": "Off (default): a review-only PR that conflicts gets a "
                                          "notice naming the merged PRs, the files and the commands. "
                                          "On: the host also pushes a clean merge of the base into "
                                          "the author's same-repository branch, with a lease on the "
                                          "head it read (a push to a branch the loop does not own; "
                                          "needs unattended fixer pushes). Never resolves a real "
                                          "conflict or a workflow change. It pushes only a PR "
                                          "GitHub reports as behind, which it does only when "
                                          "the base requires branches to be up to date; "
                                          "without that setting only the notice applies"},
    "required_checks": {"label": "Required CI checks (comma-separated)", "type": "str",
                        "default": "",
                        "description": "The check runs or status contexts that gate an approval, "
                                       "named exactly as GitHub shows them, e.g. 'tests (3.11), "
                                       "lint'. Others are shown to the reviewer as optional and "
                                       "never block. Blank = not set here (an unset list means "
                                       "every check gates)"},
    "shadow_profile": {"label": "Shadow review profile", "type": "str", "default": "",
                       "description": "A second reviewer model in no-write mode (#218): the "
                                      "Hermes profile it runs as, never the reviewer's own. Its "
                                      "verdicts are recorded for comparison and never posted. "
                                      "'off' turns shadow reviews off. Blank = not set here: the "
                                      "loop keeps its own value (default: off)"},
    "shadow_every": {"label": "Shadow one in N reviews", "type": "str", "default": "",
                     "description": "How often a reviewer turn also gets a shadow review, 1-1000 "
                                    "(1 = every one). Blank = not set here: the loop keeps its "
                                    "own value (default 5)"},
    "shadow_escalate": {"label": "Shadow review holds the PR", "type": "str", "default": "",
                        "description": "on: a PR is not ready to merge while its shadow review "
                                       "is running, or after it requested changes (#1004). "
                                       "Needs shadow every = 1, or always-shadowed paths "
                                       "(then those PRs are held at every head, the rest only "
                                       "when sampled). Blank = not set here: the loop "
                                       "keeps its own value (default: off)"},
    "shadow_file_issues": {"label": "File the shadow's issues", "type": "str", "default": "",
                           "description": "on: the issues a shadow review asks to file are filed "
                                          "by the reader once the real review exists and did not "
                                          "file them, labelled shadow-found, up to the daily "
                                          "cap below (#914). Blank = not set here: the loop "
                                          "keeps its own value (default: off)"},
    "shadow_issues_daily": {"label": "Shadow issues a day", "type": "str", "default": "",
                            "description": "Most shadow-found issues filed per repo in a rolling "
                                           "24 hours (#1515), a whole number 0-1000; 0 = no cap. "
                                           "Issues over the cap stay recorded for a later sweep. "
                                           "Needs a shadow profile, and only takes effect with "
                                           "shadow_file_issues on. Blank = not set here: the loop "
                                           "keeps its own value (default 25)"},
    "shadow_always_paths": {"label": "Always shadow these paths (comma-separated globs)",
                            "type": "str", "default": "",
                            "description": "Globs, e.g. 'src/auth/*, deploy/*' (#1788). A PR "
                                           "that changes one gets a shadow review at every "
                                           "head, whatever shadow every says. '*' also matches "
                                           "'/'. Needs a shadow profile. Blank = not set here "
                                           "(an unset list: sampling alone)"},
    "shadow_never_paths": {"label": "No shadow when only these change (comma-separated globs)",
                           "type": "str", "default": "",
                           "description": "Globs, e.g. 'docs/*, *.md, tests/*' (#1788). A PR "
                                          "that changes only these gets no shadow review; an "
                                          "always path wins. '*' also matches '/'. Needs a "
                                          "shadow profile. Blank = not set here (an unset list: "
                                          "sampling alone)"},
    "human_paths": {"label": "Human-only paths (comma-separated globs)", "type": "str",
                    "default": "",
                    "description": "Glob patterns, e.g. '.github/**, scripts/release*'. If a "
                                   "reviewed diff touches one, the loop never approves it: when "
                                   "the reviewer would approve, the approval is left to a person "
                                   "(the head is held, one notice per head); REQUEST_CHANGES "
                                   "still works. '*' also matches '/'. Blank = not set here (an "
                                   "unset list means no path is reserved)"},
    "ci_coverage": {"label": "What each CI check covers (NAME=COVERS, ';;' between entries)",
                    "type": "str", "default": "",
                    "description": "Tells the reviewer what a CI check ran, e.g. 'tests "
                                   "(3.14)=full unit suite and harness'. A covering check that "
                                   "is green at the head, as the host read it, moves what it "
                                   "covers out of the review's list of unchecked items; a failed, "
                                   "running, cancelled, skipped or missing one does not. A check "
                                   "not named in required checks can be cited too: it is marked "
                                   "optional and still never gates. Blank = not "
                                   "set here (an unset map means the reviewer is told nothing)"},
    "prices": {"label": "Model prices (MODEL=INPUT/CACHED/OUTPUT, MODEL=subscription or "
                        "MODEL=subscription:INPUT/CACHED/OUTPUT, $ per million tokens, commas "
                        "between)",
               "type": "str", "default": "",
               "description": "What each model costs, for the cost estimate in stats (#1790): "
                              "MODEL=INPUT/CACHED/OUTPUT in US dollars per million tokens, the "
                              "model as stats names it, e.g. 'deepseek-flash=0.14/0.014/0.28'. A "
                              "model with no entry is shown as unpriced, never $0. A subscription "
                              "model is MODEL=subscription (shown as subscription, left out of "
                              "spend), or MODEL=subscription:INPUT/CACHED/OUTPUT with its API list "
                              "prices, which adds an API-equivalent figure, never counted as "
                              "spend. The loop never fetches prices. Blank = not set here (an "
                              "unset table means every model is unpriced)"},
    "generated": {"label": "Generated files (PATH[,PATH]=COMMAND, ';;' between entries)",
                  "type": "str", "default": "",
                  "description": "Generated files the host regenerates when a PR's only merge "
                                 "conflicts are in them, e.g. 'docs/commands.md=python3 "
                                 "tests/commands_doc.py --write'. The command runs only in the "
                                 "sandbox, on the merged tree, no network; its result is pushed "
                                 "only if no conflict marker remains, else a fixer turn resolves "
                                 "it. Takes effect only where a fixer pushes unattended. Blank = "
                                 "not set here (an unset list means the shortcut is off)"},
    "fixer_check": {"label": "Fixer's always-run check (command)", "type": "str", "default": "",
                    "description": "One command the fixer runs in the checkout before every "
                                   "push or issue-fix PR, besides the tests it touched: the "
                                   "checks CI always runs (chain several with &&). At most "
                                   "500 characters, one line. Blank = not set here"},
    "ingress": {"label": "Where events arrive", "type": "str", "default": "",
                "description": "repo-hooks, app-webhook or sweep. Where the loop's GitHub events arrive: repo-hooks (the default) installs a repo hook per seat; app-webhook takes them from a GitHub App's own webhook (Ingress App below), so the loop needs no repo hooks and no PAT for them; sweep has the watchdog's sweep deliver pull requests itself, so nothing has to reach this host from GitHub. Blank = not set here"},
    "ingress_app": {"label": "Ingress App", "type": "str", "default": "",
                    "description": "With app-webhook: the bot login (slug[bot]) of the GitHub App whose webhook delivers this loop's events, mapped as an App on the loop. Blank = not set here"},
    "merge_check": {"label": "Post the diaktoros/review merge check", "type": "str", "default": "",
                    "description": "auto, on or off. The check mirrors whether the loop would "
                                   "merge the head (green only when approved and nothing holds "
                                   "it); make it required in branch protection for a block the "
                                   "merge button honours. auto: on when the reviewer is a GitHub "
                                   "App (a check run), off for a PAT reviewer (on: a commit "
                                   "status). Blank = not set here"},
    "review_after_ci": {"label": "Review after CI finishes", "type": "bool", "default": False,
                        "description": "On: a review waits while the head's checks are still "
                                       "running (up to an hour), then starts with their results. "
                                       "Off: it starts at once, and the reviewer sees whatever CI "
                                       "has finished so far."},
    "fix_ci": {"label": "Fix a failed CI check", "type": "bool", "default": False,
               "description": "On: a failed required check on a fixer's PR becomes one fixer "
                              "turn per head (needs unattended fixer pushes on). Off: a red "
                              "check is only reported."},
    "ci_webhook": {"label": "Act on CI when it finishes", "type": "bool", "default": False,
                   "description": "On: a finished CI run is acted on when GitHub reports it: a "
                                  "red required check on a fixer's PR gets its notice and CI-fix "
                                  "turn, and a red base its notice, without waiting for the next "
                                  "watchdog sweep. Needs the fixer's route and repo hook to carry "
                                  "check_suite (`hermes dk apply --hooks` after turning it on). "
                                  "Off: the sweep acts on CI."},
    "comment_webhook": {"label": "Wake the fixer on an issue reply", "type": "bool",
                        "default": False,
                        "description": "On: a maintainer's reply on an issue the fixer commented "
                                       "on or asked about queues its next fix turn when GitHub "
                                       "reports the comment, without waiting for the next "
                                       "watchdog sweep, and one on a PR whose fix turn ended "
                                       "unpushed re-arms it. Needs the triage route and repo "
                                       "hook to carry issue_comment (`hermes dk apply --hooks` "
                                       "after turning it on). Off: the sweep does both."},
    "protection_webhook": {"label": "Re-check protection when it changes", "type": "bool",
                           "default": False,
                           "description": "On: when the repository's branch protection or "
                                          "rulesets change, the base's protection is checked at "
                                          "once, and a notice names any required check the base "
                                          "no longer requires. Needs the reviewer's route and "
                                          "repo hook to carry branch_protection_rule and "
                                          "repository_ruleset (`hermes dk apply --hooks` after "
                                          "turning it on). Off: `hermes dk doctor` checks it."},
    "fixer_scope_lock": {"label": "Hold fixes outside the findings' files", "type": "bool",
                         "default": False,
                         "description": "On: a fix round that changes files the open findings do "
                                        "not name (other than their tests and docs) is held for "
                                        "a maintainer, with a notice listing the extra files; "
                                        "`hermes dk retry` lets it through. Only takes effect "
                                        "with unattended fixer pushes on. Off: no check."},
    "bounce_before_review": {"label": "Send unfinished fixes back before review", "type": "bool",
                             "default": True,
                             "description": "On: a fixer's head goes back to the fixer, before a "
                                            "review verdict is spent on it, when its PR changes "
                                            "code but no test or the fixer's answers mark a "
                                            "finding not fixed; at most twice per verdict. Only "
                                            "takes effect with unattended fixer pushes on. Off: "
                                            "every fixer head is reviewed as it comes."},
    "adjudicator_approves": {"label": "Approve on an adjudicator ACCEPT", "type": "bool",
                             "default": False,
                             "description": "On: once the adjudicator rules ACCEPT at a PR's "
                                            "current head (a fixer's or a review-only author's) "
                                            "and its required checks are green, the "
                                            "adjudicator's login approves that head and dismisses "
                                            "the change request it overruled, so the PR can "
                                            "merge. Never for a human_paths diff or a held PR. "
                                            "Needs the adjudicator comment login. Off: the "
                                            "ruling is left to you."},
    "adjudicator_file_issues": {"label": "File the adjudicator's follow-ups", "type": "bool",
                                "default": False,
                                "description": "On: the findings the adjudicator rules valid "
                                               "but not blocking (every one it lets through on "
                                               "an ACCEPT; on a REJECT or RESPEC, those apart "
                                               "from what the next round must fix) are filed "
                                               "as issues (#1864): asked for in its ruling "
                                               "turn, filed after the ruling by the reader, "
                                               "labelled adjudicator-found, at most 3 a ruling "
                                               "and 25 a day. Off: its follow-ups stay in the "
                                               "ruling comment."},
    "adjudicator_ruled_round": {"label": "Grant a ruled round on unfinished work", "type": "bool",
                                "default": True,
                                "description": "On: when the cap is spent and the adjudicator rules REJECT "
                                               "because the work is unfinished (not a disagreement), the "
                                               "host grants one more round on its own, once per PR: a fixer "
                                               "turn works from the ruling's must-do list, and its head gets "
                                               "one more review. A change request after that round goes to "
                                               "the adjudicator again; a second REJECT is yours. Only on a "
                                               "fixer's PR, with unattended fixer pushes on. Off: every "
                                               "REJECT waits for you."},
    "main_flake_rerun": {"label": "Rerun a flaky red main once", "type": "bool", "default": False,
                         "description": "On: before a red-main notice, the watchdog reruns main's failed CI jobs once when they look like a flake (every failing test passed in a sibling job of the same head, or every failure is a timeout), as the first maintainer whose token the loop holds, never a seat (#1784). A rerun that passes sends a routine main_flaked notice naming the test; a second red sends main_red, saying a rerun was tried. Never on a PR. Off: every red main is a main_red notice."},
    "pr_infra_rerun": {"label": "Rerun a PR's infrastructure failure once", "type": "bool", "default": True,
                       "description": "On: when every failed required check on a PR stopped before any test ran (it never got a runner, or failed in a setup step, with no test step before it: GitHub's own, a checkout, setup-* or cache action, or a step named exactly in ci_setup_steps; a step's name is never guessed from), it is infrastructure, not the PR: no CI-fix turn is spent, and the watchdog reruns its failed jobs once per head as the first maintainer whose token the loop holds, never a seat (#670). Each failed job is one ci_failed notice. A rerun that fails in setup again waits for you; one that fails in a test goes to the fixer. Classified by the job's steps, never its log. Off: no rerun; still no CI-fix turn, the head waits for you."},
    "ci_setup_steps": {"label": "Setup steps (exact names, comma-separated)", "type": "str",
                       "default": "",
                       "description": "The workflow steps, named exactly as GitHub shows them, that count as setup for the infrastructure rerun (pr_infra_rerun), besides GitHub's own (Set up job, Initialize containers) and the checkout, setup-* and cache actions, e.g. 'Install bubblewrap'. A failure in any other step, whatever its name, is a test failure and goes to the fixer (#670). Blank = not set here: the loop keeps its own list (default: none)"},
    "update_behind": {"label": "Bring a behind loop PR up to date", "type": "bool", "default": False,
                      "description": "On: when a loop PR falls behind its base (GitHub reports it once the base requires branches to be up to date), the host merges the base into it as the fixer seat, if no turn of the PR is queued or running and the merge is clean (#1785). When the head before was approved and ready to merge but for being behind, and the base's new commits touch nothing the PR changed, the approval carries over to the merged head, which still needs green CI; otherwise the new head is reviewed as usual. Needs unattended fixer pushes. Off: a behind loop PR waits for a person or the fixer."},
    "change_proof": {"label": "Prove the changed tests", "type": "bool", "default": False,
                     "description": "On: before each reviewer turn the host runs the test "
                                    "methods the PR adds or changes against its merge base "
                                    "(with the PR's test files applied) and at the head, in "
                                    "the sandbox, and shows the reviewer whether they fail "
                                    "without the change and pass with it (#1782): at most 20 "
                                    "tests unless set below, kept per head, so the shadow review reads the "
                                    "same. Informs, never blocks. Off: the reviewer proves it "
                                    "by hand."},
    "change_proof_max": {"label": "Changed tests proved per head", "type": "str", "default": "",
                         "description": "The changed test methods 'Prove the changed tests' "
                                        "runs per head, a whole number 1-50; the reviewer is "
                                        "told how many there were. Blank = not set here: the "
                                        "loop's own value, else 20"},
    "provider_breaker_failures": {"label": "Provider failures before the account waits",
                                  "type": "str", "default": "",
                                  "description": "Turns in a row that die on a provider error "
                                                 "(an HTTP error or an unreachable provider) "
                                                 "before every seat on that account waits, "
                                                 "15 minutes and doubling up to 2 hours, "
                                                 "spending no retry; a whole number 0-20, 0 = "
                                                 "off. Blank = not set here: the loop's own "
                                                 "value, else 3"},
    "attribution": {"label": "Sign what the loop posts", "type": "bool", "default": True,
                    "description": "On: every review, comment and commit the loop itself "
                                   "posts ends with 'Automated by Diaktoros' and "
                                   "a link (commits get an Automated-By trailer). Off: "
                                   "nothing is added. Never touches what people or "
                                   "agents post by hand."},
}


def settings_defaults(settings: dict | None) -> dict:
    """Effective plugin-level defaults: what the settings form set, else the schema default.

    A value of the wrong type falls back to the default rather than propagating a string into a
    field the loop does arithmetic on. Nothing here raises: a bad setting must not break the CLI.
    """
    out: dict = {}
    for key, spec in SETTINGS_SCHEMA.items():
        value = (settings or {}).get(key)
        if value is None or value == "":
            value = spec["default"]
        if spec["type"] == "bool":
            value = _bool_setting(value, spec["default"])
        else:
            try:
                value = int(value) if spec["type"] == "int" else str(value)
            except (TypeError, ValueError):
                value = spec["default"]
        out[key] = value
    return out


def _bool_setting(value, default: bool) -> bool:
    """A form's boolean: a real bool, or the words a form or CLI may hand over; else ``default``."""
    if isinstance(value, bool):
        return value
    word = str(value).strip().lower()
    if word in ("true", "on", "yes", "1"):
        return True
    if word in ("false", "off", "no", "0"):
        return False
    return default


def settings_loop_concurrency(d: dict) -> int:
    """The loop-level default a settings form implies: its seat value when both seats agree.

    When they disagree the loop default stays 1 and each seat that differs carries its own value.
    """
    if d["reviewer_concurrency"] == d["fixer_concurrency"]:
        return d["reviewer_concurrency"]
    return 1


# The form value the operator *actually* typed for one key — None/""/blank/whitespace is "not set
# here", never the schema default. ``settings_defaults`` deliberately substitutes the default so a
# fresh loop has real numbers to start from; that is right for ``init``, wrong for ``apply``, which
# must only move keys the operator named (#59).
def _form_value(settings: dict | None, key: str):
    value = (settings or {}).get(key)
    return None if value is None or str(value).strip() == "" else value


def _on_off_value(value, where: str, name: str):
    """``on``/``off`` (or a bool) as a bool; None when not given."""
    if value is None or isinstance(value, bool):
        return value
    word = str(value).strip().lower()
    if word in ("on", "true", "yes", "1"):
        return True
    if word in ("off", "false", "no", "0"):
        return False
    raise config.ConfigError(f"{where}: {name} must be on or off, got {value!r}")


def shadow_block(current, profile, every, where: str, escalate=None,
                 file_issues=None, issues_daily=None, always_paths=None,
                 never_paths=None) -> dict | None:
    """The ``shadow`` block (#218) after a form, ``init``/``setup`` or ``set`` names a profile,
    ``every``, ``escalate`` (#1004), ``file_issues`` (#914), ``issues_daily`` (#1515; needs
    a profile like ``every``, bounds checked by ``normalize_shadow``) and/or the ``always_paths``
    and ``never_paths`` globs (#1788: a list, or the form's comma-separated line; each replaces
    its list, [] clears it); None when none was named. ``off`` as the profile turns shadow
    reviews off. ``every``, ``escalate on``, ``file_issues on`` and a glob need a profile,
    already set or named with it; ``off`` without one changes nothing."""
    escalate = _on_off_value(escalate, where, "shadow escalate")
    file_issues = _on_off_value(file_issues, where, "shadow file issues")
    if (profile is None and every is None and escalate is None and file_issues is None
            and issues_daily is None and always_paths is None and never_paths is None):
        return None
    shadow = dict(current or {})
    if profile is not None:
        name = str(profile).strip()
        shadow = {} if name.lower() == "off" else {**shadow, "profile": name}
    if every is not None:
        if not shadow.get("profile"):
            raise config.ConfigError(f"{where}: a shadow review rate needs a shadow profile "
                                     "(name one with it)")
        shadow["every"] = config.form_int(every)
    if escalate is not None:
        if escalate and not shadow.get("profile"):
            raise config.ConfigError(f"{where}: shadow escalate needs a shadow profile "
                                     "(name one with it)")
        if escalate:
            shadow["escalate"] = True
        else:
            shadow.pop("escalate", None)
    if file_issues is not None:
        if file_issues and not shadow.get("profile"):
            raise config.ConfigError(f"{where}: shadow file issues needs a shadow profile "
                                     "(name one with it)")
        if file_issues:
            shadow["file_issues"] = True
        else:
            shadow.pop("file_issues", None)
    if issues_daily is not None:
        if not shadow.get("profile"):
            raise config.ConfigError(f"{where}: shadow issues a day needs a shadow profile "
                                     "(name one with it)")
        shadow["issues_daily"] = config.form_int(issues_daily)
    for key, value in (("always_paths", always_paths), ("never_paths", never_paths)):
        if value is None:
            continue
        globs = lists.split_human_paths(value) if isinstance(value, str) else list(value)
        if globs and not shadow.get("profile"):
            raise config.ConfigError(f"{where}: shadow {key.replace('_', ' ')} need a shadow "
                                     "profile (name one with them)")
        if globs:
            shadow[key] = globs
        else:
            shadow.pop(key, None)
    return blocks.normalize_shadow(shadow, where)


def apply_settings(loop_raw: dict, settings: dict | None) -> dict:
    """The loop knobs the plugin settings own, overlaid on a raw (pre-``normalize``) loop dict.

    `apply` is deliberately a push, not a subscription: the form sets defaults, and a loop takes
    them when the operator says so. A running loop whose numbers changed under it would be a very
    confusing thing to debug at 2am.

    The push is also *only* over what the form named: a blank/absent field means "not set here",
    never "reset to the schema default" (#59). So ``cap``/``concurrency`` (and the other knobs)
    move only when the operator typed a value; an empty form leaves the loop's own numbers —
    including a non-default ``cap``/``concurrency`` — exactly as they were.
    """
    d = settings_defaults(settings)
    seats = {k: dict(v or {}) for k, v in (loop_raw.get("seats") or {}).items()}
    loop_concurrency = _apply_capacity(seats, loop_raw, settings)
    # A blank clone in the form means "not set here", never "forget the clone this loop uses":
    # silently dropping it would quietly downgrade the cleanup, which prunes worktrees through it.
    clone = d["clone"] or str(loop_raw.get("clone") or "")
    # An unset form value cannot erase an existing loop's explicitly configured gateway.
    host = d["host"] or loop_raw.get("host") or ""
    overlaid = {**loop_raw, "clone": clone, "host": host, "seats": seats}
    # Only the knobs the operator actually set are written; a blank/absent field keeps the loop's
    # own value (None on a bare dict is the same "leave it alone", since `normalize` defaults it).
    for key in ("cap", "base", "grace_min", "ttl_min", "inflight_ttl_min", "turn_budget_s",
                "reply_settle_seconds"):
        value = _form_value(settings, key)
        if value is not None:
            overlaid[key] = value
    if loop_concurrency is not None:
        overlaid["concurrency"] = loop_concurrency
    _apply_switches(overlaid, d, settings)
    _apply_checks(overlaid, d, settings)
    _apply_seat_knobs(seats, settings)
    _apply_triage_observer(overlaid, loop_raw, settings)
    _apply_observer_events(overlaid, loop_raw, settings)
    # Seat identity rides the same push: the form names who serves each seat, and a blank field
    # stays blank rather than unsetting what the loop already answered for itself.
    return apply_seats(overlaid, settings)


def _whole(value) -> int | None:
    """A typed seat capacity as the loader reads it, or None when the loader would refuse it."""
    try:
        return config.check_concurrency(value, "concurrency", "settings")
    except config.ConfigError:
        return None


def _apply_capacity(seats: dict, loop_raw: dict, settings: dict | None):
    """``apply_settings``: the two seats' capacity, written into ``seats``; returns the loop's
    default capacity to write (None: leave the loop's as it is)."""
    # The form's two seat numbers land as the loop default they agree on, and a seat carries its
    # own value only where it differs. Writing both seats every time would pin them, and a later
    # `set --concurrency` would move nothing (#76). The effective per-seat values are the form's —
    # but only for a seat the operator actually named: a blank form moves no seat at all (#59).
    seat_set = {seat: _form_value(settings, f"{seat}_concurrency") for seat in ("reviewer", "fixer")}
    # A named seat already at that value is not a change: its pin, or its inheritance of the loop
    # default, stays as it is, so nothing the form leaves the same moves what a later default does.
    malformed = {seat: v for seat, v in seat_set.items() if v is not None and _whole(v) is None}
    if malformed:
        # Written as typed, so normalize refuses it by name; nothing else of the form's moves.
        for seat, value in malformed.items():
            seats.setdefault(seat, {})["concurrency"] = value
        return loop_raw.get("concurrency")
    for seat, value in list(seat_set.items()):
        if value is not None and _whole(value) == config.seat_concurrency(loop_raw, seat):
            seat_set[seat] = None
    if all(v is not None for v in seat_set.values()):
        # Both seats named: the form owns both, and they land as the loop default they agree on
        # (or each pinned where they differ) — the original, untouched semantics.
        number = {seat: _whole(value) for seat, value in seat_set.items()}
        loop_concurrency = settings_loop_concurrency({f"{seat}_concurrency": n
                                                      for seat, n in number.items()})
        for seat in ("reviewer", "fixer"):
            if number[seat] != loop_concurrency:
                seats.setdefault(seat, {})["concurrency"] = number[seat]
            else:
                seats.setdefault(seat, {}).pop("concurrency", None)
    elif any(v is not None for v in seat_set.values()):
        # One seat named, the other blank: move only the named one; the loop default and the
        # other seat's pin are left alone.
        for seat, value in seat_set.items():
            if value is not None:
                seats.setdefault(seat, {})["concurrency"] = value
        loop_concurrency = loop_raw.get("concurrency")
    else:
        # No seat named: leave the seats and the loop default exactly as the loop has them.
        loop_concurrency = loop_raw.get("concurrency")
    return loop_concurrency

def _apply_switches(overlaid, d, settings) -> None:  # noqa: ANN001
    """``apply_settings``: the on/off and named settings, and the review-only and CI-fix limits."""
    # The on/off knobs, attribution (#197) among them, move only when the form names them.
    for key in ("attribution", *config.flags.SWITCHES):
        if _form_value(settings, key) is not None:
            overlaid[key] = d[key]
    if str(d.get("merge_check") or "").strip():
        overlaid["merge_check"] = str(d["merge_check"]).strip().lower()
    if str(d.get("ingress") or "").strip():
        overlaid["ingress"] = str(d["ingress"]).strip().lower()
    if str(d.get("ingress_app") or "").strip():
        overlaid["ingress_app"] = str(d["ingress_app"]).strip()
    if _form_value(settings, "review_only") is not None:
        overlaid["review_only"] = [name.strip() for name in str(d["review_only"]).split(",")
                                   if name.strip()]
    if _form_value(settings, "maintainers") is not None:      # #1222
        # Typed text, checked as `set --maintainer` checks it (#2941 review, F9): a stray comma,
        # a non-login or a login twice is refused, never dropped or kept as a literal.
        typed = str(d["maintainers"]).strip()
        overlaid["maintainers"] = (lists.check_maintainer_logins([typed], {}, "settings")
                                   if typed else [])
    if _form_value(settings, "operator_agents") is not None:
        overlaid["operator_agents"] = [name.strip() for name in str(d["operator_agents"]).split(",")
                                       if name.strip()]
    for key, check in (("ci_fix_cap", lists.check_ci_fix_cap),
                       ("change_proof_max", lists.check_change_proof_max),
                       ("finding_fix_cap", lists.check_finding_fix_cap),
                       ("provider_breaker_failures", lists.check_provider_breaker_failures)):
        if _form_value(settings, key) is not None:
            overlaid[key] = check(config.form_int(d[key].strip()), "settings")
    for key in ("review_only_cap", "review_only_daily"):
        if _form_value(settings, key) is not None:
            overlaid[key] = lists._check_review_only_limit(config.form_int(d[key].strip()), key, "settings")


def _apply_checks(overlaid, d, settings) -> None:  # noqa: ANN001
    """``apply_settings``: required checks, reserved, covered and generated paths, the always-run check, and the shadow block."""
    if _form_value(settings, "required_checks") is not None:
        overlaid["required_checks"] = lists.check_required_checks(
            lists.split_check_names(d["required_checks"]), "settings")
    if _form_value(settings, "ci_setup_steps") is not None:          # #670
        overlaid["ci_setup_steps"] = lists.check_ci_setup_steps(
            lists.split_check_names(d["ci_setup_steps"]), "settings")
    if _form_value(settings, "human_paths") is not None:
        overlaid["human_paths"] = lists.check_human_paths(
            lists.split_human_paths(d["human_paths"]), "settings")
    if _form_value(settings, "ci_coverage") is not None:
        overlaid["ci_coverage"] = lists.parse_ci_coverage(
            lists.split_ci_coverage(d["ci_coverage"]), "settings")
    if _form_value(settings, "prices") is not None:
        overlaid["prices"] = prices.parse_prices(prices.split_prices(d["prices"]), "settings")
    if _form_value(settings, "generated") is not None:
        overlaid["generated"] = lists.parse_generated(
            lists.split_generated(d["generated"]), "settings")
    if _form_value(settings, "fixer_check") is not None:
        overlaid["fixer_check"] = lists.check_fixer_check(d["fixer_check"], "settings")
    shadow = shadow_block(overlaid.get("shadow"), _form_value(settings, "shadow_profile"),
                          _form_value(settings, "shadow_every"), "settings",
                          escalate=_form_value(settings, "shadow_escalate"),
                          file_issues=_form_value(settings, "shadow_file_issues"),
                          issues_daily=_form_value(settings, "shadow_issues_daily"),
                          always_paths=_form_value(settings, "shadow_always_paths"),
                          never_paths=_form_value(settings, "shadow_never_paths"))
    if shadow is not None:
        overlaid["shadow"] = shadow


def _apply_seat_knobs(seats, settings) -> None:  # noqa: ANN001
    """``apply_settings``: each seat's steps, daily tokens and own capacity (#309)."""
    # Turn knobs (#309): validated like the CLI/loop file, and only when the form names them.
    for seat in ("reviewer", "fixer"):
        raw_steps = _form_value(settings, f"{seat}_max_steps")
        if raw_steps is not None:
            seats.setdefault(seat, {})["max_steps"] = config.validate_max_steps(
                config.form_int(raw_steps), f"seats.{seat}.max_steps", "settings")
    for seat in ("reviewer", "fixer", "shadow"):
        raw_tokens = _form_value(settings, f"{seat}_daily_tokens")
        if raw_tokens is not None:
            seats.setdefault(seat, {})["daily_tokens"] = config.validate_daily_tokens(
                config.form_int(raw_tokens), f"seats.{seat}.daily_tokens", "settings")
    # The shadow and triage seats' own capacity: no loop default reaches them, so the form's value
    # is written as the seat's own, with the loader's rule (>= 1).
    for seat in ("shadow", "triage"):
        raw_capacity = _form_value(settings, f"{seat}_concurrency")
        if raw_capacity is not None:
            seats.setdefault(seat, {})["concurrency"] = config.check_concurrency(
                config.form_int(raw_capacity), f"seats.{seat}.concurrency", "settings")


def _apply_triage_observer(overlaid, loop_raw, settings) -> None:  # noqa: ANN001
    """``apply_settings``: the weekly report, and triage's issue-fix turns and auto-fix labels."""
    weekly = _form_value(settings, "observer_weekly_report")
    if weekly is not None and str(weekly).strip():
        feed = dict(loop_raw.get("observer") or {})
        if not feed.get("route"):
            raise config.ConfigError("settings: observer_weekly_report needs the loop's observer feed — "
                              "without one there is nowhere to send the report")
        if str(weekly).strip().lower() == "off":
            feed.pop("weekly_report", None)
        else:
            try:
                feed["weekly_report"] = config.check_weekly_report(weekly)
            except ValueError as exc:
                raise config.ConfigError(f"settings: observer_weekly_report: {exc}") from None
        overlaid["observer"] = feed
    raw_cap = _form_value(settings, "fix_daily_turns")
    if raw_cap is not None:
        triage = dict(loop_raw.get("triage") or {})
        # The cap stands on its own, as the loader and `triage --fix-daily-turns` have it
        # (#1218): with issue fixes off it is kept, inert. It does need the triage block
        # to live in, and a loop without one cannot be given a bare cap.
        if not triage.get("route"):
            raise config.ConfigError("settings: fix_daily_turns needs issue triage on for the loop "
                              "(the triage block it lives in); turn it on with "
                              f"`{config.triage_enable_command(loop_raw)}` first")
        triage["fix_daily_turns"] = config.validate_daily_turns(
            config.form_int(raw_cap), "triage.fix_daily_turns", "settings")
        overlaid["triage"] = triage
    raw_auto = _form_value(settings, "auto_fix_labels")
    raw_auto_cap = _form_value(settings, "auto_fix_daily")
    if raw_auto is not None or raw_auto_cap is not None:
        triage = dict(overlaid.get("triage") or loop_raw.get("triage") or {})
        if not triage.get("fix_label"):
            raise config.ConfigError("settings: auto_fix_labels and auto_fix_daily need the loop's "
                              "triage.fix_label — the automatic hand-off is the same path")
        if raw_auto is not None:
            triage["auto_fix_labels"] = [x.strip() for x in str(raw_auto).split(",")
                                         if x.strip()]
        if raw_auto_cap is not None:
            triage["auto_fix_daily"] = config.validate_daily_turns(
                config.form_int(raw_auto_cap), "triage.auto_fix_daily", "settings")
        overlaid["triage"] = triage


def observer_events(value, where: str = "settings",
                    key: str = "observer_events") -> list[str] | None:
    """The ``observer_events`` form value as the ``observer.events`` list it sets: the names,
    lowercased, deduplicated and sorted as the loader keeps them; None for ``all`` (no list:
    every event). Raises ``config.ConfigError`` naming an unknown event, so a typo never
    silences the feed (#2773 review 2, F6). Shared by ``apply``, ``init`` and ``set``: the two
    commands check their ``--observer-events`` flag here too (#3055 review 1, F1), named by
    ``key``."""
    import re
    from .. import observer
    words = sorted({w.strip().lower() for w in re.split(r"[,\s]+", str(value)) if w.strip()})
    if words == ["all"]:
        return None
    unknown = [w for w in words if w not in observer.EVENTS]
    if unknown or not words:
        raise config.ConfigError(f"{where}: {key}: unknown event(s) "
                                 f"{', '.join(unknown) or '(none named)'}; name some of "
                                 f"{', '.join(observer.EVENTS)}, or 'all'")
    return words


def observer_events_flag(value: str, where: str) -> str | None:
    """``init``/``set --observer-events`` as the ``observer.events`` value to store: ``None`` for
    ``all`` (no list: every event), otherwise the value as given, which the loader normalizes.
    A value naming no event (blank, spaces, only separators) is the pre-existing reset to every
    event and is kept as given (#3055 review 2, F3); a named event must be one of
    ``observer.EVENTS``, checked by ``observer_events``, or ``config.ConfigError`` names it."""
    import re
    if not any(w.strip() for w in re.split(r"[,\s]+", str(value))):
        return value
    if observer_events(value, where, "--observer-events") is None:
        return None
    return value


def _apply_observer_events(overlaid, loop_raw, settings) -> None:  # noqa: ANN001
    """``apply_settings``: the observer feed's event list (``observer_events``); ``all`` removes
    the list, so the feed sends every event."""
    raw = _form_value(settings, "observer_events")
    if raw is None:
        return
    feed = dict(overlaid.get("observer") or loop_raw.get("observer") or {})
    if not feed.get("route"):
        raise config.ConfigError("settings: observer_events needs the loop's observer feed — "
                                 "without one there is nothing to filter")
    wanted = observer_events(raw)
    if wanted is None:
        feed.pop("events", None)
    else:
        feed["events"] = wanted
    overlaid["observer"] = feed


def apply_seats(loop_raw: dict, settings: dict | None) -> dict:
    """Overlay the form's seat identities onto a raw loop, touching nothing it does not name.

    The reviewer's login and ``reviewer_seat`` move together: the reviewer route serves the login
    named there, and a form that changed one without the other would leave the route waking a
    login whose verdicts this loop does not count. An adjudicator profile only lands on a loop that
    already has an adjudicator *route* — a profile alone cannot wake anyone, and route names belong
    to the repository, not to the form.
    """
    mapping = config.seat_mapping(settings)
    if not mapping:
        return dict(loop_raw)
    raw = {**loop_raw}
    seats = {k: dict(v or {}) for k, v in (loop_raw.get("seats") or {}).items()}
    for seat in config.SEAT_KEYS:
        entry = mapping.get(seat) or {}
        profile = str(entry.get("profile") or "")
        if profile:
            seats.setdefault(seat, {})["profile"] = profile
            # The display name follows the profile unless the loop set its own: an agent name that
            # disagrees with the profile is a prompt telling the wrong agent it is speaking.
            if not str(seats[seat].get("agent") or "").strip():
                seats[seat]["agent"] = profile.capitalize()
        if str(entry.get("login") or ""):
            seats.setdefault(seat, {})["login"] = entry["login"]
    raw["seats"] = seats
    reviewer_login = str((mapping.get("reviewer") or {}).get("login") or "")
    if reviewer_login:
        raw["reviewer_seat"] = reviewer_login
    adj_entry = mapping.get("adjudicator") or {}
    adj_profile = str(adj_entry.get("profile") or "")
    adjudicator = dict(loop_raw.get("adjudicator") or {})
    if adj_profile and adjudicator.get("route"):
        adjudicator["profile"] = adj_profile
        raw["adjudicator"] = adjudicator
    # The adjudicator identity is inert until the loop has a route to rule through.
    adj_login = str(adj_entry.get("login") or "")
    if adjudicator.get("route") and adj_login:
        seats.setdefault("adjudicator", {})["login"] = adj_login
    tokens, apps, _selected, _ignored = select_credentials(raw, settings)
    if tokens != dict(loop_raw.get("tokens") or {}):
        raw["tokens"] = tokens
    if apps != dict(loop_raw.get("apps") or {}):
        raw["apps"] = apps
    return raw


def select_credentials(loop: dict, settings: dict | None) -> tuple[dict, dict, dict, dict]:
    """Select effective form credentials before checking paths; never open a credential.

    Return tokens, apps, selected setting paths, and ignored PAT settings. Blank pairs preserve
    the loop; partial App pairs refuse. An existing App never becomes a PAT implicitly. With
    an explicit App pair, a PAT path matching the existing mapping is stale (not a second
    choice); a new/different PAT path is conflicting intent and refuses. Without an App pair,
    a PAT field targeting an existing App is stale even if missing (#1197).
    """
    mapping = config.seat_mapping(settings)
    tokens = dict(loop.get("tokens") or {})
    apps = {k: dict(v) for k, v in (loop.get("apps") or {}).items()}
    selected, ignored = {}, {}
    for role, token_key in config.TOKEN_FILE_SETTINGS.items():
        if role == "adjudicator" and not (loop.get("adjudicator") or {}).get("route"):
            continue
        entry = mapping.get(role) or {}
        login = str(entry.get("login") or (config.adjudicator_login(loop) if role == "adjudicator"
                                           else config.seat_login(loop, role)))
        path = str(entry.get("token_file") or "")
        app_id = str(entry.get("app_id") or "")
        key_file = str(entry.get("app_key_file") or "")
        if bool(app_id) != bool(key_file):
            raise config.ConfigError(f"{role}_app_id and {role}_app_key_file must be set together")
        if not (path or app_id):
            continue
        if not login:
            raise config.ConfigError(f"{token_key} or {role}_app_id is set but no {role} login is "
                                     "available — set its login first (no adjudicator login "
                                     "means the ruling has no comment identity)")
        existing_pat = next((v for k, v in tokens.items()
                             if util.login_key(k) == util.login_key(login)), "")
        existing_app = next((v for k, v in apps.items()
                             if util.login_key(k) == util.login_key(login)), None)
        if app_id:
            parsed_id = config.parse_app_id(app_id)
            if parsed_id is None:
                raise config.ConfigError(f"{role}_app_id must be a positive ASCII decimal App id "
                                         f"(at most {config.APP_ID_MAX_DIGITS} digits)")
            requested_app = {"app_id": parsed_id, "key_file": str(config.expand_path(key_file))}
            unchanged_app = existing_app == requested_app
            inherited_pat = existing_pat and config.expand_path(path) == config.expand_path(existing_pat)
            if path and not (inherited_pat or unchanged_app):
                raise config.ConfigError(f"{token_key} conflicts with {role}_app_id / "
                                         f"{role}_app_key_file — choose PAT or App, not both")
            if path:
                ignored[token_key] = login
            for key in list(tokens):
                if util.login_key(key) == util.login_key(login):
                    del tokens[key]
            for key in list(apps):
                if util.login_key(key) == util.login_key(login):
                    del apps[key]
            apps[login] = {"app_id": parsed_id, "key_file": str(config.expand_path(key_file))}
            selected[f"{role}_app_key_file"] = key_file
        elif existing_app:
            ignored[token_key] = login
        else:
            _map_token(tokens, login, path)
            selected[token_key] = path
    return tokens, apps, selected, ignored


def _map_token(tokens: dict, login: str, path: str) -> None:
    """Point ``login`` at ``path``, dropping any case-variant key that would shadow it."""
    for key in [k for k in tokens if util.login_key(k) == util.login_key(login) and k != login]:
        del tokens[key]
    tokens[login] = str(config.expand_path(path))
