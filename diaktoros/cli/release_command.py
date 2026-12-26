"""``hermes dk release``: a draft of release notes from what merged since a tag (#3154).

Read-only. It prints; it does not tag, publish, comment or post, and has no flag that does.
GitHub is read as the loop's reader with GET alone, and the ledger is opened read-only.
"""
from __future__ import annotations

import argparse
import json

from .operations import _one_loop


def cmd_release(args) -> int:
    """Print the draft. Exit 2 when the loop can't be decided or ``--since`` names no tag."""
    from .. import (gh, release_notes, release_notes_public, release_notes_site, release_notes_text,
                    run_supervisor, selftest)
    loop = _one_loop(args)
    if loop is None:
        return 2
    reader = loop.get("read_token")

    def get(path: str):
        return gh.fetch(loop, path, login=reader)        # GET: ``fetch``'s default method

    redact = selftest.redactor_for(loop)
    try:
        data = release_notes.collect(loop, run_supervisor.production_ledger(), args.since,
                                     args.to, get, redact)
    except release_notes.UnknownTag as exc:
        print(redact(str(exc)))
        return 2
    if args.format == "json":
        print(json.dumps(data, indent=2, sort_keys=True))
    elif args.announce:
        print(release_notes_text.announce(data), end="")
    elif args.format == "site":
        def read(path: str):
            found, error = get(path)
            return found, redact(error)
        print(json.dumps(release_notes_site.site(data, read, args.site_cards), indent=2,
                         ensure_ascii=False))
    elif args.format == "release":
        print(release_notes_public.release(data), end="")
    else:
        print(release_notes_text.markdown(data), end="")
    return 0


def _cards(text: str) -> int:
    if text not in ("0", "1", "2", "3", "4"):
        raise argparse.ArgumentTypeError(f"{text!r} is not a number of cards from 0 to 4")
    return int(text)


def add_release(sub) -> None:  # noqa: ANN001
    """The ``release`` subcommand's parser, registered by ``cli.register_cli`` (#3154)."""
    release = sub.add_parser("release", help="A draft of release notes from the pull requests "
                                             "merged since a tag, with who made them and what "
                                             "could not be read (read-only: nothing is tagged "
                                             "or published)")
    release.add_argument("--loop", help="loop id (default: the only configured loop)")
    release.add_argument("--since", required=True, metavar="TAG",
                         help="the last release's tag, such as v0.7.0")
    release.add_argument("--to", metavar="REF",
                         help="where the notes end: a branch, tag or commit (default: the "
                              "default branch's head)")
    release.add_argument("--format", choices=("markdown", "release", "site", "json"),
                         default="markdown",
                         help="markdown: the whole changelog to edit; release: the same for a "
                              "release page, each kind folded; site: the website's \"New in\" section, "
                              "to edit and commit as docs/site/release.json; json: for tools "
                              "(default markdown)")
    release.add_argument("--site-cards", type=_cards, default=4, metavar="N",
                         help="with --format site: how many highlights with a `Release note:` "
                              "line get a card, at most 4 (default 4)")
    release.add_argument("--announce", action="store_true",
                         help="print a few lines for an announcement instead, from the same counts")
    release.set_defaults(func=cmd_release)
