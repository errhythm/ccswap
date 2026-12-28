"""Runtime coordinator, CLI runner, and event integration for cross-provider burn routing."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any, ClassVar

from ccswap.autoswitch import (
    AutoSwitchEvent,
    ErrorEvent,
    QuotaDisplay,
    TickOutcome,
    _deliver,
    hold_engine_lock,
)
from ccswap.burn import evaluate_burn, read_cached_snapshots
from ccswap.burn_state import burn_state_lock, load_burn_state, save_burn_state
from ccswap.models import AccountsSnapshot
from ccswap.notify import EventNotifier
from ccswap.settings import (
    AutoSwitchSettings,
    BurnSettings,
    load_burn_settings,
    load_settings,
)
from ccswap.t3_sync import T3SyncResult, resolve_t3_settings_path, sync_t3_settings

_logger = logging.getLogger("ccswap")


@dataclass(frozen=True)
class BurnSwitchEvent(AutoSwitchEvent):
    """Emitted when cross-provider burn routing switches the active default peer."""

    kind: ClassVar[str] = "burn-switch"
    from_peer: str | None
    to_peer: str
    fallback_peer: str | None
    reason: str
    dry_run: bool = False
    # False when burn.t3Sync is off: the pick changed but no default was written.
    applied: bool = True

    def _fields(self) -> dict[str, Any]:
        return {
            "fromPeer": self.from_peer,
            "toPeer": self.to_peer,
            "fallbackPeer": self.fallback_peer,
            "reason": self.reason,
            "dryRun": self.dry_run,
            "applied": self.applied,
        }

    def human(self, mode: QuotaDisplay = QuotaDisplay()) -> str:
        prefix = "[dry-run] " if self.dry_run else ""
        transition = f"{self.from_peer} -> {self.to_peer}" if self.from_peer else self.to_peer
        fb = f", fallback {self.fallback_peer}" if self.fallback_peer else ""
        label = "Burn default" if self.applied else "Burn would switch default (t3Sync off)"
        return f"{prefix}{label}: {transition}{fb} ({self.reason})"


def unpolled_burn_providers(
    burn: BurnSettings, auto: AutoSwitchSettings
) -> tuple[str, ...]:
    """Return peer provider IDs whose ``ccswap auto`` polling is currently disabled."""
    if not burn.enabled or len(burn.peers) < 2:
        return ()
    needed = {peer.provider for peer in burn.peers}
    missing: list[str] = []
    if "codex" in needed and not auto.codex_auto:
        missing.append("codex")
    if "agy" in needed and not auto.antigravity:
        missing.append("agy")
    return tuple(sorted(missing))


def collect_burn_snapshots(
    backup_root: Path,
    providers_needed: Iterable[str],
    now: float,
    *,
    fetch: bool = False,
    debug: bool = False,
) -> dict[str, AccountsSnapshot | None]:
    """Collect snapshots for ``providers_needed``.

    When ``fetch=False`` (daemon mode / ``--cached``), reads side-effect-free
    disk caches without network or credential
    mutation. When ``fetch=True`` (on-demand CLI), runs each provider's normal
    store-governed ``accounts_snapshot(fetch=None)`` and falls back to disk
    cache on provider errors.
    """
    unique = sorted(set(providers_needed))
    if not unique:
        return {}

    if not fetch:
        return read_cached_snapshots(backup_root, unique, now)

    from ccswap import providers as provider_registry

    result = {}
    for pid in unique:
        try:
            spec = provider_registry.get(pid)
            switcher = spec.factory(debug=debug)
            result[pid] = switcher.accounts_snapshot(fetch=None)
        except Exception as exc:
            _logger.warning("burn: live snapshot failed for %s (%s); falling back to cache", pid, exc)
            result.update(read_cached_snapshots(backup_root, [pid], now))
    return result


def run_burn_once(
    backup_root: Path,
    *,
    now: float | None = None,
    dry_run: bool = False,
    fetch: bool = False,
    snapshots: dict[str, AccountsSnapshot | None] | None = None,
    notifier: EventNotifier | None = None,
    on_event: Callable[[AutoSwitchEvent], None] | None = None,
    debug: bool = False,
) -> T3SyncResult:
    """Execute one cross-provider burn evaluation (and T3 sync when enabled)."""
    ts = time.time() if now is None else now
    burn = load_burn_settings(backup_root)
    auto = load_settings(backup_root)

    if snapshots is None:
        needed = [peer.provider for peer in burn.peers]
        snapshots = collect_burn_snapshots(
            backup_root, needed, ts, fetch=fetch, debug=debug
        )

    with burn_state_lock(backup_root):
        state = load_burn_state(backup_root)
        if burn.t3_sync:
            t3_path = resolve_t3_settings_path(burn.t3_settings_path)
            result = sync_t3_settings(
                t3_path, burn, auto, snapshots, state, ts, dry_run=dry_run
            )
        else:
            decision = evaluate_burn(burn, auto, snapshots, state, ts)
            next_state = state
            if decision.primary is not None and decision.status in ("active", "home"):
                if state.active_peer != decision.primary.id:
                    next_state = replace(
                        state,
                        active_peer=decision.primary.id,
                        switched_at=ts,
                        last_diagnostic=None,
                    )
            result = T3SyncResult(
                status="dry-run" if dry_run else decision.status,
                decision=decision,
                next_state=next_state,
                wrote=False,
                diagnostic=decision.reason if decision.primary is None else None,
            )

        if not dry_run and result.next_state != state:
            save_burn_state(backup_root, result.next_state)

    primary = result.decision.primary
    peer_changed = primary is not None and state.active_peer != primary.id
    should_emit = (
        primary is not None
        and (
            (burn.t3_sync and result.wrote and peer_changed)
            or (not burn.t3_sync and peer_changed and not dry_run)
        )
    )
    if should_emit:
        ev = BurnSwitchEvent(
            from_peer=state.active_peer,
            to_peer=primary.id,
            fallback_peer=result.decision.fallback.id if result.decision.fallback else None,
            reason=result.decision.reason,
            dry_run=dry_run,
            applied=burn.t3_sync,
        )
        if on_event is not None:
            on_event(ev)
        # Nothing was switched without t3Sync, so skip the "Switched default model" notification.
        if notifier is not None and ev.applied:
            notifier.handle(ev)

    return result


class BurnCoordinator:
    """Side-engine loop wired into ``ccswap auto`` (separate lifetime and state locks)."""

    PROVIDER = "burn"
    _consumer_gone = False  # set by `_deliver`

    def __init__(
        self,
        backup_dir: Path,
        settings: AutoSwitchSettings,
        on_event: Callable[[AutoSwitchEvent], None],
        *,
        dry_run: bool = False,
            clock: Callable[[], float] = time.time,
    ) -> None:
        self.backup_dir = Path(backup_dir)
        self.settings = settings
        self.on_event = on_event
        self.dry_run = dry_run
        self._clock = clock
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._engine_lock = None
        self._notifier = EventNotifier.for_engine(self.backup_dir, self.PROVIDER, dry_run)

    def claim(self) -> None:
        """Acquire the lifetime daemon lock (distinct from ``burn_state.lock``)."""
        if self._engine_lock is None:
            self._engine_lock = hold_engine_lock(self.backup_dir, self.PROVIDER, self.dry_run)

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def tick(self) -> TickOutcome:
        try:
            result = run_burn_once(
                self.backup_dir,
                now=self._clock(),
                dry_run=self.dry_run,
                fetch=False,
                notifier=self._notifier,
                on_event=partial(_deliver, self),
            )
            if result.wrote or result.decision.switched:
                return TickOutcome.SWITCHED
            return TickOutcome.NO_ACTION
        except Exception as exc:
            _logger.warning("burn coordinator tick failed: %s", exc)
            _deliver(self, ErrorEvent(message=f"Burn router error: {exc}", transient=True))
            return TickOutcome.ERROR

    def run_loop(self) -> int:
        self.claim()
        try:
            while True:
                self._wake.clear()
                if self._stop.is_set() or self._consumer_gone:
                    return 0
                self.tick()
                self._wake.wait(self.settings.interval_seconds)
        finally:
            if self._engine_lock is not None:
                self._engine_lock.release()
                self._engine_lock = None
