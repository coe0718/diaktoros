"""``setup`` (#215): a first install in one command, split from ``cli/install.py`` (#1349).

It walks a new loop through the runtime file, ``init``, the shared watchdog job, ``doctor`` and
``selftest`` and the merge check, then ``arm`` when asked, running each step's own verb. The
schedule step is ``cli_install._install_schedule``, the same code as ``init --schedule``.
``cli`` re-exports ``cmd_setup``; patch this module's helpers here, where its callers read them.
Its argument parser is ``setup_parser``.
"""
from __future__ import annotations

import contextlib
import pathlib
import shlex
import sys

from .. import config, onboarding, toolchains, util
from ..doctor import sweep_wait
from . import checks as cli_checks
from . import common as cli_common, setup_steps
from . import install as cli_install
from . import seat_flags
from . import setup_add_fixer
from . import setup_fixer
from . import setup_sweep
from .prompts import HALF_INSTALLED, STOPPED, _agree, _ask
from ..config import install_marker
from ..config import lists
from ..config import prices
from ..config import settings_form


def _verb(*argv: str) -> int:
    """Run another ``hermes dk`` verb in-process; argparse refusing it is exit 2."""
    try:
        parsed = cli_common._PARSER.parse_args(list(argv))
    except SystemExit:
        return 2
    return parsed.func(parsed)


def _chosen_node(args, current: dict | None, detected: dict) -> tuple[str | None, str]:
    """The runtime file's optional ``node`` (#1149) and where it came from. A re-run refreshes it:
    ``--node`` (``""`` is none), else the Node detected now, else the current file's while it
    still works (one detection can't find), else ``(None, "")``. A ``/usr`` install the sandbox
    already sees is detected and recorded too, though nothing is mounted for it: it is the Node
    seats get, so it replaces an older one (#2478 review 6, F11). A given path is recorded as its
    real directory."""
    from .. import runtime_detect
    given = getattr(args, "node", None)
    if given is not None:
        if not given:
            return "", "given"
        real = runtime_detect.node_canonical(given)
        return str(real or pathlib.Path(given).expanduser()), "given"
    found = detected.get(runtime_detect.NODE_KEY)
    if found:
        return found, "detected"
    kept = (current or {}).get(runtime_detect.NODE_KEY)
    if isinstance(kept, str) and kept and not runtime_detect.node_problem(kept):
        return kept, "kept"
    return None, ""


# The optional runtimes setup chooses the same way (``toolchains.REGISTRY``; ``node`` has its own
# rules, ``_chosen_node``): what recording none means for a seat, said on the "none" line. The
# wording is ``toolchains.WITHOUT``, which ``try`` and the wizard print too (#2964).
_OPTIONAL = {key: toolchains.WITHOUT[key] for key in ("rust", "go")}


def _chosen_optional(args, key: str, have: dict, broken: dict,
                     detected: dict) -> tuple[str | None, str]:
    """The runtime file's optional ``key`` and where it came from: ``--<key>`` (``""`` is none),
    else the current file's while it still works, else the install detected now, else
    ``(None, "")``. Unlike the required paths, finding none is not a failure on Linux.

    A recorded install that no longer works and has no detected replacement is kept, broken, so
    ``problems`` names it and nothing is written: only ``--<key> ""`` turns a host that had the
    runtime into one without (#2836 review, F1)."""
    given = getattr(args, key, None)
    if given is not None:
        return (str(pathlib.Path(given).expanduser()) if given else ""), "given"
    if have.get(key) and key not in broken:
        return have[key], "kept"
    if detected.get(key):
        return detected[key], "detected"
    if have.get(key):
        return have[key], "kept"
    return None, ""


