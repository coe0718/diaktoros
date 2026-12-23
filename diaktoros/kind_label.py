"""The kind of change a pull request is, named by its reviewer and labelled by the host
(#3194, ``kind_labels``, off unless set).

``hermes dk release`` sorts a pull request by its kind label, and one opened by hand often has
none. With the setting on, a review says ``Kind: fix`` (or another of ``NAMES``) on a line of its
own. The host takes that line out before anything else reads the review, so no other check sees it.

**The host never removes a label** (maintainer decision on #3194). With no kind label on the pull
request it adds the reviewer's, once the review is confirmed. With one that says something else it
leaves it, and the posted review says so, for a person to decide. One a person adds while the review
is being posted is told in a comment instead.

**None means none at the host's last read, right before it writes.** GitHub can't add a label only if
there is none, so one a person adds between that read and the write stands beside the host's. The
gap is accepted (maintainer decision of 2026-12-23 on #3194): the host doesn't take its own back
either, and says in a comment that there are two.

**The model names a kind, never a label.** Which label that is comes from ``LABELS``, and only one
the repository already has is used: the host creates none. A label that can't be read or written
is logged and audited, and never stops or undoes the review.
"""
from __future__ import annotations

import re

from . import gh, release_notes_entry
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


def disagreement(labels, kind: str) -> str:
    """What to say when ``labels`` make the pull request another kind than ``kind``, or "". Of
    several kind labels, the one ``hermes dk release`` sorts by counts (``internal`` beats
    ``bug``), so a matching label beside it is still a disagreement."""
    said = _saying(_names(labels))
    if not said or (read := min(said, key=release_notes_entry._PICK.index)) == kind:
        return ""
    return (f"**Kind:** the reviewer calls this pull request `{kind}`, and its label says "
            f"`{said[read]}`. The host never removes a kind label: a person decides.")


def _both(labels, kind: str) -> str:
    """What to say when the host has labelled the pull request ``kind`` and another kind's label
    is there too, or "": a person added it between the host's last read and its write."""
    said = _saying(_names(labels))
    others = ", ".join(f"`{name}`" for theirs, name in said.items() if theirs != kind)
    if not others:
        return ""
    return (f"**Kind:** the reviewer calls this pull request `{kind}`, and the host labelled it "
            f"`{said[kind]}`. {others} was added at the same moment, so it has both. The host "
            "never removes a kind label: a person decides.")


def _labels(loop: dict, number: int) -> list:
    found = gh.api(loop, f"/repos/{loop['repo']}/issues/{number}/labels?per_page=100",
                   login=loop.get("read_token"))
    if not isinstance(found, list):
        raise RuntimeError("the pull request's labels could not be read")
    return found


def note(loop: dict, number: int, kind: str) -> str:
    """What the review about to be posted says of the pull request's kind label: ``disagreement``.
    Never raises: the review's one write is already claimed, and it must go out."""
    try:
        return disagreement(_labels(loop, number), kind)
    except (Exception, gh.GateBudgetExceeded) as exc:  # noqa: BLE001 - the review goes out
        log(f"PR #{number}: its kind label was not checked before the review: "
            f"{type(exc).__name__}: {exc}")
        return ""


def add(loop: dict, *, number: int, head: str, branch: str, kind: str, login: str,
        said: bool) -> None:
    """Label the pull request with ``kind``, as the reviewer whose review is confirmed, unless it
    has a kind label. ``said``: the review already told of a disagreement. One that came up since
    (a person labelled it while the review was posted) is told in a comment, and so is another
    kind's label beside the host's own. Never raises: the review stands."""
    from . import broker

    def audit(operation: str) -> None:
        try:
            broker._audit(loop, loop["repo"], number, head, branch, "reviewer", operation, login)
        except Exception as exc:  # noqa: BLE001 - what was written stands
            log(f"PR #{number}: the audit line for its kind label was not written: {exc}")
    try:
        labels, wrote = _labels(loop, number), False
        if not _saying(_names(labels)):
            labels, wrote = _write(loop, number, kind, login, audit)
        text = _both(labels, kind) if wrote else "" if said else disagreement(labels, kind)
        if text:
            result, why = broker._write(
                loop, f"/repos/{loop['repo']}/issues/{number}/comments", method="POST",
                body={"body": broker._signed(loop, text, "reviewer", head)}, login=login)
            if not isinstance(result, dict) or type(result.get("id")) is not int:
                raise RuntimeError(f"the comment on its kind was not posted ({why or 'no answer'})")
            audit("comment")
    except (Exception, gh.GateBudgetExceeded) as exc:  # noqa: BLE001 - the review stands
        log(f"PR #{number}, which its reviewer calls {kind}: {type(exc).__name__}: {exc}")


def _write(loop: dict, number: int, kind: str, login: str, audit) -> tuple[list, bool]:
    """Add the label, unless the pull request has a kind label by now. ``(its labels, whether the
    host added one)``: as GitHub's answer to the write has them, or as last read."""
    from . import broker
    have, why = gh.labels_read(loop)
    if have is None:
        raise RuntimeError(f"the repository's labels could not be read ({why})")
    names = {name.casefold(): name for name in _names(have)}
    label = next((names[name] for name in LABELS[kind] if name in names), None)
    if label is None:
        log(f"PR #{number} not labelled {kind}: the repository has no "
            f"{' or '.join(LABELS[kind])} label")
        return [], False
    # Again, with nothing between this read and the write (#3369 review, F6).
    if _saying(_names(labels := _labels(loop, number))):
        return labels, False
    done = False
    try:
        result, why = broker._write(loop, f"/repos/{loop['repo']}/issues/{number}/labels",
                                    method="POST", body={"labels": [label]}, login=login)
        done = isinstance(result, list) and label.casefold() in {
            name.casefold() for name in _names(result)}
    finally:
        audit("labels" if done else "labels_failed")
    if not done:
        raise RuntimeError(f"not labelled: {why or 'GitHub did not keep the label'}")
    return result, True
