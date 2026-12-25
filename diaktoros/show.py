"""``hermes dk show``: every setting a loop has, its effective value and where it came from (#555).

Read-only. One row per setting, built from the *same* accessors the loop runs with (``config``'s
``seat_concurrency``, ``review_only_cap``, ``max_steps``, ...) so this never states a value the
loop would not use. Where the value came from is read off the raw loop file:

* ``loop file`` - the file sets it;
* ``derived``   - the file does not, and the value follows another setting (see ``note``);
* ``default``   - the file does not, and the built-in default applies.

The plugin settings form is *not* a source for a running loop: it supplies defaults for a new loop
and `apply --loop` pushes it. A form value the loop does not hold is shown as a ``note``, never as
the effective value, so `show` cannot say a setting is on when the loop would not act on it.

Token values are never read: ``tokens`` rows show the file paths from the loop file, and
``apps`` rows the App ids and key paths, never a key.
"""
from __future__ import annotations

import json
import os

from . import config, host_notice, observer, util
from .config import settings_form
from .config import lists
from .config import prices

# Every key `show` covers. The tests compare these against SETTINGS_SCHEMA, DEFAULTS, TRIAGE_KEYS
# and the observer keys, so a key added to the loop without a row here turns a test red.
OBSERVER_KEYS = ("route", "profile", "deliver", "mute", "events", "digest_min", "weekly_report",
                 "urgent_route", "urgent_profile", "urgent_deliver")
SEAT_FILE_KEYS = ("route", "profile", "login", "agent", "concurrency", "turn_budget_s",
                  "daily_turns", "daily_tokens", "max_steps")

_UNSET = "(unset)"


def _dig(data, path):
    for part in path:
        if not isinstance(data, dict) or part not in data:
            return None
        data = data[part]
    return data


def _in_file(raw: dict, path) -> bool:
    value = _dig(raw, path)
    return value is not None and value != "" and value != [] and value != {}


def _plain(value):
    """A JSON-safe copy: sets and tuples become sorted lists."""
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (set, frozenset)):
        return sorted(_plain(v) for v in value)
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


class _Row:
    def __init__(self, name, path, value, meaning, *, schema=False, derived="", off="",
                 on=None, note=""):
        self.name, self.path, self.value, self.meaning = name, tuple(path), value, meaning
        self.schema, self.derived, self.off, self.on, self.note = schema, derived, off, on, note


def _switches(loop: dict, schema, rows: list, enable: str) -> None:
    """The plain on/off settings' rows (``_rows``' ``schema``). A switch that is on but lacks
    what it needs to act says so: it is inert."""
    pushes = "" if config.unattended_fixer_push_enabled(loop) else f"unattended fixer pushes ({enable})"
    login = "" if config.adjudicator_login(loop) else "the adjudicator comment login (--adjudicator-login)"
    from . import review_asks   # here, not module level: review_asks imports the gate
    asks = ("a reviewer GitHub can request, not a GitHub App" if config.reviewer_is_app(loop)
            else "a maintainer (maintainers or operator_agents)" if not config.maintainers(loop)
            else (f"an observer feed that sends granted ({why})" if (why := review_asks.unannounced(loop))
                  else ""))
    for key, off, needs in (
            ("review_only_update", "a conflicting review-only PR gets a notice, no merge push", ""),
            ("review_after_ci", "a review starts at once, with whatever CI has finished", ""),
            ("fix_ci", "red CI on fixer PRs waits for a review", pushes),
            ("ci_webhook", "the watchdog sweep acts on finished CI", ""),
            ("comment_webhook", "the watchdog sweep acts on a maintainer's issue reply", ""),
            ("protection_webhook", "`doctor` checks the base's protection", ""),
            ("fixer_scope_lock", "a fix round may change any file", pushes),
            ("bounce_before_review", "every fixer head is reviewed as it comes", pushes),
            ("adjudicator_approves", "an ACCEPT ruling is left to you", login),
            ("adjudicator_file_issues", "a ruling's follow-ups stay in its comment", ""),
            ("adjudicator_ruled_round", "an unfinished-work REJECT waits for you", pushes),
            ("change_proof", "the reviewer proves the changed tests by hand", ""),
            ("main_flake_rerun", "every red main is a main_red notice", ""),
            ("pr_infra_rerun", "a PR job red before any test ran waits for you", ""),
            ("update_behind", "a behind loop PR waits for a person or the fixer", pushes),
            ("review_only_rerequest_grants", "only `review --another-round` lifts a review-only "
                                             "cap", asks),
            ("kind_labels", "a pull request has only the labels people give it", "")):
        schema(key, (key,), bool(loop[key]), on=bool(loop[key]), off=off)
        if loop[key] and needs:
            rows[-1].note = f"on, but inert: needs {needs}"