def _setup_runtime(args, interactive: bool) -> bool:
    """Step 1: keep the runtime file's working paths, detect the rest, write it 0600."""
    from .. import runtime_detect, seat_model
    if sys.platform == "darwin" and (why := runtime_detect.native_unavailable()):
        print(f"   ❌ native prerequisites: {why}")
        return False
    file = runtime_detect.path()
    print(f"\n1. Runtime paths — {file}")
    current, why = runtime_detect.read()
    if why and why != "absent":
        print(f"   the current file cannot be used ({why}); it will be replaced")
    have = {key: current[key] for key in (*runtime_detect.HOST_KEYS, *_OPTIONAL)
            if current and isinstance(current.get(key), str) and current[key]}
    broken = runtime_detect.problems(have) if have else {}
    detected = runtime_detect.detect()
    chosen, origin = {}, {}
    # The runtime is derived from the venv actually chosen, so it is resolved last — explicitly,
    # not by trusting HOST_KEYS to list "venv" before "runtime" (#242).
    order = [key for key in runtime_detect.HOST_KEYS if key != "runtime"] + ["runtime"]
    for key in order:
        if key == "runtime" and "venv" in chosen:
            # The runtime belongs to the venv actually chosen (given, kept or detected), never to
            # one detection found elsewhere.
            derived = runtime_detect.runtime_for(pathlib.Path(chosen["venv"]))
            detected = {**detected, "runtime": str(derived)} if derived else detected
        given = getattr(args, key, None)
        for source, value in (("given", given), ("kept", None if key in broken else have.get(key)),
                              ("detected", detected.get(key)), ("kept", have.get(key))):
            if value:
                chosen[key], origin[key] = str(pathlib.Path(value).expanduser()), source
                break
    for key in _OPTIONAL:
        value, origin[key] = _chosen_optional(args, key, have, broken, detected)
        if value is not None:
            chosen[key] = value
    node, origin["node"] = _chosen_node(args, current, detected)
    if node is not None:
        chosen[runtime_detect.NODE_KEY] = node
    left = runtime_detect.problems(chosen)
    if runtime_detect.node_problem(node):
        left["node"] = runtime_detect.node_problem(node)
    for key in runtime_detect.HOST_KEYS:
        if key in left:
            print(f"   ❌ {key:<8} {left[key]} — pass --{key} PATH")
        else:
            print(f"   ✅ {key:<8} {chosen[key]} ({origin[key]})")
    for key, without in _OPTIONAL.items():
        required = key == "rust" and runtime_detect.rust_required()
        if key in left:
            print(f"   ❌ {key:<8} {left[key]} — pass --{key} PATH"
                  + ("" if required else f", or --{key} \"\" for none"))
        elif chosen.get(key):
            print(f"   ✅ {key:<8} {chosen[key]} ({origin[key]})")
        else:
            how = f" ({origin[key]})" if origin[key] else ""
            print(f"   ➖ {key:<8} none{how}: {without}")
    if "node" in left:
        print(f"   ❌ node     {left['node']} — pass --node PATH, or --node \"\" for none")
    elif node:
        print(f"   ✅ node     {node} ({origin['node']})")
    else:
        how = f" ({origin['node']})" if origin["node"] else ""
        print(f"   ➖ node     none{how}: {toolchains.WITHOUT['node']}")
    if left:
        print("   not written: every path must check out first (the file is all or nothing)")
        return False
    settings = runtime_detect.merged(current, chosen)
    try:
        seat_model.parse_runtime(settings)
    except ValueError as exc:
        print(f"   ❌ the model overrides kept from the current file do not parse ({exc}); "
              f"fix {file} by hand")
        return False
    private = (current is not None and not file.is_symlink()
               and not file.stat().st_mode & 0o077)
    if current == settings and private:
        print("   in place — nothing to change")
        return True
    if args.dry_run:
        print(f"   would write {file} (0600)")
        return True
    if not _agree(f"Write {file.name}?", True, interactive, True):
        print("   not written")
        return False
    print(f"   written: {runtime_detect.write(settings)} (0600)")
    return True


def _given(args, flags: tuple) -> list[str]:
    """``--flag=value`` for each of ``flags`` the command line set, passed on to ``init`` as
    given; one left unset (None) is not passed, so ``init`` applies its own default."""
    return [f"--{flag.replace('_', '-')}={getattr(args, flag)}" for flag in flags
            if getattr(args, flag, None) is not None]


def _switch(flag, question: str, default: bool, interactive: bool) -> str:
    """An on/off answer for ``init``: the flag when given, else asked (the form's ``default`` when
    there is no one to ask)."""
    return flag or ("on" if _agree(question, default, interactive, default) else "off")


def _app_logins_test(args):
    """A predicate: whether a login was given a GitHub App identity with ``--app`` (#1163).

    Such a login has a key, not a PAT, so no token file is asked for it. Logins compare by
    ``util.login_key``, the rule the credential maps use (#1210)."""
    app_logins = {util.login_key(str(pair).split("=", 1)[0].strip())
                  for pair in (getattr(args, "app", None) or [])}
    return lambda login: bool(login) and util.login_key(login) in app_logins


