"""Installing a loop (#676): ``init`` writes it. ``setup``, which walks a first install through
``init``, ``arm`` and the checks, is ``cli/setup_command.py``'s and calls this module's
``_install_schedule`` as ``cli_install._install_schedule``.

``cli`` re-exports ``cmd_init``. The install plumbing they share with ``set``, ``apply`` and
``uninstall`` is ``cli_common``'s, called as ``cli_common.<name>``, and so are the settings
form's values and the root parser ``register_cli`` keeps.
"""
from __future__ import annotations

import pathlib
import shlex
import subprocess

from ..doctor import sweep_wait
from .. import (
    config,
    observer,
    route_intent,
    routes,
    util,
)
from ..gate import shims as gate_shims
from . import common as cli_common
from . import init_held
from . import init_interrupt
from . import init_routes
from . import seat_flags
from . import setup_steps
from . import set_host_notice
from ..config import credentials
from ..config.ingress import INGRESS_HELP, loop_form
from ..config import install_marker
from ..config import lists
from ..config import prices
from ..config import settings_form
from .common import BRANCH_PUSH_REFUSAL, SHARED_JOB_NAMES, _hook_route_name


def _seat_lines(loop: dict, title: str = "seat mapping") -> list[str]:
    """The effective mapping: who serves each role, as what login, woken by which route.

    This is the line an operator reads to answer "is the right agent actually the fixer here?" without
    opening two JSON files — so it shows the resolved values, including the route URL the profile
    is part of.
    """
    lines = [f"{title}:"]
    names = cli_common._routes_of(loop)
    host = loop.get("host") or ""
    for role in config.ROUTE_ROLES:
        if role == "fixer" and not config.has_fixer(loop):
            lines.append("  fixer        none: this loop only reviews (no fixer seat)")
            continue
        profile = config.seat_profile(loop, role) or "(none)"
        name = names.get(role) or ""
        if not name:
            lines.append(f"  {role:<12} profile {profile:<16} route (none — nothing wakes it)")
            continue
        url = ""
        if host:
            try:
                url = routes.url_for_profile(name, profile, host) or ""
            except config.ConfigError:
                url = ""
        login = config.seat_login(loop, role) or "(unset)"
        # The adjudicator has no login, so it keeps the column empty rather than shifting the route
        # and URL columns out of line in the one place an operator compares seats side by side.
        if role == "adjudicator":
            adj = config.adjudicator_login(loop)
            login_cell = f"login {adj:<16} " if adj else " " * 23
        else:
            login_cell = f"login {login:<16} "
        lines.append(f"  {role:<12} profile {profile:<16} {login_cell}"
                     f"route {name:<22} {url}".rstrip())
    return lines


def _observer_args(args, loop_id: str) -> dict:
    """The observer block a new loop starts with — empty when the feed was not asked for.

    Opt-in by construction: naming a profile (or a route) is the whole switch, and a loop without
    one behaves exactly as it did before this existed.
    """
    if not (args.observer_profile or args.observer_route):
        return {}
    observer_cfg = {"route": args.observer_route or f"{loop_id}-observe",
                    "profile": args.observer_profile or "default",
                    "deliver": args.observer_deliver}
    if args.observer_events:
        # Stored as the check returns it, as ``set`` does (#3059): every spelling it reads as
        # 'all' ('all,', 'ALL, ,') is no list, not a raw string the loader makes ['all'], which
        # matches no event. A value it refuses is refused by ``_init_limits``, before any write.
        try:
            events = settings_form.observer_events_flag(args.observer_events, "init")
        except config.ConfigError:
            events = args.observer_events
        if events is not None:
            observer_cfg["events"] = events
    else:
        # The settings form's list (#2773 review 2), when the flag is not given; 'all' is none.
        # A bad form value is refused by ``_init_limits``, before anything is written.
        form = str(settings_form.settings_defaults(cli_common._SETTINGS)["observer_events"])
        try:
            wanted = settings_form.observer_events(form, "init") if form.strip() else None
        except config.ConfigError:
            wanted = None
        if wanted is not None:
            observer_cfg["events"] = wanted
    if args.observer_digest_min:
        observer_cfg["digest_min"] = args.observer_digest_min
    if getattr(args, "observer_weekly_report", ""):
        # Checked again by normalize; refused here by name rather than written misconfigured.
        observer_cfg["weekly_report"] = config.check_weekly_report(args.observer_weekly_report)
    for key in ("urgent_route", "urgent_profile", "urgent_deliver"):
        if getattr(args, f"observer_{key}", ""):
            observer_cfg[key] = getattr(args, f"observer_{key}")
    return observer_cfg


def _hook_editor_line(loop: dict, token_login: str | None, armed: bool, dry_run: bool) -> str:
    """Who created (or would create) the hooks, in which state, and what `arm` will need."""
    who = token_login or loop.get("read_token")
    verb = "would be created" if dry_run else "were created"
    state = "armed (--arm)" if armed else "paused"
    return (f"hooks {verb} {state} as {who}, and `arm` / `arm --pause` edit them as {who} too: "
            f"{cli_common.hook_write_need(loop, token_login)}")


def _shared_job_present() -> bool:
    """Is the one shared watchdog job already scheduled? (idempotent init.)"""
    jobs, _ = cli_common._cron_jobs({"id": ""})
    if jobs is None:
        return False
    return any(str(job.get("name") or "").strip() in SHARED_JOB_NAMES for job in jobs)


def _remove_legacy_jobs(loop: dict) -> list[str]:
    """Remove this loop's pre-#60 per-loop watchdog job, if one exists.

    Called when ``init`` creates (or finds) the shared job: without it the install sits at
    two sweepers — the shared job and the stale per-loop one — until an operator removes the
    stale job by hand. The shared job is what sweeps every loop; the legacy job is this
    loop's own and is safe to remove here.
    """
    jobs, error = cli_common._cron_jobs(loop)
    if jobs is None:
        return [f"cron: could not check for a legacy job ({error})"]
    legacy = [job for job in jobs
              if str(job.get("name") or "").strip() == cli_common._legacy_job_name(loop)]
    if not legacy:
        return []
    hermes = cli_common._hermes_bin()
    if not hermes:
        return ["cron: no `hermes` on PATH to remove the legacy job"]
    lines = []
    for job in legacy:
        job_id = str(job.get("id") or "")
        name = str(job.get("name") or "")
        if not job_id:
            lines.append(f"cron: legacy job {name!r} has no id; remove it by hand")
            continue
        try:
            proc = subprocess.run([hermes, "cron", "remove", job_id],
                                  capture_output=True, text=True, timeout=120)
        except Exception as exc:
            lines.append(f"cron: removing legacy job {job_id} failed ({exc})")
            continue
        if proc.returncode != 0:
            lines.append(f"cron: removing legacy job {job_id} failed "
                         f"({(proc.stderr or proc.stdout).strip()[:200]})")
        else:
            lines.append(f"removed the pre-#60 per-loop job: {job_id} ({name})")
    return lines


def _install_schedule(loop: dict, schedule: str, deliver: str) -> tuple[list[str], bool]:
    """A cron shim plus the one shared job, through the scheduler's own CLI.

    The job is created **only if missing** (#60): one shared job sweeps every loop, so a second
    ``init`` for another loop must not add a duplicate that would sweep them all again. Returns
    ``(lines, ok)``; ``ok`` is false only when no job exists and one could not be created. The
    fallback command is shell-quoted — the job name has spaces — so it can be pasted as printed.
    """
    shim = cli_common._write_watchdog_shim()
    if _shared_job_present():
        lines = [f"watchdog already scheduled (shared job, deliver={deliver})", f"shim: {shim}"]
        lines.extend(_remove_legacy_jobs(loop))
        return lines, True
    hermes = cli_common._hermes_bin() or "hermes"
    cmd = [hermes, "cron", "create", schedule, "--name", config.watchdog_job_name(),
           "--no-agent", "--script", shim.name, "--deliver", deliver]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except Exception as exc:
        return [f"could not create the cron job: {exc}",
                f"run it yourself: {shlex.join(cmd)}"], False
    if proc.returncode != 0:
        return [f"cron create failed: {(proc.stderr or proc.stdout).strip()[:200]}",
                f"run it yourself: {shlex.join(cmd)}"], False
    lines = [f"scheduled the watchdog ({schedule}, deliver={deliver})", f"shim: {shim}"]
    # Only now — after the shared job is confirmed present or just created — remove this
    # loop's legacy job. Removing it earlier would leave no sweeper if creation failed.
    lines.extend(_remove_legacy_jobs(loop))
    return lines, True


