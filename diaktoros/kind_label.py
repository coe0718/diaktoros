"""The kind of change a pull request is, named by its reviewer and labelled by the host
(#3194, ``kind_labels``, off unless set).

``hermes dk release`` sorts a pull request by its kind label, and one opened by hand often has
none. With the setting on, a review says ``Kind: fix`` (or another of ``NAMES``) on a line of its
own. The host takes that line out before anything else reads the review, so no other check sees it.

**The host never removes a label** (maintainer decision on #3194). With no kind label on the pull
request it adds the reviewer's, once the review is confirmed. With one that says something else it
leaves it, and the posted review says so, for a person to decide.

**The model names a kind, never a label.** Which label that is comes from ``LABELS``, and only one
the repository already has is used: the host creates none. A label that can't be read or written
is logged and audited, and never stops or undoes the review.
"""
from __future__ import annotations

import re

from . import gh
from .util import log

KEY = "kind_labels"
# kind -> the labels that say it, the one to add first. ``release_notes_entry._LABEL_KIND`` reads
# the same labels back (``tests/test_kind_label.py`` checks they agree).
LABELS = {"breaking": ("breaking", "breaking-change"), "feature": ("enhancement", "feature"),
          "fix": ("bug",), "docs": ("documentation", "docs"), "internal": ("internal",)}
NAMES = ", ".join(f"`{kind}`" for kind in LABELS)
_LINE = re.compile(r"^[ \t>*_#-]*Kind:[ \t*_`]*([A-Za-z]+)[ \t*_`.]*$", re.IGNORECASE | re.MULTILINE)
REFUSAL = (f"review needs one `Kind:` line, on a line of its own, naming the kind of change this "
           f"pull request is: one of {NAMES} (for example `Kind: fix`); nothing was written, "
           "resubmit")
PROMPT = (
    "\n\n**Kind.** End the review with one more line of its own, `Kind: <kind>`: what this pull "
    "request is to someone who uses the project, judged from the diff and not from its title or "
    "labels. `breaking`: something that worked must now be done differently. `feature`: something "
    "new a user can do or see. `fix`: something wrong that is now right. `docs`: documentation "
    "only. `internal`: no user sees it (tests, CI, a refactor). When two fit, take the first in "
    "that order. The host takes the line out of the review and labels the pull request; it is "
    "never a finding. The broker refuses a review without it.")


def on(loop: dict) -> bool:
    """Whether this loop's reviews name a kind and the host labels it. Off unless set."""
    return loop.get(KEY) is True


def take(body: str) -> tuple[str, str]:
    """``(kind, the review without its Kind line)``; ``("", body)`` when it names none, or more
    than one: then the seat is asked again."""
    found = [match for match in _LINE.finditer(body) if match[1].lower() in LABELS]
    if len({match[1].lower() for match in found}) != 1:
        return "", body
    rest = _LINE.sub(lambda match: "" if match[1].lower() in LABELS else match[0], body)
    return found[0][1].lower(), rest.strip("\n")


def _names(labels) -> list[str]:
    return [str(label.get("name")) for label in labels or [] if isinstance(label, dict)]


def _saying(labels: list[str]) -> dict[str, str]:
    """The kinds ``labels`` say, each with the label that says it."""
    by_label = {label: kind for kind, known in LABELS.items() for label in known}
    return {by_label[name.casefold()]: name for name in labels if name.casefold() in by_label}


def compare(loop: dict, number: int, kind: str) -> tuple[bool, str]:
    """``(add, note)`` for a review that names ``kind``: whether the pull request has no kind
    label, so the host adds one, and what the review says when it has another. Labels that can't
    be read are left alone."""
    found = gh.api(loop, f"/repos/{loop['repo']}/issues/{number}/labels?per_page=100",
                   login=loop.get("read_token"))
    if not isinstance(found, list):
        log(f"PR #{number}: its labels could not be read, so its kind ({kind}) is not labelled")
        return False, ""
    said = _saying(_names(found))
    if not said:
        return True, ""
    if kind in said:
        return False, ""
    labels = " and ".join(f"`{name}`" for name in said.values())
    return False, (f"**Kind:** the reviewer calls this pull request `{kind}`, and its label says "
                   f"{labels}. The host never changes a kind label: a person decides.")


def add(loop: dict, *, number: int, head: str, branch: str, kind: str, login: str) -> None:
    """Label the pull request with ``kind``, as the reviewer whose review is confirmed. Never
    raises: the review stands."""
    from . import broker
    operation = "labels_failed"
    try:
        # Read again, after the review: a person may have labelled it meanwhile.
        if not compare(loop, number, kind)[0]:
            return
        have, why = gh.labels_read(loop)
        if have is None:
            raise RuntimeError(f"the repository's labels could not be read ({why})")
        names = {name.casefold(): name for name in _names(have)}
        label = next((names[name] for name in LABELS[kind] if name in names), None)
        if label is None:
            log(f"PR #{number} not labelled {kind}: the repository has no "
                f"{' or '.join(LABELS[kind])} label")
            return
        result, why = broker._write(loop, f"/repos/{loop['repo']}/issues/{number}/labels",
                                    method="POST", body={"labels": [label]}, login=login)
        if not isinstance(result, list) or label.casefold() not in {
                name.casefold() for name in _names(result)}:
            raise RuntimeError(why or "GitHub's answer does not have it")
        operation = "labels"
    except (Exception, gh.GateBudgetExceeded) as exc:  # noqa: BLE001 - the review stands
        log(f"PR #{number} not labelled {kind}: {type(exc).__name__}: {exc}")
    try:
        broker._audit(loop, loop["repo"], number, head, branch, "reviewer", operation, login)
    except Exception as exc:  # noqa: BLE001 - the label's outcome stands
        log(f"PR #{number}: the audit line for its kind label was not written: {exc}")