def _setup_init_argv(args, repo: str, loop_id: str, interactive: bool) -> tuple[list[str], str]:
    """Step 2's answers as the ``init`` command line, and the hook admin login ("" for none)."""
    d = settings_form.settings_defaults(cli_common._SETTINGS)
    ask = lambda flag, question, default="": flag or _ask(question, default, interactive)  # noqa: E731
    reviewer = ask(args.reviewer, "reviewer GitHub login (the account that reviews)",
                   d["reviewer_login"])
    reviewer_profile = ask(args.reviewer_profile, "reviewer's Hermes profile", d["reviewer_profile"])
    # A login given a GitHub App identity (--app, #1163) has a key, not a PAT: no file is asked.
    has_app = _app_logins_test(args)
    reviewer_file = "" if has_app(reviewer) else ask(
        args.reviewer_token, f"token file for {reviewer or 'the reviewer'}", d["reviewer_token_file"])
    fixer, fixer_file, fixer_argv = setup_fixer.answers(args, d, ask, has_app, interactive)
    reader = ask(args.read_token, "reader login (its own account; the gates read GitHub as it)")
    reader_file = "" if has_app(reader) else ask(
        args.read_token_file, f"token file for {reader or 'the reader'}")
    host = ask(args.host, "your gateway's webhook origin (https://…)", d["host"])
    observer = (args.observer_profile if args.observer_profile is not None else
                _ask("Hermes profile whose chat gets the loop's notices (blank: none)", "",
                     interactive))
    after_ci = _switch(args.review_after_ci, "Start each review after the head's CI finishes "
                       "(up to an hour)?", d["review_after_ci"], interactive)
    attribution = _switch(args.attribution, "Sign what the loop posts ('Automated by Diaktoros')?",
                          d["attribution"], interactive)
    adjudicator = (args.adjudicator_profile if args.adjudicator_profile is not None else
                   _ask("Adjudicate a PR whose rounds are spent? Profile [blank = no]",
                        d["adjudicator_profile"], interactive)).strip()
    admin = (args.admin_token if args.admin_token is not None else
             _ask("hook admin login, to create the repo hooks (blank: add them yourself)", "",
                  interactive))
    admin_file = ""
    if (admin and not has_app(admin)
            and util.login_key(admin) not in {util.login_key(x) for x in (reviewer, fixer, reader) if x}):
        admin_file = ask(args.admin_token_file, f"token file for {admin}")
    # --held: a loop on the sweep is not live until this setup's arm step says so (#3017).
    under = getattr(args, "held_as", "") or ""
    argv = ["init", f"--held-as={under}" if under else "--held", f"--repo={repo}", f"--id={loop_id}", f"--reviewer={reviewer}",
            f"--reviewer-profile={reviewer_profile}", f"--read-token={reader}", f"--host={host}",
            f"--attribution={attribution}", f"--review-after-ci={after_ci}", *fixer_argv]
    for login, file in ((reviewer, reviewer_file), (fixer, fixer_file), (reader, reader_file),
                        (admin, admin_file)):
        if login and file:
            argv.append(f"--token={login}={pathlib.Path(file).expanduser()}")
    argv += [f"--app={pair}" for pair in (getattr(args, "app", None) or [])]
    if observer:
        argv.append(f"--observer-profile={observer}")
    argv += _host_notice_argv(args, d, interactive)
    if adjudicator:
        argv += [f"--adjudicator-route={loop_id}-breach", f"--adjudicator-profile={adjudicator}"]
    argv += _setup_setting_argv(args, d, interactive)
    if admin:
        argv += ["--hooks", f"--admin-token={admin}"]   # created paused; step 5 arms them
    return argv, admin


def _host_notice_argv(args, d: dict, interactive: bool) -> list[str]:
    """The host notice destination (#3132) as ``init`` flags: from its flag, else asked (the
    form's value as the default); none when blank, which leaves the host's own as it is."""
    flag = getattr(args, "host_notice_route", None)   # an older caller's namespace has none
    route = (flag if flag is not None else
             _ask("host-wide route for notices about a refused loop config (blank: none)",
                  d.get("host_notice_route", ""), interactive)).strip()
    if not route:
        return []
    deliver = (getattr(args, "host_notice_deliver", None) or d.get("host_notice_deliver")
               or "telegram")
    return [f"--host-notice-route={route}", f"--host-notice-deliver={deliver}"]