def _stale_hooks_refusal(loop: dict, admin: str | None) -> str:
    """Why ``init --hooks`` must not create hooks yet, or ``""`` when the routes have none.

    Only hooks at this loop's route URLs collide; the same route name elsewhere (origin, profile,
    path) is printed as information: the gateway never delivers it to these routes.

    Refuse, never adopt. Adopting would mean PATCHing a new secret onto hooks this install did not
    create: GitHub never returns a hook's secret, so nothing can prove whose they are or which of
    several is current, and an adopted hook keeps its old ``active`` state — an armed leftover
    would arm a loop that has not passed doctor/selftest. Refusing writes nothing, and the fix is
    one pasteable command per hook. ``uninstall`` can't help: init gets here only for a loop
    with no config, which uninstall needs. The commands run as the operator's own ``gh``
    login, so they say which login needs hook access: a GitHub App key cannot stand in for it.
    """
    hooks, foreign, error = cli_common._classify_hooks(loop, admin)
    if hooks is None:
        return (f"refused: cannot read {loop['repo']}'s hooks to check for a previous install's "
                f"({error}); nothing written. Give the --admin-token login hook access "
                "(`admin:repo_hook` or classic `repo` for a token, Webhooks: Read and write for a "
                "GitHub App) and re-run")
    for line in cli_common._foreign_lines(loop, foreign):
        print(f"  info: {line}")
    if not hooks:
        return ""
    ids = sorted(hook["id"] for hook in hooks)
    lines = [f"refused: {loop['repo']} already has repo hook(s) posting to this loop's routes "
             f"({', '.join(sorted({_hook_route_name(h) for h in hooks}))}): "
             f"{', '.join(str(i) for i in ids)} — "
             f"{sum(1 for h in hooks if h.get('active'))} active. They were created by a previous "
             "install and sign with its secret, which the routes this init writes will not hold.",
             "nothing written. Delete them, then re-run this init. These commands run as your own "
             "`gh` login, which needs `admin:repo_hook` or classic `repo` on the repo (a GitHub "
             "App key can't run them):"]
    lines += [f"  {command}" for command in cli_common._hook_delete_commands(loop, ids)]
    return "\n".join(lines)


def _init_loop_concurrency(args, d: dict) -> int:
    return args.concurrency if args.concurrency is not None else settings_form.settings_loop_concurrency(d)


def _init_seat_concurrency(args, d: dict) -> dict:
    """The ``seats.<seat>.concurrency`` values ``init`` writes — only the ones that were asked for.

    A seat value wins over the loop default for good, so writing one nobody asked for pins that
    seat and makes ``--concurrency`` (and every later ``set --concurrency``) dead — issue #76.
    A per-seat flag is always written. Without one, a seat takes the settings form's own value
    only when the operator did not name a loop default *and* the form's seat differs from the one
    the form implies (reviewer 2, fixer 1): an explicit flag beats a form default, as everywhere.
    """
    loop_value = _init_loop_concurrency(args, d)
    out = {}
    for seat in _init_seats(args):
        flag = getattr(args, f"{seat}_concurrency", None)
        if flag is not None:
            out[seat] = flag
        elif args.concurrency is None and d[f"{seat}_concurrency"] != loop_value:
            out[seat] = d[f"{seat}_concurrency"]
    return out


def _init_shadow(args, d: dict) -> dict:
    """The shadow block (#218, #1004): each flag wins, else the plugin settings. Built before the
    loop dict so a bad value is a refusal: raises ``config.ConfigError``."""
    def given(key: str):
        value = getattr(args, key, None)
        return value if value is not None else settings_form._form_value(d, key)
    return settings_form.shadow_block(
        {}, given("shadow_profile"), given("shadow_every"), "init",
        escalate=given("shadow_escalate"), file_issues=given("shadow_file_issues"),
        issues_daily=given("shadow_issues_daily"),
        always_paths=(getattr(args, "shadow_always_path", None)
                      or settings_form._form_value(d, "shadow_always_paths")),
        never_paths=(getattr(args, "shadow_never_path", None)
                     or settings_form._form_value(d, "shadow_never_paths"))) or {}


def _init_limits(args, d: dict) -> dict:
    """``cmd_init``: CI-fix turns per PR (#539), changed tests proved per head (#1782), provider
    failures before the account waits (#1155) and the review-only verdict and daily caps. A flag
    wins over the form; empty = unset: ``review_only_cap`` then follows the loop's ``cap``,
    ``review_only_daily`` is no cap, and the others take their defaults. Raises
    ``config.ConfigError`` for a bad value."""
    checks = (("ci_fix_cap", lists.check_ci_fix_cap),
              ("change_proof_max", lists.check_change_proof_max),
              ("provider_breaker_failures", lists.check_provider_breaker_failures),
              *((key, lambda value, where, key=key: lists._check_review_only_limit(value, key, where))
                for key in ("review_only_cap", "review_only_daily")))
    limits = {}
    for key, check in checks:
        flag = getattr(args, key, None)
        limits[key] = check(flag if flag is not None else d[key], "init")
    # An explicit flag is checked whether or not the feed is enabled (#3055 review 2, F1); the
    # flag wins over the form, whose list is checked only when the feed would use it.
    flag = getattr(args, "observer_events", "")
    if flag:
        settings_form.observer_events_flag(flag, "init")
    elif ((getattr(args, "observer_profile", "") or getattr(args, "observer_route", ""))
          and str(d["observer_events"]).strip()):
        settings_form.observer_events(d["observer_events"], "init")   # the form's list
    return limits


def _init_settings(args, d: dict) -> dict:
    """``init``'s loop settings, each from its flag, else the plugin settings form (``d``)."""
    return {
        # Sign what the loop posts (#197): on unless --attribution off or the form says so.
        "attribution": cli_common._attribution_arg(args, d["attribution"]),
        # How long a reply-woken fix turn waits before it starts (#2248).
        "reply_settle_seconds": getattr(args, "reply_settle_seconds", d["reply_settle_seconds"]),
        # Each as asked, else the form's. review_only_update (host merge pushes to a review-only
        # author's branch) is also refused below unless acknowledged.
        **{key: cli_common._on_off(args, key, d[key]) for key in config.flags.SWITCHES},
        # The checks CI always runs, which a fixer running only its touched tests would miss.
        "fixer_check": (d["fixer_check"] if getattr(args, "fixer_check", None) is None
                        else args.fixer_check),
        "merge_check": (getattr(args, "merge_check", None)
                        or str(d.get("merge_check") or "").strip().lower() or "auto"),
        "ingress": (getattr(args, "ingress", None)
                    or str(d.get("ingress") or "").strip().lower() or "repo-hooks"),
        "ingress_app": (getattr(args, "ingress_app", None) or str(d.get("ingress_app") or "").strip()),
        # The checks that gate an approval (#368); none named = every check gates.
        "required_checks": (lists.split_check_names(d["required_checks"])
                            if getattr(args, "required_check", None) is None
                            else [name for name in args.required_check if name.strip()]),
        "ci_setup_steps": setup_steps.init_value(args, d),    # setup, by exact name (#670)
        # Paths only a human may approve (#478).
        "human_paths": (lists.split_human_paths(d["human_paths"])
                        if getattr(args, "human_path", None) is None
                        else [name for name in args.human_path if name.strip()]),
        # Generated files the host regenerates on a conflict (#551).
        "generated": lists.parse_generated(
            lists.split_generated(d["generated"]) if getattr(args, "generated", None) is None
            else args.generated, "--generated"),
        # What each CI check covers, told to the reviewer (#756).
        "ci_coverage": lists.parse_ci_coverage(
            lists.split_ci_coverage(d["ci_coverage"]) if getattr(args, "ci_covers", None) is None
            else args.ci_covers, "--ci-covers"),
        # What each model costs, for stats' estimate (#1790).
        "prices": prices.parse_prices(
            prices.split_prices(d["prices"]) if getattr(args, "price", None) is None
            else args.price, "--price"),
        # Authors reviewed but never fixed (#191).
        "review_only": ([name.strip() for name in str(d["review_only"]).split(",") if name.strip()]
                        if getattr(args, "review_only", None) is None
                        else [name for name in args.review_only if name.strip()]),
        # The logins trusted to direct the loop, triage on or off (#1222): typed text, so split
        # on commas and checked as `set --maintainer` checks it (#2941 review, F8). Only a loop
        # file's own entries load as literals.
        "maintainers": lists.check_maintainer_logins(
            [name for name in ([str(d["maintainers"])] if getattr(args, "maintainer", None) is None
                               else args.maintainer) if name.strip()], {}, "--maintainer"),
        # Agents that post as the operator's account (#757).
        "operator_agents": ([name.strip() for name in str(d["operator_agents"]).split(",")
                             if name.strip()]
                            if getattr(args, "operator_agent", None) is None
                            else [name for name in args.operator_agent if name.strip()]),
    }