def _rows(loop: dict) -> list[_Row]:
    seats = loop.get("seats") or {}
    triage = loop.get("triage") or {}
    adj = loop.get("adjudicator") or {}
    obs = loop.get("observer") or {}
    S = settings_form.SETTINGS_SCHEMA
    rows: list[_Row] = []

    def schema(key, path, value, *, derived="", off="", on=None, note=""):
        rows.append(_Row(key, path, value, S[key]["description"], schema=True, derived=derived,
                         off=off, on=on, note=note))

    def plain(name, path, value, meaning, **kw):
        rows.append(_Row(name, path, value, meaning, **kw))

    _rows_seats(schema, seats, adj, loop)
    tokens = loop.get("tokens") or {}
    _rows_credentials(tokens, schema, loop)
    _rows_review_only(schema, triage, loop)
    enable = config.fixer_push_enable_command(loop)
    _rows_settings(schema, rows, enable, loop)

    _rows_identity(plain, tokens, enable, loop)
    _rows_seat_detail(plain, schema, seats, adj, loop)
    _rows_shadow_triage(plain, schema, triage, loop)
    _rows_observer(obs, schema, rows, loop)
    return rows


def _rows_seats(schema, seats, adj, loop) -> None:  # noqa: ANN001
    """``_rows``: seat capacity, the cap and clocks, and each role's profile and login."""
    cap_loop_c = loop.get("concurrency")
    for seat in config.loop_seats(loop):
        own = (seats.get(seat) or {}).get("concurrency") not in (None, "")
        schema(f"{seat}_concurrency", ("seats", seat, "concurrency"),
               config.seat_concurrency(loop, seat),
               derived="" if own else f"the loop's concurrency ({cap_loop_c})")
    schema("cap", ("cap",), loop["cap"])
    schema("clone", ("clone",), loop.get("clone") or _UNSET,
           note="" if loop.get("clone") else "needed above 1 run at once unless the runtime file exists")
    schema("base", ("base",), loop["base"])
    for key in ("grace_min", "ttl_min", "inflight_ttl_min", "turn_budget_s", "reply_settle_seconds"):
        schema(key, (key,), loop[key])
    schema("host", ("host",), loop.get("host") or _UNSET)
    for role in config.ROUTE_ROLES:
        profile_key = config.PROFILE_SETTINGS[role]
        if role == "adjudicator":
            schema(profile_key, ("adjudicator", "profile"),
                   config.seat_profile(loop, role) if adj.get("route") else _UNSET,
                   on=bool(adj.get("route")),
                   off="" if adj.get("route") else
                   "no adjudicator route: the review cap only writes a marker")
        else:
            schema(profile_key, ("seats", role, "profile"), config.seat_profile(loop, role))
    for role in config.loop_seats(loop):
        derived = ""
        if not _in_file({"seats": seats}, ("seats", role, "login")) and role == "reviewer":
            derived = "the first of reviewers"
        schema(f"{role}_login", ("seats", role, "login"), config.seat_login(loop, role) or _UNSET,
               derived=derived)
    schema("adjudicator_login", ("seats", "adjudicator", "login"),
           config.adjudicator_login(loop) or _UNSET)


