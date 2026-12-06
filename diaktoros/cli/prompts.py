"""The two questions a terminal command asks: an answer, and a yes or no.

Split from ``cli/setup_command.py``, which imports them under the same names (patch them there,
where ``setup`` reads them).
"""
from __future__ import annotations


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