def _init_hooks_preview(loop: dict, args) -> list[str]:
    """``init --hooks --dry-run``'s hook lines (#1391): one hook per role ``_install_hooks``
    creates (``config.hook_roles``), not a fixed count, and none when events arrive through the
    GitHub App's webhook."""
    hooked = config.hook_roles(loop)
    if not hooked:
        return ["would create no repo hooks: " + (
            "the watchdog's sweep delivers this loop's pull requests" if config.sweep_ingress(loop)
            else "events arrive through the GitHub App's webhook")]
    armed = getattr(args, "arm", False)
    kinds = ", ".join(f"{role}: {' + '.join(config.hook_events(loop, role))}" for role in hooked)
    state = "armed (--arm)" if armed else "paused until `arm`"
    return [f"would create {len(hooked)} repo hooks, one per role ({kinds}), {state}",
            _hook_editor_line(loop, args.admin_token, armed, True)]


def _init_seat_knobs(args, d, seats) -> None:
    """Write each seat's turn knobs into ``seats`` (#323, #875): a flag wins over the form, and 0
    or blank is the role default, so nothing is written for it.

    Covers the reviewer's and fixer's step caps and daily token budgets, the shadow seat's token
    budget, and the shadow and triage seats' own capacity. A bad value raises
    ``config.ConfigError``, which ``cmd_init`` reports as a refusal.
    """
    for seat in (seat for seat in config.SEAT_KEYS if seat in seats):
        flag = getattr(args, f"{seat}_max_steps", None)
        steps = flag if flag is not None else config.form_int(d[f"{seat}_max_steps"].strip())
        if steps not in (0, ""):
            seats[seat]["max_steps"] = config.validate_max_steps(
                steps, f"seats.{seat}.max_steps", "init")
    for seat in (seat for seat in config.SEAT_KEYS if seat in seats):
        flag = getattr(args, f"{seat}_daily_tokens", None)
        budget = flag if flag is not None else config.form_int(
            d[f"{seat}_daily_tokens"].strip())
        if budget not in (0, ""):
            seats[seat]["daily_tokens"] = config.validate_daily_tokens(
                budget, f"seats.{seat}.daily_tokens", "init")
    # The shadow seat's token budget (#875): the flag, else the form.
    flag = getattr(args, "shadow_daily_tokens", None)
    budget = flag if flag is not None else config.form_int(
        str(d.get("shadow_daily_tokens") or "").strip())
    if budget not in (0, "", None):
        seats.setdefault("shadow", {})["daily_tokens"] = config.validate_daily_tokens(
            budget, "seats.shadow.daily_tokens", "init")
    # The shadow and triage seats' own capacity: the flag, else the form; blank = unset.
    for seat in ("shadow", "triage"):
        flag = getattr(args, f"{seat}_concurrency", None)
        capacity = flag if flag is not None else config.form_int(
            str(d.get(f"{seat}_concurrency") or "").strip())
        if capacity not in ("", None):
            seats.setdefault(seat, {})["concurrency"] = config.check_concurrency(
                capacity, f"seats.{seat}.concurrency", "init")


def _form_credentials(d: dict, explicit: set, reviewer_seat: str, fixer_seat: str,
                      adjudicator_login: str) -> dict:
    """The plugin-settings credential fields ``init`` still takes: a role's three fields (token
    file, App id, App key file) unless its login has a credential from the command line.

    ``explicit`` holds ``util.login_key`` of every login given ``--token`` or ``--app``, so a
    login is compared by the same rule the credential maps use (#1210)."""
    credential_form = {}
    for role, login in (("reviewer", reviewer_seat), ("fixer", fixer_seat),
                        ("adjudicator", adjudicator_login)):
        if role == "fixer" and not login:
            continue  # --no-fixer: the form's fixer credential is another loop's.
        if role == "adjudicator" and d["adjudicator_login"] and (
                util.login_key(d["adjudicator_login"]) != util.login_key(login)):
            continue  # A form credential for another named adjudicator is not this CLI identity.
        if util.login_key(login) not in explicit:
            for suffix in ("token_file", "app_id", "app_key_file"):
                credential_form[f"{role}_{suffix}"] = d[f"{role}_{suffix}"]
    return credential_form


# How init maps the reader's credential: either kind can be the reader (#1916).
_READER_MAPS = "--token LOGIN=/path/to/pat or --app LOGIN=APP_ID:/abs/key.pem"


def _init_refuse_args(args) -> int | None:
    """2 for ``--arm`` without ``--hooks``, or an id that cannot name a loop config file."""
    if getattr(args, "arm", False) and not args.hooks:
        print("--arm arms the repo hooks init creates; it needs --hooks")
        return 2
    loop_id = args.id or args.repo.split("/")[-1]
    # The rule the loader enforces: an id that does not name exactly one config file would be
    # written here and then break every loop-wide command that reads the directory.
    if (not loop_id or loop_id in (".", "..") or pathlib.Path(loop_id).name != loop_id
            or "\\" in loop_id or loop_id.startswith(".")):
        print(f"--id {loop_id!r} cannot name a loop config file: use letters, digits, '-', '_' "
              "or '.' (not leading, not a path)")
        return 2
    return None


def _init_cli_credentials(args) -> tuple[dict, dict] | int:
    """``(tokens, apps)`` from ``--token`` and ``--app``, or 2 once one is refused."""
    tokens = {}
    for pair in args.token or []:
        split = cli_common._split_token_pair(pair)
        if split is None:
            return 2
        login, path = split
        try:
            credentials.check_token_file(path, f"--token {login}")
        except config.ConfigError as exc:
            print(f"refused: {exc}")
            return 2
        tokens[login] = path
    apps = {}
    for pair in getattr(args, "app", None) or []:
        split = cli_common._split_app_pair(pair)
        if split is None:
            return 2
        apps[split[0]] = split[1]
    return tokens, apps


NO_FIXER_FLAGS = ("fixer", "fixer_profile", "fixer_agent", "fixer_concurrency", "fixer_turn_budget",
                  "fixer_max_steps", "fixer_daily_tokens")


def _init_seats(args) -> tuple[str, ...]:
    """The seats ``init`` is installing: both, or the reviewer alone with ``--no-fixer``."""
    return ("reviewer",) if getattr(args, "no_fixer", False) else ("reviewer", "fixer")


def _init_form(args) -> dict:
    """The plugin settings as this install takes them. ``--no-fixer`` takes none of the form's
    fixer fields (``ingress.loop_form``): they are another loop's, and a switch among them
    would refuse the install (#3010). It names the ones it left out, as ``apply`` does."""
    if not getattr(args, "no_fixer", False):
        return cli_common._SETTINGS
    form, skipped = loop_form({"fixers": [], "seats": {}}, cli_common._SETTINGS)
    if skipped:
        print("--no-fixer installs a loop with no fixer seat, so these plugin settings are not "
              f"taken: {', '.join(skipped)}")
    return form


def _no_fixer_refusal(args) -> str:
    """Why ``--no-fixer`` cannot stand with what else was passed, or ``""``. The settings form's
    fixer fields are not asked: they describe other loops, and the flag is about this one. No
    flag's default is the form's (``seat_flags.add``), so one that has a value was passed."""
    given = [name for name in NO_FIXER_FLAGS if getattr(args, name, None) not in (None, "", [])]
    if given:
        flags = ", ".join("--" + name.replace("_", "-") for name in given)
        return (f"--no-fixer installs a loop with no fixer seat, and {flags} "
                f"{'is' if len(given) == 1 else 'are'} about a fixer: drop one or the other")
    return ""


