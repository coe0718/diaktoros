"""Who made each pull request in a draft of release notes, and on what evidence (#3154).

An agent is told three ways, and the line says which: the author is one of the loop's own
accounts (its seats, its operator agents), the run ledger records that the loop's issue fixer
opened the PR, or the PR carries the ``agent-authored`` label. A bot is what GitHub marks one.

Any other author is an account, not a person: an agent working as a maintainer opens pull
requests under the maintainer's account, and nothing read here tells the two apart. So an
author who is one of the loop's maintainers (or owns the repository) is a *maintainer's
account*, said to be the maintainer or an agent working as them; any other author is an
outside contributor; no login is unattributed. Nothing is inferred from a title, a branch
name or a commit trailer.

From the ledger only counts leave: whether an issue fix opened the PR, and launched turns per
seat on it. With no ledger, or an older one, attribution rests on the author and the
agent label alone, and the gap says so (#3191).
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from . import config
from .state.ledger import read_only

IN_BATCH = 500      # PR numbers per ``IN (...)`` read
AGENT_LABEL = "agent-authored"


def attribute(loop: dict, db, entries: list, gaps: list) -> None:
    """Who made each PR, with the evidence, and the ledger's turn counts on it."""
    agents = config.seat_accounts(loop) | config.operator_agents(loop)
    maintainers = config.maintainers(loop) | {loop["repo"].split("/")[0].lower()}
    fixed, turns = _ledger(db, loop["repo"], [e["number"] for e in entries], gaps)
    for entry in entries:
        login = entry["author"].lower()
        if entry["number"] in fixed:
            who, why = "agent", "the loop's issue fixer opened it (ledger)"
        elif login and login in agents:
            who, why = "agent", "the author is one of the loop's agent accounts"
        elif AGENT_LABEL in {label.lower() for label in entry["labels"]}:
            who, why = "marked", f"the pull request is labelled {AGENT_LABEL}"
        elif entry["bot"]:
            who, why = "bot", "GitHub marks the author a bot"
        elif login in maintainers:
            who, why = "maintainer", ("the author is a maintainer's account: the maintainer, "
                                      "or an agent working as them")
        elif login:
            who, why = "outside", "the author is neither the loop's account nor a maintainer's"
        else:
            who, why = "unattributed", "no author was read"
        entry.update(who=who, why=why, turns=turns.get(entry["number"], {}))


def _ledger(db, repo: str, numbers: list, gaps: list) -> tuple[set, dict]:
    """PRs the issue fixer opened, and launched turns per seat on each PR. Counts only."""
    if not numbers:
        return set(), {}
    if db is None or not Path(db).is_file():
        gaps.append(f"no run ledger: agent work is told from the author and the `{AGENT_LABEL}` "
                    "label alone, and turn counts are missing")
        return set(), {}
    fixed, turns = set(), {}
    con = read_only(Path(db))
    try:
        for start in range(0, len(numbers), IN_BATCH):
            part = numbers[start:start + IN_BATCH]
            marks = ",".join("?" * len(part))
            try:
                fixed |= {row[0] for row in con.execute(
                    f"SELECT pr_number FROM issue_fixes WHERE repo=? AND kind='pr' AND "
                    f"pr_number IN ({marks})", (repo, *part))}
            except sqlite3.OperationalError:
                gaps.append("this ledger has no issue-fix records: a PR the issue fixer opened "
                            f"is told from its author and the `{AGENT_LABEL}` label alone")
                fixed = set()
            try:
                for pr, seat, count in con.execute(
                        f"SELECT pr, seat, COUNT(*) FROM runs WHERE repo=? AND launch_intent IS "
                        f"NOT NULL AND pr IN ({marks}) GROUP BY pr, seat", (repo, *part)):
                    turns.setdefault(pr, {})[seat] = count
            except sqlite3.OperationalError:
                gaps.append("this ledger's runs could not be read: turn counts are missing")
                turns = {}
    finally:
        con.close()
    return fixed, turns
