"""The checks ``normalize`` runs on a loop file, in order (#1349, split from the core): each step
fills its settings' defaults and refuses what would make a run ambiguous, reading what the steps
before it set, so their order is the order of the refusals. ``normalize`` itself stays in the
core and calls them as ``loop_checks.<name>``. Each step reaches the core through ``config``
(``from .. import config``), so a patch on a core rule reaches it too.
"""
from __future__ import annotations


from .. import config, toolchains, util
from ..config import blocks, credentials, lists, number_settings, prices


def _check_lists_and_modes(loop: dict, where: str) -> None:
    """The list settings, ``ingress`` (and its App) and ``merge_check``."""
    loop["fixer_check"] = lists.check_fixer_check(loop["fixer_check"], where)
    loop["required_checks"] = lists.check_required_checks(loop["required_checks"], where)
    loop["ci_setup_steps"] = lists.check_ci_setup_steps(loop.get("ci_setup_steps"), where)
    loop["human_paths"] = lists.check_human_paths(loop["human_paths"], where)
    loop["generated"] = lists.check_generated(loop["generated"], where)
    loop["toolchains_waived"] = toolchains.check_waived(loop.get("toolchains_waived"), where)
    loop["ci_coverage"] = lists.check_ci_coverage(loop["ci_coverage"], where)
    loop["prices"] = prices.check_prices(loop["prices"], where)
    if loop.get("ingress") not in config.INGRESS_MODES:
        raise config.ConfigError(f"{where}: 'ingress' must be one of {', '.join(config.INGRESS_MODES)}")
    loop["ingress_app"] = str(loop.get("ingress_app") or "").strip()
    if loop["ingress"] == "app-webhook":
        # Validated on ``lower()`` (``APP_LOGIN`` is ASCII-only), looked up in ``apps`` by
        # ``util.login_entry`` (#1940); a non-object ``apps``: ``check_apps``'s refusal (#2657).
        app, apps = loop["ingress_app"], loop.get("apps")
        mapped = ({str(k): True for k in apps} if isinstance(apps, dict) else
                  blocks.check_apps(apps if config.APP_LOGIN.match(app.lower()) else None, {}, where))
        if not config.APP_LOGIN.match(app.lower()) or not util.login_entry(mapped, app):
            raise config.ConfigError(f"{where}: 'ingress' app-webhook needs 'ingress_app': the bot login "
                              "of a GitHub App mapped in 'apps' (its webhook delivers this loop's "
                              "events)")
    if loop.get("merge_check") not in config.MERGE_CHECK_MODES:
        raise config.ConfigError(f"{where}: 'merge_check' must be one of {', '.join(config.MERGE_CHECK_MODES)} "
                          "(auto: on when the reviewer is a GitHub App)")


def _check_identity(loop: dict, where: str) -> None:
    """``repo`` and ``id``, the fixers, reviewers and review-only authors, and the skill's name."""
    repo = str(loop.get("repo") or "").strip()
    if repo.count("/") != 1:
        raise config.ConfigError(f"{where}: 'repo' must be 'owner/name', got {repo!r}")

    loop["id"] = str(loop.get("id") or repo.split("/")[-1]).strip()
    loop["repo"] = repo.lower()
    loop["fixers"] = lists._check_logins(loop.get("fixers"), "fixers", where)
    loop["reviewers"] = lists._check_logins(loop.get("reviewers"), "reviewers", where)
    if not loop["fixers"] and not _only_reviews(loop):
        raise config.ConfigError(f"{where}: 'fixers' must list at least one GitHub login")
    if not loop["reviewers"]:
        raise config.ConfigError(f"{where}: 'reviewers' must list at least one GitHub login")
    loop["review_only"] = lists.check_review_only(loop.get("review_only"), loop, where)
    if not loop["fixers"]:
        _check_only_reviews(loop, where)
    # A plugin skill is qualified by the plugin's name, and the plugin was renamed (#425): a loop
    # written before still names the old one, which no longer exists. Read it as the new name.
    if isinstance(loop.get("skill"), str) and loop["skill"].startswith(config.OLD_SKILL_PREFIX):
        loop["skill"] = config.SKILL_PREFIX + loop["skill"][len(config.OLD_SKILL_PREFIX):]


def _only_reviews(loop: dict) -> bool:
    """Whether the loop file asks for a loop with no fixer seat (#2965), one that only reviews:
    no ``fixers`` (the caller's half) and no ``seats.fixer``. One with a fixer seat and no
    fixers is still refused."""
    seats = loop.get("seats")
    return isinstance(seats, dict) and not seats.get("fixer")