def _init_people(args, d: dict) -> dict | int:
    """Who serves the loop (profiles, allowlists, seat logins), flags over the form; or 2."""
    only_reviews = getattr(args, "no_fixer", False)
    if only_reviews and _no_fixer_refusal(args):
        print(f"refused: {_no_fixer_refusal(args)}")
        return 2
    reviewer_profile = args.reviewer_profile or d["reviewer_profile"]
    fixer_profile = "" if only_reviews else args.fixer_profile or d["fixer_profile"]
    fixers = [] if only_reviews else [login for login in (args.fixer or []) if login] or (
        [d["fixer_login"]] if d["fixer_login"] else [])
    reviewers = [login for login in (args.reviewer or []) if login] or (
        [d["reviewer_login"]] if d["reviewer_login"] else [])
    if not reviewers or not (fixers or only_reviews):
        print("--fixer and --reviewer name the GitHub logins this loop trusts (repeatable); with "
              "neither the flag nor the plugin settings naming them, there is no loop to install "
              "(--no-fixer installs one that only reviews)")
        return 2
    if not reviewer_profile or not (fixer_profile or only_reviews):
        print("both seats need a Hermes profile: pass --reviewer-profile/--fixer-profile, or set "
              "them in the plugin settings (Capabilities → Plugins → diaktoros)")
        return 2
    configured_reviewer = d["reviewer_login"]
    reviewer_seat = args.reviewer_seat or (
        configured_reviewer if configured_reviewer in reviewers else "") or (
        reviewers[0] if len(reviewers) == 1 else "")
    if not reviewer_seat:
        print("with several reviewer logins, --reviewer-seat names which one this loop's route serves")
        return 2
    configured_fixer = "" if only_reviews else d["fixer_login"]
    if configured_fixer and configured_fixer.lower() not in {login.lower() for login in fixers}:
        print(f"configured fixer login {configured_fixer!r} is not in the --fixer allowlist — "
              "name an eligible fixer in the plugin settings before installing this loop")
        return 2
    fixer_seat = "" if only_reviews else next(
        (login for login in fixers if login.lower() == configured_fixer.lower()),
        fixers[0]) if configured_fixer else fixers[0]
    adjudicator_profile = args.adjudicator_profile or d["adjudicator_profile"] or "default"
    explicit_adj = getattr(args, "adjudicator_login", None)
    adjudicator_login = (explicit_adj if explicit_adj is not None
                         else (d["adjudicator_login"] if args.adjudicator_route else "")).strip()
    if adjudicator_login and not args.adjudicator_route:
        print("--adjudicator-login needs --adjudicator-route: the comment identity only ever posts "
              "a ruling, and without a breach route nothing rules")
        return 2
    return {"reviewer_profile": reviewer_profile, "fixer_profile": fixer_profile,
            "fixers": fixers, "reviewers": reviewers, "reviewer_seat": reviewer_seat,
            "fixer_seat": fixer_seat, "adjudicator_profile": adjudicator_profile,
            "adjudicator_login": adjudicator_login}


def _init_credentials(args, d: dict, tokens: dict, apps: dict, people: dict) -> tuple[dict, dict] | int:
    """The effective, verified ``(tokens, apps)``: the command line's, then the form's; or 2."""
    # CLI credentials win; select and validate only effective form paths, as apply does.
    credential_form = _form_credentials(d, {util.login_key(login) for login in (*tokens, *apps)},
                                        people["reviewer_seat"], people["fixer_seat"],
                                        people["adjudicator_login"])
    credential_loop = {"tokens": tokens, "apps": apps,
                       "seats": {"reviewer": {"login": people["reviewer_seat"]},
                                 **({"fixer": {"login": people["fixer_seat"]}}
                                    if people["fixers"] else {}),
                                 "adjudicator": {"login": people["adjudicator_login"]}},
                       "adjudicator": {"route": args.adjudicator_route}}
    try:
        credentials.verify_token_settings(credential_form, loop=credential_loop)
        tokens, apps, _selected, _ignored = settings_form.select_credentials(
            credential_loop, credential_form)
    except config.ConfigError as exc:
        print(f"config refused: {exc}")
        return 2
    return tokens, apps


def _init_weekly_report(args, d: dict) -> int | None:
    """Sets ``args.observer_weekly_report`` from the form when the flag is unset; 2 if refused."""
    # The weekly report (#658): the flag wins over the form; the form's 'off' or blank is none.
    weekly_form = str(d["observer_weekly_report"]).strip()
    if (not getattr(args, "observer_weekly_report", "") and weekly_form.lower() not in ("", "off")
            and (args.observer_profile or args.observer_route)):     # only for a feed being made
        args.observer_weekly_report = weekly_form
    if getattr(args, "observer_weekly_report", ""):
        try:
            config.check_weekly_report(args.observer_weekly_report)
        except ValueError as exc:
            print(f"refused: --observer-weekly-report: {exc}")
            return 2
    return None


def _init_raw(args, d: dict, people: dict, tokens: dict, apps: dict) -> dict | int:
    """The loop dict before its limits and seat knobs; or 2."""
    # Shadow reviews (#218, #1004) and the loop's settings (a typed --maintainer list, #2941
    # review F8): the flags win, else the plugin settings. Built before the loop dict so a bad
    # value is a refusal, not a traceback.
    try:
        shadow, settings = _init_shadow(args, d), _init_settings(args, d)
    except config.ConfigError as exc:
        print(f"refused: {exc}")
        return 2
    adjudicator_login = people["adjudicator_login"]
    return {
        "id": args.id or args.repo.split("/")[-1],
        "repo": args.repo, "base": args.base, "cap": args.cap,
        "concurrency": _init_loop_concurrency(args, d),
        "fixers": people["fixers"], "reviewers": people["reviewers"],
        "reviewer_seat": people["reviewer_seat"],
        "seats": {
            "reviewer": {"profile": people["reviewer_profile"], "route": "",
                         "login": people["reviewer_seat"],
                         "agent": args.reviewer_agent},
            **({"fixer": {"profile": people["fixer_profile"], "route": "",
                          "login": people["fixer_seat"], "agent": args.fixer_agent}}
               if people["fixers"] else {}),
            **({"adjudicator": {"login": adjudicator_login}} if adjudicator_login else {}),
        },
        "adjudicator": ({"route": args.adjudicator_route, "profile": people["adjudicator_profile"]}
                        if args.adjudicator_route else {}),
        # Shadow reviews (#218): the flags win, else the plugin settings (built above).
        "shadow": shadow,
        "skill": args.skill,
        "tokens": tokens, "read_token": args.read_token,
        **({"apps": apps} if apps else {}),
        "clone": args.clone, "roots": args.root or [],
        "state_dir": args.state_dir or str(config.default_state_dir(
            args.id or args.repo.split("/")[-1])),
        "host": args.host, "grace_min": args.grace_min,
        "ttl_min": args.ttl_min, "inflight_ttl_min": args.inflight_ttl_min,
        "turn_budget_s": getattr(args, "turn_budget", None),
        "observer": _observer_args(args, args.id or args.repo.split("/")[-1]),
        # The loop's settings: each flag wins, else the plugin settings form's value.
        **settings,
    }


def _init_raw_knobs(args, d: dict, raw: dict) -> int | None:
    """Adds the limits and seat knobs to ``raw``; 2 once one is refused."""
    if raw["review_only_update"] and not getattr(args, "acknowledge_branch_push", False):
        print(BRANCH_PUSH_REFUSAL)
        return 2
    try:
        raw.update(_init_limits(args, d))
    except config.ConfigError as exc:
        print(f"refused: {exc}")
        return 2
    # A seat-level capacity wins over the loop default, so only write it when it was asked for.
    for seat, value in _init_seat_concurrency(args, d).items():
        raw["seats"][seat]["concurrency"] = value
    for seat, value in (("reviewer", getattr(args, "reviewer_turn_budget", None)),
                         ("fixer", getattr(args, "fixer_turn_budget", None))):
        if value is not None and seat in raw["seats"]:
            raw["seats"][seat]["turn_budget_s"] = value
    # Turn knobs (#323): a flag wins over the form; 0 or blank is the role default (nothing written).
    try:
        _init_seat_knobs(args, d, raw["seats"])
        flag = getattr(args, "fix_daily_turns", None)
        cap = flag if flag is not None else config.form_int(d["fix_daily_turns"].strip())
        if cap not in (0, ""):
            config.validate_daily_turns(cap, "triage.fix_daily_turns", "init")
            # A new loop has no triage block for the cap to live in (it needs no fix label,
            # #1218), and `apply` refuses it for the same reason: refuse rather than drop it.
            print(f"refused: the issue-fix daily cap {cap} cannot be set by init: a new loop "
                  "has no triage block for it to live in. Leave --fix-daily-turns (and the "
                  "fix_daily_turns setting) blank, then turn triage on and set it with "
                  f"`{config.triage_enable_command(then='--fix-daily-turns N')}`; "
                  "nothing written")
            return 2
    except config.ConfigError as exc:
        print(f"refused: {exc}")
        return 2
    return None


