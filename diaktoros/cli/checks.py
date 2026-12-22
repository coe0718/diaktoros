"""Checks and arming (#676): ``doctor``, ``selftest``, ``corpus``, and ``arm``, which switches a
loop's GitHub hooks on or off and then verifies what it changed.

``cli`` re-exports every command here. ``arm_action`` owns the hook write and read-back
operation shared by ``arm`` and Desktop; it reuses the existing CLI hook plumbing.
"""
from __future__ import annotations

import pathlib

from .. import (
    arm_action,
    config,
    doctor,
    onboarding,
    onboarding_record,
    route_intent,
)
from ..gate import shims as gate_shims
from ..config import marked_loops
from ..doctor import hook_checks


def cmd_doctor(args) -> int:
    """Read-only preflight: is this installation able to run the loop at all?

    Every check is in the ``doctor`` package — what each state means and, deliberately,
    everything this verb does *not* do (it writes nothing, and it never fires a route: a
    synthetic POST at a seat's route is a real agent run). This is the installation-level
    counterpart of the per-PR diagnosis in the watchdog, for the question `init` cannot answer
    about itself.
    """
    try:
        loops = marked_loops.loops_to_run(args.loop)
    except config.ConfigError as exc:
        print(f"cannot preflight loop: {hook_checks._safe_report_text(str(exc))}")
        return 2
    if not loops:
        print(f"no loops configured in {config.config_dir()} — run "
              "`hermes dk setup` to create one")
        return 0
    failed = 0
    for loop in loops:
        if getattr(args, "repair", False):
            # The one write doctor can make, and only when asked: put this loop's own routes back
            # from the plugin's intent record (same secret). Everything after it stays read-only.
            lines = route_intent.heal(loop) + gate_shims.heal(loop)
            print("\n".join(lines) if lines else
                  f"[{loop['id']}] repair: routes match the plugin's intent record — nothing restored")
        failed += doctor.report(loop, doctor.check_loop(loop, offline=args.offline),
                                strict=args.strict)
    return 1 if failed else 0


def cmd_selftest(args) -> int:
    """Verify the live isolated path for one loop; each step and its fix live in selftest.py, but
    step 3 (inference) in selftest_inference.py (#2531).

    Unlike ``doctor`` this touches the real capabilities (bubblewrap, the model, GitHub reads, and
    with ``--live-turn`` one real reviewer turn) — but it only reads from GitHub unless ``--ping``
    is set: GitHub calls go through a GET-only guard and the live turn's broker runs in its
    host-only no-write mode. ``--ping`` is the one write: it asks GitHub to ping each loop hook.
    """
    from .. import selftest
    if args.live_turn and args.pr is None:
        print("--live-turn needs --pr N: the turn reviews that pull request")
        return 2
    if args.live_turn and args.no_model:
        print("--live-turn needs the model; drop --no-model")
        return 2
    if getattr(args, "timeout", None) is not None and args.timeout < 1:
        print("--timeout must be positive")
        return 2
    try:
        # Marked as loaded from its file, so selftest reads that file again (#2525, #2561 F2).
        loop = onboarding_record.from_file(config.load_id(args.loop))
    except config.ConfigError as exc:
        print(f"cannot selftest loop: {hook_checks._safe_report_text(str(exc))}")
        return 2
    # Default to what production gives the reviewer seat, so a passing selftest proves the turn
    # fits the budget the unattended worker will actually enforce (#49).
    return selftest.run(loop, pr=args.pr, model=not args.no_model, live_turn=args.live_turn,
                        timeout=(args.timeout if getattr(args, "timeout", None) is not None
                                 else config.turn_budget(loop, "reviewer")),
                        ping=getattr(args, "ping", False),
                        ping_login=getattr(args, "admin_token", "") or None)


