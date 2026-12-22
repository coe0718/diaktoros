#!/usr/bin/env python3
"""The generated ``config_schema:`` block of plugin.yaml, from ``SETTINGS_SCHEMA`` (#3311).

``SETTINGS_SCHEMA`` in ``diaktoros/config/settings_form.py`` is the one definition of the plugin
settings form: the CLI and Desktop read it, and Hermes renders the form from the block this
writes into plugin.yaml. Everything else in the manifest (name, version, description, the comment
above the block) is written by hand and left as it is.

    python3 tests/plugin_schema.py            # exit 1 when the checked-in block is stale
    python3 tests/plugin_schema.py --write    # regenerate it

Each entry is written in the schema's key order as ``label``, ``type``, ``default`` and
``description``. Strings are JSON-quoted (a JSON string is a valid YAML double-quoted scalar),
booleans are ``true``/``false`` and integers are bare. A field property or type this does not
know is refused, never dropped. Development-time only: the plugin never rewrites its manifest,
and nothing here needs a YAML parser. ``tests/test_plugin_schema.py`` runs the check.
"""
from __future__ import annotations

import json
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "plugin.yaml"
HEAD = "config_schema:\n"
PROPERTIES = ("label", "type", "default", "description")
TYPES = {"str": str, "int": int, "bool": bool}


class SchemaError(ValueError):
    """A schema entry the generator cannot write without losing something."""


def _scalar(value) -> str:
    """One YAML scalar: a bool as true/false, an int bare, a string JSON-quoted."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    raise SchemaError(f"cannot write a {type(value).__name__} value: {value!r}")


def render_block(schema: dict) -> str:
    """The ``config_schema:`` block for ``schema``; raises SchemaError on what it cannot write."""
    lines = [HEAD.rstrip("\n")]
    for key, spec in schema.items():
        if not re.fullmatch(r"[a-z][a-z0-9_]*", key):
            raise SchemaError(f"{key!r}: not a plain lowercase key")
        extra = sorted(set(spec) - set(PROPERTIES))
        missing = [name for name in PROPERTIES if name not in spec]
        if extra or missing:
            raise SchemaError(f"{key}: unhandled properties {extra}, missing {missing}")
        kind = TYPES.get(spec["type"])
        if kind is None:
            raise SchemaError(f"{key}: unhandled type {spec['type']!r}")
        if type(spec["default"]) is not kind:
            raise SchemaError(f"{key}: default {spec['default']!r} is not a {spec['type']}")
        if not isinstance(spec["label"], str) or not isinstance(spec["description"], str):
            raise SchemaError(f"{key}: label and description must be strings")
        lines += [f"  {key}:",
                  f"    label: {_scalar(spec['label'])}",
                  f"    type: {spec['type']}",
                  f"    default: {_scalar(spec['default'])}",
                  f"    description: {_scalar(spec['description'])}"]
    return "\n".join(lines) + "\n"


def block_span(text: str) -> tuple[int, int]:
    """Where the one top-level ``config_schema:`` block sits in ``text``, as (start, end).

    The block is its head line and every following line that is indented, blank or a comment,
    up to the next top-level key or the end of the file. A last line without a final newline is
    still a line of the block (#3328 F1: it used to survive after the generated block, where a
    YAML reader took it over the generated value). Top-level blank and comment lines at the
    block's end, at the end of the file too, belong to what follows and stay outside it.
    """
    lines = text.splitlines(keepends=True)
    heads = [i for i, line in enumerate(lines) if line in (HEAD, HEAD.rstrip("\n"))]
    if len(heads) != 1:
        raise SchemaError(f"plugin.yaml needs exactly one top-level config_schema: block "
                          f"(found {len(heads)})")
    first = end = heads[0] + 1
    while end < len(lines) and (lines[end].strip() == "" or lines[end][0] in " #"):
        end += 1
    while end > first and (lines[end - 1].strip() == "" or lines[end - 1].startswith("#")):
        end -= 1
    start = sum(len(line) for line in lines[:heads[0]])
    return start, start + sum(len(line) for line in lines[heads[0]:end])


def render(text: str, schema: dict) -> str:
    """``text`` (the manifest) with its config_schema block replaced by the generated one."""
    start, end = block_span(text)
    return text[:start] + render_block(schema) + text[end:]


def schema() -> dict:
    sys.path.insert(0, str(ROOT))
    from diaktoros.config import settings_form
    return settings_form.SETTINGS_SCHEMA


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    text = MANIFEST.read_text()
    try:
        fresh = render(text, schema())
    except SchemaError as exc:
        print(f"plugin.yaml config_schema not generated: {exc}")
        return 1
    if "--write" in argv:
        if fresh != text:
            MANIFEST.write_text(fresh)
        print("plugin.yaml config_schema regenerated")
        return 0
    if fresh != text:
        print("plugin.yaml config_schema is stale or edited by hand: change SETTINGS_SCHEMA in "
              "diaktoros/config/settings_form.py, then run `python3 tests/plugin_schema.py --write`")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