def _init_verify(args, raw: dict) -> tuple[dict, list[str]] | int:
    """``(loop, shim_lines)``: ``raw`` routed, normalized and checked; or 2."""
    names = cli_common.routes_for(raw)
    roles = set(config.loop_seats(raw)) | ({"adjudicator"} if raw["adjudicator"] else set())
    for seat in config.loop_seats(raw):
        raw["seats"][seat]["route"] = names[seat]
    if raw["observer"].get("route"):
        roles.add("observer")
        if raw["observer"].get("urgent_route"):
            roles.add("observer_urgent")
    try:
        # The reader is named, never inferred: a default seat login (or the first token) is the
        # one-account-two-hats shape the broker refuses at the first write.
        if not args.read_token:
            raise config.ConfigError(
                "--read-token LOGIN names the account the gates read GitHub as (map it with "
                f"{_READER_MAPS}) — {config.FOUR_IDENTITY_RULE}")
        loop = config.normalize(raw)
        # One repo, one loop: a second id for it makes by_repo raise in every gate.
        others = config.loop_ids_for_repo(loop["repo"], exclude=loop["id"])
        if others:
            raise config.ConfigError(
                f"{loop['repo']} is already configured as loop {', '.join(repr(i) for i in others)}"
                " — change it with `hermes dk set`, or remove it first")
        # Routes are installed even without --hooks; never write a partial loop with
        # route URLs that cannot resolve to this operator's own gateway.
        config.webhook_host(loop["host"], required=True)
        # Who does what, and may they: profiles, allowlists, distinct credentials and route
        # ownership are all checked before a single file is written.
        # The adjudicator's token file is checked first, so a relative, missing or shared-readable
        # path is refused by its own name rather than as a generic missing file.
        credentials.verify_adjudicator_token(loop)
        credentials.verify_seats(loop, roles)
        # Hooks are created as --admin-token's login, after the config and routes are written;
        # an unmapped login would fail there and roll everything back, so refuse it up front.
        refusal = cli_common.admin_unmapped(loop, args.admin_token) if args.hooks else ""
        if refusal:
            raise config.ConfigError(refusal)
        cli_common._verify_routes(loop, roles)
        cli_common._observer_check(loop)
        # Refuses a foreign file (#105). Routes init is about to write are not "missing".
        shim_lines = gate_shims.install(loop, dry_run=True, report=False) + [
            f"⚠️ route {name}: {detail}" for name, (detail, _fix, _status)
            in gate_shims.divergence(loop, include_missing=False).items()]
    except config.ConfigError as exc:
        print(f"config refused: {exc}")
        return 2
    return loop, shim_lines


def _init_dry_run(args, loop: dict, shim_lines: list[str]) -> int:
    """``init --dry-run``: what would be written, and nothing written."""
    print("dry run — nothing written: no loop config, no routes, no hooks, no cron job")
    print(f"  would write: {config.config_dir() / (loop['id'] + '.json')}")
    for line in _seat_lines(loop, "effective seat mapping"):
        print(f"  {line}")
    for line in cli_common._parallel_lines(loop):
        print(f"  {line}")
    print("  credentials: " + " · ".join(cli_common._credential_lines(loop)))
    for name in cli_common._routes_of(loop).values():
        print(f"  would write route: {name}")
    if args.hooks:
        for line in _init_hooks_preview(loop, args):
            print(f"  {line}")
    if args.schedule:
        print(f"  would install the watchdog cron job ({args.schedule})")
    if loop.get("observer", {}).get("route"):
        print(f"  would write route: {loop['observer']['route']}")
    for line in shim_lines:
        print(f"  {line}")
    return 0


def _init_preflight(args, loop: dict) -> int | None:
    """2 when the loop, its observer route or a previous install's hooks already exist."""
    path = config.config_dir() / f"{loop['id']}.json"
    if path.exists():
        unfinished = install_marker.refusal(loop["id"])        # not one to change with `set`
        print(f"refused: {unfinished}" if unfinished else
              f"refused: loop {loop['id']!r} already exists; use `hermes dk set` "
              "to change it without losing observer destination/receipt bindings")
        return 2
    observer_name = (loop.get("observer") or {}).get("route")
    if observer_name and routes.route(observer_name):
        print(f"refused: route {observer_name!r} already exists and is not this observer's route")
        return 2
    if args.hooks:
        # A previous install's hooks on these routes still sign with that install's secret, and
        # this init writes the routes with a fresh one: a second set would leave the old ones live
        # but unable to authenticate, next to new paused ones. Refused (not adopted) while nothing
        # is written yet; see _stale_hooks_refusal for why.
        refusal = _stale_hooks_refusal(loop, args.admin_token)
        if refusal:
            print(refusal)
            return 2
    return None


def _init_take_back_config(path, previous_config) -> None:
    """Rollback: remove the config ``init`` wrote, or restore the previous one."""
    if previous_config is None:
        path.unlink(missing_ok=True)
    else:
        cli_common._restore_config(path, previous_config)


def _init_write(loop: dict, previous_config, receipt) -> tuple | int:
    """``(path, written_routes)``, or 2 with both taken back."""
    try:
        path = cli_common._write_config(loop)
    except Exception as exc:
        print(f"config install FAILED: {exc}; previous config unchanged")
        return 2
    print(f"loop config written: {path}")
    for line in _seat_lines(loop):
        print(line)
    for line in cli_common._parallel_lines(loop):
        print(f"  {line}")
    print("  credentials: " + " · ".join(cli_common._credential_lines(loop)))
    # A route that fails to land must not leave a loop installed with half its seats woken: the
    # config `init` just wrote and any route it just added are taken back out again, so a second
    # `init` starts from clean rather than from a loop nobody can see. The plugin's private copy
    # of what it wrote (secret included) is part of the same transaction: self-heal restores
    # from it, so it must never describe routes that failed. The receipt is what a later step's
    # rollback takes back (#2996 review F5, F6).
    undone = []

    def undo():
        if receipt.held is not None:        # None: the lock was never taken, no route written
            routes.restore_entries(receipt.held)
        _init_take_back_config(path, previous_config)
        undone.append(True)
    try:
        written_routes = init_routes.write(
            loop, receipt, lambda: cli_common._install_routes(loop).values(), undo)
    except Exception as exc:
        failure = exc
        try:
            if not undone and receipt.held is None:
                undo()
        except Exception as rollback_exc:
            failure = rollback_exc
        if not undone:
            print(f"ROLLBACK FAILED: {failure} — inspect config and routes manually")
            return 2
        print(f"route install FAILED: {exc}")
        print("  previous config and routes restored; fix the registry and re-run init")
        return 2
    for name in written_routes:
        print(f"route written: {name}")
    return path, written_routes


def _init_install_hooks(args, loop: dict, path, previous_config, receipt,
                        written_routes: list) -> list[str] | int:
    """The hooks' lines (none without ``--hooks``), or 2 with everything taken back."""
    try:
        return (cli_common._install_hooks(loop, args.admin_token, active=bool(getattr(args, "arm", False)))
                if args.hooks else [])
    except Exception as exc:
        failed = []
        try:
            init_routes.take_back(loop, receipt)
        except Exception as rollback_exc:
            failed.append(f"routes: {rollback_exc}")
        try:
            route_intent.forget(loop, written_routes)
        except Exception as rollback_exc:
            failed.append(f"route intent: {rollback_exc}")
        try:
            _init_take_back_config(path, previous_config)
        except Exception as rollback_exc:
            failed.append(f"config: {rollback_exc}")
        print(f"hook install FAILED: {exc}")
        if failed or "ROLLBACK FAILED" in str(exc):
            print("ROLLBACK FAILED — inspect before retrying: " + "; ".join(failed))
        else:
            print("  prior config and routes restored")
        return 2


def _sweep_job_lines(loop: dict, scheduled: bool) -> list[str]:
    """For a loop on the sweep: how long a pull request waits when the job is verified to run;
    and, where ``init`` has just been told the job is scheduled, what is wrong with it when it
    is not (a shared job that exists and is paused is "already scheduled" to ``init``)."""
    if not config.sweep_ingress(loop):
        return []
    waits, caveat = sweep_wait.line(loop), sweep_wait.caveat(loop)
    if scheduled and caveat:
        return [f"⚠️ {caveat}: `hermes dk doctor --loop {loop['id']}` has the rest"]
    return [waits] * bool(waits)


def _init_ingress_and_schedule(args, loop: dict) -> int | None:
    """Ingress lines, the arming ping and the watchdog job; 1 when the ping or the job failed."""
    if args.hooks and not config.hookless(loop):
        print(f"  {_hook_editor_line(loop, args.admin_token, getattr(args, 'arm', False), False)}")
    if config.sweep_ingress(loop):
        # #2991: nothing to create on GitHub. The sweep is the loop's ears, so it needs the job.
        init_held.born(args, loop)
        # Warned unless a job is there and verified to run: one that is broken, absent, or
        # that nothing here can vouch for leaves the loop hearing nothing, and says which.
        caveat = sweep_wait.caveat(loop)
        print("  (no repo hooks: the watchdog's sweep delivers this loop's pull requests)"
              + ("" if args.schedule or not caveat else
                 "\n  ⚠️ no --schedule was given: this loop hears nothing until a watchdog job "
                 f"runs (`hermes dk init --schedule {sweep_wait.EVERY} ...` or `hermes dk setup`, "
                 "then `hermes dk "
                 f"doctor --loop {loop['id']}`). Found: {caveat}"))
    elif config.app_ingress(loop):
        # #1239: no repo hooks; the App's webhook is pointed at its route instead.
        print(f"  next: hermes dk app-webhook --loop {loop['id']} --set   (points "
              f"{loop.get('ingress_app')}'s webhook at route {config.app_route(loop)})")
    elif not args.hooks:
        print("  (repo hooks not created — pass --hooks, or add them by hand with the route URLs)")
    # Armed at birth: prove the secret now, as `arm` does, rather than at the first real event.
    pinged = (cli_common._ping_loop_hooks(loop, args.admin_token)
              if args.hooks and getattr(args, "arm", False) else True)
    schedule_lines, scheduled = (_install_schedule(loop, args.schedule, args.watchdog_deliver)
                                 if args.schedule else ([], True))
    for line in schedule_lines + _sweep_job_lines(loop, bool(args.schedule and scheduled)):
        print(f"  {line}")
    if not scheduled:
        # Config, routes and hooks are in place; only the job is missing. Say so and fail, so an
        # install script's `init && ...` does not read a missing watchdog as success.
        print("\ninit INCOMPLETE: the watchdog job was not scheduled — run the command above, "
              f"then `hermes dk doctor --loop {loop['id']}`")
        return 1
    if not pinged:
        print(f"\ninit INCOMPLETE: a hook's ping was rejected — see the ❌ line above, then "
              f"`hermes dk doctor --loop {loop['id']}`")
        return 1
    return None


