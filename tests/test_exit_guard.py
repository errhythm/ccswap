"""ExitGuard: a quitting app abandons reads but not login renewals."""

from __future__ import annotations

import threading

from ccswap import exit_guard
from ccswap.exit_guard import ExitGuard


def _daemon(target) -> threading.Thread:
    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread


def test_everything_is_a_no_op_outside_an_abandonable_thread():
    guard = ExitGuard()
    exit_guard.pin()
    with exit_guard.critical():
        pass
    guard.begin_exit()
    exit_guard.pin()  # not parked: the CLI and switch actions never are
    assert guard.wait(0)


def test_an_unpinned_thread_is_not_waited_for():
    guard = ExitGuard()
    release = threading.Event()

    def body():
        with guard.abandonable():
            release.wait(5)

    _daemon(body)
    guard.begin_exit()
    assert guard.wait(0)
    release.set()


def test_a_pin_holds_exit_until_the_scope_ends():
    guard = ExitGuard()
    pinned, release = threading.Event(), threading.Event()

    def body():
        with guard.abandonable():
            exit_guard.pin()
            exit_guard.pin()  # idempotent
            pinned.set()
            release.wait(5)

    thread = _daemon(body)
    assert pinned.wait(5)
    guard.begin_exit()
    assert not guard.wait(0.05)
    release.set()
    assert guard.wait(5)
    thread.join(5)


def test_after_exit_begins_a_pin_raises_instead_of_starting():
    guard = ExitGuard()
    outcome = []

    def body():
        with guard.abandonable():
            try:
                with exit_guard.critical():
                    outcome.append("critical ran")
            except exit_guard.ExitInProgress:
                outcome.append("critical refused")
            try:
                exit_guard.pin()
                outcome.append("pin ran")  # the POST would go here
            except exit_guard.ExitInProgress:
                outcome.append("pin refused")

    guard.begin_exit()
    _daemon(body).join(5)
    assert outcome == ["critical refused", "pin refused"]
    assert guard.wait(0)


def test_exit_in_progress_escapes_except_exception():
    # Fetch paths record `except Exception` as a failed fetch; a refused
    # renewal must unwind past them instead.
    assert not issubclass(exit_guard.ExitInProgress, Exception)


def test_critical_holds_only_its_span_and_nests():
    guard = ExitGuard()
    inside, leave, outside, release = (threading.Event() for _ in range(4))

    def body():
        with guard.abandonable():
            with exit_guard.critical():
                with exit_guard.critical():
                    inside.set()
                    leave.wait(5)
            outside.set()
            release.wait(5)

    _daemon(body)
    assert inside.wait(5)
    assert guard.holding
    leave.set()
    assert outside.wait(5)
    assert not guard.holding
    release.set()


def test_a_pin_inside_critical_outlives_the_span():
    guard = ExitGuard()
    out_of_span, release = threading.Event(), threading.Event()

    @exit_guard.must_finish
    def renew():
        exit_guard.pin()

    def body():
        with guard.abandonable():
            renew()
            out_of_span.set()
            release.wait(5)

    _daemon(body)
    assert out_of_span.wait(5)
    assert guard.holding  # the caller still has to save the successor
    release.set()
    assert guard.wait(5)


def test_a_non_daemon_thread_is_never_abandonable():
    guard = ExitGuard()
    guard.begin_exit()
    done = threading.Event()

    def body():
        with guard.abandonable():
            exit_guard.pin()  # never refused: the thread is joined at exit
            done.set()

    thread = threading.Thread(target=body)
    thread.start()
    thread.join(5)
    assert done.is_set()
