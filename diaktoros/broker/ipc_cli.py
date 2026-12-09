"""The broker's in-sandbox command line, ``python -m diaktoros.broker.ipc`` (moved here from
``ipc``, which keeps ``main`` as its entry point). It sends through ``ipc.request``, read
through the module so a patch there reaches it, and refuses locally what the broker would
refuse, as ``broker_client`` does: ``--kind`` and ``--must`` off a ruling (#2939), and a ruling's
terms that ``ruling_terms.check`` refuses, by that same check (#2979), and a review or ruling
whose body is blank (#2983, #2988)."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from .. import broker, ruling_terms
from . import ipc


def main() -> None:
    """Small CLI for a sandboxed Hermes terminal tool call."""
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=("review", "request_review", "push", "ruling"))
    parser.add_argument("--verdict", default="")
    parser.add_argument("--body-file")
    parser.add_argument("--manifest-file")
    parser.add_argument("--kind")                       # #2793: ruling_terms.check judges both
    parser.add_argument("--must", action="append")
    args = parser.parse_args()
    if (args.kind is not None or args.must is not None) and args.operation != "ruling":
        parser.error("--kind and --must are ruling options")
    if args.operation == "push":
        if args.body_file or not args.manifest_file:
            parser.error("push requires --manifest-file only")
        path = Path(args.manifest_file)
        if path.stat().st_size > ipc.MAX_PUSH_REQUEST:
            parser.error("manifest too large")
        result = ipc.request("push", manifest=json.loads(path.read_text()))
    else:
        if args.operation == "ruling" and (args.verdict not in ("ACCEPT", "REJECT", "RESPEC")
                                           or not args.body_file):
            parser.error("ruling requires --verdict ACCEPT|REJECT|RESPEC and --body-file")
        if args.operation == "ruling":
            try:
                ruling_terms.check(args.verdict, args.kind, args.must)
            except ValueError as refused:
                parser.error(f"{refused} (your ruling is unspent)")
        if args.manifest_file or (args.operation == "review" and not args.body_file):
            parser.error("invalid review arguments")
        if args.operation == "review" and args.verdict not in broker.REVIEW_VERDICTS:
            parser.error("review requires --verdict APPROVE|REQUEST_CHANGES (COMMENT is not a verdict)")
        body = Path(args.body_file).read_text() if args.body_file else ""
        if len(body.encode()) > ipc.MAX_BODY:
            parser.error("review body too large")
        if args.operation in ("review", "ruling") and not body.strip():   # the broker refuses
            op = args.operation                                         # both (#2983, #2988)
            parser.error(f"a {op} needs a body, and this one is blank (your {op} is unspent)")
        terms = {k: v for k, v in (("kind", args.kind), ("must", args.must)) if v is not None}
        result = ipc.request(args.operation, verdict=args.verdict, body=body, terms=terms)
    print(json.dumps(result))
    if not result["ok"]:
        raise SystemExit(1)