def _init_next_steps(args, loop: dict) -> None:
    """The numbered steps left after a complete install."""
    # The seats never hold a GitHub token: every write goes through the host broker with the token
    # files mapped above, so a GH_TOKEN in a seat profile's .env is only an extra copy to leak.
    lid = loop["id"]
    runtime = config.host_path("runtime")
    steps = ([f"create the runtime file {runtime} (`hermes dk setup --repo "
              f"{shlex.quote(loop['repo'])}` detects and writes it)"]
             if not runtime.exists() else []) + [
             f"hermes dk doctor --loop {lid}",
             f"hermes dk selftest --loop {lid} --no-model, then --pr N, then --pr N --live-turn"]
    if not config.has_fixer(loop):
        steps.append("this loop only reviews: it has no fixer seat, so a changes-requested "
                     "verdict goes back to the pull request's author and nothing is pushed")
    elif not config.unattended_fixer_push_enabled(loop):
        steps.append("decide the fix leg: unattended fixer pushes are off, so a changes-requested "
                     "verdict is held for you and no fixer turn starts. To let the fixer answer "
                     f"verdicts: {config.fixer_push_enable_command(loop)} "
                     "(read docs/operations.md on the PR-metadata race first)")
    if config.hookless(loop):
        pass                          # no repo hooks: the line above says what delivers instead
    elif args.hooks and not getattr(args, "arm", False):
        admin = f" --admin-token {args.admin_token}" if args.admin_token else ""
        steps.append(f"hermes dk arm --loop {lid}{admin}   (the hooks were created "
                     "paused)")
    elif args.hooks:
        steps.append("the hooks are ARMED: until the runtime file exists every turn is held")
    print("\nNext:")
    for n, step in enumerate(steps, 1):
        print(f"  {n}. {step}")
    print("  Seat tokens live only in the token files mapped above; a seat profile needs no "
          "GH_TOKEN.")


def _init_install_shims(loop: dict, path, previous_config, receipt,
                        written_routes: list) -> int | None:
    """The gate shims; 2 with the shims, routes and config taken back when one cannot be written.

    A loop without its shims has routes the gateway cannot run, so it is not an install to
    leave behind and call done (#2938 review F2). ``set`` and ``apply`` keep their own rule for
    a shim that fails on a loop that is already installed."""
    try:
        for line in gate_shims.install(loop):
            print(f"  {line}")
        return None
    except (OSError, config.ConfigError) as exc:
        failed = []
        for what, undo in (
                ("gate shims", lambda: gate_shims.remove(loop, [
                    other for other in config.all_loops() if other["id"] != loop["id"]])),
                ("routes", lambda: init_routes.take_back(loop, receipt)),
                ("route intent", lambda: route_intent.forget(loop, written_routes)),
                ("config", lambda: _init_take_back_config(path, previous_config))):
            try:
                undo()
            except Exception as rollback_exc:
                failed.append(f"{what}: {rollback_exc}")
        print(f"gate shim install FAILED: {exc}")
        print("ROLLBACK FAILED — inspect before retrying: " + "; ".join(failed) if failed else
              "  shims, routes and config taken back; fix the above and re-run init")
        return 2


def _init_install(args, raw: dict) -> tuple | int:
    """Verify, then config, routes, shims and hooks, as one install: ``(loop, the hooks'
    lines)``, or the exit code of a step that refused and took its writes back.

    Run inside ``install_marker.held()``, and that is why the checks are made here, again,
    though ``cmd_init`` has made them once (#2938 review F12): whether the loop exists and who
    owns its routes is only true while no other install or removal can run. Checked only
    before the lock, another ``init`` could finish in between and be written over, or "taken
    back" by this one's failure.

    The loop is marked as installing from before the first write until the hooks are in
    (``config.install_marker``, #2923), so a run that dies between those steps leaves a loop
    every reader refuses, not one that looks installed. What follows (the arming ping, the
    watchdog job) reports its own failure; ``setup`` or a person redoes it.

    Ctrl-C between those steps is no death: what was written is taken back and the interrupt
    goes on (``init_interrupt``, #2920). With the marker gone the install is done; nothing is
    taken back."""
    if isinstance(verified := _init_verify(args, raw), int):
        return verified
    loop, _shim_lines = verified
    if (code := _init_preflight(args, loop)) is not None:
        return code
    previous_config = None
    receipt = init_routes.Receipt(cli_common._routes_of(loop).values())
    hooking, was, hold = False, init_interrupt.before(loop), init_held.Hold(args, loop)
    with install_marker.marked(loop["id"]) as finished:
        try:
            if isinstance(written := _init_write(loop, previous_config, receipt), int):
                return written
            path, written_routes = written
            if (code := _init_install_shims(loop, path, previous_config, receipt,
                                            written_routes)) is not None:
                return code
            hooking = bool(args.hooks)   # set before the step: no hook is made without it
            hook_lines = _init_install_hooks(args, loop, path, previous_config, receipt,
                                             written_routes)
            if isinstance(hook_lines, int):
                return hook_lines
            if unheld := hold.take():       # while still marked: nothing runs the loop yet
                init_interrupt.take_back(loop, receipt, was, hooks_as=args.admin_token,
                                         hooking=hooking, said=f"init --held stopped: {unheld}")
                hold.let_go()
                return 2
            still_marked = finished()
        except KeyboardInterrupt:
            try:
                init_interrupt.take_back(loop, receipt, was,
                                         hooks_as=args.admin_token, hooking=hooking)
            finally:
                hold.let_go()               # after it, and only if the loop is gone
            raise
        if still_marked:
            print(f"the install finished, but its marker could not be removed ({still_marked}). "
                  "The loop is not run until that is removed by hand.")
            return 2
    return loop, hook_lines


def cmd_init(args) -> int:
    """Install a loop: write its config, its routes, and (on request) its hooks and cron job.

    The settings form supplies *who serves each seat* the same way it supplies the numeric knobs —
    as a default a new loop starts from — while explicit flags still win, because an operator
    installing a loop from the CLI on this machine should not have to depend on what a per-profile
    form happens to hold. Everything is validated (profiles, allowlists, credentials, route
    ownership) before the first file is written. Each step is an ``_init_*`` helper: one that
    refuses returns the exit code, which ``init`` returns.
    """
    if (code := _init_refuse_args(args)) is not None:
        return code
    d = settings_form.settings_defaults(_init_form(args))
    if isinstance(cli := _init_cli_credentials(args), int):
        return cli
    if isinstance(people := _init_people(args, d), int):
        return people
    if isinstance(effective := _init_credentials(args, d, *cli, people), int):
        return effective
    if (code := _init_weekly_report(args, d)) is not None:
        return code
    if isinstance(raw := _init_raw(args, d, people, *effective), int):
        return raw
    if (code := _init_raw_knobs(args, d, raw)) is not None:
        return code
    if isinstance(verified := _init_verify(args, raw), int):
        return verified                 # refused with nothing written, not even the lock
    if isinstance(notice := set_host_notice.for_init(args, verified[0]), int):
        return notice                   # #3132: refused before anything is written
    if args.dry_run:
        return _init_dry_run(args, *verified)
    try:
        with install_marker.held(make_dir=True):
            installed = _init_install(args, raw)       # verified again, now that nothing moves
    except install_marker.Busy:
        print("refused: another `init` or `uninstall` is running on this host right now; wait "
              "for it, then run this again")
        return 2
    except install_marker.Unusable as exc:
        print(f"refused: {exc}. Remove it, then run this again")
        return 2
    if isinstance(installed, int):
        return installed
    loop, hook_lines = installed
    for line in hook_lines:
        print(f"  {line}")
    set_host_notice.install_for_init(notice)
    if (code := _init_ingress_and_schedule(args, loop)) is not None:
        return code
    _init_next_steps(args, loop)
    return 0