def _rows_credentials(tokens, schema, loop) -> None:  # noqa: ANN001
    """``_rows``: each identity's credential, and the role-level settings."""
    for role, key in config.TOKEN_FILE_SETTINGS.items():
        login = config.seat_login(loop, role) if role != "adjudicator" \
            else config.adjudicator_login(loop)
        match = util.login_entry(tokens, login)
        app = util.login_entry(loop.get("apps"), login) if not match else None
        for field, app_field in (("app_id", "app_id"), ("app_key_file", "key_file")):
            schema(f"{role}_{field}", ("apps",),
                   (app.get(app_field) if isinstance(app, dict) else None) or _UNSET,
                   note="a path, never the key" if field == "app_key_file" and app else "")
        if isinstance(app, dict):
            # A GitHub App identity (#1163) has no token file: say what it has instead.
            schema(key, ("apps",), _UNSET,
                   note=f"a GitHub App identity: App {app.get('app_id')}, key "
                        f"{app.get('key_file')} (a path, never the key)")
            continue
        schema(key, ("tokens",), match or _UNSET,
               note="a path, never the token" if match else "")
    for role in config.loop_seats(loop):
        schema(f"{role}_max_steps", ("seats", role, "max_steps"), config.max_steps(loop, role))
    for role in config.loop_seats(loop):
        schema(f"{role}_daily_tokens", ("seats", role, "daily_tokens"),
               config.seat_daily_tokens(loop, role) or "no budget")


def _rows_review_only(schema, triage, loop) -> None:  # noqa: ANN001
    """``_rows``: issue fixes, review-only authors and their limits, and operator agents."""
    schema("auto_fix_labels", ("triage", "auto_fix_labels"),
           sorted(config.auto_fix_labels(loop) or [str(x) for x in triage.get("auto_fix_labels") or []]),
           off="no auto-offer: issues reach the fixer only when a maintainer applies the fix label",
           on=bool(triage.get("auto_fix_labels")) and config.issue_fixes_enabled(loop),
           note=("set but inert: needs triage.fix_label and unattended fixer pushes"
                 if triage.get("auto_fix_labels") and not config.issue_fixes_enabled(loop) else ""))
    schema("auto_fix_daily", ("triage", "auto_fix_daily"), config.auto_fix_daily(loop))
    schema("fix_daily_turns", ("triage", "fix_daily_turns"),
           config.seat_daily_turns(loop, "issue_fixer"))
    schema("review_only", ("review_only",), list(loop.get("review_only") or []),
           on=bool(loop.get("review_only")),
           off="every author's PR may be fixed by the fixer")
    schema("maintainers", ("maintainers",), config.listed_maintainers(loop),    # #1222
           on=bool(config.listed_maintainers(loop)),
           off="only the operator (the reader's login) and operator agents direct the loop",
           note="trusted to direct the loop whether triage is on or off")
    schema("operator_agents", ("operator_agents",), list(loop.get("operator_agents") or []),
           on=bool(loop.get("operator_agents")),
           off="no agent is named as posting from the operator's account",
           note="their comments reach the seats as maintainer data, labelled operator agent")
    schema("review_only_cap", ("review_only_cap",), config.review_only_cap(loop),
           derived=f"cap ({loop['cap']})")
    schema("ci_fix_cap", ("ci_fix_cap",), config.ci_fix_cap(loop))
    schema("change_proof_max", ("change_proof_max",), config.change_proof_max(loop))
    schema("provider_breaker_failures", ("provider_breaker_failures",),
           config.provider_breaker_failures(loop) or "off")
    schema("finding_fix_cap", ("finding_fix_cap",), lists.finding_fix_cap(loop) or "off")
    schema("review_only_daily", ("review_only_daily",), loop.get("review_only_daily") or "no cap",
           note=(f"separate pool: review-only turns count here, not against seats.reviewer."
                 f"daily_turns ({config.seat_daily_turns(loop, 'reviewer') or 'no cap'}), "
                 f"which now covers other PRs only"
                 if config.review_only_daily(loop) else
                 "unset: review-only turns count against seats.reviewer.daily_turns"))


