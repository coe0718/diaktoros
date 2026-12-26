"""The lock every write of a loop's config takes (``config.push_policy_lock``).

Here and not in ``config/__init__`` only for that file's size; it is re-exported there, so
callers write ``config.push_policy_lock()``.
"""
from __future__ import annotations

import contextlib
import threading

_HOLDER: dict = {}      # the thread of this process inside ``push_policy_lock``


@contextlib.contextmanager
def push_policy_lock():
    """Serialize host CLI policy writes and a broker's final push attempt.

    Manual config edits outside this lock are not an authorization mechanism.

    It is not one a caller can take twice: a second take by the thread that holds it would wait
    for itself for ever, holding every lock taken around it (#3485 F1). That is refused at once
    as the bug it is. Code that runs under the lock uses the ``_locked`` writers.
    """
    import fcntl            # here, as it was: the module imports where there is none
    from .. import config, hostdirs
    me = threading.get_ident()
    if _HOLDER.get("thread") == me:
        raise config.ConfigError(
            "the config lock is already held by this command, which tried to take it again; "
            "nothing more was written. This is a bug in Diaktoros")
    directory = hostdirs.ensure(config.config_dir())
    with (directory / '.fixer-push-policy.lock').open('a+b') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        _HOLDER["thread"] = me
        try:
            yield
        finally:
            _HOLDER.pop("thread", None)
            fcntl.flock(stream, fcntl.LOCK_UN)