# -- the parser for this module's commands (#676 step 7) --------------------------------------


def add_init(sub, d, both) -> None:  # noqa: ANN001
    """The ``init`` subcommand's parser, registered by ``cli.register_cli`` (#676)."""
    init = sub.add_parser("init", help="Configure a loop and install its routes")
    init.add_argument("--repo", required=True, help="owner/name")
    init.add_argument("--id", help="loop id (default: the repository name)")
    _init_seat_flags(init, d)
    _init_capacity_flags(init, d, both)
    _init_place_flags(init, d)
    _init_route_flags(init)
    set_host_notice.add_init_flags(init, d)
    _init_switch_flags(init, d)
    _init_review_only_flags(init)
    _init_review_flags(init)
    _init_ingress_flags(init)
    _init_turn_flags(init, d)
    init.add_argument("--hooks", action="store_true", help="create the GitHub hooks too, paused until `arm`")
    live = init.add_mutually_exclusive_group()
    live.add_argument("--arm", action="store_true",
                      help="with --hooks: create them armed (live at once) instead of paused")
    live.add_argument("--held-as", default="", metavar="ID",
                      help="--held, under an id: `arm --held-as ID` then starts this install "
                           "and no other. `setup --held-as` passes this")
    live.add_argument("--held", action="store_true",
                      help="install the loop held: on --ingress sweep it is paused until `arm` "
                           "(it is armed at install otherwise). Repo hooks are created paused "
                           "already. `setup` passes this")
    init.add_argument("--admin-token", default="",
                      help="login whose credential can create hooks: a token with "
                           "admin:repo_hook or repo, or a GitHub App with Webhooks: Read "
                           "and write")
    init.add_argument("--schedule", default="", help="e.g. 15m — install the watchdog cron job")
    init.add_argument("--watchdog-deliver", default="local", help="cron delivery target for watchdog alerts")
    init.add_argument("--dry-run", action="store_true",
                      help="print the seat mapping and what would be written, write nothing")
    init.set_defaults(func=cmd_init)


def _init_seat_flags(init, d) -> None:  # noqa: ANN001
    """``init``: the logins of the two working seats, and the verdict cap (their profiles are
    ``seat_flags``', added with the capacity flags)."""
    init.add_argument("--fixer", action="append", default=[],
                      help="GitHub login that pushes (repeatable; default: the plugin setting)")
    init.add_argument("--no-fixer", action="store_true",
                      help="install a loop that only reviews: no fixer seat, login or profile. "
                           "It reviews the pull requests of its --review-only authors and "
                           "nothing is ever pushed. `setup --add-fixer` adds one later")
    init.add_argument("--reviewer", action="append", default=[],
                      help="GitHub login that may review (repeatable; default: the plugin setting)")
    init.add_argument("--reviewer-seat", help="the login the reviewer route serves")
    init.add_argument("--reviewer-agent", default="", help="display name for the reviewer (default: profile)")
    init.add_argument("--fixer-agent", default="", help="display name for the fixer")
    init.add_argument("--cap", type=int, default=d["cap"],
                      help="verdicts allowed before adjudication")


def _init_capacity_flags(init, d, both) -> None:  # noqa: ANN001
    """``init``: how many PRs each seat works at once, and the rest of the per-seat table shared
    with ``setup`` and ``set`` (#1484): profiles, turn budgets, steps and daily tokens."""
    # None, not the settings value: a flag nobody passed must not be written as a seat
    # override, or the loop default is dead for that seat forever (#76). cmd_init fills in the
    # settings form's values at read time.
    init.add_argument("--concurrency", type=int, default=None,
                      help=f"default PRs per seat at once: 1 = serialized (default: {both}, "
                           "from the plugin settings). Above 1 needs --clone unless the "
                           "isolated worker's runtime file exists, because each "
                           "run then gets its own clone or sandbox. Override per seat with "
                           "--reviewer-concurrency / --fixer-concurrency.")
    seat_flags.add(init, "init", d)



def _init_place_flags(init, d) -> None:  # noqa: ANN001
    """``init``: where the loop works, and the credentials it works as."""
    init.add_argument("--base", default=d["base"],
                      help="the branch PRs target; only PRs against it are reviewed")
    init.add_argument("--clone", default=d["clone"], help="local clone the runs may use")
    init.add_argument("--root", action="append", default=[], help="a directory reviews may clean (repeatable)")
    init.add_argument("--state-dir", default="",
                      help="where this loop keeps its state files (default: "
                           "~/.hermes/state/diaktoros/<id>; ~/.hermes/state/review-loops/<id> "
                           "is only a leftover until `migrate` moves it)")
    init.add_argument("--token", action="append", default=[], help="login=/path/to/pat (repeatable)")
    init.add_argument("--app", action="append", default=[], metavar="LOGIN=APP_ID:KEY",
                      help="a GitHub App identity instead of a PAT, for a seat, the reader, the adjudicator or the hook admin (--admin-token): <app-slug>[bot]=APP_ID:/abs/path/to/key.pem (repeatable; the key stays on the host, mode 0600)")
    init.add_argument("--read-token", default="",
                      help="required: login whose token reads GitHub — its own account, never "
                           "a seat or the adjudicator login (the four-identity rule)")
    init.add_argument("--skill", default="",
                      help="skill the seats are told to load. A plugin-provided skill is "
                           "qualified, e.g. diaktoros:review-loop")


def _init_route_flags(init) -> None:  # noqa: ANN001
    """``init``: the optional adjudicator and observer routes."""
    init.add_argument("--adjudicator-route", default="",
                      help="route name for the adjudicator (e.g. <id>-breach): setting it "
                           "turns adjudication on when the verdict cap is spent")
    init.add_argument("--adjudicator-login", default=None,
                      help="optional fourth GitHub account the ruling is also posted as (needs "
                           "--adjudicator-route and its own --token LOGIN=/path)")
    init.add_argument("--adjudicator-profile", default="",
                      help="Hermes profile for the adjudicator (default: the plugin setting, "
                           "else the launch profile)")
    init.add_argument("--observer-route", default="",
                      help="route name for the read-only observer feed "
                           "(default: <id>-observe)")
    init.add_argument("--observer-profile", default="",
                      help="Hermes profile the observer feed belongs to (its chat) — naming "
                           "one switches the feed on")
    init.add_argument("--observer-deliver", default="telegram",
                      help="where the gateway delivers the feed (telegram, discord, ...); "
                           "the feed never wakes an agent")
    init.add_argument("--observer-events", default="",
                      help="comma-separated transitions to send, from "
                           f"{','.join(observer.EVENTS)} (default: all)")
    init.add_argument("--observer-digest-min", type=int, default=0,
                      help="batch the feed into one message per this many minutes "
                           "(0 = one notice per transition)")
    init.add_argument("--observer-weekly-report", default="",
                      help="send the week's report to the feed once a week, at a weekday "
                           "and UTC time like 'mon 09:00' (default: none)")
    init.add_argument("--observer-urgent-route", default="",
                      help="second route for urgent notices (failed, held, escalation, ruling, "
                           "stall, conflict, uncertain); routine ones keep the main feed")
    init.add_argument("--observer-urgent-profile", default="",
                      help="profile for the urgent route (default: the observer profile)")
    init.add_argument("--observer-urgent-deliver", default="",
                      help="where the gateway delivers urgent notices (default: the feed's)")