def _check_only_reviews(loop: dict, where: str) -> None:
    """A loop with no fixer seat: somebody's pull requests to review, and nothing set that only
    a fixer could do. Each is refused by name here, so none loads and quietly never happens."""
    if not loop["review_only"]:
        raise config.ConfigError(f"{where}: a loop with no fixer seat reviews its 'review_only' "
                                 "authors' pull requests; list at least one")
    asked = [key for key in ("unattended_fixer_push", "fix_ci", "update_behind",
                             "review_only_update", "fixer_check", "fixer_scope_lock")
             if loop.get(key)]
    if asked:
        raise config.ConfigError(f"{where}: {', '.join(asked)} need{'s' * (len(asked) == 1)} a "
                                 "fixer seat, and this loop has none (no 'fixers', no seats.fixer)")


def _check_seats(loop: dict, where: str) -> dict:
    """The reviewer and fixer seats, each with its own route; returns them (``loop['seats']``).
    A loop that only reviews (``_only_reviews``) has the reviewer's alone."""
    seats = {}
    if not isinstance(loop.get("seats"), dict):
        raise config.ConfigError(f"{where}: 'seats' must be an object with reviewer and fixer")
    for seat in config.loop_seats(loop):
        if not isinstance(loop["seats"].get(seat) or {}, dict):
            raise config.ConfigError(f"{where}: seats.{seat} must be an object")
        seat_cfg = dict(loop["seats"].get(seat) or {})
        if not seat_cfg.get("route"):
            raise config.ConfigError(f"{where}: seats.{seat}.route is required")
        if not seat_cfg.get("profile"):
            raise config.ConfigError(f"{where}: seats.{seat}.profile is required")
        seat_cfg.setdefault("login", loop["reviewers"][0] if seat == "reviewer"
                            else (loop["fixers"][0] if len(loop["fixers"]) == 1 else ""))
        seat_cfg.setdefault("agent", seat_cfg["profile"].capitalize())
        seats[seat] = seat_cfg
    loop["seats"] = seats
    if "fixer" in seats and str(seats["reviewer"]["route"]) == str(seats["fixer"]["route"]):
        # One route for two seats: one hook would wake (and "arm") both, and the gate script
        # bound to it can only be one of the two. Refused on load, not only at init/apply.
        raise config.ConfigError(f"{where}: seats.reviewer.route and seats.fixer.route are both "
                          f"{seats['reviewer']['route']!r} — each seat needs its own route")
    return seats


def _check_reviewer_and_adjudicator(loop: dict, seats: dict, where: str) -> None:
    """``reviewer_seat``, and the ``adjudicator`` block (a route-less one is dropped)."""
    loop["reviewer_seat"] = str(loop.get("reviewer_seat")
                               or seats["reviewer"].get("login") or "").lower()
    if not loop["reviewer_seat"]:
        raise config.ConfigError(f"{where}: 'reviewer_seat' (or seats.reviewer.login) is required")

    adj = {k: v for k, v in (loop.get("adjudicator") or {}).items()}
    if adj and not adj.get("route") and set(adj) <= {"profile"}:
        # A route-less adjudicator carries no configuration at all — it is exactly what the
        # normalized form writes. Dropping it is what lets our own output be read back; anything
        # with more than a profile and still no route is a real mistake and raises below.
        adj = {}
    if adj and not adj.get("route"):
        raise config.ConfigError(f"{where}: adjudicator.route is required when adjudicator is set")
    if adj:
        adj.setdefault("profile", "default")
    loop["adjudicator"] = adj


def _check_limits(loop: dict, where: str) -> None:
    """``cap``, the review-only limits, the CI-fix, proof and breaker limits, the reply settle."""
    loop["cap"] = number_settings._as_int(loop["cap"], "cap", where)
    if loop["cap"] < 2:
        raise config.ConfigError(f"{where}: 'cap' is the number of verdicts allowed; must be >= 2")

    for key in ("review_only_cap", "review_only_daily"):
        loop[key] = lists._check_review_only_limit(loop.get(key), key, where)
    loop["ci_fix_cap"] = lists.check_ci_fix_cap(loop.get("ci_fix_cap"), where)
    loop["change_proof_max"] = lists.check_change_proof_max(loop.get("change_proof_max"), where)
    for key, check in (("provider_breaker_failures", lists.check_provider_breaker_failures),
                       ("finding_fix_cap", lists.check_finding_fix_cap),
                       ("reply_settle_seconds", lists.check_reply_settle_seconds)):   # #2248
        loop[key] = check(loop.get(key), where)
    for key in ("cooldown_h", "marker_grace_min"):
        loop[key] = number_settings._positive_number(loop.get(key), key, where)
    for key in ("grace_min", "ttl_min"):
        loop[key] = _whole_minutes(loop.get(key), key, where)


