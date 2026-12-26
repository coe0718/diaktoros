"""The parts of the wizard's "finish" step that come after the adjudicator (#3378).

The finish step is one step with optional parts, each its own question that a person may
decline. The adjudicator is ``wizard_steps.FINISH`` and is turned on with ``set``. A part that
another verb turns on is a ``Step`` of its own here, so its questions are flags like every
other answer and a test can check that the verb has the flags it is handed. A part is not in
``wizard_steps.STEPS``: both faces show it as part of the finish step, which is.

``WEBHOOKS`` is the part that moves the loop off the watchdog's sweep and onto repository
webhooks. It is several verbs (``cli/start_finish_webhooks``); the one named here is the
``set`` that moves it, bound to the loop that was shown.
"""
from __future__ import annotations

import re

from . import config
from .wizard_steps import Ask, Step, _login, _profile

SPLIT = re.compile(r"[,\s]+")


def logins(text: str) -> list[str]:
    """The GitHub logins in an answer: separated by commas or spaces, an ``@`` allowed. Each
    once, whatever its case, as first typed."""
    found: dict[str, str] = {}
    for part in SPLIT.split(text.strip()):
        if part.lstrip("@"):
            found.setdefault(part.lstrip("@").lower(), part.lstrip("@"))
    return list(found.values())


def labels(text: str) -> list[str]:
    """The labels in an answer: separated by commas (a label may hold spaces)."""
    return [part.strip() for part in text.split(",") if part.strip()]


def _logins(text: str) -> str:
    found = logins(text)
    if not found:
        return "name at least one GitHub login"
    return next((f"{name}: {wrong}" for name in found if (wrong := _login(name))), "")


def _labels(text: str) -> str:
    found = labels(text)
    if not found:
        return "name at least one label, with commas between them"
    if len(found) > config.TRIAGE_LABELS_MAX:
        return f"at most {config.TRIAGE_LABELS_MAX} labels"
    if not all(config.TRIAGE_LABEL.fullmatch(label) for label in found):    # triage's own rule
        return "a label is 1 to 50 characters, with no braces, backticks or control characters"
    return "" if len({label.casefold() for label in found}) == len(found) else "a label is there twice"


TRIAGE_ASKS = (
    Ask("triage_profile", "--triage-profile", "Hermes profile that reads new issues",
        "one the loop already uses will do, or another. A new name: Hermes is then asked to "
        "create it and choose its model", _profile, optional=True),
    Ask("triage_author", "--triage-author", "GitHub logins whose new issues get labels",
        "commas between them. Anyone else's issues are ignored, before any model reads them",
        _logins, optional=True),
    Ask("triage_labels", "--triage-labels", "Labels it may apply",
        "commas between them, as they are spelled on the repository, for example "
        "bug,feature,docs,question. It applies at most three to an issue", _labels,
        optional=True),
)

# What the part hands ``triage``, each phrase beside the flags it stands for.
TRIAGE_NEEDS = (
    ("a Hermes profile to read new issues", ("--triage-profile",)),
    ("whose issues to label", ("--author",)),
    ("the labels it may apply", ("--labels",)),
    ("and your say-so before the loop is changed", ("--loop", "--enable", "--if-config")),
)

TRIAGE = Step("triage", "Label new issues", TRIAGE_ASKS,
              ", ".join(phrase for phrase, _flags in TRIAGE_NEEDS),
              "the same loop, also labelling the new issues of the people you name; no new "
              "GitHub account and no webhook", "triage",
              tuple(flag for _phrase, flags in TRIAGE_NEEDS for flag in flags))



def _origin(text: str) -> str:
    try:
        config.webhook_host(text, required=True)
    except config.ConfigError as exc:
        return str(exc)
    return ""


WEBHOOKS_ASKS = (
    Ask("webhook_host", "--webhook-host", "Address GitHub can reach your Hermes gateway at",
        "its origin, as in https://hooks.example.com. GitHub posts each event there, so it "
        "must be reachable from the internet", _origin, optional=True),
    Ask("hook_admin", "--hook-admin", "GitHub login that manages the repository's webhooks",
        "one this loop already has a token for, and an admin of the repository (a fine-grained "
        "token: Webhooks, read and write). Left out: the account the loop reads with", _login,
        optional=True),
)

WEBHOOKS_NEEDS = (
    ("the address GitHub can reach your Hermes gateway at", ("--host",)),
    ("an account the loop already has a token for that may manage the repository's webhooks",
     ()),
    ("and your say-so before the loop is changed", ("--loop", "--ingress", "--if-config")),
)

WEBHOOKS = Step("webhooks", "Hear of pull requests at once", WEBHOOKS_ASKS,
                ", ".join(phrase for phrase, _flags in WEBHOOKS_NEEDS),
                "the same loop, told of a pull request by GitHub when it happens, where the "
                "watchdog's sweep found it some minutes later", "set",
                tuple(flag for _phrase, flags in WEBHOOKS_NEEDS for flag in flags))

PARTS = (TRIAGE, WEBHOOKS)


def lacks(loop: dict, part: str) -> bool:
    """Whether the loop is without ``part``: no route for the adjudicator or triage; for
    ``"webhooks"``, it hears from the watchdog's sweep alone."""
    if part == WEBHOOKS.key:
        return config.sweep_ingress(loop)
    return not (loop.get(part) or {}).get("route")