def _setup_setting_argv(args, d: dict, interactive: bool) -> list[str]:
    """The settings part of step 2's ``init`` command line: each from its flag, else asked
    (or the form's value), in ``init``'s own flag spelling."""
    argv: list[str] = []
    if getattr(args, "merge_check", None):
        argv.append(f"--merge-check={args.merge_check}")
    if getattr(args, "ingress", None):
        argv.append(f"--ingress={args.ingress}")
    if getattr(args, "ingress_app", None):
        argv.append(f"--ingress-app={args.ingress_app}")
    argv += _setup_check_argv(args, d, interactive)
    shadow = (args.shadow_profile if getattr(args, "shadow_profile", None) is not None else
              _ask("a Hermes profile for shadow reviews: a second reviewer model whose verdicts "
                   "are recorded, never posted (blank: none)", d["shadow_profile"], interactive))
    if str(shadow or "").strip():
        argv.append(f"--shadow-profile={str(shadow).strip()}")
    argv += _given(args, ("shadow_every", "shadow_escalate", "shadow_file_issues",
                          "shadow_issues_daily"))
    for flag in ("shadow_always_path", "shadow_never_path"):     # #1788: else init's plugin setting
        argv += [f"--{flag.replace('_', '-')}={glob}" for glob in getattr(args, flag, None) or []]
    reviewed = (args.review_only if getattr(args, "review_only", None) is not None else
                [name for name in _ask(setup_fixer.review_only_question(args),
                                       d["review_only"], interactive).split(",") if name.strip()])
    argv += [f"--review-only={name.strip()}" for name in reviewed]
    # #1222: typed values (or the form's text) go to init exactly as typed, so init's own check
    # refuses a stray comma or a non-login, and an explicit value never falls back to the form
    # (#2941 review, F8).
    typed = getattr(args, "maintainer", None)
    form = str(d["maintainers"]).strip()
    argv += [f"--maintainer={name}" for name in (typed if typed is not None else
                                                 [form] if form else [])]
    agents = (args.operator_agent if getattr(args, "operator_agent", None) is not None else
              [name for name in str(d["operator_agents"]).split(",") if name.strip()])
    argv += [f"--operator-agent={name.strip()}" for name in agents]
    argv += _given(args, ("review_only_update", "ci_webhook", "comment_webhook", "protection_webhook",
                          "fixer_scope_lock", "bounce_before_review",
                          "adjudicator_approves",
                          "adjudicator_file_issues", "adjudicator_ruled_round", "change_proof",
                          "main_flake_rerun", "pr_infra_rerun",
                          "update_behind", "review_only_rerequest_grants", "kind_labels"))
    if getattr(args, "acknowledge_branch_push", False):
        argv.append("--acknowledge-branch-push")
    argv += _given(args, seat_flags.forwarded())
    argv += _given(args, ("fix_daily_turns", "review_only_cap", "review_only_daily", "ci_fix_cap",
                          "change_proof_max", "provider_breaker_failures", "finding_fix_cap",
                          "reply_settle_seconds"))
    return argv

def _maintainers_refused(args, loop_id: str) -> bool:
    """Whether a new loop's maintainers (typed, else the form's text) are refused, checked
    before setup writes anything, the runtime file included (#2941 review, F8): ``init``
    checks them again. An existing loop is kept as it is, so nothing is checked."""
    if (config.config_dir() / f"{loop_id}.json").exists():
        return False
    typed = getattr(args, "maintainer", None)
    form = str(settings_form.settings_defaults(cli_common._SETTINGS)["maintainers"]).strip()
    try:
        lists.check_maintainer_logins(typed if typed is not None else [form] if form else [],
                                      {}, "--maintainer" if typed is not None else "settings")
    except config.ConfigError as exc:
        print(f"setup refused: {exc}; nothing written")
        return True
    return False


def _setup_check_argv(args, d: dict, interactive: bool) -> list[str]:
    """Step 2's checks and paths for ``init``: required checks, reserved and generated paths,
    and what each check covers."""
    argv: list[str] = []
    required = (args.required_check if args.required_check is not None else
                lists.split_check_names(_ask(
                    "the CI checks that must pass before an approval, comma-separated, exactly as "
                    "GitHub names them (blank: every check)", d["required_checks"], interactive)))
    argv += [f"--required-check={name}" for name in required]
    argv += setup_steps.setup_argv(args, d)              # #670
    humans = (args.human_path if getattr(args, "human_path", None) is not None else
              lists.split_human_paths(_ask(
                  "glob patterns for paths only a human may approve, comma-separated "
                  "(blank: none)", d["human_paths"], interactive)))
    argv += [f"--human-path={name}" for name in humans]
    generated = (args.generated if getattr(args, "generated", None) is not None else
                 lists.split_generated(d["generated"]))
    argv += [f"--generated={entry}" for entry in generated]
    covers = (args.ci_covers if getattr(args, "ci_covers", None) is not None else
              lists.split_ci_coverage(d["ci_coverage"]))
    argv += [f"--ci-covers={entry}" for entry in covers]
    priced = (args.price if getattr(args, "price", None) is not None else
              prices.split_prices(d["prices"]))
    argv += [f"--price={entry}" for entry in priced]
    return argv


def cmd_setup(args) -> int:
    """``_setup``, ended in one line and exit status 130 when interrupted (Ctrl-C)."""
    try:
        return _setup(args)
    except KeyboardInterrupt:
        print(STOPPED)
        return 130


