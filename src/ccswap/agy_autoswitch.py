"""Quota-based switching for the shared Antigravity login.

Antigravity reports quota per model group (Gemini Models, Claude and GPT
models) and per window (weekly, 5h). Switching follows the Gemini group only:
it is the quota every personal account spends, and a group the account never
used reports 100% remaining with a 1970 reset. The binding reading is the
worse of the Gemini weekly and 5h windows. A window whose reset time has
passed (including that 1970 placeholder) counts as unused.

The decision rules are the Codex engine's: switch at the threshold to a
saved account with room, rank by soonest weekly reset under consume-first,
and once every account is past the threshold keep the active one until it
is exhausted. A reading more than ten minutes old is treated as unknown.
Every switch goes through ``AgyAccountSwitcher.switch_to``, so
the custody lock, recovery journal and outgoing-login capture all apply.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

from ccswap.agy import SWITCH_NOTE
from ccswap.autoswitch import (
    AutoSwitchEvent,
    QuotaDisplay,
    TickOutcome,
    WarmupEvent,
    _ref,
)
from ccswap.codex_autoswitch import CodexAutoSwitchEngine
from ccswap.poll_policy import parse_reset_ts

STATE_FILENAME = "agy_autoswitch_state.json"
# A reading older than this is not acted on. Reads refresh every minute, so
# an older one means the reader is failing (for example agy missing from a
# service PATH) and the numbers are frozen.
MAX_USAGE_AGE_S = 600.0
# Matched exactly: other Gemini groups (for example "Gemini 4 Argon") are
# separate quotas and must not drive switching or overwrite these windows.
GEMINI_GROUP = "gemini models"
_LABELS = {"weekly": "Weekly", "5h": "5h"}


def gemini_windows(
    usage: dict | None, now: float
) -> list[tuple[str, float, str | None]]:
    """``(label, pct, resets_at)`` for each Gemini window, labels ``Weekly``/``5h``.

    A window whose reset is missing or already past reads as 0% used: either
    the group was never used (Antigravity sends a 1970 reset) or the cached
    reading predates the reset.
    """
    if not isinstance(usage, dict) or not isinstance(usage.get("scoped"), list):
        return []
    windows = []
    for window in usage["scoped"]:
        if not isinstance(window, dict):
            continue
        group = window.get("group")
        label = _LABELS.get(window.get("window"))
        pct = window.get("pct")
        if (
            not isinstance(group, str)
            or group.strip().lower() != GEMINI_GROUP
            or label is None
            or isinstance(pct, bool)
            or not isinstance(pct, (int, float))
        ):
            continue
        resets_at = window.get("resets_at")
        reset = parse_reset_ts(resets_at)
        used = float(pct) if reset is not None and reset > now else 0.0
        windows.append((label, used, resets_at))
    return windows


@dataclass(frozen=True)
class AgyRecoveryRequiredEvent(AutoSwitchEvent):
    """A saved Antigravity login is locked until someone signs in again.

    Sent on every tick while the account carries a refresh-conflict marker;
    notify repeats it at most hourly per account.
    """

    kind: ClassVar[str] = "agy-recovery-required"
    account: dict  # account_ref shape
    instruction: str

    @property
    def dedup_key(self) -> str | None:
        return f"{self.account.get('number')}|{self.account.get('email')}"

    def _fields(self) -> dict:
        return {"account": self.account, "instruction": self.instruction}

    def human(self, mode: QuotaDisplay = QuotaDisplay()) -> str:
        return f"Account-{self.account.get('number')} ({self.account.get('email')}): {self.instruction}"


class AgyAutoSwitchEngine(CodexAutoSwitchEngine):
    """Switch the shared Antigravity login once its Gemini quota nears a limit.

    ``autoswitch.threshold`` is the default gate; ``threshold5h`` and
    ``threshold7d`` gate the Gemini 5h and weekly windows as they do Codex's.
    """

    STATE_FILENAME = STATE_FILENAME
    PROVIDER = "agy"
    NO_ACCOUNT_DETAIL = "sign in with agy and run 'ccswap agy add' first"

    def _settings_root(self) -> Path:
        return self.switcher.backup_dir.parent  # backup_dir is <root>/agy

    def tick(self) -> TickOutcome:
        outcome = super().tick()
        if self.settings.antigravity_warmup and not self._stop.is_set():
            from ccswap import agy_warmup

            try:
                agy_warmup.tick(
                    self.switcher, self.clock,
                    lambda message: self._emit(WarmupEvent(message=message)),
                    lambda: self.settings.antigravity_warmup and not self._stop.is_set(),
                    dry_run=self.dry_run,
                )
            except Exception:
                self._emit(WarmupEvent(message="Warmup unavailable; switching continues"))
        return outcome

    def _observe_snapshot(self, snapshot) -> None:
        # A refresh-persistence marker retries on its own, so only a conflict,
        # which needs a fresh sign-in, is worth interrupting someone for.
        for account in snapshot.accounts:
            recovery = account.usage.recovery
            if recovery is not None and recovery.kind == "refresh-conflict":
                self._emit(AgyRecoveryRequiredEvent(
                    account=_ref(account.number, account.email),
                    instruction=recovery.instruction,
                ))

    def _decision_usage(self, account) -> dict | None:
        entry = account.usage
        if entry.sentinel is not None or entry.age_s is None or entry.age_s > MAX_USAGE_AGE_S:
            return None
        return entry.last_good

    def _binding_pct(
        self, usage: dict | None, now: float, gates: dict[str, float] | None = None
    ) -> float | None:
        windows = gemini_windows(usage, now)
        if not windows:
            return None
        if not gates:
            return max(pct for _, pct, _ in windows)
        default = self.settings.threshold

        def margin(window: tuple[str, float, str | None]) -> float:
            return gates.get(window[0].lower(), default) - window[1]

        label, pct, _ = min(windows, key=lambda w: (margin(w), -w[1]))
        return pct + (default - gates.get(label.lower(), default))

    def _weekly_reset(self, usage: dict | None, now: float) -> float | None:
        for label, _, resets_at in gemini_windows(usage, now):
            if label == "Weekly":
                reset = parse_reset_ts(resets_at)
                return reset if reset is not None and reset > now else None
        return None

    def _gate_windows(
        self, usage: dict | None, now: float
    ) -> list[tuple[str, float, str | None]]:
        return gemini_windows(usage, now)

    def _restart_hint(self, daemon: str | None = None) -> str:
        del daemon  # Antigravity has no shared background server to reload
        return SWITCH_NOTE

    def _poll_windows(self, usage: dict | None, now: float) -> dict[str, float]:
        return {label: pct for label, pct, _ in gemini_windows(usage, now)}
