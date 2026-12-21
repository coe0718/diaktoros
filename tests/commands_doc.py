#!/usr/bin/env python3
"""The generated parts of docs/commands.md, from the real ``hermes dk`` parser.

Each command's section in docs/commands.md holds two generated blocks, each between markers:

    <!-- usage:init -->
    ...the command's one-line purpose (its parser ``help``) and its usage line...
    <!-- /usage -->

    <!-- flags:init -->
    ...a table of its flags...
    <!-- /flags -->

The usage line names what the command requires (positionals, required flags, a required choice
of flags) and ends ``[options]`` when it takes others; the table lists every flag. Everything
outside the markers is written by hand. ``python3 tests/commands_doc.py --write`` regenerates the
blocks after the parser changes; ``tests/test_commands_doc.py`` fails when a block is stale or a
command has no section, so the reference cannot drift from the CLI.
"""
from __future__ import annotations

import argparse
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "commands.md"
MARKER = re.compile(r"<!-- flags:(?P<verb>[a-z-]+) -->\n.*?<!-- /flags -->", re.S)
USAGE = re.compile(r"<!-- usage:(?P<verb>[a-z-]+) -->\n.*?<!-- /usage -->", re.S)


def parser() -> argparse.ArgumentParser:
    sys.path.insert(0, str(ROOT))
    sys.path.insert(0, str(ROOT / "tests"))
    from harness.fixture import FakeCtx
    from diaktoros import cli
    ctx = FakeCtx()
    # No settings form: every default shown is the schema's, the one a fresh install starts from.
    cli.register_cli(ctx, settings={})
    root = argparse.ArgumentParser(prog="hermes dk")
    ctx.setup(root)
    return root


def _subparsers(root: argparse.ArgumentParser) -> argparse._SubParsersAction:
    return next(a for a in root._actions if isinstance(a, argparse._SubParsersAction))


def verbs(root: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    return dict(_subparsers(root).choices)


def purposes(root: argparse.ArgumentParser) -> dict[str, str]:
    """Each command's one-line ``help``, as ``hermes dk --help`` lists it."""
    return {a.dest: a.help or "" for a in _subparsers(root)._choices_actions}


def usage(verb: str, sub: argparse.ArgumentParser, purpose: str) -> str:
    """The purpose as a sentence, then the usage line: what is required, then ``[options]``."""
    needed = [a for a in sub._actions if not isinstance(a, argparse._HelpAction)
              and (a.required or not a.option_strings)]
    groups = [g for g in sub._mutually_exclusive_groups if g.required]
    for group in groups:
        needed += [a for a in group._group_actions if a not in needed]
    formatter = argparse.HelpFormatter(f"hermes dk {verb}", width=10_000)
    formatter.add_usage(None, needed, groups, prefix="usage: ")
    line = formatter.format_help().strip()
    if any(a.option_strings and a not in needed and not isinstance(a, argparse._HelpAction)
           for a in sub._actions):
        line += " [options]"
    text = " ".join(purpose.split())
    if text and text[-1] not in ".?!":
        text += "."
    return f"{text}\n\n```\n{line}\n```"


def _cell(text: str) -> str:
    return " ".join(str(text).split()).replace("|", "\\|")


def table(sub: argparse.ArgumentParser) -> str:
    rows = ["| flag | value | default | what it does |", "| --- | --- | --- | --- |"]
    groups = {id(a): g for g in sub._mutually_exclusive_groups for a in g._group_actions}
    for action in sub._actions:
        if isinstance(action, argparse._HelpAction) or not action.option_strings:
            continue
        flag = ", ".join(f"`{s}`" for s in action.option_strings)
        if action.nargs == 0:
            value = ""
        elif action.choices:
            value = " \\| ".join(f"`{c}`" for c in action.choices)
        else:
            value = f"`{(action.metavar or action.dest).upper()}`"
        if isinstance(action, argparse._AppendAction):
            value += " (repeatable)"
        default = action.default
        if action.required:
            shown = "**required**"
        elif default in (None, False, "", []) or action.nargs == 0:
            shown = ""
        else:
            shown = f"`{default}`"
        what = action.help or ""
        if id(action) in groups:
            what += (" " if what else "") + "(one of " + ", ".join(
                f"`{a.option_strings[0]}`" for a in groups[id(action)]._group_actions) + ")"
        rows.append(f"| {flag} | {value} | {shown} | {_cell(what)} |")
    if len(rows) == 2:
        return "No flags."
    return "\n".join(rows)


def render(text: str, root: argparse.ArgumentParser) -> str:
    subs, said = verbs(root), purposes(root)

    def known(verb: str, what: str) -> str:
        if verb not in subs:
            raise SystemExit(f"docs/commands.md has a {what} for unknown command {verb!r}")
        return verb

    def flags(match: re.Match) -> str:
        verb = known(match["verb"], "table")
        return f"<!-- flags:{verb} -->\n{table(subs[verb])}\n<!-- /flags -->"

    def used(match: re.Match) -> str:
        verb = known(match["verb"], "usage line")
        return f"<!-- usage:{verb} -->\n{usage(verb, subs[verb], said[verb])}\n<!-- /usage -->"
    return USAGE.sub(used, MARKER.sub(flags, text))


def missing(text: str, root: argparse.ArgumentParser) -> list[str]:
    """Commands without both blocks, as ``verb`` (no table) or ``verb (usage)``."""
    tables = {m["verb"] for m in MARKER.finditer(text)}
    lines = {m["verb"] for m in USAGE.finditer(text)}
    return sorted([v for v in verbs(root) if v not in tables]
                  + [f"{v} (usage)" for v in verbs(root) if v not in lines])


def main() -> int:
    write = "--write" in sys.argv[1:]
    root = parser()
    text = DOC.read_text()
    fresh = render(text, root)
    gaps = missing(text, root)
    if gaps:
        print("docs/commands.md has no flags or usage marker for: " + ", ".join(gaps))
    if write:
        DOC.write_text(fresh)
        print("docs/commands.md usage lines and tables regenerated")
        return 1 if gaps else 0
    if fresh != text:
        print("docs/commands.md usage lines or flag tables are stale: run "
              "`python3 tests/commands_doc.py --write`")
        return 1
    return 1 if gaps else 0


if __name__ == "__main__":
    raise SystemExit(main())
