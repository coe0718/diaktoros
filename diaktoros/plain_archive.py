"""``git archive`` of a tree with every file exactly as committed (#2876).

``git archive`` applies ``.gitattributes`` read from the tree it archives: ``eol=crlf`` rewrites
line endings, ``ident`` and ``export-subst`` expand keywords, ``working-tree-encoding``
re-encodes, a configured ``filter`` runs, and ``export-ignore`` leaves files out. An export that
verifies each file against its blob id (``trusted_fetch._extract``) then refuses the tree, or has
to work the change back out (#2873).

Here the repository is ours, so git is told not to: ``$GIT_DIR/info/attributes`` outranks every
``.gitattributes`` in the tree, and one line there turns each of those attributes off for every
path. The file exists only while the archive is made, so no other command in the repository
(a merge reads attributes too) sees it.

This asks git for the plain tree; it does not make the result trusted. The caller still verifies
every member against the tree's blob ids.
"""
from __future__ import annotations

# Unsetting an attribute here wins over setting it in the tree. ``*`` matches every path
# component, directories included, which is what un-ignores a directory given ``export-ignore``.
# ``-text`` is what stops line-ending conversion, ``eol=crlf`` included: with ``text`` unset,
# ``eol`` has nothing to act on. tests/test_plain_archive.py drops each word in turn.
OVERRIDE = "* -text -ident -export-subst -export-ignore -working-tree-encoding -filter\n"


def tar(git, tree: str, prefix: str) -> tuple[int, bytes]:
    """(exit status, tar bytes) for ``tree`` in ``git``'s bare repository, attributes off.

    ``git`` is ``safe_push._Isolated``: its repository is private to one operation."""
    info = git.bare / "info"
    info.mkdir(exist_ok=True)
    override = info / "attributes"
    override.write_text(OVERRIDE)
    try:
        return git.run_rc("--git-dir", str(git.bare), "archive", "--format=tar",
                          f"--prefix={prefix}", tree)
    finally:
        override.unlink(missing_ok=True)
