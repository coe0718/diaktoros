#!/usr/bin/env python3
"""Copy a runner's apt sources, keeping only their Ubuntu entries (#2856, review of #3079).

    python3 tools/apt_sources.py APT_ETC WORK

reads APT_ETC's ``sources.list`` and the ``sources.list.d`` ``*.list`` and ``*.sources`` files, and
writes what of each is Ubuntu to ``WORK/sources.list`` (always written, perhaps empty) and
``WORK/parts/<name>`` (only a file with an Ubuntu entry left). It prints three lines for
tools/apt_install.sh:

    used: <the files apt gets, space-separated>
    left: <each file with entries left out, as "name (n of m)">
    kept: <how many entries apt gets>

An entry is Ubuntu by its URI's real host, never a substring of the URI: http(s) to
``ubuntu.com`` or a host under it, or the runner's mirror list (``mirror+file:…/apt-mirrors.txt``,
``mirror(+http(s))://`` to such a host). So ``https://example.org/ubuntu.com/noble`` is not.

- One-line files: an entry is a non-comment line; it is kept whole when it is ``deb``/``deb-src``
  and its URI, after an optional ``[options]`` block, is Ubuntu.
- deb822 ``.sources`` files: each URI of a stanza is an entry. A stanza's ``URIs:`` is rewritten
  to its Ubuntu URIs alone, every other field (``Signed-By`` with an inline key, ``Suites``, …)
  kept as written; a stanza with none left is dropped. A stanza with ``Enabled: no`` is one apt
  never reads: it is dropped and counted as no entry, like a comment.
"""
from __future__ import annotations

import pathlib
import sys
from urllib.parse import urlsplit

MIRROR_LIST = "apt-mirrors.txt"


def ubuntu_host(host: str | None) -> bool:
    host = (host or "").lower().rstrip(".")
    return host == "ubuntu.com" or host.endswith(".ubuntu.com")


def is_ubuntu(uri: str) -> bool:
    """Whether apt reaching ``uri`` reads the Ubuntu archive."""
    scheme, _, rest = uri.partition(":")
    scheme = scheme.lower()
    if scheme.startswith("mirror"):                  # mirror, mirror+file, mirror+http(s)
        inner = scheme[len("mirror"):].lstrip("+") or "http"
        if inner == "file":
            path = rest[2:] if rest.startswith("//") else rest
            return pathlib.PurePosixPath(path).name == MIRROR_LIST
        scheme = inner
    if scheme not in ("http", "https"):
        return False
    try:
        return ubuntu_host(urlsplit(f"{scheme}:{rest}").hostname)
    except ValueError:                               # a malformed host or port: not Ubuntu
        return False


def one_line(text: str) -> tuple[str, int, int]:
    """The kept lines of a one-line-style file, its entry count, and how many were kept."""
    kept, have = [], 0
    for line in text.splitlines():
        words = line.split("#", 1)[0].split()
        if not words:
            continue
        have += 1
        i = 1
        if i < len(words) and words[i].startswith("["):         # [options], spaces allowed
            while i < len(words) and not words[i].endswith("]"):
                i += 1
            i += 1
        if words[0] in ("deb", "deb-src") and i < len(words) and is_ubuntu(words[i]):
            kept.append(line)
    return "".join(f"{line}\n" for line in kept), have, len(kept)


def stanzas(text: str) -> list[list[tuple[str, list[str]]]]:
    """deb822 stanzas, each a list of (field name, its lines as written), comments left out."""
    found, fields = [], []
    for line in text.splitlines():
        if not line.strip():
            if fields:
                found.append(fields)
            fields = []
        elif line.startswith("#"):
            continue
        elif line[0] in " \t" and fields:
            fields[-1][1].append(line)                   # a folded continuation line
        else:
            fields.append((line.split(":", 1)[0].strip(), [line]))
    if fields:
        found.append(fields)
    return found


def deb822(text: str) -> tuple[str, int, int]:
    """The kept stanzas of a ``.sources`` file, its URI count, and how many URIs were kept."""
    out, have, took = [], 0, 0
    for fields in stanzas(text):
        values = {name.lower(): lines for name, lines in fields}
        enabled = " ".join(values.get("enabled", ["Enabled: yes"])).split(":", 1)[1].strip()
        if enabled.lower() == "no":
            continue
        uris_field = values.get("uris", [""])
        uris = " ".join([uris_field[0].split(":", 1)[-1], *uris_field[1:]]).split()
        ubuntu = [uri for uri in uris if is_ubuntu(uri)]
        have, took = have + len(uris), took + len(ubuntu)
        if not ubuntu:
            continue
        lines = []
        for name, written in fields:
            lines += [f"{name}: {' '.join(ubuntu)}"] if name.lower() == "uris" else written
        out.append("\n".join(lines) + "\n")
    return "\n".join(out), have, took


def main(etc: pathlib.Path, work: pathlib.Path) -> None:
    parts = work / "parts"
    parts.mkdir(parents=True, exist_ok=True)
    (work / "sources.list").write_text("")
    d = etc / "sources.list.d"
    files = [etc / "sources.list", *sorted(d.glob("*.list")), *sorted(d.glob("*.sources"))]
    used, left, kept = [], [], 0
    for path in files:
        if not path.is_file():
            continue
        filter_ = deb822 if path.suffix == ".sources" else one_line
        body, have, took = filter_(path.read_text(errors="replace"))
        if took:
            out = work / "sources.list" if path == etc / "sources.list" else parts / path.name
            out.write_text(body)
            used.append(path.name)
            kept += took
        if took < have:
            left.append(f"{path.name} ({have - took} of {have})")
    print(f"used: {' '.join(used)}")
    print(f"left: {' '.join(left)}")
    print(f"kept: {kept}")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: apt_sources.py APT_ETC WORK")
    main(pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]))
