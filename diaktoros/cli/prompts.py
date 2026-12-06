"""What ``setup`` asks at a terminal (an answer; a yes or no) and says when interrupted.

Split from ``cli/setup_command.py``, which imports them under the same names (patch them there,
where ``setup`` reads them).
"""
from __future__ import annotations

STOPPED = ("\nStopped: setup did not finish. Run it again to go on; what is already in place is "
           "kept.")
# init takes its config back when a step fails, not when one is interrupted, and a re-run keeps a
# loop that has a config: this names what finishes the install, where "run it again" would not.
HALF_INSTALLED = ("\nStopped while init was installing loop {loop!r}: its config is written, its "
                  "routes, shims or hooks may not be.\nRunning setup again would keep the loop as "
                  "it is and not finish it. Remove it first:\n  hermes dk uninstall --loop "
                  "{loop}{admin}\nthen run setup again.")


def _ask(question: str, default: str, interactive: bool) -> str:
    """One answer: typed, or the default (always the default without a terminal)."""
    if not interactive:
        return default
    try:
        answer = input(f"   {question}{f' [{default}]' if default else ''}: ").strip()
    except EOFError:
        answer = ""
    return answer or default


def _agree(question: str, default: bool, interactive: bool, unattended: bool) -> bool:
    """A yes/no; without a terminal (``--yes``) the answer is ``unattended``."""
    if not interactive:
        return unattended
    try:
        answer = input(f"   {question} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
    except EOFError:
        answer = ""
    return default if not answer else answer in ("y", "yes")
