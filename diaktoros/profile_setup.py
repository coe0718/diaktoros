"""A Hermes profile for a seat, made from the desktop page (#3372): create it, choose its model.

A profile is Hermes's, and so is its model's key. This runs Hermes's own commands, exactly the
ones it showed and the person confirmed, and writes no file of a profile itself:

    hermes -p default profile create NAME --no-alias
    hermes -p NAME config set model.provider P           (these two when a model was chosen)
    hermes -p NAME config set model.default M

None of them needs a terminal. ``hermes model``, which the terminal wizard runs
(``cli.start_profile``), does. The choices are the providers Hermes says are signed in, with
Hermes's own list of their models, by name: no key is read here, asked for or sent back. With
none, the page sends the person to a terminal.

An exit status of 0 is not a profile that can review: ``config set`` takes a provider that does
not exist. So what is reported at the end is Hermes's own resolution of the finished profile,
the one every turn starts from (``seat_model.resolve_profile``).

A new Hermes copies the default profile's API keys into a profile it creates; an older one does
not, and the profile then has a model and no key. Both are said before the person confirms or by
the resolution after.

A profile that is there already is never changed, with a model or without one. Nothing here could
promise to keep a model someone else is setting on it: ``hermes config set`` takes no lock. A
create can: Hermes puts the finished profile in place with one rename and refuses a name that is
taken, and after a refusal nothing more is run. ``config set`` finds a profile by its name, so one
that someone else deletes and makes again in between would be the one that is set: the directory
the create made is held open, and nothing more is run, or called ready, once the name leads to
another (#3405). The limits: one replaced before the host opens it is taken for the one made, and
one replaced while a ``config set`` is starting may be set, and is then said to be another, also
when that command failed. #3405 stays open for them: Hermes has no command that makes a profile
with its model, which would end both.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import subprocess
import threading

from . import config, seat_model, util
from .desktop_api import BadRequest, Conflict
from .desktop_setup import _CREDENTIAL, CREDENTIAL

RUN_TIMEOUT = 180       # seconds for one command: a create copies Hermes's bundled skills
MODELS_MAX = 200        # models listed for one provider
KEYS_NOTE = ("Hermes may copy the default profile's API keys into the new profile. Diaktoros does "
             "not read or send them")
SIGN_IN = ("Hermes has no signed-in provider a seat can use here. In a terminal, run "
           "`hermes -p default model`: a key typed there goes to Hermes alone")
NO_MODEL = ("the profile {name} is there and has no model. This page changes no profile that is "
            "there already: in a terminal, run `hermes -p {name} model`")
REPLACED = ("{name} no longer leads to the profile made here, or that cannot be checked: something "
            "else may have removed or replaced it, and a command that ran after that may have "
            "changed the other one. Look at it in a terminal before anything more is run on it")
UNSEEN = ("Hermes said it made the profile, and Diaktoros could not open it ({why}), so whether a "
          "profile named {name} is the one made here is not known. Look at it in a terminal before "
          "anything more is run on it")
_SECRET = secrets.token_bytes(32)      # of this process: a confirmation is one it gave, or none
_BUSY = threading.Lock()        # one change at a time in this process; Hermes refuses a second create

# Run in Hermes's interpreter, like ``seat_resolver.RESOLVER``: Hermes's list of the providers
# that are signed in, from what it has on disk (no provider is asked). Names only.
MODELS = r'''
import json, os, sys
out = os.fdopen(os.dup(1), "w")
os.dup2(2, 1)
sys.stdout = sys.stderr
sys.path.insert(0, sys.argv[1])
from hermes_cli.inventory import build_models_payload, load_picker_context
rows = build_models_payload(load_picker_context(), probe_custom_providers=False,
                            non_blocking_catalogs=True, canonical_order=True)["providers"]
out.write(json.dumps([{"provider": str(r.get("slug") or ""), "name": str(r.get("name") or ""),
                       "own": bool(r.get("is_user_defined")),
                       "models": [str(m) for m in r.get("models") or []]} for r in rows]))
out.close()
'''


def _settings() -> dict | None:
    """The runtime file's settings, or ``None`` before there is one: then this process's own
    Hermes answers, which the desktop page always runs inside."""
    path = config.host_path("runtime")
    try:
        return seat_model.load_runtime(path) if path.exists() else None
    except ValueError as exc:
        raise Conflict(f"the runtime file cannot be used: {exc}") from None


def _name(name: object) -> str:
    from .cli.start_profile import NAME
    if not isinstance(name, str) or not NAME.fullmatch(name) or name == "default":
        raise BadRequest("a new profile's name is lowercase letters, digits, - and _, starting "
                         "with a letter or digit, at most 64 characters, and not `default`")
    if _CREDENTIAL.search(name):
        raise BadRequest(CREDENTIAL)
    return name


def _providers(settings: dict | None) -> list[dict]:
    """The default profile's signed-in providers that a seat could use, each with its models."""
    python, source = seat_model.hermes_interpreter(settings)
    home = config.profile_dir("default")
    try:
        process, _said = seat_model._run_child(
            [python, "-E", "-s", "-B", "-c", util.leak_guard_code(MODELS), source],
            util.leak_guard_env(seat_model.child_env(home), pythonpath=False), home,
            seat_model.RESOLVE_TIMEOUT)
        rows = json.loads(process.stdout.decode("utf-8"))
        return [{"provider": row["provider"], "name": row["name"], "models": row["models"][:MODELS_MAX]}
                for row in rows if row["models"] and not row["own"]
                and row["provider"] not in seat_model.UNSUPPORTED_PROVIDERS]
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        raise Conflict("Hermes did not list its providers and models; try again, or run "
                       "`hermes -p default model` in a terminal") from None


