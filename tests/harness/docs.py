"""Every command the docs print, parsed by the CLI that prints it.

A documented invocation the parser rejects is worse than no documentation at all: the operator
copies it, gets an argparse usage error, and concludes the loop is broken. Two such lines reached
``main`` — ``pause --loop name`` and ``cleanup --loop name --sweep --dry-run``, both written when
the verbs were different — and nothing could have caught them, because no test read the prose.

Hermes hands the plugin's ``register_cli`` a ``setup(parser)`` closure for its subcommands, so a
recorder object can capture that closure and this group can build the real parser itself, with no
gateway and no network. Every ``hermes dk …`` line inside a fenced code block in
``README.md``, ``docs/*.md``, ``skill/SKILL.md`` and ``plugin.yaml`` is then tokenised
(placeholders normalised, ``#`` comments dropped) and parsed. ``python -m diaktoros.<module>``
and ``scripts/<name>.py`` references must exist, with the generated watchdog shim as the one
exception — and it is named by the CLI rather than hard-coded here.

The other direction too (#262): every ``docs/<file>.md#<anchor>`` the code, scripts, skill or
manifest points a reader at must name a file that exists and a heading in it. A docs rewrite once
deleted a section an error message linked to, and CI stayed green.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import pathlib
import re
import shlex

from .fixture import *  # noqa: F403 - the shared harness namespace

DOCS = ("README.md", "skill/SKILL.md", "plugin.yaml")


def _real_parser() -> argparse.ArgumentParser:
    """The parser ``hermes dk`` actually builds, captured from the CLI itself."""
    from diaktoros import cli

    captured: dict = {}

    class _Recorder:
        """Catches the ``setup`` callable whatever method the CLI context is asked for."""

        def __getattr__(self, name):  # noqa: ANN001
            def call(*args, **kwargs):
                for value in list(args) + list(kwargs.values()):
                    if callable(value) and getattr(value, "__name__", "") == "setup":
                        captured["setup"] = value
                return None
            return call

    cli.register_cli(_Recorder(), {})
    parser = argparse.ArgumentParser(prog="hermes dk")
    if "setup" in captured:
        captured["setup"](parser)
    return parser


def _doc_files() -> list[pathlib.Path]:
    files = [ROOT / name for name in DOCS]
    files += sorted((ROOT / "docs").glob("*.md"))
    return [path for path in files if path.is_file()]


# Where a reader is sent to the docs from outside them: error messages, help, the skill.
# diaktoros/**: a package's files too (#676: config is diaktoros/config/).
LINK_SOURCES = ("diaktoros/**/*.py", "scripts/*.py", "__init__.py", "skill/SKILL.md", "plugin.yaml")
_DOC_LINK = re.compile(r"\bdocs/([\w-]+\.md)(?:#([\w-]+))?")


_MODULE_REF = re.compile(r"python\s+(?:-P\s+)?-m\s+diaktoros\.(\w+)")


def _modules(text: str) -> list[str]:
    """The ``diaktoros.<module>`` a doc runs with ``python -m``, with or without ``-P`` (#1386).

    The skill tells the seat ``python -P -m diaktoros.broker_client``; a pattern that skips the
    flag silently stops checking every one of those lines."""
    return sorted(set(_MODULE_REF.findall(text)))


def _slug(heading: str) -> str:
    """GitHub's anchor for a heading: lowercase, punctuation dropped, each space a hyphen."""
    return re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")


def _anchors(path: pathlib.Path) -> set[str]:
    """Every heading anchor in a Markdown file, with GitHub's -1, -2 suffixes for repeats."""
    seen: dict[str, int] = {}
    fenced = False
    for line in path.read_text().splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        match = None if fenced else re.match(r"#{1,6}\s+(.+?)\s*#*\s*$", line)
        if match:
            slug = _slug(match.group(1))
            count = seen.get(slug, 0)
            seen[slug] = count + 1
            if count:
                seen[f"{slug}-{count}"] = 1
    return set(seen)


def _link_problem(target: str, anchor: str | None) -> str | None:
    path = ROOT / "docs" / target
    if not path.is_file():
        return "no such file"
    if anchor and anchor not in _anchors(path):
        return f"no heading #{anchor}"
    return None


def _without_output(text: str) -> str:
    """``text`` with each line of a ```` ```text ```` fence blanked: that fence is sample output
    a command printed, such as the README's ``try`` run, not commands to run (#3255). Line
    numbers are kept, and a fence with no language or another one is read as before."""
    lines, in_output, in_fence = text.splitlines(), False, False
    for index, line in enumerate(lines):
        if line.strip().startswith("```"):
            in_output = not in_fence and line.strip()[3:].strip() == "text"
            in_fence = not in_fence
        elif in_output:
            lines[index] = ""
    return "\n".join(lines)


def _invocations(path: pathlib.Path):
    """``(line number, command)`` for each fenced-block invocation, continuations joined."""
    lines = _without_output(path.read_text()).splitlines()
    in_fence = False
    for index, line in enumerate(lines):
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence or "hermes dk" not in line:
            continue
        start = line.index("hermes dk")
        if line[:start].strip() == "usage:":    # a generated usage line (tests/commands_doc.py)
            continue
        command = line[start:]
        # Inside sample output a command is often quoted inline: `hermes dk …` — prose
        # follows the closing backtick, and it is not part of the command.
        if line[:start].endswith("`"):
            command = command.split("`", 1)[0]
        following = index
        while command.rstrip().endswith("\\") and following + 1 < len(lines):
            following += 1
            command = command.rstrip()[:-1] + " " + lines[following].strip()
        yield index + 1, command.strip()


def _argv(command: str) -> list[str] | None:
    """The argv a documented command asks for, or ``None`` when the line is prose, not a command.

    ``<placeholders>`` become a token so the parser sees a value, and ``shlex`` with comments on
    drops a trailing ``# …`` note the way a shell would. An elision (``…``) or a bare ``--help``
    is not a command and is skipped.
    """
    tail = re.sub(r"^hermes\s+(?:dk|diaktoros|review-loop)\s*", "", command)
    if not tail:
        return None
    try:
        tokens = shlex.split(re.sub(r"<[^>]*>", "VALUE", tail), comments=True)
    except ValueError:                      # an unbalanced quote in prose
        return None
    if not tokens or tokens[0].startswith("-") or "..." in tokens:
        return None
    # A shell redirect or pipe ends the command (`--json > stats.json`, #2253).
    ends = [i for i, token in enumerate(tokens) if token in (">", ">>", "|", "&&", ";")]
    return tokens[:ends[0]] if ends else tokens


def _rejects(parser: argparse.ArgumentParser, tokens: list[str], depth: int = 0) -> str | None:
    """``None`` when the parser accepts this argv, else argparse's own error line.

    A documented ``--pr N`` is a placeholder for a number, so an "invalid int value" is retried
    once with a real integer: the check is about the command's shape, not its sample data.
    """
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            parser.parse_args(tokens)
        return None
    except SystemExit:
        message = err.getvalue().strip().splitlines()[-1]
    placeholder = re.search(r"invalid int value: '([^']*)'", message)
    if placeholder and depth < 5:
        return _rejects(parser, [str(1) if t == placeholder.group(1) else t for t in tokens],
                        depth + 1)
    return message


def group_docs() -> None:
    """The commands we print are commands the CLI accepts, and the references we make exist."""
    section("docs — the invocations we print, parsed by the CLI that prints them")

    parser = _real_parser()
    # First the checker itself. A sweep that cannot fail proves nothing, so this pins both
    # directions: it must reject the exact shape that reached main, and accept the real fix.
    check("the CLI's own subcommands were captured (its `list` verb parses)",
          _rejects(parser, ["list"]), None)
    check("the checker rejects a command the parser has no verb for",
          _rejects(parser, ["pause", "--loop", "widgets"]) is not None, True)
    check("  and accepts the one that replaced it",
          _rejects(parser, ["arm", "--loop", "widgets", "--pause"]), None)
    usage = TMP / "usage-sample.md"
    usage.write_text("```\nusage: hermes dk try --repo REPO --pr PR [options]\n```\n")
    check("a generated usage line is not read as an invocation", list(_invocations(usage)), [])

    # A command quoted inline in sample output ends at its closing backtick: the prose after it is
    # not arguments, and a bad command quoted that way must still be caught.
    sample = TMP / "inline-sample.md"
    sample.write_text("```\n  next: run `hermes dk arm --loop widgets --pause` — then wait\n"
                      "  next: run `hermes dk pause --loop widgets` — then wait\n```\n")
    inline = [_argv(command) for _, command in _invocations(sample)]
    output = TMP / "output-sample.md"
    output.write_text("```text\nhermes dk try: one reviewer turn on owner/name#7.\n```\n"
                      "```\nhermes dk try: --repo owner/name --pr 7\n```\n")
    found = list(_invocations(output))
    check("a ```text fence is sample output: its lines are not read as commands",
          [number for number, _ in found], [5])
    check("  but the same typo in any other fence is still rejected",
          _rejects(parser, _argv(found[0][1])) is not None, True)
    check("an inline-quoted command stops at its closing backtick",
          inline[0], ["arm", "--loop", "widgets", "--pause"])
    check("  and a bad one quoted that way is still rejected",
          _rejects(parser, inline[1]) is not None, True)

    check("the module extractor sees a plain `python -m diaktoros.x` invocation",
          _modules("run python -m diaktoros.run_supervisor now"), ["run_supervisor"])
    check("  and one with -P, so a nonexistent module there is still checked",
          _modules("python -P -m diaktoros.no_such_module push"), ["no_such_module"])
    check("  and does not pick up another package's module",
          _modules("python -P -m other.thing; python -m diaktoros"), [])

    found: list[tuple[pathlib.Path, int, list[str]]] = []
    for path in _doc_files():
        for line, command in _invocations(path):
            tokens = _argv(command)
            if tokens is not None:
                found.append((path.relative_to(ROOT), line, tokens))
    # An extractor that silently matches nothing would make every check below vacuous.
    check("the docs still contain invocations to check", len(found) > 50, True)

    for rel, line, tokens in found:
        check(f"{rel}:{line} parses — {' '.join(tokens)[:52]}", _rejects(parser, tokens), None)

    from diaktoros import cli as cli_module

    for path in _doc_files():
        text = path.read_text()
        for module in _modules(text):
            check(f"{path.relative_to(ROOT)}: diaktoros/{module}.py exists",
                  (ROOT / "diaktoros" / f"{module}.py").is_file()
                  or (ROOT / "diaktoros" / module / "__main__.py").is_file(), True)  # a package
        for script in sorted(set(re.findall(r"(?:scripts/|\$HERMES_HOME/scripts/)([\w-]+\.py)",
                                           text))):
            check(f"{path.relative_to(ROOT)}: scripts/{script} exists",
                  (ROOT / "scripts" / script).is_file() or script == cli_module.SHIM_NAME, True)


    # Links into the docs from outside them (#262). First the checker: GitHub's slug rule, and a
    # dead anchor and a missing file both caught — a sweep that cannot fail proves nothing.
    check("a heading's anchor follows GitHub's slug rule",
          _slug("The loop stops with `RealHomeError` — or not?"),
          "the-loop-stops-with-realhomeerror--or-not")
    sample = TMP / "anchor-sample.md"
    sample.write_text("# Title\n## Retry\n```\n# not a heading\n```\n## Retry\n")
    check("  repeats get -1 and fenced lines are not headings",
          _anchors(sample), {"title", "retry", "retry-1"})
    check("a link to a deleted section is caught",
          _link_problem("operations.md", "no-such-section"), "no heading #no-such-section")
    check("  and a link to a missing file", _link_problem("gone.md", None), "no such file")

    links: set[tuple[str, str, str | None]] = set()
    for pattern in LINK_SOURCES:
        for path in sorted(ROOT.glob(pattern)):
            for target, anchor in _DOC_LINK.findall(path.read_text()):
                links.add((str(path.relative_to(ROOT)), target, anchor or None))
    check("the code still links into the docs", any(a for _, _, a in links), True)
    for rel, target, anchor in sorted(links, key=lambda link: (link[0], link[1], link[2] or "")):
        shown = f"docs/{target}" + (f"#{anchor}" if anchor else "")
        check(f"{rel} → {shown} resolves", _link_problem(target, anchor), None)


GROUPS = {
    "docs": group_docs,
}