def _rows_settings(schema, rows, enable, loop) -> None:  # noqa: ANN001
    """``_rows``: the switches, event ingress, the merge check, and the review's checks and paths."""
    _switches(loop, schema, rows, enable)
    app_in = config.app_ingress(loop)
    schema("ingress", ("ingress",), loop.get("ingress") or "repo-hooks",
           note=(f"events arrive through {loop.get('ingress_app')}'s webhook (route "
                 f"{config.app_route(loop)}); no repo hooks" if app_in else
                 "the watchdog's sweep delivers pull requests; no repo hooks, no public address"
                 if config.sweep_ingress(loop) else ""))
    schema("ingress_app", ("ingress_app",), loop.get("ingress_app") or _UNSET)
    posting = config.merge_check_on(loop)
    schema("merge_check", ("merge_check",), loop.get("merge_check") or "auto", on=posting,
           off=("nothing is posted" if loop.get("merge_check") == "off" else
                "the reviewer uses a PAT: `on` posts a commit status"),
           note=("" if not posting else "a check run from the reviewer App"
                 if config.reviewer_is_app(loop) else "a commit status from the reviewer's PAT"))
    schema("attribution", ("attribution",), bool(loop["attribution"]), on=bool(loop["attribution"]),
           off="nothing the loop posts is signed")
    schema("required_checks", ("required_checks",), list(loop.get("required_checks") or []),
           on=bool(loop.get("required_checks")), off="every check gates an approval")
    schema("ci_setup_steps", ("ci_setup_steps",), list(loop.get("ci_setup_steps") or []),
           on=bool(loop.get("ci_setup_steps")),
           off="only GitHub's own steps and the checkout, setup-* and cache actions are setup")
    schema("human_paths", ("human_paths",), list(loop.get("human_paths") or []),
           on=bool(loop.get("human_paths")), off="no path is reserved for a person")
    schema("generated", ("generated",), lists.generated_text(loop.get("generated")) or _UNSET,
           on=bool(loop.get("generated")), off="a conflict in a generated file gets a fixer turn")
    schema("ci_coverage", ("ci_coverage",), lists.ci_coverage_text(loop.get("ci_coverage")) or _UNSET,
           on=bool(loop.get("ci_coverage")), off="the reviewer is not told what a green check covers")
    subscribed = prices.subscriptions(loop.get("prices"))
    schema("prices", ("prices",), prices.prices_text(loop.get("prices")) or _UNSET,
           on=bool(loop.get("prices")), off="every model is unpriced in stats",
           note=("on a subscription, no per-token bill: " + ", ".join(subscribed)
                 if subscribed else ""))
    schema("fixer_check", ("fixer_check",), loop.get("fixer_check") or _UNSET,
           on=bool(loop.get("fixer_check")), off="the fixer runs no always-run check")


def _rows_identity(plain, tokens, enable, loop) -> None:  # noqa: ANN001
    """``_rows``: the loop's identity, logins, credentials map and its push switch."""
    # Loop-file-only keys (DEFAULTS and identity), then nested blocks.
    plain("id", ("id",), loop["id"], "the loop's id (its file name)")
    plain("repo", ("repo",), loop["repo"], "the repository the loop watches")
    plain("state_dir", ("state_dir",), loop.get("state_dir"), "where the loop keeps its state",
          derived="the default state directory for the id")
    plain("fixers", ("fixers",), list(loop["fixers"]), "logins allowed to author fixer pushes")
    plain("reviewers", ("reviewers",), list(loop["reviewers"]), "logins allowed to review")
    plain("reviewer_seat", ("reviewer_seat",), loop.get("reviewer_seat"),
          "the login the reviewer seat acts as", derived="seats.reviewer.login")
    plain("read_token", ("read_token",), loop.get("read_token"),
          "login the gates read GitHub as (the reader; never a seat)")
    plain("toolchains_waived", ("toolchains_waived",), list(loop.get("toolchains_waived") or []),
          "runtimes the repository needs that seats review by reading (set --waive-toolchain)",
          on=bool(loop.get("toolchains_waived")),
          off="every runtime the repository needs must be recorded on this host")
    plain("tokens", ("tokens",), {k: str(v) for k, v in tokens.items()},
          "login -> token file path (paths only; token values are never read)")
    plain("apps", ("apps",),
          {k: {"app_id": v.get("app_id"), "key_file": str(v.get("key_file"))}
           for k, v in (loop.get("apps") or {}).items() if isinstance(v, dict)},
          "GitHub App identities: bot login -> App id and private-key path (the key is never "
          "read here)")
    plain("skill", ("skill",), loop.get("skill") or _UNSET, "plugin skill the seats load")
    plain("roots", ("roots",), list(loop.get("roots") or []),
          "directories cleanup prunes PR-named children of")
    plain("concurrency", ("concurrency",), loop["concurrency"],
          "runs at once per working seat (a seat's own value wins)")
    plain("marker_grace_min", ("marker_grace_min",), loop["marker_grace_min"],
          "minutes a marker may sit before the watchdog speaks")
    plain("cooldown_h", ("cooldown_h",), loop["cooldown_h"], "hours between repeated notices")
    plain("unattended_fixer_push", ("unattended_fixer_push",),
          bool(loop["unattended_fixer_push"]),
          "per-repository consent to unattended fixer pushes; never inherited from the form",
          on=bool(loop["unattended_fixer_push"]),
          off=f"a changes-requested verdict waits for you ({enable})")


