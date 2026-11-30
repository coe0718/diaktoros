"""Constants shared by the host broker and the in-sandbox client.

The client is copied into the sandbox on its own (it cannot import the host modules), so anything
both sides must agree on lives here, in a module with no imports, and is copied in alongside it.
"""

# Opens the host-written header of a fixer-answers PR comment. The client refuses answers that
# contain it (so a seat cannot forge a second record), and the host writes and parses it.
ANSWERS_MARKER = "<!-- diaktoros:fixer-answers"
# Every marker a record may carry: comments posted before the rename (#425) keep the old one, and
# are still records. The host writes only the new one; a seat's text may contain neither.
ANSWERS_MARKERS = (ANSWERS_MARKER, "<!-- review-loop:fixer-answers")

# The fixer's own status of each finding it answers (#2795): ``request_review --findings
# "F1=fixed,F2=not-fixed"``. Sent as ``{"F1": "fixed", ...}``; the host checks the ids against the
# findings open at the head, so a status is never taken for a finding the review did not raise.
# The shape here is only "F and digits" (any digit the findings parser reads, any length up to
# FINDING_ID_MAX, #2811): which ids exist is the host's open-findings check, not this rule's.
FINDING_STATUSES = ("fixed", "not-fixed", "disputed")
FINDING_STATUSES_MAX = 64
FINDING_ID_MAX = 32


def finding_status_error(value: object) -> str:
    """Why ``value`` is not a findings status map, ``""`` when it is: a non-empty dict of at most
    ``FINDING_STATUSES_MAX`` ids ``F<digits>`` (at most ``FINDING_ID_MAX`` characters), each
    mapped to one of ``FINDING_STATUSES``. The client checks its flag with it and the host checks
    the request."""
    if not isinstance(value, dict) or not value:
        return "the findings statuses must name at least one finding"
    if len(value) > FINDING_STATUSES_MAX:
        return f"at most {FINDING_STATUSES_MAX} findings statuses"
    for key, status in value.items():
        digits = key[1:] if isinstance(key, str) and key[:1] == "F" else ""
        if not (digits.isdecimal() and len(key) <= FINDING_ID_MAX):
            return f"{str(key)[:20]!r} is not a finding id like F1"
        if status not in FINDING_STATUSES:
            return f"{key}: the status must be one of {', '.join(FINDING_STATUSES)}"
    return ""


def finding_statuses(text: str) -> dict:
    """The ``--findings`` flag's ``"F1=fixed,F2=not-fixed"`` as a status map; ``ValueError`` names
    what is wrong. An id given twice is refused, not resolved."""
    statuses: dict = {}
    for part in str(text).split(","):
        key, sep, status = part.strip().partition("=")
        key, status = key.strip().upper(), status.strip().lower()
        if not sep:
            raise ValueError(f"{part.strip()[:20]!r}: write each finding as F<n>=<status>")
        if key in statuses:
            raise ValueError(f"{key} is given twice")
        statuses[key] = status
    error = finding_status_error(statuses)
    if error:
        raise ValueError(error)
    return statuses
