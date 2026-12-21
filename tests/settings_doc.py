#!/usr/bin/env python3
"""The settings-form index in docs/settings.md, generated from the form and the loop reader (#3255).

``docs/settings.md`` holds one table between two markers:

    <!-- form-fields -->
    ...generated...
    <!-- /form-fields -->

One row per field of the plugin settings form (``SETTINGS_SCHEMA``, which mirrors
``plugin.yaml``): its name, the label the form shows, its type and fresh default, and the loop-file
key it writes, as ``hermes dk show`` reads it (``diaktoros/show.py``). The key links to the
section of docs/configuration.md that documents it, the one reference for what each setting does.
Everything outside the markers is written by hand. ``python3 tests/settings_doc.py --write``
regenerates the table after the form changes; ``tests/test_settings_doc.py`` fails when it is
stale or a field belongs to no section, so the index cannot drift from the code.
"""
from __future__ import annotations

import json
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "settings.md"
MARKER = re.compile(r"<!-- form-fields -->\n.*?<!-- /form-fields -->", re.S)

# The fresh loop ``show`` reads the keys from: only what ``init`` requires.
FRESH = {"repo": "owner/name", "fixers": ["fixer"], "reviewers": ["reviewer"],
         "read_token": "reader",
         "seats": {"reviewer": {"route": "name-review", "profile": "reviewer", "login": "reviewer"},
                   "fixer": {"route": "name-fix", "profile": "fixer", "login": "fixer"}},
         "tokens": {"fixer": "/keys/fixer", "reviewer": "/keys/reviewer", "reader": "/keys/reader"}}

CONFIG = ROOT / "docs" / "configuration.md"


def _sections() -> list[tuple[str, str]]:
    """``(anchor, text)`` for each ``##`` section of docs/configuration.md, GitHub's slugs."""
    text = CONFIG.read_text()
    heads = list(re.finditer(r"(?m)^## (.+)$", text))
    out = []
    for i, head in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
        slug = re.sub(r"[^\w\- ]", "", head[1].strip().lower()).replace(" ", "-")
        out.append((slug, text[head.start():end]))
    return out


def section(path: str, sections: list[tuple[str, str]] | None = None) -> str:
    """The configuration.md section with a table row or bullet for the key ("" when none has).

    A key is found under its own name, or as ``seats.<seat>.<key>`` for a seat's setting."""
    names = [f"`{path}`"]
    if path.startswith("seats."):
        names.append(f"`seats.<seat>.{path.rsplit('.', 1)[-1]}`")
    if sections is None:
        sections = _sections()
    for anchor, text in sections:
        # A table row's first cell, a bullet's lead (`- `shadow.every`: ...`) or a bold lead.
        for lead in re.findall(r"(?m)^(?:\|([^|\n]*)\||- ([^:\n]*):|\*\*([^*\n]*)\*\*)", text):
            if any(name in cell for cell in lead for name in names):
                return anchor
    for anchor, text in sections:                  # else the first section that names it at all
        if any(name in text for name in names):
            return anchor
    return ""


def fields() -> list[dict]:
    """One row per settings-form field, in the form's order, with the loop key it writes."""
    sys.path.insert(0, str(ROOT))
    from diaktoros import config, show
    from diaktoros.config import settings_form
    loop = config.normalize(json.loads(json.dumps(FRESH)))
    paths = {row.name: ".".join(str(p) for p in row.path) for row in show._rows(loop) if row.schema}
    sections = _sections()
    return [{"name": name, "label": spec["label"], "type": spec["type"],
             "default": spec["default"], "path": paths.get(name, ""),
             "section": section(paths.get(name, ""), sections)}
            for name, spec in settings_form.SETTINGS_SCHEMA.items()]


def _cell(text: object) -> str:
    return " ".join(str(text).split()).replace("|", "\\|")


def table(rows: list[dict]) -> str:
    lines = ["| field | the form shows | type | fresh default | writes |",
             "| --- | --- | --- | --- | --- |"]
    for row in rows:
        default = "blank" if row["default"] in ("", None) else f"`{json.dumps(row['default'])}`" \
            if not isinstance(row["default"], str) else f"`{row['default']}`"
        where = (f"[`{row['path']}`](configuration.md#{row['section']})" if row["section"]
                 else f"`{row['path']}`")
        lines.append(f"| `{row['name']}` | {_cell(row['label'])} | {row['type']} | {default} | "
                     f"{where} |")
    return "\n".join(lines)


def render(text: str, rows: list[dict]) -> str:
    return MARKER.sub(lambda _m: f"<!-- form-fields -->\n{table(rows)}\n<!-- /form-fields -->", text)


def problems(text: str, rows: list[dict]) -> list[str]:
    out = [] if MARKER.search(text) else ["no <!-- form-fields --> table"]
    out += [f"field {row['name']} names no loop key" for row in rows if not row["path"]]
    out += [f"field {row['name']}: no table row in docs/configuration.md documents {row['path']}"
            for row in rows if row["path"] and not row["section"]]
    return out


def main() -> int:
    write = "--write" in sys.argv[1:]
    rows = fields()
    text = DOC.read_text()
    fresh = render(text, rows)
    gaps = problems(text, rows)
    for gap in gaps:
        print(f"docs/settings.md: {gap}")
    if write:
        DOC.write_text(fresh)
        print("docs/settings.md form-field table regenerated")
        return 1 if gaps else 0
    if fresh != text:
        print("docs/settings.md form-field table is stale: run `python3 tests/settings_doc.py --write`")
        return 1
    return 1 if gaps else 0


if __name__ == "__main__":
    raise SystemExit(main())