def _rows_seat_detail(plain, schema, seats, adj, loop) -> None:  # noqa: ANN001
    """``_rows``: each seat's own route, budget and limits, and the adjudicator route."""
    for seat in (*config.loop_seats(loop), "adjudicator", "triage", "shadow"):
        for key in SEAT_FILE_KEYS:
            if seat == "shadow" and key in ("route", "profile", "login", "agent"):
                continue                       # the shadow block's rows cover these (#218)
            if seat == "adjudicator" and key not in ("login", "concurrency", "turn_budget_s",
                                                     "daily_turns", "daily_tokens", "max_steps"):
                continue
            if key == "daily_tokens" and seat in ("reviewer", "fixer"):
                continue                       # their form rows cover these
            if key == "daily_tokens" and seat == "shadow":
                schema("shadow_daily_tokens", ("seats", "shadow", "daily_tokens"),
                       config.seat_daily_tokens(loop, "shadow") or "no budget")
                continue                       # a form field keeps the form's name (#875)
            if seat == "triage" and key in ("route", "profile", "login", "agent"):
                continue
            if key in ("login", "profile") and seat != "triage":
                continue                       # schema rows above cover these
            if key == "max_steps" and seat in ("reviewer", "fixer"):
                continue
            if key == "concurrency" and seat in ("reviewer", "fixer"):
                continue
            if key == "concurrency" and seat in ("shadow", "triage"):
                # Also a settings-form field (#1007): one row, under the form's name. No loop
                # default reaches these seats, so the value is the seat's own or 1.
                own = (seats.get(seat) or {}).get("concurrency") not in (None, "")
                schema(f"{seat}_concurrency", ("seats", seat, "concurrency"),
                       config.seat_concurrency(loop, seat),
                       derived="" if own else "the default, 1 (serialized)")
                continue
            value = (seats.get(seat) or {}).get(key)
            if key == "turn_budget_s" and seat in ("reviewer", "fixer"):
                plain(f"seats.{seat}.turn_budget_s", ("seats", seat, key), config.turn_budget(loop, seat),
                      "wall-clock seconds one turn may run" + ("; an issue fix's too" if seat == "fixer" else ""),
                      derived="the loop's turn_budget_s")
                continue
            if key == "daily_turns":
                value = config.seat_daily_turns(loop, seat) or "no cap"
            if key == "daily_tokens":
                value = config.seat_daily_tokens(loop, seat) or "no budget"
            plain(f"seats.{seat}.{key}", ("seats", seat, key),
                  value if value not in (None, "") else _UNSET, f"seat {seat}: {key}")
    plain("adjudicator.route", ("adjudicator", "route"), adj.get("route") or _UNSET,
          "route that wakes the adjudicator when the verdict budget is spent",
          on=bool(adj.get("route")), off="the review cap only writes a marker")