def cmd_onboard(args) -> int:
    """Read-only checklist of the setup stages (#677): what the onboarding record holds and the
    one command to run next.

    It runs no check, writes nothing and makes no repository write: it reads the record
    (``onboarding.inspect``, which GETs the PR head and the hooks only for the stages that were
    recorded against them; an App reader's installation-token POST is authentication, not a
    write) and the loop's unattended-push setting. Every action stays behind its
    own command and that command's flags; this never runs ``arm`` or ``fixer-push``.
    """
    try:
        loop = config.load_id(args.loop)
    except config.ConfigError as exc:
        print(f"cannot show onboarding: {hook_checks._safe_report_text(str(exc))}")
        return 2
    print_onboarding(loop, onboarding.inspect(loop), args.pr)
    return 0


def print_onboarding(loop: dict, rows: dict, pr: int | None = None) -> None:
    """The ``onboard`` checklist (#677): each stage, the next command and the fixer-push line.
    Shared by ``onboard`` and the end of ``setup`` (#1618); it reads, runs and writes nothing."""
    print(f"[{loop['id']}] onboarding for {loop['repo']} (read-only: nothing was checked or written)")
    for stage, row in rows.items():
        print(f"  {stage:<10} " + ("confirmed, unverified" if row.get("unverified")
                                   else row["status"]))
        if row["at"] or row["command"]:
            print(f"      recorded {row['at'] or '(no time)'} by `{row['command'] or '(no command)'}`")
        if row["summary"]:
            print(f"      {row['summary']}")
        if row["reason"]:
            print(f"      {'note' if row.get('unverified') else 'changed'}: {row['reason']}")
    step = onboarding.next_step(loop, rows, pr)
    if step is None:
        print("next: nothing, every stage passed")
    else:
        stage, command, label = step
        print(f"next: {command}   ({label}; for the {stage} stage)")
        if stage == "live_turn" and "--pr N" in command:
            print("      N is a PR number: pass --pr N here to name it")
    push = config.unattended_fixer_push_enabled(loop)
    print("unattended fixer pushes: " + (
        "on" if push else "none (this loop has no fixer seat)" if not config.has_fixer(loop)
        else f"off (to turn them on yourself: {config.fixer_push_enable_command(loop)})"))


def cmd_corpus(args) -> int:
    """Replay the golden corpus through the reviewer (no-write) and record the scores (#491)."""
    from .. import (
        corpus,
        prompts,
        seat_model,
        selftest,
    )
    try:
        loop = config.load_id(args.loop)
        directory = corpus.corpus_dir(loop, args.dir)
        cases = corpus.load(directory)
        scores = config.state_dir(loop) / corpus.SCORES_FILE
    except (config.ConfigError, corpus.CorpusError) as exc:
        print(f"cannot run corpus: {hook_checks._safe_report_text(str(exc))}")
        return 2
    if args.history:
        bad: list = []
        for entry in corpus.history(scores, bad):
            print(f"{entry['prompt_rev']}  {entry['model']}  caught {entry['caught']}  "
                  f"missed {entry['missed']}")
        if bad:
            print(f"skipped {len(bad)} unreadable line(s) in {scores} "
                  f"(line {', '.join(map(str, bad))})")
        return 0
    if not cases:
        print(f"no cases in {directory}")
        return 2
    try:
        settings = selftest.check_runtime(selftest.Report(None, selftest.Redactor()),
                                          selftest.runtime_path())
        if settings is None:
            raise corpus.CorpusError("no usable runtime config; run `hermes dk selftest` first")
        reviewer = seat_model.resolve_seat(loop, "reviewer", settings)
        review = corpus.live_review(loop, settings, reviewer,
                                    args.timeout or config.turn_budget(loop, "reviewer"))
    except Exception as exc:
        print(f"cannot run corpus: {hook_checks._safe_report_text(str(exc))}")
        return 2
    try:
        with selftest.github_read_only(), selftest.worker_tempdir():
            corpus.check_heads(loop, cases)
            results = corpus.replay(cases, review)
    except corpus.CorpusError as exc:
        print(f"cannot run corpus: {hook_checks._safe_report_text(str(exc))}")
        return 2
    for r in results:
        print(f"{r['case']}: caught {len(r['caught'])} missed {len(r['missed'])}"
              + (f" ({', '.join(r['missed'])})" if r["missed"] else "")
              + (f" [{r['error']}]" if r.get("error") else ""))
    entry = corpus.record(scores, prompts.revision("reviewer"), reviewer.model, results)
    print(f"caught {entry['caught']}, missed {entry['missed']} "
          f"(prompt {entry['prompt_rev']}, model {entry['model']}); recorded in {scores}")
    return 1 if entry["missed"] else 0


