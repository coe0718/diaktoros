"""``hermes dk set``'s argument parser (#1349, split from ``settings``; the command is
``set_command``).
"""
from __future__ import annotations

from .. import observer
from . import as_seen, seat_flags, setup_steps
from . import set_command
from ..config.ingress import INGRESS_HELP
from ..config import prices


def add_set(sub) -> None:  # noqa: ANN001
    """The ``set`` subcommand's parser, registered by ``cli.register_cli`` (#676)."""
    change = sub.add_parser("set", help="Change a loop's settings in place")
    change.add_argument("--loop", default=None,
                        help="loop id (its config file name; `list` shows them); required "
                             "unless only --host-notice-* flags are given")
    as_seen.add(change)                      # with --adjudicator-profile, alone (#3378)
    _set_capacity_flags(change)
    _set_switch_flags(change)
    _set_review_only_flags(change)
    _set_check_flags(change)
    _set_path_flags(change)
    _set_ingress_flags(change)
    _set_turn_flags(change)
    _set_identity_flags(change)
    _set_observer_flags(change)
    _set_host_notice_flags(change)
    # --if-config: left out is None, so an empty value is seen for what it is; and every flag's
    # default, so a bound `set` can tell what else it was given (set_adjudication.unbound).
    change.set_defaults(if_config=None)
    change.set_defaults(func=set_command.cmd_set, dk_set_defaults={
        action.dest: change.get_default(action.dest) for action in change._actions
        if action.dest != "help"})


def _set_capacity_flags(change) -> None:  # noqa: ANN001
    """``set``: how many PRs a seat works at once by default, and the verdict cap (each seat's
    own capacity is ``seat_flags``', added with the turn flags)."""
    change.add_argument("--concurrency", type=int,
                        help="default PRs per seat at once (1 = serialized; above 1 needs a "
                             "clone unless the isolated worker's runtime file exists, since each run gets its own)")
    change.add_argument("--cap", type=int, help="verdicts allowed before adjudication")


def _set_switch_flags(change) -> None:  # noqa: ANN001
    """``set``: the clone, the base, the loop's clocks, and its on/off switches."""
    _set_clock_flags(change)
    for flag, text in (
            ("--attribution", "sign what the loop posts ('Automated by Diaktoros'); off stops it"),
            ("--review-only-update", "push a clean merge of the base into a review-only "
                                     "author's PR branch (same repository only); off stops it; "
                                     "turning it on needs --acknowledge-branch-push"),
            ("--review-after-ci", "start each review after the head's checks finish (up to an "
                                  "hour); off starts it at once"),
            ("--fix-ci", "hand a failed required check on a fixer's PR to the fixer (needs "
                         "unattended fixer pushes); off stops it"),
            ("--ci-webhook", "act on a finished CI run when GitHub reports it, not at the next "
                             "sweep (then `apply --hooks` adds check_suite to the fixer's hook); "
                             "off stops it"),
            ("--comment-webhook", "wake the issue fixer on a maintainer's issue reply when GitHub "
                                  "reports it, not at the next sweep (then `apply --hooks` adds "
                                  "issue_comment to the triage hook); off stops it"),
            ("--protection-webhook", "re-check the base's protection when its rules change, not "
                                     "only at `doctor` (then `apply --hooks` adds "
                                     "branch_protection_rule and repository_ruleset to the "
                                     "reviewer's hook); off stops it"),
            ("--fixer-scope-lock", "hold a fix round that changes files its findings do not name "
                                   "(other than their tests and docs) for a maintainer; off stops it; "
                                   "needs unattended fixer pushes"),
            ("--bounce-before-review", "send an untested or unfinished fixer head back before its "
                                       "review; needs unattended fixer pushes"),
            ("--adjudicator-approves", "on an ACCEPT ruling with green checks, approve as the "
                                       "adjudicator login and dismiss the change request it "
                                       "overruled; off stops it; needs the adjudicator comment login"),
            ("--adjudicator-file-issues", "file the findings a ruling lets through as issues, by the reader, labelled adjudicator-found; off stops it"),
            ("--adjudicator-ruled-round", "an unfinished-work REJECT gets one ruled fix round; off stops it"),
            ("--change-proof", "run each reviewed head's changed tests on its merge base and at the head, and show the reviewer; off stops it"),
            ("--main-flake-rerun", "rerun main's failed CI jobs once when they look like a flake, before a red-main notice; off stops it"),
            ("--pr-infra-rerun", "rerun a PR's jobs red before any test ran, once a head"),
            ("--update-behind", "merge the base into a loop PR that fell behind, keeping its approval when the merge touches nothing the PR changed; needs unattended fixer pushes; off stops it"),
            ("--review-only-rerequest-grants", "a maintainer's GitHub re-request of the reviewer at a review-only PR's cap grants one more verdict, as `review --another-round` does; off leaves only `--another-round`"),
            ("--kind-labels", "each review names the kind of change, and the host adds its label when the pull request has none (never removes one); off leaves labels to people")):
        change.add_argument(flag, choices=("on", "off"), default=None, help=text)