def _rows_shadow_triage(plain, schema, triage, loop) -> None:  # noqa: ANN001
    """``_rows``: the shadow review and issue triage."""
    shadow = loop.get("shadow") or {}
    plain("shadow.enabled", ("shadow", "profile"), bool(shadow.get("profile")),
          "shadow reviews (#218): a second reviewer model, recorded and never posted",
          on=bool(shadow.get("profile")), off="no shadow reviews")
    schema("shadow_profile", ("shadow", "profile"), shadow.get("profile") or _UNSET,
           on=bool(shadow.get("profile")), off="no shadow reviews")
    schema("shadow_every", ("shadow", "every"), config.shadow_every(loop),
           derived="" if "every" in shadow else f"the default, {config.DEFAULT_SHADOW_EVERY}")
    schema("shadow_escalate", ("shadow", "escalate"), config.shadow_escalate(loop),
           derived="" if "escalate" in shadow else "the default, off")
    schema("shadow_file_issues", ("shadow", "file_issues"), config.shadow_file_issues(loop),
           derived="" if "file_issues" in shadow else "the default, off")
    schema("shadow_issues_daily", ("shadow", "issues_daily"), config.shadow_issues_daily(loop) or "no cap",
           derived="" if "issues_daily" in shadow else f"the default, {config.SHADOW_ISSUES_DAILY}")
    for key in ("always_paths", "never_paths"):                                     # #1788
        schema(f"shadow_{key}", ("shadow", key), list(shadow.get(key) or []),
               on=bool(shadow.get(key)), off="none: sampling alone decides")
    plain("triage.enabled", ("triage", "route"), config.triage_enabled(loop),
          "issue triage (hermes dk triage)", on=config.triage_enabled(loop),
          off="new issues are not labelled")
    for key in sorted(config.TRIAGE_KEYS - {"auto_fix_labels", "auto_fix_daily", "fix_daily_turns"}):
        value = triage.get(key)
        plain(f"triage.{key}", ("triage", key), value if value not in (None, "", []) else _UNSET,
              f"triage: {key}")


def _rows_observer(obs, schema, rows, loop) -> None:  # noqa: ANN001
    """``_rows``: the observer feed."""
    events = obs.get("events")
    hidden = sorted(set(observer.EVENTS) - set(events)) if events else []
    # The weekly report is also a settings-form field (#658): one row, under the form's name.
    schema("observer_weekly_report", ("observer", "weekly_report"),
           f"{obs['weekly_report']} UTC" if obs.get("weekly_report") else _UNSET,
           on=bool(obs.get("weekly_report")) and not observer.configured(loop),
           off="no weekly report" if not obs.get("weekly_report") else "",
           note=("set but inert: the observer feed is off or muted"
                 if obs.get("weekly_report") and observer.configured(loop) else ""))
    # So is the event list (#1424, #2773 review 2): one row, under the form's name.
    schema("observer_events", ("observer", "events"), list(events) if events else "all events",
           note=("hides: " + ", ".join(hidden)) if hidden else "")
    # The host notice destination (#3132): host-wide, the same in every loop's listing.
    host = (host_notice.read() or {}).get("observer") or {}
    schema("host_notice_route", ("host", "notice", "route"), host.get("route") or _UNSET,
           note="" if host else host_notice.describe())
    schema("host_notice_deliver", ("host", "notice", "deliver"), host.get("deliver") or _UNSET)
    for key in OBSERVER_KEYS:
        if key in ("weekly_report", "events"):
            continue
        value = obs.get(key)
        row = _Row(f"observer.{key}", ("observer", key),
                   value if value not in (None, "") else _UNSET, f"observer feed: {key}")
        if key == "route":
            row.on, row.off = bool(obs.get("route")), "no observer feed: transitions are silent"
        rows.append(row)