def _whole_minutes(value, key: str, where: str) -> int:
    """``grace_min``/``ttl_min``: a whole number of minutes >= 1 (``null`` or ``""`` = the
    default). ``config.stall_grace_s`` and ``config.seat_ttl_s`` do ``int(...)`` on these in the
    watchdog sweep, doctor and explain, so a value they cannot read must fail when the loop file
    loads (#1692). A numeric string (``"40"``, what the settings form pushes) reads as its number,
    as every other integer setting does (``number_settings._as_int``). The ceiling,
    ``config.TIMER_MINUTES_MAX``, keeps the sweep's float arithmetic and the seat ledger's
    ``LoopState.minutes`` reading the same number as ``config.seat_died_after_s``."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return config.DEFAULTS[key]
    minutes = number_settings._as_int(value, key, where)
    if not 1 <= minutes <= config.TIMER_MINUTES_MAX:
        raise config.ConfigError(f"{where}: {key!r} must be a whole number of minutes, "
                                 f"1-{config.TIMER_MINUTES_MAX}")
    return minutes


def _check_tokens(loop: dict, where: str) -> None:
    """``tokens`` (absolute paths), ``apps``, and the named reader, ``read_token``."""
    loop["tokens"] = {k: str(v) for k, v in (loop.get("tokens") or {}).items()}
    for login, token_path in loop["tokens"].items():
        # Every CLI writer refuses an empty login (cli/common.py _split_token_pair); a hand-edited
        # or restored loop must not smuggle one in, or doctor prints a green, nameless identity.
        if not login.strip():
            raise config.ConfigError(f"{where}: tokens.{login}: the login is empty — name the "
                                     "account this token file belongs to")
        # Nor a padded one (#1692): no CLI writer keeps the spaces, and util.login_entry would
        # miss tokens[" rev-bot"] for rev-bot while doctor printed it as a green identity.
        if login != login.strip():
            raise config.ConfigError(f"{where}: tokens.{login!r}: the login has leading or "
                                     f"trailing whitespace — write it as {login.strip()!r}")
        # A relative path would resolve from whatever the current directory is at use time.
        problem = config.relative_path_problem(token_path)
        if problem:
            raise config.ConfigError(f"{where}: tokens.{login}: {problem}")
    loop["apps"] = blocks.check_apps(loop.get("apps"), loop["tokens"], where)
    if clash := credentials.case_clash(loop):
        raise config.ConfigError(f"{where}: {clash}")
    # The reader is named, never inferred: taking "the first token" would make whichever seat
    # happens to be listed first the account every gate reads GitHub as.
    loop["read_token"] = str(loop.get("read_token") or "").strip()
    if not loop["read_token"]:
        raise config.ConfigError(f"{where}: 'read_token' is not set, and the reader is never inferred "
                          "from 'tokens' — add \"read_token\": \"<login>\" naming the reader's "
                          "own account, with its own entry in 'tokens' or 'apps'. `hermes dk set` "
                          f"writes both: {credentials.reader_fix(loop, stand_in='LOGIN')}; "
                          f"{config.FOUR_IDENTITY_RULE}")


def _add_optional_seats(loop: dict, seats: dict, raw_seats: dict, where: str) -> None:
    """The adjudicator, triage and shadow seats, with the ``triage`` and ``shadow`` blocks."""
    adjudicator_seat = blocks._adjudicator_seat(raw_seats.get("adjudicator"), loop, where)
    if adjudicator_seat:
        seats["adjudicator"] = adjudicator_seat
    loop["triage"] = blocks.normalize_triage(loop.get("triage"), loop, where)
    triage_seat = blocks._triage_seat(raw_seats.get("triage"), where)
    if triage_seat:
        seats["triage"] = triage_seat
    loop["shadow"] = blocks.normalize_shadow(loop.get("shadow"), where)
    shadow_seat = blocks._triage_seat(raw_seats.get("shadow"), where, "shadow")
    if shadow_seat:
        seats["shadow"] = shadow_seat


def _check_roots(loop: dict, where: str) -> None:
    """``roots``: none may be a directory cleanup must not delete children of."""
    loop["roots"] = [str(p) for p in (loop.get("roots") or [])]
    for root in loop["roots"]:
        reason = blocks.dangerous_root(root)
        if reason:
            raise config.ConfigError(f"{where}: root {root!r} is {reason}; cleanup deletes PR-named "
                              f"children of every root, so a root must be a dedicated directory")


def _check_run_concurrency(loop: dict, seats: dict, where: str) -> None:
    """``concurrency``, the loop's and each seat's."""
    # `or 1` here would swallow a literal 0 into "serialized", which is the worst kind of silent
    # correction: the operator asked for something invalid and got a loop that looks configured.
    raw_capacity = loop.get("concurrency")
    if raw_capacity is None or raw_capacity == "":
        raw_capacity = 1
    loop["concurrency"] = number_settings._as_int(raw_capacity, "concurrency", where)
    if loop["concurrency"] < 1:
        raise config.ConfigError(f"{where}: 'concurrency' must be >= 1 (1 = serialized)")

    for seat in config.loop_seats(loop):
        raw = seats[seat].get("concurrency")
        if raw is None or raw == "":
            continue
        seats[seat]["concurrency"] = number_settings._as_int(raw, f"seats.{seat}.concurrency", where)
        if seats[seat]["concurrency"] < 1:
            raise config.ConfigError(f"{where}: seats.{seat}.concurrency must be >= 1 (1 = serialized)")


def _check_turn_limits(loop: dict, seats: dict, where: str) -> None:
    """``turn_budget_s``, and each seat's budget, daily turns and tokens, and step limit."""
    loop["turn_budget_s"] = config.validate_budget(
        config.DEFAULT_TURN_BUDGET_S if loop.get("turn_budget_s") in (None, "") else loop["turn_budget_s"],
        "'turn_budget_s'", where)
    for seat in config.loop_seats(loop):
        if seats[seat].get("turn_budget_s") not in (None, ""):
            seats[seat]["turn_budget_s"] = config.validate_budget(
                seats[seat]["turn_budget_s"], f"seats.{seat}.turn_budget_s", where)
        if seats[seat].get("daily_turns") not in (None, ""):
            seats[seat]["daily_turns"] = config.validate_daily_turns(
                seats[seat]["daily_turns"], f"seats.{seat}.daily_turns", where)
        if seats[seat].get("daily_tokens") not in (None, ""):
            seats[seat]["daily_tokens"] = config.validate_daily_tokens(
                seats[seat]["daily_tokens"], f"seats.{seat}.daily_tokens", where)
        if seats[seat].get("max_steps") not in (None, ""):
            seats[seat]["max_steps"] = config.validate_max_steps(
                seats[seat]["max_steps"], f"seats.{seat}.max_steps", where)