def cmd_arm(args) -> int:
    """Arm or pause loops by flipping their repo hooks; exit 1 unless GitHub confirms every one."""
    try:
        loops = marked_loops.loops_to_run(args.loop)
    except config.ConfigError as exc:
        print(f"cannot {'pause' if args.pause else 'arm'}: {exc}")
        return 2
    if not loops:
        print(f"no loops configured in {config.config_dir()} — nothing to "
              f"{'pause' if args.pause else 'arm'}")
        return 2
    failed = []
    for loop in loops:
        try:
            if not _arm_one(args, loop):
                failed.append(loop["id"])
        except onboarding_record.HookChangeRefused as exc:     # nothing was changed
            print(f"[{loop['id']}] not {'paused' if args.pause else 'armed'}: {exc}")
            failed.append(loop["id"])
    if failed:
        print(f"{'pause' if args.pause else 'arm'} NOT confirmed for: {', '.join(failed)} "
              "— the lines above show what GitHub reports now")
        return 1
    return 0


def _arm_one(args, loop: dict) -> bool:
    """Arm or pause one loop as one hook change (#2124 review round 4, F1): its supersede
    before the hooks change (never after), the PATCHes, and the fresh read it records, with no
    other hook change of the loop in between. True when GitHub confirmed it."""
    with onboarding_record.hook_change(
            loop, f"`arm{' --pause' if args.pause else ''}` changed the hooks",
            create=not args.pause) as generation:
        lines, ok = arm_action.perform(loop, not args.pause, args.admin_token,
                                       held_as=getattr(args, "held_as", "") or "")
        for line in lines:
            print(f"[{loop['id']}] {line}")
        onboarding_record.record_arm(
            loop, pause=args.pause, ok=ok, login=args.admin_token or None, generation=generation,
            say=lambda text, lid=loop["id"]: print(f"[{lid}] {text.strip()}"))
    return ok


def cmd_protect(args) -> int:
    """Require the ``diaktoros/review`` merge check on the loop's base (#1163 M2c), as the loop's
    own ruleset, or remove that ruleset. Exit 0 when GitHub confirms, 1 when it refuses."""
    import json
    from .. import protection
    try:
        loop = config.load_id(args.loop)
    except config.ConfigError as exc:
        print(f"cannot protect: {exc}")
        return 2
    lid = loop["id"]
    if not args.remove and not config.merge_check_on(loop):
        print(f"[{lid}] this loop does not post {protection.RULESET_NAME} (merge_check is "
              f"{loop.get('merge_check') or 'auto'}, reviewer {loop.get('reviewer_seat')}): "
              "requiring it would block every PR. Turn it on first: "
              f"hermes dk set --loop {lid} --merge-check on")
        return 2
    login = args.admin_token or None
    if args.dry_run:
        if args.remove:
            print(f"[{lid}] would delete ruleset {protection.RULESET_NAME!r} on {loop['repo']}, "
                  "if it exists; nothing else")
        elif protection.unpinnable(loop):
            print(f"[{lid}] {protection.unpinnable(loop)}")
            return 1
        else:
            print(f"[{lid}] would create or update ruleset {protection.RULESET_NAME!r} on "
                  f"{loop['repo']}:\n{json.dumps(protection.ruleset_body(loop), indent=2)}")
        return 0
    done, line = (protection.remove if args.remove else protection.require)(loop, login)
    print(f"[{lid}] {line}")
    if done and not args.remove:
        found = protection.read(loop, login)
        if protection.reviewer_app_id(loop) and found.approvals:
            print(f"[{lid}] {loop['base']} still requires {found.approvals} approving review(s), "
                  "which the reviewer App never satisfies: turn them off in repo settings → "
                  "rules, or approve every PR yourself")
        print(f"[{lid}] no one, admins included, can merge past it; "
              f"`hermes dk protect --loop {lid} --remove` takes it away")
    return 0 if done else 1