def _set_clock_flags(change) -> None:  # noqa: ANN001
    """``set``: the clone, the base and the loop's clocks."""
    change.add_argument("--clone", help="local clone the runs isolate from")
    change.add_argument("--base", help="base branch the loop watches")
    change.add_argument("--grace-min", type=int, help="quiet minutes before the watchdog speaks")
    change.add_argument("--marker-grace-min", type=int,
                        help="minutes an adjudication may sit claimed with no live run before "
                             "the watchdog reports it")
    change.add_argument("--ttl-min", type=int, help="how long a run may hold its slot")
    change.add_argument("--inflight-ttl-min", type=int,
                        help="minutes an in-flight mark blocks a second run at the same head")
    change.add_argument("--turn-budget", type=int,
                        help="seconds one isolated seat turn may run (loop default)")
    change.add_argument("--reply-settle-seconds", type=int, metavar="N",
                        help="seconds a fix turn a maintainer's reply woke waits first (0 = at once)")


def _set_review_only_flags(change) -> None:  # noqa: ANN001
    """``set``: review-only authors, their limits, and operator agents."""
    change.add_argument("--acknowledge-branch-push", action="store_true",
                        help="accept that the host pushes to a branch the loop does not own; "
                             "required to turn --review-only-update on")
    change.add_argument("--review-only-cap", default=None, metavar="N",
                        help="verdicts the reviewer gives one review-only PR before it waits "
                             "for `review --another-round`, 1-1000; 0 = the review cap")
    change.add_argument("--ci-fix-cap", default=None, metavar="N",
                        help="CI-fix turns per PR before a red head waits for you, "
                             "1-10; 0 = the default (3)")
    change.add_argument("--finding-fix-cap", default=None, metavar="N",
                        help="fixes a finding may stay open through before the adjudicator rules on "
                             "what is left, 0-20; 0 = off, '' = the default (2)")
    change.add_argument("--change-proof-max", default=None, metavar="N",
                        help="changed tests the change proof runs per head, 1-50; 0 = the default (20)")
    change.add_argument("--provider-breaker-failures", default=None, metavar="N",
                        help="turns in a row killed by a provider error before the account "
                             "waits, 0-20; 0 = off, '' = the default (3)")
    change.add_argument("--review-only-daily", default=None, metavar="N",
                        help="reviewer turns a day on review-only PRs, 1-1000; 0 = no cap")
    reviewed = change.add_mutually_exclusive_group()
    reviewed.add_argument("--review-only", action="append", default=None,
                          help="a GitHub login whose PRs the reviewer reviews but the fixer never touches (repeat it, or comma-separated); replaces the list")
    reviewed.add_argument("--no-review-only", action="store_true",
                          help="clear the review-only list")
    trusted = change.add_mutually_exclusive_group()
    trusted.add_argument("--maintainer", action="append", default=None,
                         help="a GitHub login trusted to direct the loop, triage on or off: its comments reach the seats and its re-request starts a fresh review (repeat it, or comma-separated); replaces the list")
    trusted.add_argument("--no-maintainers", action="store_true",
                         help="clear the maintainers list (the operator's own logins still count)")
    agents = change.add_mutually_exclusive_group()
    agents.add_argument("--operator-agent", action="append", default=None,
                        help="a GitHub login of an agent that posts as the operator's own account; its comments reach the seats as maintainer data, labelled operator agent (repeat it, or comma-separated); replaces the list")
    agents.add_argument("--no-operator-agents", action="store_true",
                        help="clear the operator-agents list")
    waived = change.add_mutually_exclusive_group()
    waived.add_argument("--waive-toolchain", action="append", default=None, metavar="RUNTIME",
                        help="a runtime the repository needs that this loop reviews by reading "
                             "instead (rust, node or go; repeat it); replaces the list")
    waived.add_argument("--no-waived-toolchains", action="store_true",
                        help="clear the waived-toolchains list")