def _setup(args) -> int:
    """A first install in one command, safe to re-run (#215).

    1. the runtime file: working paths kept, the rest detected (``runtime_detect``), written 0600;
    2. the loop: ``init``'s answers asked (the settings form's values as defaults), its dry run
       shown and confirmed, then ``init`` itself — skipped when the loop already exists;
    3. the shared watchdog job (created only if missing);
    4. ``doctor`` and ``selftest --no-model``: any ❌ stops here, with its fix line above;
    5. the merge check: when the loop posts ``diaktoros/review``, an offer to require it on the
       base (``protect``); otherwise one line saying there is nothing to require;
    6. ``arm``, only on a clean pass and only when asked.

    Every step runs the same code as its own verb, so ``setup`` adds no second path to keep right.
    """
    interactive = not args.yes
    if interactive and not sys.stdin.isatty():
        print("setup asks questions; with no terminal, pass --yes to take the flags and the plugin "
              "settings as the answers")
        return 2
    repo = args.repo or _ask("GitHub repository (owner/name)", "", interactive)
    if not repo or repo.count("/") != 1 or repo.startswith("/") or repo.endswith("/"):
        print("setup needs the repository as owner/name (--repo)")
        return 2
    loop_id = args.id or repo.split("/")[-1]
    print(f"hermes dk setup — {repo} (loop {loop_id!r}). Safe to re-run: what is already "
          "in place is kept." + (" Dry run: nothing is written." if args.dry_run else ""))

    if _maintainers_refused(args, loop_id) or setup_fixer.refused(args):
        return 2
    if setup_add_fixer.wanted(args) or getattr(args, "if_config", ""):   # #2966: the fixer seat
        return setup_add_fixer.run(args, repo, loop_id, interactive)
    runtime_ok = _setup_runtime(args, interactive)
    if sys.platform == "darwin" and not runtime_ok:
        return 1

    rc, admin = _setup_loop(args, repo, loop_id, interactive)
    if rc is not None:
        return rc
    rc, scheduled = _setup_watchdog(args, loop_id, interactive)
    if rc is not None:
        return rc
    if (rc := _setup_checks(repo, loop_id, scheduled, runtime_ok)) is not None:
        return rc
    _setup_merge_check(args, config.load_id(loop_id), admin, interactive)
    return _setup_arm(args, loop_id, admin, interactive)


def _take_back(loop_id: str, repo: str, admin: str, interactive: bool,
               dry_run: bool) -> int | None:
    """A loop whose install did not finish (#2923): taken back when the operator agrees, so the
    install can run again. ``None`` then; else the exit code setup stops with. Never unattended:
    ``--yes`` answers the questions of an install, not whether to remove one. And never in a dry
    run, which asks nothing and removes nothing.

    The answer is to a question about one install. While it was on screen that install may
    have been taken back and another put in its place, so the removal happens with the install
    lock held and only if what is there is still what was asked about (``_asked_about``)."""
    asked = install_marker.seen(loop_id)
    try:
        running = install_marker.busy()
    except install_marker.Unusable as exc:
        print(f"   ❌ loop {loop_id!r} has not finished installing, and it cannot be taken back "
              f"yet: {exc}. Remove that, then run setup again")
        return 2
    if running:
        print(f"   ❌ loop {loop_id!r} has not finished installing, and an `init` or `uninstall` "
              "is running on this host right now. Wait for it, then run setup again")
        return 2
    flags = [f"--loop={loop_id}", *([f"--admin-token={admin}"] if admin else [])]
    print(f"   ⚠ loop {loop_id!r} was being installed and the install did not finish. It is not "
          "run, and keeping it would not finish it.")
    if dry_run:
        print(f"   would ask whether to take it back (`hermes dk uninstall {' '.join(flags)}`) "
              "and install it again; a dry run changes nothing")
        return 0
    if not _agree("Take it back and install it again?", True, interactive, False):
        print(f"\nsetup stopped: take it back with `hermes dk uninstall {' '.join(flags)}`, "
              "then run setup again")
        return 2
    try:
        with install_marker.held():
            if not _asked_about(loop_id, repo, asked):
                print(f"\nsetup stopped: loop {loop_id!r} is no longer the unfinished install "
                      "you were asked about (it was taken back or replaced meanwhile). Nothing "
                      "was removed. Run setup again")
                return 2
            removed = _verb("uninstall", *flags)
    except (install_marker.Busy, install_marker.Unusable) as exc:
        print(f"\nsetup stopped: nothing was removed — an `init` or `uninstall` is running on "
              f"this host, or its lock cannot be used ({exc}). Run setup again")
        return 2
    if removed != 0:
        print("\nsetup stopped: the unfinished install could not be taken back — see above")
        return 2
    return None