def cmd_app_webhook(args) -> int:
    """Show, or with --set write, the ingress App's webhook against its route (#1239)."""
    from .. import app_ingress
    try:
        loop = config.load_id(args.loop)
    except config.ConfigError as exc:
        print(f"cannot read the App's webhook: {exc}")
        return 2
    lid = loop["id"]
    if not config.app_ingress(loop):
        via = ("come from the watchdog's sweep (ingress sweep)" if config.sweep_ingress(loop)
               else "arrive through repo hooks (ingress repo-hooks)")
        print(f"[{lid}] events {via}: no App webhook to "
              f"set. Switch with `hermes dk set --loop {lid} --ingress app-webhook --ingress-app "
              "<slug>[bot]`")
        return 2
    if args.set:
        done, line = app_ingress.set_webhook(loop)
        print(f"[{lid}] {line}")
        if not done:
            return 1
    state = app_ingress.webhook_state(loop)
    if state["error"]:
        print(f"[{lid}] {state['error']}")
        return 1
    ok = not app_ingress.webhook_problem(state)
    print(f"[{lid}] {loop['ingress_app']}'s webhook: {state['url'] or '(none)'} "
          f"({'matches the route' if state['url'] == state['want_url'] else 'not the route: ' + state['want_url']}); "
          f"content type {state['content_type'] or '?'}")
    print(f"[{lid}] events: {', '.join(state['events']) or '(none)'}"
          + (f" — missing {', '.join(state['missing_events'])}: subscribe to "
             f"{'it' if len(state['missing_events']) == 1 else 'them'} in the App's settings "
             "(Permissions & events → Subscribe to events)" if state["missing_events"] else ""))
    if (state["url"] != state["want_url"] or state["content_type"] != "json") and not args.set:
        print(f"  fix: hermes dk app-webhook --loop {lid} --set")
    return 0 if ok else 1


def cmd_create_apps(args) -> int:
    """Create a loop's GitHub Apps from manifests (#1163 M4); print what to run next."""
    from .. import app_manifest
    loop = None
    if args.loop:
        try:
            loop = config.load_id(args.loop)
        except config.ConfigError as exc:
            print(f"cannot create Apps: {exc}")
            return 2
    host = args.host or (loop or {}).get("host") or ""
    try:
        host = config.webhook_host(host, required=True)
    except config.ConfigError as exc:
        print(f"refused: {exc} (the reader App's webhook goes there)")
        return 2
    prefix = args.prefix or (f"{loop['id']}-dk" if loop else "")
    if not prefix:
        print("refused: name the Apps with --prefix (or give --loop, which names them <loop>-dk-…)")
        return 2
    roles = [r.strip() for r in (args.roles or "").split(",") if r.strip()] or \
        ["reader", "reviewer", "fixer"] + (["adjudicator"] if loop and
                                           (loop.get("adjudicator") or {}).get("route") else [])
    key_dir = pathlib.Path(args.key_dir).expanduser() if args.key_dir else config.home() / "apps"
    hook_active = app_manifest.reader_hook_active(loop)
    try:
        print(f"Creating {len(roles)} GitHub App(s) for {'org ' if args.org else ''}{args.owner}: "
              f"{', '.join(app_manifest.app_name(prefix, r) for r in roles)}")
        made = app_manifest.create(owner=args.owner, org=args.org, prefix=prefix, roles=roles,
                                   host=host, key_dir=key_dir, browser=not args.no_browser,
                                   hook_active=hook_active)
    except app_manifest.WizardError as exc:
        print(f"stopped: {exc}")
        return 1
    print("next:")
    for step in app_manifest.next_steps(made, args.owner, args.org, loop["id"] if loop else None,
                                        hook_active):
        print(f"  {step}")
    return 0


