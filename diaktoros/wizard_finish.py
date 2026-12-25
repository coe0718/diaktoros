"""The parts of the wizard's "finish" step that come after the adjudicator (#3378).

The finish step is one step with optional parts, each its own question that a person may
decline. The adjudicator is ``wizard_steps.FINISH`` and is turned on with ``set``. A part that
another verb turns on is a ``Step`` of its own here, so its questions are flags like every
other answer and a test can check that the verb has the flags it is handed. Neither is in
``wizard_steps.STEPS`` yet: the terminal offers them (``cli/start_finish.py``).
"""
from __future__ import annotations

import re

from .wizard_steps import Ask, Step, _login, _profile

SPLIT = re.compile(r"[,\s]+")


def logins(text: str) -> list[str]:
    """The GitHub logins in an answer: separated by commas or spaces, an ``@`` allowed."""
    return [part.lstrip("@") for part in SPLIT.split(text.strip()) if part.lstrip("@")]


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
    if any(len(label) > 50 or not label.isprintable() for label in found):
        return "a GitHub label is at most 50 characters, on one line"
    return "" if len({label.lower() for label in found}) == len(found) else "a label is there twice"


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

PARTS = (TRIAGE,)