def _model(name: str, settings: dict | None) -> str:
    """The model the profile ``name`` has, or ``""``. Reads its config only, no credential."""
    answer = seat_model.run_resolver(name, "describe", settings)
    if answer.get("error"):
        raise Conflict(f"profile {name} is there and its config cannot be read; look at it in a "
                       "terminal first")
    return str(answer.get("model") or "")


def _steps(name: str, provider: str, model: str) -> list[list[str]]:
    choose = [["-p", name, "config", "set", "model.provider", provider],
              ["-p", name, "config", "set", "model.default", model]] if provider else []
    return [["-p", "default", "profile", "create", name, "--no-alias"], *choose]


def _confirmation(steps: list[list[str]]) -> str:
    return hmac.new(_SECRET, json.dumps(steps).encode(), hashlib.sha256).hexdigest()


def _plan(name: object, provider: object, model: object) -> tuple[dict, list[list[str]]]:
    name = _name(name)
    if not isinstance(provider, str) or not isinstance(model, str) or bool(provider) != bool(model):
        raise BadRequest("name a provider and a model of its list, or neither")
    try:
        settings, exists = _settings(), config.profile_exists(name)
        if not exists and os.path.lexists(config.profile_dir(name)):
            raise Conflict(f"something named {name} is where Hermes keeps profiles, and it is not a "
                           "profile Diaktoros can use; look at it in a terminal first")
        has = _model(name, settings) if exists else ""
        providers = [] if exists else _providers(settings)
    except config.ConfigError as exc:       # a named launch profile (#2944)
        raise Conflict(str(exc)) from None
    except seat_model.SeatModelError as exc:
        raise Conflict(str(exc)) from None
    if exists and provider:
        raise Conflict(f"the profile {name} is there already, and this page does not change it")
    if provider and not any(row["provider"] == provider and model in row["models"]
                            for row in providers):
        raise BadRequest("that provider and model are not in Hermes's list for this profile")
    steps = [] if exists else _steps(name, provider, model)
    view = {"name": name, "exists": exists, "model": has, "providers": providers,
            "commands": ["hermes " + " ".join(step) for step in steps],
            "keys": KEYS_NOTE if steps else "",
            "terminal": "" if has or providers else NO_MODEL.format(name=name) if exists else SIGN_IN,
            "confirmation": _confirmation(steps) if steps else ""}
    return view, steps


def plan_view(name: object, provider: object = "", model: object = "") -> dict:
    """What making the profile ``name`` would run, and what may be chosen for it. Changes nothing.
    With no provider chosen, a new profile keeps the model Hermes gives it (the default one's)."""
    return _plan(name, provider, model)[0]


