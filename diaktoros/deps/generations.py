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
    """One ecosystem's caches under a repository's deps directory. ``before`` matches the names an
    earlier version of Diaktoros gave them, the oldest first: all older than a numbered one."""
    name: str
    before: tuple[str, ...] = ()

    def _age(self, path: Path) -> tuple[int, int] | None:
        """What to sort a generation by; None for anything else."""
        if path.is_symlink() or not path.is_dir():
            return None
        if numbered := re.fullmatch(re.escape(self.name) + r"-([0-9]{1,30})", path.name):
            return len(self.before), int(numbered[1])
        return next(((place, 0) for place, name in enumerate(self.before)
                     if re.fullmatch(name, path.name)), None)

    def all(self, parent: Path) -> list[Path]:
        """Every generation there is, the newest last."""
        aged = [(age, path) for path in parent.iterdir() if (age := self._age(path)) is not None]
        return [path for _age, path in sorted(aged)]

    def newest(self, parent: Path) -> Path:
        """The generation in use; a new one when there is none."""
        return (self.all(parent) or [None])[-1] or self.new(parent)

    def new(self, parent: Path) -> Path:
        """An empty generation, newer than every other whatever the clock says."""
        last = [self._age(path)[1] + 1 for path in self.all(parent)[-1:]]
        made = parent / f"{self.name}-{max([time.time_ns(), *last])}"
        made.mkdir(mode=0o700)
        return made

    def drop_older(self, parent: Path) -> bool:
        """Delete every generation but the newest that no turn holds; whether one is still held."""
        for generation in self.all(parent)[:-1]:
            if not common._held(generation):
                common._rmtree(generation)
        return len(self.all(parent)) > 1