def _set_check_flags(change) -> None:  # noqa: ANN001
    """``set``: required checks and the shadow review."""
    required = change.add_mutually_exclusive_group()
    required.add_argument("--required-check", action="append", default=None,
                          help="a check run or status context that gates an approval, exactly as GitHub names it (repeat it; none = every check gates); replaces the list")
    required.add_argument("--no-required-checks", action="store_true",
                          help="clear the list: every check gates again")
    setup_steps.add(change, replaces=True)
    shadows = change.add_mutually_exclusive_group()
    shadows.add_argument("--shadow-profile", default=None,
                         help="the Hermes profile shadow reviews run as: a second reviewer "
                              "model whose verdicts are recorded, never posted; 'off' turns them off")
    shadows.add_argument("--no-shadow", action="store_true",
                         help="turn shadow reviews off")
    change.add_argument("--shadow-every", type=int, default=None,
                        help="shadow one in this many reviewer turns, 1-1000 (needs a shadow profile)")
    change.add_argument("--shadow-escalate", choices=("on", "off"), default=None,
                        help="on: a PR is not ready to merge while its shadow review is running, or after it requested changes; needs --shadow-every 1 or a --shadow-always-path")
    change.add_argument("--shadow-file-issues", choices=("on", "off"), default=None,
                        help="on: the issues a shadow review asks to file are filed by the reader once the real review exists and did not file them, labelled shadow-found, up to --shadow-issues-daily a day; needs a shadow profile")
    change.add_argument("--shadow-issues-daily", default=None, metavar="N",
                        help="most shadow-found issues filed per rolling 24 hours, 0-1000; 0 = no cap (default 25); needs a shadow profile")
    always = change.add_mutually_exclusive_group()
    always.add_argument("--shadow-always-path", action="append", default=None, metavar="GLOB",
                        help="a glob for paths whose change always gets a shadow review, whatever --shadow-every says (repeat it; '*' also matches '/'); replaces the list; needs a shadow profile")
    always.add_argument("--no-shadow-always-paths", action="store_true",
                        help="clear the list: no path always gets a shadow review")
    never = change.add_mutually_exclusive_group()
    never.add_argument("--shadow-never-path", action="append", default=None, metavar="GLOB",
                       help="a glob for paths a PR may change without a shadow review: one that changes only these gets none (repeat it; an always path wins); replaces the list; needs a shadow profile")
    never.add_argument("--no-shadow-never-paths", action="store_true",
                       help="clear the list: every PR may be sampled for a shadow review")


def _set_path_flags(change) -> None:  # noqa: ANN001
    """``set``: reserved, covered and generated paths."""
    humans = change.add_mutually_exclusive_group()
    humans.add_argument("--human-path", action="append", default=None,
                        help="a glob pattern for paths only a human may approve (repeat it); replaces the list")
    humans.add_argument("--no-human-paths", action="store_true",
                        help="clear the list: no path is reserved for a human")
    covers = change.add_mutually_exclusive_group()
    covers.add_argument("--ci-covers", action="append", default=None, metavar="CHECK=COVERS",
                        help="what a CI check covers, told to the reviewer: CHECK=COVERS, e.g. 'tests (3.14)=full unit suite and harness' (repeat it); replaces the map")
    covers.add_argument("--no-ci-coverage", action="store_true",
                        help="clear the map: the reviewer is told nothing about what a check covers")
    priced = change.add_mutually_exclusive_group()
    priced.add_argument("--price", action="append", default=None, metavar="MODEL=IN/CACHED/OUT",
                        help=prices.HELP.replace("(repeat it; none = every model unpriced)",
                                                 "(repeat it); replaces the table"))
    priced.add_argument("--no-prices", action="store_true",
                        help="clear the table: every model unpriced")
    generated = change.add_mutually_exclusive_group()
    generated.add_argument("--generated", action="append", default=None, metavar="PATH[,PATH]=COMMAND",
                           help="generated files the host regenerates when a PR's only merge conflicts are in them: PATH[,PATH...]=COMMAND, run in the sandbox (repeat it); replaces the list")
    generated.add_argument("--no-generated", action="store_true",
                           help="clear the list: the conflict shortcut is off")


def _set_ingress_flags(change) -> None:  # noqa: ANN001
    """``set``: where events arrive, the merge check, and the fixer's always-run check."""
    change.add_argument("--ingress", choices=("repo-hooks", "app-webhook", "sweep"), default=None,
                        help=INGRESS_HELP)
    change.add_argument("--ingress-app", default=None, help="with --ingress app-webhook: the bot login of the GitHub App whose webhook delivers (mapped with --app)")
    change.add_argument("--merge-check", choices=("auto", "on", "off"), default=None,
                        help="post the diaktoros/review merge check: auto (on when the reviewer is a GitHub App), on (a PAT loop gets a commit status) or off")
    change.add_argument("--fixer-check", default=None, help="one command the fixer runs before every push or issue-fix PR, besides its touched tests (chain several with &&; '' for none)")


