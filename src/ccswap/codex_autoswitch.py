"""Quota-based switching for file-backed Codex accounts.

Codex has a separate credential store and does not share Claude Code's
credential-lock/token-refresh protocol, so it deliberately uses a compact
engine rather than ``AutoSwitchEngine``. It changes ``$CODEX_HOME/auth.json``
for the *next* Codex launch; an already running Codex session must be restarted
to pick up the selected account.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import ClassVar

from ccswap import oauth
from ccswap.autoswitch import (
    AllExhaustedEvent,
    AutoSwitchEvent,
    DaemonReloadEvent,
    ErrorEvent,
    NoSwitchEvent,
    PollEvent,
    QuotaDisplay,
    SwitchEvent,
    TickOutcome,
    WarmupEvent,
    _deliver,
    _EngineStopped,
    _stopped_event,
    binding_pct,
    hold_engine_lock,
)
from ccswap.codex import CodexAccountSwitcher, _codex_restart_hint
from ccswap.codex_daemon import RESUME_COMMAND, server_login
from ccswap.codex_warmup import WEEK_S, window_idle
from ccswap.fsutil import read_json_dict
from ccswap.locking import FileLock
from ccswap.notify import EventNotifier
from ccswap.poll_policy import ESCALATION_MARGIN_PCT, parse_reset_ts
from ccswap.settings import AutoSwitchSettings, atomic_write_json, gate_thresholds

STATE_FILENAME = "codex_autoswitch_state.json"
STATE_SCHEMA_VERSION = 1


# While a reload waits for Codex sessions to end, how often to look whether
# they have: one syscall per session.
SESSION_EXIT_POLL_S = 0.25
# Once they have, how often to try again if the reload is still blocked.
EXIT_RETRIES = 3
EXIT_RETRY_S = 1.0


@dataclass(frozen=True)
class CodexCreditsSpentEvent(AutoSwitchEvent):
    """A Codex account's paid credit balance went down: Codex is drawing
    credits instead of plan quota.

    Sent on every tick that sees a drop; notify repeats it at most hourly
    per account.
    """

    kind: ClassVar[str] = "codex-credits-spent"
    account: dict  # account_ref shape
    previous: float
    balance: float

    @property
    def dedup_key(self) -> str | None:
        return f"{self.account.get('number')}|{self.account.get('email')}"

    def _fields(self) -> dict:
        return {"account": self.account, "previous": self.previous, "balance": self.balance}

    def human(self, mode: QuotaDisplay = QuotaDisplay()) -> str:
        return (
            f"Account-{self.account.get('number')} ({self.account.get('email')}): "
            f"Codex spent {self.previous - self.balance:,.2f} credits "
            f"({self.previous:,.2f} -> {self.balance:,.2f} left)"
        )


@dataclass(frozen=True)
class CodexRestartNeededEvent(AutoSwitchEvent):
    """Codex is still on an account at its switch line, though another one is
    selected: its background server keeps the login it started with.

    Sent on every tick while it lasts; notify repeats it at most hourly.
    """

    kind: ClassVar[str] = "codex-restart-needed"
    account: dict  # the one Codex is using, account_ref shape
    selected: dict
    used_pct: float

    @property
    def dedup_key(self) -> str | None:
        return f"{self.account.get('number')}|{self.account.get('email')}"

    @property
    def message(self) -> str:
        return self.human()

    def _fields(self) -> dict:
        return {"account": self.account, "selected": self.selected, "usedPct": self.used_pct}

    def human(self, mode: QuotaDisplay = QuotaDisplay()) -> str:
        return (
            f"Codex is still using Account-{self.account.get('number')} "
            f"({self.account.get('email')}), at {mode.label(self.used_pct)}. To move it to "
            f"Account-{self.selected.get('number')}, quit Codex, then run "
            f"'{RESUME_COMMAND}'"
        )


def _credit_balance(usage: dict | None) -> float | None:
    credits = usage.get("credits") if isinstance(usage, dict) else None
    balance = credits.get("balance") if isinstance(credits, dict) else None
    if isinstance(balance, bool) or not isinstance(balance, (int, float)):
        return None
    return float(balance)


def _ref(number: str, email: str) -> dict:
    return {"number": int(number), "email": email}


def _codex_gates(settings: AutoSwitchSettings, provider: str = "codex") -> dict[str, float]:
    # Claude's 7d gate maps to Codex Weekly; model gates do not apply to Codex.
    gates = {
        ("weekly" if label == "7d" else label): pct
        for label, pct in gate_thresholds(settings).overrides.items()
        if label in ("5h", "7d")
    }
    if provider == "codex" and settings.codex_threshold is not None:
        gates["weekly"] = float(settings.codex_threshold)
    return gates


def _weekly_reset(usage: dict | None, now: float) -> float | None:
    for label, _, resets_at in oauth.relevant_windows(usage):
        if label == "Weekly":
            ts = parse_reset_ts(resets_at)
            return ts if ts is not None and ts > now else None
    return None


class CodexAutoSwitchEngine:
    """Switch saved Codex accounts once their binding quota reaches a limit.

    The quota reading goes through ``_binding_pct``, ``_weekly_reset`` and
    ``_gate_windows`` so another file-backed provider (Antigravity) can reuse
    the same decision rules with its own windows.
    """

    STATE_FILENAME = STATE_FILENAME
    PROVIDER = "codex"  # names the provider in notify.command's message
    NO_ACCOUNT_DETAIL = "log in and run 'ccswap codex add' first"

    def __init__(
        self,
        switcher: CodexAccountSwitcher,
        settings: AutoSwitchSettings,
        on_event: Callable[[AutoSwitchEvent], None],
        *,
        dry_run: bool = False,
        state_path: Path | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.switcher = switcher
        self.settings = settings
        self.on_event = on_event
        self.dry_run = dry_run
        self._notifier = EventNotifier.for_engine(self._settings_root(), self.PROVIDER, dry_run)
        self.state_path = state_path or (switcher.backup_dir / self.STATE_FILENAME)
        self.clock = clock
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._warmup = None
        self._urgent: frozenset[str] = frozenset()  # accounts to re-read next tick
        self._unconfirmed: tuple[str, str, float, float] | None = None  # see _confirmed

    def _settings_root(self) -> Path:
        """The folder that holds settings.json."""
        return self.switcher.backup_dir

    def _state_lock(self) -> FileLock:
        return FileLock(
            self.state_path.parent / f".{Path(self.STATE_FILENAME).stem}.lock"
        )

    def _read_state(self) -> dict:
        return read_json_dict(self.state_path)

    def _in_cooldown(self, state: dict) -> bool:
        last = state.get("lastSwitchAt")
        return isinstance(last, (int, float)) and (
            self.clock() - last < self.settings.cooldown_seconds
        )

    def _emit(self, event: AutoSwitchEvent) -> None:
        _deliver(self, event)
        if self._notifier is not None:
            self._notifier.handle(event)

    def _observe_snapshot(self, snapshot) -> None:
        """Look at every account polled this tick, before any switch decision.

        Runs even when no managed login is active. For Codex: alert when an
        account's paid credit balance drops (see :meth:`_watch_credits`).
        """
        if self.PROVIDER == "codex":
            self._watch_credits(snapshot)

    def _watch_credits(self, snapshot) -> None:
        """Compare each account's credit balance with the last one seen.

        The baseline lives in the state file, so a restart neither forgets a
        drop nor re-alerts an old one. A drop alerts and moves the baseline
        down; a rise (a top-up) moves it up silently; no reading keeps it.
        It is keyed by slot, email and workspace, so a slot reused for
        another login or workspace starts fresh. A dry run reports drops but never moves the baseline,
        so the real engine still sees them.
        """
        balances = {
            f"{account.number}|{account.email}|{account.org_uuid}": (
                str(account.number), account.email, balance)
            for account in snapshot.accounts
            if (balance := _credit_balance(account.usage.last_good)) is not None
        }
        if not balances:
            return
        spent: list[CodexCreditsSpentEvent] = []
        with self._state_lock():
            state = self._read_state()
            seen = state.get("creditBalances")
            seen = dict(seen) if isinstance(seen, dict) else {}
            for key, (number, email, balance) in balances.items():
                previous = seen.get(key)
                if (isinstance(previous, (int, float)) and not isinstance(previous, bool)
                        and balance < previous):
                    spent.append(CodexCreditsSpentEvent(
                        account=_ref(number, email), previous=float(previous), balance=balance,
                    ))
                seen[key] = balance
            if not self.dry_run and seen != state.get("creditBalances"):
                state["schemaVersion"] = STATE_SCHEMA_VERSION
                state["creditBalances"] = seen
                atomic_write_json(self.state_path, state)
        for event in spent:
            self._emit(event)

    def _decision_usage(self, account) -> dict | None:
        # A failed fetch keeps the last good numbers for display, however old.
        value = account.usage.decision_value()
        return value if isinstance(value, dict) else None

    def _stale_over_line(
        self, account, now: float, gates: dict[str, float]
    ) -> dict | None:
        """The active Codex account's outdated reading, if it still says to leave.

        Usage only rises until a window resets, so an old reading at a switch
        line stays true until then. Below the line it proves nothing. Each
        window is judged by its own reset and dropped once that has passed or
        if it is unknown: a 5h reset doesn't free up a spent weekly window.
        """
        usage = account.usage.last_good
        if (self.PROVIDER != "codex" or account.usage.sentinel is not None
                or not isinstance(usage, dict)):
            return None
        live = {}
        for key in ("five_hour", "weekly"):
            window = usage.get(key)
            reset = parse_reset_ts(window.get("resets_at")) if isinstance(window, dict) else None
            if reset is not None and reset > now:
                live[key] = window
        pct = self._binding_pct(live, now, gates)
        return live if pct is not None and pct >= self.settings.threshold else None

    def _binding_pct(
        self, usage: dict | None, now: float, gates: dict[str, float] | None = None
    ) -> float | None:
        del now
        if gates is None:
            return binding_pct(usage)
        return binding_pct(
            usage, gate_thresholds=gates, default_threshold=self.settings.threshold
        )

    def _weekly_reset(self, usage: dict | None, now: float) -> float | None:
        return _weekly_reset(usage, now)

    def _weekly_deadline(self, account, usage: dict | None, now: float) -> float | None:
        """When this account's weekly quota expires, for consume-first's order.

        A window nobody has started reports a reset one week from each reading.
        It isn't running out, and comparing two of those would flip between the
        accounts, so it counts as later than any real reset.
        """
        weekly = usage.get("weekly") if isinstance(usage, dict) else None
        fetched_at = account.usage.fetched_at
        if (self.PROVIDER == "codex" and isinstance(weekly, dict) and fetched_at is not None
                and weekly.get("resets_at") is not None
                and window_idle(weekly, fetched_at, WEEK_S)):
            return float("inf")
        return self._weekly_reset(usage, now)

    def _confirmed(self, active, target, seen: tuple | None) -> bool:
        """Whether a consume-first move may go ahead on this reading.

        A weekly window at 0% can report a different reset on one reading and
        then go back, and one such reading would move accounts for nothing.
        So when either window is at 0%, both accounts must be read again and
        still agree.
        """
        def unused(account) -> bool:
            weekly = (account.usage.last_good or {}).get("weekly")
            return isinstance(weekly, dict) and weekly.get("pct") == 0

        read = (active.usage.fetched_at, target.usage.fetched_at)
        if (self.PROVIDER != "codex" or None in read
                or not (unused(active) or unused(target))):
            return True
        if seen is None or seen[:2] != (active.number, target.number):
            seen = (active.number, target.number, *read)
        if read[0] > seen[2] and read[1] > seen[3]:
            return True
        self._unconfirmed = seen
        return False

    def _running_account(self, accounts: dict) -> str | None:
        """The account Codex's background server still holds after a switch it
        was not restarted for, or ``None`` when that isn't known to differ."""
        codex_home = getattr(self.switcher, "codex_home", None)
        if self.PROVIDER != "codex" or codex_home is None:
            return None
        login = server_login(self.switcher.backup_dir, codex_home)
        if login is None:
            return None
        number, email = login
        account = accounts.get(number)
        return number if account is not None and account.email == email else None

    def _still_on_previous(
        self, running, selected, usage: dict | None, at_line: bool,
        overrides: dict[str, float], now: float,
    ) -> TickOutcome:
        """Codex is on ``running`` until its server restarts: only the user can
        do that safely, so say so once that account reaches its line."""
        window = self._closest_window(usage, overrides, now)
        pct = window[1] if window is not None else None
        if at_line and pct is not None:
            self._emit(CodexRestartNeededEvent(
                account=_ref(running.number, running.email),
                selected=_ref(selected.number, selected.email), used_pct=pct,
            ))
            return TickOutcome.BLOCKED
        reading = "usage unknown" if pct is None else f"{pct:.0f}%"
        self._emit(NoSwitchEvent(
            reason="codex-not-restarted",
            detail=f"Codex is still using Account-{running.number}, {reading}",
        ))
        return TickOutcome.NO_ACTION

    def _gate_windows(
        self, usage: dict | None, now: float
    ) -> list[tuple[str, float, str | None]]:
        del now
        return oauth.relevant_windows(usage)

    def _earliest_recovery(self, readings: list[dict | None], now: float) -> str | None:
        """When the first exhausted account is usable again, as ISO UTC.

        An account is usable once the last of its windows at 100% resets. An
        exhausted window with no future reset time makes the answer unknown.
        """
        earliest: float | None = None
        for usage in readings:
            blocked = [parse_reset_ts(resets_at)
                       for _, pct, resets_at in self._gate_windows(usage, now) if pct >= 100.0]
            if not blocked:
                continue
            if any(ts is None or ts <= now for ts in blocked):
                return None
            usable_at = max(blocked)
            earliest = usable_at if earliest is None else min(earliest, usable_at)
        if earliest is None:
            return None
        return datetime.fromtimestamp(earliest, tz=timezone.utc).isoformat().replace("+00:00", "Z")

    def _restart_hint(self, daemon: str | None = None) -> str:
        return _codex_restart_hint(daemon)

    def _poll_windows(self, usage: dict | None, now: float) -> dict[str, float]:
        del usage, now
        return {}

    def tick(self) -> TickOutcome:
        """Fetch usage, choose the best eligible account, and switch if needed."""
        try:
            outcome = self._tick()
            self._warm()
            self._retry_daemon_reload()
            return outcome
        except _EngineStopped:
            self._emit(_stopped_event())
            return TickOutcome.NO_ACTION
        except Exception as exc:
            self._emit(ErrorEvent(message=f"{type(exc).__name__}: {exc}"))
            return TickOutcome.ERROR

    def _warming(self) -> bool:
        return ((self.settings.codex_warmup or self.settings.codex_warmup_weekly)
                and not self._stop.is_set())

    def _warm(self) -> None:
        # Codex only: subclasses such as Antigravity read other credentials.
        if self.PROVIDER != "codex" or not self._warming():
            return
        from ccswap.codex_warmup import CodexWarmupEngine

        if self._warmup is None:
            self._warmup = CodexWarmupEngine(
                self.switcher, self.clock,
                lambda message: self._emit(WarmupEvent(message=message)),
                self._warming,
                five_hour=lambda: self.settings.codex_warmup,
                weekly=lambda: self.settings.codex_warmup_weekly,
            )
        try:
            self._warmup.tick(dry_run=self.dry_run)
        except Exception:
            self._emit(WarmupEvent(message="Warmup unavailable; switching continues"))

    def _check_stop(self) -> None:
        if self._stop.is_set():
            raise _EngineStopped()

    def _tick(self) -> TickOutcome:
        waiting, self._unconfirmed = self._unconfirmed, None
        return self._decide(waiting)

    def _decide(self, waiting) -> TickOutcome:
        self._check_stop()
        # Usage is normally served for three minutes, long enough to run from
        # just under the line to 100%, so accounts close to it are read sooner.
        urgent = {"urgent": self._urgent} if self._urgent else {}
        self._urgent = frozenset()
        snapshot = self.switcher.accounts_snapshot(fetch=None, **urgent)
        self._observe_snapshot(snapshot)
        accounts = {account.number: account for account in snapshot.accounts}
        current = snapshot.active_number
        now = self.clock()
        if current is None or current not in accounts:
            self._emit(PollEvent(active=None, headroom={}, threshold=self.settings.threshold))
            self._emit(
                NoSwitchEvent(
                    reason="no-active-account",
                    detail=self.NO_ACCOUNT_DETAIL,
                )
            )
            return TickOutcome.NO_ACTION

        usage = {
            number: self._decision_usage(account)
            for number, account in accounts.items()
        }
        overrides = _codex_gates(self.settings, self.PROVIDER)
        running = self._running_account(accounts) or current
        for number in {current, running}:
            if usage[number] is None:
                usage[number] = self._stale_over_line(accounts[number], now, overrides)
        headroom = {
            number: (100.0 - pct)
            if (pct := self._binding_pct(value, now)) is not None
            else None
            for number, value in usage.items()
        }
        active = accounts[current]
        self._emit(
            PollEvent(
                active=_ref(current, active.email),
                headroom=headroom,
                threshold=self.settings.threshold,
                fetch_errors={
                    number: account.usage.last_error
                    for number, account in accounts.items()
                    if usage[number] is None and account.usage.last_error
                },
                windows={
                    number: windows
                    for number, value in usage.items()
                    if (windows := self._poll_windows(value, now))
                },
            )
        )

        policy = {
            number: self._binding_pct(value, now, overrides)
            for number, value in usage.items()
        }
        if self.PROVIDER == "codex":
            line = self.settings.threshold
            self._urgent = frozenset(
                number for number in {current, running}
                if (pct := policy[number]) is not None
                and line - ESCALATION_MARGIN_PCT <= pct < line
            )
        # Codex isn't spending the selected account, so there is nothing to
        # leave unless that one is itself at the line.
        if running != current and (
            policy[current] is None or policy[current] < self.settings.threshold
        ):
            running_pct = policy[running]
            return self._still_on_previous(
                accounts[running], active, usage[running],
                running_pct is not None and running_pct >= self.settings.threshold,
                overrides, now,
            )

        if active.kind == "api_key":
            self._emit(
                NoSwitchEvent(
                    reason="active-api-key",
                    detail="API-key accounts have no subscription quota to watch",
                )
            )
            return TickOutcome.NO_ACTION

        active_headroom = headroom[current]
        if active_headroom is None:
            self._emit(
                NoSwitchEvent(
                    reason="active-usage-unknown",
                    detail="will not switch without a reliable active quota reading",
                )
            )
            return TickOutcome.NO_ACTION
        active_pct = policy[current]
        below_threshold = active_pct < self.settings.threshold
        resets = {
            number: self._weekly_deadline(accounts[number], value, now)
            for number, value in usage.items()
        }
        active_reset = resets[current]

        if below_threshold:
            if self.settings.strategy != "consume-first" or active_reset is None:
                return self._below_threshold(usage[current], active_headroom, overrides, now)
            # Burn the soonest-expiring weekly quota first. Only a strictly sooner
            # reset moves, so consume-first cannot ping-pong between accounts.
            trigger = "consume-first"
        else:
            trigger = "at-limit" if active_headroom <= 0 else "proactive"

        state = self._read_state()
        if trigger in ("proactive", "consume-first") and self._in_cooldown(state):
            self._emit(NoSwitchEvent(reason="cooldown"))
            return TickOutcome.NO_ACTION

        candidates = [
            account
            for number, account in accounts.items()
            if number != current
            and account.switchable
            and account.kind == "oauth"
            and not account.disabled
        ]
        if not candidates:
            if below_threshold:
                return self._below_threshold(usage[current], active_headroom, overrides, now)
            self._emit(NoSwitchEvent(reason="no-candidates"))
            return TickOutcome.BLOCKED

        qualifying: list[tuple[float, str]] = []
        hysteresis_bar = self.settings.threshold - self.settings.hysteresis_pct
        for account in candidates:
            candidate_headroom = headroom[account.number]
            if candidate_headroom is None or candidate_headroom <= 0:
                continue
            candidate_pct = policy[account.number]
            if trigger == "proactive" and (
                candidate_pct > hysteresis_bar
                or candidate_pct >= active_pct
            ):
                continue
            if trigger == "consume-first":
                if account.standby:
                    continue  # a reserve is never a below-the-line nudge target
                reset = resets[account.number]
                if (
                    candidate_pct >= self.settings.threshold
                    or reset is None
                    or reset >= active_reset
                ):
                    continue
            qualifying.append((100.0 - candidate_pct, account.number))
        qualifying.sort(reverse=True)
        if self.settings.strategy == "consume-first":
            qualifying.sort(
                key=lambda item: resets[item[1]] or float("inf")
            )

        # Any regular account with room outranks every standby one; stable, so
        # without standby accounts the order above is untouched.
        qualifying.sort(key=lambda item: accounts[item[1]].standby)

        if not qualifying:
            if below_threshold:
                return self._below_threshold(usage[current], active_headroom, overrides, now)
            if all(
                candidate_headroom is not None and candidate_headroom <= 0
                for candidate_headroom in (headroom[account.number] for account in candidates)
            ):
                self._emit(AllExhaustedEvent(earliest_reset_at=self._earliest_recovery(
                    [usage[current], *(usage[account.number] for account in candidates)], now,
                )))
            else:
                self._emit(NoSwitchEvent(reason="no-qualifying-candidate"))
            return TickOutcome.BLOCKED

        target = accounts[qualifying[0][1]]
        if trigger == "consume-first" and not self._confirmed(active, target, waiting):
            return self._below_threshold(usage[current], active_headroom, overrides, now)
        return self._perform(current, active.email, target.number, target.email, trigger)

    def _closest_window(
        self, usage: dict | None, overrides: dict[str, float], now: float
    ) -> tuple[str, float, float] | None:
        """The window nearest its own line, as (label, real pct, that line).

        For messages: ``_binding_pct`` with gates is shifted onto the shared
        threshold, so it isn't the percentage the user sees elsewhere.
        """
        windows = self._gate_windows(usage, now)
        if not windows:
            return None

        def line(window) -> float:
            return overrides.get(window[0].lower(), self.settings.threshold)

        closest = min(windows, key=lambda w: (line(w) - w[1], -w[1]))
        return closest[0], closest[1], line(closest)

    def _below_threshold(
        self,
        usage: dict,
        active_headroom: float,
        overrides: dict[str, float],
        now: float,
    ) -> TickOutcome:
        label, pct, threshold = "", 100.0 - active_headroom, self.settings.threshold
        if overrides and (window := self._closest_window(usage, overrides, now)):
            label, pct, threshold = window
        self._emit(NoSwitchEvent.below_threshold(label, pct, threshold, number_format=".0f"))
        return TickOutcome.NO_ACTION

    def _perform(
        self,
        current: str,
        current_email: str,
        target: str,
        target_email: str,
        trigger: str,
    ) -> TickOutcome:
        if self.dry_run:
            self._emit(
                SwitchEvent(
                    trigger=trigger,
                    from_ref=_ref(current, current_email),
                    to_ref=_ref(target, target_email),
                    warnings=[self._restart_hint()],
                    dry_run=True,
                )
            )
            return TickOutcome.SWITCHED

        with self._state_lock():
            state = self._read_state()
            if trigger in ("proactive", "consume-first") and self._in_cooldown(state):
                self._emit(NoSwitchEvent(reason="cooldown"))
                return TickOutcome.NO_ACTION
            self._check_stop()
            # Codex's background server is reloaded after the lock is
            # released: that can take a while, and other engines share it.
            kwargs = {"reload_daemon": False} if self.PROVIDER == "codex" else {}
            result = self.switcher.switch_to(target, json_output=True, **kwargs)
            if not result.get("switched"):
                self._emit(NoSwitchEvent(reason="already-active"))
                return TickOutcome.NO_ACTION
            state["schemaVersion"] = STATE_SCHEMA_VERSION
            state["lastSwitchAt"] = self.clock()
            state["lastSwitchTo"] = target
            atomic_write_json(self.state_path, state)

        daemon = result.get("daemon")
        if self.PROVIDER == "codex":
            daemon = self._reload_daemon()
        self._emit(
            SwitchEvent(
                trigger=trigger,
                from_ref=result.get("from"),
                to_ref=result.get("to"),
                warnings=[self._restart_hint(daemon)],
            )
        )
        return TickOutcome.SWITCHED

    def _reload_daemon(self) -> str:
        """Reload Codex's background server for the login just written."""
        from ccswap.codex_daemon import reload_after_switch

        return reload_after_switch(self.switcher.codex_home, self.switcher.backup_dir)

    def _retry_daemon_reload(self) -> None:
        """Finish a reload an earlier switch skipped, once Codex is idle."""
        if self.PROVIDER != "codex" or self.dry_run or self._stop.is_set():
            return
        codex_home = getattr(self.switcher, "codex_home", None)
        if codex_home is None:
            return
        from ccswap.codex_daemon import retry_pending

        outcome = retry_pending(codex_home, self.switcher.backup_dir)
        if outcome is None:
            return
        self._emit(DaemonReloadEvent(outcome=outcome, message=_codex_restart_hint(outcome)))

    def _blocking_sessions(self) -> list[int] | None:
        """The Codex sessions a skipped reload is waiting for. ``None``: no
        reload is waiting, or the sessions can't be listed."""
        codex_home = getattr(self.switcher, "codex_home", None)
        if self.PROVIDER != "codex" or self.dry_run or codex_home is None:
            return None
        from ccswap.codex_daemon import read_pending, session_pids

        try:
            if read_pending(self.switcher.backup_dir, codex_home) is None:
                return None
            return session_pids()
        except OSError:
            return None

    def _wait_for_next_tick(self) -> None:
        """Sleep out the interval, but finish a skipped reload as soon as the
        sessions blocking it exit: people quit Codex and resume it within
        seconds, which a check once per interval misses."""
        from ccswap.codex_daemon import process_alive

        deadline = time.monotonic() + self.settings.interval_seconds
        retries = EXIT_RETRIES
        sessions = self._blocking_sessions()
        while sessions is not None and not self._wake.is_set():
            left = deadline - time.monotonic()
            if left <= 0:
                return
            if sessions:
                retries = EXIT_RETRIES
                self._wake.wait(min(left, SESSION_EXIT_POLL_S))
                sessions = [pid for pid in sessions if process_alive(pid)]
                if sessions:
                    continue
            elif retries:
                # Gone, but the server may take a moment to drop their connection.
                retries -= 1
                self._wake.wait(min(left, EXIT_RETRY_S))
            else:
                break  # something else holds it; the next tick tries again
            if self._wake.is_set():
                return
            self._retry_daemon_reload()
            sessions = self._blocking_sessions()  # another one may be open
        self._wake.wait(max(0.0, deadline - time.monotonic()))

    def stop(self) -> None:
        """See :meth:`AutoSwitchEngine.stop`."""
        self._stop.set()
        self._wake.set()

    def wake(self) -> None:
        """Cut the inter-tick sleep short and tick now."""
        self._wake.set()

    # Each tick reads ``self.settings`` live, so a swap takes effect on the
    # next tick (strategy included) with no restart.
    def apply_threshold(self, threshold: float) -> None:
        """Session override from the TUI."""
        self.settings = replace(self.settings, threshold=threshold)

    def apply_gates(self, settings: AutoSwitchSettings) -> None:
        """TUI gate or strategy edit."""
        self.settings = settings

    _engine_lock: FileLock | None = None
    _consumer_gone = False  # set by `_deliver`

    def claim(self) -> None:
        """See :meth:`AutoSwitchEngine.claim`."""
        if self._engine_lock is None:
            self._engine_lock = hold_engine_lock(self._settings_root(), self.PROVIDER, self.dry_run)

    def run_loop(self) -> int:
        self.claim()
        try:
            # Never clear _stop: a stop() before the thread gets here must stick
            # (engines are single-use, as in AutoSwitchEngine).
            while True:
                # Clear before the tick, not after the wait, as AutoSwitchEngine
                # does: a wake() racing the wait's timeout is never lost.
                self._wake.clear()
                if self._stop.is_set() or self._consumer_gone:
                    return 0
                self.tick()
                self._wait_for_next_tick()
        finally:
            if self._engine_lock is not None:
                self._engine_lock.release()
                self._engine_lock = None