def _asked_about(loop_id: str, repo: str, asked: tuple | None) -> bool:
    """Whether ``loop_id`` is, now, the unfinished install of ``repo`` that ``asked`` describes.
    Called with the install lock held, so the answer stays true while the removal runs."""
    if asked is None or install_marker.seen(loop_id) != asked:
        return False
    try:
        with install_marker.listing():
            return config.load_id(loop_id)["repo"].lower() == repo.lower()
    except config.ConfigError:
        return False


def _setup_loop(args, repo: str, loop_id: str,
                interactive: bool) -> tuple[int | None, str]:
    """Step 2: the loop, kept when it exists, else ``init``'s answers, its dry run and ``init``.
    ``(rc, admin)``: rc is where setup stops (None: go on); admin, the hook admin login."""
    print("\n2. The loop")
    existing = (config.config_dir() / f"{loop_id}.json").exists()
    admin = args.admin_token or ""
    if existing and getattr(args, "new", False):
        # #3024 review F3: the caller acts on the loop this run makes, so one that is there
        # is not kept. One that appears after this look is refused by `init`, under its lock.
        print(f"   ❌ loop {loop_id!r} is already there, and --new installs one or stops. "
              f"Nothing was changed; see `hermes dk status --loop {loop_id}`")
        return 2, admin
    if existing:
        unfinished = bool(install_marker.state(loop_id))
        try:        # an unfinished one is read to see whose it is, as a listing reads it
            with install_marker.listing() if unfinished else contextlib.nullcontext():
                loop = config.load_id(loop_id)
        except config.ConfigError as exc:
            print(f"   ❌ loop {loop_id!r} exists but does not load: {exc}")
            return 2, admin
        if loop["repo"].lower() != repo.lower():
            print(f"   ❌ loop {loop_id!r} serves {loop['repo']}, not {repo} — pass --id to name "
                  "a new loop")
            return 2, admin
        if unfinished:               # after the two checks above: it is this repository's loop
            if (rc := _take_back(loop_id, repo, admin, interactive, args.dry_run)) is not None:
                return rc, admin
            existing = False
        else:
            print(f"   ✅ loop {loop_id!r} is configured — kept as it is (change it with `hermes "
                  f"dk set --loop {loop_id}`)")
    if not existing:
        argv, admin = _setup_init_argv(args, repo, loop_id, interactive)
        print("   init dry run:")
        if _verb(*argv, "--dry-run") != 0:
            print("\nsetup stopped: init refused the answers — fix what it names and re-run setup")
            return 2, admin
        if args.dry_run:
            print("\n3. would schedule the shared watchdog job (if missing)\n"
                  "4. would run doctor and selftest --no-model\n5. would offer to require the "
                  "diaktoros/review merge check, when the loop posts it\n6. would arm only when "
                  "asked")
            return 0, admin
        if not _agree("Install this loop?", True, interactive, True):
            print("setup stopped: nothing installed")
            return 1, admin
        try:
            installed = _verb(*argv)
        except KeyboardInterrupt:
            if install_marker.state(loop_id) != "unfinished":
                raise           # init took its writes back, or had finished: nothing half-made
            print(HALF_INSTALLED.format(loop=loop_id, admin=f" --admin-token {admin}" * bool(admin)))
            return 130, admin
        if installed == 2:
            print("\nsetup stopped: init failed — see above; re-running setup is safe")
            return 2, admin
    return None, admin


def _on_the_sweep(args, loop_id: str) -> bool:
    """Whether the loop this setup is for hears from the sweep: the loop as step 2 left it, which
    a rerun does not have to be told again (#3003); the flag where there is no loop yet (a dry
    run) or it cannot be read."""
    try:
        return config.sweep_ingress(config.load_id(loop_id))
    except Exception:
        return getattr(args, "ingress", None) == "sweep"


def _setup_watchdog(args, loop_id: str, interactive: bool) -> tuple[int | None, bool]:
    """Step 3: the shared watchdog job, created only if missing. ``(rc, scheduled)``: rc is
    where setup stops (None: go on)."""
    print("\n3. The watchdog")
    # A loop on the sweep waits for the job (#2991): it is offered the short interval.
    often = sweep_wait.EVERY if _on_the_sweep(args, loop_id) else "15m"
    schedule = args.schedule or _ask("how often the watchdog sweeps", often, interactive)
    deliver = args.watchdog_deliver or _ask("where its alerts go (local, telegram, …)", "local",
                                            interactive)
    if args.dry_run:
        print(f"   would schedule the shared watchdog job ({schedule}, deliver={deliver}) "
              "if it is missing")
        return 0, False
    lines, scheduled = cli_install._install_schedule(config.load_id(loop_id), schedule, deliver)
    for line in lines:
        print(f"   {'✅' if scheduled else '❌'} {line}")
    return None, scheduled


