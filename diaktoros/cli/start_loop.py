"""The loop on this host, as the wizard's review step has to see it (#2965).

The step installs a new loop through ``setup`` and never stands in for one. ``setup`` keeps a
loop that is already there and applies none of its flags to it, and its exit status says its
steps passed, not whose loop they ran on (#3016 review, F2). So the step looks before it asks
for anything, reads the loop back after, and says of the wait only what ``doctor``'s own
checks of the watchdog job can vouch for (#3018).

``setup`` leaves a new loop on the sweep held (#3017). The step starts it itself, with ``arm``,
and only after the read-back: handing ``setup`` its ``--arm`` would arm whatever loop ``setup``
kept, which is the one case the read-back exists to catch.
"""
from __future__ import annotations

from .. import app_ingress, config, util, watch_sweep_ingress
from .. import state as state_mod
from ..doctor import sweep_wait
from .try_output import _line


def loop_id(repo: str) -> str:
    """The id ``setup`` gives a loop it is not told one for: the repository's name."""
    return repo.split("/")[-1]


def existing(repo: str, redact) -> str:
    """What to say when this host already has a loop the install would run into, else "".
    Going on would save tokens and report a review-only loop while another one, with its own
    seats and authors, stayed as it was. So the step is not offered at all."""
    name, lid = _line(redact, repo), loop_id(repo)
    mine = config.loop_ids_for_repo(repo)
    if mine:
        return (f"This host already has a loop for {name} ([{mine[0]}]), so there is nothing "
                "for the wizard to install: it never installs over a loop that is there. What it "
                f"is: `hermes dk status --loop {mine[0]}`. To change it: `hermes dk set --loop "
                f"{mine[0]}`.{_fixerless(repo, mine[0], name)}")
    if (config.config_dir() / f"{lid}.json").exists():
        return (f"A loop named [{lid}] is already installed here for another repository, and "
                "the wizard installs under the repository's name. With a name of its own: "
                f"`hermes dk setup --no-fixer --ingress sweep --repo {name} --id NAME`.")
    return ""


def _fixerless(repo: str, lid: str, name: str) -> str:
    """For a loop the wizard's review step could have installed, the way to its next rung, for
    someone who was not asked (``--yes``) or said no to it earlier in this run (#3107)."""
    try:
        loop = config.load_id(lid)
    except config.ConfigError:
        return ""
    if config.has_fixer(loop) or not config.sweep_ingress(loop):
        return ""
    if again := fixer_again(repo, lid, name):
        return f" It only reviews; to give it a fixer, {again}."
    return (" It only reviews; to give it a fixer, `hermes dk start` offers that once it has "
            f"asked for the repository, or by hand: {_by_hand(name, lid)}.")


def _by_hand(name: str, lid: str) -> str:
    return f"`hermes dk setup --add-fixer --repo {name} --id {lid}`"


def fixer_again(repo: str, lid: str, name: str) -> str:
    """"" when ``hermes dk start`` run again would offer loop ``lid`` its fixer; else what to
    run instead. The wizard offers it only for the one loop it finds for ``repo``
    (``start_fix_later.reviewing``): with two loops for the repository, or one it cannot offer
    for, that advice would only repeat the review (#3123, #3116). ``name``: ``repo`` as shown."""
    from . import start_fix_later
    found = start_fix_later.reviewing(repo)
    if found and found[0]["id"] == lid:     # that loop, not one that replaced it (review, F1)
        return ""
    return (f"run {_by_hand(name, lid)} with its --fixer, --fixer-profile and --fixer-token "
            "(`hermes dk start` offers one only when the repository has just that loop)")


