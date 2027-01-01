"""Snapshot source — the supported read path for dashboards and GUI shells.

Pacing is store-governed: the usage store's persisted poll plans plus its
freshness/backoff/claim gates (decided atomically in ``UsageStore.reserve``)
cap every surface at the same per-account cadence, so a dashboard repainting
every few seconds and a one-shot ``cswap list`` produce identical network
behavior. This class therefore just runs the same on-demand pass as ``cswap
list`` (``fetch=None``) each take — the store decides which accounts, if
any, may actually be fetched — and offers ``store_only`` for shells that
host an auto engine (which already collects on its own schedule).

A shell that polls asks ``due()`` first: it says whether a pass could show
anything new, at the cost of a few ``stat`` calls. It needs two optional methods
on the switcher, ``snapshot_stamp()`` (a change token for the files a pass
reads) and ``snapshot_due_at()`` (when the clock alone calls for a pass).

``take()`` is blocking (file locks, keychain subprocesses, network): call it
from a background thread, never a UI event loop.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import replace

from ccswap.json_output import USAGE_TOKEN_EXPIRED
from ccswap.models import AccountSnapshot, AccountsSnapshot
from ccswap.switcher import ClaudeAccountSwitcher
from ccswap.usage_store import UsageEntry

_logger = logging.getLogger("ccswap")

#: How often accounts that no view shows are read.
BACKGROUND_REFRESH_S = 1800.0


class SnapshotSource:
    """Takes one coherent snapshot per call; the store paces the network.

    ``full=True`` (the user's explicit refresh) is accepted for API
    stability but is no faster than a normal pass: even an explicit refresh
    is capped by the store's serve TTL and poll plans. ``store_only=True``
    reads the store without any network eligibility.
    """

    def __init__(self, switcher: ClaudeAccountSwitcher) -> None:
        self.switcher = switcher
        self._last: AccountsSnapshot | None = None
        self._stamp: tuple | None = None  # as it was before ``_last`` was read
        self._last_store_only = True
        self._lock = threading.Lock()
        self._plans_lock = threading.Lock()

    def take(
        self, *, full: bool = False, store_only: bool = False
    ) -> AccountsSnapshot:
        """Blocking snapshot pass; call from a thread worker."""
        fetch: set[str] | None = set() if store_only else None
        # Before the pass reads: a write that lands during it changes the
        # token, so the next poll takes another look.
        stamp = self._read_stamp()
        snap = self.switcher.accounts_snapshot(fetch=fetch)
        with self._lock:
            snap = self._reconcile(snap)
            self._last = snap
            self._stamp = stamp
            self._last_store_only = store_only
            return snap

    def due(self, *, store_only: bool = False, background: bool = False) -> bool:
        """Whether a pass could show anything the last one did not.

        Yes when a file it reads changed, when ``snapshot_due_at`` has come,
        and whenever that cannot be told. A pass that may fetch is due after one
        that could not. Reads file metadata only, so a UI loop may call it on
        every poll.

        ``background`` is for accounts no view shows: they are due every
        ``BACKGROUND_REFRESH_S``, whatever changed.
        """
        with self._lock:
            last, stamp, no_fetch = self._last, self._stamp, self._last_store_only
        if background and last is not None:
            return time.time() >= last.taken_at + BACKGROUND_REFRESH_S
        if last is None or stamp is None or (no_fetch and not store_only):
            return True
        if self._read_stamp() != stamp:
            return True
        return time.time() >= self.switcher.snapshot_due_at(last, store_only=store_only)

    def _read_stamp(self) -> tuple | None:
        read = getattr(self.switcher, "snapshot_stamp", None)
        return None if read is None else read()

    def refresh_plans(self) -> None:
        """Refresh due subscription plans; blocking, so call it from a worker.

        The counterpart of ``take(store_only=True)``, which never reaches the
        network: a shell whose snapshots are store-only calls this to keep its
        plan labels current. Overlapping calls collapse into the running one.
        Display-only, so a failure is logged and goes no further.
        """
        if not self._plans_lock.acquire(blocking=False):
            return
        try:
            self.switcher.refresh_subscription_plans()
        except Exception:
            _logger.debug("plan refresh failed", exc_info=True)
        finally:
            self._plans_lock.release()

    def _reconcile(self, snap: AccountsSnapshot) -> AccountsSnapshot:
        if self._last is None:
            return snap
        previous = {acc.number: acc for acc in self._last.accounts}
        accounts = tuple(
            self._reconcile_account(acc, previous.get(acc.number), snap.taken_at)
            for acc in snap.accounts
        )
        rank = getattr(self.switcher, "snapshot_use_plans", None)  # Claude only
        if rank is not None and any(new.usage is not old.usage for new, old in zip(accounts, snap.accounts)):
            # The plans were ranked on the readings just replaced, and ranking
            # compares accounts, so all of them are worked out again.
            plans = rank(accounts)
            accounts = tuple(replace(a, use_plan=plans.get(a.number)) for a in accounts)
        return replace(snap, accounts=accounts)

    def _reconcile_account(
        self,
        acc: AccountSnapshot,
        prev: AccountSnapshot | None,
        taken_at: float,
    ) -> AccountSnapshot:
        if prev is None or account_identity(acc) != account_identity(prev):
            return acc

        prev_fetched = prev.usage.fetched_at
        fetched = acc.usage.fetched_at
        if prev_fetched is not None and (fetched is None or fetched < prev_fetched):
            return replace(acc, usage=_with_current_age(prev.usage, taken_at))
        if acc.usage.sentinel is not None:
            return acc

        # A changed fingerprint means the login was renewed, so the label
        # drops though no new fetch has landed (e.g. a 429 backoff).
        if (
            prev.usage.sentinel == USAGE_TOKEN_EXPIRED
            and fetched == prev_fetched
            and acc.access_token_fp == prev.access_token_fp
        ):
            return replace(acc, usage=replace(acc.usage, sentinel=USAGE_TOKEN_EXPIRED))
        return acc


def account_identity(acc: AccountSnapshot) -> tuple[str, str, str]:
    """The identity discriminator for a slot across snapshots.

    The single definition of "same account": snapshot reconciliation here and
    the TUI's snapshot merge must agree, or an identity change (e.g. a slot
    re-used by another login) is detected by one and missed by the other.
    """
    return (acc.email, acc.org_uuid, acc.kind)


def unstamped(snap: AccountsSnapshot) -> AccountsSnapshot:
    """``snap`` without the marks of when it was read: equal for two passes that
    found the same accounts and readings."""
    return replace(snap, taken_at=0.0, accounts=tuple(
        replace(acc, usage=replace(acc.usage, age_s=None, last_attempt_at=None))
        for acc in snap.accounts
    ))


def aged(acc: AccountSnapshot, now: float) -> AccountSnapshot:
    """``acc`` with its reading's age as of ``now``, for a view drawn after the
    snapshot was taken."""
    return replace(acc, usage=_with_current_age(acc.usage, now))


def _with_current_age(usage: UsageEntry, taken_at: float) -> UsageEntry:
    fetched = usage.fetched_at
    if fetched is None:
        return usage
    return replace(usage, age_s=max(0.0, taken_at - fetched))