# -- the parser for this module's commands (#676 step 7) --------------------------------------


def add_doctor(sub) -> None:  # noqa: ANN001
    """The ``doctor`` subcommand's parser, registered by ``cli.register_cli`` (#676)."""
    preflight = sub.add_parser("doctor", help="Preflight a loop read-only: profiles, tokens, "
                                              "routes, hooks, scripts, cron, clone")
    preflight.add_argument("--loop", help="loop id (default: every configured loop)")
    preflight.add_argument("--offline", action="store_true",
                           help="skip every network probe, each reported as not probed: gateway "
                                "reachability, repo hooks, review-only push access, token expiry "
                                "and scopes, triage labels, branch protection, plugin version")
    preflight.add_argument("--strict", action="store_true",
                           help="treat a check that could not be decided as a failure")
    preflight.add_argument("--repair", action="store_true",
                           help="restore this loop's own routes from the plugin's intent record "
                                "(same secret) before checking; the only write doctor makes")
    preflight.set_defaults(func=cmd_doctor)


def add_selftest(sub) -> None:  # noqa: ANN001
    """The ``selftest`` subcommand's parser, registered by ``cli.register_cli`` (#676)."""
    check = sub.add_parser("selftest", help="Verify the live isolated path step by step "
                                            "(runtime, bwrap, model, identities, broker, ledger); "
                                            "writes nothing to GitHub unless --ping is set (an App "
                                            "identity still POSTs to mint its token)")
    check.add_argument("--loop", required=True,
                       help="loop id (its config file name; `list` shows them)")
    check.add_argument("--pr", type=int, help="dry-run the reviewer write authorization on this PR")
    check.add_argument("--no-model", action="store_true",
                       help="skip the one tiny real completion (costs a few tokens)")
    check.add_argument("--live-turn", action="store_true",
                       help="with --pr: run one real isolated reviewer turn whose verdict is "
                            "printed and never posted")
    check.add_argument("--ping", action="store_true",
                       help="ask GitHub to ping each loop hook (an App-webhook loop: to "
                            "redeliver the App's newest ping) and report whether the gateway "
                            "accepted its signature (the selftest's only GitHub write)")
    check.add_argument("--admin-token", default="",
                       help="login whose credential may ping hooks: a token with "
                            "admin:repo_hook or repo, or a GitHub App with Webhooks: Read and "
                            "write")
    check.add_argument("--timeout", type=int, default=None,
                       help="live turn budget in seconds (default: the loop's reviewer "
                            "turn_budget_s — the budget the production worker enforces)")
    check.set_defaults(func=cmd_selftest)


def add_onboard(sub) -> None:  # noqa: ANN001
    """The ``onboard`` subcommand's parser, registered by ``cli.register_cli`` (#677)."""
    onboard = sub.add_parser("onboard", help="Show which setup stages have been shown to work, and "
                                             "the next command to run (read-only; runs nothing)")
    onboard.add_argument("--loop", required=True,
                         help="loop id (its config file name; `list` shows them)")
    onboard.add_argument("--pr", type=int,
                         help="the pull request the live-turn stage's command names "
                              "(default: the one recorded, else a placeholder N)")
    onboard.set_defaults(func=cmd_onboard)


def add_corpus(sub) -> None:  # noqa: ANN001
    """The ``corpus`` subcommand's parser, registered by ``cli.register_cli`` (#676)."""
    corpus_cmd = sub.add_parser("corpus", help="Replay historical PRs with known problems "
                                               "through the reviewer (no-write) and score "
                                               "what it caught, per prompt revision and model")
    corpus_cmd.add_argument("--loop", required=True, help="loop id")
    corpus_cmd.add_argument("--dir", default="",
                            help="directory of case files (default: corpus/ in the loop's "
                                 "state directory)")
    corpus_cmd.add_argument("--timeout", type=int, default=None,
                            help="per-case turn budget in seconds (default: the reviewer's)")
    corpus_cmd.add_argument("--history", action="store_true",
                            help="print the recorded scores and run nothing")
    corpus_cmd.set_defaults(func=cmd_corpus)