def not_as_asked(repo: str, reader: str, reviewer: str, author: str, files: dict) -> str:
    """After ``setup`` returned 0: how the loop that is here differs from the one the step
    asked for, or "".

    Exactly, not at least (#3016 review, F4): a loop that reviews the chosen author *and*
    another, or has a second reviewer, is a different loop, and it would post reviews the
    person did not ask this step for. ``files`` is each identity's token file."""
    try:
        loop = config.load_id(loop_id(repo))
    except config.ConfigError as exc:
        return f"it does not load ({exc})"
    keys = lambda names: sorted(util.login_key(name) for name in names)   # noqa: E731
    seat = (loop["seats"].get("reviewer") or {}).get("login") or ""
    tokens = {util.login_key(login): str(path) for login, path in loop["tokens"].items()}
    wrong = [what for what, bad in (
        (f"it serves {loop['repo']}", loop["repo"].lower() != repo.lower()),
        ("it has a fixer seat", config.has_fixer(loop)),
        (f"its pull requests arrive by {loop.get('ingress')}", not config.sweep_ingress(loop)),
        (f"it reads GitHub as {loop['read_token']}, not {reader}",
         keys([loop["read_token"]]) != keys([reader])),
        (f"its reviewers are {', '.join(loop['reviewers']) or 'none'}, not {reviewer} alone",
         keys(loop["reviewers"]) != keys([reviewer]) or keys([seat]) != keys([reviewer])),
        (f"it reviews the pull requests of {', '.join(sorted(config.reviewed_authors(loop))) or 'nobody'}, "
         f"not {author}'s alone", keys(config.reviewed_authors(loop)) != keys([author])),
        ("its token files are not the ones this step named",
         tokens != {util.login_key(login): str(path) for login, path in files.items()}))
        if bad]
    return ", ".join(wrong)


def held(repo: str) -> bool:
    """Whether the loop is paused: as ``setup`` leaves a new one (#3017), until it is started."""
    try:
        return app_ingress.paused(state_mod.state_for(config.load_id(loop_id(repo))))
    except config.ConfigError:
        return True


def unstarted(repo: str, under: str) -> str:
    """After ``arm --held-as`` did not start the loop: what is there now, as it reads now.
    Held and nothing delivered is said only of this step's own install, still paused under
    its id. Any other loop under the id is somebody else's, and may be live (#3024 review, F6).
    """
    lid = loop_id(repo)
    try:
        st = state_mod.state_for(config.load_id(lid))
    except config.ConfigError as exc:
        return (f"The loop was not started by this step, and it cannot be read now ({exc}): "
                "whether anything is delivered for it is not known.")
    flag = app_ingress.pause_flag(st)
    if flag is True and watch_sweep_ingress.held_as(st) == under:
        return ("The loop is installed and held: it could not be started, so nothing is "
                "delivered yet. What `arm` said is above; when it is fixed: `hermes dk arm "
                f"--loop {lid}`.")
    now = {True: "paused now, so nothing is delivered for it",
           False: "LIVE now: the watchdog delivers its pull requests",
           None: "in a state that cannot be read now, so it may be live"}[flag]
    return (f"The loop under {lid!r} is not the install this step made and left held: it was "
            f"started, or installed again, by someone else since. This step did not start it. "
            f"It is {now}. See `hermes dk status --loop {lid}`.")


def wait(repo: str) -> str:
    """What can be said of when a pull request is reviewed: the watchdog job's verified
    interval, or that the job will not, or could not be shown to, sweep this loop. Never a
    promise of its own: a job this host already had is kept, slow or stopped as it may be."""
    lid = loop_id(repo)
    try:
        loop = config.load_id(lid)
    except config.ConfigError:
        return ""
    said = sweep_wait.line(loop)
    if said:
        return f"A review starts at the watchdog's next run and takes the time a review takes: {said}."
    if sweep_wait.trouble(loop):
        return (f"No review starts until this is fixed: {sweep_wait.caveat(loop)}. "
                f"`hermes dk doctor --loop {lid}` says how.")
    # Not known to run and not known to be broken (#3023): say that, and no more.
    return (f"When a review starts cannot be said: {sweep_wait.caveat(loop)}. It may well be "
            f"running; `hermes dk doctor --loop {lid}` shows what could not be checked.")
