"""A dependency cache's generations: how a full one is replaced while turns still read it.

**A generation keeps its path for life.** A turn is handed that path at its prefetch and mounts it
later, when its sandbox starts. Another turn may start a new generation in between: renaming the
old one, or reusing its path, would mount the other head's packages (#3349 review, #3358). So each
generation is a directory of its own, ``<name>-<number>``, and the highest number is the one in
use. An older one is deleted once no turn holds it (``common.hold``).

Everything here runs under the repository's fetch lock (``common.FETCH_LOCK``).
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import time

from . import common


@dataclass(frozen=True)
class Generations:
    """One ecosystem's caches under a repository's deps directory. An earlier version of
    Diaktoros gave them other names, older than any number: ``before`` is the one that was in use,
    and still is until a newer one is made; ``retired`` matches those already replaced, which are
    never used again."""
    name: str
    before: str | None = None
    retired: str | None = None

    def _age(self, path: Path) -> tuple[int, int] | None:
        """What to sort a generation by; None for anything else."""
        if path.is_symlink() or not path.is_dir():
            return None
        if numbered := re.fullmatch(re.escape(self.name) + r"-([0-9]{1,30})", path.name):
            return 2, int(numbered[1])
        if path.name == self.before:
            return 1, 0
        return (0, 0) if self.retired and re.fullmatch(self.retired, path.name) else None

    def all(self, parent: Path) -> list[Path]:
        """Every generation there is, the newest last."""
        aged = [(age, path) for path in parent.iterdir() if (age := self._age(path)) is not None]
        return [path for _age, path in sorted(aged)]

    def _in_use(self, parent: Path) -> Path | None:
        newest = (self.all(parent) or [None])[-1]
        return newest if newest is not None and self._age(newest)[0] > 0 else None

    def newest(self, parent: Path) -> Path:
        """The generation in use; a new one when there is none."""
        return self._in_use(parent) or self.new(parent)

    def new(self, parent: Path) -> Path:
        """An empty generation, newer than every other whatever the clock says."""
        last = [self._age(path)[1] + 1 for path in self.all(parent)[-1:]]
        made = parent / f"{self.name}-{max([time.time_ns(), *last])}"
        made.mkdir(mode=0o700)
        return made

    def drop_older(self, parent: Path) -> bool:
        """Delete every generation that is not in use and no turn holds; whether one is still
        held."""
        in_use = self._in_use(parent)
        for generation in self.all(parent):
            if generation != in_use and not common._held(generation):
                common._rmtree(generation)
        return any(generation != in_use for generation in self.all(parent))