def _set_turn_flags(change) -> None:  # noqa: ANN001
    """``set``: each seat's capacity, turn budget, steps, and daily tokens and turns, from the
    per-seat table shared with ``init`` and ``setup`` (#1484)."""
    seat_flags.add(change, "set")


def _set_identity_flags(change) -> None:  # noqa: ANN001
    """``set``: the gateway, the adjudicator, and the credentials the loop works as."""
    change.add_argument("--host", help="gateway webhook host")
    change.add_argument("--adjudicator-login", default=None,
                        help="optional fourth GitHub account the ruling is also posted as; "
                             "\"\" clears it (rulings go to the operator only)")
    change.add_argument("--adjudicator-profile", default=None,
                        help="turn adjudication on: the Hermes profile that rules when the "
                             "verdict cap is spent; creates the <id>-breach route and its shim")
    change.add_argument("--adjudicator-route", default=None,
                        help="with --adjudicator-profile: the route's name (default: <id>-breach)")
    change.add_argument("--adjudicator", choices=("off",), default=None,
                        help="turn adjudication off: removes the route and the block (breach "
                             "markers and rulings stay in the ledger)")
    change.add_argument("--read-token", default=None,
                        help="the login the gates read GitHub as — its own account, never a "
                             "seat or the adjudicator login (the four-identity rule); map a "
                             "new login with --token LOGIN=/path")
    change.add_argument("--token", action="append", default=[],
                        help="LOGIN=/path/to/pat for the --read-token or --adjudicator-login "
                             "login, or an extra login such as a hook admin (--admin-token); "
                             "never a seat, nor the current reader unless --read-token names "
                             "it (a path, never the token)")
    change.add_argument("--app", action="append", default=[], metavar="LOGIN=APP_ID:KEY",
                        help="<app-slug>[bot]=APP_ID:/abs/path/to/key.pem: a GitHub App identity "
                             "instead of a PAT for the --read-token or --adjudicator-login login, "
                             "or an extra login such as a hook admin (--admin-token); the key "
                             "stays on the host, mode 0600")


def _set_observer_flags(change) -> None:  # noqa: ANN001
    """``set``: the observer feed."""
    change.add_argument("--observer-route", help="route the observer feed delivers through")
    change.add_argument("--observer-profile", help="profile that owns the observer destination")
    change.add_argument("--observer-deliver",
                        help="where the gateway delivers the feed (telegram, discord, ...)")
    change.add_argument("--observer-events", default=None,
                        help="comma-separated transitions to send, from "
                             f"{','.join(observer.EVENTS)} (blank = all)")
    change.add_argument("--observer-digest-min", type=int, default=None,
                        help="batch the feed into one message per N minutes (0 = per "
                             "transition)")
    change.add_argument("--observer-weekly-report", default=None,
                        help="the week's report once a week at a weekday and UTC time like "
                             "'mon 09:00' (blank = none)")
    change.add_argument("--observer-urgent-route", default=None,
                        help="route for urgent notices only (blank = one feed for everything)")
    change.add_argument("--observer-urgent-profile", default=None,
                        help="profile that owns the urgent destination (blank = the feed's)")
    change.add_argument("--observer-urgent-deliver", default=None,
                        help="where the gateway delivers urgent notices (blank = the feed's)")
    change.add_argument("--observer-mute", action="store_true",
                        help="stop the feed without forgetting it")
    change.add_argument("--observer-unmute", action="store_true", help="resume a muted feed")
    change.add_argument("--observer-disable", action="store_true",
                        help="drop this loop's observer config entirely")


def _set_host_notice_flags(change) -> None:  # noqa: ANN001
    """``set``: the host notice destination (#3132), host-wide, needing no ``--loop``."""
    change.add_argument("--host-notice-route", default=None,
                        help="host-wide route for a refused loop config no loop can report "
                             "(writes the route; --host gives the gateway, default: the current "
                             "one's or the only loop's)")
    change.add_argument("--host-notice-deliver", default=None,
                        help="where the gateway delivers host notices (default: telegram)")
    change.add_argument("--host-notice-profile", default=None,
                        help="profile that owns the host notice destination (default: default)")
    change.add_argument("--host-notice-off", action="store_true",
                        help="remove the host notice destination and its route")