def add_arm(sub) -> None:  # noqa: ANN001
    """The ``arm`` subcommand's parser, registered by ``cli.register_cli`` (#676)."""
    arm = sub.add_parser("arm", help="Activate the loop's GitHub hooks")
    arm.add_argument("--loop", help="loop id (default: every configured loop)")
    arm.add_argument("--pause", action="store_true", help="pause instead of arming")
    arm.add_argument("--held-as", default="", metavar="ID",
                     help="start the loop only if it is still the install that `init --held-as "
                          "ID` held (a loop on --ingress sweep). `hermes dk start` passes this")
    arm.add_argument("--admin-token", default="",
                     help="login whose credential can edit the repo's hooks: a token, or a GitHub "
                          "App with Webhooks: Read and write (default: the reader)")
    arm.set_defaults(func=cmd_arm)


def add_app_webhook(sub) -> None:  # noqa: ANN001
    """The ``app-webhook`` subcommand's parser, registered by ``cli.register_cli`` (#1239)."""
    hook = sub.add_parser("app-webhook", help="Show, or set, the GitHub App webhook that delivers "
                                              "an app-webhook loop's events")
    hook.add_argument("--loop", required=True, help="loop id")
    hook.add_argument("--set", action="store_true",
                      help="point the App's webhook at its route with the route's secret")
    hook.set_defaults(func=cmd_app_webhook)


def add_create_apps(sub) -> None:  # noqa: ANN001
    """The ``create-apps`` subcommand's parser, registered by ``cli.register_cli`` (#1163 M4)."""
    create = sub.add_parser("create-apps", help="Create a loop's GitHub Apps (reader, reviewer, "
                                                "fixer, adjudicator) from manifests, one browser "
                                                "click each")
    create.add_argument("--owner", required=True, help="the GitHub user (or, with --org, the "
                                                       "organization) that owns the Apps")
    create.add_argument("--org", action="store_true", help="--owner is an organization")
    create.add_argument("--loop", default="", help="an existing loop: its host, its id as the "
                                                   "name prefix, and the commands to map them")
    create.add_argument("--host", default="", help="the gateway origin the reader App's webhook "
                                                   "goes to (default: the loop's host)")
    create.add_argument("--prefix", default="", help="App name prefix: <prefix>-reader, … "
                                                     "(default: <loop>-dk)")
    create.add_argument("--roles", default="", help="comma-separated: reader,reviewer,fixer"
                                                    "[,adjudicator] (default: all the loop uses)")
    create.add_argument("--key-dir", default="", help="where the private keys go, mode 600 "
                                                      "(default: $HERMES_HOME/apps)")
    create.add_argument("--no-browser", action="store_true",
                        help="write each App's page to a file to open in any browser (another "
                             "machine too), then paste back the address GitHub sends it to")
    create.set_defaults(func=cmd_create_apps)


def add_protect(sub) -> None:  # noqa: ANN001
    """The ``protect`` subcommand's parser, registered by ``cli.register_cli`` (#1163 M2c)."""
    protect = sub.add_parser("protect", help="Require the diaktoros/review merge check on the "
                                             "loop's base branch (a ruleset of its own)")
    protect.add_argument("--loop", required=True, help="loop id")
    protect.add_argument("--admin-token", default="",
                         help="login whose credential can manage rulesets: a token with admin "
                              "access, or a GitHub App with Administration: Read and write "
                              "(default: the reader)")
    protect.add_argument("--remove", action="store_true",
                         help="delete the loop's ruleset instead; nothing else is touched")
    protect.add_argument("--dry-run", action="store_true",
                         help="print what would be written, write nothing")
    protect.set_defaults(func=cmd_protect)