def _run(hermes: str, step: list[str]) -> str:
    """Run one of Hermes's commands with no terminal and none of this process's environment,
    which holds the launch profile's keys; ``""``, or why it did not finish."""
    try:
        done = subprocess.run([hermes, *step], env=seat_model.child_env(config.home(), launch=True),
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=RUN_TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        return f"did not finish within {RUN_TIMEOUT} seconds"
    except OSError as exc:
        return f"could not be started ({type(exc).__name__})"
    if done.returncode == 0:
        return ""
    said = [line.strip() for line in done.stdout.decode("utf-8", "replace").splitlines()
            if line.strip().startswith("Error")]
    return f"exited with status {done.returncode}" + (
        f": {seat_model._redact(said[-1])}" if said else "")


def _is(held: int, name: str) -> bool:
    """Whether ``name`` still leads to the directory open as ``held``: while it is open, no new
    directory can have its number."""
    try:
        return os.path.samestat(os.fstat(held), os.stat(config.profile_dir(name)))
    except OSError:
        return False


def _make(hermes: str, name: str, steps: list[list[str]], commands: list[str]) -> dict:
    """Run the confirmed ``steps`` (the create first), then ask Hermes about the profile. A command
    that failed is said apart from those never run: it may have changed something first, and that
    may have been another's profile (#3427)."""
    ran, held = [], None
    try:
        for step, said in zip(steps, commands, strict=True):
            if held is not None and not _is(held, name):
                return _answer(name, ran, commands[len(ran):], REPLACED.format(name=name))
            if why := _run(hermes, step):
                ours = held is not None and _is(held, name)
                return _answer(name, ran, commands[len(ran) + 1:], f"`{said}` {why}" + (
                    f". {REPLACED.format(name=name)}" if held is not None and not ours else ""),
                               stopped=said, ours=ours)
            ran.append(said)
            if held is None:
                try:
                    held = os.open(config.profile_dir(name), os.O_RDONLY | os.O_DIRECTORY)
                except OSError as exc:
                    return _answer(name, ran, commands[len(ran):],
                                   UNSEEN.format(name=name, why=type(exc).__name__))
        try:
            seat = seat_model.resolve_profile(name, "reviewer", _settings())
            detail, ready = f"{seat.provider} · {seat.model}", True
        except seat_model.SeatModelError as exc:
            detail, ready = str(exc), False
        if not _is(held, name):
            return _answer(name, ran, [], REPLACED.format(name=name))
        return _answer(name, ran, [], detail, ready, ours=True)
    finally:
        if held is not None:
            os.close(held)


def perform_view(name: object, provider: object, model: object, confirmation: object) -> dict:
    """Run the commands ``confirmation`` was given for, then ask Hermes whether the profile can
    review. ``ready`` is that answer; ``detail`` is the model, or what is still wrong."""
    from .cli import common as cli_common
    if not isinstance(confirmation, str) or not confirmation.isascii():
        raise BadRequest("a valid confirmation is required")
    if not _BUSY.acquire(blocking=False):
        raise Conflict("another profile is being set up; try again when it is done")
    try:
        view, steps = _plan(name, provider, model)
        if not steps or not hmac.compare_digest(view["confirmation"], confirmation):
            raise Conflict("the profile or its commands changed since they were shown; look again")
        hermes = cli_common._hermes_bin()
        if hermes is None:
            raise Conflict("there is no `hermes` on PATH here to run that with")
        return _make(hermes, view["name"], steps, view["commands"])
    finally:
        _BUSY.release()


def _answer(name: str, ran: list[str], left: list[str], detail: str, ready: bool = False, *,
            stopped: str = "", ours: bool = False) -> dict:
    """``ran`` finished, ``stopped`` was started and failed, ``left`` was never started. ``ours``:
    the host saw that the name still leads to the profile it made. Without that, whatever the
    reason, the page offers no command to copy: it would find a profile by that name only."""
    return {"name": name, "ran": ran, "stopped": stopped, "left": left, "ready": ready,
            "ours": ours, "detail": detail}