def _check_isolation(loop: dict, where: str) -> None:
    """More than one run at once needs isolation: a clone or the isolated worker."""
    if not loop.get("clone") and not isolated_runtime_configured():
        # Above one run at once, isolation is not a preference: with no clone to isolate from and
        # no isolated worker to launch the turns, two runs would share whatever checkout they
        # find, which is the wrong-verdict bug. Check the effective value per seat, so a
        # seat-level 2 is caught even when the loop default is 1. Every seat with its own capacity
        # counts (``capacity_seats``: reviewer, fixer, and shadow / triage when run or pinned), so
        # two shadow turns are refused exactly like two reviews (#1693).
        for seat in config.capacity_seats(loop):
            if config.seat_concurrency(loop, seat) > 1:
                raise config.ConfigError(
                    f"{where}: seats.{seat}.concurrency > 1 requires 'clone' "
                    f"(runs must be isolated), or the isolated worker's runtime file "
                    f"{config.host_path('runtime')} (`hermes dk setup` writes it)")


def isolated_runtime_configured() -> bool:
    """Whether this host has the isolated worker's runtime file, so every turn runs isolated.

    The one place that decides when parallel runs need no ``clone``. Production turns are only
    launched by the isolated worker (``gate.enqueue_isolated``), which gives each its own
    exact-head export and sandbox and never a shared writable checkout; without this file it
    cannot start (``gate.resume_isolated`` checks the same file), and ``clone`` stays the only
    isolation source. Presence only: ``doctor`` and ``selftest`` check the file is valid. The
    legacy shared-checkout path (``gate.take_seat``) does not rely on this: it queues a run it
    cannot isolate above concurrency 1 whatever is configured.
    """
    return config.host_path("runtime").is_file()