def _resume_rows(loop: dict) -> dict:
    """``onboarding.inspect``: every stage's status (``stale`` when its inputs changed) and why.
    No record, or one that cannot be read, resumes nothing: every stage reads
    ``not_attempted``, so every step runs."""
    try:
        return onboarding.inspect(loop)
    except Exception:          # noqa: BLE001 - an unreadable record only means: run the step
        return {}


def _status(rows: dict, stage: str) -> str:
    """``stage``'s status in ``rows``; ``passed`` only while its fingerprint still matches."""
    return (rows.get(stage) or {}).get("status", onboarding.NOT_ATTEMPTED)


# Step 4 is covered by the record when each of these stages holds one of these statuses
# (``stale`` is its own status, so a changed fingerprint never matches). ``selftest --no-model``
# records ``model`` as skipped, so skipped counts for it.
_CHECK_STAGES = {"identities": (onboarding.PASSED,), "loop": (onboarding.PASSED,),
                 "model": (onboarding.PASSED, onboarding.SKIPPED)}


def _first_uncovered(rows: dict) -> str:
    """The first of step 4's stages the record does not cover (not recorded, failed or stale),
    or ``""`` when it covers them all."""
    return next((stage for stage, ok in _CHECK_STAGES.items()
                 if _status(rows, stage) not in ok), "")


def _say_checks(rows: dict, first: str) -> None:
    """Say which of step 4's stages are skipped and why, or where it starts over and why."""
    if not first:
        print("   ⏭  skipped doctor and selftest --no-model: " + ", ".join(
            f"{stage} {_status(rows, stage)}" for stage in _CHECK_STAGES)
              + " in the onboarding record, and still current")
        return
    reason = (rows.get(first) or {}).get("reason")
    print(f"   starting at the {first} stage ({_status(rows, first)}"
          + (f": {reason}" if reason else "") + ")")


def _toolchains_still_met(loop_id: str) -> int:
    """With a current onboarding record ``doctor`` is skipped, but what the repository needs is
    not a recorded fact: its base branch can gain a ``go.mod`` after the record was written, and
    the record predates this check on an upgraded install. So the live toolchain checks run
    anyway (#2837 review, F5). 1 when one is a mismatch, which stops setup before arming."""
    from ..doctor import MISMATCH, VERIFIED, SKIPPED, toolchain_checks
    failed = 0
    for check in toolchain_checks.check(config.load_id(loop_id)):
        if check.status in (VERIFIED, SKIPPED):
            continue
        bad = check.status == MISMATCH
        failed |= bad
        print(f"   {'❌' if bad else '⚠️'} {check.name} — {check.detail}")
        if check.fix:
            print(f"      fix: {check.fix}")
    if not failed:
        print("   the repository's runtimes were checked again (not part of the record)")
    return int(failed)


def _setup_checks(repo: str, loop_id: str, scheduled: bool,
                  runtime_ok: bool) -> int | None:
    """Step 4: ``doctor`` and ``selftest --no-model``, unless the onboarding record says they
    already passed and still hold (#1618); where setup stops on a ❌ (None: go on)."""
    print("\n4. Checks")
    rows = _resume_rows(config.load_id(loop_id))
    first = _first_uncovered(rows)
    if any(_status(rows, stage) != onboarding.NOT_ATTEMPTED for stage in onboarding.STAGES):
        _say_checks(rows, first)
    else:
        # ``inspect`` returns a row per stage even with no record, so ``rows`` alone never
        # tells a first install from a resume (#1712).
        print("   no onboarding record yet: running every check")
    doctor_rc = selftest_rc = 0
    if first:
        doctor_rc = _verb("doctor", f"--loop={loop_id}")
        selftest_rc = _verb("selftest", f"--loop={loop_id}", "--no-model")
    else:
        doctor_rc = _toolchains_still_met(loop_id)
    if doctor_rc or selftest_rc or not scheduled or not runtime_ok:
        print("\nsetup stopped before arming: fix each ❌ above (its fix line says how), then "
              f"re-run `hermes dk setup --repo {shlex.quote(repo)}` — it keeps what is done")
        _print_onboarding(loop_id)
        return 1
    return None


