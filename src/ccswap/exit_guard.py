"""Let a quitting app abandon background reads without cutting a login renewal short.

The TUI's usage refreshes are mostly reads, so quitting need not wait for
them. But a pass can also renew a token. Once a refresh POST has spent the
old refresh token, the successor must be saved, or the account is signed
out. :class:`ExitGuard` tracks the threads that must finish anyway.

A thread opts in with :meth:`ExitGuard.abandonable` (a daemon thread only).
Code that must not be interrupted reports itself:

* :func:`pin` -- before a token POST. Its successor is persisted later by the
  caller, at a point this module cannot see, so the thread then counts until
  its abandonable scope ends.
* :func:`critical` / :func:`must_finish` -- around a self-contained span.

Once :meth:`ExitGuard.begin_exit` has run, an abandonable thread that reaches
either one raises :class:`ExitInProgress` instead of starting, so nothing new
is spent and the locks it holds unwind, and :meth:`ExitGuard.wait` waits only
for threads already counted. Outside an abandonable thread (the CLI, switch
actions, the auto engine) every call here is a no-op: those threads are
joined at exit as before.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from functools import wraps
from typing import Callable, Iterator, TypeVar

F = TypeVar("F", bound=Callable)

_local = threading.local()


class ExitInProgress(BaseException):
    """The app is exiting: work that must finish once begun is not begun.

    A BaseException so ``except Exception`` recovery paths do not record it
    as a failed fetch; it unwinds to the abandoned thread's top.
    """


class ExitGuard:
    """Exit bookkeeping for one app's abandonable threads."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._exiting = False
        self._holding = 0  # abandonable threads exit must wait for

    @contextmanager
    def abandonable(self) -> Iterator[None]:
        """Mark the current thread as one exit may abandon (daemon threads only).

        A non-daemon thread is joined at interpreter exit regardless, so it
        stays unmarked and runs to completion as before.
        """
        if not threading.current_thread().daemon:
            yield  # joined at exit regardless, so nothing to track
            return
        _local.guard, _local.depth, _local.pinned = self, 0, False
        try:
            yield
        finally:
            held = _local.pinned or _local.depth > 0
            _local.guard, _local.depth, _local.pinned = None, 0, False
            if held:
                self._release()

    def begin_exit(self) -> None:
        """From now on, abandonable threads start nothing that must finish."""
        with self._cond:
            self._exiting = True

    @property
    def holding(self) -> bool:
        with self._cond:
            return self._holding > 0

    def wait(self, timeout: float | None = None) -> bool:
        """Wait for the threads exit must not abandon; False on timeout."""
        with self._cond:
            return self._cond.wait_for(lambda: self._holding == 0, timeout)

    def _acquire(self) -> None:
        with self._cond:
            if self._exiting:
                raise ExitInProgress
            self._holding += 1

    def _release(self) -> None:
        with self._cond:
            self._holding -= 1
            self._cond.notify_all()


def _current() -> ExitGuard | None:
    return getattr(_local, "guard", None)


def pin() -> None:
    """Call before a token POST: this thread must now run to the end of its scope."""
    guard = _current()
    if guard is None or _local.pinned:
        return
    if _local.depth == 0:
        guard._acquire()
    _local.pinned = True


@contextmanager
def critical() -> Iterator[None]:
    """A span that, once started, must finish even if the app is quitting."""
    guard = _current()
    if guard is None:
        yield
        return
    if not (_local.pinned or _local.depth > 0):
        guard._acquire()
    _local.depth += 1
    try:
        yield
    finally:
        _local.depth -= 1
        if not (_local.pinned or _local.depth > 0):
            guard._release()


def must_finish(fn: F) -> F:
    """Decorator form of :func:`critical`."""

    @wraps(fn)
    def wrapper(*args, **kwargs):
        with critical():
            return fn(*args, **kwargs)

    return wrapper  # type: ignore[return-value]