def _key_spelling(value: str) -> str:
    """``value`` as ``config.expand_path`` spells it, whitespace kept (a trailing space names another file),
    then resolved by ``os.path.realpath`` (#1695), on both sides: a hand-written ``/k/x/../a.pem`` is
    compared as ``/k/a.pem`` when ``x`` is a plain directory, but a symlinked ``x`` is followed first
    (``/k/x/..`` is then the link target's parent, another file), as opening the path would. A path
    that does not exist (yet) is not refused: its missing part is folded lexically.

    An unresolvable ``~user`` makes ``Path.expanduser`` raise; ``show`` must still report, so that
    value stays as written (``os.path.expanduser`` left it alone too).
    """
    try:
        return os.path.realpath(config.expand_path(value))
    except RuntimeError:
        return value


def _seat_form_keys() -> frozenset:
    """The settings-form keys apply reads through ``config.seat_mapping``, which strips them (#1695):
    each seat's profile, login, token file, App id and App key file."""
    keys = {*config.PROFILE_SETTINGS.values(), *config.LOGIN_SETTINGS.values(),
            *config.TOKEN_FILE_SETTINGS.values(), "adjudicator_login"}
    for seat in config.TOKEN_FILE_SETTINGS:
        keys |= {f"{seat}_app_id", f"{seat}_app_key_file"}
    return frozenset(keys)


def collect(loop: dict, raw: dict, form: dict | None = None) -> list[dict]:
    """Every row as a JSON-safe dict: name, value, source, meaning, state, note."""
    out = []
    for row in _rows(loop):
        source = ("loop file" if _in_file(raw, row.path)
                  else "derived" if row.derived else "default")
        if row.on is None:
            on = row.value is True
        else:
            on = row.on
        state = "on" if on else ("off" if row.off else "")
        note = row.note
        if source == "derived":
            note = "; ".join(x for x in (f"from {row.derived}", note) if x)
        if row.schema and form and settings_form._form_value(form, row.name) is not None:
            held = settings_form.settings_defaults(form)[row.name]
            shown = row.value
            if row.name in _seat_form_keys() and isinstance(held, str):
                held = held.strip()          # apply reads these through seat_mapping, stripped (#1695)
            if row.name.endswith("_app_key_file") and isinstance(held, str) and held.strip():
                # apply stores the key path as ``config.expand_path`` spells it (#1212, #1279): expanded
                # and normalized, so `~/keys/x.pem/` is the same file. A loop file written by hand
                # with a raw `~` is the same file too (``github_app.key_path`` expands at use).
                # The form value is read the way apply reads it (``seat_mapping`` strips it); the
                # stored path keeps its whitespace, as ``github_app.key_path`` does at use.
                held = _key_spelling(held.strip())
                if isinstance(shown, str) and shown.strip() and shown != _UNSET:
                    shown = _key_spelling(shown)
            if row.name not in config.TOKEN_FILE_SETTINGS.values() and held != shown \
                    and str(held) != str(shown):
                note = "; ".join(x for x in (
                    note, f"settings form holds {held!r}, not applied (hermes dk apply --loop "
                          f"{loop['id']})") if x)
        if state == "off":
            note = "; ".join(x for x in (f"off — {row.off}", note) if x)
        out.append({"name": row.name, "value": _plain(row.value), "source": source,
                    "meaning": row.meaning, "state": state, "note": note})
    return out


def render(loop_id: str, rows: list[dict]) -> str:
    """The text `show` prints: on first, then off-but-matters, then everything else."""
    groups = (("on", [r for r in rows if r["state"] == "on"]),
              ("off — would matter", [r for r in rows if r["state"] == "off"]),
              ("other settings", [r for r in rows if r["state"] == ""]))
    width = max(len(r["name"]) for r in rows)
    lines = [f"[{loop_id}] every setting, its effective value and where it came from"]
    for title, items in groups:
        if not items:
            continue
        lines.append(f"\n{title}")
        for r in items:
            value = json.dumps(r["value"]) if not isinstance(r["value"], str) else r["value"]
            lines.append(f"  {r['name']:<{width}}  {value}  [{r['source']}]  {r['meaning']}")
            if r["note"]:
                lines.append(f"  {'':<{width}}  -> {r['note']}")
    return "\n".join(lines)