def _print_onboarding(loop_id: str) -> None:
    """The ``onboard`` summary, read-only, shared with ``cmd_onboard`` (``print_onboarding``).
    It never changes setup's result."""
    try:
        loop = config.load_id(loop_id)
        rows = onboarding.inspect(loop)
        print()
        cli_checks.print_onboarding(loop, rows)
    except Exception as exc:       # noqa: BLE001
        print(f"\n(onboarding summary unavailable: {type(exc).__name__}: {exc})")


def _setup_arm(args, loop_id: str, admin: str, interactive: bool) -> int:
    """Step 6: ``arm``, only when asked and not already recorded as armed and still current;
    then the ``onboard`` summary."""
    print("\n6. Arm")
    rc = _arm_step(args, loop_id, admin, interactive)
    _print_onboarding(loop_id)
    return rc


def _armed_current(rows: dict) -> bool:
    """Whether the record covers ``arm``: ``armed`` reads ``passed``, or it is stale only
    because ``live_turn`` (the stage before it) is stale while its own fingerprint, the hook
    state, still matches (#1713). A new PR head says nothing about the hooks; any other
    earlier stale stage, an invalidated entry or changed hooks still re-asks for arming."""
    row = rows.get("armed") or {}
    if _status(rows, "armed") == onboarding.PASSED or row.get("unverified"):
        return True                     # unverified: confirmed, the reader can't see it (#2124)
    return (_status(rows, "armed") == onboarding.STALE and row.get("cause") == "live_turn"
            and row.get("own") == onboarding.PASSED)


def _arm_step(args, loop_id: str, admin: str, interactive: bool) -> int:
    loop = config.load_id(loop_id)
    swept = setup_sweep.arm_step(args, loop, interactive, _verb)
    if swept is not None:                         # on the sweep: no hooks to arm (#3017)
        return swept
    rows = _resume_rows(loop)
    if _armed_current(rows):
        print("   ⏭  skipped arm: " + (rows["armed"]["reason"] if rows["armed"].get("unverified")
                                       else "armed in the onboarding record, and the hooks are "
                                            "still as recorded"))
        return 0
    if _status(rows, "armed") == onboarding.STALE:
        print(f"   starting at the armed stage (stale: {rows['armed']['reason']})")
    if not (args.arm or _agree("Arm the repo hooks now? The loop goes live.", False,
                               interactive, False)):
        print(f"   not armed. When ready: hermes dk arm --loop {loop_id}"
              + (f" --admin-token {admin}" if admin else ""))
        return 0
    if not admin:
        admin = _ask("hook admin login", "", interactive)
    rc = _verb("arm", f"--loop={loop_id}", *([f"--admin-token={admin}"] if admin else []))
    print("\nsetup complete: the loop is live" if rc == 0 else
          "\narm was not confirmed — see above; re-running setup is safe")
    return rc


def _setup_merge_check(args, loop: dict, admin: str, interactive: bool) -> None:
    """Step 5 (#1163 M2c): when the loop posts ``diaktoros/review`` and the base does not require
    it yet, offer the loop's own ruleset; a loop that does not post it gets one line saying so
    (#1240: the steps never skip a number). Never blocks setup: the check is still posted, and
    doctor keeps saying the base does not require it."""
    from .. import protection
    if not config.merge_check_on(loop):
        print("\n5. The merge check — not posted by this loop, nothing to require")
        return
    print("\n5. The merge check")
    found = protection.read(loop, admin or None)
    lid = loop["id"]
    command = f"hermes dk protect --loop {lid}" + (f" --admin-token {admin}" if admin else "")
    if found.known and found.required:
        print(f"   ✅ {loop['base']} already requires {protection.RULESET_NAME} (doctor above "
              "says whether it is pinned)")
        return
    if not (args.protect or _agree(
            f"Require {protection.RULESET_NAME} on {loop['base']}? No one, admins included, "
            "merges a PR until the loop's check is green.", False, interactive, False)):
        if found.unread:                    # #1952: an unread source may already require it
            print(f"   not known to be required: {loop['base']} "
                  f"{protection.unrequired(found, 'setup')}; the check is posted, but "
                  f"{protection.merge_button(found)}. When ready: {command}")
        else:
            print(f"   not required: the check is posted, but {protection.merge_button(found)}. "
                  f"When ready: {command}")
        return
    done, line = protection.require(loop, admin or None)
    print(f"   {'✅' if done else '❌'} {line}")
    if not done:
        print(f"   re-run it when the login has admin access: {command}")
    elif protection.reviewer_app_id(loop) and found.approvals:
        print(f"   ⚠️  {loop['base']} still requires {found.approvals} approving review(s); "
              "GitHub never counts the reviewer App's, so turn them off in repo settings → "
              "rules, or approve every PR yourself")