def _init_switch_flags(init, d) -> None:  # noqa: ANN001
    """``init``: the gateway, the loop's clocks, and its on/off switches."""
    _init_clock_flags(init, d)
    init.add_argument("--review-only-update", choices=("on", "off"), default=None,
                      help="push a clean merge of the base into a review-only author's PR "
                           "branch (same repository only; off by default; turning it on "
                           "needs --acknowledge-branch-push)")
    init.add_argument("--acknowledge-branch-push", action="store_true",
                      help="accept that the host pushes to a branch the loop does not own; "
                           "required to turn --review-only-update on")
    for flag, text in (
            ("--review-after-ci", "start each review after the head's checks finish (up to an "
                                  "hour)"),
            ("--fix-ci", "hand a failed required check on a fixer's PR to the fixer, one turn per "
                         "head; needs unattended fixer pushes"),
            ("--ci-webhook", "act on a finished CI run when GitHub reports it: the fixer's hook "
                             "also carries check_suite"),
            ("--comment-webhook", "wake the issue fixer on a maintainer's issue reply when GitHub "
                                  "reports it: the triage hook also carries issue_comment"),
            ("--protection-webhook", "re-check the base's protection when its rules change: the "
                                     "reviewer's hook also carries branch_protection_rule and "
                                     "repository_ruleset"),
            ("--fixer-scope-lock", "hold a fix round that changes files its findings do not name "
                                   "for a maintainer; needs unattended fixer pushes"),
            ("--bounce-before-review", "send a fixer head back to the fixer before its review when "
                                       "the PR changes code but no test or a finding is marked "
                                       "not fixed (on by default); needs unattended fixer pushes"),
            ("--adjudicator-approves", "on an ACCEPT ruling with green checks, approve as the "
                                       "adjudicator login and dismiss the change request it "
                                       "overruled"),
            ("--adjudicator-file-issues", "file the findings a ruling lets through as issues, by the reader, labelled adjudicator-found"),
            ("--adjudicator-ruled-round", "grant one more fixer round on an unfinished-work REJECT, from the ruling's must-do list, once per PR"),
            ("--change-proof", "run each reviewed head's changed tests on its merge base and at the head, and show the reviewer"),
            ("--main-flake-rerun", "rerun main's failed CI jobs once when they look like a flake, before a red-main notice"),
            ("--pr-infra-rerun", "rerun a PR's jobs red before any test ran, once a head"),
            ("--update-behind", "merge the base into a loop PR that fell behind, keeping its approval when the merge touches nothing the PR changed"),
            ("--review-only-rerequest-grants", "a maintainer's GitHub re-request of the reviewer at a review-only PR's cap grants one more verdict, as `review --another-round` does"),
            ("--attribution", "sign what the loop posts with 'Automated by Diaktoros'")):
        on = d[flag[2:].replace("-", "_")]
        init.add_argument(flag, choices=("on", "off"), default=None,
                          help=f"{text} (default {'on' if on else 'off'})")


def _init_clock_flags(init, d) -> None:  # noqa: ANN001
    """``init``: the gateway and the loop's clocks."""
    init.add_argument("--host", default=d["host"],
                      help="your gateway webhook origin (required unless set in plugin settings)")
    init.add_argument("--grace-min", type=int, default=d["grace_min"],
                      help="minutes a PR may sit quiet before the watchdog reports a stall")
    init.add_argument("--ttl-min", type=int, default=d["ttl_min"],
                      help="how long a run may hold its seat slot")
    init.add_argument("--inflight-ttl-min", type=int, default=d["inflight_ttl_min"],
                      help="how long an in-flight mark blocks a second run at the same head")
    init.add_argument("--reply-settle-seconds", type=int, default=d["reply_settle_seconds"],
                      metavar="N", help="seconds a fix turn a maintainer's reply woke waits "
                                        "before it starts, 0-3600, 0 = at once (default: the "
                                        "plugin setting, else 120)")


def _init_review_only_flags(init) -> None:  # noqa: ANN001
    """``init``: review-only authors, their limits, and operator agents."""
    init.add_argument("--review-only-cap", default=None, metavar="N",
                      help="verdicts the reviewer gives one review-only PR before it waits "
                           "for `review --another-round`, 1-1000 (default: the plugin "
                           "setting, else the review cap)")
    init.add_argument("--ci-fix-cap", default=None, metavar="N",
                      help="CI-fix turns per PR before a red head waits for you, 1-10 "
                           "(default: the plugin setting, else 3)")
    init.add_argument("--change-proof-max", default=None, metavar="N",
                      help="changed tests the change proof runs per head, 1-50 (default: the plugin setting, else 20)")
    init.add_argument("--provider-breaker-failures", default=None, metavar="N",
                      help="turns in a row killed by a provider error before the account waits, "
                           "0-20, 0 = off (default: the plugin setting, else 3)")
    init.add_argument("--review-only-daily", default=None, metavar="N",
                      help="reviewer turns a day on review-only PRs, 1-1000 (default: the "
                           "plugin setting, else no cap)")
    init.add_argument("--review-only", action="append", default=None,
                      help="a GitHub login whose PRs the reviewer reviews but the fixer never touches (repeat it, or comma-separated) (default: the plugin setting)")
    init.add_argument("--maintainer", action="append", default=None,
                      help="a GitHub login trusted to direct the loop, triage on or off: its comments reach the seats and its re-request starts a fresh review (repeat it, or comma-separated) (default: the plugin setting)")
    init.add_argument("--operator-agent", action="append", default=None,
                      help="a GitHub login of an agent that posts as the operator's own account; its comments reach the seats as maintainer data, labelled operator agent (repeat it, or comma-separated) (default: the plugin setting)")


def _init_review_flags(init) -> None:  # noqa: ANN001
    """``init``: what gates and informs a review: required checks, the shadow, reserved paths."""
    init.add_argument("--required-check", action="append", default=None,
                      help="a check run or status context that gates an approval, exactly as GitHub names it (repeat it; none = every check gates) (default: the plugin setting)")
    setup_steps.add(init)
    init.add_argument("--shadow-profile", default=None,
                     help="the Hermes profile shadow reviews run as (#218): a second reviewer model whose verdicts are recorded, never posted (default: the plugin setting, else none)")
    init.add_argument("--shadow-every", type=int, default=None,
                     help="shadow one in this many reviewer turns, 1-1000 (default: the plugin setting, else 5)")
    init.add_argument("--shadow-escalate", choices=("on", "off"), default=None,
                      help="on: a PR is not ready to merge while its shadow review is running, or after it requested changes (#1004); needs --shadow-every 1 or a --shadow-always-path (default: the plugin setting, else off)")
    init.add_argument("--shadow-file-issues", choices=("on", "off"), default=None,
                      help="on: the issues a shadow review asks to file are filed by the reader once the real review exists and did not file them, labelled shadow-found, up to --shadow-issues-daily a day (#914) (default: the plugin setting, else off)")
    init.add_argument("--shadow-issues-daily", default=None, metavar="N",
                      help="most shadow-found issues filed per rolling 24 hours, 0-1000; 0 = no cap (#1515) (default: the plugin setting, else 25)")
    init.add_argument("--shadow-always-path", action="append", default=None, metavar="GLOB",
                      help="a glob for paths whose change always gets a shadow review, whatever --shadow-every says (#1788; repeat it; '*' also matches '/') (default: the plugin setting)")
    init.add_argument("--shadow-never-path", action="append", default=None, metavar="GLOB",
                      help="a glob for paths a PR may change without a shadow review: one that changes only these gets none (#1788; repeat it; an always path wins) (default: the plugin setting)")
    init.add_argument("--human-path", action="append", default=None,
                      help="a glob pattern for paths only a human may approve: the loop's approval of a diff touching one is left to a person (repeat it; none = no path reserved) (default: the plugin setting)")
    init.add_argument("--generated", action="append", default=None, metavar="PATH[,PATH]=COMMAND",
                      help="generated files the host regenerates when a PR's only merge conflicts are in them: PATH[,PATH...]=COMMAND, run in the sandbox on the merged tree (repeat it; none = off) (default: the plugin setting)")
    init.add_argument("--ci-covers", action="append", default=None, metavar="CHECK=COVERS",
                      help="what a CI check covers, told to the reviewer (#756): CHECK=COVERS, e.g. 'tests (3.14)=full unit suite and harness' (repeat it; none = the reviewer is told nothing) (default: the plugin setting)")
    init.add_argument("--price", action="append", default=None, metavar="MODEL=IN/CACHED/OUT",
                      help=prices.HELP + " (default: the plugin setting)")


def _init_ingress_flags(init) -> None:  # noqa: ANN001
    """``init``: where events arrive, the merge check, and the fixer's always-run check."""
    init.add_argument("--ingress", choices=("repo-hooks", "app-webhook", "sweep"), default=None,
                      help=INGRESS_HELP)
    init.add_argument("--ingress-app", default=None, help="with --ingress app-webhook: the bot login of the GitHub App whose webhook delivers (mapped with --app)")
    init.add_argument("--merge-check", choices=("auto", "on", "off"), default=None,
                      help="post the diaktoros/review merge check: auto (on when the reviewer is a GitHub App), on (a PAT loop gets a commit status) or off")
    init.add_argument("--fixer-check", default=None,
                      help="one command the fixer runs before every push or issue-fix PR, besides its touched tests (chain several with &&; '' for none) (default: the plugin setting)")


def _init_turn_flags(init, d) -> None:  # noqa: ANN001
    """``init``: the loop's turn budget, and the issue-fix daily cap ``init`` refuses (each seat's
    own knobs are ``seat_flags``')."""
    init.add_argument("--turn-budget", type=int, default=d["turn_budget_s"],
                      help="seconds one isolated seat turn may run, build and tests included "
                           f"(default {d['turn_budget_s']}; the sandbox is killed past it)")
    init.add_argument("--fix-daily-turns", type=int, default=None,
                      help="issue-fix turns per day: refused here, a new loop has no "
                           "triage block; set it with `triage --enable ... --fix-daily-turns N` "
                           "(0 = ignore)")
